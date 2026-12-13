Defines the scope of Slingshot telemetry in the shared Prometheus catalog.

## Quick Facts

- **Data source** Prometheus
- **Covers** Port congestion observations associated with the full fabric port identifier.
- **Domain reference** [Congestion](congestion.md)

## Trigger Examples

- “Show congestion readings on this Slingshot port.”
- “Was the port congested in the five minutes before the event?”

## Do Not Use

- Port-state records and event occurrence times belong in [OpenSearch port-state logs](../opensearch-logs/slingshot-portstate.md).
- Job intervals and outcomes belong in [OpenSearch job records](../opensearch-logs/slurm-jobs.md).
- Return `unmapped` for measurements outside the registered sources.

## Derived / Composed Measurements

> No derived/composed measurements are currently defined for this exporter.

## Exporter Fundamentals

The available congestion evidence is stored per fabric port. Confirm the metric and label paths from the running Prometheus inventory. Use the domain reference for the measurement, threshold, and unit provenance.

## Guardrails

Use a full port identifier to scope individual-port queries. Preserve the distinctions between returned series.
