ARG BUILD_FROM=python:3.12-slim
FROM ${BUILD_FROM}

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/data

WORKDIR /app

# Support Alpine, Debian, and Python Home Assistant base images with Python 3.12+, bash, and git
RUN if ! command -v python3 >/dev/null 2>&1 || ! python3 -m pip --version >/dev/null 2>&1 || ! command -v git >/dev/null 2>&1; then \
        if command -v apk >/dev/null 2>&1; then \
            apk add --no-cache python3 py3-pip bash git; \
        elif command -v apt-get >/dev/null 2>&1; then \
            apt-get update \
            && apt-get install -y --no-install-recommends python3 python3-pip python3-venv bash git \
            && rm -rf /var/lib/apt/lists/*; \
        fi; \
    fi \
    && if command -v apk >/dev/null 2>&1 && ! command -v bash >/dev/null 2>&1; then \
        apk add --no-cache bash; \
    fi \
    && mkdir -p /data

# Home Assistant Supervisor restricts Docker build context to homeassistant/.
# Copy config.yaml first so every version bump invalidates the cached pip install layer.
COPY config.yaml /tmp/addon-config.yaml
RUN rm -f /tmp/addon-config.yaml \
    && python3 -m pip install --no-cache-dir --break-system-packages \
        "git+https://github.com/aristocat85/instagram-to-mealie.git@main"

COPY run.sh /run.sh
RUN chmod a+x /run.sh

CMD ["/run.sh"]
