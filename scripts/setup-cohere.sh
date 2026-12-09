#!/usr/bin/env bash
# Prepare the local ASR runtime without changing the installed app or microphone.
set -euo pipefail

if [[ ${1:-} == --help || $# -gt 1 ]]; then
    echo 'Usage: scripts/setup-cohere.sh [runtime-directory]'
    echo 'Default: $ATTICUS_COHERE_DIR or ~/.config/atticus/cohere'
    echo 'Installs an isolated Python 3.12 runtime, downloads one pinned public model,'
    echo 'and verifies a warmed JSONL worker using EOF (no microphone or playback).'
    exit 0
fi

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
repo_dir=$(cd -- "$script_dir/.." && pwd)
runtime_dir=${1:-${ATTICUS_COHERE_DIR:-$HOME/.config/atticus/cohere}}
if command -v uv >/dev/null 2>&1; then
    uv_bin=$(command -v uv)
elif [[ -x "$HOME/.local/bin/uv" ]]; then
    uv_bin="$HOME/.local/bin/uv"
else
    echo 'uv is required to create an isolated Python 3.12 runtime.' >&2
    exit 1
fi

umask 077
mkdir -p -- "$runtime_dir"
if [[ ! -x "$runtime_dir/.venv/bin/python" ]]; then
    "$uv_bin" venv --python 3.12 "$runtime_dir/.venv"
fi
python_bin="$runtime_dir/.venv/bin/python"
"$python_bin" -c 'import sys; assert sys.version_info[:2] == (3,12), "Existing runtime must use Python 3.12"'
"$uv_bin" pip install --python "$python_bin" --requirement "$script_dir/cohere-requirements.txt"

# Setup performs the download once; normal worker startup is entirely offline.
HF_HUB_DISABLE_TELEMETRY=1 HF_HUB_DISABLE_PROGRESS_BARS=1 "$python_bin" - "$runtime_dir" <<'PY'
import json
import os
from pathlib import Path
import sys
from huggingface_hub import snapshot_download

runtime_dir = Path(sys.argv[1]).expanduser().resolve()
model_id = "mlx-community/cohere-transcribe-2.0-nano-8bit"
revision = "a672c2ff33b580749bd81473b4526a1a0b021e9f"
model_path = snapshot_download(repo_id=model_id, revision=revision)
metadata = {"model":model_id, "revision":revision, "modelPath":str(Path(model_path).resolve()), "sampleRate":16000}
temporary = runtime_dir / ".runtime.json.tmp"
try:
    with temporary.open("w", encoding="utf-8") as output:
        json.dump(metadata, output, ensure_ascii=False, indent=2)
        output.write("\n")
    os.chmod(temporary, 0o600)
    os.replace(temporary, runtime_dir / "runtime.json")
finally:
    temporary.unlink(missing_ok=True)
print("Pinned Cohere model ready:", model_path)
PY

"$python_bin" "$repo_dir/assistant/cohere_worker.py" --runtime-dir "$runtime_dir" < /dev/null
printf 'Cohere runtime ready: %s\n' "$runtime_dir"
