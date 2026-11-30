FROM python:3.11-slim

WORKDIR /app

# The hosted control plane queues bounded jobs only. Docker, kubectl and K3s
# credentials stay on the EC2 worker, so this image contains no cluster tools.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

EXPOSE 8000

CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
