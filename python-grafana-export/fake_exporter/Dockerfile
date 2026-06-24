FROM python:3.11-slim

WORKDIR /app

RUN pip install --no-cache-dir prometheus_client

COPY fake_exporter.py .

CMD ["python", "-u", "fake_exporter.py"]