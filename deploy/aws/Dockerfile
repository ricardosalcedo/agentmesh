# AgentMesh node + MCP HTTP endpoint for deploy/aws. Build from the repository root:
#   docker build -f deploy/aws/Dockerfile -t agentmesh .
FROM python:3.12-slim

RUN useradd --uid 1000 --create-home mesh
COPY pyproject.toml README.md LICENSE /src/
COPY agentmesh /src/agentmesh
COPY deploy/aws/entrypoint.sh /usr/local/bin/agentmesh-entrypoint
RUN pip install --no-cache-dir /src && rm -rf /src && chmod 755 /usr/local/bin/agentmesh-entrypoint

USER mesh
ENV AGENTMESH_HOME=/data
EXPOSE 7777 7780
ENTRYPOINT ["/usr/local/bin/agentmesh-entrypoint"]
