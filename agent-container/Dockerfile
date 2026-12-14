# gp-agent runtime image for Amazon Bedrock AgentCore Runtime.
#
# AgentCore Runtime requires a linux/arm64 container that listens on 8080 and
# serves GET /ping and POST /invocations (see gp_agent/server.py).
#
# Build from the REPOSITORY ROOT:
#   docker buildx build --platform linux/arm64 \
#     -f agent-container/Dockerfile -t gp-agent:local .
#
# Pin the base image by digest for reproducible, scannable builds, e.g.
#   --build-arg PYTHON_BASE_IMAGE=public.ecr.aws/docker/library/python:3.12-slim@sha256:<digest>
ARG PYTHON_BASE_IMAGE=public.ecr.aws/docker/library/python:3.12-slim

FROM --platform=linux/arm64 ${PYTHON_BASE_IMAGE}

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PORT=8080

RUN apt-get update \
    && apt-get upgrade -y \
    && apt-get install -y --no-install-recommends curl \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY agent-container/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

# Persona files (read by gp_agent.persona from /app) and the package.
COPY agent-container/IDENTITY.md agent-container/SOUL.md agent-container/SOUL_UPGRADED.md \
     agent-container/AGENTS.md agent-container/USER.md agent-container/TOOLS.md /app/
COPY agent-container/gp_agent /app/gp_agent
COPY privacy/gp_privacy /app/gp_privacy

# Run as an unprivileged user.
RUN useradd --system --uid 10001 --no-create-home agent
USER agent

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=10s --start-period=20s --retries=3 \
    CMD curl -f http://localhost:8080/ping || exit 1

ENTRYPOINT ["python", "-u", "-m", "gp_agent.server"]
