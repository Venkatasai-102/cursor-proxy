"""cproxy command-line interface.

Commands:
  cproxy distill logs <path> [--query Q] [--out DIR]
  cproxy distill code <path> [--query Q] [--out DIR]
  cproxy fetch <chunk-id> [--index FILE] [--expand N]
  cproxy grep <pattern> [--index FILE] [-C N] [--max N]
  cproxy optimize [--text T]         (else reads stdin)
  cproxy expand   [--text T] [--style docs|readme|prose]
  cproxy status
  cproxy init
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import __version__
from .config import GLOBAL_CONFIG_PATH, load_config, write_default_config
from .logging_setup import get_logger, resolve_log_file, setup_logging
from .slm import SLM
from .utils import eprint, read_stdin


def _add_common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--model", help="Override the Ollama model.")
    p.add_argument("--ollama-host", dest="ollama_host", help="Override Ollama host URL.")
    p.add_argument("-v", "--verbose", action="store_true",
                   help="Mirror the log to stderr as it happens.")
    p.add_argument("--log-file", dest="log_file", help="Override the log file path.")


def _init_logging(args: argparse.Namespace, config) -> None:
    """Configure logging from parsed args + config."""
    setup_logging(config, verbose=getattr(args, "verbose", False),
                  log_file=getattr(args, "log_file", None))
    get_logger().info("command: %s", getattr(args, "command", "?"))


def _default_index(out_dir: str) -> Path:
    return Path(out_dir) / "index.json"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cproxy",
        description="Local context optimizer for Cursor.",
    )
    parser.add_argument("--version", action="version", version=f"cproxy {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    # distill
    p_distill = sub.add_parser("distill", help="Distill logs or a codebase.")
    distill_sub = p_distill.add_subparsers(dest="kind", required=True)
    for kind in ("logs", "code"):
        sp = distill_sub.add_parser(kind, help=f"Distill {kind}.")
        sp.add_argument("path", help=f"Path to {kind} file or directory.")
        sp.add_argument("--query", "-q", help="Focus the distillation on this query.")
        sp.add_argument("--out", "-o", help="Output directory (default from config).")
        _add_common(sp)

    # fetch
    p_fetch = sub.add_parser("fetch", help="Fetch raw slice for a chunk id.")
    p_fetch.add_argument("chunk_id")
    p_fetch.add_argument("--index", "-i", help="Path to index.json.")
    p_fetch.add_argument("--out", "-o", help="Output dir to locate index.json.")
    p_fetch.add_argument("--expand", "-e", type=int, default=0,
                         help="Widen the range by N lines on each side.")
    _add_common(p_fetch)

    # grep
    p_grep = sub.add_parser("grep", help="Grep raw sources referenced by an index.")
    p_grep.add_argument("pattern")
    p_grep.add_argument("--index", "-i", help="Path to index.json.")
    p_grep.add_argument("--out", "-o", help="Output dir to locate index.json.")
    p_grep.add_argument("-C", "--context", type=int, default=0, help="Context lines.")
    p_grep.add_argument("--max", type=int, default=200, help="Max matches.")
    p_grep.add_argument("--case-sensitive", action="store_true")
    _add_common(p_grep)

    # optimize
    p_opt = sub.add_parser("optimize", help="Compress a prompt (stdin or --text).")
    p_opt.add_argument("--text", "-t")
    _add_common(p_opt)

    # expand
    p_exp = sub.add_parser("expand", help="Expand terse text (stdin or --text).")
    p_exp.add_argument("--text", "-t")
    p_exp.add_argument("--style", choices=["docs", "readme", "prose"], default="docs")
    _add_common(p_exp)

    # logs
    p_logs = sub.add_parser("logs", help="Show / tail the cproxy log file.")
    p_logs.add_argument("-f", "--follow", action="store_true", help="Follow (tail -f).")
    p_logs.add_argument("-n", "--lines", type=int, default=40,
                        help="Show the last N lines first (default 40).")
    p_logs.add_argument("--log-file", dest="log_file", help="Override the log file path.")
    p_logs.add_argument("--path", action="store_true", help="Just print the log file path.")

    # status / init
    p_status = sub.add_parser("status", help="Show SLM/config status.")
    _add_common(p_status)
    sub.add_parser("init", help="Write a default config to ~/.cproxy/config.yaml.")

    return parser


def _cfg_overrides(args: argparse.Namespace) -> dict:
    return {
        "model": getattr(args, "model", None),
        "ollama_host": getattr(args, "ollama_host", None),
        "log_file": getattr(args, "log_file", None),
    }


def _cmd_distill(args: argparse.Namespace) -> int:
    config = load_config(_cfg_overrides(args))
    _init_logging(args, config)
    out_dir = Path(args.out or config.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    slm = SLM(config)
    if not slm.available():
        eprint(f"[cproxy] Ollama not reachable at {config.ollama_host}; "
               f"producing heuristic digest (no SLM).")

    if args.kind == "logs":
        from .distill.logs import distill_logs
        digest, index = distill_logs(Path(args.path), config, slm, args.query)
    else:
        from .distill.code import distill_code
        digest, index = distill_code(Path(args.path), config, slm, args.query)

    digest_path = out_dir / "digest.md"
    index_path = out_dir / "index.json"
    digest_path.write_text(digest, encoding="utf-8")
    index.save(index_path)

    eprint(f"[cproxy] digest -> {digest_path}")
    eprint(f"[cproxy] index  -> {index_path}  ({len(index.chunks)} chunks)")
    print(digest)
    return 0


def _resolve_index(args: argparse.Namespace) -> Path:
    if getattr(args, "index", None):
        return Path(args.index)
    config = load_config()
    out_dir = getattr(args, "out", None) or config.output_dir
    return _default_index(out_dir)


def _cmd_fetch(args: argparse.Namespace) -> int:
    from .distill.fetch import fetch_chunk
    config = load_config(_cfg_overrides(args))
    _init_logging(args, config)
    index_path = _resolve_index(args)
    if not index_path.exists():
        eprint(f"[cproxy] index not found: {index_path}. Run 'cproxy distill' first.")
        return 2
    try:
        print(fetch_chunk(index_path, args.chunk_id, config, expand=args.expand))
    except KeyError as exc:
        eprint(f"[cproxy] {exc}")
        return 2
    return 0


def _cmd_grep(args: argparse.Namespace) -> int:
    from .distill.fetch import grep_index
    config = load_config(_cfg_overrides(args))
    _init_logging(args, config)
    index_path = _resolve_index(args)
    if not index_path.exists():
        eprint(f"[cproxy] index not found: {index_path}. Run 'cproxy distill' first.")
        return 2
    print(grep_index(
        index_path, args.pattern, config,
        ignore_case=not args.case_sensitive,
        max_matches=args.max,
        context=args.context,
    ))
    return 0


def _cmd_optimize(args: argparse.Namespace) -> int:
    from .optimize import optimize_prompt
    config = load_config(_cfg_overrides(args))
    _init_logging(args, config)
    slm = SLM(config)
    text = args.text if args.text is not None else read_stdin()
    if not text.strip():
        eprint("[cproxy] no input (pass --text or pipe via stdin).")
        return 2
    print(optimize_prompt(text, config, slm))
    return 0


def _cmd_expand(args: argparse.Namespace) -> int:
    from .optimize import expand_output
    config = load_config(_cfg_overrides(args))
    _init_logging(args, config)
    slm = SLM(config)
    text = args.text if args.text is not None else read_stdin()
    if not text.strip():
        eprint("[cproxy] no input (pass --text or pipe via stdin).")
        return 2
    print(expand_output(text, config, slm, style=args.style))
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    config = load_config(_cfg_overrides(args))
    _init_logging(args, config)
    slm = SLM(config)
    st = slm.status()
    print(f"cproxy {__version__}")
    print(f"  ollama host   : {st['host']}")
    print(f"  model         : {st['model']}")
    print(f"  ollama up     : {st['available']}")
    print(f"  model present : {st['model_present']}")
    print(f"  verbose_expand: {config.verbose_expand}")
    print(f"  prompt_optimize: {config.prompt_optimize}")
    print(f"  output_dir    : {config.output_dir}")
    print(f"  log_file      : {resolve_log_file(config)}")
    if not st["available"]:
        print("  hint: start Ollama with 'ollama serve'.")
    elif not st["model_present"]:
        print(f"  hint: pull the model with 'ollama pull {st['model']}'.")
    print("  watch live    : cproxy logs -f")
    return 0


def _cmd_logs(args: argparse.Namespace) -> int:
    import time
    from collections import deque

    config = load_config()
    log_file = resolve_log_file(config, getattr(args, "log_file", None))
    if args.path:
        print(log_file)
        return 0
    if not log_file.exists():
        eprint(f"[cproxy] no log file yet at {log_file}. Run a cproxy command first.")
        return 0
    with log_file.open("r", encoding="utf-8", errors="replace") as fh:
        for line in deque(fh, maxlen=max(0, args.lines)):
            sys.stdout.write(line)
        sys.stdout.flush()
        if not args.follow:
            return 0
        fh.seek(0, 2)  # to EOF for follow mode
        try:
            while True:
                line = fh.readline()
                if line:
                    sys.stdout.write(line)
                    sys.stdout.flush()
                else:
                    time.sleep(0.4)
        except KeyboardInterrupt:
            eprint("\n[cproxy] stopped following log.")
    return 0


def _cmd_init(args: argparse.Namespace) -> int:
    path = write_default_config()
    print(f"[cproxy] wrote default config to {path}"
          if path == GLOBAL_CONFIG_PATH else f"[cproxy] config at {path}")
    return 0


_DISPATCH = {
    "distill": _cmd_distill,
    "fetch": _cmd_fetch,
    "grep": _cmd_grep,
    "optimize": _cmd_optimize,
    "expand": _cmd_expand,
    "logs": _cmd_logs,
    "status": _cmd_status,
    "init": _cmd_init,
}


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    handler = _DISPATCH.get(args.command)
    if handler is None:
        parser.print_help()
        return 1
    try:
        return handler(args)
    except FileNotFoundError as exc:
        eprint(f"[cproxy] {exc}")
        return 2
    except KeyboardInterrupt:
        eprint("\n[cproxy] interrupted.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
