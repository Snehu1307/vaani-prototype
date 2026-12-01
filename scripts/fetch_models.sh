#!/usr/bin/env bash
# Download the models VAANI uses into models/ and verify them by SHA-256.
#   bash scripts/fetch_models.sh          # 1.5B planner + router (~1.1 GB)
#   bash scripts/fetch_models.sh --all    # also the 0.5B model used in the comparison (~0.5 GB more)
set -euo pipefail
cd "$(dirname "$0")/.."
HF=https://huggingface.co

files=(
  "models/qwen2.5-1.5b-instruct-q4_k_m.gguf|$HF/Qwen/Qwen2.5-1.5B-Instruct-GGUF/resolve/main/qwen2.5-1.5b-instruct-q4_k_m.gguf|6a1a2eb6d15622bf3c96857206351ba97e1af16c30d7a74ee38970e434e9407e"
  "models/minilm/model_qint8_arm64.onnx|$HF/sentence-transformers/all-MiniLM-L6-v2/resolve/main/onnx/model_qint8_arm64.onnx|4278337fd0ff3c68bfb6291042cad8ab363e1d9fbc43dcb499fe91c871902474"
  "models/minilm/tokenizer.json|$HF/sentence-transformers/all-MiniLM-L6-v2/resolve/main/tokenizer.json|be50c3628f2bf5bb5e3a7f17b1f74611b2561a3a27eeab05e5aa30f411572037"
)
if [ "${1:-}" = "--all" ]; then
  files+=("models/qwen2.5-0.5b-instruct-q4_k_m.gguf|$HF/Qwen/Qwen2.5-0.5B-Instruct-GGUF/resolve/main/qwen2.5-0.5b-instruct-q4_k_m.gguf|74a4da8c9fdbcd15bd1f6d01d621410d31c6fc00986f5eb687824e7b93d7a9db")
fi

sha() { if command -v sha256sum >/dev/null; then sha256sum "$1"; else shasum -a 256 "$1"; fi | cut -d' ' -f1; }

for f in "${files[@]}"; do
  IFS='|' read -r path url want <<<"$f"
  mkdir -p "$(dirname "$path")"
  if [ -f "$path" ] && [ "$(sha "$path")" = "$want" ]; then
    echo "ok       $path"; continue
  fi
  echo "fetch    $path"
  curl -fL --retry 3 -o "$path.part" "$url"
  got=$(sha "$path.part")
  if [ "$got" != "$want" ]; then
    echo "checksum mismatch for $path: $got" >&2; rm -f "$path.part"; exit 1
  fi
  mv "$path.part" "$path"; echo "ok       $path"
done
