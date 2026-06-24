FROM python:3.11-slim

WORKDIR /app

RUN pip install --no-cache-dir prometheus_client

COPY anomaly_detector.py .

CMD ["python", "-u", "anomaly_detector.py"]