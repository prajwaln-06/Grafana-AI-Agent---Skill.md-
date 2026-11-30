# OpenSearch minimum-match policy

| Request | Query and behavior |
|---|---|
| About a topic, related words, words in any order | Use one plain match. The guard removes standalone stop words and duplicates before computing the minimum. |
| Any or either of the words | Native match with explicit minimum 1. |
| At least N of these words | Integer minimum N across distinct positive signals. |
| All, both, every or each word | Require every meaningful word. |
| Quoted or ordered text | Use a phrase match. |
| N of these phrases or conditions | Nested bool with one should branch per condition and minimum N. |
| Exclusions | Use must_not. An adjacent negative word in unordered text can become an exclusion. |

| Distinct positive words | 0 | 1 | 2 | 3 | 4 | 5 | 6 | 7 | 8 | 9 | 10 | 12 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Default minimum | Clarify | Omit | 2 | 2 | 3 | 3 | 4 | 5 | 6 | 6 | 7 | 9 |

The default ratio is rounded down, with a minimum of two for multiword searches and a maximum of ten. Each keyword occupies one slot. Regular verb variants share that slot. Other eligible words have singular and plural forms. Short words, identifiers, closed words and the documented adjective endings stay literal. Phrase and word expansions are capped. When expansion exceeds the guard limits, a native match uses the same minimum. The guard rejects percentages, negative minima and impossible thresholds.

Row searches with positive free text use descending relevance, then descending time. A copied newest-first sort also gets this ranking. An ascending or other permitted sort takes precedence. Ranked rows carry the returned score rounded to three decimal places. Counting and aggregation queries keep required text in filter context.

| Setting | Default |
|---|---|
| OPENSEARCH_TEXT_DEFAULT_MSM_ENABLED | true |
| OPENSEARCH_TEXT_DEFAULT_MSM_RATIO | 0.75 |
| OPENSEARCH_RANK_TEXT_MATCHES | true |

Explicit thresholds restrict semantic cache reuse to exact wording. An ordinary default threshold can permit a paraphrase hit after normal cache validation.
