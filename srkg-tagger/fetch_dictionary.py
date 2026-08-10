"""Fetch the tagger dictionary at container boot (srkg-tagger service).

The image is vocabulary-agnostic: no dictionary is baked in. At boot this
script materialises TAGGER_DB from DICTIONARY_URL, then the entrypoint starts
the WSGI server. Supported URL schemes: https:// (and http://), s3://.

The manifest is fetched from the sibling URL (`<url minus .bin>.manifest.json`)
and its `dictionary.sha256` must match the downloaded .bin — a truncated or
corrupt download must fail loudly here, not tag half a vocabulary silently.

Failure policy — availability over freshness, observably:
  1. Fresh download + sha match      -> use it.
  2. Download fails, but a cached TAGGER_DB exists whose sha matches its
     cached manifest                 -> serve the cached pair, log loudly.
     Staleness is bounded by the publish cadence and visible in /health
     (`built_at`), so a courier outage degrades to "yesterday's dictionary",
     not to "no tagging" — a tagger outage is the failure mode the ingestion
     side must never mistake for "nothing matched".
  3. Neither                         -> exit non-zero; the container does not
     start with no dictionary or an unverifiable one.

Env:
  DICTIONARY_URL  where the .bin lives (https:// or s3://). Optional when a
                  valid TAGGER_DB is already present (e.g. bind-mounted).
  TAGGER_DB       target path for the .bin (default /data/dictionary.bin);
                  the manifest lands beside it as *.manifest.json.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import urllib.request


def _manifest_path(bin_path: str) -> str:
    return bin_path.removesuffix(".bin") + ".manifest.json"


def _manifest_url(bin_url: str) -> str:
    return bin_url.removesuffix(".bin") + ".manifest.json"


def _sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _download(url: str, target: str) -> None:
    """Download url -> target. s3:// via boto3 (instance role), else urllib."""
    if url.startswith("s3://"):
        import boto3  # deferred: https-only deployments need no boto3

        bucket, _, key = url.removeprefix("s3://").partition("/")
        boto3.client("s3").download_file(bucket, key, target)
    else:
        with urllib.request.urlopen(url, timeout=300) as resp, open(target, "wb") as out:  # noqa: S310
            while block := resp.read(1 << 20):
                out.write(block)


def _expected_sha(manifest_file: str) -> str | None:
    try:
        with open(manifest_file, encoding="utf-8") as fh:
            return json.load(fh).get("dictionary", {}).get("sha256")
    except (OSError, ValueError):
        return None


def _cached_pair_is_valid(bin_path: str) -> bool:
    manifest_file = _manifest_path(bin_path)
    if not (os.path.exists(bin_path) and os.path.exists(manifest_file)):
        return False
    expected = _expected_sha(manifest_file)
    return bool(expected) and _sha256(bin_path) == expected


def main() -> int:
    bin_path = os.environ.get("TAGGER_DB", "/data/dictionary.bin")
    url = os.environ.get("DICTIONARY_URL", "")
    os.makedirs(os.path.dirname(bin_path) or ".", exist_ok=True)

    if not url:
        if _cached_pair_is_valid(bin_path):
            print(f"[fetch_dictionary] no DICTIONARY_URL; using mounted {bin_path}")
            return 0
        print(
            "[fetch_dictionary] FATAL: no DICTIONARY_URL and no valid dictionary "
            f"at {bin_path}",
            file=sys.stderr,
        )
        return 1

    # Download both halves to temp names first: the swap to the real names is
    # atomic per file, so a crash mid-download can never leave a fresh manifest
    # describing a stale .bin.
    workdir = os.path.dirname(bin_path) or "."
    tmp_bin_name = tmp_man_name = ""
    try:
        with tempfile.NamedTemporaryFile(dir=workdir, delete=False) as tmp_bin:
            tmp_bin_name = tmp_bin.name
        with tempfile.NamedTemporaryFile(dir=workdir, delete=False) as tmp_man:
            tmp_man_name = tmp_man.name
        _download(_manifest_url(url), tmp_man_name)
        _download(url, tmp_bin_name)
        expected = _expected_sha(tmp_man_name)
        actual = _sha256(tmp_bin_name)
        if not expected or actual != expected:
            raise ValueError(f"sha mismatch: manifest says {expected}, .bin is {actual}")
        os.replace(tmp_man_name, _manifest_path(bin_path))
        os.replace(tmp_bin_name, bin_path)
        print(f"[fetch_dictionary] fetched {url} -> {bin_path} (sha256 {actual[:12]}…)")
        return 0
    except Exception as exc:  # noqa: BLE001 — every failure funnels into the cache policy
        for leftover in (tmp_bin_name, tmp_man_name):
            if leftover and os.path.exists(leftover):
                os.unlink(leftover)
        if _cached_pair_is_valid(bin_path):
            print(
                f"[fetch_dictionary] WARNING: fetch failed ({exc}); serving the "
                f"cached dictionary at {bin_path} — check built_at in /health for staleness",
                file=sys.stderr,
            )
            return 0
        print(f"[fetch_dictionary] FATAL: fetch failed and no valid cache: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
