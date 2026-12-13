# Event correlation using the shared query pipeline

A compound investigation uses the LLM Router to assign each lookup to its
source. The LLM Generator writes a normal query for each lookup. When the
question leaves a required value unstated, the dependent Generator receives
executed evidence from the declared source link. The same Validator and
Executor used for ordinary questions check and execute the reads.

| Lookup | Source and scope |
|---|---|
| Edge link-down event | OpenSearch `slingshot_portstate`, filtered by occurrence time, edge type, link-down state, and supplied selectors |
| Running jobs | OpenSearch `slurm_jobs-*`, filtered by the event neighbor's linked geoname and the half-open job interval |
| Port congestion | Prometheus, with the full event port as `location` and a five-minute window ending at the occurrence instant |

A job overlap supports potential impact. Source evidence for failure,
slowdown, or causation must come from additional observations. The congestion
comparison uses the exercise threshold of strictly greater than `75` and
retains each returned series. Empty results from the threshold query leave
sample availability unknown.

Each intent carries its ask, reference, query, `executed`, `execution_status`,
and the reference's Interpretation. Actual rows and series are in `execution`.
See the [manual simulator checks](CORRELATION_DEMO_TEST.md) and the
[skill extension guidance](../skills/EXTENDING.md#adding-a-new-cross-source-question).
