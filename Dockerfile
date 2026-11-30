FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 DATABASE_PATH=/app/data/julian-1.4.sqlite3
WORKDIR /app
COPY pyproject.toml README.md ./
COPY eventops ./eventops
RUN pip install --no-cache-dir . && useradd --uid 10001 --create-home botuser \
    && mkdir /app/data && chown botuser:botuser /app/data
USER botuser
CMD ["python", "-m", "eventops"]
