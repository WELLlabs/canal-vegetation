#!/bin/bash
# CodeDeploy AfterInstall: .env from this revision's deploy.env, models from S3,
# and BUILD the frontend/backend images from the bundled source
# (the active color keeps serving while it builds).
source "$(dirname "$0")/common.sh"

[ -f "$APP_DIR/deploy.env" ] || { log "deploy.env missing from the bundle (build stage)"; exit 1; }
install -m 600 "$APP_DIR/deploy.env" "$APP_DIR/.env"
load_env
log "Deploying commit $IMAGE_TAG"
log "Batch job definition $BATCH_JOB_DEFINITION"

# Backend secrets: Secrets Manager <app>-backend-env (JSON {"KEY":"value"}, set by hand) ->
# $APP_DIR/secrets.env (KEY=value, mode 600), read by docker-compose.yml. Outside backend/,
# so it is never copied into an image. "{}" (no secrets yet) gives an empty file.
: "${BACKEND_ENV_SECRET:?missing in deploy.env}"
log "Backend secrets from Secrets Manager: $BACKEND_ENV_SECRET"
(
  umask 077
  aws secretsmanager get-secret-value --secret-id "$BACKEND_ENV_SECRET" --region "$AWS_REGION" \
      --query SecretString --output text \
    | jq -r 'if type != "object" then error("the secret value must be a JSON object") else . end
             | to_entries[]
             | if (.value | tostring | test("\n")) then error("multi-line value for \(.key)") else . end
             | "\(.key)=\(.value | tostring)"' \
    > "$APP_DIR/secrets.env.tmp"
  mv "$APP_DIR/secrets.env.tmp" "$APP_DIR/secrets.env"
)
log "secrets.env: $(wc -l < "$APP_DIR/secrets.env") key(s)"

# Approved model files (not in git). The GPU worker downloads them itself; the copy here
# lets /api/model report what is installed.
log "Sync models from s3://$DATA_BUCKET/models/"
aws s3 sync "s3://$DATA_BUCKET/models/" "$APP_DIR/backend/models/" --delete --only-show-errors --region "$AWS_REGION"
if [ -z "$(ls -A "$APP_DIR/backend/models")" ]; then
  log "WARNING: no model files in s3://$DATA_BUCKET/models/ (canal-line refinement will be skipped)"
fi

log "Building frontend + backend images (tag $IMAGE_TAG)"
compose_color "$(next_color)" build --pull # same images for either color
log "Build done"
