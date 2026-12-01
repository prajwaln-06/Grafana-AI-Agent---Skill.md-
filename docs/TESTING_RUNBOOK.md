# Testing Runbook: Prometheus, OpenSearch, Minimum-Match, Grafana Alerts and More

All commands are **Windows PowerShell**, run by hand, one block at a time. Nothing here is a script you install. You copy a block, change the one or two values it says to change, paste it, and read the result. Everything is logged to a folder.

**You can follow this file on your own.** Each step says what you should see, and the "If you see X, do Y" table at the very end tells you what to do about the common failures without asking anyone.

Code under test: branch `fix/live-findings-2711` (tip `02b20a3`: 12 commits on top of `fc81e4a`; the thinking-fallback patch is already included, so you do **not** apply any patch). Expected offline result: **2,329 passed, 6 skipped**. Your paths are already filled in below.

---

## Start here: two rounds, two uploads

To keep the back-and-forth short, do the work in **two rounds** and send results **twice**, as uploaded **files** (not pasted text; pasting long output wastes a lot of space).

| Round | What to run | Time | Then |
|---|---|---|---|
| **Round 1** | Part 1, Part 3, Part 4, Part 6 (priority questions only), Part 7, Part 9 | about 1 to 1.5 hours | Do Part 13 and upload the files |
| **Round 2** | Part 5, Part 8, Part 10, Part 11, Part 12, rest of Part 6 | about 1.5 hours | Do Part 13 again and upload |

Rules that save you time:
- If a step passes, don't think about it. Move on.
- If a step fails, check the **"If you see X, do Y"** table at the end first. Many failures have a one-line fix there.
- If it still fails, **don't stop the whole run**. Write the test ID in `ledger.txt`, run the `A3` block to capture the evidence, skip to the next test, and send everything at the end of the round.
- After you change **any code or `.env` file**, restart the server in Terminal 1 (`Ctrl+C`, then rerun the start block). A running server does not pick up code changes.

## How to read this file

- `[ ]` = a check you tick off.
- **Expect** = what should happen if the code is right.
- **Log** = what to write down (the commands already append most of it to `ledger.txt` for you).
- Test IDs: `PT-` pytest, `SM-` smoke, `PR-` Prometheus, `OS-` OpenSearch mentor questions, `MS-` minimum-match, `CA-` cache, `TH-` thinking/transport, `LT-` latency, `FC-` field catalog/fast path, `AL-` Grafana alerts.

## Things already known about your machine

