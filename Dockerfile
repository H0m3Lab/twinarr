# Twinarr - seed the same torrent on more trackers (by H0m3Lab)
FROM python:3.12-slim-bookworm
WORKDIR /app
COPY twinarr.py /app/
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOME=/tmp DATA_DIR=/data
VOLUME /data
HEALTHCHECK --interval=60s --timeout=10s --start-period=30s CMD ["python3", "-c", "import os,http.client as h; c=h.HTTPConnection('127.0.0.1', int(os.environ.get('UI_PORT', '8383')), timeout=8); c.request('GET', '/health'); r=c.getresponse(); r.read(); c.close(); raise SystemExit(r.status != 200)"]
ENTRYPOINT ["python3", "/app/twinarr.py"]
CMD ["daemon"]
