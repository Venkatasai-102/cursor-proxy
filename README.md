# cursor-proxy (`cproxy`)

**A local context optimizer for Cursor.** It uses a small on-device model (via
[Ollama](https://ollama.com)) to distill GB-scale log bundles and large/legacy
codebases into compact, reference-indexed digests *before* they enter Cursor's
context — cutting token/billing usage — while preserving the agent's freedom to
drill into the raw sources on demand.

## Why

Cursor is moving to **token-based billing**. With token billing, the dominant
cost is not your typed prompt but the **massive context** the agent ingests:
GB-sized log bundles during debugging and big legacy codebases.

Cursor's Agent mode can't be transparently proxied (the `Override OpenAI Base
URL` setting only affects Ask/Plan chat and forces your own API keys). So instead
of intercepting Cursor, `cproxy` sits **beside** it:

1. **Distill** heavy context locally into a small digest.
2. Feed only the digest into Cursor.
3. Let the agent **drill down** into exact raw slices on demand via a reference
   index — so it never loses access to the full detail, it just pays for it only
   when needed.

```mermaid
flowchart TD
    Logs["GB logs / legacy code"] --> Distiller["cproxy distill (streaming + local SLM)"]
    Distiller --> Digest["digest.md (compact)"]
    Distiller --> Index["index.json (chunk to raw refs)"]
    Digest --> Cursor["Cursor agent context"]
    Cursor -->|"digest insufficient"| Fetch["cproxy fetch / grep"]
    Fetch --> Index
    Index --> Raw["exact raw slice"]
    Raw --> Cursor
```

## Install

Requires Python 3.9+ and (optionally) Ollama.

```bash
git clone <this-repo> cursor-proxy && cd cursor-proxy
python3 -m venv .venv && source .venv/bin/activate
pip install -e .

# Optional but recommended: a small local model
brew install ollama            # macOS
ollama serve &                 # start the server
ollama pull llama3.2:3b         # default model (see cproxy status)
```

Without Ollama, `cproxy` still produces a **heuristic** (non-LLM) digest and the
`fetch`/`grep` drill-down works unchanged.

### Using a remote Ollama (e.g. cproxy on a VM, Ollama on your Mac)

If you can't install Ollama on the machine where `cproxy` runs (a Linux VM,
a CI box, a container), you can point it at an Ollama instance running elsewhere
on the network. All SLM calls are plain HTTP — no local GPU or Ollama binary is
needed on the `cproxy` side.

**On the Mac (or wherever Ollama runs):**

```bash
# Make Ollama listen on all interfaces (default is 127.0.0.1 only)
OLLAMA_HOST=0.0.0.0 ollama serve

# Verify from the remote machine (replace <mac-ip>)
# curl http://<mac-ip>:11434/api/tags
```

**On the VM (where cproxy runs):**

```bash
# Option 1: per-command flag
cproxy distill logs /path/to/logs --ollama-host http://<mac-ip>:11434

# Option 2: environment variable
export CPROXY_OLLAMA_HOST=http://<mac-ip>:11434

# Option 3: config file (~/.cproxy/config.yaml or .cproxy.yaml)
#   ollama_host: http://<mac-ip>:11434

# Verify
cproxy status --ollama-host http://<mac-ip>:11434
```

Ensure port `11434` is reachable (not blocked by firewall/VPN). The heavy work
(streaming, chunking, indexing) runs locally on the VM; only the SLM
summarization prompts go over the network.

## Exact steps

```bash
# 0. one-time setup
cd cursor-proxy
python3 -m venv .venv && source .venv/bin/activate   # activate the venv
pip install -e .                                      # puts `cproxy` on PATH
ollama serve &                                        # start local model server
ollama pull llama3.2:3b                               # or qwen2.5:3b

# 1. confirm it's live
cproxy status                 # ollama up: True, model present: True

# 2. (optional) watch it work in real time — run in a SECOND terminal
cproxy logs -f                # live tail of everything cproxy does

# 3. distill heavy context (logs or code)
cproxy distill logs /path/to/logs --query "what you're debugging" --out .cproxy_out
#   -> reads .cproxy_out/digest.md (compact) + .cproxy_out/index.json (raw refs)

# 4. drill into the exact raw lines only where needed
cproxy fetch c00007 --out .cproxy_out            # raw slice for a chunk
cproxy fetch c00007 --out .cproxy_out --expand 20
cproxy grep "OutOfMemory|connection refused" --out .cproxy_out -C 3

# 5. (optional) cheap docs / prompt compression
echo "<terse draft>"   | cproxy expand --style readme
echo "<verbose prompt>" | cproxy optimize
```

Add `-v` to any command to also mirror the log to your screen as it happens
(e.g. `cproxy distill logs ... -v`).

## Quick start

```bash
cproxy status                                  # check model / config
cproxy init                                    # write ~/.cproxy/config.yaml
```

### Debugging a GB log bundle

```bash
# 1. Distill (streamed; never loads the whole bundle into RAM)
cproxy distill logs /var/log/myservice --query "checkout 500s" --out .cproxy_out

# 2. Read .cproxy_out/digest.md — error signatures, bursts, ranked chunks

# 3. Drill into exactly what you need
cproxy fetch c00042 --out .cproxy_out --expand 20
cproxy grep "OutOfMemory|connection refused" --out .cproxy_out -C 3
```

The digest surfaces:
- anomaly counts (fatal/error/stack/failure/http5xx/warn),
- top recurring **error signatures** (timestamps/ids/numbers normalized),
- **error bursts** over time,
- the highest-signal **chunks** with `cproxy fetch` ids,
- a model-written incident summary (when Ollama is available).

### Understanding a large/legacy codebase

```bash
cproxy distill code /path/to/legacy-repo --query "payment retry logic" --out .cproxy_out
cproxy fetch c00007 --out .cproxy_out
```

Produces a language mix, ranked-by-relevance file list with extracted symbols,
per-region model summaries, and indexed chunks for drill-down.

### Low-token documentation / README workflow

Ask Cursor for a **terse** draft (cheap), then expand it locally for free:

```bash
echo "- init: creates config
- distill: logs|code -> digest+index
- fetch/grep: raw drill-down" | cproxy expand --style readme
```

Optionally compress an over-long prompt before sending (low ROI, off by default):

```bash
echo "Could you please, if possible, refactor ..." | cproxy optimize
```

## Watch it work (logging)

Every command appends timestamped events to a single log file (default
`.cproxy_out/cproxy.log` in the project directory), so you can see exactly what
the framework is doing:
which files it scanned, each SLM call and how long it took, and every
fetch/grep drill-down.

```bash
cproxy logs -f            # live tail (like tail -f); Ctrl-C to stop
cproxy logs -n 100        # last 100 lines
cproxy logs --path        # print the log file path
cproxy <cmd> -v           # also mirror the log to stderr while running
```

Example live output:

```
2026-07-24 12:35:17 INFO  cproxy.distill.logs | distill logs start: root=/var/log/svc query='checkout 500s' slm=up
2026-07-24 12:35:17 INFO  cproxy.distill.logs | scanned app.log (1.2GB, 8,201,334 lines)
2026-07-24 12:35:17 INFO  cproxy.distill.logs | map-reduce over 12 high-signal chunks
2026-07-24 12:35:17 INFO  cproxy.slm          | generate -> model=llama3.2:3b prompt_chars=5842
2026-07-24 12:35:19 INFO  cproxy.slm          | generate done in 2.60s -> response_chars=206
2026-07-24 12:35:26 INFO  cproxy.fetch        | fetch c00007 (/var/log/svc/app.log:41211-41680) expand=0
```

This is also how you can tell **SLM mode vs heuristic mode**: with Ollama up you
see `cproxy.slm | generate ...` lines; when it's down you see
`SLM unavailable; using heuristic extractive summary` instead.

Change the location or verbosity via `--log-file`, or in config with `log_file`
and `log_level`.

## Cursor integration

This repo ships a rule and a skill so the agent uses `cproxy` automatically:

- [.cursor/rules/cproxy.mdc](.cursor/rules/cproxy.mdc) — always-on guidance to
  distill large logs/code before reading them raw.
- [.cursor/skills/cproxy/SKILL.md](.cursor/skills/cproxy/SKILL.md) — the full
  distill -> drill-down workflow the agent can invoke.

## Commands

| Command | Purpose |
| --- | --- |
| `cproxy distill logs <path>` | Distill a log file/dir/bundle (`--query`, `--out`) |
| `cproxy distill code <path>` | Distill a codebase (`--query`, `--out`) |
| `cproxy fetch <chunk-id>` | Raw slice for a chunk (`--expand N`, `--index`/`--out`) |
| `cproxy grep <pattern>` | Grep indexed raw sources (`-C N`, `--max`, `--case-sensitive`) |
| `cproxy optimize` | Compress a prompt (stdin or `--text`) |
| `cproxy expand` | Expand terse text (`--style docs\|readme\|prose`) |
| `cproxy logs` | Show/tail the log file (`-f` follow, `-n N`, `--path`) |
| `cproxy status` | Show SLM/config status |
| `cproxy init` | Write default config |

Common flags on the action commands: `-v/--verbose` (mirror log to stderr),
`--log-file PATH`, `--model`, `--ollama-host`.

## Configuration

Layered (later overrides earlier): built-in defaults →
`~/.cproxy/config.yaml` → `./.cproxy.yaml` → `CPROXY_*` env vars.

Key settings (see [cproxy/config.py](cproxy/config.py) for all):

| Key | Default | Meaning |
| --- | --- | --- |
| `model` | `llama3.2:3b` | Ollama model |
| `ollama_host` | `http://127.0.0.1:11434` | Ollama endpoint |
| `digest_token_budget` | `4000` | Target digest size |
| `map_chunk_tokens` | `1500` | Size of each chunk sent to the SLM |
| `max_raw_slice_lines` | `400` | Cap on a single `fetch` |
| `log_dedup` | `true` | Collapse repeated log lines |
| `verbose_expand` / `prompt_optimize` | `false` | Optional modes |
| `offline_fallback` | `true` | Heuristic digest when Ollama is down |
| `log_file` | `.cproxy_out/cproxy.log` | Where events are logged (`cproxy logs -f`) |
| `log_level` | `INFO` | Log file verbosity |

## How it stays scalable

- Logs are **streamed** line-by-line with running byte/line offsets; only the
  highest-signal chunks are sent to the model (map-reduce), never the whole file.
- The reference `index.json` maps every chunk to an exact `{path, line-range,
  byte-range}`, so `fetch` uses random-access byte seeks on plain files (line
  scan for `.gz`).

## License

MIT