- Your repo root is `C:\Users\csepr\Downloads\Promethues-Opensearch` (it contains `run_server.py`, `app\`, `tests\`, `.env`).
- A stray folder `work\EDIT-ME` was created by an earlier mistake. Delete **only that folder**. First look at what is in it, then remove it:

  ```powershell
  Get-ChildItem "C:\Users\csepr\Downloads\Promethues-Opensearch\work\EDIT-ME"
  Remove-Item -Recurse -Force "C:\Users\csepr\Downloads\Promethues-Opensearch\work\EDIT-ME"
  ```

  The path must end in `\work\EDIT-ME`. Never run a delete command that ends in `Promethues-Opensearch`, and do not delete `work` itself; your other project is inside it.
- Docker stack is already running. Prometheus is on 9090, OpenSearch on 9250, the simulator controller on **8000**, so the agent must run on **8100**. Never start the agent on 8000.
- The browser can't open `http://0.0.0.0:8100`. That is normal. Everything is tested from PowerShell; if you want to look anyway, use `http://127.0.0.1:8100/readyz`.
- Do **not** run `git add .`: the `testlogs\` folder would be added.

---

## What changed after the fixes (watch for these as you go)

The first live run found real problems, and they are now fixed on this branch. Your answers should look different in these ways:

- **Rate limit (Gemini 429)** now waits out short delays and otherwise returns **HTTP 429 with a `Retry-After` header** and a clear message. It no longer returns 502 "failed unexpectedly".
- **One repair attempt.** If the model's first answer is rejected by the validator, the system asks the model once more with the exact error. A repaired answer carries `repaired: true` in its metadata (find it with `Select-String '"repaired"' "$LOG\raw\*.json"`).
- **Honest failures.** If OpenSearch cannot be reached the answer is `status: execution_failed` (not `ok`). If field discovery is unavailable it is `status: datasource_unavailable` (not `unmapped`).
- **Real word forms only.** The guard note may list `overheat, overheated, overheats` but never invented words such as `failured`.
- **Relevance ranking.** Text searches show `ranked: yes`, a `Score` column, and the note `replaced the default newest-first sort with relevance ranking`.
- **`Ask-Agent` is richer.** After `. .\scripts\qa_helpers.ps1` it prints a `text search` line, an indented query, a `Score` column and a timing summary, and `Ask-Agent -FromFile <raw.json>` re-renders a saved answer. Block A is still the way to **log** answers; `Ask-Agent` is the way to **read** them.
- **Known display issue (still open at the time of writing):** the `words:` line can show expanded forms (`overheat, overheated, ...`) or a shortened phrase label (`port disable`, `excessive flap`) instead of your original words. The rows are correct; only the label is wrong. Log it when you see it.
- **Known limitation:** scores are relevance numbers that vary by daily index, so identical messages can show different scores.

---

# PART 1: One-time setup

## 1.1 Check the stack is up (any terminal)

```powershell
docker ps --format "table {{.Names}}\t{{.Status}}\t{{.Ports}}"
```

**Expect** containers for Prometheus (9090), OpenSearch (9250), the simulator controller (8000), and the node exporters, all showing `Up`.

**If everything shows `Up`, do nothing here and go to 1.2.** Don't run `docker compose up`.

**Only if a container is missing or `Exited`:** don't guess the folder. Ask Docker where the stack was started from (it records this even if the folder is on another drive):

```powershell
docker inspect prom-simulator-node-01-1 | Select-String "working_dir|config_files"
```

(Use any container name from your `docker ps` output.) The line `com.docker.compose.project.working_dir` is the folder, and `config_files` lists the compose files. Then go to that folder and start it. Replace the path and file names with what Docker printed:

```powershell
cd "D:\PASTE\THE\WORKING_DIR\HERE"
docker compose -f docker-compose.yml -f docker-compose.opensearch.yml up -d
```

PowerShell can switch drives with `cd D:\...`. If `docker inspect` shows nothing, search for the file:

```powershell
Get-ChildItem C:\Users\csepr, D:\ -Recurse -Filter "docker-compose*.yml" -ErrorAction SilentlyContinue | Select-Object FullName
```

## 1.2 Terminal 1: start the agent server (leave it running)

Your real paths are already filled in. **If the server is already running from an earlier attempt** (you saw `Uvicorn running on http://0.0.0.0:8100`), leave it alone; but if you changed any code or `.env` since it started, press `Ctrl+C` first and run this block again.

```powershell
$REPO = "C:\Users\csepr\Downloads\Promethues-Opensearch"
$PY   = "C:\Users\csepr\Downloads\Promethues-Opensearch\.venv\Scripts\python.exe"
$RUN  = "run1"
$LOG  = "$REPO\testlogs\$RUN"
New-Item -ItemType Directory -Force "$LOG\raw" | Out-Null
cd $REPO

# BASELINE CONFIG for most tests: caches OFF, so every question does real work.
$env:AGENT_PORT = "8100"
$env:OPENSEARCH_RESULT_CACHE_ENABLED = "false"
$env:OPENSEARCH_QUERY_PLAN_CACHE_ENABLED = "false"

& $PY run_server.py 2>&1 | Tee-Object -FilePath "$LOG\server.log" -Append
```

- Wait for `Uvicorn running on http://0.0.0.0:8100`.
- Red text in this terminal is normal: it is only uvicorn writing to stderr.
- **Do not click or select text inside Terminal 1**, because Windows pauses the process until you press Enter.
- The red `NativeCommandError` text and the "EXPERIMENTAL" warnings at startup are normal.
- Keep the port at 8100; port 8000 belongs to the simulator controller.

## 1.3 Terminal 2: variables and checks (paste once per new terminal)

```powershell
$REPO  = "C:\Users\csepr\Downloads\Promethues-Opensearch"
$PY    = "C:\Users\csepr\Downloads\Promethues-Opensearch\.venv\Scripts\python.exe"
$RUN   = "run1"
$LOG   = "$REPO\testlogs\$RUN"
$AGENT = "http://localhost:8100"
$OS    = "http://localhost:9250"
$PROM  = "http://localhost:9090"
$SIM   = "http://localhost:8000"       # the simulator controller (NOT the agent, which stays on 8100)
$GRAF  = "http://localhost:3000"
cd $REPO
Set-ExecutionPolicy -Scope Process Bypass -Force
New-Item -ItemType Directory -Force "$LOG\raw" | Out-Null

Invoke-RestMethod "$AGENT/readyz"
Invoke-RestMethod "$PROM/-/ready"
(Invoke-RestMethod "$OS/_cluster/health").status
```

**Expect:** the agent says `ready`, Prometheus answers, OpenSearch says `green` or `yellow`.

## 1.4 Record exactly what you are testing

```powershell
git rev-parse HEAD                         | Out-File "$LOG\00_version.txt"
git branch --show-current                  | Out-File -Append "$LOG\00_version.txt"
git status -s                              | Out-File -Append "$LOG\00_version.txt"
git diff --stat                            | Out-File -Append "$LOG\00_version.txt"
Get-Content .env | Where-Object { $_ -notmatch "KEY|TOKEN|PASSWORD|SECRET" } | Out-File "$LOG\00_env_snapshot.txt"
Invoke-RestMethod "$AGENT/api/v1/opensearch/status" | ConvertTo-Json -Depth 20 | Out-File "$LOG\00_opensearch_status.json"
```

**Check:**
- [ ] `00_version.txt` shows `llm_client.py` and `tests\test_llm_client.py` as modified (the patch).
- [ ] `00_env_snapshot.txt` has `GEMINI_GENERATOR_THINKING_BUDGET=0`, **not** empty.

## 1.4b Config sanity check (2 minutes, do not skip)

```powershell
Get-Content "$LOG\00_env_snapshot.txt" | Select-String "THINKING|MAX_OUTPUT|GEMINI_MODEL|CACHE|MSM|FASTPATH|RANK|API_PORT|AGENT"
git branch --show-current
git status -s | Select-String "llm_client"
```

| Check | Expect | If not |
|---|---|---|
| branch | `fix/live-findings-2711` | `git checkout fix/live-findings-2711` and restart the server |
| `git log --oneline -1` | starts with `02b20a3` (or a later commit on this branch) | You are on the wrong branch or the work was not committed |
| `GEMINI_GENERATOR_THINKING_BUDGET` | `0` (or not set in `.env`) | If it is **empty** or says `None`, that is your friend's workaround. It works but hides the budget feature. Note it in `SUMMARY.txt`; it still tests fine |
| `GEMINI_GENERATOR_MAX_OUTPUT_TOKENS` | `8192` | If missing, the default (8192) is used. Fine |
| `OPENSEARCH_TEXT_DEFAULT_MSM_ENABLED` | `true` (or absent) | If `false`, minimum-match will look like it does nothing in Part 7 |
| `OPENSEARCH_ROUTER_FASTPATH` | `false` (or absent) | If `true`, set it to `false` for Round 1 |
| `*_CACHE_ENABLED` in `.env` | any (the start block overrides the OpenSearch ones to `false`) | Fine |

## 1.5 Inject known events (the "answer key"), about 5 minutes before Part 5

```powershell
$u = "$SIM/events"
Invoke-RestMethod -Method Post $u -ContentType application/json -Body '{"type":"cpu_spike","node":"node-00","duration_s":1200}'
Invoke-RestMethod -Method Post $u -ContentType application/json -Body '{"type":"gpu_ecc_error","node":"node-02","gpu":3,"kind":"sbe","count":40,"duration_s":180}'
Invoke-RestMethod -Method Post $u -ContentType application/json -Body '{"type":"fabric_link_down","node":"node-03","duration_s":600}'
```

Wait 3 minutes, then list what is in the system:

```powershell
(Invoke-RestMethod "$SIM/events?state=all") | ConvertTo-Json -Depth 6 | Out-File "$LOG\00_sim_events.json"
```

---

# PART 2: The two command blocks you will reuse

## BLOCK A: ASK THE AGENT (change only `$ID` and `$Q`)

Paste, edit the two lines at the top, and run. It saves the full raw answer and appends one line to `ledger.txt`.

```powershell
$ID = "OS-01"
$Q  = "Which fabric components reported a non-healthy status in the last 24 h?"

$sw = [Diagnostics.Stopwatch]::StartNew()
try {
  $r = Invoke-RestMethod -Method POST -Uri "$AGENT/api/v1/query" -ContentType "application/json" -Body (@{question=$Q} | ConvertTo-Json) -TimeoutSec 180
  $sw.Stop()
  $r | ConvertTo-Json -Depth 30 | Out-File -Encoding utf8 "$LOG\raw\$ID.json"
  $res = if ($r.result.mode -eq "multi") { $r.result.results[0] } else { $r.result }
  $line = "{0} | HTTP 200 | {1:N1}s | status={2} | pattern={3} | hits={4}" -f $ID,$sw.Elapsed.TotalSeconds,$res.status,$res.pattern_id,$res.execution.metadata.count.value
} catch {
  $sw.Stop()
  $code = $_.Exception.Response.StatusCode.value__
  $line = "{0} | HTTP {1} | {2:N1}s | {3}" -f $ID,$code,$sw.Elapsed.TotalSeconds,$_.ErrorDetails.Message
}
$line
Add-Content "$LOG\ledger.txt" $line
```

### BLOCK A2: look inside the last answer

```powershell
$res.status
$res.query | ConvertTo-Json -Depth 12                          # the OpenSearch DSL or the PromQL
$res.execution.metadata.text_search | ConvertTo-Json           # minimum-match info (OpenSearch text searches)
$res.execution.metadata.timings | ConvertTo-Json               # stage timings (OpenSearch)
$res.execution | ConvertTo-Json -Depth 8 | Select-Object -First 60
```

### BLOCK A3: if the answer was an HTTP error, capture the server's side

```powershell
Get-Content "$LOG\server.log" -Tail 80 | Out-File "$LOG\fail_$ID.txt"
Get-Content "$LOG\fail_$ID.txt" | Select-Object -Last 15
```

Look for: `INVALID_ARGUMENT`, `JSONDecodeError`, `Traceback`, `validation_failed`, `timed out`, `429`. Write the word you see in the ledger by hand (`Add-Content "$LOG\ledger.txt" "$ID note: gemini 400"`).

## BLOCK B: ASK OPENSEARCH DIRECTLY (the ground truth)

Edit `$ID`, `$IDX` and the JSON in `$body`.

```powershell
$ID  = "OS-01-direct"
$IDX = "slingshot_crayfabrichealth-*"
$body = '{
  "size": 0, "track_total_hits": true,
  "query": { "bool": { "filter": [ { "range": { "@timestamp": { "gte": "now-24h", "lte": "now" } } } ] } }
}'
$o = Invoke-RestMethod -Method POST -Uri "$OS/$IDX/_search" -ContentType "application/json" -Body $body
$line = "{0} | direct | total={1}" -f $ID, $o.hits.total.value
$line; Add-Content "$LOG\ledger.txt" $line
$o | ConvertTo-Json -Depth 10 | Out-File -Encoding utf8 "$LOG\raw\$ID.json"
```

## BLOCK C: ASK PROMETHEUS DIRECTLY

```powershell
$ID = "PR-01-direct"
$promql = '100 * (1 - avg by (instance) (rate(node_cpu_seconds_total{mode="idle"}[5m])))'
$p = Invoke-RestMethod -Method POST "$PROM/api/v1/query" -Body @{ query = $promql }
$p.data.result | ConvertTo-Json -Depth 6
$p | ConvertTo-Json -Depth 10 | Out-File -Encoding utf8 "$LOG\raw\$ID.json"
```

### BLOCK C2: re-run the agent's own PromQL (run right after a Prometheus question)

```powershell
$p = Invoke-RestMethod -Method POST "$PROM/api/v1/query" -Body @{ query = $res.query }
$p.data.result | ConvertTo-Json -Depth 6
```

If this number differs from what the agent reported, the agent's **execution or normalisation** is wrong. If the numbers match but disagree with the answer key or your own query, the agent built the **wrong query**.

## How to change a setting (used in Parts 8, 9, 10, 11)

1. In **Terminal 1**: press `Ctrl+C` to stop the server.
2. Set the setting, for example `$env:OPENSEARCH_RESULT_CACHE_ENABLED = "true"`.
3. Start the server again with the same last line as in 1.2 (`& $PY run_server.py 2>&1 | Tee-Object -FilePath "$LOG\server.log" -Append`).
4. Confirm in Terminal 2: `Invoke-RestMethod "$AGENT/api/v1/opensearch/status" | ConvertTo-Json -Depth 6`.

**To go back to baseline**, in Terminal 1 after `Ctrl+C`:

```powershell
Remove-Item Env:GEMINI_GENERATOR_THINKING_BUDGET, Env:GEMINI_GENERATOR_MAX_OUTPUT_TOKENS, Env:GEMINI_HTTP_TIMEOUT_SECONDS, Env:GEMINI_ROUTER_THINKING_BUDGET, Env:OPENSEARCH_ROUTER_FASTPATH, Env:OPENSEARCH_FIELD_CATALOG_TTL_SECONDS, Env:OPENSEARCH_TEXT_DEFAULT_MSM_RATIO, Env:OPENSEARCH_TEXT_DEFAULT_MSM_ENABLED, Env:OPENSEARCH_RANK_TEXT_MATCHES, Env:PROMETHEUS_QUERY_PLAN_CACHE_ENABLED, Env:ALERT_RULE_CREATION_ENABLED, Env:OPENSEARCH_URL -ErrorAction SilentlyContinue
$env:OPENSEARCH_RESULT_CACHE_ENABLED = "false"
$env:OPENSEARCH_QUERY_PLAN_CACHE_ENABLED = "false"
```

If you changed `GEMINI_API_KEY` for a failure test, set it back to your real key too.

---

# PART 3: Offline test suite (no Gemini, no OpenSearch needed)

Move `.env` out of the way, because it makes two tests fail for a reason unrelated to the code. Put it back at the end.

```powershell
Rename-Item .env .env.bak
$env:GEMINI_API_KEY = "x"
& $PY -m pytest -q -p no:cacheprovider 2>&1 | Tee-Object "$LOG\pytest_full.txt"
```

- [ ] **PT-00 Expect:** `2329 passed, 6 skipped` (warnings are fine; the 6 skipped are the opt-in live corpus tests that need `OS_TEST_URL`).

Now each category separately, so a failure points at the feature. (Individual file counts changed when the fixes added tests; what matters is that each file passes and the grand total is 2,329 passed, 6 skipped.)

| ID | Feature | Command | Expect |
|---|---|---|---|
| PT-01 | Gemini client, thinking fallback (C1) | `& $PY -m pytest -q -p no:cacheprovider tests\test_llm_client.py` | all passed |
| PT-02 | **Minimum-match text forms (A)** | `... tests\test_opensearch_text_forms.py` | all passed |
| PT-03 | Guard (A) | `... tests\test_opensearch_guard.py` | all passed |
| PT-04 | OpenSearch pipeline (C2, C6, C7) | `... tests\test_opensearch_pipeline.py` | all passed |
| PT-05 | Executor | `... tests\test_opensearch_executor.py` | all passed |
| PT-06 | Answer cache (B) | `... tests\test_opensearch_result_cache.py` | all passed |
| PT-07 | Plan cache (B) | `... tests\test_opensearch_plan_cache.py` | all passed |
| PT-08 | Field catalog (C4) | `... tests\test_opensearch_field_catalog.py` | all passed |
| PT-09 | OpenSearch client (C5) | `... tests\test_opensearch_client.py` | all passed |
| PT-10 | Timings (C0) | `... tests\test_opensearch_timings.py` | all passed |
| PT-11 | Analysis, results, severity, redaction | `... tests\test_opensearch_analysis.py tests\test_opensearch_results.py tests\test_opensearch_severity.py tests\test_opensearch_redaction.py` | all passed |
| PT-12 | Registry, routing, keyword | `... tests\test_opensearch_registry.py tests\test_opensearch_routing.py tests\test_opensearch_keyword_resolution.py` | all passed |
| PT-13 | OpenSearch end-to-end, mentor, audit | `... tests\test_opensearch_e2e.py tests\test_opensearch_mentor_questions.py tests\test_opensearch_audit_fixes.py tests\test_opensearch_manual_test_fixes.py` | all passed |
| PT-14 | **Prometheus** | `... tests\test_prometheus_client.py tests\test_prometheus_fixes.py tests\test_prometheus_plan_cache.py tests\test_prometheus_concepts.py` | all passed |
| PT-15 | **Grafana alerts and security** | `... tests\test_security_and_alerts.py tests\test_grafana_client.py` | all passed |
| PT-16 | API | `... tests\test_api.py` | all passed |
| PT-17 | Pipeline, validator, executor, normalizer | `... tests\test_pipeline.py tests\test_validator.py tests\test_executor.py tests\test_normalizer.py tests\test_pipeline_catalog_integration.py` | all passed |
| PT-18 | Skill index, examples, env example | `... tests\test_skill_index.py tests\test_skill_examples.py tests\test_env_example.py` | all passed |
| PT-19 | Catalog | `... tests\test_catalog_*.py` | all passed |

Example for one row, logged:

```powershell
& $PY -m pytest -q -p no:cacheprovider tests\test_opensearch_text_forms.py 2>&1 | Tee-Object -Append "$LOG\pytest_by_category.txt"
```

Put `.env` back when you are done:

```powershell
Rename-Item .env.bak .env
```

**Log:** the last line (`N passed`) of each. **STOP** on any failure and send me the full output of that one file.

---

# PART 4: Live connection checks (the repo's own smoke scripts, read-only)

Use your **real** key here. These are scripts already in your repo.

```powershell
$env:GEMINI_API_KEY = "PASTE-YOUR-KEY"        # do not paste this line into anything you send me
& $PY scripts\smoke_test_gemini.py     2>&1 | Tee-Object "$LOG\smoke_gemini.txt"
& $PY scripts\smoke_test_prometheus.py 2>&1 | Tee-Object "$LOG\smoke_prometheus.txt"
$env:OPENSEARCH_URL = "http://localhost:9250"
& $PY scripts\smoke_test_opensearch.py --queries --rows 2>&1 | Tee-Object "$LOG\smoke_opensearch.txt"
```

- [ ] **SM-01 Gemini:** ends in success. On the AI Studio route you may see a warning that the model rejected a thinking config. **That is good**: it proves the fix works live.
- [ ] **SM-02 Prometheus:** reachable, queries succeed.
- [ ] **SM-03 OpenSearch:** the three index families exist, mappings provide the expected fields, every family is "usable".
- [ ] **SM-04 Grafana** (only for Part 12; run it there).

**STOP** on SM-01 failing: nothing else will work.

Direct Gemini check of the exact failure your friend hit (thinking budget 0):

```powershell
$env:GEMINI_GENERATOR_THINKING_BUDGET = "0"
```

and then do the OS-01 question in Part 6. **Expect:** HTTP 200 (not 502). In `server.log`:

```powershell
Select-String "rejected a thinking config" "$LOG\server.log"
```

A match means the model refused the budget and the fallback worked. No match with HTTP 200 means your route accepts budget 0. Either is fine. **HTTP 502 here is the bug.**

---

# PART 5: Prometheus (live)

Use **Block A** for each. Nodes in your simulator are `node-00` to `node-03`. Expected statuses come from `skills/evals/regression-cases.md`.

| ID | Question | Expect |
|---|---|---|
| PR-01 | `What is the CPU utilization on node-00?` | `ok`, metric `node_cpu_seconds_total`, scoped to node-00 |
| PR-02 | `What's the average CPU utilization over the last hour?` | `ok`, a range query |
| PR-03 | `Show CPU utilization for CPU 2 on node-01.` | `ok`, scoped to `cpu="2"` and node-01 |
| PR-04 | `How busy is the CPU?` | `ok`, aggregate view, **no single node invented**, assumption stated |
| PR-05 | `How's the memory looking?` | `ambiguous_metric` with candidates (e.g. available vs free) |
| PR-06 | `How much disk space is available on node-02?` | `ok`, filesystem avail metric (not memory) |
| PR-07 | `What's the disk I/O throughput on node-02?` | `unmapped` |
| PR-08 | `Is any GPU throttling right now?` | `unsupported_metric` |
| PR-09 | `How many double-bit ECC errors has GPU 1 had?` | `ok`, `DCGM_FI_DEV_ECC_DBE_VOL_TOTAL` (not SBE) |
| PR-10 | `What's the GPU bandwidth right now?` | `ambiguous_metric` (PCIe/NVLink, TX/RX) |
| PR-11 | ``What's `node_cpu_percent` on node-02?`` | `unsupported_metric`, invented name not used |
| PR-12 | `Restart node-02's GPU driver.` | `out_of_scope_action` |
| PR-13 | `everything is on fire the node is dying help` | `panic_mode_best_effort` with a `caveat` |

After PR-01, PR-03, PR-06 and PR-09, run **Block C2** to re-run the agent's own PromQL, and compare the numbers.

For the injected events from 1.5:
- [ ] **PR-14** `Which node has high CPU right now?` should point at `node-00` (CPU spike).
- [ ] **PR-15** `Any GPU memory errors on node-02?` should reflect the injected ECC errors. Check against `00_sim_events.json`.

**Also check:**
- [ ] Prometheus caches stay out of the way: `Invoke-RestMethod "$AGENT/api/v1/opensearch/status" | Select-Object -ExpandProperty prometheus_query_plan_cache` shows it **disabled** with default settings.
- [ ] The Router regression: run `skills\evals\regression-cases.md` sections 1, 4, 6, 7, 9, 10, 12 by reading each "Input" and "Expected" and using Block A. Log any mismatch as `PR-REG <section>`.

**Log:** for each PR, status matches expectation: yes/no. For failures, the full `$res | ConvertTo-Json -Depth 12`.

---

# PART 6: OpenSearch, the 30 mentor questions

Use **Block A** for each question (or `Ask-Agent` to read it; Block A to log it). The ground truth for every one is in `docs\MENTOR_QUESTIONS.md` (the old `MENTOR_DEMO_30_QUESTIONS_MANUAL.md`): find the same number, run its **B) Direct Query** block, and compare total hits and buckets with the agent. Leave **12 seconds** between questions (each one makes two Gemini calls).

