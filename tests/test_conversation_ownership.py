"""Account boundaries for conversation history and pending chat state."""
from unittest.mock import AsyncMock, Mock

from fastapi.testclient import TestClient

from app.api import routes_proposals
from app.api.main import app
from app.api.routes_chat import UnifiedSessionStore
from app.session_store import SessionStore
from tests.test_separation_of_duties import PROPOSER, OTHER_MAINTAINER, api_as


def test_private_history_and_execution_attachment(monkeypatch):
    agent = Mock(return_value={"text": "private answer", "kind": "text"})
    execute = AsyncMock()
    monkeypatch.setattr(routes_proposals, "run_adk_agent", agent)
    monkeypatch.setattr(routes_proposals, "execute_approved_mutation", execute)
    with TestClient(app) as client:
        with api_as(PROPOSER):
            created = client.post("/api/conversations").json()
            assert set(created) == {"id", "messages"}
            cid = created["id"]
            path = f"/api/conversations/{cid}"
            assert client.post(path + "/messages", json={"request": "hello"}).status_code == 200
            history = client.get(path).json()
            assert history["messages"][-1]["text"] == "private answer"
        with api_as(OTHER_MAINTAINER):
            assert client.get(path).status_code == 404
            assert client.post("/api/conversations", json={"conversationId": cid}).status_code == 404
            assert client.post(path + "/messages", json={"request": "hello"}).status_code == 404
            response = client.post("/api/proposals/example/execute", json={
                "approvalToken": "test", "conversationId": cid,
            })
            assert response.status_code == 404
            assert response.json()["detail"] == "Conversation not found"
        with api_as(PROPOSER):
            assert client.get(path).json() == history
            assert client.get(path + "-unknown").status_code == 404
    agent.assert_called_once()
    execute.assert_not_awaited()


def test_equal_session_ids_do_not_share_pending_state():
    sessions = UnifiedSessionStore()
    first = sessions.get_or_create("shared", PROPOSER)
    first.pending_payload = {"question": "private"}
    assert sessions.get_or_create("shared", OTHER_MAINTAINER).pending_payload is None
    assert sessions.get_or_create("shared", PROPOSER) is first

    queries = SessionStore()
    sid = queries.create("private", {}, owner=PROPOSER.session_owner)
    assert queries.consume(sid, owner=OTHER_MAINTAINER.session_owner) is None
    assert queries.consume(sid, owner=PROPOSER.session_owner).question == "private"
    assert queries.consume(sid, owner=PROPOSER.session_owner) is None
