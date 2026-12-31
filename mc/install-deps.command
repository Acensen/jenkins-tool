#!/bin/bash
cd "$(dirname "$0")"
echo "=== Installing MC automation dependency (playwright-core) ==="
if ! command -v node >/dev/null 2>&1; then
  echo "[ERROR] Node.js not found. Install it first: brew install node"
  read -r -p "Press Enter to close..."
  exit 1
fi
npm install --no-audit --no-fund
if [ $? -ne 0 ]; then
  echo "[ERROR] npm install failed. Check network / npm registry, or ask admin for node_modules.zip"
  echo "        and extract it into this mc/node_modules folder."
  read -r -p "Press Enter to close..."
  exit 1
fi
echo "[OK] playwright-core installed. Click the refresh button on the tool page to retry."
read -r -p "Press Enter to close..."
