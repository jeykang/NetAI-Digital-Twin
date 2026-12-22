# A fixed release: `latest` made every rebuild a possible upgrade of the metadata
# database. Change it here, or with SUPERSET_VERSION in .env (docker compose build).
ARG SUPERSET_VERSION=6.1.0
FROM apache/superset:${SUPERSET_VERSION}

USER root

# Install DB drivers into Superset's runtime venv (/app/.venv)
# Use `uv` because that is what the upstream image uses for dependency management.
RUN set -eux; \
		export VIRTUAL_ENV=/app/.venv; \
		export PATH="/app/.venv/bin:${PATH}"; \
		command -v uv; \
		uv pip install --no-cache-dir \
			trino \
			psycopg2-binary; \
		/app/.venv/bin/python -c "import psycopg2; import trino; print('drivers-ok')"

USER superset
