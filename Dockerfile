# nanobot (https://github.com/HKUDS/nanobot) with a Photon channel for iMessage and SMS.
#
# Base: official Python 3.12.16 slim image, pinned by its multi-arch index digest.
# To upgrade, change the tag and the digest together.
FROM python:3.12.16-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONFAULTHANDLER=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    VIRTUAL_ENV=/opt/venv \
    PATH=/opt/venv/bin:$PATH \
    TIKTOKEN_CACHE_DIR=/opt/tiktoken \
    HOME=/home/nanobot

# nanobot-ai, photonhq-api, python-socketio and every transitive dependency,
# each pinned with hashes. --no-deps: nothing outside requirements.txt installs.
COPY requirements.txt /tmp/requirements.txt
RUN python -m venv "$VIRTUAL_ENV" \
    && pip install --require-hashes --no-deps --only-binary=:all: -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt

# The token vocabulary nanobot counts with. tiktoken checks the file against a
# SHA-256 it ships with; caching it here means the agent downloads nothing at runtime.
RUN python -c "import tiktoken; tiktoken.get_encoding('cl100k_base')"

# nanobot discovers channels only inside its own nanobot/channels package.
COPY photon_channel/ /opt/venv/lib/python3.12/site-packages/nanobot/channels/photon/
RUN python -c "from nanobot.channels.registry import discover_plugins; \
from nanobot.channels.photon.runtime import PhotonChannel; \
assert discover_plugins({'photon'})['photon'].load_channel_class() is PhotonChannel"

# The virtualenv stays owned by root, so the agent cannot install packages or
# update itself. Its state lives in /home/nanobot/.nanobot: mount a volume there.
RUN useradd --create-home --uid 1000 --shell /usr/sbin/nologin nanobot \
    && mkdir -p /home/nanobot/.nanobot \
    && chown nanobot:nanobot /home/nanobot/.nanobot

COPY docker/config.json /opt/nanobot-photon/config.json
COPY docker/entrypoint.sh /opt/nanobot-photon/entrypoint.sh
COPY docker/nanobot-pairing.sh /usr/local/bin/nanobot-pairing
RUN chmod 0755 /opt/nanobot-photon/entrypoint.sh /usr/local/bin/nanobot-pairing

# Starts as root only to hand the mounted volume to the nanobot user.
# hadolint ignore=DL3002
USER root
ENTRYPOINT ["/opt/nanobot-photon/entrypoint.sh"]
