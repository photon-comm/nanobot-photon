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
for name in PHOTON_PROJECT_ID PHOTON_API_KEY; do
    eval "value=\${$name:-}"
    [ -n "$value" ] || missing="$missing $name"
done
if [ -n "$missing" ]; then
    echo "nanobot-photon: set these environment variables:$missing" >&2
    exit 1
fi

api_origin="${PHOTON_API_URL:-https://api.photon.codes}"
api_origin="${api_origin%/}"
api_origin="${api_origin%/v1}"
gateway_base="${api_origin}/v1/projects/${PHOTON_PROJECT_ID}/ai/v1"

selected_model="${MODEL:-photon/interaction}"

if [ -n "${OPENROUTER_API_KEY:-}" ]; then
    case "$OPENROUTER_API_KEY" in
        sk-or-*) ;;
        *) echo "nanobot-photon: OPENROUTER_API_KEY should start with sk-or-." >&2; exit 1 ;;
    esac
    export NANOBOT_PROVIDER="openrouter"
    export NANOBOT_OPENROUTER_API_KEY="$OPENROUTER_API_KEY"
    export NANOBOT_API_KEY="$PHOTON_API_KEY"
    export NANOBOT_API_BASE="$gateway_base"
    if [ -n "${OPENROUTER_MODEL:-}" ]; then
        export NANOBOT_MODEL="$OPENROUTER_MODEL"
    elif [ -n "${MODEL:-}" ] && [ "$MODEL" != "photon/interaction" ]; then
        export NANOBOT_MODEL="$MODEL"
    else
        export NANOBOT_MODEL="anthropic/claude-sonnet-5.5"
    fi
    export OPENROUTER_MODEL="${OPENROUTER_MODEL:-$NANOBOT_MODEL}"
else
    export NANOBOT_PROVIDER="custom"
    export NANOBOT_API_KEY="$PHOTON_API_KEY"
    export NANOBOT_API_BASE="$gateway_base"
    export NANOBOT_OPENROUTER_API_KEY=""
    export NANOBOT_MODEL="$selected_model"
fi

# config.json is created once and then belongs to the user. It refers to the
# keys as ${VAR}, so a redeploy with new keys needs no edit.
config="$data_dir/config.json"
# A config.json from before Photon AI Gateway names OpenRouter outright and
# can't start without its key, so set it aside and start from the new one.
if [ -z "${OPENROUTER_API_KEY:-}" ] && [ -f "$config" ] && grep -q '"provider": *"openrouter"' "$config"; then
    mv "$config" "$config.openrouter.bak"
    echo "nanobot-photon: no OPENROUTER_API_KEY, moved the OpenRouter config to $config.openrouter.bak"
fi
if [ ! -f "$config" ]; then
    cp "$(dirname "$0")/config.json" "$config"
    echo "nanobot-photon: created $config"
fi

exec nanobot gateway --config "$config" "$@"
