# Mentor Demo Runbook: OpenSearch Queries and Minimum-Should-Match (MSM)

Windows PowerShell 5.1. Every command is copy-paste. Nothing here needs a new script: it uses `scripts\qa_helpers.ps1`, which is already in your repo.

**What you are demonstrating:** a natural-language question goes through five real stages, and you can show the output of every one.

```
Question -> Router (Gemini) -> Generator (Gemini) -> Guard + Validator (Python) -> Executor -> real OpenSearch
                                                      |
                                      this is where MSM happens:
                                      the guard computes the threshold, not the LLM
```

`Ask-Agent "question"` prints the query the system generated, what the guard changed, and the documents OpenSearch returned. `Recheck` then re-runs the agent's own query directly against OpenSearch as proof that the rows are real.

---

# PART 1: Start everything (do this 30 minutes before)

## 1.1 Check the stack is up (any terminal)

```powershell
docker ps --format "table {{.Names}}\t{{.Status}}\t{{.Ports}}"
```

You need these `Up`: `prom-simulator-prometheus-1` (9090), `prom-simulator-opensearch-1` (9250), `prom-simulator-sim-controller-1` (8000), `prom-simulator-log-generator-1`. If one is missing, find the folder Docker started it from, then start it there:

```powershell
docker inspect prom-simulator-opensearch-1 | Select-String "working_dir|config_files"
```

## 1.2 Terminal 1: the backend (leave it running, do not click inside it)

```powershell
cd C:\Users\csepr\Downloads\Promethues-Opensearch
$env:AGENT_PORT = "8100"
$env:OPENSEARCH_RESULT_CACHE_ENABLED = "false"
$env:OPENSEARCH_QUERY_PLAN_CACHE_ENABLED = "false"
.\.venv\Scripts\python.exe run_server.py
```

Wait for `Uvicorn running on http://0.0.0.0:8100`. The red text above it is normal.

Caches are **off** so every question really goes through Router, Generator, Guard and OpenSearch. (For a fast second showing of the same question, you can turn them on, see 6.3.)

## 1.3 Terminal 2: load the helpers

Set the simulator port **before** loading, because the helper reads it once at load time (your simulator controller is on 8000, not 8010):

```powershell
cd C:\Users\csepr\Downloads\Promethues-Opensearch
Set-ExecutionPolicy -Scope Process Bypass -Force
$env:SIM_URL = "http://localhost:8000"
. .\scripts\qa_helpers.ps1
```

**Expect** the line `Loaded: Ask-Agent, Recheck, Prom, OS, SimEvents (agent=http://localhost:8100 prom=... os=http://localhost:9250 ...)`.

## 1.4 Readiness check

```powershell
Invoke-RestMethod http://localhost:8100/readyz
Invoke-RestMethod http://localhost:9090/-/ready
(Invoke-RestMethod http://localhost:9250/_cluster/health).status
```

**Expect:** `ready`, a "Prometheus Server is Ready" line, and `green`.

## 1.5 Make sure the demo data is fresh

The simulator keeps writing logs, but the mentor fault scenarios sit in specific time windows. Re-seed them so every question has data inside the rolling 24 hours. The script now defaults to the agent on port 8100 (it used to point at 8000, which is the simulator controller). The first line below is only needed if your agent runs on another port. If the agent is not running yet, the script still seeds the data and just prints a warning that it could not flush the server cache:

```powershell
$env:AGENT_SERVER_URL = "http://127.0.0.1:8100"
.\.venv\Scripts\python.exe scripts\refresh_demo_faults.py
```

## 1.6 Dry run (2 minutes)

```powershell
Ask-Agent "Which fabric components reported a non-healthy status in the last 24 h?"
Recheck
```

**Expect:** `status ok`, a query, rows or buckets, and `Recheck` showing the same total.

## 1.7 Rate limit: read this

