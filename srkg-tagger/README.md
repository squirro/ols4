# srkg-tagger — the OLS4 `text_tagger` as a standalone HTTP service

A thin, vocabulary-agnostic HTTP wrapper around the OLS4 `text_tagger` binary
(the Rust Aho-Corasick matcher in `../text_tagger`, compiled unmodified). It
exists so an ingestion pipeline can tag document text against a self-hosted
dictionary — no document text leaves the cluster, and no EBI endpoint is
involved.

This directory is the only Swiss Rockets addition to the fork. The OLS4 tree is
never edited, so pulling upstream improvements stays merge-clean.

## The contract

- The **image** carries the compiled binary and the shim — no dictionary.
- The **dictionary** (`<name>.bin` + `<name>.manifest.json`, produced by
  `ols_text_tagger build` from a `surface⇥term_iri` TSV) is published
  elsewhere (S3 for Swiss Rockets) and fetched at container boot from
  `DICTIONARY_URL`. The manifest's `dictionary.sha256` must match the `.bin`;
  a mismatch fails the boot rather than serving a half dictionary.
- If the fetch fails but a previously-fetched, sha-valid pair sits on the
  `/data` volume, the container serves that and logs a loud warning —
  availability over freshness, with staleness observable via `built_at` in
  `/health`.

## Endpoints

- `POST /tag_text` — body `{"text": "..."}`. Returns `{"matches": [...]}`:
  - with `STRIP_IRI_PREFIX` set: `{curie, start, end}` per match, prefix
    stripped, non-prefix entities dropped;
  - without: raw `{term_iri, start, end}` passthrough.
- `GET /health` — `{"status": "ok", "dictionary": <manifest verbatim>}`. An
  absent manifest reports `{"status": "missing"}` rather than being omitted:
  an unprovenanced dictionary must never look like a well-described one.

## Environment

| Variable | Default | Meaning |
|---|---|---|
| `DICTIONARY_URL` | — | `https://` or `s3://` URL of the `.bin`; the manifest is fetched from the sibling `*.manifest.json` URL. Optional if a valid pair is already mounted at `TAGGER_DB`. |
| `TAGGER_DB` | `/data/dictionary.bin` | Where the `.bin` lands (volume-mount `/data` to cache across restarts). |
| `TAGGER_BIN` | `/usr/local/bin/ols_text_tagger` | The compiled binary. |
| `STRIP_IRI_PREFIX` | *(unset)* | e.g. `https://data.swissrockets.com/optimuskg/node/` — turns raw IRIs into CURIEs on the wire. |
| `GUNICORN_WORKERS` | `2` | Each worker holds its own tagger REPL (dictionary-sized RSS each). |

## Build and run

```bash
# from the repo root — the ../text_tagger COPY needs the root context
docker build -f srkg-tagger/Dockerfile -t srkg-tagger .

docker run -p 8899:8080 -v tagger-data:/data \
  -e DICTIONARY_URL=s3://<bucket>/<prefix>/optimuskg_tagger.bin \
  -e STRIP_IRI_PREFIX=https://data.swissrockets.com/optimuskg/node/ \
  srkg-tagger

curl localhost:8899/health
curl -s localhost:8899/tag_text -H 'Content-Type: application/json' \
  -d '{"text":"imatinib inhibits BCR-ABL"}'
```

CI (`.github/workflows/build-push-tagger.yml`) builds and pushes the image from
the `swiss-rockets` branch — see the workflow header for the tag strategy.

## Refreshing the vocabulary

The publisher (in `swiss-rockets-delivery`) rebuilds the dictionary from the
knowledge graph on the KG's release cadence and uploads the pair to S3.
Rolling it out here is: restart the container (or redeploy) — the boot fetch
picks up the new pair, and `/health` shows the new `built_at`/`sha256`. The
image itself only rebuilds when the shim or the OLS crate changes.
