#!/bin/sh
# srkg-tagger entrypoint: materialise the dictionary, then serve.
# fetch_dictionary.py exits non-zero when no usable dictionary can be had;
# `set -e` turns that into a failed container rather than a lying /health.
set -e
python3.11 /app/fetch_dictionary.py
exec gunicorn --bind 0.0.0.0:8080 --workers "${GUNICORN_WORKERS:-2}" --timeout 120 app:app