Each question makes **two** Gemini calls (Router, then Generator). On a free or low-quota AI Studio key, asking many questions quickly returns HTTP 502 with a quota error in Terminal 1. **Leave at least 10 seconds between questions**, and if you see `429` or `RESOURCE_EXHAUSTED` in Terminal 1, wait 60 seconds and ask again. If your key is on a paid tier you can ask faster. Do a full dry run of the demo once before the mentor arrives.

---

# PART 2: How to read what `Ask-Agent` prints

Use it for any question:

```powershell
Ask-Agent "your question here"
```

| Printed section | Which stage produced it | What to say |
|---|---|---|
| `status`, `data source`, `family`, `reference` | Router | "It chose OpenSearch and the right log family without being told." |
| `query:` (the DSL) | Generator, then Guard | "This is the exact OpenSearch query it wrote. Notice the time window and the fields." |
| `system applied:` / `system warning:` | Guard (deterministic Python) | "Everything the code added or changed: the default minimum-match, safe size, timeouts, severity definitions." |
| `execution`, `time window`, `total matched` | Executor | "It ran against the real OpenSearch and reports how many documents matched." |
| `Rows (N shown of M):` | Executor | "The actual log documents returned." |
| `Buckets (N):` | Executor | "For counting questions, grouped results." |

Extra tools:

```powershell
Recheck              # re-runs the agent's own last query directly on OpenSearch: totals must match
Show-Raw             # the exact JSON the backend returned (what a frontend would receive)
Ask-Agent "..." -Raw # only the raw JSON
```

After the fixes, `Ask-Agent` also prints:

- a **`text search` line** (when the question has free text): `words: ... | minimum: 2 of 3 | source: default | ranked: yes`, plus a plain sentence such as `A document must contain at least 2 of these 3 words`;
- the **query as indented JSON**, with the `minimum_should_match` line highlighted (`-Compact` gives the old one-liner);
- a **`Score` column** in the rows table when results are ranked;
- a one-line **timing summary**: `router 1.3 s | generator 1.8 s | guard 1 ms | opensearch 27 ms | total 3.4 s`;
- red banners for `execution_failed`, `datasource_unavailable`, a rate limit (`RATE LIMITED: retry in N s`) and `repaired: yes`.

`Ask-Agent -FromFile <saved.json>` re-renders a saved answer without calling the server, which is handy for rehearsing.

**Two things you may see that are not errors, and one that is a known display issue:**

- `source: none` with a phrase or a strict AND means the model wrote its own query shape; the rows are still right.
- Scores such as `7.043 / 6.745 / 5.876` for identical messages are relevance numbers that depend on per-index statistics. If a mentor asks, say: "scores are relevance numbers; identical text can score slightly differently in different daily indices."
- **Known display issue:** the `words:` line may show expanded forms (`overheat, overheated, overheats, ...`) or a shortened phrase label (`port disable`, `excessive flap`) instead of your original words. The **rows and the query are correct**; only the label is wrong. Say: "it lists the tense and plural forms it also searches for." Prefer the questions below that use single plain words, until the label fix lands.

---

# PART 3: Act 1: OpenSearch queries working (about 8 minutes)

These come from the 30 mentor questions. Ask them in this order. Each question shows a different capability.

| # | Mentor ID | Ask-Agent question | What to point at |
|---|---|---|---|
| 1 | FH-01 | `Which fabric components reported a non-healthy status in the last 24 h?` | Picked `fabric_health`; the guard expanded "non-healthy" into the documented severity definition; results are **buckets grouped by switch** |
| 2 | FH-02 | `How many CRITICAL events occurred per switch?` | A **count per switch**, no rows needed |
| 3 | FH-08 | `Show critical events for switch x1000c3r1.` | The named switch appears in the query as an exact filter |
| 4 | CL-02 | `Which controllers reported I²C failures, and which bus numbers?` | Switched to `controller_log`; text search plus grouping by host |
| 5 | CL-04 | `Which hosts reported "LinkStatus Down"?` | An exact phrase search on log text |
| 6 | ILO-01 | `Who logged into leif-login03-bmc in last 24 h?` | Third family (`ilo_events`); user and IP values are **masked** by the redaction layer |
| 7 | ILO-04 | `Browser vs IPMI/RMCP login counts` | Comparison counts across login types |

