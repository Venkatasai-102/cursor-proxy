"""cproxy: local context optimizer for Cursor.

Distills GB-scale log bundles and large codebases into compact,
reference-indexed digests using a small on-device model (via Ollama),
so Cursor's agent ingests fewer tokens while retaining the ability to
drill down into raw sources on demand.
"""

__version__ = "0.1.0"
