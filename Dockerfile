FROM python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --disable-pip-version-check --no-cache-dir -r requirements.txt \
    && groupadd --gid 10001 zhizhi && useradd --uid 10001 --gid 10001 --no-create-home zhizhi
COPY manage.py .
COPY config/ ./config/
COPY ledger/ ./ledger/
USER 10001:10001
CMD ["gunicorn", "config.wsgi:application", "--bind", "0.0.0.0:8080", "--workers", "2", "--threads", "2", "--timeout", "90", "--worker-tmp-dir", "/tmp", "--access-logfile", "/dev/null"]
