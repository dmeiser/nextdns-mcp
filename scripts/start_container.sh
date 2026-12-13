#!/usr/bin/env bash
# Start an MCP server container detached and wait until it answers HTTP.
#
# Usage: start_container.sh <image> <container-name> <host-port> [KEY=VALUE ...]
#
# Each environment assignment after the port becomes a `-e KEY=VALUE` flag on
# `docker run`. The container listens on port 8000 internally, so the host
# port is mapped to 8000. Readiness is delegated to
# wait_for_container_ready.sh, which lives next to this script.
set -eu

if [ "$#" -lt 3 ]; then
  echo "usage: $0 <image> <container-name> <host-port> [KEY=VALUE ...]" >&2
  exit 2
fi

IMAGE="$1"
CONTAINER_NAME="$2"
HOST_PORT="$3"
shift 3

ENV_ARGS=()
for assignment in "$@"; do
  # A bare NAME reaching docker makes it inherit that variable from the
  # client's environment instead of the intended KEY=VALUE.
  case "$assignment" in
    *=*) ENV_ARGS+=(-e "$assignment") ;;
    *)
      echo "error: expected KEY=VALUE, got '$assignment'" >&2
      exit 2
      ;;
  esac
done

# ${arr[@]+"${arr[@]}"} idiom: expanding an empty array under `set -u`
# errors on bash older than 4.4.
docker run -d \
  --name "$CONTAINER_NAME" \
  -p "${HOST_PORT}:8000" \
  ${ENV_ARGS[@]+"${ENV_ARGS[@]}"} \
  "$IMAGE"

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
bash "${SCRIPT_DIR}/wait_for_container_ready.sh" "$HOST_PORT" "$CONTAINER_NAME"
