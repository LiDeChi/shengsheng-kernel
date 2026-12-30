"""Reconstruct the recorded input without the CLI or a signed-in account."""
from bridges.inference import codex_prompt, legacy_exports

__getattr__ = legacy_exports("bridges.codex")
