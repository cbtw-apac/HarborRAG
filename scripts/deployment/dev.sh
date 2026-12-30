#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# shellcheck source=common/dev-checks.sh
source "${ROOT_DIR}/scripts/deployment/common/dev-checks.sh"

DATABASE_ENV_FILE="${DATABASE_ENV_FILE:-env/.env.database}"
TEMPORAL_ENV_FILE="${TEMPORAL_ENV_FILE:-env/.env.temporal}"
CONNECTOR_ENV_FILE="${CONNECTOR_ENV_FILE:-env/.env.connector}"
PARSER_ENV_FILE="${PARSER_ENV_FILE:-env/.env.parser}"
MODEL_ENV_FILE="${MODEL_ENV_FILE:-env/.env.models}"
API_ENV_FILE="${API_ENV_FILE:-env/.env.api}"
MCP_ENV_FILE="${MCP_ENV_FILE:-env/.env.mcp}"
API_STARTUP_TIMEOUT="${HARBORRAG_API_STARTUP_TIMEOUT:-120}"
API_IMAGE="${HARBORRAG_API_IMAGE:-harborrag-api-api}"
TEMPORAL_WORKER_IMAGE="${HARBORRAG_TEMPORAL_WORKER_IMAGE:-harborrag-temporal-temporal-worker}"
WORKER_DEVICE="cpu"
DATABASE_VOLUME="${HARBORRAG_DATABASE_VOLUME:-compose_pg_data}"

# Mount config/, which every checkout has, at a path nothing reads. /data/sources then does
# not exist, so only the local-file connector fails. The name is not a path, because Git Bash
# rewrites values that look like one.
disable_local_source_mount() {
    export HARBORRAG_LOCAL_SOURCE_DIR="${ROOT_DIR}/config"
    export HARBORRAG_LOCAL_SOURCE_NAME=local-source-missing
}
# Only resolve_local_source_dir may turn the mount on; commands that skip it need no folder.
disable_local_source_mount

# RustFS replaced MinIO in 2.1.0 and these variables changed their prefix. Compose never reads
# the old names, so a port set under one falls back to its default without an error.
# harborrag_runtime.config.checkout holds the same names for 'harborrag doctor'.
RENAMED_STORE_SETTINGS=(ROOT_USER ROOT_PASSWORD MCP_PASSWORD API_PORT CONSOLE_PORT)

warn_about_renamed_store_settings() {
    local setting
    [[ -f "${ROOT_DIR}/${DATABASE_ENV_FILE}" ]] || return 0
    for setting in "${RENAMED_STORE_SETTINGS[@]}"; do
        [[ -z "$(env_file_value "${DATABASE_ENV_FILE}" "MINIO_${setting}")" ]] ||
            echo "WARNING: ${DATABASE_ENV_FILE} still sets MINIO_${setting}, which is no longer read. Its replacement is RUSTFS_${setting}." >&2
    done
}

