# pipeshub-migrate: runs the schema migrations (python -m db.migrate) and nothing else.
# psycopg is LGPL-3.0; it ships only in this tool image, never in the application images.
# Build from the repository root:  docker build -f backend/db/Dockerfile -t pipeshubai/pipeshub-migrate .
# Pinned by digest (SEC-SC-11; an OCI index: linux/amd64 and linux/arm64), the same base as Dockerfile.base. To bump,
# resolve the digest of the new tag and run the migration tests on a fresh database.
# The tool's source. install.sh exports this stage (--target source) and runs db/source-digest.sh on it, so it reads the
# same files, after .dockerignore, that the image gets. backend/db holds this Dockerfile too (the root .dockerignore lets
# it in), so the digest also moves with the recipe and the base image's pin below.
FROM scratch AS source
COPY backend/db /app/db
# The extra-migration-locations list is read from here by file path (see db/locations.py).
COPY backend/python/app/edition.py /app/python/app/edition.py
# The TLS note for PG_MIGRATE_URL and PG_ADMIN_URL is read from here by file path (see db/tls.py).
COPY backend/python/app/core/db/tls.py /app/python/app/core/db/tls.py

FROM python:3.12-slim@sha256:f77ac9e44ae96ef2c90b8053ea08c31f8be030f824196b0ae4db6d462c84e51f

WORKDIR /app
COPY backend/db/requirements.lock /tmp/requirements.lock
# pip reaches PyPI with Groups limited to classic curves: OpenSSL 3.5 also offers ML-KEM, which makes the
# ClientHello span two packets, and some networks drop that handshake to PyPI's CDN so pip times out.
RUN printf 'openssl_conf=c\n[c]\nssl_conf=s\n[s]\nsystem_default=d\n[d]\nGroups=X25519:secp256r1:secp384r1\n' > /tmp/no-mlkem.cnf && export OPENSSL_CONF=/tmp/no-mlkem.cnf && pip install --no-cache-dir --require-hashes --no-deps -r /tmp/requirements.lock && rm /tmp/requirements.lock /tmp/no-mlkem.cnf

COPY --from=source /app /app
RUN sh /app/db/source-digest.sh /app > /app/source-sha256

RUN useradd --uid 1000 --no-create-home migrate
USER 1000
CMD ["python", "-m", "db.migrate"]
