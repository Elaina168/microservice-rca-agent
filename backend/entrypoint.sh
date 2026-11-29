#!/bin/sh
set -eu

# 完整配置才注册这个 Compose 网络别名，.invalid 不会与公共 DNS 名称冲突。
if [ -z "${RCA_DATABASE_URL:-}" ] && [ -n "${RCA_COMPOSE_DATABASE_URL:-}" ] && getent hosts rca-postgres.invalid >/dev/null; then
    export RCA_DATABASE_URL="$RCA_COMPOSE_DATABASE_URL"
fi

exec "$@"
