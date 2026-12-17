#!/bin/bash
# Pull the latest code, refresh the schema, and (re)build and restart the
# BMRBdep container.
#
# Usage: deploy.sh [--no-pull]
#   --no-pull  Deploy the code as currently checked out, without a git pull.
#
# The Angular front end is built inside the image (see the Dockerfile's
# frontend stage), so this needs no Node on the host. Docker's layer cache
# skips the Angular build when nothing under FrontEnd/ changed, and likewise
# for the back end, so it is safe to run on every deploy.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" >/dev/null 2>&1 && pwd)"
cd "${SCRIPT_DIR}" || exit 1

if [[ ! -f "${SCRIPT_DIR}/.env" ]]; then
  echo "No .env file found at ${SCRIPT_DIR}/.env; cannot determine build mode."
  exit 1
fi

read_env_var() {
  grep -E "^[[:space:]]*$1[[:space:]]*=" "${SCRIPT_DIR}/.env" | tail -n 1 | cut -d= -f2- | tr -d '[:space:]"'"'"
}

ENVIRONMENT=$(read_env_var ENVIRONMENT)
if [[ "${ENVIRONMENT}" != "production" && "${ENVIRONMENT}" != "development" ]]; then
  echo "ENVIRONMENT in .env must be 'production' or 'development' (got: '${ENVIRONMENT}')."
  exit 1
fi

required_uid=$(read_env_var UID)
if [[ -n "${required_uid}" && "$(id -u)" != "${required_uid}" ]]; then
  echo "Must run this as UID ${required_uid} (as specified in .env)."
  exit 1
fi

# The container creates its socket in here. Check before touching the running container: Docker would create a
# missing directory as root, and then uWSGI couldn't start.
check_socket_dir() {
  local socket_dir container_uid
  socket_dir=$(read_env_var SOCKET_DIR)
  socket_dir="${socket_dir:-/var/lib/bmrbdep}"
  # The same default as in docker-compose.yml
  container_uid="${required_uid:-17473}"
  if [[ "$(stat -c %u "${socket_dir}" 2>/dev/null)" != "${container_uid}" ]]; then
    echo "The socket directory ${socket_dir} doesn't exist, or isn't owned by UID ${container_uid}. Create it with:"
    echo "  sudo install -d -o ${container_uid} -g <the web server's group, e.g. www-data> -m 2750 ${socket_dir}"
    echo "The web server must also be set up to use it; see 'Configure the web server' in installation.md."
    exit 1
  fi
}

if [[ "$1" != "--no-pull" ]]; then
  echo "Pulling latest code."
  if ! git pull; then
    echo "git pull failed, quitting."
    exit 1
  fi
  # The pull may have changed this script; run the new version for the rest.
  exec "${SCRIPT_DIR}/deploy.sh" --no-pull
fi

check_socket_dir

# The host's Python environment is only used by the schema loader below.
echo "Updating Python environment."
if ! (cd "${SCRIPT_DIR}"/BackEnd/bmrbdep && uv sync); then
  echo "uv sync failed, quitting."
  exit 2
fi

# The schema is data, not code: it lives in a bind mount and is updated from
# the nmr-star-dictionary repository independently of the image.
echo "Getting newest schema."
if ! (cd "${SCRIPT_DIR}"/BackEnd/bmrbdep && ./.venv/bin/python "${SCRIPT_DIR}"/BackEnd/schema/schema_loader.py); then
  echo "Schema loader failed, quitting."
  exit 2
fi

# https://gist.github.com/dciccale/5560837
function parse_git_dirty() {
  git diff --quiet --ignore-submodules HEAD 2>/dev/null; [[ $? -eq 1 ]] && echo "*"
}
function parse_git_branch() {
  git branch --no-color 2> /dev/null | sed -e '/^[^*]/d' -e "s/* \(.*\)/\1$(parse_git_dirty)/"
}
function parse_git_hash() {
  git rev-parse --short HEAD 2> /dev/null | sed "s/\(.*\)/@\1/"
}
BMRBDEP_VERSION="$(parse_git_branch)$(parse_git_hash)"
export BMRBDEP_VERSION

echo "Building and starting the container (${ENVIRONMENT}, ${BMRBDEP_VERSION})."
if ! docker compose up -d --build; then
  echo "docker compose failed, quitting."
  exit 3
fi