usage() {
    cat <<'EOF'
Usage: scripts/deployment/dev.sh [--build] COMMAND [OPTION...]

Commands:
  bootstrap          Create missing protected env files, then stop for review
  up [--no-worker] [--build] [--device cpu|gpu]
                     Start data, Temporal, worker (default), and API, then
                     refresh the MCP server's read-only accounts
  down [--volumes]   Stop API, Temporal/worker, and data services
  data               Start only PostgreSQL, Qdrant, FalkorDB, Redis, and RustFS
  temporal           Start only Temporal server services; never starts a worker
  worker [--build] [--device cpu|gpu]
                     Start only the ingestion worker; reuse its image by default
  api [--build]      Start only the API, then refresh the MCP server's read-only
                     accounts; reuse its image and never start a worker
  mcp-access         Set the passwords of the MCP server's read-only PostgreSQL logins
                     and create or refresh its RustFS user; 'up' and 'api' already run it
  sharepoint-login [--tenant TENANT_ID] [--logout] [--device cpu|gpu]
                     Sign the worker in to SharePoint (auth_mode: device_code) for
                     the HarborRAG tenant that owns the connection (default: the
                     worker's HARBORRAG_TENANT_ID); the token stays in the
                     harborrag-sharepoint-tokens volume

Environment file paths can be overridden with DATABASE_ENV_FILE,
TEMPORAL_ENV_FILE, CONNECTOR_ENV_FILE, PARSER_ENV_FILE, MODEL_ENV_FILE,
API_ENV_FILE, and MCP_ENV_FILE.
Use --build after source, dependency, or baked worker configuration changes.
For up, worker, and api, --build may appear before or after the command.
If a local API or worker image is missing, the first start builds it automatically.

--device selects the ingestion worker's Dockerfile and compose overlay:
cpu (default) uses Dockerfile.temporal-worker; gpu uses the CUDA-enabled
Dockerfile.temporal-worker.gpu and reserves an NVIDIA GPU (requires the
NVIDIA Container Toolkit on the host). Each device builds its own image tag,
so switching devices rebuilds automatically the first time:
  scripts/deployment/dev.sh worker --device gpu --build
EOF
}

require_control_plane_encryption_key() {
    require_file "${DATABASE_ENV_FILE}" "database environment"
    local configured
    if [[ -n "${HARBORRAG_SECRETS_ENCRYPTION_KEY+set}" ]]; then
        configured="${HARBORRAG_SECRETS_ENCRYPTION_KEY}"
    else
        configured="$(
            sed -n 's/^HARBORRAG_SECRETS_ENCRYPTION_KEY=//p' \
                "${ROOT_DIR}/${DATABASE_ENV_FILE}" | tail -n 1
        )"
    fi
    configured="${configured#"${configured%%[![:space:]]*}"}"
    configured="${configured%"${configured##*[![:space:]]}"}"
    if [[ -z "${configured}" || "${configured}" == '""' || "${configured}" == "''" ]]; then
        [[ -n "${HARBORRAG_SECRETS_ENCRYPTION_KEY+set}" ]] &&
            fail "HARBORRAG_SECRETS_ENCRYPTION_KEY is set but blank in this shell; unset it or give it a value."
        generate_encryption_key
    fi
}

# A blank key with no database volume means nothing was stored with one, so generating loses nothing.
generate_encryption_key() {
    local target_path="${ROOT_DIR}/${DATABASE_ENV_FILE}"
    local key

    if docker volume inspect "${DATABASE_VOLUME}" >/dev/null 2>&1; then
        fail "HARBORRAG_SECRETS_ENCRYPTION_KEY is blank in ${DATABASE_ENV_FILE}, but ${DATABASE_VOLUME} already holds a database; restore the key it was written with."
    fi

    command -v openssl >/dev/null ||
        fail "OpenSSL is required to generate HARBORRAG_SECRETS_ENCRYPTION_KEY."
    key="$(openssl rand -hex 32)"
    if grep -Eq '^HARBORRAG_SECRETS_ENCRYPTION_KEY=' "${target_path}"; then
        replace_env_line "s/^HARBORRAG_SECRETS_ENCRYPTION_KEY=.*/HARBORRAG_SECRETS_ENCRYPTION_KEY=${key}/" "${target_path}"
    else
        printf '\nHARBORRAG_SECRETS_ENCRYPTION_KEY=%s\n' "${key}" >>"${target_path}"
    fi
    chmod 600 "${target_path}"
    echo "Generated HARBORRAG_SECRETS_ENCRYPTION_KEY in ${DATABASE_ENV_FILE}; back it up: stored connection secrets cannot be read without it."
}

# The monitoring stack reads the same value from env/.env.monitoring.
ensure_metrics_scrape_token() {
    require_file "${API_ENV_FILE}" "API environment"
    ensure_generated_value "${API_ENV_FILE}" HARBORRAG_METRICS_SCRAPE_TOKEN
}

# The API may already sign in to this stack's database as harborrag_search, with the
# password in HARBORRAG_ACCESS_DB_URL. 'mcp-access' sets that role's password, so any other
# one would lock the API out. The MCP server's Compose file pastes the password into a URL,
# so it must also read the same there as in ALTER ROLE.
require_known_search_password() {
    local url login password

    [[ -f "${ROOT_DIR}/${API_ENV_FILE}" ]] || return 0
    url="$(env_file_value "${API_ENV_FILE}" HARBORRAG_ACCESS_DB_URL)"
    case "${url}" in
        *://harborrag_search:*@localhost[:/]* | *://harborrag_search:*@127.0.0.1[:/]* | \
            *://harborrag_search:*@postgres[:/]* | *://harborrag_search:*@host.docker.internal[:/]*) ;;
        *) return 0 ;;
    esac
    login="${url#*://harborrag_search:}"
    password="${login%@*}"
    [[ "${password}" =~ ^[A-Za-z0-9._~-]+$ ]] ||
        fail "The harborrag_search password in HARBORRAG_ACCESS_DB_URL (${API_ENV_FILE}) must use only letters, digits and . _ ~ -, because the MCP server puts it in a URL. Choose such a password, set it there and in POSTGRES_SEARCH_PASSWORD in ${DATABASE_ENV_FILE}, then run this command again."
    [[ "${password}" == "$(env_file_value "${DATABASE_ENV_FILE}" POSTGRES_SEARCH_PASSWORD)" ]] ||
        fail "HARBORRAG_ACCESS_DB_URL in ${API_ENV_FILE} signs in with another harborrag_search password. Set POSTGRES_SEARCH_PASSWORD in ${DATABASE_ENV_FILE} to the same password, then run this command again."
}

