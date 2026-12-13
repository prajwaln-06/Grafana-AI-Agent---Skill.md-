# Generic correlation implementation plan

| Package | Scope |
|---|---|
| WP1 | Shared OpenSearch families and registry-defined row identity. Complete at `868a221`. |
| WP2 | Congestion metric reference and catalog entry with verified simulator type and provisional unit. |
| WP3 | Data-defined source links and the generic provenance check. |
| WP4 | Exact UTC and anchored time expressions, including the approved registry-driven OpenSearch interval rules. |
| WP4-CACHE | Resolve `WP1-CACHE-01` in a separate commit, immediately after WP4 and before WP5. Use registry-owned evidence capabilities documented in the skill, and fail closed when capability data is missing. All seven strict expected failures must pass and have their marks removed. The seven ambiguous cases must still fall back to the Router. |
| WP5 | Generic multi-intent Router instructions and baseline prompt checks. |
| WP6 | Generic execution of dependency chains with OpenSearch and Prometheus parents. |
| WP7 | Generic per-intent query, results, execution status, and interpretation. Run offline acceptance checks and request approval for the live simulator run. |
| WP8 | Retire the legacy path after the acceptance checks and run the final code scan. |

WP4-CACHE uses explicit registry evidence to distinguish a known lack of support
from missing capability data. Both admission and reuse of Prometheus plans check
for fixed numeric `@` evaluation times.

Keep one commit per work package. Cache compatibility changes belong to WP4-CACHE. Changes beyond the approved validator bounds and the live acceptance run require explicit approval.

## WP2 metric evidence

- The simulator exposes the congestion metric as a gauge in both its `# TYPE` line and Prometheus metadata. Prometheus reports a blank unit. Stored observations of `50`, `75`, `80`, and `100` support a provisional percent interpretation on a 0–100 scale for the simulator exercise. The deployed type and unit still await vendor confirmation.
- The shared `app/catalog/catalog.json` retains the 43 vendor-generated entries and adds one simulator-reviewed entry through the existing catalog approval and serialization functions. Its trusted `unit` field is `null`, and its help text records the provisional scale and provenance. The vendor document remains the source for the other 43 entries.
- The vendor-only generator produces 43 entries. When regenerating the shared artifact, retain the reviewed simulator row until the corresponding vendor record replaces it. The catalog consistency tests check both the vendor rows and the separate approved entry.
- The exercise uses an inclusive five-minute window and a raw-value threshold of strictly greater than `75`. The threshold does not require a unit conversion. The domain reference records the limits of interpretation and requires a verified deployed unit for unit-dependent operations.

## WP3 dependent query validation

- `skills/references/source-links.json` declares two links. Both endpoints of each link document the same field mapping and worked example. The Validator uses the JSON to verify transformed values for the declared target. The Markdown teaches the relationship.
- A dependent query can use identifying literals from the question or a successful parent response. It must retain the resolved entity filter as a positive exact match. A provenance failure can use the same one-repair budget as ordinary validation. A query that still fails stays out of execution.
- Ordinary relative-time defaults continue to use the current time grammar. Provenance checks an anchored expression against its stated instant. WP4 adds support for those expressions in validation and execution.
- WP5 supplies the link list to the Router. WP6 enables and tests cross-backend dependencies. WP3 exercises the two links at the Validator boundary and covers repair through the existing Prometheus dependency path.

## WP4 fixed-time and interval validation

- Prometheus accepts exact UTC and anchored offsets in `time`, `from`, and `to`. Its existing relative-only plan-cache gate still rejects those contracts. Numeric `@` literals inside PromQL with a relative contract passed the pre-existing cache eligibility check. The user approved closing that gap in WP4-CACHE.
- OpenSearch accepts an equal-bound window with `gte` and `lte`. Inverted ranges, exclusive equal bounds, and windows over the existing maximum remain rejected. Anchored bounds are sent to OpenSearch as resolved UTC timestamps.
- The registry defines the one active-at shape. The guard requires the same exact UTC instant on the declared start and end fields and an additional required filter. The query excludes missing or null ends. A missing end may describe work that is still running, so absence from this query does not establish its state.
- The job family searches its full wildcard, including earlier daily indices. Its registry entry has no verified maximum duration. Other families can declare a verified start-date rotation and maximum duration for index selection. The selected index targets do not change the document predicates.

