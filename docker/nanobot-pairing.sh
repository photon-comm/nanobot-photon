#!/bin/sh
# nanobot-pairing list | approve <CODE> | deny <CODE>
# Runs as the nanobot user so the pairing store keeps the gateway's ownership.
set -eu
if [ "$(id -u)" = "0" ]; then
    exec setpriv --reuid=nanobot --regid=nanobot --init-groups "$0" "$@"
fi
exec python -m nanobot.channels.photon.pairing_cli "$@"
