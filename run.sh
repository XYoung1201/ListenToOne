#!/usr/bin/env bash
# 不安装、直接在仓库目录里运行：./run.sh gui / ./run.sh run
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="$DIR/.venv/bin/python"
[ -x "$PY" ] || PY=python3
cd "$DIR" && exec "$PY" -m listentoone "$@"