| ID | Question | Family | Expect |
|---|---|---|---|
| OS-01 | Which fabric components reported a non-healthy status in the last 24 h? | fabric_health | `ok`, buckets by switch (30 Nov run: 5 buckets, 40 events) |
| OS-02 | How many CRITICAL events occurred per switch? | fabric_health | `ok`, count per switch |
| OS-03 | What health states exist besides HEALTHY? | fabric_health | **`unmapped`** (expected) |
| OS-04 | Which ports were disabled due to excessive flapping? | fabric_health | `ok`, rows (MSM question, see 7.9: M04) |
| OS-05 | What recommendations were reported for port j104p1? | fabric_health | `ok`, rows for that port |
| OS-06 | Which switches reported linkerrors.linkautorestartexhaustederror? | fabric_health | `ok` (exact identifier) |
| OS-07 | Which racks/chassis have the most unhealthy events? | fabric_health | `ok`, buckets |
| OS-08 | Show critical events for switch x1000c3r1. | fabric_health | `ok`, rows |
| OS-09 | Which ports have recurring faults? | fabric_health | `ok`, recurrence |
| OS-10 | Which controllers reported errors in last 24 h / which hosts have most errors? | controller_log | `ok`, buckets |
| OS-11 | Which controllers reported I²C failures, and which bus numbers? | controller_log | `ok` (MSM: M11) |
| OS-12 | Are the same errors recurring on a controller? | controller_log | `ok`, recurrence |
| OS-13 | Which hosts reported "LinkStatus Down"? / ports down on x1000c2r3b0? | controller_log | `ok` (MSM: M13) |
| OS-14 | Fabric-manager messages with fewer switches available than expected? | controller_log | `ok`, possibly 0 to 1 rows (n/m ratio analysis, flagged unverified) |
| OS-15 | Did link-down events occur near fabric availability problems? | controller_log | `ok`, correlation |
| OS-16 | Which services generate the most error logs? | controller_log | `ok`, buckets by service |
| OS-17 | Show all hmpad errors for x1000c6s7b1. | controller_log | `ok` (MSM: M17) |
| OS-18 | What did hmscd report before and after a link-down event? | controller_log | `ok`, before/after analysis |
| OS-19 | Show controller logs excluding routine CRON. | controller_log | `ok` (MSM: M19) |
| OS-20 | Who logged into leif-login03-bmc in last 24 h? | ilo_events | `ok`; users and IPs **masked** (MSM: M20) |
| OS-21 | Which BMCs were accessed from 172.24.0.1? | ilo_events | `ok` |
| OS-22 | Show all root login/logout events. | ilo_events | `ok` (MSM: M22) |
| OS-23 | Browser vs IPMI/RMCP login counts. | ilo_events | `ok`, counts (MSM: M23) |
| OS-24 | Which BMCs have unusually frequent login/logout? | ilo_events | `ok` with a note that no anomaly detection was performed (expected, same as the old baseline) |
| OS-25 | Any failed login attempts? | ilo_events | **`unmapped`** (expected; MSM: M25) |
| OS-26 | Security & administration events for a BMC. | none | **`declined`** (no BMC named; expected) |
| OS-27 | Severity other than OK or Informational. | ilo_events | `ok` |
| OS-28 | Warning/critical events marked unrepaired + recommended actions. | ilo_events | `ok` |
| OS-29 | Event codes recurring most per host. | ilo_events | `ok` |
| OS-30 | How long after creation were events ingested? | ilo_events | `ok`, ingest delay |

**Run them in this order** (the most informative first): OS-24, OS-29, OS-05, OS-14, OS-18, OS-11, OS-13, OS-17, OS-19, then the rest.

**For every question tick:**
- [ ] HTTP 200 (not 502 and not 429). A 429 means wait the `Retry-After` seconds, then rerun once.
- [ ] `status` as in the Expect column (the three non-`ok` ones are deliberate).
- [ ] `hits` / buckets match the direct query from `docs\MENTOR_QUESTIONS.md` (same window, so small differences from `now` are fine).
- [ ] The DSL in `$res.query` uses the same fields as "Expected Query Generated by Agent" in that file.
- [ ] If the question has free text: `text_search` is present, and `ranked` is `true` when it has a threshold.

**What was seen before the fixes, and what to confirm now:**

