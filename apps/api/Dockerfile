FROM python:3.11-slim AS runtime
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN pip install --no-cache-dir uv==0.12.10 \
    && uv sync --frozen --no-dev
ARG TARGETARCH
RUN apt-get update \
    && apt-get install --no-install-recommends -y ca-certificates curl \
    && case "${TARGETARCH}" in \
         amd64) rayloc_asset="rayloc-2026.11.7-x86_64-unknown-linux-musl.tar.gz"; \
                rayloc_sha="31f83e7ad5809f24c5876973101dbb4899284c51844353b5f8283bcb9aaa7a76" ;; \
         arm64) rayloc_asset="rayloc-2026.11.7-aarch64-unknown-linux-musl.tar.gz"; \
                rayloc_sha="72859ce6dad85e2dc882e244e08ac3a3375284f3a8696896637ac20dbdccae8c" ;; \
         *) echo "unsupported Rayloc target architecture: ${TARGETARCH}" >&2; exit 1 ;; \
       esac \
    && curl --fail --location --silent --show-error \
         "https://github.com/nhtua/rayloc/releases/download/v2026.11.7/${rayloc_asset}" \
         --output /tmp/rayloc.tar.gz \
    && echo "${rayloc_sha}  /tmp/rayloc.tar.gz" | sha256sum --check --status \
    && tar -xzf /tmp/rayloc.tar.gz -C /tmp \
    && install -o root -g root -m 0755 \
         "/tmp/${rayloc_asset%.tar.gz}/rayloc" /usr/local/bin/rayloc \
    && rayloc --version | grep -Fx "rayloc 2026.11.7" \
    && rm -rf /tmp/rayloc.tar.gz "/tmp/${rayloc_asset%.tar.gz}" \
    && apt-get purge -y --auto-remove curl \
    && rm -rf /var/lib/apt/lists/*
COPY src/ src/
COPY alembic/ alembic/
COPY alembic.ini .
RUN groupadd --gid 1000 openship \
    && useradd --uid 1000 --gid 1000 --create-home --shell /usr/sbin/nologin openship \
    && mkdir -p /var/lib/openship/artifacts \
    && chown -R 1000:1000 /app /home/openship /var/lib/openship

# Source-mounted Compose development needs the same locked runtime packages plus
# watchmedo and the rest of the repository's development dependency group.
FROM runtime AS development
RUN uv sync --frozen --all-groups
ENV HOME=/home/openship
USER 1000:1000

FROM runtime AS production
ENV HOME=/home/openship
USER 1000:1000
# Default to API server
CMD ["uv", "run", "uvicorn", "src.openship.main:app", "--host", "0.0.0.0", "--port", "8000"]
