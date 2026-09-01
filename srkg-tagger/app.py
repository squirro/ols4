"""HTTP shim over the OLS4 `text_tagger` binary (srkg-tagger service).

The `ols_text_tagger` binary has only `build` and `cli` modes — no server. This
Flask app wraps the binary's `cli` REPL behind `POST /tag_text`, so an ingestion
pipeline can tag text over the network without document text leaving the
cluster.

This file is deliberately self-contained: it imports nothing outside the
standard library and Flask. The service is vocabulary-agnostic — everything it
knows about the dictionary it learns from the `.bin` and the JSON manifest
fetched at boot (see `fetch_dictionary.py`). Vocabulary-specific behaviour is
injected through environment variables only.

Env:
  TAGGER_TOKEN      shared bearer token every caller must present. Unset or
                    empty refuses to serve — an unauthenticated tagger must not
                    be reachable by forgetting a variable.
  TAGGER_BIN        path to the ols_text_tagger binary
  TAGGER_DB         path to the .bin dictionary
  STRIP_IRI_PREFIX  optional. When set, entities whose term_iri starts with the
                    prefix are returned as {curie, start, end} with the prefix
                    stripped, and entities with any other IRI are dropped. When
                    unset, raw {term_iri, start, end} entities pass through.

`_tagger` is module-level on purpose: the REPL holds the dictionary open, so
the ~200 MB matcher is read once at process start rather than once per request
(measured: keeping the process alive made a request 1,073x cheaper for
identical output). The adapter serialises exchanges internally, so a threaded
WSGI server is safe.

The entrypoint runs gunicorn with `--preload`, so this module is imported in the
master, once, before the workers fork. Nothing here may spawn the tagger at
import time. `OlsCliTagger` only stores its arguments and spawns on first use,
so each worker still gets its own REPL after the fork. Warming the dictionary at
import — a tempting way to make the first request fast — would hand every worker
the SAME pipe, and their replies would interleave: `_lock` is a thread lock and
does not survive a fork as anything shared.
"""

from __future__ import annotations

import hmac
import json
import os
import subprocess
import threading

from flask import Flask, jsonify, request


class OlsCliTagger:
    """Adapter over the `ols_text_tagger` binary, held open across calls.

    The binary's `cli` mode is a REPL: it loads the dictionary once, then reads
    one query per stdin line and writes one JSON object per stdout line. So the
    process is kept alive and reused.

    Exchanges run in lock step, one line written then one line read, rather
    than writing the whole batch first. A large batch would otherwise fill the
    pipe's output buffer while nothing was draining it, and both processes
    would block forever. The lock makes that safe under a threaded WSGI server,
    where two requests would otherwise interleave writes and read each other's
    replies.

    Newlines in `text` become spaces because the cli treats each line as a
    separate query. `split("\\n")` is deliberate and must not become `split()`:
    it is length-preserving, and collapsing whitespace runs would shift every
    offset the tagger reports.
    """

    def __init__(self, binary: str, db_path: str, *, delimiters: str = " ,.;:()[]{}\"'/"):
        self.binary = binary
        self.db_path = db_path
        self.delimiters = delimiters
        self._process: subprocess.Popen | None = None
        self._lock = threading.Lock()

    # -- process lifecycle --

    def _spawn(self) -> subprocess.Popen:
        return subprocess.Popen(  # noqa: S603 — fixed argv, no shell
            [self.binary, "cli", self.db_path, "--delimiters", self.delimiters],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,  # progress chatter only; JSON is on stdout
            text=True,
            bufsize=1,
        )

    def _live(self) -> subprocess.Popen:
        if self._process is None or self._process.poll() is not None:
            self._process = self._spawn()
        return self._process

    def close(self) -> None:
        """Shut the tagger down. Safe to call twice; a later call respawns."""
        process, self._process = self._process, None
        if process is None or process.poll() is not None:
            return
        try:
            process.stdin.close()
            process.wait(timeout=10)
        except Exception:  # noqa: BLE001 — teardown must not raise
            process.kill()

    # -- exchange --

    def _exchange(self, lines: list[str]) -> list[str]:
        process = self._live()
        replies = []
        for line in lines:
            process.stdin.write(line + "\n")
            process.stdin.flush()
            reply = process.stdout.readline()
            if not reply:  # EOF: the tagger died mid-batch
                raise BrokenPipeError("ols_text_tagger exited")
            replies.append(reply)
        return replies

    def tag_many(self, texts: list[str]) -> list[list[dict]]:
        """Tag many texts against one long-lived process, preserving order.

        Empty strings are never sent: the cli skips empty input lines without
        replying, so sending one would leave us waiting for a response that is
        never coming. They map to no matches, which is what they mean anyway.
        """
        prepared = [" ".join(text.split("\n")) for text in texts]
        askable = [(i, line) for i, line in enumerate(prepared) if line]

        with self._lock:
            try:
                replies = self._exchange([line for _, line in askable])
            except (BrokenPipeError, OSError, ValueError):
                # A dead or half-written pipe is recoverable: the dictionary is
                # on disk and the process is stateless between queries.
                self.close()
                replies = self._exchange([line for _, line in askable])

        results: list[list[dict]] = [[] for _ in texts]
        for (index, _), reply in zip(askable, replies):
            results[index] = _shape_entities(json.loads(reply))
        return results

    def __call__(self, text: str) -> list[dict]:
        return self.tag_many([text])[0]


