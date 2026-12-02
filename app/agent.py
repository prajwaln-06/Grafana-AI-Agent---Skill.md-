import asyncio
from app.llm_client import LLMCallError
import json
import logging
from time import monotonic
from typing import AsyncGenerator

from google.adk.agents.base_agent import BaseAgent
from google.adk.events.event import Event
from google.adk.agents.invocation_context import InvocationContext

from app.catalog import runtime as catalog_runtime
from app.pipeline import ALREADY_EXECUTED_MARKER, PipelineContext, run_pipeline
from app.config import get_settings
from app import executor
from app.event_correlation import service as event_correlation_service
from app import prometheus_plan_cache as prom_plan_cache
from app.opensearch_catalog import plan_cache as os_plan_cache
from app.opensearch_catalog import runtime as os_runtime
from app.opensearch_catalog import timings as os_timings
from app.skill_index import SkillIndex

logger = logging.getLogger(__name__)
_cache_write_tasks: set[asyncio.Task] = set()


def _catalog_provider(settings):
    """The SkillIndex's view of the catalog: the same published snapshot the
    pipeline's `_get_catalog` returns, so known-metric lookups and
    Router/Generator/Validator catalog use can never disagree."""
    return lambda: catalog_runtime.get_runtime(settings).catalog()


def _cache_scope(ctx) -> str:
    """Who an OpenSearch result-cache entry belongs to. An entry is only ever reused inside the
    scope that produced it. Today the HTTP API uses one fixed user, so this is one scope; it is
    already keyed so per-user/tenant identities stay separate when they exist."""
    session = getattr(ctx, "session", None)
    user = getattr(session, "user_id", None) or getattr(ctx, "user_id", None) or "anonymous"
    return f"{getattr(ctx, 'app_name', None) or 'app'}:{user}"


def _response_message(ctx, payload: dict) -> str:
    os_timings.finish(payload, ctx.invocation_id)
    return json.dumps(payload)


def _cache_snapshot(entry: dict) -> dict:
    """Copy response envelopes the request can still annotate before yielding."""
    if not isinstance(entry, dict):
        return entry
    if isinstance(entry.get("results"), list):
        return {**entry, "results": [_cache_snapshot(child) for child in entry["results"]]}
    execution = entry.get("execution")
    if not isinstance(execution, dict) or not isinstance(execution.get("metadata"), dict):
        return dict(entry)
    metadata = {key: value for key, value in execution["metadata"].items()
                if key not in ("timings", "query_plan_cache")}
    return {**entry, "execution": {**execution, "metadata": metadata}}


def _queue_opensearch_cache_writes(question, scope, executed, settings, skill_index, generation, *, store_plan):
    if not settings.opensearch_result_cache_enabled and not (store_plan and settings.opensearch_query_plan_cache_enabled):
        return
    snapshot = _cache_snapshot(executed)
    scheduled_at = monotonic()

    def write():
        stores = []
        if settings.opensearch_result_cache_enabled:
            stores.append((os_runtime.store_executed_result, {"scheduled_at": scheduled_at}))
        if store_plan and settings.opensearch_query_plan_cache_enabled:
            stores.append((os_runtime.store_validated_plan, {}))
        for store, kwargs in stores:
            try:
                store(question, scope, snapshot, settings, skill_index, generation=generation, **kwargs)
            except Exception:
                logger.exception("Background OpenSearch cache write failed")

    task = asyncio.create_task(asyncio.to_thread(write))
    _cache_write_tasks.add(task)
    task.add_done_callback(_cache_write_tasks.discard)


