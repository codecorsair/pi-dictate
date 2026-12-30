#!/usr/bin/env bash
# Needs node, uv and a python3 with the websockets package.
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
out=${1:?usage: check.sh OUTPUT_DIRECTORY}
mkdir -p -- "$out"
npm install --no-save --no-package-lock --ignore-scripts --no-audit --no-fund --registry=https://registry.npmjs.org/ \
  typescript@7.0.2 @types/node@22 @earendil-works/pi-coding-agent@0.84.2
npx tsc -p tsconfig.json
node --test --experimental-strip-types index.test.ts
PYTHONPATH=services/dictate/src python3 -m unittest discover -s services/dictate/tests -p 'test_*.py'
npm pack --ignore-scripts --pack-destination "$out"
