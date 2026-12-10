FROM python:3.12-slim@sha256:46cb7cc2877e60fbd5e21a9ae6115c30ace7a077b9f8772da879e4590c18c2e3 AS runtime
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && pip check
RUN groupadd -g 10001 appuser && useradd --uid 10001 --gid 10001 --no-create-home appuser \
    && install -d -o appuser -g appuser /data
COPY app.py access.py ./
COPY static/dashboard.js static/
COPY templates/dashboard.html templates/
USER 10001:10001

FROM runtime AS test
USER root
COPY requirements-test.txt .
RUN pip install --no-cache-dir -r requirements-test.txt && pip check
COPY test_app.py scrape-watchlist.sh ./
USER 10001:10001
RUN --network=none python -m pytest -q -p no:cacheprovider

FROM runtime AS production
ENV SNAPCHAT_DB=/data/snapchat_tracker.db SNAPCHAT_WATCHLIST=/watchlists/watchlist.txt
EXPOSE 5000
CMD ["python", "app.py"]
