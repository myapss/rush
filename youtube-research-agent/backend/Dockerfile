# Ubuntu 24.04 ships Python 3.12 and the `adb` package needed to control the
# DeviceFarm.io phone over its ADB endpoint.
FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    VIRTUAL_ENV=/opt/venv PATH=/opt/venv/bin:$PATH

RUN apt-get update \
    && apt-get install -y --no-install-recommends python3.12 python3.12-venv adb tzdata ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && python3.12 -m venv /opt/venv

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .

RUN useradd --create-home app && chown -R app /app
USER app

EXPOSE 8000
# PORT is injected by hosts such as Railway. Set HOST=:: there: Railway's
# private network can be IPv6-only. Docker Compose keeps the IPv4 default.
CMD ["sh", "-c", "exec uvicorn app.main:app --host ${HOST:-0.0.0.0} --port ${PORT:-8000}"]
