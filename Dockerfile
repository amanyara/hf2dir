# =============================================================================
# hf2dir — multi-stage image shared by the `web` (API+UI) and `worker` services.
#
#   Stage 1 (builder): install Python deps into an isolated venv.
#   Stage 2 (runtime): copy the venv + app code onto a slim base, run as a
#                      non-root user. No build toolchain in the final image.
#
# Behind a proxy, pass it in at build time (it is not baked into the image):
#   docker build --build-arg http_proxy=$http_proxy \
#                --build-arg https_proxy=$https_proxy -t hf2dir .
#
# Works with both the legacy builder and BuildKit (no BuildKit-only features).
# =============================================================================

# ------------------------------------------------------------------ builder ---
FROM python:3.11-slim AS builder

ARG http_proxy=
ARG https_proxy=

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Build deps only needed to compile wheels (kept out of the runtime image).
RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential \
    && rm -rf /var/lib/apt/lists/*

# Create an isolated virtualenv so we can copy just this into the runtime stage.
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

WORKDIR /app
COPY requirements.txt .
RUN pip install --upgrade pip && \
    pip install -r requirements.txt

# ------------------------------------------------------------------ runtime ---
FROM python:3.11-slim AS runtime

ARG http_proxy=
ARG https_proxy=

# Build metadata (populated by build.sh via --build-arg); surfaced as labels.
ARG APP_VERSION=dev
ARG GIT_COMMIT=unknown
ARG BUILD_DATE=unknown

LABEL org.opencontainers.image.title="hf2dir" \
      org.opencontainers.image.description="Batch downloader from Hugging Face into a storage directory" \
      org.opencontainers.image.version="${APP_VERSION}" \
      org.opencontainers.image.revision="${GIT_COMMIT}" \
      org.opencontainers.image.created="${BUILD_DATE}"

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/opt/venv/bin:$PATH" \
    APP_VERSION="${APP_VERSION}" \
    GIT_COMMIT="${GIT_COMMIT}" \
    TZ=UTC

# Runtime-only OS deps: curl for the healthcheck, tzdata + certs, and aria2 for
# the multi-connection download engine. Any build-time proxy comes from the
# http_proxy/https_proxy build args above and is not persisted into the image;
# the running container takes its proxy from .env.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl tzdata aria2 \
    && ln -snf /usr/share/zoneinfo/$TZ /etc/localtime && echo $TZ > /etc/timezone \
    && rm -rf /var/lib/apt/lists/*

# Copy the pre-built venv from the builder stage.
COPY --from=builder /opt/venv /opt/venv

WORKDIR /app
COPY app ./app
COPY web ./web

# State dirs (mounted as volumes in compose). Create + own by the app user.
# uid/gid 1000 aligns with the common host user so a bind-mounted storage
# directory stays writable.
RUN groupadd -g 1000 app && useradd -u 1000 -g app -s /usr/sbin/nologin app \
    && mkdir -p /data /logs /config \
    && chown -R app:app /app /data /logs

USER app

EXPOSE 8080

# Container-level healthcheck (compose also declares one for the web service).
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -fsS http://localhost:8080/healthz || exit 1

# Default command runs the web API; the worker service overrides it in compose
# with:  python -m app.worker.worker
CMD ["uvicorn", "app.api.main:app", "--host", "0.0.0.0", "--port", "8080"]
