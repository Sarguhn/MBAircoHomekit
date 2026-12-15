# Airco controller — self-hosted Mitsubishi Heavy Industries (WF-RAC) control
# web UI + HomeKit bridge + Cloudflare Tunnel remote access.
#
# NOTE: config.yaml is NOT baked into the image — it is mounted from the
# project folder (see docker-compose.yml). The app starts in "onboarding
# mode" without it.

FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY airco/ airco/
COPY scripts/ scripts/

# Non-root user. /app/data holds identity.json, homekit.state and
# known_macs.json — mount it as a volume so pairing survives rebuilds.
RUN useradd --create-home --uid 1000 airco
USER airco

# Documentation only — with network_mode: host the app binds its own ports
# (web UI 8090, HomeKit 51827) directly on the host.
EXPOSE 8090 51827

CMD ["python", "-m", "airco.main"]