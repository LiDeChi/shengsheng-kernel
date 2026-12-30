"""Token accounting for every model. The execution path loads no concrete backend."""
from metrics import SPEC
from bridges.echo import EchoModel
from bridges.inference import count_prompt, legacy_exports

INPUT_LIMIT = SPEC["metrics"]["runtime.dry_wake_pct"]["turn_token_cap"]
BODY_TOOL_NAME = "body_write_or_evolve"


__getattr__ = legacy_exports("bridges.openai_model", "OpenAICompatModel")
