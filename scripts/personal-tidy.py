#!/usr/bin/env python3
"""整理 personal 库：找出疑似不该留的记忆，先出清单；用户点头后才退役。

personal-sync.py 只往 personal 库里加，从不退役。一次性的任务要求、单个项目里的一次性
经过、重复和互相矛盾的内容会一直留着，被注入会话。这个脚本补上「整理」这一步：
审计（默认）对库只读；退役（--apply）是唯一会改库的操作，可以用 --undo 撤销。

审计分两遍，都用 reflect 的结构化输出：
  第一遍  逐条判断留不留。判断看的是「换个项目、过一段时间还用不用得上」。
  第二遍  只拿「留」的条目配对，判断哪两条重复、哪两条矛盾。要退役的条目之间
          重不重复没有意义。候选对来自 recall：拿一条的正文去查，取最靠前的几条。

审计单位是 observation（注入会话的就是这一层）。退役落在它底下的来源事实上——
Hindsight 不允许直接改 observation（400：Observations are derived and regenerate from
their sources）；退役来源事实后，observation 自动消失，或者用剩下的来源重建。

用法:
    personal-tidy.py                # 审计：只读库，写本地的状态和清单
                                      （cron 每天搬运完会自动跑一次；这里可以随时手动跑）
    personal-tidy.py --show         # 打印现有清单，不连 API
    personal-tidy.py --apply 3,5-9  # 按清单编号退役（唯一会改库的操作）
    personal-tidy.py --keep 3,5     # 按清单编号标记保留：正文不变就不再报
    personal-tidy.py --undo         # 撤销上一次 --apply

自动跑的只有审计，而且有没审过的条目才调模型；退役永远要你自己选编号。

编号规则：一条观察的正文第一次出现时分配一个编号，存进状态文件，之后不复用。
所以旧报告里的编号不会指到别的条目上；正文变了的观察算新条目，拿新编号。

同源检查：整合按标签分作用域，同一批来源事实会在多个作用域各生成一条 observation。
退役一条会连带影响同源的其它条目，所以 --apply 发现「选中的条目和没选中的有效观察
共用来源，而且不选的那条会被一起删掉」时整次拒绝，并列出需要补选的编号。

环境变量:
    HINDSIGHT_API_URL          默认 http://localhost:8919
    HINDSIGHT_PERSONAL_BANK    默认 personal
    HINDSIGHT_TIDY_STATE       状态文件（编号、判断结果、退役台账）
    HINDSIGHT_TIDY_REPORT      报告文件（markdown）
    HINDSIGHT_TIDY_BATCH       第一遍每批送审条数，默认 40
    HINDSIGHT_TIDY_DEBUG       设为 1：把每批送审内容和模型的原样返回记到状态文件旁的 .debug.log
    HINDSIGHT_CACHE_FILE       常驻层缓存；退役/撤销后让它失效并更新标记，让下次重新归纳
"""
import argparse
import concurrent.futures
import datetime
import hashlib
import json
import os
import pathlib
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

API = os.environ.get("HINDSIGHT_API_URL", "http://localhost:8919").rstrip("/")
BANK = os.environ.get("HINDSIGHT_PERSONAL_BANK", "personal")
_HOME = pathlib.Path.home() / ".hindsight"
STATE_PATH = pathlib.Path(os.environ.get("HINDSIGHT_TIDY_STATE", _HOME / "personal-tidy-state.json"))
REPORT_PATH = pathlib.Path(os.environ.get("HINDSIGHT_TIDY_REPORT", _HOME / "personal-tidy-report.md"))
CACHE_PATH = pathlib.Path(os.environ.get("HINDSIGHT_CACHE_FILE", _HOME / "personal-principles.json"))
try:
    BATCH = max(1, int(os.environ.get("HINDSIGHT_TIDY_BATCH", "40")))
except ValueError:
    BATCH = 40
PAIR_BATCH = 40         # 第二遍每批送审多少对
NEIGHBORS = 5           # 每条观察带几个相近条目来配对
REFLECT_TIMEOUT = 300   # 40 条一批实测 45 秒；留足余量


class ApiError(Exception):
    pass


class UsageError(Exception):
    pass


# ---------------------------------------------------------------- api

