"""Compare guarded text queries with native match on a disposable simulator index."""
import datetime as dt
import json
import os
import uuid

import pytest
import requests

from app.opensearch_catalog import guard

URL = os.getenv("OS_TEST_URL")
pytestmark = pytest.mark.skipif(not URL, reason="set OS_TEST_URL to the test cluster")
WINDOW = {"range": {"@timestamp": {"gte": "now-24h", "lte": "now"}}}
CORPUS = {
    "d01": "Fan 3 is off, RPM reading 0",
    "d02": "Fan 3 is off",
    "d03": "RPM sensor calibrated",
    "d04": "Power is off for slot 2",
    "d05": "Fan speed nominal",
    "d06": "Temperature normal",
    "d07": "fans overheating, status critical",
    "d08": "Fan overheated",
    "d09": "link-down on eth0/1 port",
    "d10": "link down detected",
    "d11": "Chassis temperature critical alarm cleared",
    "d12": "port eth0/1 reset",
    "d13": "link down detected on x1000c0s0b0",
    "d14": "fan failure on blade 2",
    "d15": "fan failure with overheating",
}
CASES = [
    ("default", "fan off rpm", None, {"d01", "d02"}),
    # d15 contains both a fan and overheating (two independent word signals).
    ("forms", "fans overheated critical", None, {"d07", "d08", "d15"}),
    ("explicit", "fan off rpm", 1, {"d01", "d02", "d03", "d04", "d05", "d08", "d14", "d15"}),
    ("identifiers", "link-down eth0/1 x1000c0s0b0", None, {"d09", "d13"}),
    ("negation", "fan failure not overheating", None, {"d14"}),
]


@pytest.fixture(scope="module")
def corpus():
    index = "controllerlog-msmtest-live-" + uuid.uuid4().hex
    with requests.Session() as session:
        if os.getenv("OS_TEST_USER"):
            session.auth = (os.environ["OS_TEST_USER"], os.environ["OS_TEST_PASS"])

        def request(method, path, **kwargs):
            response = session.request(method, URL.rstrip("/") + "/" + path, timeout=20, **kwargs)
            response.raise_for_status()
            return response.json()

        mappings = request("GET", "controllerlog-*/_mapping")
        settings = request("GET", "controllerlog-*/_settings")
        sources = sorted(i for i in mappings if not i.startswith("controllerlog-msmtest-"))
        assert sources, "The simulator must have a controllerlog mapping to copy"
        def definition(i):
            config = settings[i]["settings"]["index"]
            return {"mappings": mappings[i]["mappings"], "settings": {
                k: config[k] for k in ("analysis", "similarity", "number_of_shards") if k in config
            }}
        template = definition(sources[0])
        assert all(definition(i) == template for i in sources)
        request("PUT", index, json=template)
        try:
            now = dt.datetime.now(dt.timezone.utc).isoformat()
            lines = []
            for doc_id, body in CORPUS.items():
                lines.extend([{"create": {"_id": doc_id}}, {"@timestamp": now, "Body": body}])
            result = request("POST", index + "/_bulk?refresh=true",
                             data="\n".join(map(json.dumps, lines)) + "\n",
                             headers={"Content-Type": "application/x-ndjson"})
            assert not result["errors"], result["items"]

            def search(body):
                result = request("POST", index + "/_search", json=body)
                assert not result["timed_out"] and not result["_shards"]["failed"]
                return [h["_id"] for h in result["hits"]["hits"]]
            yield search
        finally:
            request("DELETE", index)


def query(text, minimum=None):
    value = text if minimum is None else {"query": text, "minimum_should_match": minimum}
    return {"size": 50, "query": {"bool": {"filter": [WINDOW, {"match": {"Body": value}}]}}}


def guarded(os_ctx, text, minimum=None):
    r = guard.check_entry({"pattern_id": "controller_log", "query": query(text, minimum)},
                          os_ctx("controller_log"), generated=True)
    assert r.ok, r.reason
    return {**r.query, "size": 50}


@pytest.mark.parametrize("name,text,minimum,expected", CASES, ids=[c[0] for c in CASES])
def test_new_vs_legacy(os_ctx, corpus, name, text, minimum, expected):
    dsl = guarded(os_ctx, text, minimum)
    legacy = set(corpus(query(text)))
    new = set(corpus(dsl))
    def metrics(ids):
        relevant = len(ids & expected)
        return relevant / max(1, len(ids)), relevant / len(expected)
    print(name, "legacy", sorted(legacy), metrics(legacy), "new", sorted(new), metrics(new))
    assert new == expected, dsl["query"]
    assert metrics(new)[0] >= metrics(legacy)[0]


def test_ranking_best_first(os_ctx, corpus):
    assert corpus(guarded(os_ctx, "fan off rpm"))[0] == "d01"
