#!/bin/bash
# CodeDeploy BeforeInstall: host prerequisites. The running stack is left untouched,
# so the site stays up until ApplicationStart swaps the containers.
set -euo pipefail

for cmd in docker aws jq; do
  command -v "$cmd" >/dev/null || { echo "$cmd missing: check EC2 user-data (cloud-init-output.log)"; exit 1; }
done
docker compose version >/dev/null

mkdir -p /opt/canal-vegetation/backend/models
chmod 750 /opt/canal-vegetation
