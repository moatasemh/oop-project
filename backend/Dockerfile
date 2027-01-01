FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
# A single worker is required: check-in locks, caches and WebSocket hubs live in this process's memory.
# The graceful timeout closes open sockets so that the shutdown hook can flush pending writes.
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--timeout-graceful-shutdown", "5"]