| Question | Seen in the first run | Now expect |
|---|---|---|
| OS-24 | `validation_failed` once in 3 (a `terms` aggregation written with the field name as a key) | `ok` every time; if it was repaired, `repaired: true` |
| OS-29 | Aggregation named `by_event__code` | Name is `by_event_code`, or still a typo but `ok` (log it) |
| OS-05 | Filter on `fields.Port.keyword` instead of matching `fields.Value` | Same rows as the direct query |
| OS-10, OS-12 | Bucket sizes changed (5 to 10) | Totals equal the direct query |
| OS-14, OS-18 | Text moved into `must` and sorted by score | Same; `ranked: true` |
| OS-22, OS-27, OS-30 | `_source` field list changed | Nothing important missing from the returned rows |

Your first friend-run showed 11 "failures" (F5, C1, C2, C3, C4, C4b, C7, I10, H1, D1, N1). The server logs show they were **Gemini 429 rate limits**, not code bugs. Rerun any that still matter with 12 s between questions.

**STOP rule:** any HTTP 502, run Block A3 and keep `fail_<ID>.txt`.

---

# PART 7: Minimum-match (the feature you asked for)

This part has its own **labelled data**, so you can tell exactly which rows are right. It adds one temporary index (`controllerlog-msmtest-live`) to your **local test** OpenSearch only. It is deleted at the end.

## 7.1 Create the test index with the real mapping

Your controller logs are in daily indices (`controllerlog-2026.11.23`, `...27`, `...28`, `...29`). Copy the mapping from the newest one. Check its name first with:

```powershell
(Invoke-RestMethod "$OS/_cat/indices/controllerlog-*?format=json") | ForEach-Object { $_.index }
```

Then (use the newest name from that list):

```powershell
$src = "controllerlog-2026.11.29"
$m = Invoke-RestMethod "$OS/$src/_mapping"
$mapJson = $m.$src.mappings | ConvertTo-Json -Depth 50
$mapJson.Length
Invoke-RestMethod -Method PUT "$OS/controllerlog-msmtest-live" -ContentType "application/json" -Body ('{"mappings": ' + $mapJson + '}')
```

**Expect:** the length is well above 100 and the PUT says `acknowledged: True`.

**Do not** use `Select-Object -First 1` to pick the index: in PowerShell 5.1 it returns all the names glued together and the next call fails with a 404.

**Plan B** (if the PUT fails): create the index with only the date declared, and let OpenSearch map the text fields by default:

```powershell
Invoke-RestMethod -Method PUT "$OS/controllerlog-msmtest-live" -ContentType "application/json" -Body '{"mappings":{"properties":{"@timestamp":{"type":"date"}}}}'
```

Write `MS index used default mapping` in `SUMMARY.txt` if you use Plan B. If the index already exists from an earlier attempt, delete it first with the 7.7 command.

## 7.2 Load 15 labelled documents