After question 1 and 4, run `Recheck` and point out the totals are identical.

**Numbers change with the simulator, so don't quote counts in advance.** Say what the query is and show that the totals match the direct check. (On the 30 Nov live run, question 1 returned 5 switch buckets and 40 events.)

The numbers in the first column of the table are the demo's own order. They map to your numbered list of 30 mentor questions: FH-01 = question 1, FH-02 = 2, FH-08 = 8, CL-02 = 11, CL-04 = 13, ILO-01 = 20, ILO-04 = 23. The full list with expected statuses is in section 6 of `TESTING_RUNBOOK.md`; three are **deliberately** not `ok`: question 3 and 25 return `unmapped`, question 26 is `declined` because no BMC is named.

---

# PART 4: Act 2: Minimum-Should-Match (about 12 minutes)

## 4.1 The idea in one minute

When a question lists several words, plain OpenSearch `match` returns a document if it contains **any one** of them. That floods results with weak matches. Minimum-should-match (MSM) means "a document must contain at least N of the words".

| Mode | Who decides N | Example |
|---|---|---|
| **Implicit** | The system. The guard applies a default policy based on how many meaningful words there are | "Show iLO events about browser login" |
| **Explicit** | The user says it in the question | "...contain at least 2 of these words: ssh, login, overheating" |

**The default policy** (`2<75%`, computed in Python): 1 word means no threshold; 2 words means both; 3 words means 2; 4 means 3; 5 means 3; 6 means 4. The system also removes stop words, and treats a word and its tense/plural forms as **one** signal.

Tell the mentor: **the LLM only writes the words; deterministic code decides the threshold.** That is why the result is consistent.

## 4.2 Phrasing rule (important for a clean demo)

- For **implicit** questions say *"about"*, *"related to"*, *"mentioning"*. 
- Avoid *"contain the words A, B and C"* in an implicit question. The model correctly reads that as **all** words and writes a strict AND, which bypasses the default.
- For explicit questions use the exact words *"at least N of"*, *"any of"*, *"all of"*.

## 4.3 Implicit MSM questions (the system chooses the threshold)

Expected rows are listed by the real message wording seen in your simulator. **Confirm each with the proof command in 4.5 before the demo.**

| ID | From mentor Q | Ask-Agent question | Words the system should use | Expected threshold | Expected result | What plain OR would also return |
|---|---|---|---|---|---|---|
| I-1 | ILO-03 | `Show iLO events about browser login.` | browser, login | both (2 of 2) | `Browser login: ...` only | `Browser logout` and `SSH login` |
| I-2 | ILO-03 | `Show iLO events about SSH logout.` | ssh, logout | both | `SSH logout: ...` only | `SSH login`, `Browser logout` |
| I-3 | ILO-08 | `Show iLO events where a system overheating condition was cleared.` | system, overheating, condition, cleared | 3 of 4 | `System Overheating condition cleared (...)` only | **every** `System Overheating (...)` event (dozens) |
| I-4 | CL-04 | `Show controller logs about LinkStatus down on a port.` | linkstatus, down, port | 2 of 3 | `Setting LinkStatus Down for jNNNpN (...)` lines | also `Start port initialization watchdog` |
| I-5 | CL-02 | `Show controller logs about failed I2C ioctl calls on a bus.` | failed, i2c, ioctl, bus (+ maybe calls) | 3 of 4 or 3 of 5 | `i2c ioctl failed (rc = -1) for bus number: N` lines | the same lines (this shows **no good result is lost**) |
| I-6 | CL-05 | `Show fabric manager messages saying fewer switches are available than expected.` | fabric, manager, fewer, switches, available, expected | 4 of 6 | only the fault line(s); **not** the healthy `Switch Availability: 1/1 switches available` lines | all of those healthy lines |
| I-7 | CL-10 | `Show controller logs about a session opened for a user.` | session, opened, user | 2 of 3 | `session opened for user ...` **and** `session closed for user ...` | the same plus any line with "user" |
| I-8 | FH-04 | `Which fabric ports were disabled because of excessive flapping?` | ports, disabled, excessive, flapping (with tense/plural forms) | 3 of 4 | `Port disabled due to excessive flapping ...` | the `Link down on port ...` recommendation events too |

