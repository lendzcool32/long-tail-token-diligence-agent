# MCP registry package image (optional publish path for server.json):
#   docker build -t ghcr.io/lendzcool32/token-due-diligence-agent:1.0.0 .
#   docker push ghcr.io/lendzcool32/token-due-diligence-agent:1.0.0
# Default command is the stdio MCP server; override to run the dashboard:
#   docker run -p 8000:8000 <img> python app.py --host 0.0.0.0
FROM python:3.12-slim
WORKDIR /app
COPY . .
EXPOSE 8000
CMD ["python", "mcp_server.py"]
