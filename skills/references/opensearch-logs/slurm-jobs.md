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

Queried only by the event-correlation workflow with deterministic, Python-built
queries; not listed in the SKILL.md routing table. The registered time field
`start_time` is nominal: the workflow filters on `start_time` and `end_time`
directly, so the registry's generic window cap does not apply to it.

The records carry no cluster field; cluster scope is dataset metadata.
