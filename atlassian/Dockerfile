# Container image for the remote (streamable-http + Auth0) atlassian MCP server.
# Build context is this directory (atlassian/).
#
#   docker build -t atlassian-mcp .
#   docker run --rm -p 8099:8099 \
#     -e ATLASSIAN_MCP_AUTH0_DOMAIN=... -e ATLASSIAN_MCP_AUDIENCE=https://<host>/mcp \
#     -e ATLASSIAN_MCP_PUBLIC_URL=https://<host>/mcp \
#     -e BITBUCKET_USERNAME=... -e BITBUCKET_TOKEN=... -e BITBUCKET_URL=https://bitbucket.example.com \
#     atlassian-mcp
#
# No secrets are baked in: Auth0 + Bitbucket/Jira/Confluence creds and the public
# URL are injected at runtime (SSM/Secrets Manager via the EC2 instance role).
FROM python:3.13-slim

WORKDIR /app

# Non-root runtime user.
RUN useradd --create-home --uid 10001 appuser

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY atlassian.py .
COPY logo.png .

# Remote-mode defaults; everything else comes from runtime env.
ENV ATLASSIAN_MCP_TRANSPORT=streamable-http \
    ATLASSIAN_MCP_HOST=(redacted-ip) \
    ATLASSIAN_MCP_PORT=8099 \
    ATLASSIAN_MCP_READONLY=1 \
    PYTHONUNBUFFERED=1

EXPOSE 8099
USER appuser

# ALB / k8s health check: GET /health -> {"status":"ok"} (unauthenticated).
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://(redacted-ip):8099/health',timeout=3).status==200 else 1)"

CMD ["python", "atlassian.py"]
