"""`POST /tag_texts`: tag a whole document in one request.

`/tag_text` takes one text, so an ingestion pipeline pays an HTTP round trip
per chunk. The adapter has always tagged in batches internally — `__call__` is
`tag_many([text])[0]` — so only the HTTP layer was one at a time.

One exchange also means one acquisition of the adapter's lock, rather than one
per chunk competing with every other request in flight.
"""

from __future__ import annotations

import importlib
import sys

import pytest

TOKEN = "s3cret-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture(autouse=True)
def forget_app_module():
    sys.modules.pop("app", None)
    yield
    sys.modules.pop("app", None)


class _StubTagger:
    """Records how it was called, so a per-text loop is distinguishable from
    one batched exchange."""

    def __init__(self):
        self.batches = []

    def tag_many(self, texts):
        self.batches.append(list(texts))
        return [[{"curie": f"C_{t}", "start": 0, "end": 1}] if t else [] for t in texts]

    def __call__(self, text):
        return self.tag_many([text])[0]


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("TAGGER_BIN", "/nonexistent/ols_text_tagger")
    monkeypatch.setenv("TAGGER_DB", "/nonexistent/dictionary.bin")
    monkeypatch.setenv("TAGGER_TOKEN", TOKEN)
    module = importlib.import_module("app")
    stub = _StubTagger()
    monkeypatch.setattr(module, "_tagger", stub)
    return module.app.test_client(), stub


def test_a_document_is_tagged_in_one_exchange(client):
    c, stub = client
    r = c.post("/tag_texts", json={"texts": ["alpha", "beta", "gamma"]}, headers=AUTH)
    assert r.status_code == 200
    assert len(stub.batches) == 1, f"one exchange expected, saw {len(stub.batches)}"
    assert stub.batches[0] == ["alpha", "beta", "gamma"]


def test_the_matches_come_back_in_the_order_the_texts_went_in(client):
    c, _ = client
    r = c.post("/tag_texts", json={"texts": ["alpha", "beta"]}, headers=AUTH)
    assert [m[0]["curie"] for m in r.get_json()["matches"]] == ["C_alpha", "C_beta"]


def test_an_empty_list_is_answered_without_reaching_the_matcher(client):
    c, stub = client
    r = c.post("/tag_texts", json={"texts": []}, headers=AUTH)
    assert r.status_code == 200 and r.get_json()["matches"] == []
    assert stub.batches == []


def test_a_missing_texts_key_is_an_empty_document_not_an_error(client):
    c, _ = client
    r = c.post("/tag_texts", json={}, headers=AUTH)
    assert r.status_code == 200 and r.get_json()["matches"] == []


def test_texts_that_are_not_a_list_are_refused(client):
    c, stub = client
    r = c.post("/tag_texts", json={"texts": "alpha"}, headers=AUTH)
    assert r.status_code == 400
    assert stub.batches == [], "a malformed body must not reach the matcher"


def test_the_batch_route_is_behind_the_token_gate(client):
    c, stub = client
    assert c.post("/tag_texts", json={"texts": ["alpha"]}).status_code == 401
    assert stub.batches == [], "a rejected request must not reach the matcher"
