#!/usr/bin/env bash
# Build the read-aloud Lambda deployment zip.
# Pulls Linux (manylinux2014_x86_64, cp312) wheels so pure-Python + binary deps
# run on AWS Lambda python3.12 / x86_64. Run from this directory.
# Installs ONLY from requirements.lock (exact versions + sha256, direct and transitive).
set -euo pipefail
cd "$(dirname "$0")"

rm -rf pkg function.zip
mkdir pkg
python3 -m pip install --quiet --target pkg \
  --platform manylinux2014_x86_64 --implementation cp --python-version 3.12 --only-binary=:all: \
  --require-hashes -r requirements.lock
cp lambda_function.py index.html sw.js manifest.webmanifest pkg/
mkdir -p pkg/icons && cp icons/*.png pkg/icons/
( cd pkg && zip -qr ../function.zip . )
echo "built $(pwd)/function.zip"

# Deploy:
#   aws lambda update-function-code --function-name read-aloud-api --zip-file fileb://function.zip
