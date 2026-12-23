#!/bin/sh
# Starts the nanobot gateway with the Photon channel.
#
# Runs as root only long enough to give the nanobot user the data volume, which
# Railway mounts as root, then re-executes itself as that user.
set -eu

data_dir="${HOME:-/home/nanobot}/.nanobot"

if [ "$(id -u)" = "0" ]; then
    mkdir -p "$data_dir"
    chown -R nanobot:nanobot "$data_dir"
    exec setpriv --reuid=nanobot --regid=nanobot --init-groups "$0" "$@"
fi

if [ ! -w "$data_dir" ]; then
    echo "nanobot-photon: $data_dir is not writable by uid $(id -u)." >&2
    exit 1
fi

# Fail fast with the names, never the values, of anything missing.
missing=""
for name in PHOTON_PROJECT_ID PHOTON_API_KEY OPENROUTER_API_KEY; do
    eval "value=\${$name:-}"
    [ -n "$value" ] || missing="$missing $name"
done
if [ -n "$missing" ]; then
    echo "nanobot-photon: set these environment variables:$missing" >&2
    exit 1
fi
case "$OPENROUTER_API_KEY" in
    sk-or-*) ;;
    *) echo "nanobot-photon: OPENROUTER_API_KEY should start with sk-or-." >&2; exit 1 ;;
esac

# config.json is created once and then belongs to the user. It refers to the
# keys as ${VAR}, so a redeploy with new keys needs no edit.
export OPENROUTER_MODEL="${OPENROUTER_MODEL:-anthropic/claude-sonnet-5.5}"
config="$data_dir/config.json"
if [ ! -f "$config" ]; then
    cp /opt/nanobot-photon/config.json "$config"
    echo "nanobot-photon: created $config"
fi

python -m nanobot.channels.photon.api_version "$config"
exec nanobot gateway --config "$config" "$@"
