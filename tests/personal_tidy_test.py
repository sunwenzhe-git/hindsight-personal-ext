#!/usr/bin/env python3
"""personal-tidy.py、personal-inject.py、personal-sync.py 和 cron 行的行为测试。

不连真实 Hindsight：进程里起一个假 API，记录脚本发来的每一次请求。
重点验证「不该改库的时候，一次写请求都没有」。

运行: python3 tests/personal_tidy_test.py   （由 tests/check.sh 调起）
"""
import contextlib
import fcntl
import http.server
import importlib.util
import io
import json
import os
import pathlib
import re
import shutil
import shlex
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.parse

sys.dont_write_bytecode = True    # 不在 scripts/ 下留 __pycache__（那个目录会被打进 npm 包）

ROOT = pathlib.Path(__file__).resolve().parent.parent
BANK = None


class FakeBank:
    """最小假库。观察在来源全部失效时消失，部分失效时用剩下的来源重建——
    和真库 1.3.2 实测的行为一致。"""

    def __init__(self):
        self.facts = {}        # id -> dict
        self.obs = []          # [dict(id, text, source_memory_ids)]
        self.archived = {}     # 来源全失效而被移走的观察，撤销时恢复
        self.requests = []     # (method, path, body)
        self.patches = []      # (事实 id, body)
        self.reflect_calls = 0
        self.fail_reflect_at = ()      # 第几次 reflect 调用返回 500（从 1 数）
        self.on_reflect = None         # 回调（第几次调用），用来在调用当场检查外部状态
        self.dropped_once = False
        self.recall_fail = False       # recall 一律返回 500
        self.page = 2                  # list 接口每页最多返回几条，逼脚本翻页
        self.resident_text = "通用原则甲"   # personal-inject 常驻归纳专用响应，不影响整理断言
        self.resident_code = 200
        self.resident_gate = None          # 非 None 时 handler 等它放行（模拟慢 LLM）
        self.resident_calls = 0

    def add(self, fid, text, doc, tags, ftype="world"):
        self.facts[fid] = {"id": fid, "type": ftype, "text": text, "document_id": doc,
                           "tags": tags, "state": "valid"}

    def observe(self, oid, text, sources):
        self.obs.append({"id": oid, "text": text, "source_memory_ids": list(sources)})

    def patch(self, fid, body):
        self.patches.append((fid, dict(body)))
        if fid not in self.facts:
            return 404, {"detail": "not found"}
        state = body.get("state")
        self.facts[fid]["state"] = state
        if state == "invalidated":
            keep = []
            for o in self.obs:
                left = [s for s in o["source_memory_ids"] if self.facts[s]["state"] == "valid"]
                if not left:
                    self.archived.setdefault(o["text"], []).append(o)
                elif len(left) != len(o["source_memory_ids"]):
                    keep.append({"id": o["id"] + "-r", "source_memory_ids": left,
                                 "text": "[重建] " + " ｜ ".join(self.facts[s]["text"] for s in left)})
                else:
                    keep.append(o)
            self.obs = keep
        elif state == "valid":
            back = [t for t, os_ in self.archived.items()
                    if all(self.facts[s]["state"] == "valid" for s in os_[0]["source_memory_ids"])]
            for t in back:
                self.obs += self.archived.pop(t)
        return 200, {}


def core(text):
    """去掉观察前面的作用域标记，只看合并前的第一段。"""
    text = re.sub(r"^\[[A-Za-z]\] |^\[重建\] ", "", text)
    return text.split(" ｜ ")[0]


def related(a, b):
    """假库里「算相近」的规则：开头六个字相同，或者两条都带「冲突」标记。"""
    return core(a)[:6] == core(b)[:6] or ("冲突" in a and "冲突" in b)


def recall(query):
    res = []
    for o in BANK.obs:
        if o["text"] == query:
            score = 1.0
        else:
            score = 0.8 if related(o["text"], query) else 0.05
        res.append({"id": o["id"], "text": o["text"], "scores": {"final": score}})
    res.sort(key=lambda r: -r["scores"]["final"])
    return res


def reflect(body):
    query = body.get("query") or ""
    if "通用原则是什么" in query:
        BANK.resident_calls += 1
        if BANK.resident_gate is not None:
            BANK.resident_gate.wait(timeout=15)
        return BANK.resident_code, {"text": BANK.resident_text}
    BANK.reflect_calls += 1
    if BANK.on_reflect:
        BANK.on_reflect(BANK.reflect_calls)
    if BANK.reflect_calls in BANK.fail_reflect_at:
        return 500, {"detail": "stub: reflect failed"}
    usage = {"input_tokens": 100, "output_tokens": 10, "cached_tokens": 50}
    if "【待判断的条目对】" in query:                      # 第二遍：成对判断关系
        pairs = []
        for m in re.finditer(r"^(\d+)\. 甲：(.*)\n   乙：(.*)$", query.split("【待判断的条目对】", 1)[1], re.M):
            a, b = m.group(2), m.group(3)
            if "冲突" in a and "冲突" in b:
                rel = "conflict"
            else:
                rel = "duplicate" if core(a) == core(b) else "none"
            pairs.append({"n": int(m.group(1)), "relation": rel, "note": "stub"})
        return 200, {"text": "ok", "structured_output": {"pairs": pairs}, "usage": usage}
    rows = [(int(m.group(1)), m.group(2))           # 第一遍：逐条判断留不留
            for m in re.finditer(r"^(\d+)\. (.*)$", query.split("【待判断条目】", 1)[1], re.M)]
    out = []
    for n, text in rows:
        if "漏答" in text and not BANK.dropped_once:
            BANK.dropped_once = True          # 第一次不返回这条，看脚本会不会重试
            continue
        out.append({"n": n, "keep": not core(text).startswith(("用户要求", "一次性要求")),
                    "reason": "stub"})
    return 200, {"text": "ok", "structured_output": {"items": out}, "usage": usage}


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        BANK.requests.append(("GET", u.path, None))
        if not re.match(r"^/v1/default/banks/[^/]+/memories/list$", u.path):
            return self._send(404, {"detail": "stub: no route"})
        qs = urllib.parse.parse_qs(u.query)
        typ = (qs.get("type") or [""])[0]
        off = int((qs.get("offset") or ["0"])[0])
        lim = min(int((qs.get("limit") or ["100"])[0]), BANK.page)
        if typ == "observation":
            pool = list(BANK.obs)
        else:
            pool = [f for f in BANK.facts.values() if f["type"] == typ and f["state"] == "valid"]
        self._send(200, {"items": pool[off:off + lim], "total": len(pool), "limit": lim, "offset": off})

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        body = self._body()
        BANK.requests.append(("POST", u.path, body))
        if u.path.endswith("/memories/recall"):
            if BANK.recall_fail:
                return self._send(500, {"detail": "stub: recall failed"})
            return self._send(200, {"results": recall(body.get("query") or "")})
        if u.path.endswith("/reflect"):
            return self._send(*reflect(body))
        self._send(404, {"detail": "stub: no route"})

    def do_PATCH(self):
        u = urllib.parse.urlparse(self.path)
        body = self._body()
        BANK.requests.append(("PATCH", u.path, body))
        m = re.match(r"^/v1/default/banks/[^/]+/memories/(.+)$", u.path)
        if not m:
            return self._send(404, {"detail": "stub: no route"})
        self._send(*BANK.patch(urllib.parse.unquote(m.group(1)), body))


