"""The demo seeds simulator documents even if the agent cache cannot be flushed."""
import importlib
from unittest.mock import Mock

import pytest
import requests


@pytest.mark.parametrize("connection_failure", [True, False])
def test_refresh_warns_about_failed_cache_flush(monkeypatch, capsys, connection_failure):
    monkeypatch.delenv("AGENT_SERVER_URL", raising=False)
    from scripts import refresh_demo_faults
    demo = importlib.reload(refresh_demo_faults)
    monkeypatch.setattr(requests, "put", Mock())
    def post(url, **kwargs):
        if url.endswith("/reload-skill"):
            assert url == "http://127.0.0.1:8100/api/v1/admin/reload-skill"
            if connection_failure:
                raise requests.ConnectionError("test endpoint unavailable")
            return Mock(ok=False, status_code=503)
        return Mock(ok=True)
    monkeypatch.setattr(requests, "post", post)
    demo.main()
    assert "warning" in capsys.readouterr().out.lower()
