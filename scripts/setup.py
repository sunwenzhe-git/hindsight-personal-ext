#!/usr/bin/env python3
"""安装逻辑：建 personal 库、给仓库库加词表、挂 hook、写 cron。幂等，可重复跑。

由 install.sh 调用，也可以单独跑：
    python3 scripts/setup.py --repo-bank coding-agent::my-project --host qoder --host zcode
"""
import argparse
import json
import math
import os
import pathlib
import shlex
import subprocess
import sys
import time
import urllib.parse
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent


def version():
    v = os.environ.get("HPE_CLI_VERSION")
    if v:
        return v
    try:
        return json.loads((ROOT / "package.json").read_text()).get("version", "dev")
    except Exception:
        return "dev"

API = os.environ.get("HINDSIGHT_API_URL", "http://localhost:8919").rstrip("/")
PERSONAL_BANK = os.environ.get("HINDSIGHT_PERSONAL_BANK", "personal")


def api(method, path, body=None, timeout=60):
    data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
    req = urllib.request.Request(f"{API}{path}", data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        return json.loads(raw) if raw else {}


def q(s):
    return urllib.parse.quote(s, safe="")


# ---------------------------------------------------------------- bank

def bank_exists(bank):
    """GET /banks/{id} 是 405，只能从列表里找。"""
    d = api("GET", "/v1/default/banks")
    items = d if isinstance(d, list) else (d.get("banks") or [])
    return any(b.get("bank_id") == bank for b in items)


def ensure_personal_bank():
    cfg = json.loads((ROOT / "config" / "personal-bank.json").read_text())
    updates = {k: v for k, v in cfg.items() if not k.startswith("_")}
    if bank_exists(PERSONAL_BANK):
        print(f"  personal 库 {PERSONAL_BANK} 已存在，更新配置")
    else:
        api("PUT", f"/v1/default/banks/{q(PERSONAL_BANK)}", {})
        print(f"  已建 personal 库 {PERSONAL_BANK}")
    api("PATCH", f"/v1/default/banks/{q(PERSONAL_BANK)}/config", {"updates": updates})
    print("  已配 retain_mission / observations_mission / entity_labels")


def add_labels_to_repo_bank(bank):
    group = json.loads((ROOT / "config" / "repo-bank-labels.json").read_text())["group"]
    try:
        cur = api("GET", f"/v1/default/banks/{q(bank)}/config")
    except Exception as e:
        print(f"  [{bank}] 读取配置失败，跳过：{e}", file=sys.stderr)
        return
    labels = (cur.get("config") or {}).get("entity_labels") or []
    labels = [g for g in labels if g.get("key") != group["key"]] + [group]
    api("PATCH", f"/v1/default/banks/{q(bank)}/config", {"updates": {"entity_labels": labels}})
    print(f"  [{bank}] 已加 personal 词表组（现有 {len(labels)} 组）")


# ---------------------------------------------------------------- hooks

def _backup(path):
    """首次改写前留一份原文件；重复跑不覆盖已有备份。"""
    if path.exists():
        bak = path.with_name(path.name + ".hindsight-backup")
        if not bak.exists():
            bak.write_bytes(path.read_bytes())


def _read_json(path):
    """读宿主配置。不存在返回 {}；存在但解析失败返回 None（调用方跳过，别写坏它）。"""
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as e:
        print(f"  {path} 不是合法 JSON（{e}），跳过。请先手动修好这个文件。", file=sys.stderr)
        return None


def _write_json(path, s):
    """先备份，再临时文件 + rename，避免中断把宿主全局配置写坏。"""
    _backup(path)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(s, ensure_ascii=False, indent=2))
    os.replace(tmp, path)


def _has_script(groups, name):
    return any(name in json.dumps(g, ensure_ascii=False) for g in groups)