# The MCP server's Compose file needs every password for every command, even one that
# opens no database, so bootstrap writes them before any account exists.
ensure_mcp_store_passwords() {
    require_known_search_password
    ensure_generated_value "${DATABASE_ENV_FILE}" POSTGRES_MCP_PASSWORD
    ensure_generated_value "${DATABASE_ENV_FILE}" POSTGRES_SEARCH_PASSWORD
    ensure_generated_value "${DATABASE_ENV_FILE}" RUSTFS_MCP_PASSWORD
}

# Give the MCP server's read-only PostgreSQL role and the harborrag_search login that
# permission lookups use their login passwords, and create or refresh its RustFS user, with
# the passwords in the database env file, generating blank ones first. The control-plane
# migrations create both roles and their table grants, so this runs after the API has
# started once, and changes neither password while either role is missing. The passwords
# reach psql through the environment and the statements are kept out of the server log.
grant_mcp_store_access() {
    require_file "${DATABASE_ENV_FILE}" "database environment"
    ensure_mcp_store_passwords
    require_data_network

    echo "Setting the MCP server's PostgreSQL passwords and RustFS user..."
    # shellcheck disable=SC2016  # expanded by the shell inside the container
    POSTGRES_MCP_PASSWORD="$(env_file_value "${DATABASE_ENV_FILE}" POSTGRES_MCP_PASSWORD)" \
    POSTGRES_SEARCH_PASSWORD="$(env_file_value "${DATABASE_ENV_FILE}" POSTGRES_SEARCH_PASSWORD)" \
        data_compose exec -T -e POSTGRES_MCP_PASSWORD -e POSTGRES_SEARCH_PASSWORD postgres \
        sh -c 'psql -q -v ON_ERROR_STOP=1 -U "${POSTGRES_USER}" -d "${POSTGRES_DB}"' <<'SQL'
\getenv mcp_password POSTGRES_MCP_PASSWORD
\getenv search_password POSTGRES_SEARCH_PASSWORD
BEGIN;
SET LOCAL log_statement = 'none';
SET LOCAL log_min_error_statement = panic;
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'harborrag_mcp') THEN
        RAISE EXCEPTION 'harborrag_mcp does not exist yet: start the API once so the migrations create it, then run mcp-access again';
    END IF;
    IF NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'harborrag_search') THEN
        RAISE EXCEPTION 'harborrag_search does not exist yet: start the API once so the migrations create it, then run mcp-access again';
    END IF;
