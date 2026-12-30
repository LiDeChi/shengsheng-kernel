"""Frozen resource specification, independent of evaluation and display."""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = json.loads((ROOT / "metrics/spec.json").read_text())