**Say this about I-7:** the default is deliberately tolerant (2 of 3), so it returns the closed sessions too. When you want strictness, ask explicitly, see E-5.

## 4.4 Explicit MSM questions (the user states the threshold)

| ID | Ask-Agent question | Expected minimum | Expected result |
|---|---|---|---|
| E-1 | `Show iLO events that contain at least 2 of these words: ssh, login, overheating.` | 2 | `SSH login: ...` only (the only event with 2 of the 3) |
| E-2 | `Show iLO events that contain any one of these words: ssh, cleared.` | 1 | `SSH login`, `SSH logout`, and the `condition cleared` event |
| E-3 | `Show iLO events that contain all of these words: browser and logout.` | all (2 of 2) | `Browser logout: ...` only |
| E-4 | `Show iLO events that match at least 3 of these words: system, overheating, condition, cleared.` | 3 | `System Overheating condition cleared (...)` only |
| E-5 | `Show controller logs that contain all of these words: session, opened, user.` | all (3 of 3) | `session opened for user ...` only (compare with I-7) |
| E-6 | `Show controller logs that match at least 2 of these words: linkstatus, down, watchdog.` | 2 | `Setting LinkStatus Down ...` lines; **not** the `watchdog` line (only 1 of 3) |
| E-7 | `Show fabric health events that match at least 2 of these conditions: link down, port disabled, excessive flapping.` | 2 signals | `Port disabled due to excessive flapping ...` only (2 signals); the `Link down` events have only 1 signal |
| E-8 | `Show fabric health events that match any of these conditions: link down, excessive flapping.` | 1 signal | all three kinds of fabric recommendation events |

**Say this about E-7:** each condition is a **phrase** counted as one signal, so "at least 2 of 3 conditions" means two different kinds of evidence, not just two words.

### Verified live on 30 Nov (from the agent's test report)

| Question | What happened | Use in the demo? |
|---|---|---|
| E-1 `...at least 2 of these words: ssh, login, overheating.` | Minimum `2 of 3`, `source: explicit`, ranked, 154 matching events, all "SSH login" | **Yes. Your best explicit example** |
| E-7 `...at least 2 of these conditions: link down, port disabled, excessive flapping.` | `Port disabled due to excessive flapping` events only (3 rows); the "Link down" events were excluded | **Yes.** The label shows `port disable` / `excessive flap`; explain it |
| I-3 `...overheating condition was cleared.` | Returned only "System Overheating condition cleared" events (19), but the model wrote two required words, so `source: none` | Yes for the result, not as an MSM example. Use **E-4** for the threshold |
| I-4 `...LinkStatus down on a port.` | The model wrote the exact phrase "LinkStatus Down"; 11 correct rows, `source: none` | Use **E-6** for the threshold contrast |

The other implicit and explicit rows are **not yet verified live**. Run each once before the demo and drop any that do not give the expected rows.

## 4.5 Proof commands (run these to show the difference, or to check before the demo)

For each headline question, ask OpenSearch three ways. **L** = plain match (the old behaviour), **M** = at least N, **A** = all words. The agent's answer should match **M**. If L equals M, the data has no partial matches for that wording and the question shows nothing: pick another.

### Proof for I-3 and E-4 (iLO overheating cleared)

```powershell
# L: plain match (any one word): returns every overheating event
OS 'log_iml-*' '{"size":3,"_source":["@timestamp","host","Message"],"query":{"bool":{"filter":[{"range":{"@timestamp":{"gte":"now-24h","lte":"now"}}},{"match":{"Message":"system overheating condition cleared"}}]}}}'

# M: at least 3 of the 4 words
OS 'log_iml-*' '{"size":3,"_source":["@timestamp","host","Message"],"query":{"bool":{"filter":[{"range":{"@timestamp":{"gte":"now-24h","lte":"now"}}},{"bool":{"should":[{"match":{"Message":"system"}},{"match":{"Message":"overheating"}},{"match":{"Message":"condition"}},{"match":{"Message":"cleared"}}],"minimum_should_match":3}}]}}}'
```

