# Recommended way to run the agent when test execution is enabled:
# uploaded code then runs inside this container, not on your machine.
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends nodejs && rm -rf /var/lib/apt/lists/*
RUN useradd --create-home agent
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY cleanup_agent ./cleanup_agent
COPY web ./web
USER agent
ENV CLEANUP_DATA_DIR=/home/agent/data
# Test execution stays off unless explicitly enabled: it runs uploaded code.
ENV CLEANUP_ALLOW_TEST_EXECUTION=0
EXPOSE 8000
# Hosting platforms such as Render pass the port in $PORT (read by the app; default 8000).
CMD ["python", "-m", "cleanup_agent", "--host", "0.0.0.0"]
