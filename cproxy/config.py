"""Configuration loading and defaults for cproxy.

Configuration is layered, later sources overriding earlier ones:

1. Built-in defaults (below).
2. ``~/.cproxy/config.yaml`` (global user config).
3. ``./.cproxy.yaml`` in the current working directory (project override).
4. Environment variables prefixed with ``CPROXY_`` (e.g. ``CPROXY_MODEL``).
"""

from __future__ import annotations

import copy
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict

try:
    import yaml
except ImportError:  # pragma: no cover - dependency is declared in pyproject
    yaml = None  # type: ignore


DEFAULT_CONFIG: Dict[str, Any] = {
    # Ollama / SLM runtime settings.
    "model": "llama3.2:3b",
    "ollama_host": "http://127.0.0.1:11434",
    "request_timeout": 120,
    "temperature": 0.1,
    # Token / size budgets. These are approximate; ~4 chars per token.
    "chars_per_token": 4,
    "digest_token_budget": 4000,       # target size of the final digest
    "map_chunk_tokens": 1500,          # size of each chunk fed to the SLM
    "max_raw_slice_lines": 400,        # cap for a single drill-down fetch
    # Feature toggles.
    "verbose_expand": False,           # expand terse Cursor output on demand
    "prompt_optimize": False,          # caveman-compress prompts (low ROI)
    # Distillation behaviour.
    "log_dedup": True,                 # collapse repeated log lines
    "log_context_lines": 3,            # lines of context kept around anomalies
    "output_dir": ".cproxy_out",       # where digest.md + index.json are written
    # Graceful degradation: if Ollama is unreachable, fall back to a
    # heuristic (non-LLM) extractive summary instead of erroring out.
    "offline_fallback": True,
    # Logging. Everything cproxy does is appended here so you can `tail -f` it
    # (or run `cproxy logs -f`). Kept in the project dir (next to the digests)
    # so it's easy to find; override with `log_file` or --log-file for a global
    # location. ``log_level`` controls file verbosity.
    "log_file": ".cproxy_out/cproxy.log",
    "log_level": "INFO",
}


GLOBAL_CONFIG_PATH = Path.home() / ".cproxy" / "config.yaml"
PROJECT_CONFIG_NAME = ".cproxy.yaml"

# Keys whose values should be coerced to int / float / bool when read from env.
_INT_KEYS = {
    "request_timeout",
    "chars_per_token",
    "digest_token_budget",
    "map_chunk_tokens",
    "max_raw_slice_lines",
    "log_context_lines",
}
_FLOAT_KEYS = {"temperature"}
_BOOL_KEYS = {
    "verbose_expand",
    "prompt_optimize",
    "log_dedup",
    "offline_fallback",
}


def _coerce(key: str, value: Any) -> Any:
    if value is None:
        return None
    if key in _BOOL_KEYS:
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in {"1", "true", "yes", "on"}
    if key in _INT_KEYS:
        return int(value)
    if key in _FLOAT_KEYS:
        return float(value)
    return value


def _load_yaml(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    if yaml is None:
        raise RuntimeError(
            "PyYAML is required to read config files. Install with 'pip install pyyaml'."
        )
    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    if not isinstance(data, dict):
        raise ValueError(f"Config file {path} must contain a YAML mapping.")
    return data


def _load_env() -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for key in DEFAULT_CONFIG:
        env_key = "CPROXY_" + key.upper()
        if env_key in os.environ:
            out[key] = os.environ[env_key]
    return out


@dataclass
class Config:
    """Resolved configuration object with convenience accessors."""

    values: Dict[str, Any] = field(default_factory=lambda: copy.deepcopy(DEFAULT_CONFIG))

    def __getattr__(self, item: str) -> Any:
        # Only called when normal attribute lookup fails.
        values = object.__getattribute__(self, "values")
        if item in values:
            return values[item]
        raise AttributeError(item)

    def get(self, key: str, default: Any = None) -> Any:
        return self.values.get(key, default)

    def tokens_to_chars(self, tokens: int) -> int:
        return int(tokens) * int(self.values["chars_per_token"])

    def as_dict(self) -> Dict[str, Any]:
        return copy.deepcopy(self.values)


def load_config(overrides: Dict[str, Any] | None = None) -> Config:
    """Load configuration from all layers and return a :class:`Config`."""

    merged: Dict[str, Any] = copy.deepcopy(DEFAULT_CONFIG)

    for source in (_load_yaml(GLOBAL_CONFIG_PATH), _load_yaml(Path.cwd() / PROJECT_CONFIG_NAME)):
        for key, value in source.items():
            if key in merged:
                merged[key] = _coerce(key, value)

    for key, value in _load_env().items():
        merged[key] = _coerce(key, value)

    if overrides:
        for key, value in overrides.items():
            if value is None:
                continue
            if key in merged:
                merged[key] = _coerce(key, value)
            else:
                merged[key] = value

    return Config(values=merged)


def write_default_config(path: Path = GLOBAL_CONFIG_PATH) -> Path:
    """Write a commented default config file if one does not exist yet."""

    if yaml is None:
        raise RuntimeError("PyYAML is required to write config files.")
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        return path
    with path.open("w", encoding="utf-8") as fh:
        fh.write("# cproxy configuration. See cproxy.config.DEFAULT_CONFIG for docs.\n")
        yaml.safe_dump(DEFAULT_CONFIG, fh, sort_keys=False, default_flow_style=False)
    return path
