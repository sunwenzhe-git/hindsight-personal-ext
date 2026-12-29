#!/usr/bin/env python3
"""SessionStart 常驻层：让 Hindsight 的 reflect 把 personal 库里的事件归纳成通用原则句。

personal 库存的是事件（由 personal-sync.py 每天从各仓库库搬运）；reflect 会多轮检索 + 推理，
耗时取决于 LLM 后端（快则十几秒，慢可到几分钟），所以结果缓存 24 小时并配合预热与后台刷新：
--hook（宿主 hook 用）不在前台等网络：新鲜缓存直接出，过期旧缓存先出并后台刷新，无可用文本则后台刷新、本次空输出。
默认（手动运行）只有缓存文件不存在时才前台同步 reflect；有缓存文件但过期/失效/损坏时不阻塞等待。
--preheat 尽力预热（已有刷新在跑或缓存已新鲜则不调 LLM），--refresh 强制同步重新生成。

API 不可用时尽量用旧缓存；hook 模式失败静默退出 0，不挡住会话；显式 --preheat/--refresh 失败退出码 1。

环境变量:
    HINDSIGHT_API_URL                    默认 http://localhost:8919
    HINDSIGHT_PERSONAL_BANK              默认 personal
    HINDSIGHT_CACHE_FILE                 缓存文件路径（.lock/.epoch 与 personal-inject.log 也在它旁边）
    HINDSIGHT_RESIDENT_QUERY             覆盖归纳用的提问
    HINDSIGHT_RESIDENT_REFLECT_TIMEOUT   reflect 超时秒数，默认 300（非法、非有限或 <=0 回退 300）
"""
import argparse
import fcntl
import json
import math
import os
import pathlib
import subprocess
import sys
import time
import urllib.parse
import urllib.request

API = os.environ.get("HINDSIGHT_API_URL", "http://localhost:8919").rstrip("/")
BANK = os.environ.get("HINDSIGHT_PERSONAL_BANK", "personal")
CACHE = pathlib.Path(os.environ.get("HINDSIGHT_CACHE_FILE")
                     or pathlib.Path.home() / ".hindsight" / "personal-principles.json")
MAX_AGE = 24 * 3600
TIMEOUT_DEFAULT = 300.0

QUERY = os.environ.get("HINDSIGHT_RESIDENT_QUERY") or (
    "这位用户在沟通和协作方式上的通用原则是什么？只归纳影响每一次回复的原则——"
    "怎么说话、怎么提问、怎么推进、怎么表达。排除只在特定活动（写 PPT、做分享、排查问题、"
    "做课程、写文档）里才用到的原则，那些由按需层处理。每条一句话，不要复述事件经过。"
)


def reflect_timeout():
    try:
        value = float(os.environ.get("HINDSIGHT_RESIDENT_REFLECT_TIMEOUT", str(TIMEOUT_DEFAULT)))
    except (TypeError, ValueError):
        return TIMEOUT_DEFAULT
    return value if math.isfinite(value) and value > 0 else TIMEOUT_DEFAULT


def reflect():
    body = json.dumps({"query": QUERY, "max_tokens": 1500}, ensure_ascii=False).encode()
    req = urllib.request.Request(f"{API}/v1/default/banks/{urllib.parse.quote(BANK, safe='')}/reflect",
                                 data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=reflect_timeout()) as r:
        d = json.load(r)
        return d.get("text", "") if isinstance(d, dict) else ""


def _lock_path():
    return pathlib.Path(str(CACHE) + ".lock")


def _epoch_path():
    return pathlib.Path(str(CACHE) + ".epoch")


def _log_path():
    return CACHE.parent / "personal-inject.log"


def read_epoch():
    try:
        return _epoch_path().read_text()
    except OSError:
        return ""


def load_cache():
    """返回含非空 text 的缓存 dict、失效占位 dict，或 None（不存在/损坏/空文本）。"""
    try:
        d = json.loads(CACHE.read_text())
    except Exception:
        return None
    if not isinstance(d, dict):
        return None
    if isinstance(d.get("text"), str) and d["text"].strip():
        return d
    if d.get("invalidated") is True:
        return d
    return None


def cache_fresh(cache):
    if not cache:
        return False
    text = cache.get("text")
    ts = cache.get("generated_at")
    if not isinstance(text, str) or not text.strip():
        return False
    if isinstance(ts, bool) or not isinstance(ts, (int, float)) or not math.isfinite(ts):
        return False
    return 0 <= time.time() - ts < MAX_AGE


def _atomic_write(path, text):
    tmp = path.with_name("%s.%d.tmp" % (path.name, os.getpid()))
    try:
        tmp.write_text(text)
        os.chmod(str(tmp), 0o600)
        os.replace(str(tmp), str(path))
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def save_cache(text):
    wid = os.urandom(8).hex()
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(CACHE, json.dumps(
        {"generated_at": time.time(), "text": text, "write_id": wid}, ensure_ascii=False))
    return wid


