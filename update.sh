#!/usr/bin/env bash
set -euo pipefail

cd /opt/max-tg-bridge

INSTALLED=$(docker exec max-tg-bridge python -c "import importlib.metadata; print(importlib.metadata.version('maxapi-python'))" 2>/dev/null || echo "none")
LATEST=$(python3 -c "import urllib.request, json; print(json.load(urllib.request.urlopen('https://pypi.org/pypi/maxapi-python/json', timeout=10))['info']['version'])" 2>/dev/null || echo "")

if [ -z "$LATEST" ]; then
  echo "$(date -Iseconds) Failed to check PyPI for maxapi-python"
  exit 0
fi

if [ "$INSTALLED" = "$LATEST" ]; then
  echo "$(date -Iseconds) maxapi-python is up to date ($INSTALLED)"
  exit 0
fi

echo "$(date -Iseconds) Updating maxapi-python: $INSTALLED -> $LATEST"
docker compose build --pull --no-cache
docker compose up -d
echo "$(date -Iseconds) Update complete"