def _add_hook_flag(groups, script):
    """只给安装器自建的独立组条目原地补 --hook；混组、包装命令或手改写法一律不动。"""
    changed = False
    for g in groups:
        if not isinstance(g, dict) or set(g) != {"hooks"}:
            continue
        inner = g["hooks"]
        if not isinstance(inner, list) or len(inner) != 1:
            continue
        entry = inner[0]
        if not isinstance(entry, dict) or entry.get("type") not in ("command", "process"):
            continue
        if "args" in entry:
            args = entry["args"]
            cmd = entry.get("command")
            if (isinstance(args, list) and len(args) == 2
                    and isinstance(args[0], str) and args[0].endswith(script)
                    and args[1] == "SessionStart"
                    and isinstance(cmd, str) and cmd and not any(c.isspace() for c in cmd)):
                args.append("--hook")
                changed = True
        elif isinstance(entry.get("command"), str):
            try:
                parts = shlex.split(entry["command"])
            except ValueError:
                continue
            if len(parts) == 3 and parts[1].endswith(script) and parts[2] == "SessionStart":
                entry["command"] += " --hook"
                changed = True
    return changed


def _claude_style(path, python_bin, home, ensure_version=False):
    """Qoder / Claude Code / Trae：hooks.<Event>[].hooks[]，整条 command 字符串，timeout 秒。

    用户级 settings.json 统一用 command 字符串（Qoder 官方文档形式，Claude Code / Trae 同构）。
    Trae 的 hooks.json 顶层还要有 version: 1（Qoder 不加）。
    """
    if not path.parent.exists():
        print(f"  {path} 的宿主目录不存在，跳过", file=sys.stderr)
        return
    s = _read_json(path)
    if s is None:
        return
    changed = False
    if ensure_version and s.get("version") != 1:
        s["version"] = 1
        changed = True
    h = s.setdefault("hooks", {})
    for event, script, args, timeout in (
        ("SessionStart", "personal-inject.py", ["SessionStart", "--hook"], 60),
        ("UserPromptSubmit", "personal-recall.py", [], 20),
    ):
        groups = h.setdefault(event, [])
        if _has_script(groups, script):
            if script == "personal-inject.py" and _add_hook_flag(groups, script):
                changed = True
                print(f"  {path} {event} 已有 {script}，已补 --hook")
            else:
                print(f"  {path} {event} 已有 {script}，跳过")
            continue
        script_path = os.path.abspath(str(home / script))
        entry = {"type": "command",
                 "command": " ".join(shlex.quote(x) for x in [python_bin, script_path] + args),
                 "timeout": timeout}
        groups.append({"hooks": [entry]})
        changed = True
        print(f"  {path} {event} ← {script}")
    if changed:
        _write_json(path, s)


def _zcode_style(path, python_bin, home):
    """zcode：hooks.events.<Event>[].hooks[]，type=process，timeoutMs 毫秒。"""
    if not path.parent.exists():
        print(f"  {path} 的宿主目录不存在，跳过", file=sys.stderr)
        return
    s = _read_json(path)
    if s is None:
        return
    changed = False
    hooks = s.setdefault("hooks", {})
    if hooks.get("enabled") is not True:
        hooks["enabled"] = True
        changed = True
    if "maxOutputBytes" not in hooks:
        hooks["maxOutputBytes"] = 32768
        changed = True
    ev = hooks.setdefault("events", {})
    for event, script, args, timeout in (
        ("SessionStart", "personal-inject.py", ["SessionStart", "--hook"], 60000),
        ("UserPromptSubmit", "personal-recall.py", [], 20000),
    ):
        groups = ev.setdefault(event, [])
        if _has_script(groups, script):
            if script == "personal-inject.py" and _add_hook_flag(groups, script):
                changed = True
                print(f"  zcode {event} 已有 {script}，已补 --hook")
            else:
                print(f"  zcode {event} 已有 {script}，跳过")
            continue
        # 单独成组，别塞进用户已有的 matcher 组里。
        script_path = os.path.abspath(str(home / script))
        groups.append({"hooks": [{"type": "process", "command": python_bin,
                                  "args": [script_path] + args, "timeoutMs": timeout}]})
        changed = True
        print(f"  zcode {event} ← {script}")
    if changed:
        _write_json(path, s)


def _pi_style(path, python_bin, home):
    """pi：settings.json 的 extensions 数组里加扩展路径。"""
    if not path.parent.exists():
        print(f"  {path} 的宿主目录不存在，跳过", file=sys.stderr)
        return
    s = _read_json(path)
    if s is None:
        return
    ext = s.setdefault("extensions", [])
    target = str(home / "pi" / "personal-memory.ts")
    if target in ext:
        print("  pi 扩展已注册，跳过")
        return
    ext.append(target)
    _write_json(path, s)
    print(f"  pi extensions ← {target}")


