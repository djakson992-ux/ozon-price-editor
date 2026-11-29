FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

COPY requirements.lock ./
RUN pip install --no-cache-dir --require-hashes -r requirements.lock \
    && useradd --uid 10001 --no-create-home editor \
    && install -d -m 0700 -o editor -g editor /data /keys

COPY app ./app
USER editor
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
