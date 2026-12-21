# checkov:skip=CKV_DOCKER_2: AgentCore Runtime health-checks the container over GET /ping (runtime/app.py); a Docker HEALTHCHECK is not used
FROM public.ecr.aws/docker/library/python:3.13-slim
ENV PYTHONUNBUFFERED=1
ENV PORT=8080
# AgentCore Runtime's container contract: listen on all interfaces inside the microVM. No port is published.
ENV M13_BIND_HOST=0.0.0.0
WORKDIR /app
COPY requirements.txt .
RUN python -m pip install --no-cache-dir -r requirements.txt
COPY module13 ./module13
RUN useradd --uid 10001 --no-create-home agent && chown -R agent /app
USER agent
EXPOSE 8080
# AgentCore Observability: ADOT auto-instrumentation exports Strands GenAI spans and the support.task span.
CMD ["opentelemetry-instrument", "python", "-m", "module13.runtime.app"]
