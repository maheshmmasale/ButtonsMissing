"""Space Race ground segment: REST client, RFC 6455 WebSocket client, SQLite
stream store, stream ingestor and a deterministic 1 s control daemon.

Standard library only (Python 3.11+). Run from the repository root (the
directory that contains both `astrokit/` and `ground_segment/`):

    python3 -m ground_segment.ingestor
    python3 -m ground_segment.daemon --dry-run

See ground_segment/README.md.
"""
__all__ = ["config", "http_api", "ws", "store", "ingestor", "daemon"]