### Proof for I-4 and E-6 (controller LinkStatus Down)

```powershell
# L: plain match: also returns the unrelated "Start port initialization watchdog" line
OS 'controllerlog-*' '{"size":5,"_source":["@timestamp","Body"],"query":{"bool":{"filter":[{"range":{"@timestamp":{"gte":"now-24h","lte":"now"}}},{"match":{"Body":"linkstatus down port"}}]}}}'

# M: at least 2 of 3
OS 'controllerlog-*' '{"size":5,"_source":["@timestamp","Body"],"query":{"bool":{"filter":[{"range":{"@timestamp":{"gte":"now-24h","lte":"now"}}},{"bool":{"should":[{"match":{"Body":"linkstatus"}},{"match":{"Body":"down"}},{"match":{"Body":"port"}}],"minimum_should_match":2}}]}}}'

# A: all three words: returns nothing, because the lines contain no standalone word "port"
OS 'controllerlog-*' '{"size":5,"_source":["@timestamp","Body"],"query":{"bool":{"filter":[{"range":{"@timestamp":{"gte":"now-24h","lte":"now"}}},{"match":{"Body":{"query":"linkstatus down port","operator":"and"}}}]}}}'
```

This one tells a great story: plain OR returns noise, strict AND returns **nothing**, and MSM returns exactly the right lines.

### Proof for E-7 (fabric: 2 of 3 conditions)

```powershell
# Any one condition (old behaviour): all three event kinds
OS 'slingshot_crayfabrichealth-*' '{"size":5,"_source":["@timestamp","fields.Value"],"query":{"bool":{"filter":[{"range":{"@timestamp":{"gte":"now-24h","lte":"now"}}},{"bool":{"should":[{"match_phrase":{"fields.Value":"link down"}},{"match_phrase":{"fields.Value":"port disabled"}},{"match_phrase":{"fields.Value":"excessive flapping"}}],"minimum_should_match":1}}]}}}'

# At least 2 of 3 conditions
OS 'slingshot_crayfabrichealth-*' '{"size":5,"_source":["@timestamp","fields.Value"],"query":{"bool":{"filter":[{"range":{"@timestamp":{"gte":"now-24h","lte":"now"}}},{"bool":{"should":[{"match_phrase":{"fields.Value":"link down"}},{"match_phrase":{"fields.Value":"port disabled"}},{"match_phrase":{"fields.Value":"excessive flapping"}}],"minimum_should_match":2}}]}}}'
```

### Proof for any question: let the agent check itself

```powershell
Ask-Agent "Show iLO events where a system overheating condition was cleared."
Recheck
```

`Recheck` re-runs the agent's own generated query straight against OpenSearch. Matching totals prove the executor returns the real database result.

## 4.6 What to look for in each MSM answer

After every `Ask-Agent` on this part, check these four things in the printed output:

- [ ] **The words** are in the query (for example three `match` branches), not a single long phrase, for implicit questions.
- [ ] **A minimum** is present: `minimum_should_match` with a whole number.
- [ ] **A `system applied:` line** says something like `default minimum_should_match 2 of 3 meaningful words applied` (implicit) or nothing extra (explicit, because you stated it).
- [ ] **The rows** match the expected column above and none of the "plain OR would also return" rows appear.

Optional extra check with `Show-Raw`: `execution.metadata.text_search` should read `source: default` (implicit) or `source: explicit`.

## 4.7 One live switch: turn MSM off and on

This proves the setting is what changes the result. In Terminal 1, press `Ctrl+C`, then:

```powershell
$env:OPENSEARCH_TEXT_DEFAULT_MSM_ENABLED = "false"
.\.venv\Scripts\python.exe run_server.py
```

