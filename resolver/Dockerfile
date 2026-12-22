FROM node:24-bookworm-slim@sha256:115c0283a4266dd3efe6c0cd3841738842d8fd66fb8b4fd2eebbaee2ff7d27b8 AS ff1
WORKDIR /opt/ff1
COPY ff1/package*.json ./
RUN npm ci --ignore-scripts --no-audit --no-fund

FROM python:3.13.11-slim-bookworm@sha256:20080e807bfc404f8450b185cf0fc95d553462673598549613735f70a5b4d5d0

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/ff1/node_modules/.bin:${PATH}" \
    RESOLVER_FF1_ROOT=/state/ff1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

COPY --from=ff1 /usr/local/bin/node /usr/local/bin/node
COPY --from=ff1 /opt/ff1/node_modules /opt/ff1/node_modules
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/* && ff-cli --version

RUN groupadd --gid 10001 curio \
    && useradd --uid 10001 --gid 10001 --home-dir /nonexistent \
        --no-create-home --shell /usr/sbin/nologin curio

WORKDIR /app
COPY pyproject.toml constraints.txt ./
COPY src/ ./src/
RUN python -m pip install --no-cache-dir --constraint constraints.txt .

USER 10001:10001
EXPOSE 8090

HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=4 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8090/healthz', timeout=4).read()"]

CMD ["content-resolver"]
