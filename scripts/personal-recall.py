#!/usr/bin/env python3
"""UserPromptSubmit 按需层：拿用户这句话去 personal 库 recall，只注入真正相关的。

常驻层（personal-inject.py）只放通用沟通与协作原则；具体活动的原则（写 PPT、排查问题、
做分享…）按需查——用户这句话跟哪条记忆真的相关，就注入哪条。

用 final 分数卡阈值：实测真相关的第一名 > 0.5，不相关的 < 0.07，阈值默认 0.15。
recall 是秒级检索，不调 LLM 推理。

从 stdin 读 hook 的 JSON（需要 prompt 字段），输出 hookSpecificOutput.additionalContext。

环境变量:
    HINDSIGHT_API_URL            默认 http://localhost:8919
    HINDSIGHT_PERSONAL_BANK      默认 personal
    HINDSIGHT_RECALL_THRESHOLD   默认 0.15
    HINDSIGHT_RECALL_MAX         默认 5
"""
import json
import os
import sys
import urllib.parse
import urllib.request

API = os.environ.get("HINDSIGHT_API_URL", "http://localhost:8919").rstrip("/")
BANK = os.environ.get("HINDSIGHT_PERSONAL_BANK", "personal")
THRESHOLD = float(os.environ.get("HINDSIGHT_RECALL_THRESHOLD", "0.15"))
MAX_ITEMS = int(os.environ.get("HINDSIGHT_RECALL_MAX", "5"))


def recall(query):
    body = json.dumps({"query": query, "types": ["observation"], "prefer_observations": True},
                      ensure_ascii=False).encode()
    req = urllib.request.Request(f"{API}/v1/default/banks/{urllib.parse.quote(BANK, safe='')}/memories/recall",
                                 data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.load(r).get("results", [])


def main():
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return
    query = (payload.get("prompt") or payload.get("text") or "").strip()
    if len(query) < 4:
        return  # 太短没有检索价值

    try:
        results = recall(query)
    except Exception:
        return  # 记忆服务不可用：不注入，不打断会话

    hits = [m for m in results if (m.get("scores") or {}).get("final", 0) >= THRESHOLD][:MAX_ITEMS]
    if not hits:
        return  # 没有真正相关的：不注入

    lines = ["〈个人记忆 · 按需召回〉", "",
             f"用户这句话跟下面这些已确认的原则相关（相关度 ≥ {THRESHOLD}）：", ""]
    for m in hits:
        lines.append(f"- {(m.get('text') or '').strip()}")
    lines += ["", "依据：Hindsight personal 库 recall 检索，按相关度过滤。"]

    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": payload.get("hook_event_name", "UserPromptSubmit"),
        "additionalContext": "\n".join(lines),
    }}, ensure_ascii=False))
    sys.stdout.flush()


if __name__ == "__main__":
    main()