END
$$;
ALTER ROLE harborrag_mcp LOGIN PASSWORD :'mcp_password';
ALTER ROLE harborrag_search LOGIN PASSWORD :'search_password';
COMMIT;
SQL
    RUSTFS_MCP_PASSWORD="$(env_file_value "${DATABASE_ENV_FILE}" RUSTFS_MCP_PASSWORD)" \
        data_compose run --rm -T --no-deps -e RUSTFS_MCP_PASSWORD rustfs-cli \
        "$(<"${ROOT_DIR}/scripts/deployment/common/mcp-rustfs-user.sh")" \
        <"${ROOT_DIR}/deploy/compose/rustfs/mcp-reader-policy.json"
    echo "The MCP server reads as harborrag_mcp and harborrag_search in PostgreSQL and harborrag-mcp in RustFS."
}

# Best effort after the API is healthy: a failure here must not fail a start whose API is
# already up. It runs as a child 'mcp-access' so errexit still stops it at the first failed
# step; called through 'if !' in this shell, bash would ignore errexit inside the function.
refresh_mcp_store_access() {
    if ! HARBORRAG_MCP_ACCESS_FROM_START=1 bash "${BASH_SOURCE[0]}" mcp-access; then
        echo "Warning: could not refresh the MCP server's read-only accounts; the API is up." >&2
        echo "Fix the error above, then run '$0 mcp-access' before starting the MCP server." >&2
    fi
}

ensure_mcp_environment_file() {
    local target="$1"
    local template="$2"
    local target_path="${ROOT_DIR}/${target}"
    local bearer_token

    ensure_environment_file "${target}" "${template}"
    if grep -Eq '^HARBORRAG_MCP_BEARER_TOKEN=.+$' "${target_path}"; then
        return
    fi
    command -v openssl >/dev/null ||
        fail "OpenSSL is required to generate the local MCP bearer token."
    bearer_token="$(openssl rand -hex 32)"
    replace_env_line "s/^HARBORRAG_MCP_BEARER_TOKEN=.*/HARBORRAG_MCP_BEARER_TOKEN=${bearer_token}/" "${target_path}"
    chmod 600 "${target_path}"
    echo "Generated a protected MCP bearer token in ${target}."
}

bootstrap_environment() {
    created_environment=0
    ensure_environment_file "${DATABASE_ENV_FILE}" "env-example/.env.database.example"
    require_control_plane_encryption_key
    ensure_mcp_store_passwords
    ensure_environment_file "${TEMPORAL_ENV_FILE}" "env-example/.env.temporal.example"
    ensure_environment_file "${CONNECTOR_ENV_FILE}" "env-example/.env.connector.example"
    ensure_environment_file "${PARSER_ENV_FILE}" "env-example/.env.parser.example"
    ensure_environment_file "${MODEL_ENV_FILE}" "env-example/.env.models.example"
    ensure_environment_file "${API_ENV_FILE}" "env-example/.env.api.example"
    ensure_mcp_environment_file "${MCP_ENV_FILE}" "env-example/.env.mcp.example"
}

require_temporal_server() {
    if ! temporal_compose run --rm --no-deps temporal-namespace >/dev/null; then
        fail "Temporal is not healthy or its namespace is unavailable. Start it with '$0 temporal'."
    fi
}

data_compose() {
    require_file "${DATABASE_ENV_FILE}" "database environment"
    docker compose \
        --env-file "${ROOT_DIR}/${DATABASE_ENV_FILE}" \
        --file "${ROOT_DIR}/deploy/compose/docker-compose.database.yml" \
        "$@"
}

