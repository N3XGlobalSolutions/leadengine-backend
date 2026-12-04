#!/bin/bash
# Lambda Package Creation Script
#
# - Installs only the packages the app needs at runtime on Lambda (see EXCLUDE / NO_EXTRAS below).
# - Uses the exact versions from uv.lock, so every deploy ships the versions tested locally
#   instead of whatever is newest on PyPI that day.
# - Reuses the installed dependencies between deploys: when pyproject.toml/uv.lock have not
#   changed, nothing is downloaded at all. Downloads are also cached, so after a timeout the
#   next run continues where it stopped.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

LAMBDA_IMAGE="public.ecr.aws/lambda/python:3.12"
BUILD_CACHE="$SCRIPT_DIR/.lambda-build"      # kept between deploys (git-ignored)
PIP_CACHE="$BUILD_CACHE/pip-cache"

echo "🚀 Creating Lambda Deployment Package"
echo "====================================="

echo "🧹 Cleaning previous build..."
rm -rf "$SCRIPT_DIR/lambda_package"
rm -f "$SCRIPT_DIR/qbot-lambda.zip"
mkdir -p "$SCRIPT_DIR/lambda_package" "$PIP_CACHE"

# ---------- 1. Which packages Lambda needs ----------
echo "📋 Selecting runtime packages from pyproject.toml..."
python3.12 - > "$BUILD_CACHE/requirements.txt" <<'PY'
import re
import tomllib

with open("pyproject.toml", "rb") as f:
    deps = tomllib.load(f)["project"]["dependencies"]

# Not installed on Lambda:
EXCLUDE = {
    "google-generativeai", "motor", "pymongo",   # never imported by the app
    "boto3-stubs", "botocore-stubs",             # type hints only
    "boto3",                                     # already built into the Lambda Python runtime
    "bcrypt",                                    # passwords use argon2 only (app/utils/security.py)
    "beautifulsoup4",                            # never imported
    "langchain",                                 # only langchain-text-splitters and langgraph are used
}
# Installed without their extras:
#   fastapi[standard] -> fastapi: the extras are the dev server/CLI (uvicorn, fastapi-cli,
#   fastapi-cloud-cli, sentry-sdk, jinja2, rich, typer...). Lambda runs the app through Mangum.
#   passlib[bcrypt] -> passlib: bcrypt is not used.
NO_EXTRAS = {"fastapi", "passlib"}

for dep in deps:
    m = re.match(r"^\s*([A-Za-z0-9_.\-]+)\s*(\[[^\]]*\])?\s*(.*)$", dep)
    name, extras, spec = m.group(1), m.group(2) or "", m.group(3)
    key = re.sub(r"[-_.]+", "-", name).lower()
    if key in EXCLUDE:
        continue
    if key in NO_EXTRAS:
        extras = ""
    print(f"{name}{extras}{spec}")
PY
echo "   $(wc -l < "$BUILD_CACHE/requirements.txt" | tr -d ' ') packages (plus their dependencies)"

# ---------- 2. Exact versions from uv.lock ----------
uv export --frozen --no-hashes --no-dev --no-emit-project --format requirements-txt \
  --output-file "$BUILD_CACHE/constraints.txt" >/dev/null

# ---------- 3. Install (or reuse) dependencies ----------
DEPS_HASH=$( (cat "$BUILD_CACHE/requirements.txt" "$BUILD_CACHE/constraints.txt"; echo "$LAMBDA_IMAGE") | shasum -a 256 | cut -c1-16)
DEPS_DIR="$BUILD_CACHE/deps-$DEPS_HASH"

if [ -f "$DEPS_DIR/.complete" ]; then
  echo "♻️  Dependencies unchanged since the last build, reusing them (no downloads)"
else
  # Drop dependency sets from older builds; keep the download cache.
  find "$BUILD_CACHE" -mindepth 1 -maxdepth 1 -type d -name 'deps-*' -exec rm -rf {} +
  mkdir -p "$DEPS_DIR"

  echo "🐳 Installing dependencies inside the Lambda x86_64 container..."
  docker run --rm \
    --platform linux/amd64 \
    --entrypoint /bin/sh \
    -v "$DEPS_DIR":/var/task \
    -v "$PIP_CACHE":/root/.cache/pip \
    -v "$BUILD_CACHE/requirements.txt":/tmp/requirements.txt:ro \
    -v "$BUILD_CACHE/constraints.txt":/tmp/constraints.txt:ro \
    "$LAMBDA_IMAGE" \
    -c "python -m pip install \
          --disable-pip-version-check \
          --timeout 60 --retries 10 \
          -r /tmp/requirements.txt \
          -c /tmp/constraints.txt \
          -t /var/task"

  # Bytecode and package test suites are not needed at runtime.
  find "$DEPS_DIR" -type d \( -name "__pycache__" -o -name "tests" \) -prune -exec rm -rf {} + 2>/dev/null || true
  find "$DEPS_DIR" -type f \( -name "*.pyc" -o -name "*.pyo" \) -delete
  touch "$DEPS_DIR/.complete"
fi

echo "🔍 Verifying pydantic_core binary..."
find "$DEPS_DIR" -name "_pydantic_core*.so" | grep -q . || { echo "❌ pydantic_core binary missing"; exit 1; }

# ---------- 4. Assemble the package ----------
cp -R "$DEPS_DIR"/. "$SCRIPT_DIR/lambda_package/"
rm -f "$SCRIPT_DIR/lambda_package/.complete"

echo "📋 Copying application code..."
cd "$SCRIPT_DIR/lambda_package"
cp -r ../app .
cp ../lambda_handler.py .
cp ../main.py .

echo "🗑️  Removing unnecessary files..."
find . -type d -name "__pycache__" -prune -exec rm -rf {} + 2>/dev/null || true
find . -type f \( -name "*.pyc" -o -name "*.pyo" \) -delete

echo "📦 Creating ZIP file..."
zip -r -q ../qbot-lambda.zip .
cd "$SCRIPT_DIR"

SIZE=$(du -h qbot-lambda.zip | cut -f1)
echo ""
echo "✅ Package created: $SCRIPT_DIR/qbot-lambda.zip ($SIZE)"