def _request(method, path, body=None, timeout=60):
    data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
    req = urllib.request.Request(API + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        raise ApiError("HTTP %s %s %s: %s" % (
            e.code, method, path, e.read().decode("utf-8", "replace")[:300]))
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise ApiError("%s %s: %s" % (method, path, e))


def q(s):
    return urllib.parse.quote(s, safe="")


def bank_path(suffix=""):
    return "/v1/default/banks/" + q(BANK) + suffix


def list_memories(fact_type):
    """分页取某一类里 state=valid 的全部记忆。按响应里的 total 翻页，不假设单页上限。"""
    out, offset = [], 0
    while True:
        d = _request("GET", bank_path("/memories/list")
                     + "?type=%s&state=valid&limit=500&offset=%d" % (fact_type, offset))
        items = d.get("items") or []
        out.extend(items)
        offset += len(items)
        if not items or offset >= int(d.get("total") or 0):
            return out


def collect():
    """当前有效的 observation，和它们底下有效的来源事实。"""
    return list_memories("observation"), list_memories("world") + list_memories("experience")


def neighbors(text, self_id, known_ids):
    """用 recall 找相近的观察：拿这条的正文去查，去掉它自己，取最靠前的几条。
    超时会重试一次；还不行就返回 None，这一条的关系留到下次再找。"""
    d = None
    for attempt in (1, 2):
        try:
            d = _request("POST", bank_path("/memories/recall"),
                         {"query": text or "", "types": ["observation"], "prefer_observations": True})
            break
        except ApiError as e:
            if attempt == 2:
                print("  recall 失败，这条的关系下次再找：%s" % e, file=sys.stderr)
                return None
            time.sleep(1)
    out = []
    for m in d.get("results") or []:
        mid = m.get("id")
        if mid == self_id or mid not in known_ids:
            continue
        if any(mid == x[0] for x in out):
            continue
        out.append((mid, (m.get("text") or "").strip()))
        if len(out) >= NEIGHBORS:
            break
    return out


# ---------------------------------------------------------------- local files

def text_hash(text):
    return hashlib.sha1((text or "").strip().encode("utf-8")).hexdigest()


def pair_key(a, b):
    return "|".join(sorted((a, b)))


def now_iso():
    return datetime.datetime.now().astimezone().replace(microsecond=0).isoformat()


def today():
    return datetime.date.today().isoformat()


def write_private(path, text):
    """0600 + 临时文件再 rename：里面是个人记忆，中断也不留半个文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    os.chmod(str(tmp), 0o600)
    os.replace(str(tmp), str(path))
    os.chmod(str(path), 0o600)


def new_state():
    return {"schema": 2, "next_n": 1, "items": {}, "pairs": {}, "ledger": []}


def load_state():
    """状态坏了就报错退出：判断结果可以重审，但带着坏文件继续跑会乱编号、丢退役台账。"""
    if not STATE_PATH.exists():
        return new_state()
    try:
        s = json.loads(STATE_PATH.read_text())
    except (OSError, ValueError) as e:
        raise UsageError("状态文件 %s 读不了（%s）。它存着编号和退役台账，先修好或挪走再跑。"
                         % (STATE_PATH, e))
    if (not isinstance(s, dict) or not isinstance(s.get("items"), dict)
            or not isinstance(s.get("ledger"), list)):
        raise UsageError("状态文件 %s 格式不对。它存着编号和退役台账，先修好或挪走再跑。" % STATE_PATH)
    s.setdefault("pairs", {})
    nums = [e.get("n", 0) for e in s["items"].values() if isinstance(e, dict)]
    s["next_n"] = max(int(s.get("next_n") or 1), 1 + max(nums or [0]))
    return s


def save_state(state):
    write_private(STATE_PATH, json.dumps(state, ensure_ascii=False, indent=1))


def drop_cache():
    """先换 epoch 让在途刷新丢弃旧结果，再写不含旧文本的失效占位。

    任何本地文件异常都吞掉（尽力退回删旧缓存），绝不阻断随后退役/撤销台账的落盘。
    """
    epoch_path = CACHE_PATH.with_name(CACHE_PATH.name + ".epoch")
    epoch_tmp = epoch_path.with_name("%s.%d.tmp" % (epoch_path.name, os.getpid()))
    cache_tmp = CACHE_PATH.with_name("%s.%d.tmp" % (CACHE_PATH.name, os.getpid()))
    try:
        CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        epoch_tmp.write_text(os.urandom(8).hex())
        os.chmod(str(epoch_tmp), 0o600)
        os.replace(str(epoch_tmp), str(epoch_path))
        cache_tmp.write_text(json.dumps(
            {"generated_at": 0, "text": "", "invalidated": True}, ensure_ascii=False))
        os.chmod(str(cache_tmp), 0o600)
        os.replace(str(cache_tmp), str(CACHE_PATH))
    except Exception:
        try:
            CACHE_PATH.unlink()
        except Exception:
            pass
    finally:
        for tmp in (epoch_tmp, cache_tmp):
            try:
                if tmp.exists():
                    tmp.unlink()
            except Exception:
                pass


def track(state, obs):
    """给每条有效观察的正文登记编号，见过的沿用原编号。返回 {正文哈希: [observation, ...]}。"""
    by_hash = {}
    for o in obs:
        h = text_hash(o.get("text"))
        by_hash.setdefault(h, []).append(o)
        if h not in state["items"]:
            state["items"][h] = {"n": state["next_n"], "judged": False}
            state["next_n"] += 1
    return by_hash


def numbered(state):
    return {e["n"]: h for h, e in state["items"].items()}


# ---------------------------------------------------------------- judge

REFLECT_OPTIONS = {
    "budget": "low",
    "fact_types": ["observation"],
    "exclude_mental_models": True,
    "reflect_search_observations_max_tokens": 1200,
}

SCHEMA_KEEP = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "n": {"type": "integer"},
                    "keep": {"type": "boolean"},
                    "reason": {"type": "string"},
                },
                "required": ["n", "keep"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["items"],
    "additionalProperties": False,
}

PROMPT_KEEP = (
    "下面是一个「关于用户本人」的跨项目记忆库里的条目，每条有编号。请逐条判断它该不该留。\n\n"
    "这个库的用途：让 AI 在以后任何项目里都按用户希望的方式工作。\n\n"
    "keep=true（留）：换个项目、过一段时间还用得上。包括沟通偏好、做事原则、长期习惯、"
    "用户的角色、团队、常用工具、环境约束；也包括只在某类活动里用得上、但跨项目长期成立的规则"
    "（例如「做课程类交付时要一次生成齐」）。\n"
    "keep=false（不留）：只对当时那件事、那个项目有效。包括某次会话的具体任务要求"
    "（如「本次只读，不要 commit」）、某个项目里的一次性决定或经过（某个文件怎么改、某次调查查到了什么）、"
    "会过期的事实状态（某工具此刻的版本号、现在在跑什么）。\n"
    "判断看的是以后还用不用得上，不是话题是什么。\n\n"
    "每一条都要有一个结果，不要遗漏。reason 不超过 30 个字，写判断依据。\n\n"
    "【待判断条目】\n"
)

SCHEMA_PAIRS = {
    "type": "object",
    "properties": {
        "pairs": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "n": {"type": "integer"},
                    "relation": {"type": "string", "enum": ["duplicate", "conflict", "none"]},
                    "note": {"type": "string"},
                },
                "required": ["n", "relation"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["pairs"],
    "additionalProperties": False,
}

PROMPT_PAIRS = (
    "下面是一个「关于用户本人」的跨项目记忆库里的条目，两两成对，每对有编号。请逐对判断甲、乙两条的关系。\n\n"
    "duplicate：两条讲的是同一件事、同一个要求，可以互相替代，留一条就够。只是话题相近"
    "（比如都关于测试、都关于回复风格），或者一条比另一条多带了细节，都不算。\n"
    "conflict：两条对同一件事提出了不能同时成立的要求。如果是先后两个阶段分别提的要求、"
    "针对不同情况的不同做法、或者一条是另一条的补充，都不算。\n"
    "none：以上都不是，或者拿不准。拿不准一律选 none。\n\n"
    "每一对都要有一个结果，不要遗漏。note 不超过 30 个字，写依据。\n\n"
    "【待判断的条目对】\n"
)


def debug_log(text):
    """HINDSIGHT_TIDY_DEBUG=1 时，把每批送审的内容和模型的原样返回追加到状态文件旁的 .debug.log。
    用来查「为什么这条被判成不留 / 这两条为什么算重复」。"""
    if os.environ.get("HINDSIGHT_TIDY_DEBUG") != "1":
        return
    p = STATE_PATH.with_name(STATE_PATH.name + ".debug.log")
    write_private(p, (p.read_text() if p.exists() else "") + text.rstrip() + "\n\n")


def _reflect(prompt, max_tokens, schema, marker):
    """调一次 reflect，取出结构化结果。"""
    d = _request("POST", bank_path("/reflect"), dict(REFLECT_OPTIONS, **{
        "query": prompt,
        "max_tokens": max_tokens,
        "response_schema": schema,
    }), timeout=REFLECT_TIMEOUT)
    out = d.get("structured_output")
    debug_log("=== 送审 ===\n%s\n=== 模型返回（%s）===\n%s" % (
        prompt.split(marker, 1)[-1].strip(), now_iso(),
        json.dumps(out if out is not None else d, ensure_ascii=False, indent=1)))
    if not isinstance(out, dict) or d.get("structured_output_error"):
        raise ApiError("reflect 没有给出结构化结果：%s" % d.get("structured_output_error"))
    return out, d.get("usage") or {}


def _valid_row(it, limit):
    """返回序号（从 0 数）；这一行不合法就返回 None。"""
    if not isinstance(it, dict):
        return None
    n = it.get("n")
    if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= limit:
        return None
    return n - 1


def parse_verdicts(out, hashes):
    """把模型返回对回条目。序号越界、重号、keep 不是布尔的丢弃。
    返回 ({哈希: {keep, reason}}, 丢弃条数)。没被提到的条目不会出现在结果里。"""
    verdicts, dropped = {}, 0
    for it in out.get("items") or []:
        i = _valid_row(it, len(hashes))
        reason = it.get("reason") if isinstance(it, dict) else None
        if i is None or hashes[i] in verdicts or not isinstance(it.get("keep"), bool):
            dropped += 1
            continue
        verdicts[hashes[i]] = {"keep": it["keep"],
                               "reason": reason.strip()[:200] if isinstance(reason, str) else ""}
    return verdicts, dropped


def parse_pairs(out, keys):
    """把模型返回对回条目对。序号越界、重号、关系不在三个选项里的丢弃。
    返回 ({键: {rel, note}}, 丢弃条数)。"""
    judged, dropped = {}, 0
    for it in out.get("pairs") or []:
        i = _valid_row(it, len(keys))
        rel, note = (it.get("relation"), it.get("note")) if isinstance(it, dict) else (None, None)
        if i is None or keys[i] in judged or rel not in ("duplicate", "conflict", "none"):
            dropped += 1
            continue
        judged[keys[i]] = {"rel": rel, "note": note.strip()[:200] if isinstance(note, str) else ""}
    return judged, dropped


def judge_keep(batch):
    """第一遍。batch: [(哈希, 正文)]。返回 ({哈希: {keep, reason}}, 丢弃条数, usage)。"""
    prompt = PROMPT_KEEP + "\n".join("%d. %s" % (i, text) for i, (_, text) in enumerate(batch, 1))
    out, used = _reflect(prompt, 300 + 90 * len(batch), SCHEMA_KEEP, "【待判断条目】")
    verdicts, dropped = parse_verdicts(out, [h for h, _ in batch])
    return verdicts, dropped, used


def judge_pairs(pairs, by_hash):
    """第二遍。pairs: [(哈希甲, 哈希乙)]。返回 ({键: {rel, note}}, 丢弃条数, usage)。"""
    lines = ["%d. 甲：%s\n   乙：%s" % (i, by_hash[a][0].get("text") or "", by_hash[b][0].get("text") or "")
             for i, (a, b) in enumerate(pairs, 1)]
    out, used = _reflect(PROMPT_PAIRS + "\n".join(lines), 300 + 80 * len(pairs), SCHEMA_PAIRS, "【待判断的条目对】")
    judged, dropped = parse_pairs(out, [pair_key(a, b) for a, b in pairs])
    return judged, dropped, used


# ---------------------------------------------------------------- report

def source_label(fact):
    tags = fact.get("tags") or []
    doc = str(fact.get("document_id") or "")
    if "source:personal-sync" in tags:
        frm = next((t[5:] for t in tags if t.startswith("from:")), "")
        return "搬运自 %s" % (frm or doc or "未记录的库")
    if "source:file-library" in tags:
        return "记忆文件库 %s" % doc if doc else "记忆文件库"
    return doc or "来源未记录"


def sibling_map(by_hash):
    """同源：共用来源事实的观察。返回 {哈希: {同源的其它哈希}}。"""
    users = {}
    for h, os_ in by_hash.items():
        for o in os_:
            for s in o.get("source_memory_ids") or []:
                users.setdefault(s, set()).add(h)
    sib = {h: set() for h in by_hash}
    for hs in users.values():
        if len(hs) > 1:
            for h in hs:
                sib[h] |= hs - {h}
    return sib


def resurrected_facts(state, facts):
    """退役台账里的事实又是有效状态，或者它所在的片段被重新抽取出了新事实。
    返回 {事实 id: 说明}。"""
    retired_hash, retired_doc = {}, {}
    for b in state["ledger"]:
        if b.get("undone_at"):
            continue
        for e in b.get("entries") or []:
            for f in e.get("facts") or []:
                retired_hash[f.get("hash")] = e.get("n")
                if f.get("document_id"):
                    retired_doc[f["document_id"]] = e.get("n")
    out = {}
    for f in facts:
        h = text_hash(f.get("text"))
        doc = str(f.get("document_id") or "")
        if h in retired_hash:
            out[f["id"]] = "退役过（#%s），现在又是有效状态" % retired_hash[h]
        elif doc and doc in retired_doc:
            out[f["id"]] = "来自退役过的片段（#%s），重新抽取后新出现" % retired_doc[doc]
    return out


def write_report(state, obs, facts):
    items = state["items"]
    by_hash = {}
    for o in obs:
        by_hash.setdefault(text_hash(o.get("text")), []).append(o)
    fact_by_id = {f.get("id"): f for f in facts}
    sib = sibling_map(by_hash)

    def num(h):
        return "#%d" % items[h]["n"]

    def shown(h):
        return bool(items[h].get("judged")) and not items[h].get("user_keep")

    def order(h):
        return items[h]["n"] if h in items else 0

    def sources(h):
        """这条观察用到的来源事实，和各自的来源说明。"""
        srcs, labels = [], []
        for o in by_hash[h]:
            for s in o.get("source_memory_ids") or []:
                if s not in srcs:
                    srcs.append(s)
                lab = source_label(fact_by_id.get(s) or {})
                if lab not in labels:
                    labels.append(lab)
        return srcs, labels

    def entry(h, note=None):
        e = items[h]
        lines = ["- **%s** %s" % (num(h), by_hash[h][0].get("text") or "")]
        if e.get("reason"):
            lines.append("  - 理由：%s" % e["reason"])
        if note:
            lines.append("  - %s" % note)
        srcs, labels = sources(h)
        if len(labels) > 1:
            lines.append("  - 来源：%s" % "；".join(labels))   # 只有一个来源时，小组标题已经写了
        others = sorted([x for x in sib[h] if x in items], key=order)
        if others:
            lines.append("  - 同源：%s（来自同样的原始记录，要退役得一起选）"
                         % " ".join(num(x) for x in others))
        if len(srcs) > 1:
            lines.append("  - 由 %d 条原始记录合并而成，退役会一起退役：" % len(srcs))
            for i, s in enumerate(srcs, 1):
                lines.append("    %d) %s" % (i, (fact_by_id.get(s) or {}).get("text") or ""))
        return lines

    drop = sorted([h for h in by_hash if h in items and shown(h) and not items[h].get("keep")], key=order)
    by_src = {}                       # 按来源分组，条数多的在前：方便整组扫
    for h in drop:
        by_src.setdefault((sources(h)[1] or ["来源未记录"])[0], []).append(h)
    pairs = {"dup": {}, "conflict": {}}
    for key, p in state["pairs"].items():
        a, b = key.split("|", 1)
        if p.get("rel") not in ("duplicate", "conflict"):
            continue
        if not all(h in by_hash and h in items and shown(h) for h in (a, b)):
            continue
        pairs["dup" if p["rel"] == "duplicate" else "conflict"][tuple(sorted((a, b), key=order))] = p.get("note")
    groups, seen = [], set()          # 用户标记保留的不再列出来
    for h in sorted(by_hash, key=order):
        if h in seen or not sib[h] or items[h].get("user_keep"):
            continue
        comp, queue = [], [h]
        seen.add(h)
        while queue:
            x = queue.pop()
            comp.append(x)
            for y in sib[x]:
                if y not in seen and not items[y].get("user_keep"):
                    seen.add(y)
                    queue.append(y)
        if len(comp) > 1:
            groups.append(sorted(comp, key=order))

    out = ["# 个人记忆整理清单", "",
           "生成于 %s。这是候选清单，不是结论：判断由模型做出，退役前请自己过一眼。" % now_iso(),
           "确认退役：`personal-tidy.py --apply 编号`；确认要留：`--keep 编号`；退错了：`--undo`。"]

    out += ["", "## 1. 建议退役（%d 条）" % len(drop), "",
            "换个项目、过一段时间还用不上的：一次性的任务要求、单个项目里的一次性经过、会过期的事实状态。"]
    if not drop:
        out += ["", "（没有）"]
    for label in sorted(by_src, key=lambda x: (-len(by_src[x]), x)):
        out += ["", "### %s（%d 条）" % (label, len(by_src[label]))]
        for h in by_src[label]:
            out += entry(h)

    titles = {
        "dup": ("重复", "两条可以互相替代，留一条就够。要退役哪条就选哪个编号。"),
        "conflict": ("互相矛盾", "两条说法不一致，不能同时成立。哪条算数由你定：库里的时间不可靠，脚本不判断先后。"),
    }
    for i, kind in enumerate(("dup", "conflict"), 2):
        ps = sorted(pairs[kind], key=lambda p: min(order(p[0]), order(p[1])))
        out += ["", "## %d. %s（%d 组）" % (i, titles[kind][0], len(ps)), "", titles[kind][1]]
        if not ps:
            out += ["", "（没有）"]
        for a, b in ps:
            note = pairs[kind][(a, b)]
            out.append("- %s 和 %s %s" % (num(a), num(b), "重复" if kind == "dup" else "矛盾"))
            for x in (a, b):
                out.append("  - %s %s" % (num(x), (by_hash[x][0].get("text") or "")[:90]))
            if note:
                out.append("  - 说明：%s" % note)

    out += ["", "## 4. 同源重复（%d 组，仅供参考）" % len(groups), "",
            "这些条目来自同样的原始记录：整合按标签分作用域，同一批来源事实会在多个作用域各生成一条观察。",
            "重复是结构性的，不是抽取出错。要退役其中一条，得把同组的编号一起选上。"]
    if not groups:
        out += ["", "（没有）"]
    for g in groups:
        sigs = {tuple(sorted(o.get("source_memory_ids") or [])) for h in g for o in by_hash[h]}
        out.append("- %s%s：%s" % (" ".join(num(h) for h in g),
                                  "（来源完全相同）" if len(sigs) == 1 else "（部分来源相同）",
                                  (by_hash[g[0]][0].get("text") or "")[:60]))

    back = resurrected_facts(state, facts)
    back_obs = sorted([h for h in by_hash
                       if any(s in back for o in by_hash[h] for s in (o.get("source_memory_ids") or []))],
                      key=order)
    out += ["", "## 5. 退役过又出现（%d 条）" % len(back_obs), "",
            "退役过的原始记录又回到了有效状态，多半是片段被重新搬运或文件被重新导入。要再退役就选编号。"]
    if not back_obs:
        out += ["", "（没有）"]
    for h in back_obs:
        notes = sorted({back[s] for o in by_hash[h] for s in (o.get("source_memory_ids") or []) if s in back})
        out += entry(h, "；".join(notes))
    for fid, why in sorted(back.items()):
        if not any(fid in (o.get("source_memory_ids") or []) for o in obs):
            text = ((fact_by_id.get(fid) or {}).get("text") or "")[:80]
            out.append("- （没有对应观察的原始记录）%s：%s" % (text, why))
    out.append("")
    write_private(REPORT_PATH, "\n".join(out))
    return {"drop": len(drop), "dup": len(pairs["dup"]), "conflict": len(pairs["conflict"]),
            "groups": len(groups), "back": len(back_obs)}


def refresh(state):
    """库变了之后重新拉一遍、刷新报告。只读库，不调模型。"""
    obs, facts = collect()
    track(state, obs)
    write_report(state, obs, facts)
    save_state(state)


# ---------------------------------------------------------------- audit

def judge_relations(state, by_hash, id_hash, add_usage):
    """第二遍：只看「留」的条目之间哪两条重复、哪两条矛盾。
    每条只找一次相近条目；以后新来的条目会带着它和老条目配对，所以老条目不用重找。
    返回没判成的条目对数。"""
    items = state["items"]
    sib = sibling_map(by_hash)
    kept = [h for h in by_hash if items[h].get("keep") and not items[h].get("user_keep")]
    keep_set = set(kept)
    todo = [h for h in kept if not items[h].get("rel_done")]
    todo.sort(key=lambda x: items[x]["n"])
    cands, seen = [], set()
    if todo:
        known_ids = set(id_hash)
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
            futs = {ex.submit(neighbors, by_hash[h][0].get("text"), by_hash[h][0].get("id"), known_ids): h
                    for h in todo}
            for f in concurrent.futures.as_completed(futs):
                h = futs[f]
                try:
                    nbrs = f.result()
                except Exception as e:      # neighbors 已经吃过 ApiError；这里兜住意外
                    print("  找相近条目出错，这条下次再找：%s" % e, file=sys.stderr)
                    nbrs = None
                if nbrs is None:
                    continue
                items[h]["rel_done"] = True
                for nid, _ in nbrs:
                    ph = id_hash.get(nid)
                    if not ph or ph == h or ph not in keep_set or ph in sib[h]:
                        continue
                    key = pair_key(h, ph)
                    if key not in state["pairs"] and key not in seen:
                        seen.add(key)
                        cands.append((h, ph))
        save_state(state)
    cands.sort(key=lambda p: min(items[p[0]]["n"], items[p[1]]["n"]))
    left = []
    for i in range(0, len(cands), PAIR_BATCH):
        chunk = cands[i:i + PAIR_BATCH]
        try:
            judged, dropped, used = judge_pairs(chunk, by_hash)
        except ApiError as e:
            left += chunk
            print("  一批 %d 对没判成，下次再判：%s" % (len(chunk), e), file=sys.stderr)
            continue
        add_usage(used)
        for key, v in judged.items():
            state["pairs"][key] = dict(v, at=now_iso())
        save_state(state)      # 每批落盘：中途失败，已判的不丢
        miss = [p for p in chunk if pair_key(*p) not in judged]
        left += miss
        print("  一批 %d 对：判出 %d 对，没返回 %d 对，格式不对丢弃 %d 条"
              % (len(chunk), len(judged), len(miss), dropped))
    unfound = sum(1 for h in kept if not items[h].get("rel_done"))
    return len(left) + unfound


def audit():
    state = load_state()
    obs, facts = collect()
    if not obs:
        print("personal 库里没有有效的 observation，没什么可整理。")
        return 0
    by_hash = track(state, obs)
    id_hash = {o.get("id"): text_hash(o.get("text")) for o in obs}
    items = state["items"]
    save_state(state)      # 编号先落盘
    usage = {"input_tokens": 0, "output_tokens": 0, "cached_tokens": 0}

    def add_usage(used):
        for k in usage:
            usage[k] += int(used.get(k) or 0)

    todo = [(h, by_hash[h][0].get("text") or "") for h in by_hash if not items[h].get("judged")]
    todo.sort(key=lambda t: items[t[0]]["n"])
    print("有效观察 %d 条，其中没审过的 %d 条" % (len(obs), len(todo)))
    pending = todo
    for size in (BATCH, max(1, BATCH // 2)):     # 第一遍没返回的，拆小批再试一次
        if not pending:
            break
        left = []
        for i in range(0, len(pending), size):
            chunk = pending[i:i + size]
            try:
                verdicts, dropped, used = judge_keep(chunk)
            except ApiError as e:
                left += chunk
                print("  一批 %d 条没审成，稍后重试：%s" % (len(chunk), e), file=sys.stderr)
                continue
            add_usage(used)
            for h, v in verdicts.items():
                items[h].update(v, judged=True, at=now_iso())
            save_state(state)      # 每批落盘：中途失败，已审的不丢
            miss = [t for t in chunk if t[0] not in verdicts]
            left += miss
            print("  一批 %d 条：审出 %d 条，没返回 %d 条，格式不对丢弃 %d 条"
                  % (len(chunk), len(verdicts), len(miss), dropped))
        pending = left

    pairs_left = 0
    if pending:
        print("还有 %d 条没判出留不留，这轮不做配对。" % len(pending))
    else:
        pairs_left = judge_relations(state, by_hash, id_hash, add_usage)

    counts = write_report(state, obs, facts)
    judged_now = len(todo) - len(pending)
    keep_n = sum(1 for h, _ in todo if items[h].get("judged") and items[h].get("keep"))
    print("第一遍：本次审了 %d 条，留 %d，不留 %d，没审成 %d" % (judged_now, keep_n, judged_now - keep_n, len(pending)))
    print("报告：%s" % REPORT_PATH)
    print("  建议退役 %d 条 · 重复 %d 组 · 互相矛盾 %d 组 · 同源重复 %d 组 · 退役过又出现 %d 条"
          % (counts["drop"], counts["dup"], counts["conflict"], counts["groups"], counts["back"]))
    print("  用掉的 token：输入 %d（其中缓存 %d），输出 %d"
          % (usage["input_tokens"], usage["cached_tokens"], usage["output_tokens"]))
    print("确认后退役：python3 %s --apply 编号    确认要留：--keep 编号    退错了：--undo"
          % pathlib.Path(__file__).name)
    return 1 if pending or pairs_left else 0


# ---------------------------------------------------------------- retire / keep / undo

def parse_numbers(s):
    out = []
    for part in s.replace("，", ",").split(","):
        part = part.strip().lstrip("#＃")
        if not part:
            continue
        m = re.match(r"^(\d+)(?:\s*-\s*(\d+))?$", part)
        if not m:
            raise UsageError("看不懂的编号：%r。用 3,5-9 这样的写法。" % part)
        a, b = int(m.group(1)), int(m.group(2) or m.group(1))
        out += list(range(min(a, b), max(a, b) + 1))
    if not out:
        raise UsageError("没有给编号。")
    return sorted(set(out))


def apply(numbers):
    state = load_state()
    items = state["items"]
    by_n = numbered(state)
    unknown = [n for n in numbers if n not in by_n]
    if unknown:
        raise UsageError("报告里没有这些编号：%s" % ", ".join("#%d" % n for n in unknown))
    obs, facts = collect()
    track(state, obs)
    present = {}
    for o in obs:
        present.setdefault(text_hash(o.get("text")), []).append(o)

    sel, absent, no_source = [], [], []
    for n in numbers:
        h = by_n[n]
        if h not in present:
            absent.append(n)
        for o in present.get(h, []):
            (no_source if not o.get("source_memory_ids") else sel).append(o)
    if absent:
        print("这些编号的内容已经不在有效观察里（可能退役过了，或者正文变了、拿了新编号）：%s"
              % ", ".join("#%d" % n for n in absent))
    if no_source:
        print("这些观察没有来源记录，退不了：%s" % " ".join(
            "#%d" % n for n in numbers
            if by_n[n] in present and not present[by_n[n]][0].get("source_memory_ids")))
    if not sel:
        print("没有退役任何东西。")
        return 1

    sel_ids = {o["id"] for o in sel}
    source_set = {s for o in sel for s in (o.get("source_memory_ids") or [])}
    must_add, rebuilt = [], []
    for o in obs:
        if o["id"] in sel_ids:
            continue
        mine = set(o.get("source_memory_ids") or [])
        if not mine & source_set:
            continue
        (must_add if mine <= source_set else rebuilt).append(o)
    if must_add:
        extra = sorted({items[text_hash(o.get("text"))]["n"] for o in must_add})
        print("没有退役任何东西。选中的条目和下面这些来自同样的原始记录，单独退役会把它们一起删掉：")
        for o in must_add:
            print("  #%d %s" % (items[text_hash(o.get("text"))]["n"], (o.get("text") or "")[:60]))
        print("确认一起退役的话，改成：--apply %s"
              % ",".join(str(n) for n in sorted(set(numbers) | set(extra))))
        return 2
    if rebuilt:
        print("注意：%d 条没选中的同源观察会用剩下的原始记录重建，内容保留，编号可能会变：%s"
              % (len(rebuilt), " ".join("#%d" % items[text_hash(o.get("text"))]["n"] for o in rebuilt)))

    reason = "personal-tidy: 用户 %s 确认退役（编号 %s）" % (today(), ",".join(str(n) for n in numbers))
    fact_by_id = {f.get("id"): f for f in facts}
    done, failed = [], []
    for fid in sorted(source_set):
        try:
            _request("PATCH", bank_path("/memories/" + q(fid)), {"state": "invalidated", "reason": reason})
            done.append(fid)
        except ApiError as e:
            failed.append((fid, str(e)))
    if done:
        entries = []
        for n in numbers:
            h = by_n[n]
            if h not in present:
                continue
            fids = sorted({s for o in present[h] for s in (o.get("source_memory_ids") or []) if s in done})
            entries.append({"n": n, "text": present[h][0].get("text") or "",
                            "facts": [{"id": fid,
                                       "hash": text_hash((fact_by_id.get(fid) or {}).get("text")),
                                       "document_id": str((fact_by_id.get(fid) or {}).get("document_id") or "")}
                                      for fid in fids]})
        state["ledger"].append({"at": now_iso(), "numbers": numbers, "entries": entries})
        drop_cache()
    print("退役了 %d 条原始记录，对应观察 %d 条（编号 %s）。撤销：--undo"
          % (len(done), len(sel), ",".join(str(n) for n in numbers)))
    for fid, err in failed:
        print("  退役失败 %s：%s" % (fid, err), file=sys.stderr)
    refresh(state)
    return 1 if failed else 0


def keep(numbers):
    state = load_state()
    by_n = numbered(state)
    missing = [n for n in numbers if n not in by_n]
    if missing:
        raise UsageError("报告里没有这些编号：%s" % ", ".join("#%d" % n for n in missing))
    for n in numbers:
        state["items"][by_n[n]].update(user_keep=True, keep_at=now_iso())
    refresh(state)
    print("已标记保留：%s。正文不变就不再报；正文变了会当成新条目重新审。"
          % " ".join("#%d" % n for n in numbers))
    return 0


def undo():
    state = load_state()
    done = [b for b in state["ledger"] if not b.get("undone_at")]
    if not done:
        print("没有可撤销的退役。")
        return 1
    batch = done[-1]
    ok, failed = 0, []
    for fid in sorted({f["id"] for e in batch.get("entries") or [] for f in e.get("facts") or []}):
        try:
            _request("PATCH", bank_path("/memories/" + q(fid)), {"state": "valid"})
            ok += 1
        except ApiError as e:
            failed.append((fid, str(e)))
    batch["undone_at"] = now_iso()
    drop_cache()
    print("已撤销 %s 那次退役（编号 %s）：恢复 %d 条原始记录。"
          % (batch.get("at"), ",".join(str(n) for n in batch.get("numbers") or []), ok))
    for fid, err in failed:
        print("  恢复失败 %s：%s" % (fid, err), file=sys.stderr)
    refresh(state)
    return 1 if failed else 0


def show():
    if not REPORT_PATH.exists():
        print("还没有报告。先跑一次审计：python3 %s" % pathlib.Path(__file__).name)
        return 1
    print(REPORT_PATH.read_text().rstrip())
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="整理 personal 库：先出清单，用户点头后才退役。")
    ap.add_argument("--apply", metavar="N", help="按报告编号退役，如 3,5-9。唯一会改库的操作，可用 --undo 撤销")
    ap.add_argument("--keep", metavar="N", help="按报告编号标记保留：正文不变就不再报")
    ap.add_argument("--undo", action="store_true", help="撤销上一次 --apply")
    ap.add_argument("--show", action="store_true", help="打印现有报告，不连 API")
    args = ap.parse_args(argv)
    if sum(1 for x in (args.apply, args.keep, args.undo, args.show) if x) > 1:
        ap.error("--apply / --keep / --undo / --show 一次只能用一个")
    try:
        if args.show:
            return show()
        if args.undo:
            return undo()
        if args.keep:
            return keep(parse_numbers(args.keep))
        if args.apply:
            return apply(parse_numbers(args.apply))
        return audit()
    except UsageError as e:
        print(e, file=sys.stderr)
        return 2
    except ApiError as e:
        print("Hindsight API 调用失败：%s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