def _trae_hook_paths():
    """Trae CN 用 ~/.trae-cn/hooks.json，国际版用 ~/.trae/hooks.json；存在哪个就写哪个。"""
    home = pathlib.Path.home()
    return [p for p in (home / ".trae-cn" / "hooks.json",
                        home / ".trae" / "hooks.json") if p.parent.exists()]


def _qoder_hook_paths():
    """Qoder 国际版用 ~/.qoder，中国版用 ~/.qoder-cn；存在哪个写哪个，都在都写。"""
    home = pathlib.Path.home()
    return [p for p in (home / ".qoder" / "settings.json",
                        home / ".qoder-cn" / "settings.json") if p.parent.exists()]


KNOWN_HOSTS = ("qoder", "claude-code", "zcode", "pi", "trae")


def install_hooks(hosts, python_bin, home):
    home = pathlib.Path(os.path.abspath(str(home)))
    (home / "pi").mkdir(parents=True, exist_ok=True)
    dispatch = {
        "claude-code": (pathlib.Path.home() / ".claude" / "settings.json", _claude_style),
        "zcode": (pathlib.Path.home() / ".zcode" / "cli" / "config.json", _zcode_style),
        "pi": (pathlib.Path.home() / ".pi" / "agent" / "settings.json", _pi_style),
    }
    for host in hosts:
        if host in ("qoder", "trae"):
            paths = _qoder_hook_paths() if host == "qoder" else _trae_hook_paths()
            if not paths:
                hint = "~/.qoder 或 ~/.qoder-cn" if host == "qoder" else "~/.trae-cn 或 ~/.trae"
                label = "Qoder" if host == "qoder" else "Trae"
                print(f"  {label} 的宿主目录不存在（{hint}），跳过", file=sys.stderr)
                continue
            for path in paths:
                print(f"[{host}] {path}")
                _claude_style(path, python_bin, home, ensure_version=(host == "trae"))
            continue
        path, fn = dispatch[host]
        print(f"[{host}] {path}")
        fn(path, python_bin, home)


# ---------------------------------------------------------------- cron

def _reflect_timeout_seconds():
    try:
        v = float(os.environ.get("HINDSIGHT_RESIDENT_REFLECT_TIMEOUT", "300"))
    except ValueError:
        return 300.0
    return v if math.isfinite(v) and v > 0 else 300.0


def _inject_log_path():
    """与 personal-inject.py 的缓存目录保持一致（默认 ~/.hindsight/personal-inject.log）。"""
    custom = os.environ.get("HINDSIGHT_CACHE_FILE")
    if custom:
        return pathlib.Path(custom).parent / "personal-inject.log"
    return pathlib.Path.home() / ".hindsight" / "personal-inject.log"


def cron_line(python_bin, home, hour, banks):
    """一行里先搬运、再整理、最后强制刷新常驻缓存。整理对库只读，刷新用 --refresh 避开 TTL 漂移。
    放在同一行，安装和卸载按 personal-sync.py 过滤旧行的逻辑就不用改。"""
    home = pathlib.Path(home)
    bank_args = " ".join(f"--bank {shlex.quote(b)}" for b in banks)
    sync = (f"{shlex.quote(python_bin)} {shlex.quote(str(home / 'personal-sync.py'))} "
            f"--apply {bank_args} >> {shlex.quote(str(home / 'personal-sync.log'))} 2>&1")
    tidy = (f"{shlex.quote(python_bin)} {shlex.quote(str(home / 'personal-tidy.py'))} "
            f">> {shlex.quote(str(home / 'personal-tidy.log'))} 2>&1")
    preheat = (f"{shlex.quote(python_bin)} {shlex.quote(str(home / 'personal-inject.py'))} "
               f"--refresh >> {shlex.quote(str(_inject_log_path()))} 2>&1")
    return f"0 {hour} * * * {sync} ; {tidy} ; {preheat}"


