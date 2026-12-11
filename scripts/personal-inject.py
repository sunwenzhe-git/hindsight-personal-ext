#!/usr/bin/env python3
"""SessionStart 常驻层：让 Hindsight 的 reflect 把 personal 库里的事件归纳成通用原则句。

personal 库存的是事件（由 personal-sync.py 每天从各仓库库搬运）；直接注入事件没用，
reflect 会多轮检索 + 推理，把它们归纳成原则。reflect 每次十几秒且要调 LLM，
所以每天只算一次，结果存缓存，开场直接读。

API 不可用时用旧缓存；连缓存都没有就静默退出——记忆挂掉不能挡住会话。

环境变量:
    HINDSIGHT_API_URL         默认 http://localhost:8919
    HINDSIGHT_PERSONAL_BANK   默认 personal
    HINDSIGHT_CACHE_FILE      缓存文件路径
    HINDSIGHT_RESIDENT_QUERY  覆盖归纳用的提问
"""
import json
import os
import pathlib
import sys
import time
import urllib.parse
import urllib.request

API = os.environ.get("HINDSIGHT_API_URL", "http://localhost:8919").rstrip("/")
BANK = os.environ.get("HINDSIGHT_PERSONAL_BANK", "personal")
CACHE = pathlib.Path(os.environ.get(
    "HINDSIGHT_CACHE_FILE", pathlib.Path.home() / ".hindsight" / "personal-principles.json"))
MAX_AGE = 24 * 3600

QUERY = os.environ.get("HINDSIGHT_RESIDENT_QUERY") or (
    "这位用户在沟通和协作方式上的通用原则是什么？只归纳影响每一次回复的原则——"
    "怎么说话、怎么提问、怎么推进、怎么表达。排除只在特定活动（写 PPT、做分享、排查问题、"
    "做课程、写文档）里才用到的原则，那些由按需层处理。每条一句话，不要复述事件经过。"
)


def reflect():
    body = json.dumps({"query": QUERY, "max_tokens": 1500}, ensure_ascii=False).encode()
    req = urllib.request.Request(f"{API}/v1/default/banks/{urllib.parse.quote(BANK, safe='')}/reflect",
                                 data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.load(r).get("text", "")


def load_cache():
    if not CACHE.exists():
        return None
    try:
        return json.loads(CACHE.read_text())
    except Exception:
        return None


def main():
    event = sys.argv[1] if len(sys.argv) > 1 else "SessionStart"
    cache = load_cache()
    fresh = cache and (time.time() - cache.get("generated_at", 0)) < MAX_AGE

    if fresh:
        text = cache["text"]
        note = f"缓存，生成于 {time.strftime('%Y-%m-%d %H:%M', time.localtime(cache['generated_at']))}"
    else:
        try:
            text = reflect()
            CACHE.parent.mkdir(parents=True, exist_ok=True)
            CACHE.write_text(json.dumps({"generated_at": time.time(), "text": text}, ensure_ascii=False))
            note = "本次新生成"
        except Exception:
            if not cache:
                return  # 没缓存又连不上：静默退出
            text, note = cache["text"], "reflect 不可用，用旧缓存"

    if not text.strip():
        return

    context = "\n".join([
        "〈个人记忆 · Hindsight personal 库〉", "",
        f"下面是关于这位用户的可照做原则（reflect 从 personal 库归纳，{note}）。",
        "这些是用户已经表达过的东西——照着做，不要重新问他一遍；与当前任务无关的不用提。", "",
        text.strip(), "",
        "依据：personal 库由各仓库库的对话自动抽取、每天整合；本段由 Hindsight reflect 归纳。",
    ])

    print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": context}},
                     ensure_ascii=False))
    sys.stdout.flush()


if __name__ == "__main__":
    main()
