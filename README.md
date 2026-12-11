# nanobot, on iMessage and SMS

This template runs [nanobot](https://github.com/HKUDS/nanobot), the lightweight open-source personal AI agent from HKUDS, and connects it to iMessage and SMS through [Photon](https://photon.codes). You text a number, and nanobot texts back. No Mac is involved.

It adds one thing to nanobot: a Photon channel (`photon_channel/`). The channel holds Photon's event stream open, so the service needs no public URL and no open port. It reads new messages from the stream and replies with the [Photon API](https://photon.codes/docs/beta). nanobot itself is the unmodified `nanobot-ai` release from PyPI.

## How it works

- The `Dockerfile` installs `nanobot-ai`, `photonhq-api` and `python-socketio` from `requirements.txt`, where every package is pinned with hashes. It then copies `photon_channel/` into nanobot's `nanobot/channels/photon/`, which is the only place nanobot looks for channels.
- `docker/entrypoint.sh` creates `~/.nanobot/config.json` from `docker/config.json` on first start. That config turns on the Photon channel and routes model calls through **Photon AI Gateway** (`custom` provider pointed at `${PHOTON_API_URL}/v1/projects/${PHOTON_PROJECT_ID}/ai/v1` using `PHOTON_API_KEY`), or OpenRouter when `OPENROUTER_API_KEY` is set, and turns off nanobot's WebUI so nothing listens on a public port. After that the file is yours: later deploys leave it alone. It refers to keys as `${VAR}`, so new keys need no edit.
- Everything nanobot keeps lives in `/home/nanobot/.nanobot`: config, sessions, memory, the agent workspace, and the Photon stream cursor. Mount a volume there.
- The agent runs as the non-root `nanobot` user. Its Python environment belongs to root, so the agent cannot install packages or update itself.

Each new message gets a read receipt where the platform supports one (on iMessage, the whole conversation is marked read), the agent shows as typing, and the reply arrives as plain text. Photos and voice messages reach the agent as files. Reactions, edits and unsends are ignored. nanobot's progress and tool-call messages are off for this channel, so a text thread only gets answers.

## Who can talk to the agent

nanobot answers only senders it knows:

- **Shared iMessage line:** Photon writes your paired number into `PHOTON_ALLOWED_USERS`, so you can start texting right away.
- **Dedicated iMessage line or SMS:** Photon pairs no owner, so set `ALLOWED_SENDERS` to your number (E.164, such as `+14155550123`) or email address.

Anyone else who messages a direct chat gets a pairing code and no answer. To let them in, approve the code from a shell in the container:

```sh
nanobot-pairing list
nanobot-pairing approve <CODE>
```

On Railway, open that shell with `railway ssh`. An allowed sender can also approve by texting `/pairing approve <CODE>` to the agent.

## Environment variables

| Variable | Required | What it is |
| --- | --- | --- |
| `PHOTON_PROJECT_ID` | Yes | Your Photon project ID (`pho_prj_…`). |
| `PHOTON_API_KEY` | Yes | A project API key (`pho_sk_…`) with `project:read`, `project:write`, `insights:write`, and `models:use`. |
| `MODEL` | No | Model ID for Photon AI Gateway. Defaults to `photon/interaction`. |
| `OPENROUTER_API_KEY` | No | Optional. Your [OpenRouter API key](https://openrouter.ai/settings/keys). When set, routes model calls through OpenRouter instead of Photon AI Gateway. |
| `OPENROUTER_MODEL` | No | Optional OpenRouter model override when `OPENROUTER_API_KEY` is set. |
| `ALLOWED_SENDERS` | No | Phone numbers or emails that may talk to the agent, comma-separated. |
| `PHOTON_ALLOWED_USERS` | No | Set by Photon to the paired owner on a shared line. Same format as `ALLOWED_SENDERS`. |
| `PHOTON_API_URL` | No | Photon API origin, without `/v1`. Defaults to `https://api.photon.codes`. |

The container stops at start with the names of anything missing, and never prints a value.

Other nanobot settings go in `~/.nanobot/config.json`; see the [nanobot configuration guide](https://github.com/HKUDS/nanobot/blob/main/docs/configuration.md). Keep one replica: two gateways on the same Photon project would both answer every message.

## Run it yourself

You need Docker, a Photon project with a line or number, and a project API key (no OpenRouter key required).

1. In this template's directory, copy `.env.example` to `.env` and fill it in. `.env` is git-ignored.

   ```sh
   cp .env.example .env
   ```

2. Build the image and start it with a named volume for nanobot's state:

   ```sh
   docker build -t nanobot-photon .
   docker run -d --name nanobot --restart unless-stopped \
     --env-file .env -v nanobot-data:/home/nanobot/.nanobot nanobot-photon
   ```

3. Watch it connect, then text your Photon number:

   ```sh
   docker logs -f nanobot
   ```

   `Connected to Photon project pho_prj_…` means the stream is up. If you see `Photon stream refused the connection`, Photon rejected the key: check `PHOTON_PROJECT_ID` and `PHOTON_API_KEY`. A key for another project looks the same.

To approve a pairing code, run `docker exec nanobot nanobot-pairing approve <CODE>`. To stop the agent, run `docker stop nanobot`. The volume keeps its memory and sessions.

## Deploy by hand on Railway

The New project page in the Photon dashboard does all of this for you. To do it yourself with the [Railway CLI](https://docs.railway.com/cli):

```sh
railway init --name nanobot
railway add --service nanobot
railway volume add --mount-path /home/nanobot/.nanobot
railway up
```

Then set the variables above on the service's **Variables** tab. Values typed on the command line end up in your shell history.

## Where data goes

- Messages and attachments come from Photon, and replies go back through the Photon API.
- By default, model calls go through **Photon AI Gateway** (`photon/interaction` or the model you pick). If you set `OPENROUTER_API_KEY`, the conversation goes directly to OpenRouter instead.
- nanobot's own tools can reach the web when the agent uses them, for example web search.
- The template sends nothing else anywhere. nanobot does not check for or install updates here.

## Upgrading nanobot

1. Change `nanobot-ai==` in `requirements.in`.
2. Regenerate the lockfile:

   ```sh
   uv pip compile requirements.in --universal --python-version 3.12 --generate-hashes -o requirements.txt
   ```

3. Run the tests, then build the image. The build fails if nanobot no longer finds the Photon channel.

## Develop

The tests run against an installed nanobot with the channel linked in:

```sh
uv venv -p 3.12 .venv
uv pip install --python .venv -r requirements.txt pytest pytest-asyncio
ln -s "$PWD/photon_channel" .venv/lib/python3.12/site-packages/nanobot/channels/photon
.venv/bin/python -m pytest
```

`tests/test_photon_stream.py` runs the channel against a local Socket.IO server that speaks Photon's subscribe and delivery protocol.

## License

MIT. nanobot is MIT-licensed by the nanobot contributors.
