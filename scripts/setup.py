#!/usr/bin/env python3
"""安装逻辑：建 personal 库、给仓库库加词表、挂 hook、写 cron。幂等，可重复跑。

由 install.sh 调用，也可以单独跑：
    python3 scripts/setup.py --repo-bank coding-agent::my-project --host qoder --host zcode
"""
import argparse
import json
import os
import pathlib
import shlex
import subprocess
import sys
import urllib.parse
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent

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


def _claude_style(path, python_bin, home, use_args=True):
    """Qoder / Claude Code：hooks.<Event>[].hooks[]，timeout 秒。

    Qoder 用 exec 形式（command + args）；Claude Code 的 command 是整条命令字符串
    （官方 installer 的 cmdHook 就是这么写的，args 不是它的字段）。
    """
    if not path.parent.exists():
        print(f"  {path} 的宿主目录不存在，跳过", file=sys.stderr)
        return
    s = _read_json(path)
    if s is None:
        return
    h = s.setdefault("hooks", {})
    for event, script, args, timeout in (
        ("SessionStart", "personal-inject.py", ["SessionStart"], 60),
        ("UserPromptSubmit", "personal-recall.py", [], 20),
    ):
        groups = h.setdefault(event, [])
        if _has_script(groups, script):
            print(f"  {path.name} {event} 已有 {script}，跳过")
            continue
        script_path = str(home / script)
        if use_args:
            entry = {"type": "command", "command": python_bin,
                     "args": [script_path] + args, "timeout": timeout}
        else:
            entry = {"type": "command",
                     "command": " ".join(shlex.quote(x) for x in [python_bin, script_path] + args),
                     "timeout": timeout}
        groups.append({"hooks": [entry]})
        print(f"  {path.name} {event} ← {script}")
    _write_json(path, s)


def _zcode_style(path, python_bin, home):
    """zcode：hooks.events.<Event>[].hooks[]，type=process，timeoutMs 毫秒。"""
    if not path.parent.exists():
        print(f"  {path} 的宿主目录不存在，跳过", file=sys.stderr)
        return
    s = _read_json(path)
    if s is None:
        return
    hooks = s.setdefault("hooks", {})
    hooks["enabled"] = True
    hooks.setdefault("maxOutputBytes", 32768)
    ev = hooks.setdefault("events", {})
    for event, script, args, timeout in (
        ("SessionStart", "personal-inject.py", ["SessionStart"], 60000),
        ("UserPromptSubmit", "personal-recall.py", [], 20000),
    ):
        groups = ev.setdefault(event, [])
        if _has_script(groups, script):
            print(f"  zcode {event} 已有 {script}，跳过")
            continue
        # 单独成组，别塞进用户已有的 matcher 组里。
        groups.append({"hooks": [{"type": "process", "command": python_bin,
                                  "args": [str(home / script)] + args, "timeoutMs": timeout}]})
        print(f"  zcode {event} ← {script}")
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


KNOWN_HOSTS = ("qoder", "claude-code", "zcode", "pi")


def install_hooks(hosts, python_bin, home):
    home = pathlib.Path(home)
    (home / "pi").mkdir(parents=True, exist_ok=True)
    dispatch = {
        "qoder": (pathlib.Path.home() / ".qoder-cn" / "settings.json",
                  lambda p, py, h: _claude_style(p, py, h, use_args=True)),
        "claude-code": (pathlib.Path.home() / ".claude" / "settings.json",
                        lambda p, py, h: _claude_style(p, py, h, use_args=False)),
        "zcode": (pathlib.Path.home() / ".zcode" / "cli" / "config.json", _zcode_style),
        "pi": (pathlib.Path.home() / ".pi" / "agent" / "settings.json", _pi_style),
    }
    for host in hosts:
        path, fn = dispatch[host]
        print(f"[{host}] {path}")
        fn(path, python_bin, home)


# ---------------------------------------------------------------- cron

def install_cron(python_bin, home, hour, banks):
    if not banks:
        print("  没有指定仓库库（--repo-bank 或 HINDSIGHT_REPO_BANKS），跳过 cron——"
              "否则每天不知道搬哪个库", file=sys.stderr)
        return
    sync = pathlib.Path(home) / "personal-sync.py"
    log = pathlib.Path(home) / "personal-sync.log"
    bank_args = " ".join(f"--bank {shlex.quote(b)}" for b in banks)
    line = (f"0 {hour} * * * {shlex.quote(python_bin)} {shlex.quote(str(sync))} "
            f"--apply {bank_args} >> {shlex.quote(str(log))} 2>&1")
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
    print(f"  crontab 已写：每天 {hour}:00 跑 personal-sync.py（库：{', '.join(banks)}）")


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo-bank", action="append", default=[], help="要加 personal 词表的仓库库 id，可重复")
    ap.add_argument("--host", action="append", default=[], help="qoder / claude-code / zcode / pi，可重复")
    ap.add_argument("--hindsight-home", default=str(pathlib.Path.home() / ".hindsight"))
    ap.add_argument("--python", default=sys.executable)
    ap.add_argument("--cron-hour", type=int, default=3)
    ap.add_argument("--no-cron", action="store_true")
    ap.add_argument("--no-hooks", action="store_true")
    args = ap.parse_args()

    unknown = [h for h in args.host if h not in KNOWN_HOSTS]
    if unknown:
        print(f"未知宿主：{', '.join(unknown)}；支持：{', '.join(KNOWN_HOSTS)}", file=sys.stderr)
        sys.exit(2)

    try:
        api("GET", "/health", timeout=10)
    except Exception as e:
        print(f"Hindsight API 不可达（{API}）：{e}", file=sys.stderr)
        sys.exit(1)
    print(f"Hindsight API 可达：{API}\n")

    print(f"[1] personal 库")
    ensure_personal_bank()

    if args.repo_bank:
        print(f"\n[2] 仓库库加 personal 词表")
        for bank in args.repo_bank:
            add_labels_to_repo_bank(bank)
    else:
        print("\n[2] 未指定 --repo-bank，跳过仓库库词表")

    if args.host and not args.no_hooks:
        print(f"\n[3] 挂 hook")
        install_hooks(args.host, args.python, args.hindsight_home)
    else:
        print("\n[3] 未指定 --host 或 --no-hooks，跳过 hook")

    if not args.no_cron:
        print(f"\n[4] 定时搬运")
        env_banks = [b.strip() for b in os.environ.get("HINDSIGHT_REPO_BANKS", "").split(",")
                     if b.strip()]
        install_cron(args.python, args.hindsight_home, args.cron_hour, args.repo_bank or env_banks)
    else:
        print("\n[4] --no-cron，跳过定时任务")

    print("\n装好了。验证：")
    print(f"  python3 {pathlib.Path(args.hindsight_home) / 'personal-sync.py'}          # dry-run 看要搬什么")
    print(f"  python3 {pathlib.Path(args.hindsight_home) / 'personal-inject.py'}       # 看常驻层注入内容")


if __name__ == "__main__":
    main()
