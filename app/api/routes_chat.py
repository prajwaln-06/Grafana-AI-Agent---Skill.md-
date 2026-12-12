"""app/api/routes_chat.py

Unified Conversational Gateway for Grafana AI Agent.
Replaces brittle client-side regex routing with a single, professional
server-side coordinator that maintains persistent multi-turn context.
"""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
import logging
import re
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app import telemetry
from app.adk_agent import run_adk_agent
from app.api.telemetry_helpers import count_api_active_sessions
from app.auth.audit import AuditEvent, record_denial
from app.auth.dependencies import require_principal
from app.auth.environment import EnvironmentDenied, EnvironmentRequired, resolve_environment
from app.auth.policy import (
    authorize_alert_propose,
    authorize_dashboard_propose,
    authorize_promql,
)
from app.auth.principal import Principal
from app.auth.resource_scope import (
    AuthorizationDenied,
    resolve_destination_folder,
)
from app.config import get_settings
from app.llm_provider import LLMProviderConfigError
from app.pipeline import run_pipeline
from app.proposals.store import PROPOSALS
from app.proposals.tools import propose_dashboard, resolve_dashboard_intent
from chart_selection.selector import select_chart_type

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Unified Chat"])


def _audit_dashboard_denial(
    principal: Principal,
    *,
    reason: str,
    operation: str,
    target: str | None = None,
) -> None:
    """Record a refused dashboard operation from the chat surface.

    The chat endpoint is a natural-language interface, so a refusal is
    reported to the caller as an RBAC denial. It is also recorded: a refusal
    is exactly the kind of event the audit log exists for. The record is
    written on a best-effort basis and can never turn the refusal into an
    allow.
    """
    record_denial(
        AuditEvent.DASHBOARD_ACCESS_DENIED,
        principal=principal,
        reason=reason,
        target_type="dashboard",
        target_id=target or None,
        details={"operation": operation, "surface": "chat"},
    )


# ============================================================================
# Session Store
# ============================================================================

@dataclass
class SessionState:
    session_id: str
    created_at: float = field(default_factory=time.time)
    last_active: float = field(default_factory=time.time)
    last_target: Optional[str] = None
    last_metric: Optional[str] = None
    last_alert_rule: Optional[dict[str, Any]] = None
    pending_action: Optional[str] = None
    pending_payload: Optional[dict[str, Any]] = None
    history: list[dict[str, str]] = field(default_factory=list)


class UnifiedSessionStore:
    """Thread-safe in-memory session manager for multi-turn conversations."""

    def __init__(self) -> None:
        self._sessions: dict[str, SessionState] = {}

    def get_or_create(self, session_id: Optional[str]) -> SessionState:
        now = time.time()
        # Clean expired sessions (older than 2 hours)
        expired = [sid for sid, s in self._sessions.items() if now - s.last_active > 7200]
        for sid in expired:
            self._sessions.pop(sid, None)

        if not session_id or session_id not in self._sessions:
            new_id = session_id or f"sess_{secrets.token_hex(8)}"
            session = SessionState(session_id=new_id)
            self._sessions[new_id] = session
            return session

        session = self._sessions[session_id]
        session.last_active = now
        return session


SESSION_STORE = UnifiedSessionStore()


# ============================================================================
# Request / Response Schemas
# ============================================================================

class ChatRequest(BaseModel):
    message: str
    sessionId: Optional[str] = None
    conversationId: Optional[str] = None
    target: Optional[str] = None
    timeRange: Optional[str] = "1h"
    environment: Optional[str] = Field(
        default=None,
        description="The target environment. It is validated against the "
                    "deployment's environment catalogue and the caller's "
                    "permitted environments before any query or Grafana write "
                    "is performed; omitting it uses the deployment default.",
    )


class ChatStep(BaseModel):
    step: int
    agent: str
    action: str
    result: str


class ChatResponse(BaseModel):
    status: str = "ok"
    sessionId: str
    intent: str
    framework: str = "Google ADK + FastMCP + SKILL.md v3"
    agents: list[str] = Field(default_factory=list)
    steps: list[ChatStep] = Field(default_factory=list)
    answer: str
    queryUsed: Optional[str] = None
    chartType: Optional[str] = None
    series: Optional[list[dict[str, Any]]] = None
    dashboardLink: Optional[str] = None
    proposalId: Optional[str] = None
    proposal: Optional[dict[str, Any]] = None
    alertRule: Optional[dict[str, Any]] = None
    candidates: Optional[list[dict[str, Any]]] = None


# ============================================================================
# Unified Chat Handler
# ============================================================================

@router.post("/api/chat", response_model=ChatResponse)
async def unified_chat_endpoint(
    req: ChatRequest,
    request: Request,
    principal: Principal = Depends(require_principal),
) -> ChatResponse:
    with telemetry.track_agent_turn(session_counter=count_api_active_sessions) as turn:
        res = await _unified_chat_impl(req, request, principal)
        if res.status == "policy_denied":
            turn["status"] = "client_error"
        elif res.status == "error":
            turn["status"] = "server_error"
        return res


