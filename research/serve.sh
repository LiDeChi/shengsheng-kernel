#!/bin/sh
# Linux CPU reference runner. The same --alias is used by all four adapters.
set -eu
d=${1:?provide the prepared working directory}
exec "$d/llama/llama-server" -m "$d/qwen.gguf" --alias qwen3-0.6b-q4km \
    --host 127.0.0.1 --port "${2:-18090}" -c 8192 -np 2 -t 1 -tb 2 --poll 0 --poll-batch 0 \
    -ngl 0 --jinja --reasoning off --chat-template-kwargs '{"enable_thinking":false}' --no-context-shift
