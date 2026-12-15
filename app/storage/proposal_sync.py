"""Version-checked writes for dashboard proposals mirrored in the admin queue."""
from datetime import datetime, timezone

from sqlalchemy import update

from app.storage.database import get_db_session
from app.storage.models import ApprovalModel, ProposalModel


class StaleProposalError(ValueError):
    """Another operation changed the proposal before this write."""


def _fields(item: dict) -> dict:
    return {
        "version": item["version"],
        "proposer_id": item["proposer_id"],
        "revision_author_id": item.get("revision_author_id") or item["proposer_id"],
        "operation": item["operation"],
        "impact_class": item["impact_class"],
        "target_resource": item["target_resource"],
        "canonical_content": item["ir"],
        "digest": item["digest"],
        "requires_second_approver": item["requires_second_approver"],
        "state": "pending_approval",
    }


def persist_deletion(item: dict) -> None:
    with get_db_session() as session:
        session.add(ProposalModel(proposal_id=item["proposalId"], **_fields(item)))


def _db_state(status: str) -> str:
    return {"proposed": "pending_approval", "built": "applied", "executed": "applied"}.get(status, status)


def update_mirror(previous: dict, *, revision: dict | None = None, status: str | None = None,
                  approval: ApprovalModel | None = None) -> None:
    """Commit only against the exact revision and state that were validated."""
    if revision is not None:
        values = _fields(revision)
    elif status is not None:
        values = {"state": _db_state(status)}
    else:
        raise ValueError("A replacement revision or status is required.")
    expected = _db_state(previous["status"])
    states = ("pending_approval", "proposed") if expected == "pending_approval" else (expected,)
    with get_db_session() as session:
        result = session.execute(
            update(ProposalModel)
            .where(
                ProposalModel.proposal_id == previous["proposalId"],
                ProposalModel.version == previous["version"],
                ProposalModel.digest == previous["digest"],
                ProposalModel.proposer_id == previous["proposer_id"],
                ProposalModel.state.in_(states),
            )
            .values(**values, updated_at=datetime.now(timezone.utc))
        )
        if result.rowcount != 1:
            raise StaleProposalError("Proposal changed. Reload and review the latest revision.")
        if approval is not None:
            session.add(approval)
