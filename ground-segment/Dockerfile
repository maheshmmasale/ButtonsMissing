FROM python:3.12-slim

WORKDIR /app

# Install curl for container health troubleshooting if needed
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY ground_segment/ ./ground_segment/

ENV PYTHONUNBUFFERED=1
ENV HOST=0.0.0.0
ENV PORT=8080
ENV DB_PATH=/data/ground_segment.db

RUN mkdir -p /data
VOLUME ["/data"]
EXPOSE 8080

CMD ["python3", "-m", "ground_segment.supervisor"]
