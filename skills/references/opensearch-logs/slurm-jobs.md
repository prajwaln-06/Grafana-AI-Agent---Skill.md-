Defines the Slurm job index family (`pattern_id: slurm_jobs`) used by the dedicated
`event_correlation` workflow (`app/event_correlation/`).

## Quick Facts

- **Parent domain:** opensearch-logs ([overview.md](overview.md))
- **`pattern_id`:** `slurm_jobs` (index pattern `slurm_jobs-*`, resolved by the registry)
- **Fields:** `server_name`, `job_id`, `job_name`, `nodes_assigned`, `geoname`,
  `geolocation`, `start_time`, `end_time`, `job_state`, `exit_code`,
  `@timestamp` (display only)
- **Job identity:** `(server_name, job_id)`. Job pipelines write one document per
  node location (`geoname`) and repeat the full `nodes_assigned` list, so several
  documents can describe one job.
- **Overlap rule:** a job overlaps an event when `start_time <= EventTimestamp < end_time`
  (UTC), evaluated in Python.

## Scope

This family is registered for the [correlation skill](../event-correlation.md).
The workflow resolves the lookup keys from the selected event's time-valid
topology mapping.

## Job query generation

Return an OpenSearch body with `track_total_hits: true`, the supplied `size`,
`_source` set to the supplied `projection` in order, and
`"sort": [{"<resolved start_time path>": {"order": "asc"}}]`. Use `"query": {"bool": {"filter": [...]}}`
with one `term` per supplied `required_values` entry using its resolved
`exact_match` path. Add two `range` clauses using the resolved date fields:
`start_time` with `lte: event_time` and `end_time` with `gt: event_time`.
Use these four clauses as the complete filter. The executor checks the exact
total and the evidence evaluator verifies each actual job interval.

The records carry no cluster field; cluster scope is dataset metadata.
