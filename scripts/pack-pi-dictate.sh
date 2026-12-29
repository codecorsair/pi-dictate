#!/usr/bin/env bash
# Assemble the public release without copying the source checkout into it.
set -euo pipefail
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
out=${1:?usage: pack-pi-dictate.sh OUTPUT_DIRECTORY}
mkdir -p -- "$out"
out=$(cd -- "$out" && pwd)
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
mkdir -p "$work/stage" "$work/client"
(cd "$root/extensions/dictate" && bun pm pack --ignore-scripts --destination "$work/client")
tar -xzf "$work"/client/jbcode-pi-dictate-*.tgz --strip-components=1 -C "$work/stage"
cd -- "$root"
install -Dm644 docs/dictate/protocol.md "$work/stage/docs/protocol.md"
for file in services/dictate/{.python-version,coding-terms.txt,pyproject.toml,uv.lock} systemd/user/pi-dictate.{socket,service}; do
  install -Dm644 "$file" "$work/stage/$file"
done
install -Dm755 services/dictate/install.sh "$work/stage/services/dictate/install.sh"
while IFS= read -r -d '' file; do
  install -Dm644 "$file" "$work/stage/$file"
done < <(git ls-files -z -- 'services/dictate/src/pi_dictate_service/*.py' ':!services/dictate/src/pi_dictate_service/live_smoke.py')
(cd "$work/stage" && npm pack --ignore-scripts --pack-destination "$out")