def install_cron(python_bin, home, hour, banks):
    if not banks:
        print("  没有指定仓库库（--repo-bank 或 HINDSIGHT_REPO_BANKS），跳过 cron——"
              "否则每天不知道搬哪个库", file=sys.stderr)
        return
    line = cron_line(python_bin, home, hour, banks)
    try:
        cur = subprocess.run(["crontab", "-l"], capture_output=True, text=True).stdout
    except FileNotFoundError:
        print("  没有 crontab 命令，跳过", file=sys.stderr)
        return
    kept = [l for l in cur.splitlines() if "personal-sync.py" not in l]
    kept.append(line)
    try:
        subprocess.run(["crontab", "-"], input="\n".join(kept) + "\n", text=True, check=True)
    except subprocess.CalledProcessError as e:
        print(f"  写 crontab 失败（{e}）。手动把这行加进 crontab -e：\n    {line}", file=sys.stderr)
        return
    print(f"  crontab 已写：每天 {hour}:00 依次跑搬运、整理、常驻缓存刷新（库：{', '.join(banks)}）")


def preheat_cache(python_bin, home):
    """安装收尾尽力预热一次常驻缓存：失败只告警，不影响已完成的安装与存档。"""
    log_path = _inject_log_path()
    print("  预热常驻层缓存（无新鲜缓存时调 reflect，首次可能需几十秒到几分钟）…")
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(str(log_path), "a") as log:
            subprocess.run([python_bin, str(HERE / "personal-inject.py"), "--preheat"],
                           stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                           timeout=_reflect_timeout_seconds() + 60, check=True)
        print("  常驻层缓存预热完成（已有刷新在跑则跳过，稍后自动完成）")
    except Exception as e:
        manual = pathlib.Path(os.path.abspath(str(home))) / "personal-inject.py"
        print(f"  常驻层预热未完成（{e}），不影响安装；方便时可手动刷新：\n"
              f"    {shlex.quote(python_bin)} {shlex.quote(str(manual))} --refresh\n"
              f"    日志：{log_path}", file=sys.stderr)


# ---------------------------------------------------------------- install config

INSTALL_CONFIG_NAME = "personal-ext-install.json"


def install_config_path(home):
    return pathlib.Path(home) / INSTALL_CONFIG_NAME


def load_install_config(home):
    """读上次安装参数。损坏或格式不对按「没有存档」处理，不中断安装。"""
    p = install_config_path(home)
    if not p.exists():
        return None
    try:
        d = json.loads(p.read_text())
    except (OSError, json.JSONDecodeError) as e:
        print(f"  安装存档 {p} 无法解析（{e}），按没有存档处理。", file=sys.stderr)
        return None
    if not isinstance(d, dict):
        print(f"  安装存档 {p} 格式不对，按没有存档处理。", file=sys.stderr)
        return None
    return d


def save_install_config(home, repo_banks, hosts, cron_hour):
    """原子写入安装参数。只存参数，不存任何密钥。"""
    p = install_config_path(home)
    p.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "schema": 1,
        "repo_banks": repo_banks,
        "hosts": hosts,
        "cron_hour": cron_hour,
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2))
    os.replace(tmp, p)
    print(f"  安装参数已存到 {p}（不含任何密钥）")


def detect_hosts():
    home = pathlib.Path.home()
    candidates = {
        "claude-code": home / ".claude",
        "zcode": home / ".zcode" / "cli",
        "pi": home / ".pi" / "agent",
    }
    hosts = []
    if any((home / d).exists() for d in (".qoder", ".qoder-cn")):
        hosts.append("qoder")
    hosts.extend(h for h, p in candidates.items() if p.exists())
    if any((home / d).exists() for d in (".trae-cn", ".trae")):
        hosts.append("trae")
    return hosts


def bank_ids():
    d = api("GET", "/v1/default/banks")
    items = d if isinstance(d, list) else (d.get("banks") or [])
    return [b.get("bank_id") for b in items if b.get("bank_id")]


def _split_csv(s):
    return [x.strip() for x in s.split(",") if x.strip()]


def _ask(prompt, default):
    try:
        ans = input(prompt).strip()
    except EOFError:
        print("\n输入中断，安装取消。", file=sys.stderr)
        sys.exit(2)
    return ans or default


