#!/usr/bin/env bash
# 安装入口：复制脚本到 ~/.hindsight/，然后调 scripts/setup.py 建库、挂 hook、写 cron。
#
# 用法：
#   ./install.sh --repo-bank coding-agent::my-project --host qoder --host zcode
#
# 参数全部透传给 setup.py，见 `python3 scripts/setup.py --help`。
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HINDSIGHT_HOME="${HINDSIGHT_HOME:-$HOME/.hindsight}"

PYTHON="${HINDSIGHT_PYTHON:-}"
if [ -z "$PYTHON" ]; then
  PYTHON="$(command -v python3 || true)"
fi
if [ -z "$PYTHON" ]; then
  echo "找不到 python3。装一个，或用 HINDSIGHT_PYTHON 指定路径。" >&2
  exit 1
fi

echo "python:          $PYTHON"
echo "Hindsight 目录:  $HINDSIGHT_HOME"
echo

mkdir -p "$HINDSIGHT_HOME/pi"
cp "$HERE/scripts/personal-sync.py" "$HERE/scripts/personal-tidy.py" \
   "$HERE/scripts/personal-inject.py" "$HERE/scripts/personal-recall.py" "$HINDSIGHT_HOME/"
cp "$HERE/scripts/pi/personal-memory.ts" "$HINDSIGHT_HOME/pi/"
chmod +x "$HINDSIGHT_HOME"/personal-*.py
echo "脚本已复制到 $HINDSIGHT_HOME"
echo

exec "$PYTHON" "$HERE/scripts/setup.py" --hindsight-home "$HINDSIGHT_HOME" --python "$PYTHON" "$@"