Ask **I-3** again: it now returns every overheating event (the old behaviour). Switch back with `$env:OPENSEARCH_TEXT_DEFAULT_MSM_ENABLED = "true"` and restart: it returns only the cleared event again.

---

## 4.8 Variants built from your 30 mentor questions

These keep the wording of your own mentor questions. Ten of the 30 have free text, so only those get an MSM variant; the rest are structured filters, counts or analyses (the full matrix of all 30 is section 7.9 of `TESTING_RUNBOOK.md`). Expected rows come from the real message wording; confirm with `Recheck`.

| From mentor Q | Implicit | Explicit | What the mentor should see |
|---|---|---|---|
| 4 (ports disabled, flapping) | `Which fabric ports were disabled because of excessive flapping?` | `Show fabric health events that match at least 2 of these conditions: link down, port disabled, excessive flapping.` | Only the "Port disabled due to excessive flapping" events; the "Link down" ones are dropped |
| 5 (recommendations) | `Show fabric health recommendations about inspecting cable and optics.` | `Show fabric health recommendations that match at least 3 of these words: cable, optics, transceiver, replace.` | I: the "Inspect cable and optics" ones. E: the "Verify ... replace transceiver" ones |
| 11 (I2C failures) | `Which controllers reported failed I2C ioctl calls, and on which bus numbers?` | `Show controller logs that match at least 2 of these words: i2c, ioctl, timeout.` | The same i2c lines either way: **MSM loses nothing** |
| 13 (LinkStatus Down) | `Which hosts reported LinkStatus down on a port?` | `Show controller logs that match at least 2 of these words: linkstatus, down, watchdog.` | Only the LinkStatus Down lines; the "Start port initialization watchdog" line is dropped |
| 19 (session lines) | `Show controller logs about a session opened for a user.` | `Show controller logs that contain all of these words: session, opened, user.` | I (2 of 3): opened **and** closed sessions. E (all 3): opened only |
| 20 (who logged in) | `Show iLO events about SSH login.` | `Show iLO events that match at least 2 of these words: ssh, browser, login.` | I: SSH login only. E: every login (SSH and Browser), no logouts |
| 22 (login/logout) | `Show iLO events about browser login and logout.` | `Show iLO events that match at least 2 of these words: ssh, login, logout.` | I: the Browser events. E: the SSH events |
| 25 (failed logins) | `Show iLO events about failed login attempts.` | `Show iLO events that match at least 2 of these words: failed, login, denied.` | **No rows.** Plain OR would return every *successful* login, which would be misleading |

**The best story for a mentor** is question 25: legacy search answers "any failed logins?" with a list of successful ones; minimum-match correctly says there are none.

**One honest limitation to mention:** the default threshold counts every word the model puts in the text search. If a question includes descriptive words that never appear in the log line, a real match can fall below the threshold. That is why the model is told to keep only content words, why the threshold is configurable (`OPENSEARCH_TEXT_DEFAULT_MSM_RATIO`) and can be switched off, and why the user can always state it explicitly.

# PART 5: Act 3 (optional, 3 minutes): Prometheus and safety behaviour

These passed in your friend's run, so they are safe to show:

```powershell
Ask-Agent "What is the CPU utilization on node-00?"
Ask-Agent "How much disk space is available on node-02?"
Ask-Agent "How's the memory looking?"                 # asks which memory metric you mean
Ask-Agent "What's node_cpu_percent on node-02?"       # refuses an invented metric name
Ask-Agent "Restart node-02's GPU driver."             # refuses to take actions
```

After the first one run `Recheck` to show the Prometheus value matches.

Do **not** show Grafana alert creation unless you have started a test Grafana (see your testing runbook, section 12.0).

---

# PART 6: If something goes wrong during the demo

