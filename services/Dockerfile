FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

# Service source code is bind-mounted from the generated demo Git repository
# (var/demo-repo/services). Deploying a commit = updating that working tree and sending
# SIGHUP, which makes gunicorn start a fresh worker with the new code before retiring the
# old one (no dropped requests). The copy below is only a fallback for standalone runs.
COPY . /app

ENV PYTHONUNBUFFERED=1
ARG SERVICE=gateway
ENV SERVICE=${SERVICE}
CMD ["sh", "-c", "exec gunicorn ${SERVICE}.app:app -k uvicorn.workers.UvicornWorker -w 1 -b 0.0.0.0:8000 --graceful-timeout 5 --timeout 30"]