def load(script, env):
    """按给定环境变量加载 scripts/<script>.py。脚本在 import 时读环境变量，所以先设再加载。"""
    os.environ.update(env)
    spec = importlib.util.spec_from_file_location(script.replace("-", "_"),
                                                  str(ROOT / "scripts" / (script + ".py")))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Base(unittest.TestCase):
    def setUp(self):
        global BANK
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="hpe-tidy-test-"))
        self.procs = []
        self.bank = BANK = FakeBank()
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        url = "http://127.0.0.1:%d" % self.srv.server_address[1]
        self.tidy = load("personal-tidy", {
            "HINDSIGHT_API_URL": url,
            "HINDSIGHT_PERSONAL_BANK": "personal",
            "HINDSIGHT_TIDY_STATE": str(self.tmp / "state.json"),
            "HINDSIGHT_TIDY_REPORT": str(self.tmp / "report.md"),
            "HINDSIGHT_CACHE_FILE": str(self.tmp / "cache.json"),
            "HINDSIGHT_TIDY_BATCH": "3",
        })
        (self.tmp / "cache.json").write_text("{}")
        self.sync = load("personal-sync", {"HINDSIGHT_API_URL": url,
                                           "HINDSIGHT_STATE_FILE": str(self.tmp / "sync.json")})

    def tearDown(self):
        if self.bank.resident_gate is not None:
            self.bank.resident_gate.set()
        for p in self.procs:
            if p.poll() is None:
                p.terminate()
        for p in self.procs:
            try:
                p.wait(timeout=5)
            except Exception:
                p.kill()
        self.srv.shutdown()
        self.srv.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def seed(self):
        """两条同源观察（来源完全相同）、一条合并观察（部分来源相同）、一条第一次不返回的、
        一对不同来源的重复、一对互相矛盾的。编号按加入顺序：O1=1 … O7=9，O9=10，O10=11。"""
        b = self.bank
        b.add("F1", "用户要求本次只做只读调查，不要 commit", "personal-sync-coding-agent::x-c1",
              ["from:coding-agent::x", "source:personal-sync"])
        b.observe("O1", "[A] 用户要求本次只做只读调查，不要 commit", ["F1"])
        b.observe("O1b", "[B] 用户要求本次只做只读调查，不要 commit", ["F1"])
        b.add("F2", "用户：回复要用大白话", "用户偏好与背景/沟通", ["source:file-library"])
        b.observe("O2", "[A] 用户：回复要用大白话", ["F2"])
        b.add("F3", "用户要求新增 update.sh", "personal-sync-coding-agent::x-c2",
              ["from:coding-agent::x", "source:personal-sync"])
        b.observe("O3", "[A] 用户要求新增 update.sh", ["F3"])
        b.add("F4", "用户：列表要用编号", "用户偏好与背景/沟通", ["source:file-library"])
        b.observe("O4", "[A] 用户：列表要用编号", ["F4"])
        b.observe("O3m", "[B] 用户要求新增 update.sh ｜ 用户：列表要用编号", ["F3", "F4"])
        b.add("F5", "一次性要求：这条第一次不返回，漏答", "d5", [])
        b.observe("O5", "[A] 一次性要求：这条第一次不返回，漏答", ["F5"])
        b.add("F6", "用户要求帮我改一下这段文案", "d6", [], ftype="experience")
        b.observe("O6", "[A] 用户要求帮我改一下这段文案", ["F6"])
        b.add("F7", "用户：回复要用大白话", "filelib-facts/沟通.md", ["source:file-library"])
        b.observe("O7", "[C] 用户：回复要用大白话", ["F7"])
        b.add("F9", "冲突甲：回复不超过三句话", "d9", [])
        b.observe("O9", "[A] 冲突甲：回复不超过三句话", ["F9"])
        b.add("F10", "冲突乙：回复要尽量长", "d10", [])
        b.observe("O10", "[B] 冲突乙：回复要尽量长", ["F10"])

    def run_mode(self, *argv):
        """跑脚本的命令行入口，返回 (退出码, 输出)。"""
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = self.tidy.main(list(argv))
        return code, out.getvalue()

    def state(self):
        return json.loads((self.tmp / "state.json").read_text())

    def num(self, text):
        return self.state()["items"][self.tidy.text_hash(text)]["n"]

    def report(self):
        return (self.tmp / "report.md").read_text()

    def patched(self):
        return [fid for fid, _ in self.bank.patches]


