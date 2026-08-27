# srkg-tagger: the OLS4 text_tagger as a standalone HTTP service, on Amazon Linux 2023.
#
# Build context is the REPO ROOT (the ../text_tagger COPY needs it):
#   docker build -f srkg-tagger/Dockerfile -t srkg-tagger .
#
# AL2023 base for the swiss-rockets-dev AWS security posture. The tagger is
# COMPILED inside an AL2023 builder stage — NOT copied from the host — because a
# host binary built against Ubuntu glibc 2.39 won't run on AL2023's glibc 2.34
# (versioned-symbol mismatch). Compiling in-image links it against AL's glibc.
#
# NO dictionary is baked in: the image is vocabulary-agnostic. At boot,
# entrypoint.sh fetches the .bin + manifest from DICTIONARY_URL (https:// or
# s3://), verifies the manifest's sha256, and caches the pair on /data — mount
# a volume there to survive restarts without re-downloading.

FROM public.ecr.aws/amazonlinux/amazonlinux:2023 AS tagger-build
RUN dnf install -y gcc tar gzip && dnf clean all
RUN curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y
ENV PATH="/root/.cargo/bin:${PATH}"
# The OLS4 text_tagger crate from this repo — reused as-is, no code changes.
COPY text_tagger/ /src/text_tagger/
WORKDIR /src/text_tagger
RUN cargo build --release

FROM public.ecr.aws/amazonlinux/amazonlinux:2023 AS runtime
RUN dnf install -y python3.11 python3.11-pip && dnf clean all
COPY --from=tagger-build /src/text_tagger/target/release/ols_text_tagger /usr/local/bin/ols_text_tagger
COPY srkg-tagger/app.py srkg-tagger/fetch_dictionary.py /app/
COPY srkg-tagger/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh \
    && python3.11 -m pip install --no-cache-dir flask gunicorn boto3
ENV TAGGER_BIN=/usr/local/bin/ols_text_tagger \
    TAGGER_DB=/data/dictionary.bin \
    PYTHONPATH=/app
VOLUME /data
EXPOSE 8080
ENTRYPOINT ["/entrypoint.sh"]
