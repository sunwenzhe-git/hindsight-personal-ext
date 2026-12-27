#!/usr/bin/env bash
# 本地与 GitHub Actions 共用的最小门槛：语法 + CLI 基本行为 + npm 包内容 + 整理脚本的行为。
# 不依赖 Hindsight API，不碰真实 ~/.hindsight / crontab / 宿主配置。
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
cd "$ROOT"

echo "[1/7] 必需文件"
for f in README.md LICENSE package.json install.sh uninstall.sh update.sh \
         bin/cli.js scripts/setup.py scripts/personal-sync.py \
         scripts/personal-tidy.py \
         scripts/personal-inject.py scripts/personal-recall.py \
         scripts/pi/personal-memory.ts config/personal-bank.json \
         config/repo-bank-labels.json tests/personal_tidy_test.py \
         tests/setup_hooks_test.py; do
  [ -f "$f" ] || { echo "缺少 $f" >&2; exit 1; }
done
echo "  OK"

echo "[2/7] shell 语法"
bash -n install.sh
bash -n uninstall.sh
bash -n update.sh
echo "  OK"

echo "[3/7] python 语法"
python3 - "$ROOT" <<'PY'
import ast, pathlib, sys
root = pathlib.Path(sys.argv[1])
files = sorted((root / "scripts").glob("*.py")) + sorted((root / "tests").glob("*.py"))
for f in files:
    ast.parse(f.read_text(), str(f))
print(f"  {len(files)} 个 python 文件 OK")
PY

echo "[4/7] node 语法 + CLI 行为"
node --check bin/cli.js
node bin/cli.js --version | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+$'
node bin/cli.js --help | grep -q "hpe init"
node bin/cli.js --help | grep -q "trae"
rc=0; node bin/cli.js nope >/dev/null 2>&1 || rc=$?
[ "$rc" -eq 2 ] || { echo "未知命令应 exit 2，实际 $rc" >&2; exit 1; }
echo "  OK"

echo "[5/7] npm 包内容（不把个人数据打进去）"
out="$(npm pack --dry-run 2>&1)"
for f in bin/cli.js scripts/setup.py scripts/personal-sync.py scripts/personal-tidy.py install.sh \
         uninstall.sh update.sh config/personal-bank.json docs/ARCHITECTURE.md; do
  echo "$out" | grep -q "$f" || { echo "npm 包缺少 $f" >&2; exit 1; }
done
for bad in personal-sync-state.json personal-tidy-state.json personal-tidy-report \
           personal-principles.json personal-ext-install.json __pycache__; do
  echo "$out" | grep -q "$bad" && { echo "npm 包里不应有 $bad" >&2; exit 1; }
done
echo "  OK"

echo "[6/7] 整理脚本的行为（进程里起假 API，不连真实 Hindsight）"
if ! out="$(python3 tests/personal_tidy_test.py -q 2>&1)"; then
  echo "$out" | tail -40 >&2
  exit 1
fi
echo "  $(echo "$out" | tail -3 | tr '\n' ' ')"

echo "[7/7] Trae 宿主 hook 与卸载（隔离 HOME，不碰真实宿主配置）"
if ! out="$(python3 tests/setup_hooks_test.py -q 2>&1)"; then
  echo "$out" | tail -40 >&2
  exit 1
fi
echo "  $(echo "$out" | tail -3 | tr '\n' ' ')"

echo
echo "全部检查通过。"
