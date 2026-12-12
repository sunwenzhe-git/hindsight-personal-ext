#!/usr/bin/env python3
"""把各仓库库里带 personal:* 标签的记忆所在的原文片段，搬进 personal 库重新抽取。

仓库库的 entity_labels 负责「发现哪些内容是个人的」；personal 库用自己的
retain_mission 重新抽取，负责「抽准、抽细」。搬运的是 chunk 原文，不是已经
揉过的 fact 文本——揉过的文本重抽也拆不开。

用法:
    personal-sync.py                      # dry-run，只列出要搬什么
    personal-sync.py --apply              # 真搬
    personal-sync.py --apply --bank coding-agent::v3

环境变量:
    HINDSIGHT_API_URL        默认 http://localhost:8919
    HINDSIGHT_PERSONAL_BANK  默认 personal
    HINDSIGHT_REPO_BANKS     逗号分隔的仓库库 id；不设则必须用 --bank 指定
    HINDSIGHT_STATE_FILE     去重状态文件路径
"""
import argparse
import json
import os
import pathlib
import sys
import urllib.parse
import urllib.request

API = os.environ.get("HINDSIGHT_API_URL", "http://localhost:8919").rstrip("/")
PERSONAL_BANK = os.environ.get("HINDSIGHT_PERSONAL_BANK", "personal")
STATE_PATH = pathlib.Path(os.environ.get(
    "HINDSIGHT_STATE_FILE", pathlib.Path.home() / ".hindsight" / "personal-sync-state.json"))

PERSONAL_VALUES = ["纠正", "拍板", "偏好", "表态", "新事实", "踩坑", "差值"]
PERSONAL_TAGS = [f"personal:{v}" for v in PERSONAL_VALUES]

DEFAULT_BANKS = [b.strip() for b in os.environ.get("HINDSIGHT_REPO_BANKS", "").split(",") if b.strip()]


def api_get(path, params=None):
    url = f"{API}{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params, doseq=True)
    with urllib.request.urlopen(url, timeout=60) as r:
        return json.load(r)


def api_post(path, body):
    data = json.dumps(body, ensure_ascii=False).encode()
    req = urllib.request.Request(f"{API}{path}", data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=180) as r:
        return json.load(r)


def q(bank):
    return urllib.parse.quote(bank, safe="")


def list_personal_memories(bank):
    """只取带任一 personal 标签的记忆，分页拿全。

    tags_match 必须用 any_strict：any 会把没打标签的记忆一起返回。
    """
    out, offset = [], 0
    while True:
        d = api_get(f"/v1/default/banks/{q(bank)}/memories/list",
                    {"tags": PERSONAL_TAGS, "tags_match": "any_strict", "limit": 1000, "offset": offset})
        items = d if isinstance(d, list) else (d.get("memories") or d.get("items") or [])
        out.extend(items)
        if len(items) < 1000:
            break
        offset += 1000
    return out


def load_state():
    """状态文件坏了就停。当成「从没搬过」继续跑，会把搬过的片段全部重搬——
    personal-tidy.py 退役过的记忆也会跟着回来。"""
    if not STATE_PATH.exists():
        return {"done": {}}
    try:
        state = json.loads(STATE_PATH.read_text())
    except (OSError, ValueError) as e:
        print(f"去重状态 {STATE_PATH} 读不了（{e}）。停在这里：继续跑会把搬过的片段全部重搬，"
              "退役过的记忆也会回来。先修好或挪走这个文件再跑。", file=sys.stderr)
        sys.exit(1)
    stop = (f"去重状态 {STATE_PATH} 格式不对（应是一个含 done 的 JSON 对象）。"
            "停在这里：继续跑会把搬过的片段全部重搬。先修好或挪走这个文件再跑。")
    if not isinstance(state, dict):
        print(stop, file=sys.stderr)
        sys.exit(1)
    state.setdefault("done", {})
    if not isinstance(state["done"], dict):
        print(stop, file=sys.stderr)
        sys.exit(1)
    return state


def save_state(state):
    """原子写：先写临时文件再替换，中断也不会留下半个文件。"""
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_name(STATE_PATH.name + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1))
    os.replace(tmp, STATE_PATH)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="真搬；默认只 dry-run")
    ap.add_argument("--bank", action="append", help="仓库库 id，可重复")
    args = ap.parse_args()
    banks = args.bank or DEFAULT_BANKS
    if not banks:
        print("没有指定仓库库。用 --bank <id>（可重复）或设 HINDSIGHT_REPO_BANKS=id1,id2。",
              file=sys.stderr)
        sys.exit(2)

    state = load_state()
    planned, skipped = [], 0

    for bank in banks:
        try:
            mems = list_personal_memories(bank)
        except Exception as e:
            print(f"[{bank}] 读取失败: {e}", file=sys.stderr)
            continue

        by_chunk = {}
        for m in mems:
            cid = m.get("chunk_id")
            if cid:
                by_chunk.setdefault(cid, []).append(m)

        print(f"[{bank}] 带 personal 标签的记忆 {len(mems)} 条，分布在 {len(by_chunk)} 个原文片段")

        for cid, ms in by_chunk.items():
            key = f"{bank}::{cid}"
            if key in state["done"]:
                skipped += 1
                continue
            try:
                chunk = api_get(f"/v1/default/chunks/{urllib.parse.quote(cid, safe='')}")
            except Exception as e:
                print(f"  chunk {cid[:12]}… 读取失败: {e}", file=sys.stderr)
                continue
            tags = sorted({t for m in ms for t in (m.get("tags") or []) if t.startswith("personal:")})
            planned.append({"bank": bank, "chunk_id": cid, "text": chunk.get("chunk_text", ""),
                            "tags": tags, "key": key})

    print(f"\n待搬 {len(planned)} 个片段，已搬过跳过 {skipped} 个")
    for p in planned:
        print(f"\n--- {p['bank']} / chunk {p['chunk_id'][:12]}…  标签 {p['tags']}")
        print("    " + p["text"][:300].replace("\n", "\n    "))

    if not args.apply:
        print("\n（dry-run，未写入。加 --apply 真搬）")
        return

    moved = 0
    for p in planned:
        item = {
            "content": p["text"],
            "context": (
                "conversation between the user and you (the coding agent): user turns are the user's own words, "
                "decisions, corrections and preferences; assistant turns are the agent's actions and claims and must "
                f"never be attributed to the user. Extract only what the USER said. Source bank: {p['bank']}."
            ),
            "document_id": f"personal-sync-{p['bank']}-{p['chunk_id']}",
            "tags": [f"from:{p['bank']}", "source:personal-sync"],
        }
        try:
            api_post(f"/v1/default/banks/{q(PERSONAL_BANK)}/memories", {"items": [item], "async": False})
        except Exception as e:
            print(f"写入失败 {p['key']}: {e}", file=sys.stderr)
            continue
        state["done"][p["key"]] = True
        moved += 1

    save_state(state)
    print(f"\n已搬 {moved} 个片段进 {PERSONAL_BANK} 库")


if __name__ == "__main__":
    main()
