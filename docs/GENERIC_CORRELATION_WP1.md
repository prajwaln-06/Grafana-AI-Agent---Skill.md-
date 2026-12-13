# WP1 OpenSearch registry and cache impact

The shared registry now includes the port-state and job families. The plan cache still sends a paraphrased request to the Router when another enabled family can ground the entities in the question. It checks entity names and aliases for safe reuse. It does not compare the meaning of the request with another family's documented capabilities.

## WP1-CACHE-01

The new port-state family can ground `switch`, and the job family can ground `location` through its location field. That is enough to block semantic reuse even when the question explicitly requests heartbeat evidence. Fabric health is the registered source for those heartbeats. The resulting miss is a performance regression. The Router still receives the question and can select the fabric-health reference.

A follow-up could make cache compatibility depend on registry-owned evidence capabilities as well as entity fields. A plan explicitly about heartbeat evidence could then be reused when the candidate families are known to lack that capability, while ambiguous questions would still fall back to the Router. Keep the current fail-closed behavior when capability evidence is missing. WP1 keeps the cache implementation intact.

## Before and after

Each row covers one of the 14 failing test cases. All 14 previously allowed semantic reuse and now miss. Lookup-only tests assess the cache decision. End-to-end tests exercise the pipeline fallback and the subsequent OpenSearch execution.

| Existing test case | Incoming question | Classification and reason | Before → WP1 |
|---|---|---|---|
| `test_equivalent_reworded_question_hits_semantically_and_still_executes` | Which switches are not reporting heartbeats? | Specific. The explicit heartbeat evidence belongs to fabric health. | Hit → miss, WP1-CACHE-01 |
| `test_a_sibling_that_cannot_ground_the_entities_does_not_block_semantic_reuse` | Which switches are not reporting heartbeats? | Specific. The synthetic sibling lacks the entity and the new port-state source has switches but no heartbeat evidence. | Hit → miss, WP1-CACHE-01 |
| `test_pattern_ambiguity_rules`, shared-registry heartbeat control | Which switches are not reporting heartbeats? | Specific. The port-state source shares the entity only. | Hit → miss, WP1-CACHE-01 |
| `test_aliases_declared_by_other_patterns_are_inspected`, fabric alias only | Which nodes are silent? | Ambiguous. Silence could mean missing telemetry, missing logs, or missing heartbeats. The stored alias does not resolve which source the user means. | Hit → Router fallback |
| Same test, fabric and controller aliases agree | Which nodes are silent? | Ambiguous. Agreeing aliases can map the entity to a switch without choosing an evidence source. | Hit → Router fallback |
| Same test, unrelated controller alias | Which nodes are silent? | Ambiguous. The unrelated alias changes neither the wording nor the evidence ambiguity. | Hit → Router fallback |
| `test_the_stored_patterns_alias_cannot_make_a_question_look_unambiguous`, node alias case | Which nodes are silent? | Ambiguous. Mapping `node` to `switch` in one family still leaves the signal unspecified. | Hit → Router fallback |
| `test_semantic_reuse_still_works_when_no_competitor_can_own_the_question` | Which switches are not reporting heartbeats? | Specific. Heartbeats select fabric health even though port-state covers switches. | Hit → miss, WP1-CACHE-01 |
| `test_documented_questions_that_keep_semantic_reuse`, stopped heartbeats | Which switches have stopped sending heartbeats? | Specific. The requested signal is a heartbeat. | Hit → miss, WP1-CACHE-01 |
| Same test, silent | Which switches are silent? | Ambiguous. The question can refer to missing health reports or a lack of port activity. | Hit → Router fallback |
| Same test, gone quiet | Which switches have gone quiet in the past 1 day? | Ambiguous. The supplied window leaves the signal unspecified. | Hit → Router fallback |
| Same test, recurring faults | Which locations have recurring faults? | Ambiguous. Neither the facility nor the event family is specified. Fabric faults and recurrent hardware events are distinct sources. | Hit → Router fallback |
| Same test, locations and heartbeats | Which locations have stopped sending heartbeats? | Specific. Job rows have a location field but carry no heartbeat evidence. | Hit → miss, WP1-CACHE-01 |
| Same test, recurring heartbeat problems | Which switches have recurring heartbeat problems? | Specific. Repetition changes the analysis, while the requested signal remains a heartbeat. | Hit → miss, WP1-CACHE-01 |

The rack-qualified heartbeat example remains unambiguous in the shared registry. An exact repeat of a saved question remains eligible for the existing exact-match path.

## Registry test changes

| Initially failing test | Assertion or fixture change |
|---|---|
| `test_packaged_registry_analyses_load_and_are_all_unverified` | Assert the exact analysis list for all families, including the two new families with empty lists. The verification-status assertion stays in place. |
| `test_registry_reload_picks_up_an_edit_and_reports_a_broken_one` | Compare the exact list with the enabled entries in the mutated registry file. The disabled family and corrupt-file checks stay in place. |
| `test_every_opensearch_row_points_at_a_file_that_exists` | Replace the fixed count with exact equality to the set of enabled registry references plus the two shared references. Check that each target file exists. |
| `test_opensearch_status_endpoint_reports_registry_limits_and_caches` | Check the exact set of registered family IDs. Keep the limits, analysis metadata, and no-discovery checks. |
| `test_startup_readiness_log_reports_a_broken_registry` | Check the startup message against both the actual enabled count and the exact family list. Keep the broken-registry assertion. |
| `test_main_rows_end_to_end_prints_names_and_counts_only` | Add synthetic mappings for the two new families and give the mock rows distinct identities. Assert two rows for each enabled family, with the original output and privacy assertions. |
| `test_main_queries_behaviour_is_unchanged_and_runs_no_rows` | Use the expanded mapping fixture and assert exactly one zero-size count request per enabled index. Keep the check for count-only output. |