def write_placeholder():
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(CACHE, json.dumps(
        {"generated_at": 0, "text": "", "invalidated": True}, ensure_ascii=False))


def refresh(force=False, wait=True):
    """持同一把 flock 调 reflect 并原子落盘，返回写入的 text；锁忙或期间失效返回 None。

    超时、HTTP 错误、空 text 等失败向外抛异常（不写坏旧缓存）。
    """
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    with open(str(_lock_path()), "a+") as lock:
        flags = fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB)
        try:
            fcntl.flock(lock.fileno(), flags)
        except OSError:
            if not wait:
                return None
            raise
        cache = load_cache()
        if not force and cache_fresh(cache):
            return cache["text"]
        epoch0 = read_epoch()
        text = str(reflect() or "").strip()
        if not text:
            raise RuntimeError("reflect 返回空内容")
        if read_epoch() != epoch0:
            return None
        wid = save_cache(text)
        if read_epoch() != epoch0:
            # 期间发生退役/撤销失效：只在文件仍归本次写入时原子覆写为失效占位，不留下退役前文本
            try:
                cur = json.loads(CACHE.read_text())
                if isinstance(cur, dict) and cur.get("write_id") == wid:
                    write_placeholder()
            except Exception:
                pass
            return None
        return text


def start_background_refresh():
    """拉起脱离会话 stdio 管道的后台 worker；失败只放弃后台刷新，不影响本次缓存输出。"""
    script = str(pathlib.Path(__file__).resolve())
    log = None
    try:
        try:
            CACHE.parent.mkdir(parents=True, exist_ok=True)
            log = open(str(_log_path()), "a")
        except OSError:
            log = open(os.devnull, "wb")
        subprocess.Popen([sys.executable, script, "--worker"],
                         stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                         start_new_session=True, close_fds=True)
    except Exception:
        pass
    finally:
        if log is not None:
            try:
                log.close()
            except OSError:
                pass


def emit(text, event, note):
    text = text.strip()
    if not text:
        return
    context = "\n".join([
        "〈个人记忆 · Hindsight personal 库〉", "",
        f"下面是关于这位用户的可照做原则（reflect 从 personal 库归纳，{note}）。",
        "这些是用户已经表达过的东西——照着做，不要重新问他一遍；与当前任务无关的不用提。", "",
        text, "",
        "依据：personal 库由各仓库库的对话自动抽取、每天整合；本段由 Hindsight reflect 归纳。",
    ])
    print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": context}},
                     ensure_ascii=False))
    sys.stdout.flush()


def main(argv=None):
    ap = argparse.ArgumentParser(description="常驻层个人原则注入与缓存预热")
    ap.add_argument("event", nargs="?", default="SessionStart")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--hook", action="store_true", help="宿主 hook 模式：只读缓存，不在前台等网络")
    mode.add_argument("--preheat", action="store_true", help="尽力预热：无新鲜缓存时同步刷新一次")
    mode.add_argument("--refresh", action="store_true", help="强制同步重新生成缓存")
    mode.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args(argv)

    if args.worker:
        try:
            refresh(force=False, wait=False)
            print("[worker] done", file=sys.stderr)
        except Exception as e:
            print(f"[worker] failed: {e}", file=sys.stderr)
        return 0

    if args.preheat:
        try:
            refresh(force=False, wait=False)
            return 0
        except Exception as e:
            print(f"常驻缓存预热失败：{e}", file=sys.stderr)
            return 1

    if args.refresh:
        try:
            text = refresh(force=True, wait=True)
        except Exception as e:
            print(f"常驻缓存刷新失败：{e}", file=sys.stderr)
            return 1
        if not text:
            print("刷新期间缓存被失效，本次未写入", file=sys.stderr)
            return 1
        print(text)
        return 0

    try:
        cache = load_cache()
        text = (cache or {}).get("text") or ""
        if text.strip():
            if cache_fresh(cache):
                note = f"缓存，生成于 {time.strftime('%Y-%m-%d %H:%M', time.localtime(cache['generated_at']))}"
                emit(text, args.event, note)
            else:
                emit(text, args.event, "旧缓存（后台刷新中）")
                start_background_refresh()
            return 0
        # 文件存在（失效占位/空文本/损坏）时一律非阻塞；只有真无缓存文件的手动默认调用才前台同步
        if args.hook or CACHE.exists():
            start_background_refresh()
            return 0
        try:
            fresh_text = refresh(force=False, wait=True)
        except Exception:
            return 0
        if fresh_text:
            emit(fresh_text, args.event, "本次新生成")
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