## WP5–WP7 acceptance notes

- Golden tests compare the ordinary Router and Generator prompts with the WP4 baseline when the multi-step option is off. When it is on, the Router sees the same base routing sections plus the dependency instructions and link list before it knows how many lookups the request needs. The Generator still uses its ordinary path for a single lookup.
- Offline tests exercise the normal Router, Generator, Validator, and Executor boundaries with scripted model replies and mocked backend responses. They cover the three-query example, an absent exact time, ambiguity, zero matches, a fabricated join value, an unregistered metric, and a two-step lookup extended using only skill and registry data. The fixture replies do not certify live Gemini behavior.
- Multi-step results use the existing response statuses and normalized execution blocks. A per-lookup `executed` flag identifies backend results confirmed by a success or an empty response. A generated query that was skipped remains visible with `executed: false` and no fabricated rows or series.
- The first live attempt generated an instant congestion query. A second attempt exposed two gaps: the routed ask omitted the exact time, and recent label discovery no longer covered the event. Staged prompts now retain the original question's explicit context, and staged metric lookups confirm labels for their selected reference against retained series. The metric reference makes the five-minute range and full-port constraint explicit.
- The live rerun through the regular API on December 14 returned HTTP 200 in 10.5 seconds. OpenSearch returned the exact event at `2026-12-13T13:00:34Z` and the overlapping job `b8bc3d40ebfd-positive-overlap` on `nid033`. Prometheus evaluated the full port from `12:55:34Z` to `13:00:34Z` and returned five values of `100` above the exercise threshold. The API response is recorded in `testlogs/generic_correlation_live_result.json`. The successful Gemini replies are replayed from `tests/fixtures/generic_correlation_model_replay.json`.

## WP8 legacy tests retired

The old pipeline's test files contained 606 collected cases. The shared-path
tests now cover occurrence-time selection, ambiguity, no matches, overlap
boundaries, the five-minute congestion range and strict threshold, and query
provenance. The removed fixture helper was `tests/event_correlation_fixtures.py`.

| Removed test module | Collected cases |
|---|---:|
| `test_event_correlation_engine.py` | 46 |
| `test_event_correlation_events.py` | 125 |
| `test_event_correlation_foundation.py` | 69 |
| `test_event_correlation_integration.py` | 166 |
| `test_event_correlation_jobs.py` | 49 |
| `test_event_correlation_metric_sampling.py` | 33 |
| `test_event_correlation_metrics.py` | 78 |
| `test_event_correlation_prometheus_live.py` | 3 |
| `test_event_correlation_topology.py` | 37 |

## Verification by package

Each full suite ran with the legacy feature disabled while its setting still
existed. The code scan covers `app/` and `scripts/`, excluding only
`app/opensearch_catalog/index_registry.json` and `app/catalog/catalog.json`.
The baseline was 194 matching lines in 20 files. No package added a match.

| Package | Passed before | Passed after | Skipped after | Expected failures after | Code scan after |
|---|---:|---:|---:|---:|---|
| WP4-CACHE | 3,005 | 3,017 | 9 | 0 | 178 lines in 19 files |
| WP5 | 3,017 | 3,020 | 9 | 0 | 171 lines in 19 files |
| WP6 | 3,020 | 3,026 | 9 | 0 | 171 lines in 19 files |
| WP7 | 3,026 | 3,030 | 9 | 0 | 171 lines in 19 files |
| WP8 | 3,030 | 2,427 | 6 | 0 | 13 lines in 3 files |

WP8 retired 603 passing legacy tests and three skipped legacy tests. The final
suite passed every remaining test that ran.