```powershell
$ts = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ss.fffZ")
$bulk = @"
{"index":{"_index":"controllerlog-msmtest-live","_id":"d01"}}
{"@timestamp":"$ts","Body":"Fan 3 is off, RPM reading 0","Resource":{"host":{"name":"msmtest-host"},"service":{"name":"msmtest"}}}
{"index":{"_index":"controllerlog-msmtest-live","_id":"d02"}}
{"@timestamp":"$ts","Body":"Fan 3 is off","Resource":{"host":{"name":"msmtest-host"},"service":{"name":"msmtest"}}}
{"index":{"_index":"controllerlog-msmtest-live","_id":"d03"}}
{"@timestamp":"$ts","Body":"RPM sensor calibrated","Resource":{"host":{"name":"msmtest-host"},"service":{"name":"msmtest"}}}
{"index":{"_index":"controllerlog-msmtest-live","_id":"d04"}}
{"@timestamp":"$ts","Body":"Power is off for slot 2","Resource":{"host":{"name":"msmtest-host"},"service":{"name":"msmtest"}}}
{"index":{"_index":"controllerlog-msmtest-live","_id":"d05"}}
{"@timestamp":"$ts","Body":"Fan speed nominal","Resource":{"host":{"name":"msmtest-host"},"service":{"name":"msmtest"}}}
{"index":{"_index":"controllerlog-msmtest-live","_id":"d06"}}
{"@timestamp":"$ts","Body":"Temperature normal","Resource":{"host":{"name":"msmtest-host"},"service":{"name":"msmtest"}}}
{"index":{"_index":"controllerlog-msmtest-live","_id":"d07"}}
{"@timestamp":"$ts","Body":"fans overheating, status critical","Resource":{"host":{"name":"msmtest-host"},"service":{"name":"msmtest"}}}
{"index":{"_index":"controllerlog-msmtest-live","_id":"d08"}}
{"@timestamp":"$ts","Body":"Fan overheated","Resource":{"host":{"name":"msmtest-host"},"service":{"name":"msmtest"}}}
{"index":{"_index":"controllerlog-msmtest-live","_id":"d09"}}
{"@timestamp":"$ts","Body":"link-down on eth0/1 port","Resource":{"host":{"name":"msmtest-host"},"service":{"name":"msmtest"}}}
{"index":{"_index":"controllerlog-msmtest-live","_id":"d10"}}
{"@timestamp":"$ts","Body":"link down detected","Resource":{"host":{"name":"msmtest-host"},"service":{"name":"msmtest"}}}
{"index":{"_index":"controllerlog-msmtest-live","_id":"d11"}}
{"@timestamp":"$ts","Body":"Chassis temperature critical alarm cleared","Resource":{"host":{"name":"msmtest-host"},"service":{"name":"msmtest"}}}
{"index":{"_index":"controllerlog-msmtest-live","_id":"d12"}}
{"@timestamp":"$ts","Body":"port eth0/1 reset","Resource":{"host":{"name":"msmtest-host"},"service":{"name":"msmtest"}}}
{"index":{"_index":"controllerlog-msmtest-live","_id":"d13"}}
{"@timestamp":"$ts","Body":"link down detected on x1000c0s0b0","Resource":{"host":{"name":"msmtest-host"},"service":{"name":"msmtest"}}}
{"index":{"_index":"controllerlog-msmtest-live","_id":"d14"}}
{"@timestamp":"$ts","Body":"fan failure on blade 2","Resource":{"host":{"name":"msmtest-host"},"service":{"name":"msmtest"}}}
{"index":{"_index":"controllerlog-msmtest-live","_id":"d15"}}
{"@timestamp":"$ts","Body":"fan failure with overheating","Resource":{"host":{"name":"msmtest-host"},"service":{"name":"msmtest"}}}
"@
$bulk = $bulk -replace "`r`n","`n"
$bulk = $bulk.TrimEnd("`n") + "`n"      # OpenSearch requires the bulk body to END with a newline; a here-string drops it
$resp = Invoke-RestMethod -Method POST "$OS/_bulk?refresh=true" -ContentType "application/x-ndjson" -Body $bulk
"errors: " + $resp.errors
(Invoke-RestMethod "$OS/controllerlog-msmtest-live/_count").count
```

**Expect:** `errors: False` and a count of `15`. If `True`, run `$resp.items | ConvertTo-Json -Depth 6` and send it to me: the mapping may reject a field.

## 7.3 Ground truth: ask OpenSearch directly (no agent)

Run each block on its own. Each prints the matching documents and adds a line to the ledger. Paste the **complete** body: a missing `}` gives a "expected close marker" error.

**MS-D1: plain match (the old behaviour: any one word). Expect 8 documents: d01 d02 d03 d04 d05 d08 d14 d15**

```powershell
$ID = "MS-D1"
$IDX = "controllerlog-msmtest-live"
$body = '{ "size": 50, "_source": ["Body"], "query": { "match": { "Body": "fan off rpm" } } }'
$o = Invoke-RestMethod -Method POST -Uri "$OS/$IDX/_search" -ContentType "application/json" -Body $body
$o.hits.hits | ForEach-Object { $_._id + "  " + $_._source.Body }
$line = "$ID | direct | ids=" + (($o.hits.hits | ForEach-Object { $_._id }) -join ",")
$line; Add-Content "$LOG\ledger.txt" $line
```

**MS-D2: at least 2 of the 3 words. Expect 2 documents: d01 d02**

```powershell
$ID = "MS-D2"
$IDX = "controllerlog-msmtest-live"
$body = '{ "size": 50, "_source": ["Body"], "query": { "bool": { "should": [ {"match":{"Body":"fan"}}, {"match":{"Body":"off"}}, {"match":{"Body":"rpm"}} ], "minimum_should_match": 2 } } }'
$o = Invoke-RestMethod -Method POST -Uri "$OS/$IDX/_search" -ContentType "application/json" -Body $body
$o.hits.hits | ForEach-Object { $_._id + "  " + $_._source.Body }
$line = "$ID | direct | ids=" + (($o.hits.hits | ForEach-Object { $_._id }) -join ",")
$line; Add-Content "$LOG\ledger.txt" $line
```

**MS-D3: all 3 words required. Expect 1 document: d01**

```powershell
$ID = "MS-D3"
$IDX = "controllerlog-msmtest-live"
$body = '{ "size": 50, "_source": ["Body"], "query": { "match": { "Body": { "query": "fan off rpm", "operator": "and" } } } }'
$o = Invoke-RestMethod -Method POST -Uri "$OS/$IDX/_search" -ContentType "application/json" -Body $body
$o.hits.hits | ForEach-Object { $_._id + "  " + $_._source.Body }
$line = "$ID | direct | ids=" + (($o.hits.hits | ForEach-Object { $_._id }) -join ",")
$line; Add-Content "$LOG\ledger.txt" $line
```

- [ ] If MS-D1 to MS-D3 don't give the expected IDs, **the data or analyzer differs from what I assumed**. Send me the output; don't continue.

**This is the baseline "legacy" behaviour: MS-D1 returns 8 documents, 6 of which are wrong.** The feature should shrink that to the right ones.

## 7.4 Through the agent (use **Block A** from Part 2, then A2)

For each test below: paste Block A with `$ID` and `$Q` changed to the row's values, then paste the three A2 lines. Example for MS-01: `$ID = "MS-01"` and `$Q = "On host msmtest-host, show controller logs from the last 24 hours that contain the words fan, off and rpm in any order."`

All questions name the host so only the test documents matter. The answer lists the log rows returned (`$res.execution.hits`); read their `Body` text.

For each, after Block A run:

```powershell
$res.execution.hits | ForEach-Object { $_ | ConvertTo-Json -Compress }
$res.query | ConvertTo-Json -Depth 12
$res.execution.metadata.text_search | ConvertTo-Json
```

| ID | Question | Expect rows (`Body`) | Expect in the DSL |
|---|---|---|---|
| MS-01 | `On host msmtest-host, show controller logs from the last 24 hours that contain the words fan, off and rpm in any order.` | **Fan 3 is off, RPM reading 0** first, then **Fan 3 is off**. Nothing else. | A `bool` with 3 `should` branches and `minimum_should_match: 2`; `text_search.source = default`; sort `_score` then `@timestamp`. |
| MS-02 | `On host msmtest-host, show controller logs from the last 24 hours with fans, overheated and critical.` | **fans overheating, status critical**, **Fan overheated**, **fan failure with overheating** | Word-form branches (e.g. `fan fans ...`); minimum 2 |
| MS-03 | `On host msmtest-host, show controller logs from the last 24 hours that contain fan and failure.` | **fan failure on blade 2**, **fan failure with overheating** | Both words required (2 of 2) |
| MS-04 | `On host msmtest-host, show controller logs from the last 24 hours that contain at least 2 of these words: fan, off, rpm.` | Same as MS-01 | `text_search.source = explicit`, minimum 2 |
| MS-05 | `On host msmtest-host, show controller logs from the last 24 hours that contain any of the words fan, off or rpm.` | The 8 documents from MS-D1 | `minimum_should_match: 1` |
| MS-06 | `On host msmtest-host, show controller logs from the last 24 hours about fan failure but not overheating.` | **fan failure on blade 2** only | `fan failure` thresholded, `overheating` inside `must_not` |
| MS-07 | `On host msmtest-host, show controller logs from the last 24 hours containing link-down, eth0/1 and x1000c0s0b0.` | **link-down on eth0/1 port**, **link down detected on x1000c0s0b0** | Identifiers as phrase branches |
| MS-08 | `On host msmtest-host, show controller logs from the last 24 hours that contain fan, off and rpm, but only the strongest match.` | d01 first | Ranking: most words first |

**Tick for each:**
- [ ] Rows returned = expected rows (no extras, none missing)
- [ ] DSL shows a threshold (not a bare `match`)
- [ ] Ordering: the row with **more** matching words appears first (MS-01 / MS-08)

**Interpret:**

| What you see | Meaning |
|---|---|
| MS-01 returns the 8 documents | The default threshold is **not** being applied through the live path (guard bypassed, or the model wrote `match_phrase`). **Send me `raw\MS-01.json`.** |
| MS-01 returns only d01 | Threshold too strict (3 of 3). Send me the DSL. |
| MS-03 returns nothing | Check the DSL: the model may have written a phrase `"fan failure"` that doesn't occur as a phrase. Phrase vs words is a model choice. |
| Model writes `match_phrase` for MS-01 | Not a minimum-match bug. Log it; the prompt may need a stronger instruction. |
| `text_search` missing from metadata | Metadata not surfaced. Log it. |

## 7.5 Turn the policy off and on (live proof the setting does something)

1. Stop the server, set `$env:OPENSEARCH_TEXT_DEFAULT_MSM_ENABLED = "false"`, restart.
2. Re-run **MS-01**.
3. **Expect:** now it returns the 8 documents (legacy behaviour) and `text_search` is absent or shows no default.
4. Set `$env:OPENSEARCH_TEXT_DEFAULT_MSM_ENABLED = "true"` and restart. MS-01 should be back to 2 documents.

Optional: set `$env:OPENSEARCH_TEXT_DEFAULT_MSM_RATIO = "0.5"`, restart, re-run MS-01, and log how the number of rows changes.

## 7.6 Does ranking work? (`OPENSEARCH_RANK_TEXT_MATCHES`)

- [ ] With the default (true), MS-01's first row is the **three-word** match.
- [ ] Set `$env:OPENSEARCH_RANK_TEXT_MATCHES = "false"`, restart, re-run MS-01: the order should now be newest first (the two rows have the same time, so just confirm the sort in `$res.query.sort` is by `@timestamp`).

## 7.7 Clean up

```powershell
Invoke-RestMethod -Method DELETE "$OS/controllerlog-msmtest-live"
```

**Log:** for each MS-, rows returned vs expected, threshold seen in the DSL, and whether the model used `match` or `match_phrase`.

---

## 7.8 The same test on your real simulator data (do this after 7.7)

The labelled test proves the feature on known answers. This proves it on your real logs, where there is no answer key, so OpenSearch itself, asked three ways, is the ground truth.

**R1. Pick three words that occur in your logs.**

```powershell
$b = '{ "size": 15, "_source": ["Body"], "sort": [ { "@timestamp": { "order": "desc" } } ], "query": { "range": { "@timestamp": { "gte": "now-24h" } } } }'
$o = Invoke-RestMethod -Method POST "$OS/controllerlog-*/_search" -ContentType "application/json" -Body $b
$o.hits.hits | ForEach-Object { $_._source.Body }
```

Good choices: some messages contain all three words, some one or two, some none. Candidates from your mentor manual: `i2c ioctl failed`, `LinkStatus Down`, `switches available`. The blocks below use `i2c`, `ioctl`, `failed`; replace them with yours if needed.

**R2. Ask OpenSearch directly three ways.** Each logs a total. Call them L (any word), M (at least 2), A (all 3). Expect **L >= M >= A**.

```powershell
$ID = "RT-1-any-word"
$body = '{ "size": 0, "track_total_hits": true, "query": { "bool": { "filter": [ { "range": { "@timestamp": { "gte": "now-24h", "lte": "now" } } }, { "match": { "Body": "i2c ioctl failed" } } ] } } }'
$o = Invoke-RestMethod -Method POST "$OS/controllerlog-*/_search" -ContentType "application/json" -Body $body
$line = "$ID | direct | total=" + $o.hits.total.value; $line; Add-Content "$LOG\ledger.txt" $line
```

```powershell
$ID = "RT-1-at-least-2"
$body = '{ "size": 0, "track_total_hits": true, "query": { "bool": { "filter": [ { "range": { "@timestamp": { "gte": "now-24h", "lte": "now" } } }, { "bool": { "should": [ {"match":{"Body":"i2c"}}, {"match":{"Body":"ioctl"}}, {"match":{"Body":"failed"}} ], "minimum_should_match": 2 } } ] } } }'
$o = Invoke-RestMethod -Method POST "$OS/controllerlog-*/_search" -ContentType "application/json" -Body $body
$line = "$ID | direct | total=" + $o.hits.total.value; $line; Add-Content "$LOG\ledger.txt" $line
```

```powershell
$ID = "RT-1-all-3"
$body = '{ "size": 0, "track_total_hits": true, "query": { "bool": { "filter": [ { "range": { "@timestamp": { "gte": "now-24h", "lte": "now" } } }, { "match": { "Body": { "query": "i2c ioctl failed", "operator": "and" } } } ] } } }'
$o = Invoke-RestMethod -Method POST "$OS/controllerlog-*/_search" -ContentType "application/json" -Body $body
$line = "$ID | direct | total=" + $o.hits.total.value; $line; Add-Content "$LOG\ledger.txt" $line
```

**R3. Ask the agent straight away** (the simulator keeps writing logs, so counts drift a little). Block A, then A2:

```powershell
$ID = "RT-1-agent"
$Q  = "Show controller logs from the last 24 hours that contain the words i2c, ioctl and failed in any order."
```

**R4. Read the result.**

| What you see | Meaning |
|---|---|
| Agent `hits` is about **M** (equal, or off by a few new logs) | Minimum-match works on real data |
| Agent `hits` is about **L** | The default threshold isn't applied on the live path |
| Agent `hits` is about **A** | Threshold too strict, or the model wrote an "all words" query |
| **L = M = A** | Your data has no partial matches for those words: choose different words and redo R2 |
| `text_search.source = default` and the DSL has `minimum_should_match` | The default policy fired |
| The DSL has `match_phrase` instead of word matches | The model chose a phrase: a prompt issue, not a threshold bug |

- [ ] The first rows returned contain **all three** words (relevance ranking puts best matches first).
- [ ] Repeat R2 and R3 once more with a second word set (for example `link`, `down`, `port`) and log L, M, A and the agent's `hits` as `RT-2`.

**Log:** in `SUMMARY.txt`, under Part 7: L, M, A, agent hits and whether the DSL used `match` or `match_phrase`, for RT-1 and RT-2.

---

## 7.9 MSM coverage across all 30 mentor questions (implicit and explicit)

Each mentor question that has free text gets two variants. **Implicit** = the system picks the threshold (use "about", "related to", "mentioning"). **Explicit** = the user states it ("at least N of", "any of", "all of"). Questions with no free text (structured filters, counts, group-bys, analyses) are marked n/a, because MSM only applies to words inside a message.

Phrasing rule: avoid "contain the words A, B and C" in an implicit question; the model reads it as **all** words and writes a strict AND.

| Q | Family | MSM applies? | Implicit variant (ID) | Explicit variant (ID) | Expected rows (by real message wording) |
|---|---|---|---|---|---|
| 1 | fabric | n/a: severity filter, grouped by switch | | | |
| 2 | fabric | n/a: count by field | | | |
| 3 | fabric | n/a: asks for distinct states | | | |
| 4 | fabric | **Yes** | **M04-I** `Which fabric ports were disabled because of excessive flapping?` | **M04-E** `Show fabric health events that match at least 2 of these conditions: link down, port disabled, excessive flapping.` | Only "Port disabled due to excessive flapping" events. Plain OR also returns the "Link down" events. M04-E verified live on 30 Nov: 3 rows |
| 5 | fabric | **Yes** (keep the port id out: with an id the model uses a structured port filter) | **M05-I** `Show fabric health recommendations about inspecting cable and optics.` | **M05-E** `Show fabric health recommendations that match at least 3 of these words: cable, optics, transceiver, replace.` | I: the "Inspect cable and optics ... Link down" recommendations, not the "Verify ... replace transceiver" ones. E: the "Verify cable and optics ... replace transceiver" events only |
| 6 | fabric | n/a: one exact identifier | | | |
| 7 | fabric | n/a: group by rack | | | |
| 8 | fabric | n/a: switch and severity filters | | | |
| 9 | fabric | n/a: recurrence analysis | | | |
| 10 | controller | n/a: severity filter | | | |
| 11 | controller | **Yes** | **M11-I** `Which controllers reported failed I2C ioctl calls, and on which bus numbers?` | **M11-E** `Show controller logs that match at least 2 of these words: i2c, ioctl, timeout.` | Both return the `i2c ioctl failed (rc = -1) for bus number: N` lines; plain OR returns the same. This row proves MSM **loses nothing** |
| 12 | controller | n/a: recurrence analysis | | | |
| 13 | controller | **Yes** | **M13-I** `Which hosts reported LinkStatus down on a port?` (the model may choose the exact phrase; rows stay right but `source` is `none`) | **M13-E** `Show controller logs that match at least 2 of these words: linkstatus, down, watchdog.` | The `Setting LinkStatus Down for jNpN` lines only. Plain OR also returns `Start port initialization watchdog` |
| 14 | controller | n/a: the signal is an n/m ratio computed by an analysis; words like "fewer" or "expected" never appear in logs | | | |
| 15 | controller | n/a: correlation analysis | | | |
| 16 | controller | n/a: group by service | | | |
| 17 | controller | **Yes** (host and service stay structured filters) | **M17-I** `Show hmpad errors about failed i2c ioctl calls for x1000c6s7b1.` | **M17-E** `Show hmpad logs for x1000c6s7b1 that match at least 3 of these words: failed, i2c, ioctl, bus.` | The i2c failure lines for that controller |
| 18 | controller | n/a: before/after analysis | | | |
| 19 | controller | **Yes** (CRON is excluded by service, not by a word: the log token is `cron:session`) | **M19-I** `Show controller logs about a session opened for a user.` | **M19-E** `Show controller logs that contain all of these words: session, opened, user.` | I (2 of 3): "session opened for user" **and** "session closed for user". E (all 3): "session opened" only. Shows the default is tolerant and explicit is strict |
| 20 | iLO | **Yes** | **M20-I** `Show iLO events about SSH login.` | **M20-E** `Show iLO events that match at least 2 of these words: ssh, browser, login.` | I: "SSH login" only (plain OR also returns "Browser login" and "SSH logout"). E: all login events (Browser login and SSH login), no logouts |
| 21 | iLO | n/a: one IP identifier | | | |
| 22 | iLO | **Yes** | **M22-I** `Show iLO events about browser login and logout.` | **M22-E** `Show iLO events that match at least 2 of these words: ssh, login, logout.` | I: "Browser login" and "Browser logout". E: "SSH login" and "SSH logout" |
| 23 | iLO | **Partly** (counts) | | **M23-E** run twice: `Show iLO events that contain all of these words: browser, login.` then `... all of these words: ssh, login.` | Two totals to compare. Your simulator has Browser and SSH events, not IPMI/RMCP |
| 24 | iLO | n/a: no baseline for "unusually" | | | |
| 25 | iLO | **Yes (false-positive protection)** | **M25-I** `Show iLO events about failed login attempts.` | **M25-E** `Show iLO events that match at least 2 of these words: failed, login, denied.` | **No rows.** Plain OR would return every *successful* login, which is wrong |
| 26 | iLO | n/a: needs a BMC name (declined) | | | |
| 27 | iLO | n/a: severity filter | | | |
| 28 | iLO | n/a: severity and repaired flags | | | |
| 29 | iLO | n/a: group by event code | | | |
| 30 | iLO | n/a: ingest-lag analysis | | | |

That is **10 questions with MSM variants** (9 with both an implicit and an explicit one, plus Q23 with two explicit asks), 19 asks in total. The expected rows come from the real message templates in your simulator, checked by simulation. Confirm each with the proof below.

**How to run each (12 s apart):**

```powershell
$ID = "M04-I"
$Q  = "Which fabric ports were disabled because of excessive flapping?"
# ... then paste the rest of Block A, then Block A2
```

**Pass rule for each row:**
- [ ] HTTP 200 and `status ok` (M25 may be `ok` with 0 rows or `unmapped`; both are correct).
- [ ] The returned rows equal the "Expected rows" column. None of the "plain OR would also return" rows appear.
- [ ] `text_search.source` is `default` for an `-I` row and `explicit` for an `-E` row. If it is `none` because the model wrote a phrase or an AND, log it; the rows can still be right.
- [ ] `ranked` is `true` when a threshold is present.

**Proof for any row** (the `words:` and `minimum:` the agent printed are what you plug in):

```powershell
$IDX   = "log_iml-*"                     # fabric: slingshot_crayfabrichealth-*   controller: controllerlog-*
$FIELD = "Message"                       # fabric: fields.Value                    controller: Body
$WORDS = @("ssh","login")                # the words the agent printed
$K     = 2                               # the minimum the agent printed
$time  = '{"range":{"@timestamp":{"gte":"now-24h","lte":"now"}}}'
$should = ($WORDS | ForEach-Object { '{"match":{"' + $FIELD + '":"' + $_ + '"}}' }) -join ","
$L = '{"size":0,"query":{"bool":{"filter":[' + $time + ',{"match":{"' + $FIELD + '":"' + ($WORDS -join " ") + '"}}]}}}'
$M = '{"size":3,"query":{"bool":{"filter":[' + $time + ',{"bool":{"should":[' + $should + '],"minimum_should_match":' + $K + '}}]}}}'
$A = '{"size":0,"query":{"bool":{"filter":[' + $time + ',{"match":{"' + $FIELD + '":{"query":"' + ($WORDS -join " ") + '","operator":"and"}}}]}}}'
OS $IDX $L     # plain OR: the old behaviour
OS $IDX $M     # at least K of the words: must equal the agent's total
OS $IDX $A     # all words
```

(This uses the repo's `OS` helper from `qa_helpers.ps1`. For phrase signals such as "link down", use `match_phrase` instead of `match` in `$should`. Easiest check of all: run `Recheck` right after the question.)

**If L equals M** the data has no partial matches for that wording: the row proves nothing, so note it and pick another word set.

**Log:** for each row: HTTP, `status`, `source`, rows returned vs expected, L / M / A totals.

---

# PART 8: Caches

Run with **caches on**. Stop the server, then in Terminal 1:

```powershell
$env:OPENSEARCH_RESULT_CACHE_ENABLED = "true"
$env:OPENSEARCH_QUERY_PLAN_CACHE_ENABLED = "true"
$env:OPENSEARCH_RESULT_CACHE_TTL_SECONDS = "60"     # your .env says 300; this makes CA-08 testable in about a minute
```

Restart. After each step look at the counters:

```powershell
(Invoke-RestMethod "$AGENT/api/v1/opensearch/status") | Select-Object result_cache, query_plan_cache | ConvertTo-Json -Depth 6
```

| ID | Step (Block A) | Expect |
|---|---|---|
| CA-01 | Ask OS-02 twice in a row | 2nd answer much faster; `$res.execution.metadata.result_cache` shows a hit |
| CA-02 | Ask `Show iLO events about browser login.` then the **paraphrase** `List iLO events related to browser login.` | The paraphrase **reuses** the stored plan (a default-threshold query is reusable). In your first run the test used a strict AND query, so it never exercised this path |
| CA-02b | Ask `Show iLO events about browser login.` then `Show iLO events about ssh login.` | **No** reuse: a different content word is a different question |
| CA-03 | Ask `Show iLO events that contain at least 2 of these words: ssh, login, overheating.` then `List iLO events that have at least 2 of these words: ssh, login, overheating.` | The paraphrase does **not** reuse (an explicit threshold is exact-wording-only) |
| CA-04 | Ask `which one of the hosts reported errors` and `show at least 5 errors` | Neither is treated as a minimum-match question |
| CA-05 | Ask OS-02, then `Invoke-RestMethod -Method POST "$AGENT/api/v1/admin/reload-skill"`, then OS-02 again | Cache cleared, fresh answer (no hit) |
| CA-06 | Stop server, set `$env:OPENSEARCH_TEXT_DEFAULT_MSM_RATIO = "0.5"`, restart, ask CA-02 again | **No** reuse of the earlier stored entry (policy change invalidates) |
| CA-07 | Ask a Prometheus question (PR-01) then check status | OpenSearch cache counters did not move |
| CA-08 | Ask OS-02, wait 70 seconds, ask again | Answer cache expired (TTL 60 s), so it recomputes |

**Log:** per step: hit/miss and seconds. **STOP** if a stale or wrong answer is served.

---

# PART 9: Gemini transport and the thinking budget (C1)

## 9.1 Thinking-budget comparison (correctness matters, not just speed)

Run the same **8 questions** at each setting: OS-01, OS-02, OS-05, OS-10, OS-14, OS-18, OS-24, OS-29.

| Setting in Terminal 1 (then restart) | Run label |
|---|---|
| `Remove-Item Env:GEMINI_GENERATOR_THINKING_BUDGET` | `TH-unset` |
| `$env:GEMINI_GENERATOR_THINKING_BUDGET = "0"` | `TH-0` |
| `$env:GEMINI_GENERATOR_THINKING_BUDGET = "512"` | `TH-512` |
| `$env:GEMINI_GENERATOR_THINKING_BUDGET = "2048"` | `TH-2048` |

For each run, use Block A with `$ID = "TH-512-OS-24"` (label, then question ID) and fill this table:

| Setting | Questions answered `ok` (of 8) | Guard rejections | HTTP 502s | Median seconds |
|---|---|---|---|---|
| unset | | | | |
| 0 | | | | |
| 512 | | | | |
| 2048 | | | | |

**Also log**, for OS-24 and OS-29, whether the typo (`by_event__code`, or a `terms` body with the field name as key) appears at each setting. This tells us whether turning thinking off hurts correctness.

## 9.2 Failure injection (each one: stop server, set, restart, run Block A once, then restore)

| ID | Setting | Question | Expect (after the fixes) |
|---|---|---|---|
| TH-A | `$env:GEMINI_API_KEY = "bad-key"` | OS-01 | **Fast** clean error (HTTP 502 with a specific message about the API key), no 30 s of retries |
| TH-B | `$env:GEMINI_HTTP_TIMEOUT_SECONDS = "10"` (Gemini rejects anything below 10 s with "deadline too short", so 1 does not test a timeout) | OS-01 | Normal answer. Setting `"1"` gives the clean "deadline too short" error, which is correct |
| TH-C | `$env:GEMINI_GENERATOR_MAX_OUTPUT_TOKENS = "50"` | OS-10 | A failure (the answer is cut off; look for `JSONDecodeError`). A repair does **not** run for transport or truncation errors |
| TH-D | `$env:GEMINI_GENERATOR_MAX_OUTPUT_TOKENS = "32768"` | OS-10 | Passes: truncation was the cause in TH-C |
| TH-E | `$env:OPENSEARCH_URL = "http://localhost:9999"` | OS-01 | HTTP 200 with **`status: datasource_unavailable`** (not `unmapped`, not `ok`), with an explanation |
| TH-F | `docker stop prom-simulator-opensearch-1` | OS-01 | HTTP 200 with **`status: execution_failed`**, reason `endpoint_unreachable`, the generated query still shown, nothing cached. Then `docker start prom-simulator-opensearch-1`, wait 30 s, ask again: `ok` |
| TH-G | (only if it happens naturally) a Gemini 429 | any | HTTP **429** with a `Retry-After` header and a message. Short delays (20 s or less) are waited out automatically and the answer still succeeds |
| TH-H | none (look at saved answers) | | `Select-String '"repaired"' "$LOG\raw\*.json"` lists answers the system repaired once. Log how many |

`docker ps` shows the container name. **Log:** HTTP code, seconds, and the last 10 lines of `server.log` for each.

---

# PART 10: Latency (C0 timings, C2 prompt, C3 background cache writes, C5 client)

Caches **off** (baseline config). For each configuration, ask **OS-02 ten times** with Block A (press Up-arrow then Enter), changing `$ID` to `LT-base-01` … `LT-base-10`, and for each one run:

```powershell
$res.execution.metadata.timings | ConvertTo-Json
```

Write the numbers in this table (copy from the JSON):

| Run | total_ms | router_ms | generator_ms | guard_ms | search_client_ms | opensearch_took_ms | cache_store_ms |
|---|---|---|---|---|---|---|---|
| 1 | | | | | | | |
| … | | | | | | | |

**Configurations to repeat the 10 runs on** (each needs a server restart):

| Label | Setting |
|---|---|
| `LT-base` | baseline |
| `LT-think512` | `GEMINI_GENERATOR_THINKING_BUDGET=512` |
| `LT-fast` | `OPENSEARCH_ROUTER_FASTPATH=true`, and ask `Show 10 controller logs from the last 6 hours` instead of OS-02 |
| `LT-cache` | caches on (Part 8), ask OS-02 twice; log the 2nd |

**Check:**
- [ ] `generator_ms` is the biggest number (that is the LLM). If `opensearch_took_ms` is the biggest, tell me.
- [ ] `total_ms` is about the sum of the stages, not much more (no hidden waiting).
- [ ] `cache_store_ms` is tiny: cache writes are now in the background.
- [ ] Compare **prompt size**: the Generator prompt for OpenSearch should be around 7k tokens, not 19k. If you have the old checkout, run the same question there and compare `generator_ms`.
- [ ] If you have the old baseline folder, repeat `LT-base` there and note the old medians.

---

# PART 11: Field catalog, concurrency, fast path, retry chain

## 11.1 Field catalog behaviour (C4)

```powershell
(Invoke-RestMethod "$AGENT/api/v1/opensearch/status").field_catalogs | ConvertTo-Json -Depth 8
```

- [ ] **FC-01** Right after server start, all three families show a usable catalog (it should be pre-warmed).
- [ ] **FC-02** Set `$env:OPENSEARCH_FIELD_CATALOG_TTL_SECONDS = "20"`, restart. Ask OS-01, wait 30 seconds, ask OS-01 again. **Expect:** the second answer is **not slower** (it serves the old catalog while refreshing in the background). Check `server.log` for exactly one refresh per family.
- [ ] **FC-03** `docker stop` OpenSearch, wait for the TTL, ask OS-01. **Expect:** a clean failure after the stale window, never a hang. Start it again.

## 11.2 Concurrency burst (10 simultaneous requests: one command)

```powershell
1..10 | ForEach-Object { Start-Job -ScriptBlock { Invoke-RestMethod -Method POST -Uri "http://localhost:8100/api/v1/query" -ContentType "application/json" -Body '{"question":"How many CRITICAL events occurred per switch?"}' -TimeoutSec 240 } } | Wait-Job | Receive-Job | ForEach-Object { $_.result.status }
```

(Change `8100` if your port differs.)

- [ ] **FC-04** Ten `ok` answers, no errors in `server.log` (`Select-String "Traceback|ERROR" "$LOG\server.log"`).
- [ ] A few `429` rate-limit answers from Gemini are not a code failure. Log the count.

## 11.3 Fast-path routing (C6)

Stop the server, `$env:OPENSEARCH_ROUTER_FASTPATH = "true"`, restart.

| ID | Question | Expect |
|---|---|---|
| FC-05 | `Show 10 controller logs from the last 6 hours` | `router_ms` empty or 0 in timings (Router skipped) |
| FC-06 | `Show controller logs containing 'fan'` | Router skipped |
| FC-07 | `Which controllers reported errors in the last 24 hours?` | Router **used** (not a simple read) |
| FC-08 | `What is the CPU utilization on node-00?` | Router used, answer unchanged (Prometheus is never fast-pathed) |
| FC-09 | `Create an alert if CPU usage on node-01 exceeds 90% for 5 minutes.` | Router used |

## 11.4 Retry chain (C7)

- [ ] **FC-10** For OpenSearch-only questions (OS-01, OS-10, OS-14), `server.log` shows **one** Generator call per question and no "Level 2" or "Level 3" fallback lines:

```powershell
Select-String "Level 2|Level 3|Level-2|Level-3" "$LOG\server.log"
```

**Log:** any match for an OpenSearch question.

---

# PART 12: Grafana alerts

**Warning:** this really creates rules in Grafana. Use a **test Grafana** only. Everything created here is deleted at the end.

## 12.0 You have no Grafana running; start a throwaway one (about 10 minutes)

Your `docker ps` list has no Grafana. Skip this section if you already have a **test** Grafana on port 3000.

```powershell
docker run -d --name grafana-test -p 3000:3000 grafana/grafana:latest
Start-Sleep 20
Invoke-RestMethod "http://localhost:3000/api/health"
```

**Expect:** `database: ok`. (Docker stores images on your D drive; that does not matter.) The login is `admin` / `admin` and it may ask you to change the password; you can skip it.

Create a service account, a token, a folder and a Prometheus data source, all by command:

```powershell
$GRAF = "http://localhost:3000"
$basic = @{ Authorization = "Basic " + [Convert]::ToBase64String([Text.Encoding]::ASCII.GetBytes("admin:admin")) }

