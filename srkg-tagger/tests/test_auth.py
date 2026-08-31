"""The token gate in front of the srkg-tagger service.

`app.py` reads TAGGER_TOKEN once, at import, because each gunicorn worker gets
its own copy from its own environment and the value never changes while the
process lives. That makes the environment part of the unit under test, so every
case here imports the module fresh under the environment it wants.

The tagger itself is stubbed. These cases are about who gets through the door,
not about what the matcher does once inside — and a rejected request must never
reach the matcher at all, which is exactly what a stub proves.
"""

from __future__ import annotations

import importlib
import logging
import pathlib
import sys

import pytest

TOKEN = "s3cret-token"


def _entrypoint_text():
    """The text of entrypoint.sh, wherever these tests are running.

    In the source tree it sits beside this package. In the image the Dockerfile
    copies it to /entrypoint.sh while CI mounts the tests at /app/tests, so the
    relative path does not reach it. Both are the same file and both must carry
    the flag, so look in both rather than assert about a path.
    """
    beside = pathlib.Path(__file__).resolve().parent.parent / "entrypoint.sh"
    for candidate in (beside, pathlib.Path("/entrypoint.sh")):
        if candidate.exists():
            return candidate.read_text()
    raise AssertionError(f"entrypoint.sh found at neither {beside} nor /entrypoint.sh")


@pytest.fixture(autouse=True)
def forget_app_module():
    """Each case imports `app` fresh; leave no stale copy for the next one."""
    sys.modules.pop("app", None)
    yield
    sys.modules.pop("app", None)


def _fresh_app(monkeypatch, *, token=TOKEN):
    """Import `app` under a controlled environment.

    TAGGER_BIN and TAGGER_DB point nowhere real on purpose: importing the module
    must not touch the filesystem or spawn anything, and a case that accidentally
    reaches the matcher should fail loudly rather than quietly tag nothing.
    """
    monkeypatch.setenv("TAGGER_BIN", "/nonexistent/ols_text_tagger")
    monkeypatch.setenv("TAGGER_DB", "/nonexistent/dictionary.bin")
    if token is None:
        monkeypatch.delenv("TAGGER_TOKEN", raising=False)
    else:
        monkeypatch.setenv("TAGGER_TOKEN", token)
    return importlib.import_module("app")


@pytest.fixture
def client(monkeypatch):
    """A test client over a stubbed tagger."""
    module = _fresh_app(monkeypatch)
    monkeypatch.setattr(module, "_tagger", lambda text: [])
    return module.app.test_client()


def test_serving_without_a_token_configured_is_refused(monkeypatch):
    with pytest.raises(SystemExit):
        _fresh_app(monkeypatch, token=None)


def test_serving_with_an_empty_token_is_refused(monkeypatch):
    with pytest.raises(SystemExit):
        _fresh_app(monkeypatch, token="")


def test_tag_text_without_an_authorization_header_is_rejected(client):
    assert client.post("/tag_text", json={"text": "imatinib"}).status_code == 401


def test_tag_text_with_the_wrong_token_is_rejected(client):
    response = client.post(
        "/tag_text",
        json={"text": "imatinib"},
        headers={"Authorization": "Bearer wrong"},
    )
    assert response.status_code == 401


def test_tag_text_with_the_right_token_under_the_wrong_scheme_is_rejected(client):
    response = client.post(
        "/tag_text",
        json={"text": "imatinib"},
        headers={"Authorization": f"Basic {TOKEN}"},
    )
    assert response.status_code == 401


def test_tag_text_with_the_right_token_reaches_the_tagger(client):
    response = client.post(
        "/tag_text",
        json={"text": "imatinib"},
        headers={"Authorization": f"Bearer {TOKEN}"},
    )
    assert response.status_code == 200
    assert response.get_json() == {"matches": []}


def test_health_answers_without_a_token(client):
    """Liveness and readiness probes send no headers; gating /health deadlocks the rollout."""
    response = client.get("/health")
    assert response.status_code == 200
    assert response.get_json()["status"] == "ok"


def test_a_rejection_names_the_caller_but_never_the_offered_token(client, caplog):
    caplog.set_level(logging.WARNING)
    client.post(
        "/tag_text",
        json={"text": "imatinib"},
        headers={"Authorization": "Bearer hunter2"},
    )
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert warnings, "a rejected request must leave a trace on the service side"
    message = warnings[0].getMessage()
    assert "hunter2" not in message, "logging the offered token undoes the whole change"
    assert "127.0.0.1" in message


def test_surrounding_whitespace_in_the_environment_is_ignored(monkeypatch):
    """A Secret mounted from a file carries a trailing newline.

    Without this, the two sides hold values that look identical and never match,
    and the only symptom is a 401. The client strips its copy for the same
    reason: urllib3 refuses to send a header value with a control character in
    it, so an unstripped token never leaves the pipelet at all.
    """
    module = _fresh_app(monkeypatch, token=f"  {TOKEN}\n")
    monkeypatch.setattr(module, "_tagger", lambda text: [])
    response = module.app.test_client().post(
        "/tag_text",
        json={"text": "imatinib"},
        headers={"Authorization": f"Bearer {TOKEN}"},
    )
    assert response.status_code == 200


def test_a_whitespace_only_token_is_refused(monkeypatch):
    with pytest.raises(SystemExit):
        _fresh_app(monkeypatch, token="   \n")


def test_the_bearer_scheme_is_matched_case_insensitively(client):
    """RFC 7235 makes the scheme case-insensitive, and `curl -H 'authorization:
    bearer ...'` is how a human debugs this. Rejecting that spelling sends them
    hunting for a wrong token when the token was right."""
    response = client.post(
        "/tag_text",
        json={"text": "imatinib"},
        headers={"Authorization": f"bearer {TOKEN}"},
    )
    assert response.status_code == 200


def test_the_entrypoint_preloads_so_the_refusal_is_fatal():
    """`app.py` raising SystemExit only stops the container if gunicorn imports
    the app in the master.

    Without `--preload` gunicorn binds the port first and imports the app inside
    each worker, so the refusal kills workers that the master respawns forever:
    measured at ~100 respawns/second, port open, container never exiting, `set
    -e` in entrypoint.sh never firing. A TCP readiness probe passes on a service
    that cannot serve. With `--preload` the import happens in the master and the
    container exits 1 with one line and no traceback.

    So the flag is not a tuning choice — it is what makes "refuse to serve"
    true. This test fails if anyone removes it.
    """
    assert "--preload" in _entrypoint_text()
