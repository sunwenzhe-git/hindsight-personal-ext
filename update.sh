#!/usr/bin/env bash
# 一键更新：git pull --ff-only → 按上次安装参数重跑 install.sh → 提示重启宿主。
# 幂等，可重复执行。参数会透传给 install.sh（不传则用 ~/.hindsight/personal-ext-install.json）。
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HINDSIGHT_HOME="${HINDSIGHT_HOME:-$HOME/.hindsight}"
CONFIG="$HINDSIGHT_HOME/personal-ext-install.json"

VER="${HPE_CLI_VERSION:-}"
if [ -z "$VER" ] && [ -f "$HERE/package.json" ]; then
  VER="$(sed -n 's/.*"version": *"\([^"]*\)".*/\1/p' "$HERE/package.json" | head -1)"
fi
echo "hindsight-personal-ext v${VER:-dev}"
export HPE_HEADER_PRINTED=1

if [ ! -d "$HERE/.git" ]; then
  echo "错误：$HERE 不是 git 仓库，没法拉取更新。" >&2
  echo "下一步：重新 clone https://github.com/sunwenzhe-git/hindsight-personal-ext" >&2
  exit 1
fi

if [ ! -f "$CONFIG" ]; then
  echo "错误：没有安装存档 ${CONFIG}。" >&2
  echo "下一步：先运行 ./install.sh 完成首次安装（可带 --repo-bank / --host 参数）。" >&2
  exit 1
fi

cd "$HERE"
if ! git pull --ff-only; then
  echo "错误：git pull --ff-only 失败。" >&2
  echo "下一步：git status 看本地改动；有改动先提交或暂存；本地与远程分叉则手动处理后再跑。" >&2
  exit 1
fi

"$HERE/install.sh" --reuse-saved "$@"

echo
echo "更新完成。宿主在启动时读取 hook 配置，请重启宿主后再开新会话。"