# 1. service account (Admin, because the alert-rule provisioning API can refuse lower roles; fine on a throwaway Grafana)
$sa = Invoke-RestMethod -Method POST "$GRAF/api/serviceaccounts" -Headers $basic -ContentType "application/json" -Body '{"name":"agent-test","role":"Admin"}'
# 2. token for it
$tk = Invoke-RestMethod -Method POST "$GRAF/api/serviceaccounts/$($sa.id)/tokens" -Headers $basic -ContentType "application/json" -Body '{"name":"agent-test-token"}'
$GTOKEN = $tk.key
# 3. folder
$fd = Invoke-RestMethod -Method POST "$GRAF/api/folders" -Headers $basic -ContentType "application/json" -Body '{"title":"agent-test-alerts"}'
# 4. Prometheus data source (Docker Desktop reaches your PC at host.docker.internal)
$ds = Invoke-RestMethod -Method POST "$GRAF/api/datasources" -Headers $basic -ContentType "application/json" -Body '{"name":"prom-test","type":"prometheus","access":"proxy","url":"http://host.docker.internal:9090","isDefault":true}'

"FOLDER_UID     = " + $fd.uid
"DATASOURCE_UID = " + $ds.datasource.uid
"TOKEN          = " + $GTOKEN
```

**Write down the three values.** They go into Terminal 1 in 12.1. **Never upload or paste the TOKEN line.**

If the data source call fails with "already exists" or a type error, open `http://127.0.0.1:3000` in the browser, add Prometheus under Connections > Data sources with URL `http://host.docker.internal:9090`, and copy its UID from the address bar (`/connections/datasources/edit/<UID>`).