temporal_compose() {
    require_file "${DATABASE_ENV_FILE}" "database environment"
    require_file "${TEMPORAL_ENV_FILE}" "Temporal environment"
    local -a compose_files=(
        --file "${ROOT_DIR}/deploy/compose/docker-compose.temporal.yml"
    )
    if [[ "${WORKER_DEVICE}" == "gpu" ]]; then
        compose_files+=(--file "${ROOT_DIR}/deploy/compose/docker-compose.temporal.gpu.yml")
    fi
    docker compose \
        --env-file "${ROOT_DIR}/${DATABASE_ENV_FILE}" \
        --env-file "${ROOT_DIR}/${TEMPORAL_ENV_FILE}" \
        "${compose_files[@]}" \
        "$@"
}

api_compose() {
    require_file "${DATABASE_ENV_FILE}" "database environment"
    require_file "${TEMPORAL_ENV_FILE}" "Temporal environment"
    require_file "${CONNECTOR_ENV_FILE}" "connector environment"
    require_file "${MODEL_ENV_FILE}" "model environment"
    require_file "${API_ENV_FILE}" "API environment"
    export HARBORRAG_API_ENV_FILE="${ROOT_DIR}/${API_ENV_FILE}"
    export HARBORRAG_MODEL_ENV_FILE="${ROOT_DIR}/${MODEL_ENV_FILE}"
    docker compose \
        --project-name harborrag-api \
        --env-file "${ROOT_DIR}/${DATABASE_ENV_FILE}" \
        --env-file "${ROOT_DIR}/${TEMPORAL_ENV_FILE}" \
        --env-file "${ROOT_DIR}/${CONNECTOR_ENV_FILE}" \
        --env-file "${ROOT_DIR}/${MODEL_ENV_FILE}" \
        --env-file "${ROOT_DIR}/${API_ENV_FILE}" \
        --file "${ROOT_DIR}/deploy/compose/docker-compose.yml" \
        "$@"
}

