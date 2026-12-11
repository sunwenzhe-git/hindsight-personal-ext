#!/usr/bin/env bash
# 卸载：清掉 cron、hook、脚本。**不删 personal 库里的数据**——那是你的记忆，要删自己去控制台。
set -euo pipefail

HINDSIGHT_HOME="${HINDSIGHT_HOME:-$HOME/.hindsight}"
PYTHON="${HINDSIGHT_PYTHON:-$(command -v python3 || true)}"

echo "清 crontab…"
if crontab -l >/dev/null 2>&1; then
  crontab -l | grep -v "personal-sync.py" | crontab - || true
fi

echo "清宿主 hook…"
if [ -n "$PYTHON" ]; then
  "$PYTHON" - <<'PY'
import json, pathlib

def strip(path, needles):
    if not path.exists():
        return
    s = json.loads(path.read_text())
    changed = False

    def prune(groups):
        nonlocal changed
        for g in groups:
            before = len(g.get("hooks", []))
            g["hooks"] = [h for h in g.get("hooks", [])
                          if not any(n in json.dumps(h.get("args", [])) for n in needles)]
            changed |= len(g["hooks"]) != before

    hooks = s.get("hooks")
    if isinstance(hooks, dict):
        for ev in ("SessionStart", "UserPromptSubmit"):
            prune(hooks.get(ev, []))
        for ev in (hooks.get("events") or {}).values():
            prune(ev)
    ext = s.get("extensions")
    if isinstance(ext, list):
        kept = [e for e in ext if "personal-memory.ts" not in str(e)]
        changed |= len(kept) != len(ext)
        s["extensions"] = kept
    if changed:
        path.write_text(json.dumps(s, ensure_ascii=False, indent=2))
        print(f"  已清 {path}")

home = pathlib.Path.home()
for p in (home / ".qoder-cn" / "settings.json", home / ".claude" / "settings.json",
          home / ".zcode" / "cli" / "config.json", home / ".pi" / "agent" / "settings.json"):
    strip(p, ["personal-inject.py", "personal-recall.py", "personal-memory.ts"])
PY
fi

echo "删脚本…"
rm -f "$HINDSIGHT_HOME"/personal-sync.py "$HINDSIGHT_HOME"/personal-inject.py \
      "$HINDSIGHT_HOME"/personal-recall.py "$HINDSIGHT_HOME"/pi/personal-memory.ts

echo
echo "卸完了。personal 库里的数据没动——要删的话去 Hindsight 控制台或调 API。"