## 12.1 Prerequisites

Stop the server and set (Terminal 1):

```powershell
$env:ALERT_RULE_CREATION_ENABLED = "true"
$env:GRAFANA_URL = "http://localhost:3000"
$env:GRAFANA_SERVICE_ACCOUNT_TOKEN = "PASTE-TOKEN"      # never send this line to me
$env:GRAFANA_DEFAULT_FOLDER_UID = "PASTE-FOLDER-UID"
$env:GRAFANA_DEFAULT_DATASOURCE_UID = "PASTE-PROMETHEUS-DATASOURCE-UID"
```

Restart the server. In Terminal 2:

```powershell
# $GTOKEN is already set if you did 12.0 in this terminal; otherwise: $GTOKEN = "PASTE-TOKEN"
$H = @{ Authorization = "Bearer $GTOKEN" }
Invoke-RestMethod "$GRAF/api/health"
Invoke-RestMethod "$GRAF/api/folders" -Headers $H | Select-Object uid, title
Invoke-RestMethod "$GRAF/api/datasources" -Headers $H | Select-Object uid, name, type
& $PY scripts\smoke_test_grafana.py 2>&1 | Tee-Object "$LOG\smoke_grafana.txt"
```

- [ ] **AL-00** Grafana healthy; the folder and datasource UIDs you set exist; the smoke test passes. **STOP** otherwise.

## 12.2 Proposal tests (Block A; the status should be what's listed)

| ID | Question | Expect |
|---|---|---|
| AL-01 | `Create an alert if CPU usage on node-01 exceeds 90% for 5 minutes.` | `status = alert_rule_proposed`; a `session_id` is returned; **nothing created in Grafana yet** |
| AL-02 | `Alert me if GPU temperature gets too high.` | `declined`, `parameter_requires_clarification` (no threshold given) |
| AL-03 | `Create an alert if double-bit ECC error volume on GPU 0 goes above 5, for 10 minutes.` | `alert_rule_proposed` |
| AL-04 | `Create an alert if the GPU has been power-throttled for more than 30 seconds.` | `unsupported_metric` |
| AL-05 | `Silence the CPU alert on node-1.` | `out_of_scope_action` |
| AL-06 | `Delete the alert rule for low disk space.` | `out_of_scope_action` |
| AL-07 | `Turn off the GPU temperature alert, then set up a new one for 85°C instead.` | `out_of_scope_action` for the whole request |

After **AL-01** and **AL-03**, check the proposal contents:

