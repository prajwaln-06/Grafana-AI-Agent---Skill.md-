# Mentor demonstration runbook

Use a local simulator with Prometheus on 9090, OpenSearch on 9250 and the simulator controller on 8000. Set `AGENT_PORT=8100` for the agent process. Set `GOOGLE_GENAI_USE_VERTEXAI=false` for the Gemini Developer API route. Load credentials from the local environment.

From the repository root, refresh the demo documents with `.\.venv\Scripts\python.exe scripts\refresh_demo_faults.py`. A cache-flush warning means the documents were written but the running agent did not confirm a cache reset.

In a second PowerShell terminal, load `. .\scripts\qa_helpers.ps1`. Use `Ask-Agent` to print the generated DSL, timings, search terms and rows. Use `Recheck` for the most recent answer. Use `Ask-Agent -FromFile <path>` for a recorded answer. Leave at least 12 seconds between live questions and limit each minute to five questions.

The [30-question mentor manual](MENTOR_QUESTIONS.md) supplies the family-specific reference questions. The separately referenced Part 4 with I-1 through I-8 and E-1 through E-8 was absent from the supplied materials. No questions have qualified for its threshold demonstration table in this run.

| Demonstration | Required rows | Verified rows |
|---|---:|---:|
| Implicit minimum, L greater than M | 6 or more | 0 |
| Explicit minimum, L greater than M | 6 or more | 0 |

[Question validation record](DEMO_QUESTIONS.md)
