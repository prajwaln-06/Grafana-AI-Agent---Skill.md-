import asyncio
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app import label_discovery, pipeline
from app.skill_index import SkillIndex


@pytest.mark.parametrize("question, backend, ref, router_prompt, generator_system, generator_prompt", [
    ("What is the CPU utilization on node-00?", "prometheus", "references/node-exporter/cpu.md",
     "94a8805b85387c1bffa8c851c9fc6498be027ebb99fb3926e3ad2a0375234c06",
     "83202802c4efb389fff30c11837669ef2f481378a8df61cd19c98596b2ee5ff7",
     "a9539309553eb8a4020683162e9b027ad112aa50f66c9a9505bdb00220a81ae4"),
    ("Show controller logs in the last hour", "opensearch", "references/opensearch-logs/controller-log.md",
     "b2313bcf3c20dc3303d9a9548f181c3fbdf186e97cadcdaa86c61dad7d276b0c",
     "25dc0e14335ef69e578ab32ac4241bed9ac70d7a824a97adae66137e2e792b57",
     "9640e30dd064ca17a8e8b3542928105c8e9f9ff8a137a022dcc96f5ddc21fd63"),
])
def test_ordinary_prompt_bytes_match_wp4_baseline(
        skills_root, settings, question, backend, ref, router_prompt, generator_system, generator_prompt):
    settings = settings.model_copy(update={"dependent_query_resolution_enabled": False,
                                           "alert_rule_creation_enabled": False})
    skill = SkillIndex.load(skills_root, skills_root.parent / "app" / "catalog" / "catalog.json")
    matched = [{"reference_path": ref, "data_source": backend}]
    with patch.object(pipeline.llm_client, "call_llm_json", return_value=SimpleNamespace(parsed={})) as router, \
         patch.object(pipeline, "_call_generator_model", return_value={}) as generator, \
         patch.object(label_discovery, "discover_label_details_for_metrics", return_value={}), \
         patch.object(pipeline.os_runtime, "build_request_context",
                      return_value=SimpleNamespace(prompt_block="Example offline field schema")):
        asyncio.run(pipeline._run_router(question, skill, settings, pipeline.PipelineContext()))
        ctx = pipeline._build_generator_context(matched, skill, settings)
        asyncio.run(pipeline._run_generator(question, matched, False, ctx, skill, settings, pipeline.PipelineContext()))

    incomplete_read = (
        "An incomplete question can still ask for a read. A question about what happened\n"
        "to a resource describes an occurrence. Use `out_of_scope_action` only when the\n"
        "user asks you to perform a specific change and you can name that change in\n"
        "`requested_action`. If the retrieval intent is clear, the Router can route it\n"
        "to the matching references. When a required detail is missing and has no\n"
        "documented default, return `declined` with reason\n"
        "`parameter_requires_clarification` and ask for that detail. Keep this status and\n"
        "reason together whenever asking for a missing detail. For example, for a\n"
        "historical measurement tied to a specific occurrence with the time left blank,\n"
        "ask for the exact UTC time or interval before constructing a query.\n\n"
    )
    routed = router.call_args.kwargs["prompt"]
    assert routed.count(incomplete_read) == 1
    generated = generator.call_args.args[0]
    if backend == "prometheus":
        assert generated.count(incomplete_read) == 1
        generated = generated.replace(incomplete_read, "", 1)
        scope_choice = (
            "     When one vague request could refer to different scopes covered by different\n"
            "     references, ask the user to choose the scope (for example, host RAM or GPU\n"
            "     memory). Use `ambiguous_metric` with at least two relevant, documented\n"
            "     candidates when the opened references support those choices. If choosing\n"
            "     the scope is necessary to identify relevant candidates, use `declined`\n"
            "     with `parameter_requires_clarification` and ask the scope question. Both\n"
            "     replies pause query construction and execution.\n"
        )
        assert generated.count(scope_choice) == 1
        generated = generated.replace(scope_choice, "", 1)
        # This is the earlier deliberate contract addition since the saved baseline.
        skip_status = ("In a multi-step response, the backend reports a skipped dependent as `declined`\n"
                       "with reason `dependency_not_satisfied` when a prerequisite supplies no usable\n"
                       "result. The Generator does not emit this reason.\n\n")
        assert generated.count(skip_status) == 1
        generated = generated.replace(skip_status, "", 1)
    actual = (router.call_args.kwargs["system_instruction"], routed.replace(incomplete_read, "", 1),
              generator.call_args.args[1], generated)
    assert tuple(hashlib.sha256(text.encode("utf-8")).hexdigest() for text in actual) == (
        "6997170ba8f56a9bb60a8c9870b97a01facdc638e0414f148b8af23b9ab8cbf3",
        router_prompt, generator_system, generator_prompt,
    )


def test_router_receives_link_endpoints_and_returns_the_models_multi_intent_plan(skill_index, settings):
    settings = settings.model_copy(update={"dependent_query_resolution_enabled": True})
    expected = {"matched_references": [
        {"intent_id": "q1", "reference_path": "references/opensearch-logs/slingshot-portstate.md",
         "data_source": "opensearch", "ask": "Find the event", "depends_on": []},
        {"intent_id": "q2", "reference_path": "references/opensearch-logs/slurm-jobs.md",
         "data_source": "opensearch", "ask": "Find active jobs on the connected node", "depends_on": ["q1"]},
        {"intent_id": "q3", "reference_path": "references/slingshot/congestion.md",
         "data_source": "prometheus", "ask": "Find congestion at the supplied port and time", "depends_on": []},
    ]}
    context = pipeline.PipelineContext()
    with patch.object(pipeline.llm_client, "call_llm_json", return_value=SimpleNamespace(parsed=expected)) as mock:
        result = asyncio.run(pipeline._run_router("Find this event, its jobs, and port congestion.",
                                                  skill_index, settings, context))
    assert result == expected
    assert mock.call_count == 1
    prompt = mock.call_args.kwargs["prompt"]
    assert "## 13. Multi-step Query Resolution" in prompt
    payload = prompt.split("Declared source links:\n", 1)[1].splitlines()[0]
    links = json.loads(payload)
    assert [link["id"] for link in links] == ["neighbor-to-job-geoname", "port-to-congestion-location"]
    assert links[1]["to"]["label"] == "location"
    assert "transform" not in links[0]