class AuditTest(Base):
    def test_audit_never_changes_the_bank(self):
        self.seed()
        code, out = self.run_mode()
        self.assertEqual(code, 0, out)
        self.assertEqual(self.bank.patches, [])
        writes = [m for m, _, _ in self.bank.requests if m != "GET"]
        self.assertEqual(writes, ["POST"] * len(writes), out)   # 只读库、召回、归纳三种请求
        self.assertTrue(all(p.endswith(("/memories/list", "/memories/recall", "/reflect"))
                            for _, p, _ in self.bank.requests))

    def test_audit_records_verdicts_numbers_and_report(self):
        self.seed()
        code, out = self.run_mode()
        self.assertEqual(code, 0, out)
        items = self.state()["items"]
        self.assertEqual(len(items), 11)                        # 11 条不同的正文
        self.assertEqual(sorted(e["n"] for e in items.values()), list(range(1, 12)))
        self.assertTrue(all(e["judged"] for e in items.values()))
        self.assertTrue(items[self.tidy.text_hash("[A] 用户：回复要用大白话")]["keep"])
        self.assertFalse(items[self.tidy.text_hash("[A] 用户要求帮我改一下这段文案")]["keep"])
        report = self.report()
        self.assertIn("## 1. 建议退役（6 条）", report)
        self.assertIn("## 2. 重复（1 组）", report)              # O2 和 O7：不同来源的重复
        self.assertIn("- #3 和 #9 重复", report)
        self.assertIn("## 3. 互相矛盾（1 组）", report)          # O9 和 O10
        self.assertIn("- #10 和 #11 矛盾", report)
        self.assertIn("## 4. 同源重复（2 组，仅供参考）", report)  # O1/O1b、O3/O4/O3m
        self.assertIn("搬运自 coding-agent::x", report)
        self.assertIn("记忆文件库 用户偏好与背景/沟通", report)
        self.assertIn("由 2 条原始记录合并而成", report)
        self.assertIn("用掉的 token", out)

    def real_pairs(self):
        """模型判出来的真关系（去掉「都不是」）。"""
        return [p for p in self.state()["pairs"].values() if p["rel"] != "none"]

    def test_relations_are_judged_once_and_only_between_kept_items(self):
        self.seed()
        self.run_mode()
        state = self.state()
        self.assertTrue(state["pairs"])                         # 相近的都送审
        self.assertEqual(sorted(p["rel"] for p in self.real_pairs()), ["conflict", "duplicate"])
        for key in state["pairs"].keys():
            a, b = key.split("|")
            self.assertTrue(state["items"][a]["keep"] and state["items"][b]["keep"], key)
        for h, e in state["items"].items():
            self.assertEqual(bool(e.get("rel_done")), bool(e["keep"]), h)
        calls = self.bank.reflect_calls
        self.assertEqual(self.run_mode()[0], 0)                 # 没有新条目：不再调模型
        self.assertEqual(self.bank.reflect_calls, calls)
        self.bank.add("F11", "用户：回复要用大白话", "d11", [])      # 新来一条重复的
        self.bank.observe("O11", "[D] 用户：回复要用大白话", ["F11"])
        self.run_mode()
        self.assertEqual(self.bank.reflect_calls, calls + 2)     # 判一次留不留 + 一批配对
        self.assertEqual(sorted(p["rel"] for p in self.real_pairs()), ["conflict", "duplicate"] * 1 + ["duplicate"] * 2)
        self.assertIn("## 2. 重复（3 组）", self.report())

    def test_recall_failure_leaves_relations_for_next_time(self):
        self.seed()
        self.bank.recall_fail = True
        code, out = self.run_mode()
        self.assertEqual(code, 1, out)                          # 留不留判完了，但配对没做成
        self.assertEqual(self.state()["pairs"], {})
        self.assertIn("## 1. 建议退役（6 条）", self.report())
        self.bank.recall_fail = False
        code, out = self.run_mode()
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.real_pairs()), 2)             # 这一次补上，留不留不用重判
        self.assertEqual(self.bank.reflect_calls, 5 + 1)

    def test_local_files_are_private(self):
        self.seed()
        self.run_mode()
        for name in ("state.json", "report.md"):
            mode = stat.S_IMODE(os.stat(str(self.tmp / name)).st_mode)
            self.assertEqual(mode, 0o600, name)

    def test_missing_rows_are_retried_in_a_smaller_batch(self):
        self.seed()
        code, out = self.run_mode()
        self.assertEqual(code, 0, out)
        self.assertTrue(self.state()["items"][self.tidy.text_hash("[A] 一次性要求：这条第一次不返回，漏答")]["judged"])
        self.assertEqual(self.bank.reflect_calls, 6)            # 判留不留 4 批 + 补审 1 次 + 配对 1 批

    def test_state_is_saved_after_each_batch(self):
        self.seed()
        seen = {}

        def at_call(call_no):
            if call_no == 2:
                seen["state"] = (self.tmp / "state.json").read_text()

        self.bank.on_reflect = at_call
        self.bank.fail_reflect_at = (2,)
        code, out = self.run_mode()
        self.assertEqual(code, 0, out)                          # 失败的那批在第二遍补审
        judged = [e for e in json.loads(seen["state"])["items"].values() if e.get("judged")]
        self.assertEqual(len(judged), 3)                        # 第 2 批调用时，第 1 批已经落盘
        self.assertTrue(all(e["judged"] for e in self.state()["items"].values()))

    def test_failed_batches_leave_exit_code_and_no_report_claims(self):
        self.seed()
        self.bank.fail_reflect_at = tuple(range(1, 40))
        code, out = self.run_mode()
        self.assertEqual(code, 1)
        self.assertEqual(self.bank.patches, [])
        self.assertIn("没审成 11", out)
        self.assertIn("这轮不做配对", out)
        report = self.report()
        self.assertIn("## 1. 建议退役（0 条）", report)
        self.assertIn("## 2. 重复（0 组）", report)

    def test_numbers_are_stable_and_never_reused(self):
        self.seed()
        self.run_mode()
        before = {h: e["n"] for h, e in self.state()["items"].items()}
        self.bank.add("F8", "用户：新来的一条", "d8", [])
        self.bank.observe("O8", "[A] 用户：新来的一条", ["F8"])
        code, out = self.run_mode()
        self.assertEqual(code, 0, out)
        after = {h: e["n"] for h, e in self.state()["items"].items()}
        self.assertEqual({h: after[h] for h in before}, before)
        self.assertEqual(self.num("[A] 用户：新来的一条"), 12)

    def test_broken_state_file_stops_before_touching_the_bank(self):
        self.seed()
        (self.tmp / "state.json").write_text("{not json")
        code, out = self.run_mode()
        self.assertEqual(code, 2)
        self.assertIn("先修好或挪走", out)
        self.assertEqual(self.bank.requests, [])

    def test_show(self):
        code, out = self.run_mode("--show")
        self.assertEqual(code, 1)
        self.seed()
        self.run_mode()
        code, out = self.run_mode("--show")
        self.assertEqual(code, 0)
        self.assertIn("个人记忆整理清单", out)
        self.assertEqual(self.bank.patches, [])

    def test_modes_are_mutually_exclusive(self):
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as cm:
                self.tidy.main(["--apply", "1", "--undo"])
        self.assertEqual(cm.exception.code, 2)


