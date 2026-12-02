#!/bin/bash
set -euo pipefail

export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
project_dir=$(cd -- "$(dirname -- "$0")" && pwd -P)
cd -- "$project_dir"

service_port=${ALPHA_PORT:-8794}
if [[ ! "$service_port" =~ ^[0-9]{1,5}$ ]] || (( 10#$service_port < 1 || 10#$service_port > 65535 )); then
    printf 'ALPHA_PORT 必须为 1–65535 的端口号。\n' >&2
    exit 2
fi
service_port=$((10#$service_port))
service_url="http://127.0.0.1:$service_port"
service_data=${ALPHA_DATA_DIR:-"$project_dir/.data"}
service_python="$project_dir/.venv/bin/python"

if command -v lsof >/dev/null && lsof -nP -iTCP:"$service_port" -sTCP:LISTEN >/dev/null; then
    printf '端口 %s 已被占用。可设置 ALPHA_PORT 后重试。\n' "$service_port" >&2
    exit 1
fi

if [[ ! -x "$service_python" ]] || ! "$service_python" -c 'import fastapi, duckdb, kuzu, numpy' >/dev/null 2>&1; then
    if command -v uv >/dev/null; then
        service_uv=$(command -v uv)
    elif [[ -x "$project_dir/.bootstrap/bin/uv" ]]; then
        service_uv="$project_dir/.bootstrap/bin/uv"
    else
        printf '请安装 uv，然后再次运行启动脚本。\n' >&2
        exit 1
    fi
    "$service_uv" sync --locked --python 3.13 --extra local --extra media
fi

if [[ ! -s "$project_dir/app/static/dist/index.html" ]]; then
    make frontend
fi

mkdir -p -- "$service_data/logs"
printf '模拟与研究仪表盘 %s\n按 Ctrl+C 结束此服务。\n' "$service_url"
if [[ ${ALPHA_OPEN_BROWSER:-1} == 1 ]] && command -v open >/dev/null; then
    (
        for (( attempt=0; attempt<45; attempt++ )); do
            if curl --silent --fail --max-time 1 "$service_url/api/health" >/dev/null; then
                open "$service_url"
                break
            fi
            sleep 1
        done
    ) &
fi

exec "$service_python" -m app.cli serve --standalone --host 127.0.0.1 --port "$service_port" \
    --data-dir "$service_data" --log-file "$service_data/logs/desktop-service.log"
