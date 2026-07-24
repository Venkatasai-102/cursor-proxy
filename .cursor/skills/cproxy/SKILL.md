---
name: cproxy
description: Distill GB-scale log bundles and large/legacy codebases into compact, reference-indexed digests with a local model, then drill into raw sources on demand. Use whenever a debugging or code task would otherwise require reading large logs or a big codebase into context, to cut token/billing usage.
---

# cproxy: local context optimizer for Cursor

`cproxy` pre-processes heavy context **locally** (via an on-device Ollama model)
so only a compact digest enters this chat, while keeping full ability to read the
raw bytes on demand through a reference index.

## Setup check

Run once per session if unsure:

```bash
cproxy status
```

- If Ollama is down, distillation still works via a heuristic summary; only the
  model-written narrative is skipped. `fetch`/`grep` always work.
- Install (from the cursor-proxy repo): `pip install -e .` inside its venv, or
  invoke as `python -m cproxy ...`.

## 1. Distill (do this before reading big inputs)

Logs (a file, a directory, or a bundle; handles `.gz`):

```bash
cproxy distill logs /path/to/logs --query "why did checkout 500" --out .cproxy_out
```

Codebase:

```bash
cproxy distill code /path/to/repo --query "payment retry logic" --out .cproxy_out
```

Both write `.cproxy_out/digest.md` (read this) and `.cproxy_out/index.json`
(chunk id -> exact file + line/byte range). The digest lists chunk ids like
`c00007`.

## 2. Drill down (only where the digest is thin)

You have full freedom to inspect the real source — just do it surgically:

```bash
cproxy fetch c00007 --out .cproxy_out              # raw slice for a chunk
cproxy fetch c00007 --out .cproxy_out --expand 20  # widen by 20 lines each side
cproxy grep "OutOfMemory|connection refused" --out .cproxy_out -C 3
```

`grep` annotates each match with the chunk id containing it, so you can `fetch`
around any hit.

## 3. Optional: cheap docs/output

Ask for a terse draft, then expand locally for free:

```bash
echo "<terse bullet draft>" | cproxy expand --style readme
```

Compress an over-long prompt before sending (optional, low ROI):

```bash
echo "<verbose prompt>" | cproxy optimize
```

## Guidance
- Always distill before pulling large logs/code into context.
- Reference chunk ids when reasoning so drill-downs stay targeted.
- For small inputs, skip cproxy and read directly.