class ApplyTest(Base):
    def test_apply_invalidates_only_the_source_facts(self):
        self.seed()
        self.run_mode()
        n6 = self.num("[A] 用户要求帮我改一下这段文案")
        code, out = self.run_mode("--apply", str(n6))
        self.assertEqual(code, 0, out)
        self.assertEqual(self.patched(), ["F6"])
        body = self.bank.patches[0][1]
        self.assertEqual(body["state"], "invalidated")
        self.assertIn("personal-tidy", body["reason"])
        self.assertIn("编号 %d" % n6, body["reason"])
        self.assertEqual(self.bank.facts["F6"]["state"], "invalidated")
        self.assertNotIn("O6", [o["id"] for o in self.bank.obs])
        self.assertEqual(self.bank.facts["F1"]["state"], "valid")
        cached = json.loads((self.tmp / "cache.json").read_text())
        self.assertTrue(cached.get("invalidated"))      # 旧缓存失效且不留旧原则文本，下次重新归纳
        self.assertFalse(cached.get("text"))
        ledger = self.state()["ledger"]
        self.assertEqual(len(ledger), 1)
        self.assertEqual(ledger[0]["entries"][0]["facts"][0]["id"], "F6")
        self.assertNotIn("用户要求帮我改一下这段文案", self.report().split("## 2.")[0])

    def test_apply_refuses_when_an_unselected_sibling_would_be_deleted(self):
        self.seed()
        self.run_mode()
        n1 = self.num("[A] 用户要求本次只做只读调查，不要 commit")
        n1b = self.num("[B] 用户要求本次只做只读调查，不要 commit")
        code, out = self.run_mode("--apply", str(n1))
        self.assertEqual(code, 2)
        self.assertEqual(self.bank.patches, [])
        self.assertIn("--apply %d,%d" % (n1, n1b), out)
        self.assertIn("一起删掉", out)
        code, out = self.run_mode("--apply", "%d,%d" % (n1, n1b))   # 整组一起选才退役
        self.assertEqual(code, 0, out)
        self.assertEqual(self.patched(), ["F1"])
        self.assertEqual([o for o in self.bank.obs if "F1" in o["source_memory_ids"]], [])

    def test_apply_keeps_a_partly_shared_sibling_and_says_so(self):
        self.seed()
        self.run_mode()
        n3 = self.num("[A] 用户要求新增 update.sh")
        code, out = self.run_mode("--apply", str(n3))
        self.assertEqual(code, 0, out)
        self.assertEqual(self.patched(), ["F3"])
        merged = [o for o in self.bank.obs if o["id"].startswith("O3m")]
        self.assertEqual(len(merged), 1)                        # 合并的那条还在，只剩 F4
        self.assertEqual(merged[0]["source_memory_ids"], ["F4"])
        self.assertIn("O4", [o["id"] for o in self.bank.obs])   # 没被选中的另一条原样保留
        self.assertIn("注意：1 条没选中的同源观察", out)
        code, out = self.run_mode("--apply", str(n3))           # 旧编号不再指向任何有效观察
        self.assertEqual(code, 1)
        self.assertEqual(self.patched(), ["F3"])                # 没有新的写请求
        self.assertIn("已经不在有效观察里", out)

    def test_apply_rejects_unknown_or_malformed_numbers(self):
        self.seed()
        self.run_mode()
        code, out = self.run_mode("--apply", "999")
        self.assertEqual(code, 2)
        self.assertIn("没有这些编号", out)
        code, out = self.run_mode("--apply", "abc")
        self.assertEqual(code, 2)
        self.assertIn("看不懂的编号", out)
        self.assertEqual(self.bank.patches, [])
        self.assertEqual(self.patched(), [])

    def test_undo_restores_applies_one_at_a_time(self):
        self.seed()
        self.run_mode()
        n2 = self.num("[A] 用户：回复要用大白话")
        n6 = self.num("[A] 用户要求帮我改一下这段文案")
        self.run_mode("--apply", str(n6))
        self.run_mode("--apply", str(n2))
        self.assertEqual(self.patched(), ["F6", "F2"])
        code, out = self.run_mode("--undo")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.bank.patches[-1], ("F2", {"state": "valid"}))
        self.assertEqual(self.bank.facts["F2"]["state"], "valid")
        self.assertEqual(self.bank.facts["F6"]["state"], "invalidated")   # 只撤销最后一次
        self.assertIn("O2", [o["id"] for o in self.bank.obs])
        self.assertNotIn("O6", [o["id"] for o in self.bank.obs])
        self.assertEqual(self.run_mode("--undo")[0], 0)
        self.assertEqual(self.bank.facts["F6"]["state"], "valid")
        self.assertIn("O6", [o["id"] for o in self.bank.obs])
        code, out = self.run_mode("--undo")
        self.assertEqual(code, 1)
        self.assertIn("没有可撤销", out)

    def test_undone_batch_does_not_count_as_retired(self):
        self.seed()
        self.run_mode()
        self.run_mode("--apply", str(self.num("[A] 用户要求帮我改一下这段文案")))
        self.run_mode("--undo")
        self.run_mode()
        self.assertIn("## 5. 退役过又出现（0 条）", self.report())

    def test_retired_fact_that_comes_back_is_flagged(self):
        self.seed()
        self.run_mode()
        n6 = self.num("[A] 用户要求帮我改一下这段文案")
        self.run_mode("--apply", str(n6))
        self.bank.facts["F6"]["state"] = "valid"                # 模拟片段被重新搬运
        self.bank.observe("O6", "[A] 用户要求帮我改一下这段文案", ["F6"])
        code, out = self.run_mode()
        self.assertEqual(code, 0, out)
        self.assertIn("## 5. 退役过又出现（1 条）", self.report())
        self.assertIn("退役过（#%d），现在又是有效状态" % n6, self.report())
        self.assertEqual(self.patched(), ["F6"])                # 只报告，不自动再退役

    def test_keep_hides_the_entry(self):
        self.seed()
        self.run_mode()
        n1 = self.num("[A] 用户要求本次只做只读调查，不要 commit")
        n1b = self.num("[B] 用户要求本次只做只读调查，不要 commit")
        code, out = self.run_mode("--keep", "%d,%d" % (n1, n1b))
        self.assertEqual(code, 0, out)
        report = self.report()
        self.assertNotIn("用户要求本次只做只读调查", report)
        self.assertIn("## 1. 建议退役（4 条）", report)
        self.assertIn("## 4. 同源重复（1 组，仅供参考）", report)
        self.assertEqual(self.bank.patches, [])


class ParseTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tidy = load("personal-tidy", {"HINDSIGHT_API_URL": "http://127.0.0.1:9"})

    def test_bad_rows_are_dropped(self):
        out = {"items": [
            {"n": 1, "keep": False, "reason": " 一次性 "},
            {"n": 1, "keep": True, "reason": "重号"},
            {"n": 7, "keep": True, "reason": "序号越界"},
            {"n": True, "keep": True, "reason": "布尔当序号"},
            {"n": 2, "keep": "yes", "reason": "keep 不是布尔"},
            {"n": 3},
            "garbage",
        ]}
        verdicts, dropped = self.tidy.parse_verdicts(out, ["h1", "h2", "h3"])
        self.assertEqual(list(verdicts), ["h1"])                # 没有 keep 字段的也要丢弃
        self.assertEqual(verdicts["h1"], {"keep": False, "reason": "一次性"})
        self.assertEqual(dropped, 6)

    def test_bad_pair_rows_are_dropped(self):
        out = {"pairs": [
            {"n": 1, "relation": "duplicate", "note": " 同题 "},
            {"n": 2, "relation": "maybe", "note": "关系不在三个选项里"},
            {"n": 3, "relation": "conflict"},
            {"n": 9, "relation": "none"},
            {"n": 1, "relation": "none"},
            {"n": True, "relation": "none"},
        ]}
        judged, dropped = self.tidy.parse_pairs(out, ["k1", "k2", "k3"])
        self.assertEqual(dropped, 4)
        self.assertEqual(judged, {"k1": {"rel": "duplicate", "note": "同题"},
                                  "k3": {"rel": "conflict", "note": ""}})

    def test_parse_numbers(self):
        p = self.tidy.parse_numbers
        self.assertEqual(p("3,5-7"), [3, 5, 6, 7])
        self.assertEqual(p("#3，5"), [3, 5])
        self.assertEqual(p("7-3"), [3, 4, 5, 6, 7])
        for bad in ("abc", "", "3-", "1..2"):
            with self.assertRaises(self.tidy.UsageError, msg=bad):
                p(bad)


