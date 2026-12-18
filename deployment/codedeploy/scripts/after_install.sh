#!/bin/bash
# CodeDeploy AfterInstall: batch.env from this revision's deploy.env, models from S3,
# and BUILD the frontend/backend images from the bundled source
# (the active color keeps serving while it builds).
source "$(dirname "$0")/common.sh"

[ -f "$APP_DIR/deploy.env" ] || { log "deploy.env missing from the bundle (build stage)"; exit 1; }
install -m 600 "$APP_DIR/deploy.env" "$SHARED_DIR/batch.env"
load_env
log "Deploying commit $IMAGE_TAG"
log "Batch job definition $BATCH_JOB_DEFINITION"

# Backend secrets: Secrets Manager <app>-backend-env (JSON {"KEY":"value"}, set by hand) ->
# $SHARED_DIR/backend.env (KEY=value, mode 600), read by docker-compose.yml. Outside backend/,
# so it is never copied into an image. "{}" (no secrets yet) gives an empty file.
: "${BACKEND_ENV_SECRET:?missing in deploy.env}"
log "Backend secrets from Secrets Manager: $BACKEND_ENV_SECRET"
(
  umask 077
  secret_to_env "$BACKEND_ENV_SECRET" > "$SHARED_DIR/backend.env.tmp"
  mv "$SHARED_DIR/backend.env.tmp" "$SHARED_DIR/backend.env"
)
log "backend.env: $(wc -l < "$SHARED_DIR/backend.env") key(s)"

# Batch values: Secrets Manager <app>-batch-env (filled by Terraform) is appended to batch.env;
# a key in both wins from the secret. IMAGE_TAG stays from this deploy.
if [ -n "${BATCH_ENV_SECRET:-}" ]; then
  log "Batch values from Secrets Manager: $BATCH_ENV_SECRET"
  secret_to_env "$BATCH_ENV_SECRET" >> "$SHARED_DIR/batch.env"
  load_env
else
  log "WARNING: BATCH_ENV_SECRET not in deploy.env (pipeline not updated yet): batch.env comes from deploy.env only"
fi
log "batch.env: $(wc -l < "$SHARED_DIR/batch.env") line(s)"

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
