function Show-Check {
    param(
        [ValidateSet('Summary', 'Route', 'Queries', 'Results', 'Full')]
        [string]$View = 'Summary',
        [string]$Stage
    )

    if (-not $global:LastCheck) { throw 'Run Ask-Check first.' }
    if ($View -eq 'Full') {
        $global:LastCheck | ConvertTo-Json -Depth 100
        return
    }

    $result = $global:LastCheck.result
    $entries = if ($result.mode -eq 'multi') { $result.results } else { $result }
    if ($entries | Where-Object intent_id) {
        $steps = @($entries | Where-Object { $_.intent_id -and (-not $Stage -or $_.intent_id -eq $Stage) })
        foreach ($step in $steps) {
            $id = $step.intent_id
            if ($View -in 'Summary', 'Route') {
                $deps = if ($step.depends_on) { $step.depends_on -join ', ' } else { 'none' }
                Write-Output "Route [$id]: $($step.data_source) | $($step.reference_used) | depends on $deps"
                Write-Output "Ask [$id]: $($step.ask)"
            }
            if ($View -in 'Summary', 'Queries') {
                $query = if ($step.query -is [string]) { $step.query } elseif ($step.query) {
                    ConvertTo-Json -InputObject $step.query -Depth 100 -Compress
                } else { 'none returned' }
                Write-Output "Query [$id] (executed=$($step.executed)): $query"
                if ($View -eq 'Summary') {
                    Write-Output "Execution [$id]: $($step.execution_status) $($step.execution.endpoint)"
                    if ($step.clarification) { Write-Output $step.clarification }
                    if ($step.execution.hit_count) { Write-Output "Rows: $($step.execution.hit_count)" }
                    if ($step.execution.series_count) { Write-Output "Series: $($step.execution.series_count)" }
                }
            }
            if ($View -eq 'Results') { $step | ConvertTo-Json -Depth 100 }
        }
        return
    }
    if ($View -in 'Summary', 'Route') {
        $sources = ($entries | ForEach-Object { $_.data_source } | Sort-Object -Unique) -join ', '
        $route = @($result.mode, $sources, $result.reference_used) | Where-Object { $_ }
        $outcome = @($result.status, $result.reason, $result.execution.execution_status) | Where-Object { $_ }
        Write-Output "Route: $($route -join ' | ')"
        Write-Output "Status: $($outcome -join ' | ')"
    }

    foreach ($entry in $entries) {
        if ($View -in 'Summary', 'Queries') {
            $query = $entry.query
            if ($entry.alert_rule.condition_query) { $query = $entry.alert_rule.condition_query }
            if ($query -and $query -isnot [string]) {
                $query = ConvertTo-Json -InputObject $query -Depth 100 -Compress
            }
            if (-not $query) { $query = 'none returned' }
            $target = @($entry.data_source, $entry.index, $entry.query_type) | Where-Object { $_ }
            Write-Output "Query [$($target -join ', ')]: $query"
            if ($View -eq 'Summary' -and $entry.execution) {
                $execution = $entry.execution
                Write-Output "Execution: $($execution.execution_status) $($execution.endpoint)"
                foreach ($name in 'result_cache', 'query_plan_cache') {
                    if ($execution.metadata.$name) {
                        Write-Output "${name}: $(ConvertTo-Json -InputObject $execution.metadata.$name -Depth 10 -Compress)"
                    }
                }
                if ($entry.query_type -eq 'instant' -and $execution.series.Count -eq 1 -and
                    $execution.series[0].points.Count -eq 1) {
                    $point = $execution.series[0].points[0]
                    Write-Output "Result: $($point.value) at $($point.timestamp)"
                }
            }
        }
        if ($View -eq 'Results') {
            [ordered]@{
                data_source = $entry.data_source
                status = $entry.status
                execution = $entry.execution
                alert_rule = $entry.alert_rule
            } | ConvertTo-Json -Depth 100
        }
    }
}

function Ask-Check([string]$CaseId, [string]$Question) {
    if (-not $Question) { throw "No question was loaded for $CaseId." }
    $body = @{ question = $Question } | ConvertTo-Json -Compress
    $request = @{
        Uri = "$agent/api/v1/query"
        Method = 'Post'
        Headers = $headers
        ContentType = 'application/json; charset=utf-8'
        Body = [Text.Encoding]::UTF8.GetBytes($body)
        TimeoutSec = 150
    }
    $global:LastCheck = Invoke-RestMethod @request -ErrorAction Stop
    Write-Host "[$CaseId] $Question"
    Show-Check
}