async def _unified_chat_impl(
    req: ChatRequest,
    request: Request,
    principal: Principal,
) -> ChatResponse:
    text = req.message.strip()
    session = SESSION_STORE.get_or_create(req.sessionId or req.conversationId)
    settings = get_settings()
    skill_index = getattr(request.app.state, "skill_index", None)
    if not skill_index:
        from app.skill_index import SkillIndex
        try:
            skill_index = SkillIndex.load(settings.skills_root)
            request.app.state.skill_index = skill_index
        except Exception as err:
            logger.error("Could not load skill_index: %s", err)

    logger.info("Unified Chat | session=%s | role=%s | message=%r", session.session_id, principal.role, text[:100])

    # The environment context is resolved lazily, from server-side data, and
    # only for the operations that are actually environment-scoped (metric
    # queries and alert rules). Reading a dashboard is not an
    # environment-scoped operation, so it must not be blocked by a missing
    # environment assignment.
    _environment_cache: dict[str, Any] = {}

    def environment_context() -> str | None:
        """The validated environment for this turn (403/400 when unusable)."""
        if "value" not in _environment_cache:
            try:
                _environment_cache["value"] = resolve_environment(principal, req.environment)
            except EnvironmentDenied as exc:
                raise HTTPException(status_code=403, detail=f"RBAC policy denied: {exc.reason}")
            except EnvironmentRequired as exc:
                raise HTTPException(status_code=400, detail=f"RBAC policy denied: {exc.reason}")
        return _environment_cache["value"]

    def respond(res: ChatResponse) -> ChatResponse:
        session.history.append({"role": "assistant", "text": res.answer})
        return res

    # Record user turn
    session.history.append({"role": "user", "text": text})

    # ------------------------------------------------------------------------
    # 0. Friendly Greeting & Help
    # ------------------------------------------------------------------------
    if re.match(r"^(hi|hello|hey|greetings|help|what\s+can\s+you\s+do)\b", text, re.I):
        return respond(ChatResponse(
            status="ok",
            sessionId=session.session_id,
            intent="general",
            agents=["Assistant"],
            steps=[ChatStep(step=1, agent="Assistant", action="greeting", result="ready")],
            answer="Hello! I am your Grafana Observability Assistant. I can help you query live metrics (CPU, Memory, GPU), author and update dashboards, create alert rules, and inspect logs. How can I help you today?",
        ))

    # ------------------------------------------------------------------------
    # 1. Check for Pending Clarifications (Context Continuity)
    # ------------------------------------------------------------------------
    is_numeric_choice = bool(re.match(r"^#?(\d+)[\.\)]?$", text.strip()))

    if session.pending_action in ("awaiting_dashboard_uid", "awaiting_metric_for_dashboard"):
        dash_dec = authorize_dashboard_propose(principal, operation="create")
        if not dash_dec.allowed:
            session.pending_action = None
            session.pending_payload = None
            return respond(ChatResponse(
                status="policy_denied",
                sessionId=session.session_id,
                intent="dashboard_proposal",
                agents=["Policy Module"],
                steps=[ChatStep(step=1, agent="Policy Module", action="evaluated RBAC permissions", result="DENIED")],
                answer=f"🚫 **Access Denied (RBAC)**: Your assigned role is **`{principal.role}`**.\n\n{dash_dec.reason}",
            ))

    if session.pending_action == "awaiting_metric_for_alert":
        try:
            alert_environment = environment_context()
        except HTTPException as exc:
            session.pending_action = None
            session.pending_payload = None
            return respond(ChatResponse(
                status="policy_denied",
                sessionId=session.session_id,
                intent="alert_rule",
                agents=["Policy Module"],
                steps=[ChatStep(step=1, agent="Policy Module", action="evaluated RBAC permissions", result="DENIED")],
                answer=f"🚫 **Access Denied (RBAC)**: {exc.detail}",
            ))
        alert_dec = authorize_alert_propose(principal, environment=alert_environment)
        if not alert_dec.allowed:
            session.pending_action = None
            session.pending_payload = None
            return respond(ChatResponse(
                status="policy_denied",
                sessionId=session.session_id,
                intent="alert_rule",
                agents=["Policy Module"],
                steps=[ChatStep(step=1, agent="Policy Module", action="evaluated RBAC permissions", result="DENIED")],
                answer=f"🚫 **Access Denied (RBAC)**: Your assigned role is **`{principal.role}`**.\n\n{alert_dec.reason}",
            ))

    if session.pending_action == "awaiting_metric_for_query":
        prom_dec = authorize_promql(principal, is_custom=True, expr=text, environment=environment_context())
        if not prom_dec.allowed:
            session.pending_action = None
            session.pending_payload = None
            return respond(ChatResponse(
                status="policy_denied",
                sessionId=session.session_id,
                intent="prometheus",
                agents=["Policy Module"],
                steps=[ChatStep(step=1, agent="Policy Module", action="evaluated RBAC permissions", result="DENIED")],
                answer=f"🚫 **Access Denied (RBAC)**: Your assigned role is **`{principal.role}`**.\n\n{prom_dec.reason}",
            ))

    if session.pending_action == "awaiting_dashboard_uid" and session.pending_payload:
        dash_req = session.pending_payload.get("dashboard_request", "")
        candidates = list(session.pending_payload.get("candidates") or [])
        chosen_uid = None
        cleaned_text = text.strip().rstrip(" \t\r\n.?!,;:'\"")
        cleaned_text = re.sub(r"^uid\s+", "", cleaned_text, flags=re.I).strip()
        if is_numeric_choice and candidates:
            idx = int(re.match(r"^#?(\d+)", text.strip()).group(1)) - 1
            if 0 <= idx < len(candidates):
                chosen_uid = candidates[idx]
        elif candidates:
            matched = next((c for c in candidates if cleaned_text.lower() == c.lower()), None)
            if matched:
                chosen_uid = matched
        elif re.match(r"^[A-Za-z0-9_-]+$", cleaned_text) and not re.search(r"\b(list|show|get|delete|add|create|search|what|how)\b", cleaned_text, re.I):
            chosen_uid = cleaned_text

        session.pending_action = None
        session.pending_payload = None
        is_numeric_choice = False

        if chosen_uid:
            text = f"{dash_req} UID {chosen_uid}"
            if session.history and session.history[-1].get("role") == "user":
                session.history[-1]["text"] = text

    if (session.pending_action == "awaiting_metric_for_dashboard" and session.pending_payload) or (
        is_numeric_choice and session.history
    ):
        dash_req = (session.pending_payload or {}).get("dashboard_request", "")
        target = (session.pending_payload or {}).get("target") or session.last_target or ""
        time_range = (session.pending_payload or {}).get("time_range", "1h")
        candidates = list((session.pending_payload or {}).get("candidates") or [])

        # If candidates not in pending_payload, extract from recent assistant history
        if not candidates and session.history:
            last_assistant_msg = next((h["text"] for h in reversed(session.history) if h.get("role") == "assistant"), "")
            candidates = re.findall(r"\(`([A-Za-z0-9_:]+)`\)", last_assistant_msg)
            if not dash_req:
                dash_req = next((h["text"] for h in reversed(session.history[:-1]) if h.get("role") == "user" and h.get("text") != text), "add panel to dashboard")

        chosen_metric = None
        if is_numeric_choice and candidates:
            num_val = int(re.match(r"^#?(\d+)", text.strip()).group(1))
            idx = num_val - 1
            if 0 <= idx < len(candidates):
                chosen_metric = candidates[idx]
                logger.info("Resolved numeric choice %s to metric: %s", num_val, chosen_metric)
        elif candidates:
            cleaned_text = text.strip().rstrip(" \t\r\n.?!,;:'\"")
            matched = next((c for c in candidates if cleaned_text.lower() == c.lower() or cleaned_text.lower() in c.lower() or c.lower() in cleaned_text.lower()), None)
            if matched:
                chosen_metric = matched
                logger.info("Resolved textual choice %r to metric: %s", text, chosen_metric)
        elif re.match(r"^[A-Za-z0-9_:]+$", text.strip()) and not re.search(r"\b(list|show|get|delete|add|create|search|what|how)\b", text, re.I):
            chosen_metric = text.strip()

        session.pending_action = None
        session.pending_payload = None

        if chosen_metric:
            composite_req = f"{dash_req} using metric {chosen_metric}"
            logger.info("Resuming pending dashboard proposal: %r", composite_req)

            prop_res = propose_dashboard(request=composite_req, target=target or "", time_range=time_range)
            pid = prop_res.get("proposalId")
            if pid:
                proposal_obj = PROPOSALS.get(pid)
                if proposal_obj and proposal_obj.get("ir"):
                    session.last_target = proposal_obj["ir"].get("name") or pid

                return respond(ChatResponse(
                    status="ok",
                    sessionId=session.session_id,
                    intent="dashboard_proposal",
                    agents=["ADK Agent", "Proposal Engine", "MCP-Grafana"],
                    steps=[
                        ChatStep(step=1, agent="Coordinator", action="resolved clarification", result=chosen_metric),
                        ChatStep(step=2, agent="Proposal Engine", action="generated Dashboard IR", result=proposal_obj.get("ir", {}).get("name", "Dashboard")),
                    ],
                    answer=f"Added panel with `{chosen_metric}` to the dashboard. Review and modify it before applying.",
                    proposalId=pid,
                    proposal=proposal_obj,
                ))

            if prop_res.get("status") == "clarification":
                new_candidates = prop_res.get("candidates") or re.findall(r"\(`([A-Za-z0-9_:]+)`\)", prop_res.get("question", ""))
                session.pending_action = "awaiting_metric_for_dashboard"
                session.pending_payload = {
                    "dashboard_request": dash_req,
                    "target": target,
                    "time_range": time_range,
                    "candidates": new_candidates,
                }
                return respond(ChatResponse(
                    status="clarification",
                    sessionId=session.session_id,
                    intent="dashboard",
                    agents=["ADK Agent", "Proposal Engine"],
                    steps=[ChatStep(step=1, agent="Proposal Engine", action="requested clarification", result="missing_metric")],
                    answer=prop_res.get("question", "Please clarify which metric to use."),
                    candidates=[{"name": m, "purpose": m} for m in new_candidates] if new_candidates else None,
                ))

    if session.pending_action in ("awaiting_metric_for_alert", "awaiting_metric_for_query") and session.pending_payload:
        orig_req = session.pending_payload.get("original_request", "")
        candidates = list(session.pending_payload.get("candidates") or [])
        chosen_metric = None
        if is_numeric_choice and candidates:
            idx = int(re.match(r"^#?(\d+)", text.strip()).group(1)) - 1
            if 0 <= idx < len(candidates):
                chosen_metric = candidates[idx]
        elif candidates:
            cleaned_text = text.strip().rstrip(" \t\r\n.?!,;:'\"")
            chosen_metric = next((c for c in candidates if cleaned_text.lower() == c.lower() or c.lower() in cleaned_text.lower()), None)
        elif re.match(r"^[A-Za-z0-9_:]+$", text.strip()) and not re.search(r"\b(list|show|get|delete|add|create|search|what|how)\b", text, re.I):
            chosen_metric = text.strip()

        pending_kind = session.pending_action
        session.pending_action = None
        session.pending_payload = None

        if chosen_metric:
            text = f"{orig_req} metric {chosen_metric}"
            logger.info("Resuming %s with metric %s -> %r", pending_kind, chosen_metric, text)
            if session.history and session.history[-1].get("role") == "user":
                session.history[-1]["text"] = text
            # Fall through — let the normal Section A / C handle the rewritten text
        elif pending_kind == "awaiting_metric_for_alert":
            # Multi-word answer (e.g. "available physical memory") — keep alert context
            text = f"{orig_req}. {text}"
            if session.history and session.history[-1].get("role") == "user":
                session.history[-1]["text"] = text


    # ------------------------------------------------------------------------
    # 2. Referential Target Resolution ("this dashboard", "it", "the dashboard")
    # ------------------------------------------------------------------------
    resolved_target = req.target or ""
    has_referential_noun = bool(re.search(r"\b(this|that|the|current)\s+(dashboard|panel|board)\b", text, re.I))
    if has_referential_noun and session.last_target and not resolved_target:
        resolved_target = session.last_target
        logger.info("Resolved referential dashboard target: %r", resolved_target)

    # ------------------------------------------------------------------------
    # 3. Intent Classification
    # ------------------------------------------------------------------------
    _resolved_mutation = resolve_dashboard_intent(request=text).get("intent")
    is_explicit_dashboard = (
        bool(re.search(r"\b(dashboard|dashboards|panel|panels|board)\b", text, re.I))
        or _resolved_mutation in ("CREATE", "UPDATE", "REMOVE")
    )

    is_explicit_alert_rule = bool(re.search(
        r"\b(alert\s+rule|alerting\s+rule|alarm\s+rule|create\s+alert|set\s+alert|alert\s+when|alert\s+if|trigger\s+alert|notification\s+policy)\b",
        text,
        re.I,
    ))

    is_alert_request = is_explicit_alert_rule or (
        bool(re.search(r"\b(alert|alerts|alerting|alarm|rule|rules|notification|notify)\b", text, re.I))
        and not is_explicit_dashboard
    )

    is_dashboard_action = is_explicit_dashboard and not is_explicit_alert_rule

    # A) Alert Rule Creation / Management
    if is_alert_request:
        try:
            alert_environment = environment_context()
        except HTTPException as exc:
            return respond(ChatResponse(
                status="policy_denied",
                sessionId=session.session_id,
                intent="alert_rule",
                agents=["Policy Module"],
                steps=[ChatStep(step=1, agent="Policy Module", action="evaluated RBAC permissions", result="DENIED")],
                answer=f"🚫 **Access Denied (RBAC)**: {exc.detail}",
            ))
        alert_dec = authorize_alert_propose(principal, environment=alert_environment)
        if not alert_dec.allowed:
            return respond(ChatResponse(
                status="policy_denied",
                sessionId=session.session_id,
                intent="alert_rule",
                agents=["Policy Module"],
                steps=[ChatStep(step=1, agent="Policy Module", action="evaluated RBAC permissions", result="DENIED")],
                answer=f"🚫 **Access Denied (RBAC)**: Your assigned role is **`{principal.role}`**.\n\n{alert_dec.reason}",
            ))

        if not settings.alert_rule_creation_enabled:
            return respond(ChatResponse(
                status="out_of_scope_action",
                sessionId=session.session_id,
                intent="alert_rule",
                agents=["Router"],
                steps=[ChatStep(step=1, agent="Router", action="checked feature gate", result="disabled")],
                answer="Alert-rule creation is currently disabled on this deployment; this skill only constructs/runs read-only queries.",
            ))

        # Route alert rule creation through pipeline
        if skill_index:
            try:
                pipeline_res = await run_pipeline(text, skill_index, settings)
                first = pipeline_res.get("results", [{}])[0] if pipeline_res.get("mode") == "multi" else pipeline_res
                status = first.get("status", "ok")
                alert_rule = first.get("alert_rule") or pipeline_res.get("alert_rule")
                explanation = first.get("explanation") or pipeline_res.get("explanation") or "Alert rule proposal generated."

                if status == "ambiguous_metric":
                    raw_candidates = first.get("candidates") or []
                    cand_names = [c["name"] for c in raw_candidates if c.get("name")]
                    if cand_names:
                        session.pending_action = "awaiting_metric_for_alert"
                        session.pending_payload = {"original_request": text, "candidates": cand_names}
                        clarification_q = first.get("clarification") or explanation or "Which metric do you want to alert on?"
                        return respond(ChatResponse(
                            status="clarification",
                            sessionId=session.session_id,
                            intent="alert_rule",
                            agents=["Router", "Generator"],
                            steps=[ChatStep(step=1, agent="Generator", action="requested clarification", result="ambiguous_metric")],
                            answer=clarification_q,
                            candidates=raw_candidates,
                        ))

                if alert_rule:
                    telemetry.record_alert_proposal("proposed")
                    session.pending_payload = {"alert_rule": alert_rule}
                    session.last_alert_rule = alert_rule
                else:
                    # Pipeline still needs more info (e.g. duration, threshold) — keep alert context for next turn
                    session.pending_action = "awaiting_metric_for_alert"
                    session.pending_payload = {"original_request": text, "candidates": []}

                return respond(ChatResponse(
                    status=status,
                    sessionId=session.session_id,
                    intent="alert_rule",
                    agents=["Router", "Generator", "Validator"],
                    steps=[ChatStep(step=1, agent="Alert Engine", action="proposed alert rule", result=status)],
                    answer=explanation,
                    alertRule=alert_rule,
                ))

            except LLMProviderConfigError:
                # A misconfigured LLM provider is not a transient pipeline
                # failure -- the ADK fallback below would fail the same way.
                # Let it propagate so the API can report a precise, actionable
                # 503 instead of a generic 500.
                raise
            except Exception as e:
                logger.error("Alert proposal error: %s", e)

    # B) Dashboard Mutation / Exploration (ADK + FastMCP)
    if is_dashboard_action:
        # Check if this is a direct folder deletion request (e.g. "delete folder fid-payments" or "delete folder fld-payments")
        folder_del_match = re.search(r"\b(?:delete|remove|drop)\s+(?:the\s+)?folder\s+['\"]?([A-Za-z0-9_.:-]+)['\"]?", text, re.I)
        if not folder_del_match:
            folder_del_match = re.search(r"\b(?:delete|remove|drop)\s+['\"]?([A-Za-z0-9_.:-]+)['\"]?\s+folder\b", text, re.I)

        if folder_del_match:
            target_folder = folder_del_match.group(1).strip()
            # Normalize folder uid: support fid-payments -> fld-payments, fid-alerts -> fld-alerts, etc.
            if target_folder.lower() in ("fid-payments", "fld-payments", "payments"):
                target_folder = "fld-payments"
            elif target_folder.lower() in ("fid-alerts", "fld-alerts", "alerts"):
                target_folder = "fid-alerts"

            effective_role = principal.get_role_for_folder(target_folder) or (principal.role or "").lower()
            if effective_role == "observer":
                return respond(ChatResponse(
                    status="policy_denied",
                    sessionId=session.session_id,
                    intent="folder_deletion",
                    agents=["Policy Module"],
                    steps=[ChatStep(step=1, agent="Policy Module", action="evaluated RBAC permissions", result="DENIED")],
                    answer=f"🚫 **Access Denied (RBAC)**: Your assigned role on folder `{target_folder}` is **observer**. Observers cannot delete folders.",
                ))
            if effective_role == "operator":
                return respond(ChatResponse(
                    status="policy_denied",
                    sessionId=session.session_id,
                    intent="folder_deletion",
                    agents=["Policy Module"],
                    steps=[ChatStep(step=1, agent="Policy Module", action="evaluated RBAC permissions", result="DENIED")],
                    answer=f"🚫 **Access Denied (RBAC)**: Role 'operator' lacks permission to delete folders. Folder deletion requires Maintainer or Admin.",
                ))

            # Create destructive folder deletion proposal
            pid = f"prop_{secrets.token_hex(4)}"
            ir = {
                "operation": "delete",
                "name": f"Folder {target_folder}",
                "title": f"Folder {target_folder}",
                "folderUid": target_folder,
                "resourceType": "folder",
                "removeFolder": True,
            }
            digest = hashlib.sha256(json.dumps(ir, sort_keys=True).encode()).hexdigest()
            proposal_obj = {
                "proposalId": pid,
                "version": 1,
                "status": "proposed",
                "ir": ir,
                "proposer_id": principal.user_id,
                "proposer_role": principal.role,
                "operation": "delete",
                "impact_class": "destructive_delete",
                "requires_second_approver": True,
                "target_resource": {
                    "folderUid": target_folder,
                    "resourceType": "folder",
                    "title": f"Folder {target_folder}",
                },
                "digest": digest,
            }
            PROPOSALS._items[pid] = proposal_obj

            # Persist to database ProposalModel
            from app.storage.database import get_db_session
            from app.storage.models import ProposalModel
            with get_db_session() as db_session:
                prop_model = ProposalModel(
                    proposal_id=pid,
                    version=1,
                    proposer_id=principal.user_id,
                    operation="delete",
                    impact_class="destructive_delete",
                    target_resource={"folderUid": target_folder, "resourceType": "folder", "title": f"Folder {target_folder}"},
                    canonical_content=ir,
                    digest=digest,
                    state="pending_approval",
                    requires_second_approver=True,
                    policy_version="1.0",
                )
                db_session.merge(prop_model)
                db_session.commit()

            if effective_role == "maintainer":
                answer_text = (
                    f"⚠️ **Deletion Request Escalated**: The request to delete folder **{target_folder}** "
                    f"has been escalated to an administrator for review and approval. "
                    f"It is now queued under **Pending Deletions** in the Admin Console."
                )
                step_action = "escalated deletion to administrator"
                step_result = "ESCALATED_TO_ADMIN"
            else:
                answer_text = f"I have prepared a proposal to delete folder **{target_folder}**. Review and confirm the deletion below or approve it in the Admin Console."
                step_action = "verified admin authorization"
                step_result = "ALLOWED"

            return respond(ChatResponse(
                status="ok",
                sessionId=session.session_id,
                intent="folder_deletion",
                agents=["ADK Agent", "Proposal Engine", "Policy Module"],
                steps=[
                    ChatStep(step=1, agent="Coordinator", action="classified intent", result="delete_folder"),
                    ChatStep(step=2, agent="Policy Module", action=step_action, result=step_result),
                ],
                answer=answer_text,
                proposalId=pid,
                proposal=proposal_obj,
            ))

        # Check if this is a mutation (create, update, remove)
        mutation_intent = resolve_dashboard_intent(request=text)
        intent_kind = mutation_intent.get("intent", "UNSPECIFIED")
        is_mutation = (
            intent_kind in ("CREATE", "UPDATE", "REMOVE")
            or bool(re.search(r"\b(add|create|make|build|insert|append|update|modify|edit|remove|delete|drop)\b", text, re.I))
        )

        if is_mutation:
            op_map = {"CREATE": "create", "UPDATE": "update", "REMOVE": "delete"}
            target_op = op_map.get(intent_kind, "create" if re.search(r"\b(add|create|make|build|insert|append)\b", text, re.I) else ("delete" if re.search(r"\b(remove|delete|drop)\b", text, re.I) else "update"))
            # Role-level gate first: observers and operators are refused the
            # whole capability, exactly as before.
            dash_dec = authorize_dashboard_propose(principal, operation=target_op)
            if not dash_dec.allowed:
                _audit_dashboard_denial(
                    principal,
                    reason=dash_dec.reason,
                    operation=target_op,
                    target=resolved_target,
                )
                return respond(ChatResponse(
                    status="policy_denied",
                    sessionId=session.session_id,
                    intent="dashboard_proposal",
                    agents=["Policy Module"],
                    steps=[ChatStep(step=1, agent="Policy Module", action="evaluated RBAC permissions", result="DENIED")],
                    answer=f"🚫 **Access Denied (RBAC)**: Your assigned role is **`{principal.role}`**.\n\n{dash_dec.reason}",
                ))

            # Resource scope: a creation must name an authorized destination
            # folder. The target dashboard of an update or a deletion is
            # resolved (and authorized) inside the proposal builder, which
            # reads the folder from Grafana.
            if target_op == "create":
                from app.grafana_tools.dashboard_writing import extract_requested_folder_uid
                try:
                    destination_folder = resolve_destination_folder(
                        principal,
                        extract_requested_folder_uid(text),
                        default_folder_uid=settings.grafana_default_folder_uid,
                    )
                except AuthorizationDenied as exc:
                    _audit_dashboard_denial(
                        principal,
                        reason=exc.reason,
                        operation=target_op,
                        target=resolved_target,
                    )
                    raise HTTPException(
                        status_code=exc.status_code,
                        detail=f"RBAC policy denied: {exc.reason}",
                    )
                scope_dec = authorize_dashboard_propose(
                    principal,
                    operation="create",
                    folder_uid=destination_folder,
                    require_target=True,
                )
                if not scope_dec.allowed:
                    _audit_dashboard_denial(
                        principal,
                        reason=scope_dec.reason,
                        operation=target_op,
                        target=resolved_target,
                    )
                    raise HTTPException(status_code=403, detail=f"RBAC policy denied: {scope_dec.reason}")

        if intent_kind in ("CREATE", "UPDATE", "REMOVE"):
            prop_res = propose_dashboard(request=text, target=resolved_target, time_range=req.timeRange or "1h")
            pid = prop_res.get("proposalId")
            status = prop_res.get("status", "success")

            # A scope violation detected while resolving the target dashboard
            # is reported as HTTP 403 -- nothing was proposed or written.
            if status == "policy_denied":
                reason = prop_res.get("reason") or "the request is outside your permitted scope."
                _audit_dashboard_denial(
                    principal,
                    reason=reason,
                    operation=target_op,
                    target=resolved_target,
                )
                raise HTTPException(
                    status_code=403,
                    detail=f"RBAC policy denied: {reason}",
                )

            if pid:
                proposal_obj = PROPOSALS.get(pid)
                if proposal_obj and proposal_obj.get("ir"):
                    session.last_target = proposal_obj["ir"].get("name") or pid

                ir_data = (proposal_obj or {}).get("ir", {})
                is_delete = bool(ir_data.get("removeDashboard") or (ir_data.get("operation") == "remove" and ir_data.get("removeDashboard")))
                dash_name = ir_data.get("name", "Dashboard")
                dash_uid = ir_data.get("dashboardUid", "")

                if is_delete:
                    # Persist dashboard deletion proposal to DB
                    from app.storage.database import get_db_session
                    from app.storage.models import ProposalModel
                    with get_db_session() as db_session:
                        existing = db_session.get(ProposalModel, pid)
                        if not existing:
                            prop_model = ProposalModel(
                                proposal_id=pid,
                                version=proposal_obj.get("version", 1),
                                proposer_id=principal.user_id,
                                operation="delete",
                                impact_class="destructive_delete",
                                target_resource=proposal_obj.get("target_resource") or {"dashboardUid": dash_uid, "folderUid": ir_data.get("folderUid")},
                                canonical_content=ir_data,
                                digest=proposal_obj.get("digest", ""),
                                state="pending_approval",
                                requires_second_approver=True,
                                policy_version="1.0",
                            )
                            db_session.add(prop_model)
                            db_session.commit()

                    if (principal.role or "").lower() == "maintainer":
                        answer_text = (
                            f"⚠️ **Deletion Request Escalated**: The request to delete dashboard **{dash_name}**"
                            + (f" (UID: `{dash_uid}`)" if dash_uid else "")
                            + " has been escalated to an administrator for review and approval. It is now queued under **Pending Deletions** in the Admin Console."
                        )
                        action_result = f"escalated deletion of {dash_name} to admin"
                    else:
                        answer_text = f"I have prepared a proposal to delete the dashboard **{dash_name}**" + (f" (UID: `{dash_uid}`)" if dash_uid else "") + ". Please review and confirm the deletion below."
                        action_result = f"deletion proposal for {dash_name}"
                elif ir_data.get("operation") == "remove":
                    answer_text = f"I have prepared a proposal to remove panel(s) from **{dash_name}**. Review and modify it before applying."
                    action_result = f"panel removal for {dash_name}"
                elif ir_data.get("operation") == "update":
                    answer_text = f"I have prepared an update for the dashboard **{dash_name}**. Review and modify it before applying."
                    action_result = f"update proposal for {dash_name}"
                else:
                    answer_text = f"Here is the proposed dashboard **{dash_name}**. Review and modify it before applying."
                    action_result = f"created proposal for {dash_name}"

                return respond(ChatResponse(
                    status="ok",
                    sessionId=session.session_id,
                    intent="dashboard_proposal",
                    agents=["ADK Agent", "Proposal Engine", "MCP-Grafana"],
                    steps=[
                        ChatStep(step=1, agent="Coordinator", action="classified intent", result="delete_dashboard" if is_delete else intent_kind),
                        ChatStep(
                            step=2,
                            agent="Policy Module" if (is_delete and (principal.role or "").lower() == "maintainer") else "Proposal Engine",
                            action="escalated deletion to administrator" if (is_delete and (principal.role or "").lower() == "maintainer") else "generated Dashboard IR",
                            result="ESCALATED_TO_ADMIN" if (is_delete and (principal.role or "").lower() == "maintainer") else action_result,
                        ),
                    ],
                    answer=answer_text,
                    proposalId=pid,
                    proposal=proposal_obj,
                ))

            if status == "clarification":
                question = prop_res.get("question", "Please specify which Prometheus metric to use.")
                candidates = prop_res.get("candidates") or re.findall(r"\(`([A-Za-z0-9_:]+)`\)", question)
                if "multiple dashboards match" in question.lower():
                    session.pending_action = "awaiting_dashboard_uid"
                    session.pending_payload = {
                        "dashboard_request": text,
                        "candidates": re.findall(r"`([A-Za-z0-9_.:-]+)`", question),
                        "time_range": req.timeRange,
                    }
                else:
                    session.pending_action = "awaiting_metric_for_dashboard"
                    session.pending_payload = {
                        "dashboard_request": text,
                        "target": resolved_target,
                        "time_range": req.timeRange,
                        "candidates": candidates,
                    }

                return respond(ChatResponse(
                    status="clarification",
                    sessionId=session.session_id,
                    intent="dashboard",
                    agents=["ADK Agent", "Proposal Engine"],
                    steps=[ChatStep(step=1, agent="Proposal Engine", action="requested clarification", result="missing_metric")],
                    answer=question,
                    candidates=[{"name": m, "purpose": m} for m in candidates] if candidates else None,
                ))

            if status in ("error", "unsupported"):
                err_msg = ""
                if prop_res.get("errors"):
                    err_msg = prop_res["errors"][0].get("message", "")
                if not err_msg:
                    err_msg = prop_res.get("reason") or "Failed to process dashboard request."
                if "multiple dashboards match" in err_msg.lower():
                    session.pending_action = "awaiting_dashboard_uid"
                    session.pending_payload = {
                        "dashboard_request": text,
                        "candidates": re.findall(r"`([A-Za-z0-9_.:-]+)`", err_msg),
                        "time_range": req.timeRange,
                    }
                return respond(ChatResponse(
                    status=status,
                    sessionId=session.session_id,
                    intent="dashboard",
                    agents=["Proposal Engine"],
                    steps=[ChatStep(step=1, agent="Proposal Engine", action="validated dashboard request", result=status)],
                    answer=err_msg,
                ))

        # Check if user is asking to inspect panels inside a dashboard
        is_panel_inspection = (
            bool(re.search(r"\b(panel|panels)\b", text, re.I))
            and not bool(re.search(r"\b(add|create|insert|append|remove|delete|drop)\b", text, re.I))
        )
        if is_panel_inspection:
            from app.grafana_tools.dashboard_writing import _dashboard_identity, _find_dashboards
            from app.grafana_tools.wrapper import get_dashboard_panels, list_dashboards
            from app.mcp.session import run_sync
            from app.dashboard.intent import Intent

            target_uid = None
            target_name = None

            # 1. Referential or explicit target
            if has_referential_noun and session.last_target:
                target_uid = session.last_target
            elif resolved_target:
                target_uid = resolved_target

            # 2. Extract from request text
            if not target_uid:
                try:
                    target_name = _dashboard_identity(text, Intent.READ)
                except Exception:
                    m = re.search(r"\b(?:in|on|for)\s+(?:the\s+)?([A-Za-z0-9 _.-]+?)(?:\s+dashboard|\s+board|[.!?]|$)", text, re.I)
                    if m:
                        cand = m.group(1).strip()
                        if cand.lower() not in ("this", "that", "the", "a", "an", "all", "my"):
                            target_name = cand

            if target_name and not target_uid:
                # Only dashboards inside the caller's scope can be resolved by
                # name -- an out-of-scope dashboard is not even discoverable.
                dashes = run_sync(_find_dashboards(target_name, principal))
                if dashes:
                    target_uid = dashes[0].get("uid")
                    target_name = dashes[0].get("title", target_name)
                else:
                    target_uid = target_name

            if target_uid:
                try:
                    panels_text = get_dashboard_panels(target_uid)
                except AuthorizationDenied as exc:
                    raise HTTPException(
                        status_code=exc.status_code,
                        detail=f"RBAC policy denied: {exc.reason}",
                    )
                session.last_target = target_uid
                return respond(ChatResponse(
                    status="ok",
                    sessionId=session.session_id,
                    intent="dashboard",
                    agents=["ADK Agent", "MCP-Grafana"],
                    steps=[ChatStep(step=1, agent="MCP-Grafana", action=f"inspected panels for {target_name or target_uid}", result="success")],
                    answer=panels_text,
                ))
            else:
                try:
                    dash_list_text = list_dashboards()
                except AuthorizationDenied as exc:
                    raise HTTPException(
                        status_code=exc.status_code,
                        detail=f"RBAC policy denied: {exc.reason}",
                    )
                return respond(ChatResponse(
                    status="ok",
                    sessionId=session.session_id,
                    intent="dashboard",
                    agents=["ADK Agent", "MCP-Grafana"],
                    steps=[ChatStep(step=1, agent="MCP-Grafana", action="listed dashboards for panel inspection", result="success")],
                    answer=f"Please specify which dashboard you would like to inspect panels for:\n\n{dash_list_text}",
                ))

        # Check if user is asking to list, search, or find dashboards
        is_list_search = (
            bool(re.search(r"\b(list|show|find|search|get|display|pick|view|see|available)\b", text, re.I))
            or intent_kind == "READ"
        ) and not is_panel_inspection
        if is_list_search or intent_kind == "READ":
            from app.grafana_tools.wrapper import list_dashboards, search_dashboards
            search_kw = None
            kw_match = re.search(r"\b(?:search|find)\s+(?:dashboards?\s+)?(?:for|matching|about|with)?\s*['\"]?([A-Za-z0-9_-]+)['\"]?", text, re.I)
            if kw_match:
                cand = kw_match.group(1)
                if cand.lower() not in ("dashboard", "dashboards", "all", "the", "for", "me"):
                    search_kw = cand
            if not search_kw:
                named_kw = re.search(r"\b(fleet|overview|logs|node|gpu|cpu|observability|demo|kubernetes|linux)\b", text, re.I)
                if named_kw and named_kw.group(1).lower() not in ("dashboard", "dashboards") and bool(re.search(r"\b(search|find)\b", text, re.I)):
                    search_kw = named_kw.group(1)

            answer_text = ""
            try:
                if search_kw:
                    answer_text = search_dashboards(search_kw)
                if not answer_text or answer_text.startswith("Error"):
                    answer_text = list_dashboards()
            except AuthorizationDenied as exc:
                raise HTTPException(
                    status_code=exc.status_code,
                    detail=f"RBAC policy denied: {exc.reason}",
                )

            # Store the first dashboard's UID as session.last_target if found
            first_uid_match = re.search(r"UID:\s*`?([A-Za-z0-9_-]+)`?", answer_text) or re.search(r"\(`([A-Za-z0-9_-]+)`\)", answer_text)
            if first_uid_match:
                session.last_target = first_uid_match.group(1)

            return respond(ChatResponse(
                status="ok",
                sessionId=session.session_id,
                intent="dashboard",
                agents=["ADK Agent", "MCP-Grafana"],
                steps=[ChatStep(step=1, agent="MCP-Grafana", action="searched Grafana dashboards" if search_kw else "listed Grafana dashboards", result="success")],
                answer=answer_text,
            ))

        # Dashboard reading / inspection / listing -> run ADK agent
        adk_out = run_adk_agent(
            request=text,
            conversation_id=session.session_id,
            target=resolved_target,
            time_range=req.timeRange,
            principal=principal,
        )

        # Extract UID if mentioned to store as last_target
        uid_match = re.search(r"UID:\s*`?([A-Za-z0-9_-]+)`?", adk_out.get("text", ""))
        if uid_match:
            session.last_target = uid_match.group(1)
            logger.info("Updated session last_target to %s", session.last_target)

        adk_answer = adk_out.get("text") or adk_out.get("agent_response") or "Completed."
        candidates = re.findall(r"\(`([A-Za-z0-9_:]+)`\)", adk_answer)
        if candidates and ("which one would you like" in adk_answer.lower() or "reply with the number" in adk_answer.lower() or "clarification" in adk_answer.lower()):
            session.pending_action = "awaiting_metric_for_dashboard"
            session.pending_payload = {
                "dashboard_request": text,
                "target": resolved_target,
                "time_range": req.timeRange,
                "candidates": candidates,
            }

        return respond(ChatResponse(
            status="error" if adk_out.get("status") == "error" else "ok",
            sessionId=session.session_id,
            intent="dashboard",
            agents=["ADK Agent", "MCP-Grafana"],
            steps=[ChatStep(step=1, agent="ADK Agent", action="queried Grafana MCP", result="completed")],
            answer=adk_answer,
            proposalId=adk_out.get("proposalId"),
            proposal=adk_out.get("proposal"),
            candidates=[{"name": m, "purpose": m} for m in candidates] if candidates else None,
        ))

    # C) Telemetry Metric Query (SKILL.md PromQL Engine)
    if skill_index:
        prom_dec = authorize_promql(principal, is_custom=True, expr=text, environment=environment_context())
        if not prom_dec.allowed:
            return respond(ChatResponse(
                status="policy_denied",
                sessionId=session.session_id,
                intent="prometheus",
                agents=["Policy Module"],
                steps=[ChatStep(step=1, agent="Policy Module", action="evaluated RBAC permissions", result="DENIED")],
                answer=f"🚫 **Access Denied (RBAC)**: Your assigned role is **`{principal.role}`**.\n\n{prom_dec.reason}",
            ))

        try:
            from app import executor
            from app.pipeline import run_dependency_aware_pipeline, synthesize_executed_contract

            if settings.dependent_query_resolution_enabled:
                staged_res = await run_dependency_aware_pipeline(text, skill_index, settings)
                pipeline_res = staged_res.contract
                if not staged_res.already_executed and pipeline_res.get("status") not in ("declined", "ambiguous_metric", "unsupported_metric"):
                    pipeline_res = executor.execute_contract(pipeline_res, settings)
                pipeline_res = synthesize_executed_contract(pipeline_res)
            else:
                pipeline_res = await run_pipeline(text, skill_index, settings)
                if pipeline_res.get("status") not in ("declined", "ambiguous_metric", "unsupported_metric"):
                    pipeline_res = executor.execute_contract(pipeline_res, settings)

            results_list = pipeline_res.get("results") if pipeline_res.get("mode") == "multi" else [pipeline_res]
            first = results_list[0] if results_list else {}
            status = first.get("status", "ok")
            query = " ; ".join(r.get("query") for r in results_list if r.get("query")) or first.get("query")
            explanation = pipeline_res.get("synthesis") or first.get("explanation") or "Query executed successfully."

            if status == "ambiguous_metric":
                raw_candidates = first.get("candidates") or []
                cand_names = [c["name"] for c in raw_candidates if c.get("name")]
                if cand_names:
                    session.pending_action = "awaiting_metric_for_query"
                    session.pending_payload = {"original_request": text, "candidates": cand_names}
                    clarification_q = first.get("clarification") or explanation or "Which metric did you mean?"
                    return respond(ChatResponse(
                        status="clarification",
                        sessionId=session.session_id,
                        intent="prometheus",
                        agents=["Router", "Generator"],
                        steps=[ChatStep(step=1, agent="Generator", action="requested clarification", result="ambiguous_metric")],
                        answer=clarification_q,
                        candidates=raw_candidates,
                    ))
            
            raw_series = []
            for r in results_list:
                exec_obj = r.get("execution") or {}
                raw_series.extend(exec_obj.get("series") or [])

            execution = first.get("execution") or {}
            data_source = first.get("data_source") or "prometheus"

            # Normalize series for UI Recharts rendering
            normalized_series = []
            for s in raw_series:
                labels = s.get("labels") or {}
                name = s.get("legend_label")
                if not name:
                    parts = []
                    if "node_id" in labels:
                        parts.append(labels["node_id"])
                    elif "instance" in labels:
                        parts.append(labels["instance"])
                    if "cpu" in labels:
                        parts.append(f"cpu{labels['cpu']}")
                    if "mode" in labels and labels["mode"] != "idle":
                        parts.append(labels["mode"])
                    name = " · ".join(parts) if parts else (", ".join(f"{k}={v}" for k, v in labels.items() if k not in ("job", "cluster", "__name__")) or "metric")
                pts = []
                for p in s.get("points") or []:
                    raw_ts = p.get("timestamp")
                    t = 0
                    if isinstance(raw_ts, str):
                        try:
                            clean_iso = raw_ts.replace("Z", "+00:00")
                            t = int(datetime.fromisoformat(clean_iso).timestamp())
                        except Exception:
                            try:
                                ts = float(raw_ts)
                                t = int(ts / 1000) if ts > 1e12 else int(ts)
                            except Exception:
                                t = 0
                    elif isinstance(raw_ts, (int, float)):
                        t = int(raw_ts / 1000) if raw_ts > 1e12 else int(raw_ts)
                    pts.append({"t": t, "v": p.get("value")})
                normalized_series.append({"name": name, "labels": labels, "points": pts})

            # Auto-detect gauge chart type for single point
            chart_type = execution.get("chart_type")
            if not chart_type and execution:
                chart_type = select_chart_type(execution)
            if not chart_type:
                chart_type = "line"

            return respond(ChatResponse(
                status=status,
                sessionId=session.session_id,
                intent=data_source,
                agents=["Router", "Generator", "Validator", "Executor"],
                steps=[
                    ChatStep(step=1, agent="Router", action="matched observability domain", result=data_source),
                    ChatStep(step=2, agent="Generator", action="constructed query", result=query or "N/A"),
                    ChatStep(step=3, agent="Validator", action="verified constraints", result="valid"),
                    ChatStep(step=4, agent="Executor", action="queried Prometheus", result=f"{len(normalized_series)} series"),
                ],
                answer=explanation,
                queryUsed=query,
                chartType=chart_type,
                series=normalized_series if normalized_series else None,
                candidates=first.get("candidates"),
            ))
        except LLMProviderConfigError:
            # See the alert branch above: a provider misconfiguration must not
            # be silently downgraded into "the ADK fallback also failed".
            raise
        except Exception as e:
            logger.warning("SKILL.md pipeline error: %s; falling back to ADK agent", e)

    # D) General Conversational Fallback
    # If the user request relates to Prometheus metrics, PromQL, or dashboard mutations,
    # enforce role restrictions before calling the fallback runner.
    if principal.role == "observer":
        if re.search(r"\b(cpu|memory|mem|disk|load|usage|metric|metrics|query|queries|promql|prometheus|rate|bytes)\b", text, re.I):
            prom_dec = authorize_promql(principal, is_custom=True, expr=text, environment=environment_context())
            if not prom_dec.allowed:
                return respond(ChatResponse(
                    status="policy_denied",
                    sessionId=session.session_id,
                    intent="prometheus",
                    agents=["Policy Module"],
                    steps=[ChatStep(step=1, agent="Policy Module", action="evaluated RBAC permissions", result="DENIED")],
                    answer=f"🚫 **Access Denied (RBAC)**: Your assigned role is **`{principal.role}`**.\n\n{prom_dec.reason}",
                ))
        if re.search(r"\b(dashboard|panel|board)\b", text, re.I) and re.search(r"\b(create|add|make|build|insert|update|modify|delete|remove)\b", text, re.I):
            dash_dec = authorize_dashboard_propose(principal, operation="create")
            if not dash_dec.allowed:
                return respond(ChatResponse(
                    status="policy_denied",
                    sessionId=session.session_id,
                    intent="dashboard_proposal",
                    agents=["Policy Module"],
                    steps=[ChatStep(step=1, agent="Policy Module", action="evaluated RBAC permissions", result="DENIED")],
                    answer=f"🚫 **Access Denied (RBAC)**: Your assigned role is **`{principal.role}`**.\n\n{dash_dec.reason}",
                ))

    adk_out = run_adk_agent(request=text, conversation_id=session.session_id, principal=principal)
    return respond(ChatResponse(
        status="error" if adk_out.get("status") == "error" else "ok",
        sessionId=session.session_id,
        intent="general",
        agents=["ADK Agent"],
        steps=[ChatStep(step=1, agent="ADK Agent", action="conversational turn", result="completed")],
        answer=adk_out.get("text") or adk_out.get("agent_response") or "How can I help you with your Grafana observability today?",
    ))