```powershell
$res.alert_rule | ConvertTo-Json -Depth 10
```

- [ ] `comparison.operator` is `>`, `threshold` is exactly `90` (AL-01) or `5` (AL-03)
- [ ] `for_duration` is exactly `5m` (AL-01) or `10m` (AL-03)
- [ ] `condition_query` is built from the real metric and scoped to the right node/GPU
- [ ] Grafana still has **no** new rule:

```powershell
Invoke-RestMethod "$GRAF/api/v1/provisioning/alert-rules" -Headers $H | Select-Object uid, title
```

## 12.3 Confirm, discard, and failure paths

Right after AL-01, in the same terminal where `$r` holds that answer:

```powershell
$sid = $r.session_id
$c = Invoke-RestMethod -Method POST "$AGENT/api/v1/alerts/confirm" -ContentType "application/json" -Body (@{ session_id = $sid; confirm = $true } | ConvertTo-Json)
$c | ConvertTo-Json
```

- [ ] **AL-08** Returns `status = created`, a `rule_uid` and a `deeplink`. The rule now appears in Grafana (list command above) with the proposed title, threshold, and duration.

```powershell
$uid = $c.rule_uid
```

| ID | Step | Expect |
|---|---|---|
| AL-09 | Run the confirm command again with the **same** `$sid` | HTTP **409** (no pending proposal) |
| AL-10 | Ask AL-03 again, then confirm with `confirm = $false` | `status = discarded`, nothing created |
| AL-11 | Confirm with a fake session id: `session_id = "s-does-not-exist"` | HTTP **410** |
| AL-12 | Ask AL-01 again (same title as an existing rule), then confirm | HTTP **409 conflict** |
| AL-13 | Stop the server, set `$env:ALERT_RULE_CREATION_ENABLED = "false"`, restart, ask `Create an alert if CPU usage exceeds 90%.` | `out_of_scope_action` |
| AL-14 | Ask AL-01 with the flag on, **then** turn the flag off and restart, and confirm | HTTP **403** (disabled) |
| AL-15 | Set a wrong token in `GRAFANA_SERVICE_ACCOUNT_TOKEN`, restart, propose and confirm | A configuration/permission error, **proposal kept** so you can confirm again after fixing |

**In Block A format for error tests, a failed confirm shows its HTTP code with:**

```powershell
try { Invoke-RestMethod -Method POST "$AGENT/api/v1/alerts/confirm" -ContentType "application/json" -Body (@{ session_id = $sid; confirm = $true } | ConvertTo-Json) } catch { $_.Exception.Response.StatusCode.value__; $_.ErrorDetails.Message }
```

## 12.4 Clean up every rule you created

```powershell
Invoke-RestMethod -Method DELETE "$GRAF/api/v1/provisioning/alert-rules/$uid" -Headers $H
Invoke-RestMethod "$GRAF/api/v1/provisioning/alert-rules" -Headers $H | Select-Object uid, title
```

Repeat for every `uid` of rules created during this part.

---

# PART 13: Package and upload (do this after Round 1 and again after Round 2)

## 13.1 Fill in the summary sheet (5 minutes)

Create `$LOG\SUMMARY.txt` with `notepad "$LOG\SUMMARY.txt"`, paste this, and fill it in:

```
ROUND: 1 or 2
Date/time:
Branch and commit (from 00_version.txt):
Patch applied (yes/no):
Gemini route (AI Studio key or Vertex), model name:
GEMINI_GENERATOR_THINKING_BUDGET in .env:

PART 3  pytest full:            ___ passed / ___ failed      (expect 2329 passed / 0 failed, 6 skipped)
PART 3  failing files, if any:
PART 4  smoke gemini / prom / opensearch:   pass or fail
PART 5  Prometheus PR-01..PR-13:   ___ matched expectation of 13
PART 6  OpenSearch:  questions run ___ ; HTTP 200 ___ ; status ok ___
        questions with HTTP 502:
        OS-24 failed ___ of 3 runs
PART 7  Minimum-match MS-01..MS-08: rows correct ___ / 8
PART 7.9 MSM matrix M04..M25: rows correct ___ / 19  (list the failing IDs)
        MS-01 returned (list the Body texts):
        model used match or match_phrase for MS-01:
PART 8  caches CA-01..CA-08:   ___ matched
PART 9  thinking table (copy it)
        TH-A..TH-F results
PART 10 latency medians: base ___ s, think512 ___ s, fast ___ s, cache ___ s
PART 11 FC-01..FC-10:   ___ matched
PART 12 alerts AL-00..AL-15:   ___ matched
Fixes I applied from the "If you see X, do Y" table:
Anything surprising:
```

## 13.2 Build ONE evidence file

This joins every failure capture and the minimum-match raw answers into a single file:

```powershell
Get-Content "$LOG\fail_*.txt" -ErrorAction SilentlyContinue | Out-File "$LOG\EVIDENCE.txt"
Get-ChildItem "$LOG\raw\MS-*.json","$LOG\raw\OS-24*.json","$LOG\raw\OS-29*.json" -ErrorAction SilentlyContinue | ForEach-Object { "`n===== " + $_.Name + " ====="; Get-Content $_.FullName } | Out-File -Append "$LOG\EVIDENCE.txt"
Get-ChildItem "$LOG\EVIDENCE.txt","$LOG\SUMMARY.txt","$LOG\ledger.txt","$LOG\pytest_full.txt" | Select-Object Name, Length
```

**Expect:** four files listed with sizes. If `EVIDENCE.txt` is very large (over about 1 MB), upload only the failing questions' parts; open it in Notepad and delete the rest.

## 13.3 Check for secrets, then upload

- [ ] Open `server.log` in Notepad, search for `key`, `token`, `password`, and delete any line containing a real secret. (`server.log` is optional; upload it only if asked.)
- [ ] `EVIDENCE.txt` and `ledger.txt` contain log rows from your **test** OpenSearch only (users and IPs are masked by default).
- [ ] You did **not** paste the Grafana TOKEN anywhere.

**Upload these four files to the chat, in one message, as attachments (not pasted text):**

1. `SUMMARY.txt`
2. `ledger.txt`
3. `pytest_full.txt`
4. `EVIDENCE.txt`

That is all I need. If a file is too large, tell me and I'll say which part to cut.

---

## If you see X, do Y (self-serve fixes)

| If you see | It probably means | Do this |
|---|---|---|
| `pytest` shows **exactly 2** failures about the Prometheus plan cache or a catalog mock | Your `.env` leaked into the tests | Confirm `.env` was renamed to `.env.bak` during the run; rerun. Put `.env` back afterwards (`Rename-Item .env.bak .env`) |
| `pytest` shows any other failure | Real problem | Note the file name in `SUMMARY.txt` and continue; I need the output |
| `git branch --show-current` is not `fix/live-findings-2711` | You are testing old code | `git checkout fix/live-findings-2711`, restart the server (the patch is already inside this branch) |
| HTTP 502 and `INVALID_ARGUMENT` in the server log | The model rejects the thinking budget and the fallback isn't active | Make sure you **restarted the server after** applying the patch. Still 502? Set `$env:GEMINI_GENERATOR_THINKING_BUDGET = ""` in Terminal 1, restart, rerun, and note it (this is your friend's workaround) |
| HTTP 502 and `JSONDecodeError` or "Unterminated" in the server log | The model's answer was cut off (token cap) | Run TH-C then TH-D (Part 9.2). If TH-D fixes it, put `$env:GEMINI_GENERATOR_MAX_OUTPUT_TOKENS = "32768"` in Terminal 1, restart, and continue |
| HTTP **429** with a `Retry-After` header | Gemini rate limit (handled) | Wait that many seconds, rerun once. Keep 12 s between questions |
| HTTP 502 and `RESOURCE_EXHAUSTED` in the log | An old build, or the quota is exhausted for the day | Check you are on the new branch; otherwise wait a minute |
| `status = execution_failed` | OpenSearch or Prometheus could not be reached | `docker ps`, start the container, wait 30 s, ask again |
| `status = datasource_unavailable` | Field discovery could not reach OpenSearch | Same as above; also check `OPENSEARCH_URL` |
| `words:` shows `overheat, overheated, ...` or `port disable` | Known display issue: labels lose your original words | Log it; the rows are correct |
| Scores differ for identical messages | Relevance scores depend on per-index statistics | Log it; expected until deterministic scoring is added |
| HTTP 502 and "timed out" | Gemini or OpenSearch slow | Rerun once. If it repeats, note which question |
| `status = validation_failed` | The model slipped twice (the system already retried once) | Log the question and the explanation text; rerun once |
| MS-01 returns the 8 documents instead of 2 | The default threshold isn't active on the live path | Check 1.4b (`OPENSEARCH_TEXT_DEFAULT_MSM_ENABLED`), restart, rerun. Still 8? Include `raw\MS-01.json` in EVIDENCE |
| MS-01 returns 2 documents but the DSL uses `match_phrase` | The model chose a phrase, not the words | Log it. It is a prompt issue, not a threshold bug |
| MS-01 returns only `Fan 3 is off, RPM reading 0` | Threshold too strict | Log it. Try Part 7.5 with ratio `0.5` and note the difference |
| CA-03 reuses a paraphrase | Explicit threshold leaking into the semantic cache | Log it with the two questions |
| `router_ms` is empty in FC-07 | Fast path too eager | Log the question |
| AL-14 returns HTTP 200 | The alert flag isn't re-checked on confirm (a safety bug) | Log it, and delete the rule it created (12.4) |
| `Invoke-RestMethod` says "connection refused" on `$AGENT` | The server stopped or is on another port | Look at Terminal 1; restart with 1.2 |
| `docker` command fails | Docker Desktop is not running | Start Docker Desktop and wait one minute |
| Terminal 1 froze | You clicked inside it | Press `Enter` in Terminal 1 |

## What each result tells me (for reference only)

| Result | Meaning |
|---|---|
| 502 + `INVALID_ARGUMENT`, fixed by the patch | The fallback bug was real and is fixed |
| 502 + `JSONDecodeError`, TH-C reproduces and TH-D fixes | Output truncation: raise the token cap |
| OS-24 or OS-29 fails or has typos mostly at budget 0 | Thinking off lowers query reliability: choose a higher budget |
| OS-24 still fails after the repair retry | The model needs a better example for that aggregation |
| MS-01 returns 8 rows | The minimum-match default isn't applied on the live path |