class ObservabilityQueryBuilderAgent(BaseAgent):
    _skill_index: SkillIndex | None = None

    def _get_skill_index(self) -> SkillIndex:
        if self._skill_index is None:
            settings = get_settings()
            self._skill_index = SkillIndex.load(
                settings.skills_root, settings.catalog_path,
                catalog_provider=_catalog_provider(settings),
            )
        return self._skill_index

    @os_timings.track_request
    async def _run_async_impl(self, ctx: InvocationContext) -> AsyncGenerator[Event, None]:
        settings = get_settings()
        skill_index = self._get_skill_index_or_reload()

        # 1. Retrieve the question from the user message
        question = ""
        if ctx.user_content and ctx.user_content.parts:
            question = "".join(part.text for part in ctx.user_content.parts if part.text)

        session_state = ctx.session.state or {}

        # 2. Check for pending alert confirmation first
        pending_proposal = session_state.get("pending_alert_proposal")
        clean_question = question.strip().lower()

        if pending_proposal and clean_question in ("yes", "confirm", "y", "no", "discard", "cancel", "n"):
            # The proposal is kept (so the person can just say "yes" again) when creation failed for
            # a reason that may go away: feature switched off, Grafana unreachable or misconfigured.
            retain_proposal = False
            if clean_question in ("yes", "confirm", "y") and not settings.alert_rule_creation_enabled:
                # Same rule as the HTTP confirm endpoint: switching the feature off stops creation
                # even for a proposal that was made before it was switched off.
                result = {"error": "Alert-rule creation is currently disabled on this deployment."}
                retain_proposal = True
            elif clean_question in ("yes", "confirm", "y"):
                from app import grafana_client
                alert_rule = pending_proposal.get("alert_rule")
                try:
                    outcome = await asyncio.to_thread(
                        grafana_client.create_alert_rule,
                        title=alert_rule["title"],
                        condition_query=alert_rule["condition_query"],
                        comparison_operator=alert_rule["comparison"]["operator"],
                        threshold=alert_rule["comparison"]["threshold"],
                        for_duration=alert_rule["for_duration"],
                        folder_uid=settings.grafana_default_folder_uid or alert_rule.get("folder"),
                        datasource_uid=settings.grafana_default_datasource_uid or alert_rule.get("datasource_uid"),
                        grafana_url=settings.grafana_url,
                        service_account_token=settings.grafana_service_account_token,
                    )
                    if outcome.status == "success":
                        result = {
                            "status": "created",
                            "rule_uid": outcome.rule_uid,
                            "deeplink": outcome.deeplink,
                        }
                    else:
                        result = {"error": f"Grafana error ({outcome.status}): {outcome.error}"}
                        retain_proposal = outcome.status != "conflict"
                except Exception as e:
                    logger.exception("Failed to create alert rule")
                    result = {"error": f"Unexpected error: {str(e)}"}
                    retain_proposal = True
            else:
                result = {"status": "discarded"}

            # Clear state and return confirmation outcome
            yield Event(
                invocation_id=ctx.invocation_id,
                author=self.name,
                message=json.dumps({"result": result, "session_id": None}),
                state={} if retain_proposal else {
                    "pending_alert_proposal": None,
                    "previous_question": None,
                    "previous_result": None,
                }
            )
            return

        # 3. Check for clarification turn
        previous_question = session_state.get("previous_question")
        previous_result = session_state.get("previous_result")

        if previous_question and previous_result:
            pipeline_context = PipelineContext(
                previous_question=previous_question,
                previous_result=previous_result,
                clarification_answer=question,
            )
        else:
            pipeline_context = PipelineContext()

        # 3a. Slingshot LinkDown correlation workflow (app/event_correlation/service.py). Deterministic
        # routing: only when enabled AND a fresh question names both Slingshot and a LinkDown event.
        # Everything else (including every question while the flag is off) skips this block and takes the
        # unchanged path below. The workflow bypasses the generic pipeline/validator/executor (D2).
        fresh_question = not (previous_question and previous_result)
        if fresh_question and event_correlation_service.is_enabled(settings):
            intent = event_correlation_service.parse_question(question)
            if intent is not None:
                try:
                    payload = await asyncio.wait_for(
                        asyncio.to_thread(event_correlation_service.run, question, intent, settings),
                        timeout=settings.pipeline_timeout_seconds,
                    )
                except asyncio.TimeoutError:
                    logger.error("Event correlation timed out after %.0fs", settings.pipeline_timeout_seconds)
                    payload = {"error": f"The event correlation took longer than "
                                        f"{settings.pipeline_timeout_seconds:.0f}s and was aborted. Please try again."}
                except Exception:
                    logger.exception("Event correlation failed unexpectedly")
                    payload = {"error": "The event correlation failed unexpectedly. Please try again."}
                else:
                    payload = {"result": payload, "session_id": None}
                yield Event(
                    invocation_id=ctx.invocation_id,
                    author=self.name,
                    message=_response_message(ctx, payload),
                    state={
                        "previous_question": None,
                        "previous_result": None,
                        "pending_alert_proposal": None,
                    }
                )
                return

        # 3b. OpenSearch result cache (app/opensearch_catalog/query_cache.py). Only a FRESH question
        # may be answered from it -- never the answer to a clarification -- and a hit has already
        # been re-proved against the current registry, live field view, configuration and skill text
        # and re-run through the guard. It skips the Router/Generator LLM calls, validation and every
        # OpenSearch search. A miss, a disabled cache or any cache error falls through to the pipeline.
        fresh_question = not (previous_question and previous_result)
        cache_scope = _cache_scope(ctx)
        write_generation = os_runtime.cache_write_generation()
        if fresh_question and question.strip():
            cached = await asyncio.to_thread(
                os_runtime.lookup_cached_result, question, cache_scope, settings, skill_index)
            if cached is not None:
                yield Event(
                    invocation_id=ctx.invocation_id,
                    author=self.name,
                    message=_response_message(ctx, {"result": cached, "session_id": None}),
                    state={
                        "previous_question": None,
                        "previous_result": None,
                        "pending_alert_proposal": None,
                    }
                )
                return

        # 3c. OpenSearch QUERY-PLAN cache (app/opensearch_catalog/plan_cache.py). Reached only after a
        # result-cache miss, and only for a fresh question. A hit skips the Router/Generator LLM calls
        # but NOT validation or execution: the stored plan has been re-proved against the current
        # registry, live field view, configuration and skill text and re-run through the guard, and
        # the executor (full guard again) runs it against OpenSearch NOW, so the data is fresh. Its
        # relative time ("now-15m") is evaluated at execution time. If the plan is rejected at any
        # point it is evicted and the normal pipeline below runs; the answer carries
        # `execution.metadata.query_plan_cache` (separate from `result_cache`).
        plan_invalidation: str | None = None
        if fresh_question and question.strip():
            lookup = await asyncio.to_thread(
                os_runtime.lookup_cached_plan, question, cache_scope, settings, skill_index)
            plan_invalidation = lookup.invalidation_reason
            if lookup.hit is not None:
                plan_hit = lookup.hit
                executed = await asyncio.to_thread(executor.execute_contract, plan_hit.contract, settings)
                ex_block = executed.get("execution") if isinstance(executed, dict) else None
                if isinstance(ex_block, dict) and ex_block.get("execution_status") == "not_executed":
                    # the executor's own guard refused the plan: never serve it, drop it, run the pipeline
                    await asyncio.to_thread(os_runtime.invalidate_cached_plan, settings, plan_hit.entry_id)
                    plan_invalidation = "the executor's guard refused the stored plan"
                else:
                    _queue_opensearch_cache_writes(
                        question, cache_scope, executed, settings, skill_index, write_generation, store_plan=False)
                    os_plan_cache.annotate(executed, {
                        "hit": True, "match": plan_hit.match, "age_seconds": plan_hit.age_seconds,
                        "cache_entry_id": plan_hit.entry_id, "revalidated": True})
                    yield Event(
                        invocation_id=ctx.invocation_id,
                        author=self.name,
                        message=_response_message(ctx, {"result": executed, "session_id": None}),
                        state={
                            "previous_question": None,
                            "previous_result": None,
                            "pending_alert_proposal": None,
                        }
                    )
                    return

        # 3d. Prometheus QUERY-PLAN cache (app/prometheus_plan_cache.py). Reached only after the
        # OpenSearch caches missed, only for a fresh question and only when PROMETHEUS_QUERY_PLAN_CACHE_
        # ENABLED is set (otherwise nothing below runs and responses are exactly as before). A hit
        # skips the Router/Generator LLM calls but NOT validation or execution: the stored plan has
        # been re-proved (fingerprints + the real validator against the current metric directory,
        # live labels and catalog status) and Prometheus is queried again NOW, so the data is fresh;
        # its relative window ("now-1h") is evaluated at execution time. Nothing but the plan is
        # cached -- never a result. A rejected plan is evicted and the normal pipeline below runs;
        # the answer carries `execution.metadata.query_plan_cache` (`cache: "prometheus"`).
        prom_invalidation: str | None = None
        prom_baseline = None
        if fresh_question and question.strip() and prom_plan_cache.enabled(settings):
            prom_lookup = await asyncio.to_thread(
                prom_plan_cache.lookup, question, cache_scope, settings, skill_index)
            prom_invalidation = prom_lookup.invalidation_reason
            if prom_lookup.hit is not None:
                prom_hit = prom_lookup.hit
                executed = await asyncio.to_thread(executor.execute_contract, prom_hit.contract, settings)
                ex_block = executed.get("execution") if isinstance(executed, dict) else None
                if not isinstance(ex_block, dict) or ex_block.get("execution_status") == "not_executed":
                    # never serve a plan the executor would not run: drop it and run the pipeline
                    await asyncio.to_thread(prom_plan_cache.invalidate, settings, prom_hit.entry_id)
                    prom_invalidation = "the executor did not run the stored plan"
                else:
                    prom_plan_cache.annotate(executed, prom_plan_cache.hit_info(prom_hit))
                    yield Event(
                        invocation_id=ctx.invocation_id,
                        author=self.name,
                        message=json.dumps({"result": executed, "session_id": None}),
                        state={
                            "previous_question": None,
                            "previous_result": None,
                            "pending_alert_proposal": None,
                        }
                    )
                    return
            # Miss: read the catalog snapshot ONCE, before the pipeline starts, and hand that very
            # snapshot to the pipeline below. The plan it generates is only cached if the catalog now in
            # force still agrees with it (a refresh landing mid-request must not be baked into the
            # plan's fingerprints). Only when the cache is enabled; disabled = the call is unchanged.
            prom_baseline = prom_plan_cache.capture_baseline(settings)

        # 4. Run the pipeline
        pipeline_kwargs: dict = {}
        if prom_baseline is not None and prom_baseline.catalog is not None:
            pipeline_kwargs["catalog"] = prom_baseline.catalog
        try:
            contract = await asyncio.wait_for(
                run_pipeline(question, skill_index, settings, context=pipeline_context, **pipeline_kwargs),
                timeout=settings.pipeline_timeout_seconds,
            )
        except asyncio.TimeoutError:
            logger.error("Pipeline timed out after %.0fs", settings.pipeline_timeout_seconds)
            yield Event(
                invocation_id=ctx.invocation_id,
                author=self.name,
                message=_response_message(ctx, {
                    "error": f"The query pipeline took longer than {settings.pipeline_timeout_seconds:.0f}s and was aborted. Please try again."
                }),
            )
            return
        except LLMCallError:
            raise
        except Exception:
            logger.exception("Pipeline failed for question: %s", question)
            yield Event(
                invocation_id=ctx.invocation_id,
                author=self.name,
                message=_response_message(ctx, {"error": "The query pipeline failed unexpectedly. Please try again."}),
            )
            return

        # 4b. Dependency-aware compound query resolution (opt-in -- see
        # app/config.py's `dependent_query_resolution_enabled` and
        # app/pipeline.py's module docstring) already executed the contract
        # itself, inside the pipeline, in order to feed each dependent
        # sub-query its parent's real result before generating it -- pop the
        # internal marker (it must never reach the frontend) and remember
        # whether that happened so step 6 below doesn't run the exact same
        # queries against Prometheus/OpenSearch a second time for nothing.
        already_executed = bool(contract.pop(ALREADY_EXECUTED_MARKER, False))

        # 5. Check if it needs clarification or confirmation
        needs_clar = self._needs_clarification(contract)
        needs_conf = self._needs_confirmation(contract)

        if needs_clar:
            yield Event(
                invocation_id=ctx.invocation_id,
                author=self.name,
                message=_response_message(ctx, {"result": contract, "session_id": ctx.session.id}),
                state={
                    "previous_question": question,
                    "previous_result": contract,
                }
            )
            return

        if needs_conf:
            proposal_entry = None
            if contract.get("status") == "alert_rule_proposed":
                proposal_entry = contract
            elif contract.get("mode") == "multi":
                for entry in contract.get("results", []):
                    if entry.get("status") == "alert_rule_proposed":
                        proposal_entry = entry
                        break

            yield Event(
                invocation_id=ctx.invocation_id,
                author=self.name,
                message=json.dumps({"result": contract, "session_id": ctx.session.id}),
                state={
                    "pending_alert_proposal": proposal_entry,
                    "previous_question": question,
                    "previous_result": contract,
                }
            )
            return

        # 6. Execute contract (unless the dependency-aware path already did
        # this for us -- see 4b above).
        # execute_contract does blocking HTTP; keep it off the event loop.
        executed = contract if already_executed else await asyncio.to_thread(executor.execute_contract, contract, settings)
        # Remember a COMPLETE, successful OpenSearch answer for this question (the cache itself refuses
        # errors, partial runs, incomplete analyses and anything that is not OpenSearch). Not for a
        # dependency-resolved compound question, whose later queries depend on earlier results.
        if fresh_question and not already_executed:
            _queue_opensearch_cache_writes(
                question, cache_scope, executed, settings, skill_index, write_generation, store_plan=True)
        if plan_invalidation:
            os_plan_cache.annotate(executed, {"hit": False, "invalidation_reason": plan_invalidation})
        # Prometheus plan cache: remember the validated PLAN of a successful, eligible single Prometheus
        # execution and say what happened (miss / stored / why not / why a matching plan was rejected).
        # Not for a dependency-resolved compound question. A no-op while the cache is disabled.
        if fresh_question and not already_executed and prom_plan_cache.enabled(settings):
            await asyncio.to_thread(
                prom_plan_cache.record_miss, question, cache_scope, executed, settings, skill_index,
                prom_invalidation, prom_baseline)
        yield Event(
            invocation_id=ctx.invocation_id,
            author=self.name,
            message=_response_message(ctx, {"result": executed, "session_id": None}),
            state={
                "previous_question": None,
                "previous_result": None,
                "pending_alert_proposal": None,
            }
        )

    def _get_skill_index_or_reload(self) -> SkillIndex:
        return self._get_skill_index()

    def reload_skill(self) -> None:
        settings = get_settings()
        new_index = SkillIndex.load(
            settings.skills_root, settings.catalog_path,
            catalog_provider=_catalog_provider(settings),
        )
        self._skill_index = new_index
        # Also make new review decisions visible. With the background refresh
        # running this only wakes it (no discovery on this thread); without it,
        # it re-reads two small local files. A catalog problem is logged by the
        # runtime and keeps the previous snapshot -- it never fails a skill reload.
        try:
            catalog_runtime.get_runtime(settings).request_refresh()
        except Exception:
            logger.exception("Catalog refresh after skill reload failed; keeping the previous catalog.")

    def _needs_clarification(self, contract: dict) -> bool:
        if self._entry_needs_clarification(contract):
            return True
        if contract.get("mode") == "multi":
            return any(self._entry_needs_clarification(entry) for entry in contract.get("results", []))
        return False

    def _entry_needs_clarification(self, entry: dict) -> bool:
        if entry.get("status") == "ambiguous_metric":
            return True
        if entry.get("status") == "declined" and entry.get("reason") == "parameter_requires_clarification":
            return True
        return False

    def _needs_confirmation(self, contract: dict) -> bool:
        if self._entry_needs_confirmation(contract):
            return True
        if contract.get("mode") == "multi":
            return any(self._entry_needs_confirmation(entry) for entry in contract.get("results", []))
        return False

    def _entry_needs_confirmation(self, entry: dict) -> bool:
        return entry.get("status") == "alert_rule_proposed"


root_agent = ObservabilityQueryBuilderAgent(
    name="app",
    description="Observability natural language query construction and execution agent.",
)
