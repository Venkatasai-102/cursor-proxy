"""Optional prompt compression and output verbosity expansion.

- ``optimize_prompt``: compress a verbose prompt into a terse, information-dense
  form ("caveman" style) to shave input tokens. Off by default (low ROI vs.
  context distillation) but useful when chaining many prompts.
- ``expand_output``: take a terse Cursor reply and expand it into readable prose
  or full documentation locally. This is the docs/README low-token workflow:
  ask Cursor for a compact draft, expand it on-device for free.

Both degrade gracefully to a heuristic when the SLM is unavailable.
"""

from __future__ import annotations

import re

from .config import Config
from .logging_setup import get_logger
from .slm import SLM
from .utils import estimate_tokens

log = get_logger("optimize")

_CAVEMAN_SYSTEM = (
    "You compress prompts. Rewrite the user's text into the fewest words that "
    "preserve ALL technical intent, constraints, file names, identifiers and "
    "requirements. Drop pleasantries, filler and redundancy. Use terse, "
    "telegraphic phrasing. Keep code, paths and names verbatim. Output only the "
    "compressed prompt."
)

_EXPAND_SYSTEM = (
    "You expand terse notes into clear, well-structured prose. Preserve all "
    "facts; do not invent details. Use headings and lists where helpful. Aim "
    "for documentation-quality clarity."
)

_FILLER = re.compile(
    r"\b(please|kindly|could you|would you|i want you to|i would like|"
    r"if possible|as you know|basically|just|really|very|actually|"
    r"in order to|make sure to|be sure to|feel free to)\b",
    re.I,
)


def _heuristic_compress(text: str) -> str:
    out = _FILLER.sub("", text)
    # Collapse punctuation/whitespace left behind by removed filler words.
    out = re.sub(r"\s*,\s*(?=,)", "", out)          # ", ," -> ","
    out = re.sub(r"(^|\n)\s*[,;]\s*", r"\1", out)    # leading punctuation
    out = re.sub(r"\s+([,.;:!?])", r"\1", out)       # space before punctuation
    out = re.sub(r"[ \t]+", " ", out)
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out.strip(" ,;\n\t")


def optimize_prompt(text: str, config: Config, slm: SLM) -> str:
    text = text.strip()
    if not text:
        return ""
    if not slm.available():
        return _heuristic_compress(text)
    result = slm.generate(text, system=_CAVEMAN_SYSTEM)
    compressed = result.text.strip() if result.used_model else ""
    if not compressed:
        return _heuristic_compress(text)
    # Guard against the model expanding instead of compressing.
    before = estimate_tokens(text, config.chars_per_token)
    after = estimate_tokens(compressed, config.chars_per_token)
    if after >= before:
        log.info("optimize: model output not smaller (%d>=%d tokens); using heuristic",
                 after, before)
        return _heuristic_compress(text)
    log.info("optimize: ~%d -> ~%d tokens (saved ~%d)", before, after, before - after)
    return compressed


def expand_output(text: str, config: Config, slm: SLM, style: str = "docs") -> str:
    text = text.strip()
    if not text:
        return ""
    if not slm.available():
        return text  # nothing local can do; return as-is
    style_hint = {
        "docs": "Expand into clear documentation with headings and examples.",
        "readme": "Expand into a README section: purpose, usage, and examples.",
        "prose": "Expand into readable explanatory prose.",
    }.get(style, "Expand into clear prose.")
    log.info("expand: style=%s input_chars=%d", style, len(text))
    prompt = f"{style_hint}\n\nTerse input:\n{text}"
    result = slm.generate(prompt, system=_EXPAND_SYSTEM)
    return result.text.strip() or text