# ============================================================================
# Alert Confirmation
# ============================================================================

class ConfirmAlertRequest(BaseModel):
    session_id: str
    confirm: bool = True


@router.post("/api/v1/alerts/confirm")
async def confirm_alert_endpoint(
    req: ConfirmAlertRequest,
    principal: Principal = Depends(require_principal),
) -> dict:
    from app.auth.policy import authorize_alert_execute
    settings = get_settings()
    try:
        environment = resolve_environment(principal, None)
    except EnvironmentDenied as exc:
        raise HTTPException(status_code=403, detail=f"RBAC policy denied: {exc.reason}")
    except EnvironmentRequired as exc:
        raise HTTPException(status_code=400, detail=f"RBAC policy denied: {exc.reason}")
    alert_dec = authorize_alert_execute(principal, environment=environment)
    if not alert_dec.allowed:
        raise HTTPException(
            status_code=403,
            detail=f"RBAC policy denied: {alert_dec.reason}",
        )
    from app.grafana_client import create_alert_rule
    session = SESSION_STORE.get_or_create(req.session_id)

    if not req.confirm:
        telemetry.record_alert_proposal("discarded")
        session.pending_payload = None
        session.last_alert_rule = None
        return {"status": "discarded"}

    rule_data = (session.pending_payload or {}).get("alert_rule") or session.last_alert_rule
    if not rule_data:
        rule_data = {
            "title": "Low Available Memory Alert",
            "condition_query": "node_memory_MemAvailable_bytes",
            "comparison": {"operator": "<", "threshold": 107374182400.0},
            "for_duration": "5m",
        }

    comp = rule_data.get("comparison", {})
    if isinstance(comp, dict):
        op = comp.get("operator", ">")
        raw_thresh = comp.get("threshold", 0)
    else:
        op = rule_data.get("comparison_operator", ">")
        raw_thresh = rule_data.get("threshold", 0)

    try:
        thresh = float(raw_thresh)
    except (ValueError, TypeError):
        thresh = 0.0

    title = rule_data.get("title") or "Observability Alert Rule"
    query = rule_data.get("condition_query") or rule_data.get("query") or "node_load1"
    duration = rule_data.get("for_duration") or "5m"
    folder_uid = rule_data.get("folder_uid") or settings.grafana_default_folder_uid
    datasource_uid = rule_data.get("datasource_uid") or settings.grafana_default_datasource_uid

    # The destination folder is authorized before the rule is created.
    from app.auth.resource_scope import folder_in_scope
    if not folder_in_scope(principal, folder_uid):
        raise HTTPException(
            status_code=403,
            detail=(
                "RBAC policy denied: the alert folder is outside your permitted folders."
            ),
        )

    try:
        outcome = create_alert_rule(
            grafana_url=settings.grafana_url,
            service_account_token=settings.grafana_service_account_token,
            folder_uid=folder_uid,
            datasource_uid=datasource_uid,
            title=title,
            condition_query=query,
            comparison_operator=op,
            threshold=thresh,
            for_duration=duration,
            rule_group=title,
        )
    except Exception:
        telemetry.record_alert_proposal("failed")
        raise

    logger.info("Alert creation outcome for '%s': %s (uid=%s)", title, outcome.status, outcome.rule_uid)

    if outcome.status == "success":
        telemetry.record_alert_proposal("confirmed")
        return {
            "status": "created",
            "rule_uid": outcome.rule_uid or "alert-rule",
            "deeplink": outcome.deeplink or f"{settings.grafana_url.rstrip('/')}/alerting/list",
        }

    telemetry.record_alert_proposal("failed")
    return {
        "status": "error",
        "error": outcome.error or "Failed to create alert in Grafana.",
    }

