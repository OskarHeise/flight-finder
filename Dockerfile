FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Europe/Rome \
    FLIGHT_FINDER_DATA_DIR=/data

WORKDIR /app
COPY requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt

RUN useradd --system --user-group --home-dir /data flightfinder \
    && install -d -o flightfinder -g flightfinder /data
COPY app.py flight_source.py fare_index.py index.html airports.json airport_timezones.json ./
COPY static/ ./static/

USER flightfinder
EXPOSE 8010
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.build_opener(urllib.request.ProxyHandler({})).open('http://127.0.0.1:8010/api/health', timeout=3).close()"]
CMD ["python", "app.py"]
