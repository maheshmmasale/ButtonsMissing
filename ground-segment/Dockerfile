# Build context is the REPO ROOT (ground-segment imports astrokit.wire):
#   docker build -f ground-segment/Dockerfile .
FROM python:3.12-slim

WORKDIR /app

# Install curl for container health troubleshooting if needed
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates && rm -rf /var/lib/apt/lists/*

COPY ground-segment/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY ground-segment/ground_segment/ ./ground_segment/
# Shared stdlib wire rules (astrokit/astrokit is stdlib-only, no extra deps)
COPY astrokit/astrokit/ ./astrokit/

ENV PYTHONUNBUFFERED=1
ENV HOST=0.0.0.0
ENV PORT=8080
ENV DB_PATH=/data/ground_segment.db

RUN mkdir -p /data
VOLUME ["/data"]
EXPOSE 8080

CMD ["python3", "-m", "ground_segment.supervisor"]
