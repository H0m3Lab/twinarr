# Twinarr - seed the same torrent on more trackers (by H0m3Lab)
FROM python:3.12-slim-bookworm
WORKDIR /app
COPY twinarr.py /app/
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOME=/tmp DATA_DIR=/data
VOLUME /data
HEALTHCHECK --interval=60s --timeout=10s --start-period=30s CMD ["python3", "-c", "import os,urllib.request as u; u.urlopen('http://127.0.0.1:' + os.environ.get('UI_PORT', '8383') + '/health', timeout=8)"]
ENTRYPOINT ["python3", "/app/twinarr.py"]
CMD ["daemon"]
