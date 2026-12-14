# Signal relay (and the one-time EFS seed step). Build context: repo root.
FROM public.ecr.aws/docker/library/python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY relay/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt
COPY relay/relay /app/relay
COPY privacy/gp_privacy /app/gp_privacy

# Same uid/gid as signal-cli in its image and the EFS access point.
RUN groupadd --gid 1000 relay && useradd --uid 1000 --gid 1000 --no-create-home relay
USER 1000:1000

ENTRYPOINT ["python", "-m"]
CMD ["relay.main"]