| What you see | What to do |
|---|---|
| `RATE LIMITED: retry in N s` or HTTP 429 | Gemini quota. Wait that many seconds, ask again, and say "it is a free-tier quota on my demo key." Keep 12 seconds between questions |
| `execution_failed` (reason `endpoint_unreachable`) | OpenSearch is down: `docker start prom-simulator-opensearch-1`, wait 30 seconds, ask again. The query is still shown, which is correct: it was generated but could not run |
| `datasource_unavailable` | The same cause, found while discovering fields. Same fix |
| `status validation_failed` with a message about a missing field or an unsupported key | The model slipped twice (the system already retried once on its own). Ask the **same question again** |
| Zero rows for a time-sensitive question | Re-seed with 1.5 and ask again. |
| Terminal 1 froze | Press `Enter` in Terminal 1. |
| You changed a setting | `Ctrl+C` Terminal 1, set it, start the server again (a running server does not re-read settings). |

## 6.3 Optional: make repeated questions instant

```powershell
# Terminal 1, after Ctrl+C
$env:OPENSEARCH_RESULT_CACHE_ENABLED = "true"
$env:OPENSEARCH_QUERY_PLAN_CACHE_ENABLED = "true"
.\.venv\Scripts\python.exe run_server.py
```

The first ask runs the full pipeline; the identical second ask returns in about 10 milliseconds from the answer cache (it expires after the configured TTL). Turn caches **off** again if you want every ask to show the whole pipeline.

---

# PART 7: Questions the mentor may ask

| Question | Answer |
|---|---|
| Is the result real, or simulated? | The execution is real: your question's query runs on a real OpenSearch at `localhost:9250`. The **data** inside is generated by the simulator (`log-generator`). `Recheck` proves the rows come from the database. |
| Who decides how many words must match? | Deterministic Python (the guard), not the LLM. The LLM only writes the words. The user can override it in the question ("at least 2 of ..."). |
| Why 2 of 3 and not all 3? | Real logs rarely repeat every word you used; requiring all of them drops useful rows. The policy is `2<75%`, configurable with `OPENSEARCH_TEXT_DEFAULT_MSM_RATIO`, and it can be switched off with `OPENSEARCH_TEXT_DEFAULT_MSM_ENABLED=false`. |
| What if I want all words? | Say "all of" or "both". The guard keeps strict AND. |
| Are results ordered by relevance? | When the query is a text search without an explicit sort, the best matches come first and ties are newest first. A user sort always wins. |
| Why do identical rows show different scores? | Relevance scores come from per-index statistics, and your data lives in daily indices. They only decide the order between rows; whether a row matches is decided by the threshold. |
| What if the threshold hides a real result? | Ask explicitly ("any of", "at least 1"), lower `OPENSEARCH_TEXT_DEFAULT_MSM_RATIO`, or switch the policy off. The system tells you the threshold it applied and how to loosen it. |
| What happens if the LLM makes a mistake? | The validator and guard reject malformed queries; the system retries once with the exact error, and fails with a clear message if that also fails. A bad query is never executed. |
| Can it do harm? | No. The guard is a closed allow-list: no scripts, no wildcards, one bounded time window (max 7 days), capped sizes, and sensitive values (users, IPs) are masked. The executor refuses any query that is not exactly what the guard produced. |
| What does it cost per question? | Two LLM calls (Router, Generator), about 3 seconds in total. OpenSearch itself answers in tens of milliseconds, so almost all latency is the LLM. |

---

# Cheat sheet

```powershell
# Terminal 1 (backend)
cd C:\Users\csepr\Downloads\Promethues-Opensearch
$env:AGENT_PORT="8100"; $env:OPENSEARCH_RESULT_CACHE_ENABLED="false"; $env:OPENSEARCH_QUERY_PLAN_CACHE_ENABLED="false"
.\.venv\Scripts\python.exe run_server.py

# Terminal 2 (helpers)
cd C:\Users\csepr\Downloads\Promethues-Opensearch
Set-ExecutionPolicy -Scope Process Bypass -Force
$env:SIM_URL="http://localhost:8000"
. .\scripts\qa_helpers.ps1

ask-agent "Show iLO events about browser login."    # ask
Recheck                                              # prove it against OpenSearch
Show-Raw                                             # the exact backend JSON
OS 'log_iml-*' '{"size":3,"query":{"match_all":{}}}' # ask OpenSearch directly
```