def _flush_input():
    """清掉 TUI 确认后可能残留的换行/按键，避免它把下一问直接吞成默认值。"""
    try:
        import termios
        if sys.stdin.isatty():
            termios.tcflush(sys.stdin, termios.TCIFLUSH)
    except Exception:
        pass


def _ask_hour(default):
    """cron 小时：空回车取默认；非数字或越界重新问，绝不静默改成 3。"""
    _flush_input()
    for _ in range(3):
        raw = _ask(f"每天几点跑搬运？0-23（回车={default}）: ", str(default))
        try:
            hour = int(raw)
        except ValueError:
            print(f"  不是数字：{raw!r}，请重新输入。", file=sys.stderr)
            continue
        if 0 <= hour <= 23:
            return hour
        print(f"  小时必须在 0-23：{hour}", file=sys.stderr)
    print("  多次输入无效，安装取消。", file=sys.stderr)
    sys.exit(2)


class _Cancelled(Exception):
    pass


def _tui_available(line_mode):
    return (not line_mode and sys.stdin.isatty() and sys.stdout.isatty()
            and bool(os.environ.get("TERM")))


def _curses_multiselect(title, items, preselected):
    """终端多选：↑/↓ 移动、空格勾选、a 全选/全不选、i 反选、回车确认、q 取消。

    纯标准库（curses），不引入任何 pip 依赖。返回按列表顺序排列的选中项；
    取消返回 None；curses 不可用返回 "fallback"。
    """
    import curses

    chosen = set(preselected) & set(items)
    state = {"cursor": 0, "offset": 0}

    def loop(stdscr):
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        stdscr.keypad(True)
        while True:
            stdscr.erase()
            h, w = stdscr.getmaxyx()
            rows = max(1, h - 4)
            cur = state["cursor"]
            if cur < state["offset"]:
                state["offset"] = cur
            elif cur >= state["offset"] + rows:
                state["offset"] = cur - rows + 1
            off = state["offset"]

            stdscr.addnstr(0, 0, title, max(1, w - 1), curses.A_BOLD)
            stdscr.addnstr(
                1, 0,
                "↑/↓ 移动 · 空格 勾选 · a 全选/全不选 · i 反选 · 回车 确认 · q 取消",
                max(1, w - 1), curses.A_DIM)
            for i in range(min(rows, len(items) - off)):
                idx = off + i
                mark = "[x]" if items[idx] in chosen else "[ ]"
                attr = curses.A_REVERSE if idx == cur else curses.A_NORMAL
                stdscr.addnstr(2 + i, 0, f"{mark} {items[idx]}", max(1, w - 1), attr)
            stdscr.addnstr(h - 1, 0, f"已选 {len(chosen)}/{len(items)} 项", max(1, w - 1))
            stdscr.refresh()

            ch = stdscr.getch()
            if ch in (curses.KEY_UP, ord("k")):
                state["cursor"] = (cur - 1) % len(items)
            elif ch in (curses.KEY_DOWN, ord("j")):
                state["cursor"] = (cur + 1) % len(items)
            elif ch == curses.KEY_PPAGE:
                state["cursor"] = max(0, cur - rows)
            elif ch == curses.KEY_NPAGE:
                state["cursor"] = min(len(items) - 1, cur + rows)
            elif ch == ord(" "):
                item = items[cur]
                if item in chosen:
                    chosen.discard(item)
                else:
                    chosen.add(item)
            elif ch == ord("a"):
                if len(chosen) == len(items):
                    chosen.clear()
                else:
                    chosen.update(items)
            elif ch == ord("i"):
                chosen.symmetric_difference_update(items)
            elif ch in (10, 13, curses.KEY_ENTER):
                return [x for x in items if x in chosen]
            elif ch in (ord("q"), 27):
                raise _Cancelled()

    try:
        return curses.wrapper(loop)
    except _Cancelled:
        return None
    except Exception as e:
        print(f"  （终端多选不可用：{e}，回退到逗号输入）", file=sys.stderr)
        return "fallback"