_STRIP_PREFIX = os.environ.get("STRIP_IRI_PREFIX", "")


def _shape_entities(payload: dict) -> list[dict]:
    """Map an OLS4 tagger `{entities:[...]}` payload onto the wire format.

    With STRIP_IRI_PREFIX set, only entities under that prefix survive, as
    {curie, start, end} — the shape a vocabulary-aware pipeline consumes
    without knowing service internals. Without it, raw {term_iri, start, end}
    entities pass through untouched.
    """
    matches: list[dict] = []
    for ent in payload.get("entities", []):
        iri = ent.get("term_iri", "")
        if _STRIP_PREFIX:
            if not iri.startswith(_STRIP_PREFIX):
                continue
            matches.append(
                {"curie": iri[len(_STRIP_PREFIX):], "start": ent["start"], "end": ent["end"]}
            )
        else:
            matches.append({"term_iri": iri, "start": ent["start"], "end": ent["end"]})
    return matches


def _load_manifest(dictionary_path: str) -> dict:
    """The manifest beside `dictionary_path`, or a record saying why there isn't one.

    Never returns None and never raises. An absent or corrupt manifest is
    itself the finding — reporting it as a status is the whole point, because
    silently omitting it would leave an unprovenanced dictionary looking
    exactly like a well-described one.
    """
    path = dictionary_path.removesuffix(".bin") + ".manifest.json"
    if not os.path.exists(path):
        return {"status": "missing", "expected_at": path}
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError) as exc:
        return {"status": "unreadable", "expected_at": path, "error": str(exc)}


# Stripped: a Secret mounted from a file carries a trailing newline, and the
# client strips its copy too — urllib3 will not send a header value holding a
# control character. Unstripped, the two sides look identical and never match.
_TOKEN = os.environ.get("TAGGER_TOKEN", "").strip()
if not _TOKEN:
    # At import, before the port binds. The entrypoint's --preload makes this
    # exit the container; see entrypoint.sh.
    raise SystemExit("TAGGER_TOKEN is not set; refusing to serve")

app = Flask(__name__)
_tagger = OlsCliTagger(os.environ["TAGGER_BIN"], os.environ["TAGGER_DB"])
# Read once at start: the manifest describes the dictionary loaded above, and
# both are immutable for the life of the process.
_manifest = _load_manifest(os.environ["TAGGER_DB"])

# Probes send no headers. A gated /health answers 401, so the pod never becomes
# ready. Open, it discloses the dictionary manifest and nothing else.
_OPEN_PATHS = frozenset({"/health"})


@app.before_request
def _require_token():
    """Reject any caller that cannot present the shared token.

    Gates every route, including routes added later; a per-handler decorator
    covers only the handlers it is put on.

    `hmac.compare_digest` because the reject path returns before the matcher
    runs, so its timing is not masked by real work. `==` stops at the first
    differing byte.
    """
    if request.path in _OPEN_PATHS:
        return None
    scheme, _, offered = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() == "bearer" and hmac.compare_digest(offered.encode(), _TOKEN.encode()):
        return None
    # The address and the route, never the offered token.
    app.logger.warning(
        "rejected %s %s from %s: no valid bearer token",
        request.method,
        request.path,
        request.remote_addr,
    )
    return jsonify({"error": "unauthorized"}), 401


@app.get("/health")
def health():
    """Liveness, plus the provenance of the dictionary actually loaded.

    A dictionary is an opaque binary reporting nothing; a build that skipped a
    curation step produces a file indistinguishable from a correct one — it
    simply matches more. The manifest is what makes the .bin answerable, and
    /health serves it verbatim.
    """
    return jsonify({"status": "ok", "dictionary": _manifest})


@app.post("/tag_text")
def tag_text():
    """Tag one text; return the matches under the configured wire shape."""
    text = (request.get_json(force=True) or {}).get("text", "")
    return jsonify({"matches": _tagger(text)})


@app.post("/tag_texts")
def tag_texts():
    """Tag many texts in one exchange; matches come back in the same order.

    A caller with a chunked document would otherwise pay an HTTP round trip per
    chunk. The adapter already tags in batches, and takes its lock once for the
    whole call rather than once per chunk.
    """
    texts = (request.get_json(force=True) or {}).get("texts", [])
    if not isinstance(texts, list):
        return jsonify({"error": "texts must be a list of strings"}), 400
    if not texts:
        return jsonify({"matches": []})
    return jsonify({"matches": _tagger.tag_many(texts)})
