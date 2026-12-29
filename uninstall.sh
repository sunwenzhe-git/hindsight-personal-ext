#!/usr/bin/env bash
# 卸载：清掉 cron、hook、脚本。**不删 personal 库里的数据**——那是你的记忆，要删自己去控制台。
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HINDSIGHT_HOME="${HINDSIGHT_HOME:-$HOME/.hindsight}"
PYTHON="${HINDSIGHT_PYTHON:-$(command -v python3 || true)}"

VER="${HPE_CLI_VERSION:-}"
if [ -z "$VER" ] && [ -f "$HERE/package.json" ]; then
  VER="$(sed -n 's/.*"version": *"\([^"]*\)".*/\1/p' "$HERE/package.json" | head -1)"
fi
if [ "${HPE_HEADER_PRINTED:-}" != "1" ]; then
  echo "hindsight-personal-ext v${VER:-dev}"
fi

echo "清 crontab…"
if crontab -l >/dev/null 2>&1; then
  crontab -l | grep -v "personal-sync.py" | crontab - || true
fi

echo "清宿主 hook…"
if [ -n "$PYTHON" ]; then
  "$PYTHON" - <<'PY'
import json, os, pathlib, sys

def strip(path, needles):
    if not path.exists():
        return
    try:
        s = json.loads(path.read_text())
    except Exception as e:
        print(f"  {path} 无法解析（{e}），跳过", file=sys.stderr)
        return
    changed = False

    def hit(obj):
        blob = json.dumps(obj, ensure_ascii=False)
        return any(n in blob for n in needles)

    def prune(groups):
        nonlocal changed
        if not isinstance(groups, list):
            return
        kept = []
        for g in groups:
            # 一个组里可能同时有官方 hook 和 personal hook（例如 Trae 共用 hooks.json），
            # 只删命中 personal 脚本的条目，保留同组的其它 hook。
            if isinstance(g, dict) and isinstance(g.get("hooks"), list):
                inner = g["hooks"]
                new_inner = [h for h in inner if not hit(h)]
                if len(new_inner) != len(inner):
                    changed = True
                    if not new_inner:
                        continue
                    g = {**g, "hooks": new_inner}
                kept.append(g)
            elif hit(g):
                changed = True
            else:
                kept.append(g)
        groups[:] = kept

    hooks = s.get("hooks")
    if isinstance(hooks, dict):
        for ev in ("SessionStart", "UserPromptSubmit"):
            prune(hooks.get(ev))
        for ev in (hooks.get("events") or {}).values():
            prune(ev)
    ext = s.get("extensions")
    if isinstance(ext, list):
        kept = [e for e in ext if not hit(e)]
        changed |= len(kept) != len(ext)
        s["extensions"] = kept
    if changed:
        # 先备份，再原子写入，别把宿主全局配置写坏。
        bak = path.with_name(path.name + ".hindsight-backup")
        if not bak.exists():
            bak.write_bytes(path.read_bytes())
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(s, ensure_ascii=False, indent=2))
        os.replace(tmp, path)
        print(f"  已清 {path}")

home = pathlib.Path.home()
for p in (home / ".qoder" / "settings.json", home / ".qoder-cn" / "settings.json", home / ".claude" / "settings.json",
          home / ".zcode" / "cli" / "config.json", home / ".pi" / "agent" / "settings.json",
          home / ".trae-cn" / "hooks.json", home / ".trae" / "hooks.json"):
    strip(p, ["personal-inject.py", "personal-recall.py", "personal-memory.ts"])
PY
fi

echo "删脚本…"
rm -f "$HINDSIGHT_HOME"/personal-sync.py "$HINDSIGHT_HOME"/personal-tidy.py \
      "$HINDSIGHT_HOME"/personal-inject.py "$HINDSIGHT_HOME"/personal-recall.py \
      "$HINDSIGHT_HOME"/pi/personal-memory.ts \
      "$HINDSIGHT_HOME"/personal-ext-install.json "$HINDSIGHT_HOME"/personal-ext-install.json.tmp

echo
echo "卸完了。personal 库里的数据没动——要删的话去 Hindsight 控制台或调 API。"
echo "整理清单、退役台账、去重状态和缓存也都留着（都是个人内容）。"