def _multiselect(title, items, preselected, line_prompt, line_default, line_mode):
    """TTY 且未强制 line_mode 时用终端多选，否则回退逗号输入。"""
    if line_mode or not _tui_available(line_mode) or not items:
        return _split_csv(_ask(line_prompt, line_default))
    result = _curses_multiselect(title, items, preselected)
    if result == "fallback":
        return _split_csv(_ask(line_prompt, line_default))
    return result


def interactive_wizard(saved=None, line_mode=False):
    """首次安装：宿主多选 → 仓库库多选 → cron 小时。回车全用默认。"""
    saved = saved or {}
    print("首次安装：方向键移动，空格勾选，回车确认；也可以直接回车用默认值。\n")

    detected = detect_hosts()
    default_hosts = [h for h in (saved.get("hosts") or detected) if h in KNOWN_HOSTS]
    hosts = _multiselect(
        "选择要挂 hook 的宿主",
        list(KNOWN_HOSTS), default_hosts,
        f"要挂哪些宿主？逗号分隔（{'/'.join(KNOWN_HOSTS)}）"
        f"[{','.join(default_hosts) or '无'}]: ",
        ",".join(default_hosts), line_mode)
    if hosts is None:
        print("已取消安装。", file=sys.stderr)
        sys.exit(2)
    unknown = [h for h in hosts if h not in KNOWN_HOSTS]
    if unknown:
        print(f"  忽略未知宿主：{', '.join(unknown)}", file=sys.stderr)
    hosts = [h for h in hosts if h in KNOWN_HOSTS]
    print(f"  宿主：{', '.join(hosts) or '无'}")

    try:
        banks = bank_ids()
    except Exception:
        banks = []
    default_banks = saved.get("repo_banks") or [b for b in banks if b.startswith("coding-agent::")]
    repo_banks = _multiselect(
        "选择要加 personal 词表的仓库库（列表可滚动）",
        banks, default_banks,
        f"要加 personal 词表的仓库库？逗号分隔（回车={','.join(default_banks) or '跳过'}）: ",
        ",".join(default_banks), line_mode)
    if repo_banks is None:
        print("已取消安装。", file=sys.stderr)
        sys.exit(2)
    print(f"  仓库库：{', '.join(repo_banks) or '无'}")

    default_hour = saved.get("cron_hour", 3)
    hour = _ask_hour(default_hour)
    print(f"  cron 小时：{hour} 点")
    return repo_banks, hosts, hour


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo-bank", action="append", default=[], help="要加 personal 词表的仓库库 id，可重复")
    ap.add_argument("--host", action="append", default=[],
                    help="qoder / claude-code / zcode / pi / trae，可重复")
    ap.add_argument("--hindsight-home", default=str(pathlib.Path.home() / ".hindsight"))
    ap.add_argument("--python", default=sys.executable)
    ap.add_argument("--cron-hour", type=int, default=None, help="每天几点跑搬运，默认 3（或上次安装值）")
    ap.add_argument("--no-cron", action="store_true")
    ap.add_argument("--no-hooks", action="store_true")
    ap.add_argument("--interactive", action="store_true",
                    help="强制进入首次安装引导（stdin 不是终端时也可用，需喂入答案）")
    ap.add_argument("--line-mode", action="store_true",
                    help="不做终端多选，回退到逗号输入（脚本/非 TTY 用）")
    ap.add_argument("--reuse-saved", action="store_true",
                    help="只按上次安装参数重跑，不进入交互（update 用）")
    args = ap.parse_args()

    if os.environ.get("HPE_HEADER_PRINTED") != "1":
        print(f"hindsight-personal-ext v{version()}")

    unknown = [h for h in args.host if h not in KNOWN_HOSTS]
    if unknown:
        print(f"未知宿主：{', '.join(unknown)}；支持：{', '.join(KNOWN_HOSTS)}", file=sys.stderr)
        sys.exit(2)
    if args.cron_hour is not None and not 0 <= args.cron_hour <= 23:
        print(f"--cron-hour 必须在 0-23：{args.cron_hour}", file=sys.stderr)
        sys.exit(2)

    saved = load_install_config(args.hindsight_home)
    no_params = (not args.repo_bank and not args.host and args.cron_hour is None
                 and not args.no_cron and not args.no_hooks)

    if args.reuse_saved:
        if not saved:
            print("没有安装存档，无法复用。先跑一次 hpe init / ./install.sh 完成首次安装。",
                  file=sys.stderr)
            sys.exit(2)
        mode = "saved"
    elif args.interactive:
        mode = "wizard"
    elif no_params:
        if sys.stdin.isatty() and sys.stdout.isatty():
            mode = "wizard"  # init：终端里每次重新选择，默认值取上次存档
        elif saved:
            mode = "saved"   # 非 TTY：自动化场景复用存档
        else:
            print("没有安装参数，也没有上次安装记录，且当前不是交互终端。", file=sys.stderr)
            print("请显式传参，例如：", file=sys.stderr)
            print("  ./install.sh --repo-bank coding-agent::my-project --host qoder", file=sys.stderr)
            print("或在终端直接运行 ./install.sh 进入引导；脚本里可加 --interactive 并喂入答案。",
                  file=sys.stderr)
            sys.exit(2)
    else:
        mode = "args"

    try:
        api("GET", "/health", timeout=10)
    except Exception as e:
        print(f"Hindsight API 不可达（{API}）：{e}", file=sys.stderr)
        sys.exit(1)
    print(f"Hindsight API 可达：{API}\n")

    if mode == "wizard":
        repo_banks, hosts, hour = interactive_wizard(saved, line_mode=args.line_mode)
    elif mode == "saved":
        repo_banks = saved.get("repo_banks") or []
        hosts = [h for h in (saved.get("hosts") or []) if h in KNOWN_HOSTS]
        hour = saved.get("cron_hour", 3)
        if not isinstance(hour, int) or not 0 <= hour <= 23:
            hour = 3
        print(f"使用上次安装参数：仓库库={repo_banks or '无'}，宿主={hosts or '无'}，cron={hour} 点\n")
        print("要改 cron 小时：加 --cron-hour <0-23>，或用 --interactive 重新选择。\n")
    else:
        repo_banks, hosts = args.repo_bank, args.host
        hour = 3 if args.cron_hour is None else args.cron_hour
        if saved:
            if not args.repo_bank:
                repo_banks = saved.get("repo_banks") or []
            if not args.host:
                hosts = [h for h in (saved.get("hosts") or []) if h in KNOWN_HOSTS]
            if args.cron_hour is None:
                saved_hour = saved.get("cron_hour", 3)
                hour = saved_hour if isinstance(saved_hour, int) and 0 <= saved_hour <= 23 else 3
            print("未指定的参数沿用上次安装值。")

    if not 0 <= hour <= 23:
        print(f"存档里的 cron 小时 {hour} 不在 0-23，改用 3。", file=sys.stderr)
        hour = 3

    print(f"[1] personal 库")
    ensure_personal_bank()

    if repo_banks:
        print(f"\n[2] 仓库库加 personal 词表")
        for bank in repo_banks:
            add_labels_to_repo_bank(bank)
    else:
        print("\n[2] 未指定仓库库，跳过词表")

    if hosts and not args.no_hooks:
        print(f"\n[3] 挂 hook")
        install_hooks(hosts, args.python, args.hindsight_home)
    else:
        print("\n[3] 无宿主或 --no-hooks，跳过 hook")

    if not args.no_cron:
        print(f"\n[4] 定时搬运")
        env_banks = [b.strip() for b in os.environ.get("HINDSIGHT_REPO_BANKS", "").split(",")
                     if b.strip()]
        install_cron(args.python, args.hindsight_home, hour, repo_banks or env_banks)
    else:
        print("\n[4] --no-cron，跳过定时任务")

    save_install_config(args.hindsight_home, repo_banks, hosts, hour)

    if hosts and not args.no_hooks:
        print("\n[5] 常驻层缓存预热")
        preheat_cache(args.python, args.hindsight_home)

    print("\n装好了。验证：")
    print(f"  python3 {pathlib.Path(args.hindsight_home) / 'personal-sync.py'}          # dry-run 看要搬什么")
    print(f"  python3 {pathlib.Path(args.hindsight_home) / 'personal-inject.py'}       # 看常驻层注入内容")
    print(f"  更新：git-clone 模式 ./update.sh；npm 全局模式 hpe update")


if __name__ == "__main__":
    main()
