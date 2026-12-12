#!/usr/bin/env bash
# Deploy a pre-built image on the server. Run by the CD workflow over SSH from
# the project directory, after it has checked out the matching commit:
#
#   ./scripts/deploy.sh ghcr.io/<owner>/<repo>:<sha>
#
# If a registry token is piped on stdin (with GHCR_USER set), it is used for
# this pull only, through a throwaway Docker config: ~/.docker/config.json and
# any other project on the machine are left alone.
#
# After the token line, stdin may carry NAME=VALUE lines for the few settings
# the CD workflow manages (secrets kept in GitHub instead of being typed on the
# server). They are written to .env before the bot starts. Only the names in
# MANAGED_SETTINGS are accepted, and values are never printed.
#
# Steps: pull → remember the image in .env (RECOVERY_IMAGE) → `docker compose
# up` (migrations run first, then the bot) → wait until the bot is healthy.
# If it doesn't get healthy, the previous image is started again. Database
# migrations are NOT rolled back: they are written to be backwards-compatible
# (additive), so the previous version keeps working on the newer schema.
#
# Works with both docker-compose.yml and docker-compose.shared.yml (whichever
# COMPOSE_FILE in .env selects). Touches nothing outside this directory except
# old images of this project.
set -euo pipefail

IMAGE=${1:?usage: deploy.sh <image>}
HEALTH_TIMEOUT=${HEALTH_TIMEOUT:-300}

log() { echo "$(date -u +%H:%M:%S) $*"; }
fail() { log "ERROR: $*"; exit 1; }

[ -f .env ] || fail ".env not found in $(pwd) — is this the project directory?"
[ -f docker-compose.yml ] || fail "docker-compose.yml not found in $(pwd)"

# --- registry login (optional, isolated) ------------------------------------------
TOKEN=""
SETTINGS=()
if [ ! -t 0 ]; then
    IFS= read -r TOKEN || true
    # Read the rest now, so nothing later in the script can swallow it.
    while IFS= read -r line; do
        SETTINGS+=("$line")
    done
fi
if [ -n "$TOKEN" ]; then
    DOCKER_CONFIG=$(mktemp -d)
    export DOCKER_CONFIG
    trap 'rm -rf "$DOCKER_CONFIG"' EXIT
    printf '%s' "$TOKEN" | docker login "${IMAGE%%/*}" -u "${GHCR_USER:-deploy}" --password-stdin >/dev/null \
        || fail "registry login failed"
fi

# --- helpers ----------------------------------------------------------------------
current_image() {
    grep -E '^RECOVERY_IMAGE=' .env | tail -n1 | cut -d= -f2- || true
}

set_image() {
    if grep -qE '^RECOVERY_IMAGE=' .env; then
        sed -i "s|^RECOVERY_IMAGE=.*|RECOVERY_IMAGE=$1|" .env
    else
        printf '\n# Set by scripts/deploy.sh: the image the bot runs.\nRECOVERY_IMAGE=%s\n' "$1" >> .env
    fi
}

# Container state when it isn't running (exited, dead, restarting...), otherwise
# its health. A stopped container keeps its last health status, so the state
# has to be checked first.
bot_health() {
    local id
    id=$(docker compose ps -q bot 2>/dev/null || true)
    [ -n "$id" ] || { echo "missing"; return; }
    docker inspect -f '{{if ne .State.Status "running"}}{{.State.Status}}{{else if .State.Health}}{{.State.Health.Status}}{{else}}running{{end}}' "$id"
}

# Waits up to HEALTH_TIMEOUT seconds of wall-clock time. "unhealthy" is not
# final: on the small VM a cold start can outlast the healthcheck's retries,
# and Docker flips the container back to healthy on the first passing check.
# Only a container that has stopped ends the wait early.
wait_healthy() {
    local start=$SECONDS status
    while [ $((SECONDS - start)) -lt "$HEALTH_TIMEOUT" ]; do
        status=$(bot_health)
        case "$status" in
            healthy) return 0 ;;
            exited|dead) break ;;
        esac
        sleep 5
    done
    log "bot status after $((SECONDS - start))s: $(bot_health)"
    return 1
}

# --- settings managed by the CD workflow (optional) ---------------------------------
MANAGED_SETTINGS="RECOVERY_WATCH_DRIVE_FILE_ID RECOVERY_WATCH_CREDENTIALS_B64 RECOVERY_FOOD_DRIVE_FOLDER_ID"

# Replace or add one NAME=VALUE line in .env. Values are limited to base64 and
# id characters, so they can't break the file or the sed expression.
set_setting() {
    local name=$1 value=$2
    case "$value" in
        "" | *[!A-Za-z0-9+/=_-]*) log "ignored $name: unexpected characters"; return ;;
    esac
    if grep -qxF "$name=$value" .env; then
        return
    fi
    if grep -qE "^$name=" .env; then
        sed -i "s|^$name=.*|$name=$value|" .env
    else
        printf '%s=%s\n' "$name" "$value" >> .env
    fi
    log "updated $name in .env"
}

for line in "${SETTINGS[@]+"${SETTINGS[@]}"}"; do
    name=${line%%=*}
    case " $MANAGED_SETTINGS " in
        *" $name "*) set_setting "$name" "${line#*=}" ;;
    esac
done

# --- deploy -----------------------------------------------------------------------
PREVIOUS=$(current_image)
if [ -z "$PREVIOUS" ]; then
    # First deploy through CD: .env has no RECOVERY_IMAGE yet because the
    # running bot was built on the server. Use that image as the rollback
    # target, so a failed first release doesn't leave the bot down.
    running=$(docker compose ps -q bot 2>/dev/null || true)
    if [ -n "$running" ]; then
        PREVIOUS=$(docker inspect -f '{{.Config.Image}}' "$running" 2>/dev/null || true)
    fi
fi
log "deploying $IMAGE (previous: ${PREVIOUS:-none})"

RECOVERY_IMAGE="$IMAGE" docker compose pull --quiet migrate bot || fail "pull failed"
set_image "$IMAGE"

# --no-build: never build on the server; the image comes from the registry.
if RECOVERY_IMAGE="$IMAGE" docker compose up -d --no-build migrate bot && wait_healthy; then
    log "bot is healthy"
else
    # Bot logs are NOT printed here: this output ends up in the Actions log,
    # which is public for a public repo, and the bot's logs contain its
    # username and may contain chat ids. Read them on the server instead.
    log "deploy failed; see the logs on the server: docker compose logs --tail 100 bot"
    if [ -n "$PREVIOUS" ] && [ "$PREVIOUS" != "$IMAGE" ]; then
        log "rolling back to $PREVIOUS"
        set_image "$PREVIOUS"
        # --no-deps: don't run the old image's migrate: it doesn't know the
        # newer schema revision and would fail, keeping the bot down.
        RECOVERY_IMAGE="$PREVIOUS" docker compose up -d --no-build --no-deps bot || true
        if wait_healthy; then
            log "rolled back; bot is healthy"
        else
            log "rollback did not get healthy either"
        fi
    fi
    exit 1
fi

# --- tidy up: keep only the current and the previous image (the disk is small) ----
REPO=${IMAGE%:*}
docker images "$REPO" --format '{{.Repository}}:{{.Tag}}' \
    | grep -vxF "$IMAGE" | grep -vxF "${PREVIOUS:-none}" \
    | xargs -r docker rmi >/dev/null 2>&1 || true

log "done"
