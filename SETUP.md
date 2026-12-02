# Setup — current state and how to run it on another machine

## What is running right now

| Thing | Value |
|---|---|
| Container | `opencode-gateway` (image `opencode-gateway:local`) |
| Host port | `127.0.0.1:8765` (loopback only) |
| Container port | `8765` gateway, `49380` private OpenCode service |
| API base | `http://127.0.0.1:8765/v1` |
| API key | `local-secret` (env `GATEWAY_API_KEY`) |
| Default model | one model, chosen by `GATEWAY_MODEL`; the `model` field is optional |
| Restart policy | `unless-stopped` (survives reboot, since `docker` is enabled at boot) |
| Health | reports `healthy` |
| Image | 171 MB compressed, 599 MB unpacked, `linux/amd64` |
| Secrets in image | none — only `gateway.py` and `docker-entrypoint.sh` |
| State volume | named `*_opencode-data` (holds OpenCode state, not config) |

The container installs and runs **its own** OpenCode 2.4.3. It does not use, need, or touch a host OpenCode install.

## What any machine needs

- Docker Engine 24+ and Docker Compose v2 (any recent version)
- Outbound internet — inference happens in OpenCode's cloud; no GPU, no local model
- ~700 MB disk, ~400 MB free RAM
- Port `8765` free
- **No OpenCode account or API key.** Free models are reached anonymously. Verified on a fresh empty HOME.

Supported:

| Platform | Docker | Native |
|---|---|---|
| Linux `amd64` / `arm64` | ✅ | ✅ |
| macOS Intel / Apple Silicon | ✅ builds arm64 natively | ✅ expected |
| Windows 10/11 | ✅ Docker Desktop or WSL2 | ❌ not supported |

The container is Linux; on Windows/macOS it runs under Docker Desktop. A
`docker save` archive made here is `linux/amd64`, so on Apple Silicon prefer
`docker compose up -d --build` over loading that archive.

---

## Path A — from the repo (recommended)

```bash
git clone https://github.com/Manibalan05/opencode-gateway.git
cd opencode-gateway
docker compose up -d --build
```

The repo is **private**, so the clone asks for credentials. Use a GitHub PAT as the password (`x-access-token` as the username). Or copy the folder by USB/rsync and skip the clone.

Then check it:

```bash
curl -s http://127.0.0.1:8765/health
curl -s http://127.0.0.1:8765/v1/chat/completions \
  -H "Authorization: Bearer local-secret" -H "Content-Type: application/json" \
  -d '{"messages":[{"role":"user","content":"Reply with exactly: OK"}]}'
```

Expected: `{"status": "ok", ...}` and a reply containing `OK`, in 2–5 s.

## Path B — copy the image, no build

On this machine:

```bash
docker save opencode-gateway:local | gzip -1 > opencode-gateway-image.tar.gz   # 171 MB
```

Copy that file to the other machine, then:

```bash
gunzip -c opencode-gateway-image.tar.gz | docker load
docker run -d --name opencode-gateway --init --restart unless-stopped \
  -p 127.0.0.1:8765:8765 \
  -e GATEWAY_API_KEY=local-secret \
  -e GATEWAY_HOST=0.0.0.0 -e GATEWAY_PORT=8765 -e OPENCODE_PORT=49380 \
  opencode-gateway:local
```

No internet needed to *start*; internet is still needed for replies. Verified: `docker save` → `docker load` round-trip works.

## Path C — without Docker

Needs `python3` only, plus the OpenCode CLI:

```bash
curl -fsSL https://opencode.ai/v2/install | bash -s -- --no-modify-path
export PATH="$HOME/.opencode/bin:$PATH"
cd opencode-gateway
bash start_gateway.sh
```

Same address and key. Do **not** run this while the container is up — both use `8765`.

---

## Changing things

| Goal | Do this |
|---|---|
| Different API key | `GATEWAY_API_KEY='new-key' docker compose up -d --force-recreate` |
| Different host port | edit `ports:` in `docker-compose.yml` to `"127.0.0.1:9000:8765"`, then `docker compose up -d` |
| LAN / remote access | change the bind to `"0.0.0.0:8765:8765"` in `docker-compose.yml` and open the firewall |
| Different default model | set `GATEWAY_MODEL` (see below), then `docker compose up -d --force-recreate` |
| Enable tool calling | add `OPENROUTER_API_KEY=sk-or-...` to `.env`, then `docker compose up -d --force-recreate` (free models only) |
| Stop | `docker compose down` (keeps state) |
| Wipe container state | `docker compose down -v` |

Changing `GATEWAY_API_KEY` or `DEFAULT_MODEL` **without** `--force-recreate` / `--build` does nothing.

## After a reboot

`docker` is enabled at boot and the container is `restart=unless-stopped`, so it comes back by itself on **this** machine. On a new machine, enable the daemon:

```bash
sudo systemctl enable --now docker
```

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `permission denied` on docker | user not in `docker` group | `sudo usermod -aG docker $USER`, then log out/in |
| `port is already allocated` | something on 8765 (or host `start_gateway.sh` running) | stop it, or remap the port |
| health `200` but chat `502` with `503` | the upstream model was rotated | pick a working upstream model and set `GATEWAY_MODEL` |
| first reply after `down -v` is slow | OpenCode is creating state | expected, only the first call |
| `docker` command not found | daemon not installed/enabled | install `docker.io` + `docker-compose-v2`, enable the service |

## When upstream rotates

OpenCode changes its free roster without notice. The gateway hides that behind
a single model, so clients never need to change: the `model` field is optional
and unknown ids resolve to the default. When the current upstream model dies,
replies start failing with `502` + upstream `503`.

See what the install offers right now:

```bash
opencode models | grep free
```

Then point the gateway at one that works — no code edit, no rebuild:

```bash
GATEWAY_MODEL='provider/model-id' docker compose up -d --force-recreate
```

Probe first: some catalog entries exist but answer "Model is unavailable".