class AuditCacheTest(Base):
    def test_default_audit_leaves_cache_and_epoch_untouched(self):
        self.seed()
        cache = self.tmp / "cache.json"
        cache.write_text('{"generated_at": 123, "text": "别动我"}')
        epoch = pathlib.Path(str(cache) + ".epoch")
        code, out = self.run_mode()
        self.assertEqual(code, 0, out)
        self.assertEqual(cache.read_text(), '{"generated_at": 123, "text": "别动我"}')
        self.assertFalse(epoch.exists())


class CronLineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.setup_mod = load("setup", {"HINDSIGHT_API_URL": "http://127.0.0.1:9"})

    def test_line_runs_sync_then_tidy_then_preheat(self):
        with mock.patch.dict(os.environ, {"HINDSIGHT_CACHE_FILE": "/tmp/hpe-cron/c.json"}):
            line = self.setup_mod.cron_line("/usr/bin/python3", pathlib.Path("/home/u/.hindsight"), 3,
                                            ["coding-agent::a", "coding-agent::b"])
        self.assertTrue(line.startswith("0 3 * * * "), line)
        self.assertIn("--apply --bank coding-agent::a --bank coding-agent::b", line)
        i_sync = line.index("personal-sync.py")
        i_tidy = line.index("personal-tidy.py")
        i_inject = line.index("personal-inject.py")
        self.assertLess(i_sync, i_tidy)
        self.assertLess(i_tidy, i_inject)
        self.assertIn("--refresh", line[i_inject:])
        self.assertIn("personal-sync.log", line)
        self.assertIn("personal-tidy.log", line)
        self.assertIn("/tmp/hpe-cron/personal-inject.log", line)
        self.assertNotIn("%", line)                    # crontab 里 % 有特殊含义
        self.assertEqual(line.count(";"), 2)           # 同一行：装卸都按 personal-sync.py 认这一行

    def test_line_is_valid_shell_for_cron(self):
        with mock.patch.dict(os.environ, {"HINDSIGHT_CACHE_FILE": "/tmp/hpe cache/c.json"}):
            for banks in ([], ["coding-agent::a"], ["a b", "x;y"]):
                line = self.setup_mod.cron_line("/opt/py bin/python3", "/home/u/.hindsight", 23, banks)
                cmd = " ".join(line.split()[5:])           # 五个时间字段之后是交给 shell 的命令
                r = subprocess.run(["sh", "-n", "-c", cmd], capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, (line, r.stderr))
                tokens = shlex.split(cmd)
                self.assertIn("--refresh", tokens)
                self.assertIn("/tmp/hpe cache/personal-inject.log", tokens)

    def test_inject_log_path_matches_script_and_timeout_parse(self):
        for cache_env in (None, "", "/tmp/custom cache/p.json"):
            env = {"HOME": "/tmp/hpe-fake-home", "HINDSIGHT_API_URL": "http://127.0.0.1:9"}
            with mock.patch.dict(os.environ, env, clear=False):
                if cache_env is None:
                    os.environ.pop("HINDSIGHT_CACHE_FILE", None)
                else:
                    os.environ["HINDSIGHT_CACHE_FILE"] = cache_env
                inj = load("personal-inject", dict(os.environ))
                self.assertEqual(self.setup_mod._inject_log_path(), inj._log_path())
                if cache_env is None or cache_env == "":
                    self.assertEqual(inj._log_path().name, "personal-inject.log")
                    self.assertEqual(inj._log_path().parent, pathlib.Path("/tmp/hpe-fake-home/.hindsight"))

        for raw, expected in (("300", 300.0), ("600.5", 600.5), ("nan", 300.0), ("inf", 300.0),
                              ("0", 300.0), ("-1", 300.0), ("oops", 300.0)):
            with mock.patch.dict(os.environ, {"HINDSIGHT_RESIDENT_REFLECT_TIMEOUT": raw}):
                self.assertEqual(self.setup_mod._reflect_timeout_seconds(), expected)
        with mock.patch.dict(os.environ, {"HINDSIGHT_RESIDENT_REFLECT_TIMEOUT": "450"}):
            self.assertEqual(self.setup_mod._reflect_timeout_seconds(), 450.0)


class SetupPreheatTest(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="hpe-preheat-test-"))
        with mock.patch.dict(os.environ, {"HINDSIGHT_API_URL": "http://127.0.0.1:9"}, clear=False):
            self.setup_mod = load("setup", dict(os.environ))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_preheat_runs_repo_script_and_tolerates_failures(self):
        cache = self.tmp / "not-yet-dir" / "sub" / "c.json"
        env = {"HINDSIGHT_CACHE_FILE": str(cache), "HINDSIGHT_RESIDENT_REFLECT_TIMEOUT": "300"}
        log_file = cache.parent / "personal-inject.log"

        with mock.patch.dict(os.environ, env), mock.patch.object(self.setup_mod.subprocess, "run") as run:
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                self.setup_mod.preheat_cache("/py bin/python3", str(self.tmp / "hindsight"))
            self.assertEqual(err.getvalue(), "")
            args, kwargs = run.call_args
            self.assertEqual(args[0], ["/py bin/python3", str(self.setup_mod.HERE / "personal-inject.py"), "--preheat"])
            self.assertTrue(kwargs["check"])
            self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
            self.assertEqual(kwargs["timeout"], 360.0)
            self.assertEqual(kwargs["stdout"].name, str(log_file))
            self.assertTrue(log_file.parent.is_dir())

        for failure in (subprocess.CalledProcessError(1, "preheat"),
                        subprocess.TimeoutExpired("preheat", 360),
                        OSError("no exec")):
            with mock.patch.dict(os.environ, env), \
                    mock.patch.object(self.setup_mod.subprocess, "run", side_effect=failure):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    self.setup_mod.preheat_cache("/usr/bin/python3", str(self.tmp / "hindsight"))
                msg = err.getvalue()
                self.assertIn("不影响安装", msg)
                self.assertIn("--refresh", msg)
                self.assertIn(str(log_file), msg)


