#!/bin/sh
# srkg-tagger entrypoint: materialise the dictionary, then serve.
# fetch_dictionary.py exits non-zero when no usable dictionary can be had;
# `set -e` turns that into a failed container rather than a lying /health.
#
# --preload is load-bearing, not tuning. app.py refuses to import without
# TAGGER_TOKEN. Without --preload, gunicorn binds the port and then imports the
# app inside each worker, so that refusal kills workers the master respawns
# forever — measured at ~100 respawns/second, with the port open and the
# container never exiting, so `set -e` above never fires and a TCP readiness
# probe passes on a service that cannot serve. --preload moves the import into
# the master, and the container exits 1 with one line.
#
# The cost: nothing may spawn the tagger subprocess at import time. OlsCliTagger
# only stores its arguments and spawns lazily on first use, so each worker still
# gets its own REPL after the fork. Warming the dictionary at import would hand
# every worker the SAME pipe, and their replies would interleave.
set -e
python3.11 /app/fetch_dictionary.py
exec gunicorn --preload --bind 0.0.0.0:8080 --workers "${GUNICORN_WORKERS:-2}" --timeout 120 app:app