# The API and the workers mount the same folder, so connection tests see what runs read.
#
# A missing or wrong LOCAL_SOURCE_PATH only warns and leaves the mount disabled, so the other
# connectors still run. An empty folder at /data/sources would be unsafe: an image built
# before the empty-root check would scan zero files, and two such runs in a row retire the
# documents ingested earlier.
resolve_local_source_dir() {
    disable_local_source_mount
    require_file "${CONNECTOR_ENV_FILE}" "connector environment"
    local local_source_path
    local_source_path="$(env_file_value "${CONNECTOR_ENV_FILE}" LOCAL_SOURCE_PATH)"

    if [[ -z "${local_source_path}" ]]; then
        echo "WARNING: LOCAL_SOURCE_PATH is not set in ${CONNECTOR_ENV_FILE}." \
            "Nothing is mounted at /data/sources; the local-file connector fails until it is set." >&2
        return 0
    fi
    local source_dir
    if [[ "${local_source_path}" =~ ^[A-Za-z]:[\\/] ]]; then
        # A Windows drive path is not a directory to WSL's bash; wslpath maps it to /mnt/<drive>/.
        # Git Bash has no wslpath and reads the drive path as it is.
        if command -v wslpath >/dev/null 2>&1; then
            if ! source_dir="$(wslpath -u "${local_source_path}")"; then
                echo "WARNING: Cannot convert LOCAL_SOURCE_PATH in ${CONNECTOR_ENV_FILE}." \
                    "Nothing is mounted at /data/sources; check the Windows drive path." >&2
                return 0
            fi
        else
            source_dir="${local_source_path}"
        fi
    elif [[ "${local_source_path}" == /* ]]; then
        source_dir="${local_source_path}"
    else
        source_dir="${ROOT_DIR}/${local_source_path#./}"
    fi
    if [[ ! -d "${source_dir}" ]]; then
        echo "WARNING: Local connector source directory does not exist: ${source_dir}." \
            "Nothing is mounted at /data/sources; the local-file connector fails until it is fixed." >&2
        return 0
    fi
    export HARBORRAG_LOCAL_SOURCE_DIR="${source_dir}"
    export HARBORRAG_LOCAL_SOURCE_NAME=sources
}

prepare_worker_mount() {
    require_file "${PARSER_ENV_FILE}" "parser environment"
    require_file "${MODEL_ENV_FILE}" "model environment"
    resolve_local_source_dir

    if ! docker volume inspect harborrag-model-cache >/dev/null 2>&1; then
        docker volume create harborrag-model-cache >/dev/null
    fi
}

worker_replicas() {
    local replicas
    if [[ -n "${HARBORRAG_TEMPORAL_WORKER_REPLICAS+set}" ]]; then
        replicas="${HARBORRAG_TEMPORAL_WORKER_REPLICAS}"
    else
        replicas="$(
            sed -n 's/^HARBORRAG_TEMPORAL_WORKER_REPLICAS=//p' \
                "${ROOT_DIR}/${TEMPORAL_ENV_FILE}" | tail -n 1
        )"
    fi
    replicas="${replicas:-2}"
    require_positive_integer HARBORRAG_TEMPORAL_WORKER_REPLICAS "${replicas}"
    echo "${replicas}"
}

start_data() {
    echo "Starting HarborRAG data services..."
    data_compose config --quiet
    data_compose up --detach
}

start_temporal() {
    require_data_network
    echo "Starting Temporal server services (without worker)..."
    temporal_compose config --quiet
    temporal_compose up --detach temporal-schema temporal
    require_temporal_server
    temporal_compose up --detach temporal-namespace temporal-ui
}

start_worker() {
    local rebuild="${1:-0}"
    require_control_plane_encryption_key
    require_data_network
    require_temporal_server
    prepare_worker_mount
    local replicas
    replicas="$(worker_replicas)"
    local worker_image="${TEMPORAL_WORKER_IMAGE}"
    if [[ "${WORKER_DEVICE}" == "gpu" ]]; then
        worker_image="${TEMPORAL_WORKER_IMAGE}-gpu"
    fi
    export HARBORRAG_TEMPORAL_WORKER_IMAGE="${worker_image}"
    local -a build_args=(--no-build)
    if ((rebuild)) || ! docker image inspect "${worker_image}" >/dev/null 2>&1; then
        build_args=(--build)
        echo "Building Temporal ingestion worker image (${WORKER_DEVICE})..."
    else
        echo "Reusing local worker image ${worker_image}."
    fi
    echo "Starting Temporal ingestion worker (${replicas} replica(s))..."
    temporal_compose --profile worker config --quiet
    temporal_compose --profile worker up \
        "${build_args[@]}" \
        --detach \
        --no-deps \
        --scale "temporal-worker=${replicas}" \
        temporal-worker
}

start_api() {
    local rebuild="${1:-0}"
    require_control_plane_encryption_key
    ensure_metrics_scrape_token
    require_data_network
    require_temporal_server
    require_positive_integer HARBORRAG_API_STARTUP_TIMEOUT "${API_STARTUP_TIMEOUT}"
    resolve_local_source_dir

    api_compose config --quiet
    local -a compose_services=()
    local service
    while IFS= read -r service; do
        compose_services+=("${service}")
    done < <(api_compose config --services)
    if [[ "${#compose_services[@]}" -ne 1 || "${compose_services[0]:-}" != "api" ]]; then
        fail "API Compose configuration must contain only the api service."
    fi
    local -a build_args=(--no-build)
    if ((rebuild)) || ! docker image inspect "${API_IMAGE}" >/dev/null 2>&1; then
        build_args=(--build)
        echo "Building HarborRAG API image..."
    else
        echo "Reusing local API image ${API_IMAGE}."
    fi
    echo "Starting HarborRAG API (without dependencies)..."
    api_compose up \
        "${build_args[@]}" \
        --detach \
        --no-deps \
        --wait \
        --wait-timeout "${API_STARTUP_TIMEOUT}" \
        api

    local api_port
    api_port="$(
        sed -n 's/^HARBORRAG_API_PORT=//p' \
            "${ROOT_DIR}/${API_ENV_FILE}" | tail -n 1
    )"
    api_port="${api_port:-8000}"
    echo "HarborRAG API is healthy at http://127.0.0.1:${api_port}/healthz"
    echo "Swagger UI: http://127.0.0.1:${api_port}/docs (when HARBORRAG_DOCS_ENABLED)"
    echo "Prometheus metrics: http://127.0.0.1:9465/metrics with HARBORRAG_METRICS_SCRAPE_TOKEN from ${API_ENV_FILE} as the bearer token"

    # A healthy API has run the migrations, so every table exists. Refreshing the MCP
    # accounts here covers a fresh database volume (whose role cannot log in yet) and
    # the tables an upgrade adds; the step is idempotent.
    refresh_mcp_store_access
}

stop_stack() {
    local -a down_args=(down)
    if [[ "${1:-}" == "--volumes" ]]; then
        down_args+=(--volumes)
        shift
    fi
    [[ "$#" -eq 0 ]] || fail "Unknown down option: $1"

    echo "Stopping HarborRAG API..."
    if [[ -f "${ROOT_DIR}/${DATABASE_ENV_FILE}" && -f "${ROOT_DIR}/${TEMPORAL_ENV_FILE}" && -f "${ROOT_DIR}/${CONNECTOR_ENV_FILE}" && -f "${ROOT_DIR}/${MODEL_ENV_FILE}" && -f "${ROOT_DIR}/${API_ENV_FILE}" ]]; then
        api_compose "${down_args[@]}"
    else
        echo "Skipping API teardown because environment files are missing." >&2
    fi

    echo "Stopping Temporal and worker services..."
    if [[ -f "${ROOT_DIR}/${DATABASE_ENV_FILE}" && -f "${ROOT_DIR}/${TEMPORAL_ENV_FILE}" ]]; then
        temporal_compose --profile worker "${down_args[@]}"
    else
        echo "Skipping Temporal teardown because environment files are missing." >&2
    fi

    echo "Stopping HarborRAG data services..."
    if [[ -f "${ROOT_DIR}/${DATABASE_ENV_FILE}" ]]; then
        data_compose "${down_args[@]}"
    else
        echo "Skipping data-service teardown because the environment file is missing." >&2
    fi
}

sharepoint_login() {
    require_data_network
    require_file "${CONNECTOR_ENV_FILE}" "connector environment"
    local worker_image="${TEMPORAL_WORKER_IMAGE}"
    if [[ "${WORKER_DEVICE}" == "gpu" ]]; then
        worker_image="${TEMPORAL_WORKER_IMAGE}-gpu"
    fi
    docker image inspect "${worker_image}" >/dev/null 2>&1 ||
        fail "Worker image ${worker_image} is missing; run '$0 worker --build' first."
    export HARBORRAG_TEMPORAL_WORKER_IMAGE="${worker_image}"
    # Runs in the worker image as the worker user, so the token lands in the volume the
    # worker reads (and rotates); the IDs come from the worker's env/.env.connector.
    echo "Signing in to SharePoint for the worker..."
    temporal_compose --profile worker run --rm --no-deps temporal-worker \
        python -m harborrag_adapters.connectors.sharepoint.login "$@"
}

global_rebuild=0
while [[ "${1:-}" == "--build" ]]; do
    global_rebuild=1
    shift
done

command="${1:-}"
[[ -n "${command}" ]] || {
    usage
    exit 2
}
shift

if ((global_rebuild)) && [[ ! "${command}" =~ ^(up|worker|api)$ ]]; then
    fail "--build is supported only with up, worker, or api."
fi

# The 'mcp-access' child of a start would repeat the warnings its parent printed.
[[ -n "${HARBORRAG_MCP_ACCESS_FROM_START:-}" ]] || warn_about_renamed_store_settings

case "${command}" in
    bootstrap)
        [[ "$#" -eq 0 ]] || fail "bootstrap accepts no options."
        bootstrap_environment
        if ((created_environment)); then
            echo "Review the new environment files and replace placeholder credentials."
        else
            echo "Development environment files already exist."
        fi
        ;;
    up)
        start_worker_flag=1
        rebuild_images="${global_rebuild}"
        while [[ "$#" -gt 0 ]]; do
            case "$1" in
                --no-worker) start_worker_flag=0 ;;
                --build) rebuild_images=1 ;;
                --device)
                    [[ "$#" -ge 2 ]] || fail "--device requires a value: cpu or gpu."
                    validate_device "$2"
                    WORKER_DEVICE="$2"
                    shift
                    ;;
                *) fail "Unknown up option: $1" ;;
            esac
            shift
        done
        bootstrap_environment
        if ((created_environment)); then
            fail "Review the new environment files, then run '$0 up' again."
        fi
        start_data
        start_temporal
        # The API migrates the control database on start; workers follow once it is
        # healthy, the order the upgrade guide requires.
        start_api "${rebuild_images}"
        if ((start_worker_flag)); then
            start_worker "${rebuild_images}"
        fi
        ;;
    down)
        stop_stack "$@"
        ;;
    data)
        [[ "$#" -eq 0 ]] || fail "data accepts no options."
        start_data
        ;;
    temporal)
        [[ "$#" -eq 0 ]] || fail "temporal accepts no options."
        start_temporal
        ;;
    worker)
        rebuild_image="${global_rebuild}"
        while [[ "$#" -gt 0 ]]; do
            case "$1" in
                --build) rebuild_image=1 ;;
                --device)
                    [[ "$#" -ge 2 ]] || fail "--device requires a value: cpu or gpu."
                    validate_device "$2"
                    WORKER_DEVICE="$2"
                    shift
                    ;;
                *) fail "Unknown worker option: $1" ;;
            esac
            shift
        done
        start_worker "${rebuild_image}"
        ;;
    api)
        rebuild_image="${global_rebuild}"
        if [[ "${1:-}" == "--build" ]]; then
            rebuild_image=1
            shift
        fi
        [[ "$#" -eq 0 ]] || fail "Unknown api option: $1"
        start_api "${rebuild_image}"
        ;;
    mcp-access)
        [[ "$#" -eq 0 ]] || fail "mcp-access accepts no options."
        grant_mcp_store_access
        # A start that refreshes the accounts in passing does not imply the MCP server is used.
        [[ -n "${HARBORRAG_MCP_ACCESS_FROM_START:-}" ]] ||
            echo "Start or restart the MCP server to use them: scripts/deployment/mcp.sh --http"
        ;;
    sharepoint-login)
        login_args=()
        while [[ "$#" -gt 0 ]]; do
            case "$1" in
                --logout) login_args+=(--logout) ;;
                --tenant)
                    [[ "$#" -ge 2 && -n "$2" ]] || fail "--tenant requires a HarborRAG tenant ID."
                    login_args+=(--harborrag-tenant "$2")
                    shift
                    ;;
                --device)
                    [[ "$#" -ge 2 ]] || fail "--device requires a value: cpu or gpu."
                    validate_device "$2"
                    WORKER_DEVICE="$2"
                    shift
                    ;;
                *) fail "Unknown sharepoint-login option: $1" ;;
            esac
            shift
        done
        sharepoint_login ${login_args[@]+"${login_args[@]}"}
        ;;
    -h|--help|help)
        usage
        ;;
    *)
        usage >&2
        fail "Unknown command: ${command}"
        ;;
esac