class InjectTest(unittest.TestCase):
    """personal-inject.py 缓存、超时、锁与后台刷新的行为测试（全部隔离在 tmp + stub API）。"""

    def setUp(self):
        global BANK
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="hpe-inject-test-"))
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.cache = self.tmp / "cache.json"
        self.log = self.tmp / "personal-inject.log"
        self.procs = []
        self.bank = BANK = FakeBank()
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = "http://127.0.0.1:%d" % self.srv.server_address[1]
        with mock.patch.dict(os.environ, {"HINDSIGHT_API_URL": self.url,
                                          "HINDSIGHT_CACHE_FILE": str(self.cache)}, clear=False):
            self.tidy = load("personal-tidy", {
                "HINDSIGHT_API_URL": self.url,
                "HINDSIGHT_PERSONAL_BANK": "personal",
                "HINDSIGHT_TIDY_STATE": str(self.tmp / "tidy-state.json"),
                "HINDSIGHT_TIDY_REPORT": str(self.tmp / "tidy-report.md"),
                "HINDSIGHT_TIDY_BATCH": "5",
                "HINDSIGHT_CACHE_FILE": str(self.cache),
            })
        self.tidy.CACHE_PATH = self.cache

    def tearDown(self):
        if self.bank.resident_gate is not None:
            self.bank.resident_gate.set()
        for p in self.procs:
            if p.poll() is None:
                p.terminate()
        for p in self.procs:
            try:
                p.wait(timeout=5)
            except Exception:
                p.kill()
            for stream in (p.stdout, p.stderr):
                if stream is not None and not stream.closed:
                    stream.close()
        self.srv.shutdown()
        self.srv.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _inject(self, **extra):
        env = {
            "HINDSIGHT_API_URL": self.url,
            "HINDSIGHT_PERSONAL_BANK": "personal",
            "HINDSIGHT_CACHE_FILE": str(self.cache),
            "HOME": str(self.home),
        }
        env.update({k: v for k, v in extra.items() if v is not None})
        with mock.patch.dict(os.environ, env, clear=False):
            os.environ.pop("HINDSIGHT_RESIDENT_REFLECT_TIMEOUT", None)
            if extra.get("HINDSIGHT_RESIDENT_REFLECT_TIMEOUT") is not None:
                os.environ["HINDSIGHT_RESIDENT_REFLECT_TIMEOUT"] = extra["HINDSIGHT_RESIDENT_REFLECT_TIMEOUT"]
            mod = load("personal-inject", env)
        mod.CACHE = self.cache
        return mod

    def _run_main(self, mod, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = mod.main(argv)
        return code, out.getvalue(), err.getvalue()

    def _child_env(self, **extra):
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.home),
            "HINDSIGHT_API_URL": self.url,
            "HINDSIGHT_CACHE_FILE": str(self.cache),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        env.update(extra)
        return env

    def _script_cmd(self, args):
        return [sys.executable, "-B", str(ROOT / "scripts" / "personal-inject.py")] + args

    def _run_script(self, args, timeout=10):
        return subprocess.run(self._script_cmd(args), input=b"", capture_output=True,
                              timeout=timeout, env=self._child_env())

    def _wait_until(self, pred, timeout=10, msg="条件超时未满足"):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if pred():
                return True
            time.sleep(0.05)
        raise AssertionError(msg)

    def _cache_text(self):
        try:
            return json.loads(self.cache.read_text()).get("text") or ""
        except Exception:
            return ""

    def _worker_marks(self):
        try:
            lines = self.log.read_text().splitlines()
        except OSError:
            return []
        return [l for l in lines if l.startswith("[worker] done") or l.startswith("[worker] failed")]

    def _write_cache(self, text="旧原则", age=90000):
        self.cache.write_text(json.dumps({"generated_at": time.time() - age, "text": text}))

    def test_reflect_timeout_default_override_and_fallback(self):
        mod = self._inject()
        timeouts = []

        def fake_urlopen(req, timeout=None):
            timeouts.append(timeout)
            return io.BytesIO(b'{"text": "ok"}')

        cases = [(None, 300.0), ("450", 450.0), ("0", 300.0), ("-5", 300.0),
                 ("abc", 300.0), ("nan", 300.0), ("inf", 300.0), ("-inf", 300.0)]
        with mock.patch.object(mod.urllib.request, "urlopen", side_effect=fake_urlopen):
            for raw, expected in cases:
                with self.subTest(raw=raw), mock.patch.dict(os.environ, clear=False):
                    if raw is None:
                        os.environ.pop("HINDSIGHT_RESIDENT_REFLECT_TIMEOUT", None)
                    else:
                        os.environ["HINDSIGHT_RESIDENT_REFLECT_TIMEOUT"] = raw
                    self.assertEqual(mod.reflect(), "ok")
                    self.assertEqual(timeouts[-1], expected)

    def test_fresh_cache_emits_without_network_or_worker(self):
        mod = self._inject()
        self._write_cache("新鲜原则", age=60)
        with mock.patch.object(mod, "reflect") as rf, mock.patch.object(mod.subprocess, "Popen") as pop:
            code, out, _ = self._run_main(mod, ["SessionStart", "--hook"])
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual(data["hookSpecificOutput"]["hookEventName"], "SessionStart")
        self.assertIn("新鲜原则", data["hookSpecificOutput"]["additionalContext"])
        rf.assert_not_called()
        pop.assert_not_called()

    def test_stale_cache_served_first_and_worker_detached(self):
        mod = self._inject()
        self._write_cache("旧原则甲", age=90000)
        for argv in (["SessionStart"], ["SessionStart", "--hook"]):
            with self.subTest(argv=argv), \
                    mock.patch.object(mod, "reflect") as rf, \
                    mock.patch.object(mod.subprocess, "Popen") as pop:
                code, out, _ = self._run_main(mod, argv)
                self.assertEqual(code, 0)
                self.assertIn("旧原则甲", json.loads(out)["hookSpecificOutput"]["additionalContext"])
                rf.assert_not_called()
                self.assertEqual(pop.call_count, 1)
                pop_args, pop_kwargs = pop.call_args
                self.assertEqual(pop_args[0][-1], "--worker")
                self.assertEqual(pop_kwargs["stdin"], subprocess.DEVNULL)
                self.assertTrue(pop_kwargs["start_new_session"])
                self.assertTrue(pop_kwargs["close_fds"])
                self.assertEqual(pop_kwargs["stdout"].name, str(self.log))
                self.assertIs(pop_kwargs["stdout"], pop_kwargs["stderr"])

        # 日志文件打不开（这里是同名目录）时退回 devnull，旧缓存照样先输出、worker 照样拉起
        if self.log.exists():
            self.log.unlink()
        self.log.mkdir()
        with mock.patch.object(mod, "reflect") as rf, mock.patch.object(mod.subprocess, "Popen") as pop:
            code, out, _ = self._run_main(mod, ["SessionStart", "--hook"])
        self.assertEqual(code, 0)
        self.assertIn("旧原则甲", out)
        rf.assert_not_called()
        self.assertEqual(pop.call_count, 1)
        self.assertEqual(pop.call_args[1]["stdout"].name, os.devnull)

    def test_missing_cache_hook_nonblocking_manual_sync(self):
        mod = self._inject()
        with mock.patch.object(mod, "reflect") as rf, \
                mock.patch.object(mod, "start_background_refresh") as bg:
            code, out, _ = self._run_main(mod, ["SessionStart", "--hook"])
            self.assertEqual((code, out), (0, ""))
            rf.assert_not_called()
            bg.assert_called_once_with()

        with mock.patch.object(mod, "reflect", return_value="手动同步生成的原则") as rf:
            code, out, _ = self._run_main(mod, ["SessionStart"])
            self.assertEqual(code, 0)
            rf.assert_called_once_with()
        self.assertIn("手动同步生成的原则", json.loads(out)["hookSpecificOutput"]["additionalContext"])
        saved = json.loads(self.cache.read_text())
        self.assertEqual(saved["text"], "手动同步生成的原则")
        self.assertIn("write_id", saved)
        self.assertFalse(list(self.tmp.glob("*.tmp")))

    def test_placeholder_and_corrupt_cache_nonblocking_in_default_mode(self):
        mod = self._inject()
        for content in ('{"generated_at": 0, "text": "", "invalidated": true}', "{broken json", "{}"):
            with self.subTest(content=content):
                self.cache.write_text(content)
                with mock.patch.object(mod, "reflect") as rf, \
                        mock.patch.object(mod.subprocess, "Popen") as pop:
                    code, out, _ = self._run_main(mod, ["SessionStart"])
                self.assertEqual((code, out), (0, ""))
                rf.assert_not_called()
                self.assertEqual(pop.call_count, 1)

    def test_preheat_refresh_worker_modes_and_exit_codes(self):
        mod = self._inject()
        self._write_cache("新鲜原则", age=10)
        with mock.patch.object(mod, "reflect") as rf:
            code, out, _ = self._run_main(mod, ["--preheat"])
            self.assertEqual((code, out), (0, ""))
            rf.assert_not_called()

        self._write_cache("过期原则", age=90000)
        with mock.patch.object(mod, "reflect", return_value="预热新原则") as rf:
            code, out, _ = self._run_main(mod, ["--preheat"])
            self.assertEqual((code, out), (0, ""))
            rf.assert_called_once_with()
        self.assertEqual(self._cache_text(), "预热新原则")

        with mock.patch.object(mod, "reflect", return_value="强制刷新原则") as rf:
            code, out, _ = self._run_main(mod, ["--refresh"])
            self.assertEqual((code, out), (0, "强制刷新原则\n"))
            rf.assert_called_once_with()

        self._write_cache("当前旧原则", age=90000)
        before = self.cache.read_bytes()
        with mock.patch.object(mod, "reflect", side_effect=RuntimeError("api down")):
            code, _, err = self._run_main(mod, ["--preheat"])
            self.assertEqual(code, 1)
            self.assertIn("预热失败", err)
            code, _, err = self._run_main(mod, ["--refresh"])
            self.assertEqual(code, 1)
            self.assertIn("刷新失败", err)
        self.assertEqual(self.cache.read_bytes(), before)

        with mock.patch.object(mod, "reflect", return_value="   "):
            self.assertEqual(self._run_main(mod, ["--refresh"])[0], 1)
            self.assertEqual(self.cache.read_bytes(), before)

        with mock.patch.object(mod, "reflect", side_effect=RuntimeError("worker err")):
            code, out, err = self._run_main(mod, ["--worker"])
        self.assertEqual((code, out), (0, ""))
        self.assertIn("[worker] failed", err)

        with self.assertRaises(SystemExit) as cm, contextlib.redirect_stderr(io.StringIO()):
            mod.main(["--hook", "--refresh"])
        self.assertEqual(cm.exception.code, 2)

    def test_singleflight_blocking_double_check_and_worker_nb(self):
        mod = self._inject()
        lock_path = pathlib.Path(str(self.cache) + ".lock")
        with open(str(lock_path), "a+") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            with mock.patch.object(mod, "reflect") as rf:
                self.assertIsNone(mod.refresh(force=False, wait=False))
                rf.assert_not_called()

            got = []
            t = threading.Thread(target=lambda: got.append(mod.refresh(force=False, wait=True)))
            t.start()
            try:
                time.sleep(0.1)
                self.assertTrue(t.is_alive())
                mod.save_cache("另一个进程刚写好的原则")
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            t.join(timeout=3)
        self.assertEqual(got, ["另一个进程刚写好的原则"])

        # reflect 抛异常时锁也会释放（force=True 确保忽略上面刚写入的新鲜缓存）
        with mock.patch.object(mod, "reflect", side_effect=[RuntimeError("x"), "恢复后的原则"]):
            with self.assertRaises(RuntimeError):
                mod.refresh(force=True, wait=True)
            self.assertEqual(mod.refresh(force=True, wait=True), "恢复后的原则")

    def test_cache_validation_and_atomic_0600_write(self):
        mod = self._inject()
        for raw in ('{}', '{"text": "   "}', '[1, 2]', 'not json'):
            self.cache.write_text(raw)
            self.assertIsNone(mod.load_cache())
        self.cache.write_text('{"generated_at": 0, "text": "", "invalidated": true}')
        self.assertIsNotNone(mod.load_cache())
        self.assertFalse(mod.cache_fresh(json.loads(self.cache.read_text())))

        now = time.time()
        for ts in (now + 100, now - 90000, True, "123", float("nan")):
            self.assertFalse(mod.cache_fresh({"generated_at": ts, "text": "x"}))
        self.assertTrue(mod.cache_fresh({"generated_at": now, "text": "x"}))

        mod.save_cache("需要保护权限的原则")
        self.assertEqual(stat.S_IMODE(self.cache.stat().st_mode), 0o600)
        self.assertFalse(list(self.tmp.glob("*.tmp")))

        before = self.cache.read_bytes()
        with mock.patch.object(mod.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                mod.save_cache("写不进去")
        self.assertEqual(self.cache.read_bytes(), before)
        self.assertFalse(list(self.tmp.glob("*.tmp")))

    def test_drop_cache_invalidates_inflight_and_survives_errors(self):
        mod = self._inject()
        epoch_path = pathlib.Path(str(self.cache) + ".epoch")
        self._write_cache("退役前的原则", age=1)
        epoch0 = epoch_path.read_text() if epoch_path.exists() else ""

        def slow_then_retire():
            self.tidy.drop_cache()
            return "基于退役前数据算出的旧结果"

        with mock.patch.object(mod, "reflect", side_effect=slow_then_retire):
            self.assertIsNone(mod.refresh(force=True, wait=True))
        self.assertTrue(self.cache.exists())
        self.assertTrue(json.loads(self.cache.read_text()).get("invalidated"))
        self.assertEqual(self._cache_text(), "")
        self.assertNotEqual(epoch_path.read_text(), epoch0)

        # save 之后才发现 epoch 变了，且文件仍归本次写入 -> 覆写成失效占位，不留文件缺失窗口
        orig_save = mod.save_cache

        def save_then_bump_epoch(text):
            wid = orig_save(text)
            epoch_path.write_text("externally-changed")
            return wid

        with mock.patch.object(mod, "reflect", return_value="必须丢弃的新文本"), \
                mock.patch.object(mod, "save_cache", side_effect=save_then_bump_epoch):
            self.assertIsNone(mod.refresh(force=True, wait=True))
        self.assertTrue(self.cache.exists())
        self.assertTrue(json.loads(self.cache.read_text()).get("invalidated"))
        self.assertNotIn("必须丢弃的新文本", self.cache.read_text())

        # drop_cache 自身遇 OSError 永不外抛（保底删缓存、清理 tmp）
        self._write_cache("旧缓存", age=1)
        with mock.patch("os.replace", side_effect=OSError("disk full")):
            self.tidy.drop_cache()
        self.assertFalse(self.cache.exists())
        self.assertFalse(list(self.tmp.glob("*.tmp")))

    def test_apply_ledger_saved_when_epoch_write_fails(self):
        def run_tidy(argv):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                return self.tidy.main(argv)

        self.bank.add("F1", "用户偏好直接给结论", "doc-ledger", [])
        self.bank.observe("O1", "[A] 用户偏好直接给结论", ["F1"])
        self.assertEqual(run_tidy([]), 0)
        st = json.loads((self.tmp / "tidy-state.json").read_text())
        n = next(iter(st["items"].values()))["n"]

        self._write_cache("未失效的旧缓存", age=1)
        self.assertEqual(run_tidy([]), 0)
        self.assertEqual(self._cache_text(), "未失效的旧缓存")
        self.assertFalse(pathlib.Path(str(self.cache) + ".epoch").exists())  # 默认 audit 不碰缓存/epoch

        real_replace = os.replace

        def fail_epoch_replace(src, dst):
            if str(dst).endswith(".epoch"):
                raise OSError("simulated epoch write failure")
            return real_replace(src, dst)

        with mock.patch("os.replace", side_effect=fail_epoch_replace):
            code = run_tidy(["--apply", str(n)])
        self.assertEqual(code, 0)
        saved = json.loads((self.tmp / "tidy-state.json").read_text())
        self.assertEqual(len(saved["ledger"]), 1)
        self.assertEqual(saved["ledger"][0]["numbers"], [n])
        self.assertEqual(self.bank.facts["F1"]["state"], "invalidated")

    def test_subprocess_manual_cold_sync_matches_issue_repro(self):
        self.bank.resident_text = "慢后端归纳出的通用原则"
        r = self._run_script(["SessionStart"], timeout=10)
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(r.stdout.decode())
        self.assertEqual(data["hookSpecificOutput"]["hookEventName"], "SessionStart")
        self.assertIn("慢后端归纳出的通用原则", data["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(self._cache_text(), "慢后端归纳出的通用原则")
        self.assertEqual(self.bank.resident_calls, 1)

        # 缓存新鲜时再次运行走缓存，不再调 reflect
        r2 = self._run_script(["SessionStart", "--hook"], timeout=5)
        self.assertEqual(r2.returncode, 0)
        self.assertIn("慢后端归纳出的通用原则", r2.stdout.decode())
        self.assertEqual(self.bank.resident_calls, 1)

    def test_subprocess_hook_cold_does_not_wait_for_reflect_or_hold_pipe(self):
        gate = threading.Event()
        self.bank.resident_gate = gate
        self.bank.resident_text = "后台慢生成的原则"
        try:
            # gate 未放行（reflect 仍在服务端阻塞）：若 worker 继承了 stdout/stderr 管道，
            # capture_output 会等管道 EOF 直到 timeout=5 超时失败。
            r = self._run_script(["SessionStart", "--hook"], timeout=5)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(r.stdout, b"")
            self._wait_until(lambda: self.bank.resident_calls >= 1, timeout=3,
                             msg="后台 worker 未在预期时间内开始 reflect")
        finally:
            gate.set()

        self._wait_until(lambda: self._cache_text() == "后台慢生成的原则", timeout=10)
        self._wait_until(lambda: len(self._worker_marks()) >= 1, timeout=5)
        self.assertTrue(all(m.startswith("[worker] done") for m in self._worker_marks()))
        self.assertEqual(self.bank.resident_calls, 1)

    def test_subprocess_concurrent_hook_workers_do_single_reflect(self):
        gate = threading.Event()
        self.bank.resident_gate = gate
        self.bank.resident_text = "单飞原则"
        procs = []
        for _ in range(4):
            p = subprocess.Popen(self._script_cmd(["SessionStart", "--hook"]),
                                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, env=self._child_env())
            self.procs.append(p)
            procs.append(p)
        for p in procs:
            self.assertEqual(p.wait(timeout=5), 0)
        try:
            self._wait_until(lambda: self.bank.resident_calls >= 1, timeout=5)
            time.sleep(0.4)  # winner 阻塞在 gate 上持锁；其余 3 个 worker 应抢锁失败直接退出
            self.assertEqual(self.bank.resident_calls, 1)
        finally:
            gate.set()

        self._wait_until(lambda: self._cache_text() == "单飞原则", timeout=10)
        self._wait_until(lambda: len(self._worker_marks()) >= 4, timeout=10)
        self.assertTrue(all(m.startswith("[worker] done") for m in self._worker_marks()))
        self.assertEqual(self.bank.resident_calls, 1)

    def test_subprocess_refresh_failure_returns_1_and_keeps_old_cache(self):
        self._write_cache("旧原则不能丢", age=10)
        before = self.cache.read_bytes()
        self.bank.resident_code = 500
        r = self._run_script(["--refresh"], timeout=10)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stdout, b"")
        self.assertTrue(r.stderr)
        self.assertEqual(self.cache.read_bytes(), before)


class SyncStateTest(Base):
    def run_sync(self):
        err = io.StringIO()
        with mock.patch.object(sys, "argv", ["personal-sync.py", "--apply", "--bank", "coding-agent::x"]), \
                contextlib.redirect_stdout(err), contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as cm:
                self.sync.main()
        return cm.exception.code, err.getvalue()

    def test_corrupt_state_stops_before_any_request(self):
        (self.tmp / "sync.json").write_text("{oops")
        code, out = self.run_sync()
        self.assertEqual(code, 1)
        self.assertIn("先修好或挪走", out)
        self.assertEqual(self.bank.requests, [])

    def test_wrong_shape_state_stops_too(self):
        (self.tmp / "sync.json").write_text("[]")
        code, out = self.run_sync()
        self.assertEqual(code, 1)
        self.assertEqual(self.bank.requests, [])

    def test_empty_object_state_is_fine(self):
        (self.tmp / "sync.json").write_text("{}")
        self.assertEqual(self.sync.load_state(), {"done": {}})

    def test_missing_state_starts_fresh(self):
        self.assertEqual(self.sync.load_state(), {"done": {}})

    def test_save_state_is_atomic_and_leaves_no_tmp_file(self):
        self.sync.save_state({"done": {"a": True}})
        self.assertEqual(json.loads((self.tmp / "sync.json").read_text()), {"done": {"a": True}})
        self.assertEqual([p.name for p in self.tmp.glob("sync.json*")], ["sync.json"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
