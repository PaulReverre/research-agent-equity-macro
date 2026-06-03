#!/bin/bash
# Patches deploy.sh to add --no-cpu-throttling and --min-instances 1
# Run once: bash patch_deploy.sh
set -e
DEPLOY="$(dirname "$0")/deploy.sh"
if grep -q "no-cpu-throttling" "$DEPLOY"; then
  echo "deploy.sh already patched."
  exit 0
fi
sed -i '' 's/--max-instances 5 \\/--max-instances 5 \\\n  --min-instances 1 \\\n  --no-cpu-throttling \\/' "$DEPLOY"
echo "deploy.sh patched — --no-cpu-throttling and --min-instances 1 added."
