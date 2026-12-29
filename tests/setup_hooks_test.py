#!/usr/bin/env python3
"""setup.py 挂宿主 hook 与 uninstall.sh 清 hook 的行为测试（重点是 Trae、Qoder 与 --hook 迁移）。

不碰真实 ~/.hindsight、crontab 或宿主配置：全部在临时 HOME 里跑，crontab 用假命令。

运行: python3 tests/setup_hooks_test.py   （由 tests/check.sh 调起）
"""
import contextlib
import importlib.util
import io
import json
import os
import pathlib
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.dont_write_bytecode = True

ROOT = pathlib.Path(__file__).resolve().parent.parent


def load_setup():
    os.environ["HINDSIGHT_API_URL"] = "http://127.0.0.1:9"
    spec = importlib.util.spec_from_file_location("setup", str(ROOT / "scripts" / "setup.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


SETUP = load_setup()
PYTHON = "/usr/bin/python3"

OFFICIAL_SESSION = {
    "type": "command",
    "command": "/opt/homebrew/bin/node \"~/.hindsight/coding-agents/dist/traecode-sessionstart-hook.js\"",
    "timeout": 30,
}
OFFICIAL_PROMPT = {
    "type": "command",
    "command": "/opt/homebrew/bin/node \"~/.hindsight/coding-agents/dist/traecode-hook.js\"",
    "timeout": 30,
}
OFFICIAL_STOP = {
    "type": "command",
    "command": "/opt/homebrew/bin/node \"~/.hindsight/coding-agents/dist/traecode-stop-hook.js\"",
    "timeout": 60,
}


def entries(data, event):
    """把 hooks.<Event>[].hooks[] 摊平成条目列表。"""
    out = []
    for group in (data.get("hooks") or {}).get(event) or []:
        out.extend(group.get("hooks") or [])
    return out


class TempHomeBase(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="hpe-setup-hooks-"))
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.hindsight = self.tmp / "hindsight"
        self.hindsight.mkdir()
        patcher = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def install(self, hosts=("trae",), python_bin=PYTHON):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            SETUP.install_hooks(list(hosts), python_bin, str(self.hindsight))
        return out.getvalue(), err.getvalue()


class DetectHostsTest(TempHomeBase):
    def test_detects_qoder_intl_dir(self):
        (self.home / ".qoder").mkdir()
        self.assertIn("qoder", SETUP.detect_hosts())

    def test_detects_qoder_cn_dir(self):
        (self.home / ".qoder-cn").mkdir()
        self.assertIn("qoder", SETUP.detect_hosts())

    def test_detects_qoder_both_dirs_once(self):
        (self.home / ".qoder").mkdir()
        (self.home / ".qoder-cn").mkdir()
        self.assertEqual(SETUP.detect_hosts().count("qoder"), 1)

    def test_no_qoder_dir(self):
        self.assertNotIn("qoder", SETUP.detect_hosts())

    def test_detects_trae_cn_dir(self):
        (self.home / ".trae-cn").mkdir()
        self.assertIn("trae", SETUP.detect_hosts())

    def test_detects_international_trae_dir(self):
        (self.home / ".trae").mkdir()
        self.assertIn("trae", SETUP.detect_hosts())

    def test_no_trae_dir(self):
        self.assertNotIn("trae", SETUP.detect_hosts())

    def test_known_hosts_contains_trae(self):
        self.assertIn("trae", SETUP.KNOWN_HOSTS)


class TraeInstallTest(TempHomeBase):
    def test_creates_file_with_version_and_claude_style_hooks(self):
        (self.home / ".trae-cn").mkdir()
        out, err = self.install()

        path = self.home / ".trae-cn" / "hooks.json"
        self.assertTrue(path.exists(), err)
        data = json.loads(path.read_text())
        self.assertEqual(data.get("version"), 1)

        inject = entries(data, "SessionStart")
        self.assertEqual(len(inject), 1)
        self.assertEqual(inject[0]["timeout"], 60)
        self.assertEqual(inject[0]["type"], "command")
        self.assertNotIn("args", inject[0])
        self.assertIn(PYTHON, inject[0]["command"])
        self.assertIn(str(self.hindsight / "personal-inject.py"), inject[0]["command"])
        self.assertTrue(inject[0]["command"].endswith(" SessionStart --hook"))

        recall = entries(data, "UserPromptSubmit")
        self.assertEqual(len(recall), 1)
        self.assertEqual(recall[0]["timeout"], 20)
        self.assertIn(str(self.hindsight / "personal-recall.py"), recall[0]["command"])
        self.assertFalse(recall[0]["command"].endswith("SessionStart"))
        self.assertNotIn("--hook", recall[0]["command"])

    def test_preserves_official_hooks_and_is_idempotent(self):
        trae_dir = self.home / ".trae-cn"
        trae_dir.mkdir()
        path = trae_dir / "hooks.json"
        original = {
            "version": 1,
            "hooks": {
                "SessionStart": [{"hooks": [OFFICIAL_SESSION]}],
                "UserPromptSubmit": [{"hooks": [OFFICIAL_PROMPT]}],
                "Stop": [{"hooks": [OFFICIAL_STOP]}],
            },
        }
        path.write_text(json.dumps(original, ensure_ascii=False, indent=2))
        original_bytes = path.read_bytes()

        out1, err1 = self.install()
        self.assertNotIn("跳过", err1)
        data = json.loads(path.read_text())
        self.assertEqual(data["version"], 1)
        self.assertEqual(entries(data, "SessionStart").count(OFFICIAL_SESSION), 1)
        self.assertEqual(entries(data, "UserPromptSubmit").count(OFFICIAL_PROMPT), 1)
        self.assertEqual(entries(data, "Stop").count(OFFICIAL_STOP), 1)
        self.assertEqual(len(entries(data, "SessionStart")), 2)
        self.assertEqual(len(entries(data, "UserPromptSubmit")), 2)
        self.assertEqual(len(entries(data, "Stop")), 1)

        bak = trae_dir / "hooks.json.hindsight-backup"
        self.assertTrue(bak.exists())
        self.assertEqual(bak.read_bytes(), original_bytes)

        after_first = path.read_bytes()
        out2, _ = self.install()
        self.assertIn("已有 personal-inject.py，跳过", out2)
        self.assertIn("已有 personal-recall.py，跳过", out2)
        self.assertEqual(path.read_bytes(), after_first)
        self.assertEqual(bak.read_bytes(), original_bytes)
        self.assertEqual(len(entries(json.loads(path.read_text()), "SessionStart")), 2)

    def test_existing_manual_personal_entries_are_not_duplicated_or_rewritten(self):
        """机子上当前这种：官方条目和 personal 条目在同一个组里。"""
        trae_dir = self.home / ".trae-cn"
        trae_dir.mkdir()
        path = trae_dir / "hooks.json"
        personal_inject = {
            "type": "command",
            "command": "/usr/bin/python3 \"/Users/u/.hindsight/personal-inject.py\" SessionStart",
            "timeout": 60,
        }
        personal_recall = {
            "type": "command",
            "command": "/usr/bin/python3 \"/Users/u/.hindsight/personal-recall.py\"",
            "timeout": 20,
        }
        data = {
            "version": 1,
            "hooks": {
                "SessionStart": [{"hooks": [OFFICIAL_SESSION, personal_inject]}],
                "UserPromptSubmit": [{"hooks": [OFFICIAL_PROMPT, personal_recall]}],
                "Stop": [{"hooks": [OFFICIAL_STOP]}],
            },
        }
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        original_bytes = path.read_bytes()

        out, _ = self.install()
        self.assertIn("已有 personal-inject.py，跳过", out)
        self.assertIn("已有 personal-recall.py，跳过", out)
        self.assertEqual(path.read_bytes(), original_bytes)
        self.assertFalse((trae_dir / "hooks.json.hindsight-backup").exists())

        got = json.loads(path.read_text())
        self.assertEqual(entries(got, "SessionStart"), [OFFICIAL_SESSION, personal_inject])
        self.assertEqual(entries(got, "UserPromptSubmit"), [OFFICIAL_PROMPT, personal_recall])

    def test_adds_version_when_missing(self):
        trae_dir = self.home / ".trae-cn"
        trae_dir.mkdir()
        path = trae_dir / "hooks.json"
        path.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [OFFICIAL_STOP]}]}}))

        self.install()
        data = json.loads(path.read_text())
        self.assertEqual(data.get("version"), 1)
        self.assertEqual(entries(data, "Stop"), [OFFICIAL_STOP])
        self.assertEqual(len(entries(data, "SessionStart")), 1)
        self.assertEqual(len(entries(data, "UserPromptSubmit")), 1)

    def test_international_trae_dir_is_supported(self):
        (self.home / ".trae").mkdir()
        _, err = self.install()
        path = self.home / ".trae" / "hooks.json"
        self.assertTrue(path.exists(), err)
        data = json.loads(path.read_text())
        self.assertEqual(data.get("version"), 1)
        self.assertEqual(len(entries(data, "SessionStart")), 1)
        self.assertFalse((self.home / ".trae-cn").exists())

    def test_both_trae_dirs_are_installed(self):
        (self.home / ".trae-cn").mkdir()
        (self.home / ".trae").mkdir()
        self.install()
        for d in (".trae-cn", ".trae"):
            path = self.home / d / "hooks.json"
            self.assertTrue(path.exists(), d)
            data = json.loads(path.read_text())
            self.assertEqual(data.get("version"), 1)
            self.assertEqual(len(entries(data, "SessionStart")), 1)
            self.assertEqual(len(entries(data, "UserPromptSubmit")), 1)

    def test_missing_trae_dir_skips_without_creating_it(self):
        _, err = self.install()
        self.assertIn("Trae", err)
        self.assertIn("跳过", err)
        self.assertFalse((self.home / ".trae-cn").exists())
        self.assertFalse((self.home / ".trae").exists())

    def test_malformed_json_is_left_alone(self):
        trae_dir = self.home / ".trae-cn"
        trae_dir.mkdir()
        path = trae_dir / "hooks.json"
        path.write_text("{oops")
        _, err = self.install()
        self.assertIn("不是合法 JSON", err)
        self.assertEqual(path.read_text(), "{oops")


class QoderInstallTest(TempHomeBase):
    def qfile(self, dirname):
        return self.home / dirname / "settings.json"

    def test_international_qoder_uses_full_command_string(self):
        (self.home / ".qoder").mkdir()
        _, err = self.install(["qoder"])
        path = self.qfile(".qoder")
        self.assertTrue(path.exists(), err)
        data = json.loads(path.read_text())
        self.assertNotIn("version", data)  # version: 1 是 Trae hooks.json 专属，不写进 Qoder settings

        inject = entries(data, "SessionStart")
        self.assertEqual(len(inject), 1)
        self.assertEqual(inject[0]["type"], "command")
        self.assertNotIn("args", inject[0])
        self.assertEqual(inject[0]["timeout"], 60)
        self.assertIn(PYTHON, inject[0]["command"])
        self.assertIn(str(self.hindsight / "personal-inject.py"), inject[0]["command"])
        self.assertTrue(inject[0]["command"].endswith(" SessionStart --hook"))

        recall = entries(data, "UserPromptSubmit")
        self.assertEqual(len(recall), 1)
        self.assertNotIn("args", recall[0])
        self.assertIn(str(self.hindsight / "personal-recall.py"), recall[0]["command"])
        self.assertFalse(self.qfile(".qoder-cn").exists())

    def test_qoder_cn_dir_still_supported(self):
        (self.home / ".qoder-cn").mkdir()
        self.install(["qoder"])
        self.assertTrue(self.qfile(".qoder-cn").exists())
        self.assertFalse(self.qfile(".qoder").exists())

    def test_both_qoder_dirs_preserve_official_hooks_and_are_idempotent(self):
        for d in (".qoder", ".qoder-cn"):
            (self.home / d).mkdir()
        originals = {}
        for d in (".qoder", ".qoder-cn"):
            p = self.qfile(d)
            p.write_text(json.dumps({
                "theme": "dark",
                "hooks": {
                    "SessionStart": [{"hooks": [OFFICIAL_SESSION]}],
                    "Stop": [{"hooks": [OFFICIAL_STOP]}],
                },
            }, ensure_ascii=False, indent=2))
            originals[d] = p.read_bytes()

        self.install(["qoder"])
        for d in (".qoder", ".qoder-cn"):
            data = json.loads(self.qfile(d).read_text())
            self.assertEqual(data["theme"], "dark")
            self.assertEqual(entries(data, "Stop"), [OFFICIAL_STOP])
            session = entries(data, "SessionStart")
            self.assertEqual(session.count(OFFICIAL_SESSION), 1)
            self.assertEqual(len(session), 2)
            self.assertEqual(len(entries(data, "UserPromptSubmit")), 1)
            self.assertEqual((self.home / d / "settings.json.hindsight-backup").read_bytes(),
                             originals[d])

        snapshot = {d: self.qfile(d).read_bytes() for d in (".qoder", ".qoder-cn")}
        out2, _ = self.install(["qoder"])
        self.assertIn("已有 personal-inject.py，跳过", out2)
        for d in (".qoder", ".qoder-cn"):
            self.assertEqual(self.qfile(d).read_bytes(), snapshot[d])

    def test_missing_qoder_dirs_skip_without_creating_them(self):
        _, err = self.install(["qoder"])
        self.assertIn("~/.qoder", err)
        self.assertIn("~/.qoder-cn", err)
        self.assertIn("跳过", err)
        self.assertFalse((self.home / ".qoder").exists())
        self.assertFalse((self.home / ".qoder-cn").exists())

    def test_malformed_one_dir_does_not_block_the_other(self):
        for d in (".qoder", ".qoder-cn"):
            (self.home / d).mkdir()
        self.qfile(".qoder").write_text("{bad json")
        self.qfile(".qoder-cn").write_text("{}")
        _, err = self.install(["qoder"])
        self.assertIn("不是合法 JSON", err)
        self.assertEqual(self.qfile(".qoder").read_text(), "{bad json")
        data = json.loads(self.qfile(".qoder-cn").read_text())
        self.assertEqual(len(entries(data, "SessionStart")), 1)
        self.assertEqual(len(entries(data, "UserPromptSubmit")), 1)


class HookFlagAndOtherHostsTest(TempHomeBase):
    def test_legacy_installer_args_entry_gets_hook_flag_in_place(self):
        qdir = self.home / ".qoder"
        qdir.mkdir()
        legacy = {"type": "command", "command": PYTHON,
                  "args": ["/custom/.hindsight/personal-inject.py", "SessionStart"], "timeout": 60}
        path = qdir / "settings.json"
        path.write_text(json.dumps({"hooks": {"SessionStart": [{"hooks": [dict(legacy)]}]}}))
        before = path.read_bytes()

        self.install(["qoder"])
        data = json.loads(path.read_text())
        groups = data["hooks"]["SessionStart"]
        self.assertEqual(len(groups), 1)
        got = groups[0]["hooks"][0]
        self.assertEqual(got["command"], PYTHON)  # 不改解释器
        self.assertEqual(got["args"], ["/custom/.hindsight/personal-inject.py", "SessionStart", "--hook"])
        self.assertEqual((qdir / "settings.json.hindsight-backup").read_bytes(), before)

        after_first = path.read_bytes()
        out2, _ = self.install(["qoder"])
        self.assertIn("跳过", out2)
        self.assertEqual(path.read_bytes(), after_first)

    def test_legacy_string_command_with_quoted_space_gets_hook_suffix(self):
        qdir = self.home / ".qoder-cn"
        qdir.mkdir()
        old_cmd = '/usr/bin/python3 "/opt/u name/.hindsight/personal-inject.py" SessionStart'
        path = qdir / "settings.json"
        path.write_text(json.dumps({"hooks": {"SessionStart": [{
            "hooks": [{"type": "command", "command": old_cmd, "timeout": 60}]}]}}))
        self.install(["qoder"])
        entry = entries(json.loads(path.read_text()), "SessionStart")[0]
        self.assertEqual(entry["command"], old_cmd + " --hook")
        self.assertNotIn("args", entry)

        after_first = path.read_bytes()
        self.install(["qoder"])
        self.assertEqual(path.read_bytes(), after_first)

    def test_mixed_wrapped_and_non_dict_groups_are_left_untouched(self):
        tdir = self.home / ".trae-cn"
        tdir.mkdir()
        mixed_inject = {
            "type": "command",
            "command": '/usr/bin/python3 "/Users/u/.hindsight/personal-inject.py" SessionStart',
            "timeout": 60,
        }
        wrapped_inject = {
            "type": "command",
            "command": "env FOO=1 /usr/bin/python3 /x/personal-inject.py SessionStart",
            "timeout": 60,
        }
        personal_recall = {
            "type": "command",
            "command": "/usr/bin/python3 /x/personal-recall.py",
            "timeout": 20,
        }
        path = tdir / "hooks.json"
        path.write_text(json.dumps({
            "version": 1,
            "hooks": {
                "SessionStart": [
                    {"hooks": [OFFICIAL_SESSION, mixed_inject], "matcher": "custom"},
                    {"matcher": "x", "hooks": [wrapped_inject]},
                    "non-dict-group",
                ],
                "UserPromptSubmit": [{"hooks": [personal_recall]}],
            },
        }, ensure_ascii=False, indent=2) + "\n")
        before = path.read_bytes()
        self.install(["trae"])
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse((tdir / "hooks.json.hindsight-backup").exists())

    def test_claude_zcode_and_pi_pass_hook_flag(self):
        (self.home / ".claude").mkdir()
        self.install(["claude-code"])
        cdata = json.loads((self.home / ".claude" / "settings.json").read_text())
        cinject = entries(cdata, "SessionStart")[0]
        self.assertNotIn("args", cinject)
        self.assertTrue(cinject["command"].endswith(" SessionStart --hook"))
        self.assertNotIn("--hook", entries(cdata, "UserPromptSubmit")[0]["command"])

        (self.home / ".zcode" / "cli").mkdir(parents=True)
        self.install(["zcode"])
        zpath = self.home / ".zcode" / "cli" / "config.json"
        zdata = json.loads(zpath.read_text())
        self.assertTrue(zdata["hooks"]["enabled"])
        zev = zdata["hooks"]["events"]
        self.assertEqual(zev["SessionStart"][0]["hooks"][0]["args"],
                         [str(self.hindsight / "personal-inject.py"), "SessionStart", "--hook"])
        self.assertEqual(zev["SessionStart"][0]["hooks"][0]["timeoutMs"], 60000)
        self.assertNotIn("--hook", zev["UserPromptSubmit"][0]["hooks"][0]["args"])

        # 存量 zcode 安装器条目原地补 --hook
        legacy_args = [str(self.hindsight / "personal-inject.py"), "SessionStart"]
        zdata["hooks"]["events"]["SessionStart"] = [{"hooks": [{
            "type": "process", "command": PYTHON, "args": legacy_args, "timeoutMs": 60000}]}]
        zpath.write_text(json.dumps(zdata))
        self.install(["zcode"])
        self.assertEqual(len(zdata["hooks"]["events"]["SessionStart"]), 1)
        got = json.loads(zpath.read_text())
        self.assertEqual(got["hooks"]["events"]["SessionStart"][0]["hooks"][0]["args"],
                         legacy_args + ["--hook"])

        ts_src = (ROOT / "scripts" / "pi" / "personal-memory.ts").read_text()
        self.assertIn('["SessionStart", "--hook"]', ts_src)


class UninstallTest(TempHomeBase):
    def setUp(self):
        super().setUp()
        for name in ("personal-sync.py", "personal-tidy.py",
                     "personal-inject.py", "personal-recall.py"):
            (self.hindsight / name).write_text("# stub\n")
        (self.hindsight / "pi").mkdir()
        (self.hindsight / "pi" / "personal-memory.ts").write_text("// stub\n")
        (self.hindsight / "personal-ext-install.json").write_text("{}")

        self.fakebin = self.tmp / "bin"
        self.fakebin.mkdir()
        self.crontab_state = self.tmp / "crontab.txt"
        self.crontab_state.write_text(
            "0 5 * * * echo keep\n"
            "0 12 * * * python3 /x/.hindsight/personal-sync.py --apply\n"
            "0 3 * * * python3 /x/.hindsight/personal-sync.py --apply ; "
            "python3 /x/.hindsight/personal-tidy.py ; "
            "python3 /x/.hindsight/personal-inject.py --refresh\n"
        )
        fake_crontab = self.fakebin / "crontab"
        fake_crontab.write_text(
            "#!/bin/sh\n"
            f"STATE={shlex.quote(str(self.crontab_state))}\n"
            'if [ "$1" = "-l" ]; then cat "$STATE"; exit 0; fi\n'
            'if [ "$1" = "-" ]; then\n'
            '  tmp="$STATE.tmp.$$"\n'
            '  cat > "$tmp"\n'
            '  mv "$tmp" "$STATE"\n'
            "  exit 0\n"
            "fi\n"
            "exit 1\n"
        )
        fake_crontab.chmod(0o755)

    def run_uninstall(self):
        env = dict(os.environ)
        env["HOME"] = str(self.home)
        env["HINDSIGHT_HOME"] = str(self.hindsight)
        env["HINDSIGHT_PYTHON"] = sys.executable
        env["PATH"] = str(self.fakebin) + os.pathsep + "/usr/bin:/bin"
        return subprocess.run(["bash", str(ROOT / "uninstall.sh")],
                              env=env, capture_output=True, text=True)

    def write_trae_files(self):
        pinject = {
            "type": "command",
            "command": "/usr/bin/python3 \"~/.hindsight/personal-inject.py\" SessionStart",
            "timeout": 60,
        }
        preciprocal = {
            "type": "command",
            "command": "/usr/bin/python3 \"~/.hindsight/personal-recall.py\"",
            "timeout": 20,
        }
        # Trae CN：官方与 personal 条目混在同一个组里（真机现状）。
        cn = self.home / ".trae-cn" / "hooks.json"
        cn.parent.mkdir()
        cn.write_text(json.dumps({
            "version": 1,
            "hooks": {
                "SessionStart": [{"hooks": [OFFICIAL_SESSION, pinject]}],
                "UserPromptSubmit": [{"hooks": [OFFICIAL_PROMPT, preciprocal]}],
                "Stop": [{"hooks": [OFFICIAL_STOP]}],
            },
        }, ensure_ascii=False, indent=2))
        # 国际版：personal 单独成组，验证整组删除；官方组保留。
        intl = self.home / ".trae" / "hooks.json"
        intl.parent.mkdir()
        intl.write_text(json.dumps({
            "version": 1,
            "hooks": {
                "SessionStart": [{"hooks": [OFFICIAL_SESSION]}, {"hooks": [pinject]}],
                "UserPromptSubmit": [{"hooks": [OFFICIAL_PROMPT]}, {"hooks": [preciprocal]}],
                "Stop": [{"hooks": [OFFICIAL_STOP]}],
            },
        }, ensure_ascii=False, indent=2))
        return cn, intl

    def write_zcode_file(self):
        path = self.home / ".zcode" / "cli" / "config.json"
        path.parent.mkdir(parents=True)
        other = {"type": "process", "command": "/py", "args": ["/other.py"], "timeoutMs": 1000}
        path.write_text(json.dumps({
            "hooks": {
                "enabled": True,
                "maxOutputBytes": 32768,
                "events": {
                    "SessionStart": [
                        {"hooks": [{"type": "process", "command": "/py",
                                    "args": ["~/.hindsight/personal-inject.py", "SessionStart"],
                                    "timeoutMs": 60000}]},
                        {"matcher": "x", "hooks": [other]},
                    ],
                    "UserPromptSubmit": [
                        {"hooks": [{"type": "process", "command": "/py",
                                    "args": ["~/.hindsight/personal-recall.py"],
                                    "timeoutMs": 20000}]},
                    ],
                },
            },
        }, ensure_ascii=False, indent=2))
        return path

    def test_uninstall_removes_only_personal_entries_and_keeps_official_hooks(self):
        cn, intl = self.write_trae_files()
        zcode = self.write_zcode_file()
        cn_before, intl_before, zcode_before = (p.read_bytes() for p in (cn, intl, zcode))

        r = self.run_uninstall()
        self.assertEqual(r.returncode, 0, r.stderr)

        cn_data = json.loads(cn.read_text())
        self.assertEqual(cn_data["version"], 1)
        self.assertEqual(cn_data["hooks"]["SessionStart"], [{"hooks": [OFFICIAL_SESSION]}])
        self.assertEqual(cn_data["hooks"]["UserPromptSubmit"], [{"hooks": [OFFICIAL_PROMPT]}])
        self.assertEqual(cn_data["hooks"]["Stop"], [{"hooks": [OFFICIAL_STOP]}])
        self.assertNotIn("personal-inject.py", cn.read_text())
        self.assertNotIn("personal-recall.py", cn.read_text())
        self.assertEqual((cn.parent / "hooks.json.hindsight-backup").read_bytes(), cn_before)

        intl_data = json.loads(intl.read_text())
        self.assertEqual(intl_data["version"], 1)
        self.assertEqual(intl_data["hooks"]["SessionStart"], [{"hooks": [OFFICIAL_SESSION]}])
        self.assertEqual(intl_data["hooks"]["UserPromptSubmit"], [{"hooks": [OFFICIAL_PROMPT]}])
        self.assertEqual(intl_data["hooks"]["Stop"], [{"hooks": [OFFICIAL_STOP]}])
        self.assertEqual((intl.parent / "hooks.json.hindsight-backup").read_bytes(), intl_before)

        zc = json.loads(zcode.read_text())
        self.assertTrue(zc["hooks"]["enabled"])
        self.assertEqual(zc["hooks"]["maxOutputBytes"], 32768)
        self.assertEqual(len(zc["hooks"]["events"]["SessionStart"]), 1)
        self.assertEqual(zc["hooks"]["events"]["SessionStart"][0]["matcher"], "x")
        self.assertEqual(zc["hooks"]["events"]["UserPromptSubmit"], [])
        self.assertEqual((zcode.parent / "config.json.hindsight-backup").read_bytes(), zcode_before)

        self.assertFalse((self.hindsight / "personal-inject.py").exists())
        self.assertFalse((self.hindsight / "personal-recall.py").exists())
        self.assertFalse((self.hindsight / "personal-ext-install.json").exists())
        self.assertFalse((self.hindsight / "pi" / "personal-memory.ts").exists())

        crontab = self.crontab_state.read_text()
        self.assertIn("0 5 * * * echo keep", crontab)
        self.assertNotIn("personal-sync.py", crontab)
        self.assertNotIn("personal-inject.py", crontab)
        self.assertNotIn("personal-tidy.py", crontab)

    def test_uninstall_cleans_both_qoder_dirs_and_keeps_other_entries(self):
        cn = self.home / ".qoder-cn" / "settings.json"
        cn.parent.mkdir()
        cn.write_text(json.dumps({
            "theme": "dark",
            "hooks": {
                "SessionStart": [{"hooks": [
                    OFFICIAL_SESSION,
                    {"type": "command", "command": PYTHON,
                     "args": ["/old/.hindsight/personal-inject.py", "SessionStart"], "timeout": 60},
                ]}],
                "UserPromptSubmit": [{"hooks": [OFFICIAL_PROMPT]}],
            },
        }, ensure_ascii=False, indent=2))

        intl = self.home / ".qoder" / "settings.json"
        intl.parent.mkdir()
        intl.write_text(json.dumps({
            "hooks": {
                "SessionStart": [{"hooks": [
                    OFFICIAL_SESSION,
                    {"type": "command", "command": "/py /x/.hindsight/personal-inject.py SessionStart --hook",
                     "timeout": 60},
                ]}],
                "Stop": [{"hooks": [OFFICIAL_STOP]}],
            },
        }, ensure_ascii=False, indent=2))
        before_cn, before_intl = cn.read_bytes(), intl.read_bytes()

        r = self.run_uninstall()
        self.assertEqual(r.returncode, 0, r.stderr)

        d_cn = json.loads(cn.read_text())
        self.assertEqual(d_cn["theme"], "dark")
        self.assertEqual(entries(d_cn, "SessionStart"), [OFFICIAL_SESSION])
        self.assertEqual(entries(d_cn, "UserPromptSubmit"), [OFFICIAL_PROMPT])
        self.assertEqual((cn.parent / "settings.json.hindsight-backup").read_bytes(), before_cn)

        d_intl = json.loads(intl.read_text())
        self.assertEqual(entries(d_intl, "SessionStart"), [OFFICIAL_SESSION])
        self.assertEqual(entries(d_intl, "Stop"), [OFFICIAL_STOP])
        self.assertEqual((intl.parent / "settings.json.hindsight-backup").read_bytes(), before_intl)
        self.assertNotIn("personal-inject.py", cn.read_text() + intl.read_text())
        self.assertNotIn("personal-inject.py", self.crontab_state.read_text())

    def test_reinstall_after_uninstall_readds_only_personal_hooks(self):
        cn, intl = self.write_trae_files()
        r = self.run_uninstall()
        self.assertEqual(r.returncode, 0, r.stderr)

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            SETUP.install_hooks(["trae"], PYTHON, str(self.hindsight))

        for path in (cn, intl):
            data = json.loads(path.read_text())
            self.assertEqual(data["version"], 1)
            session = entries(data, "SessionStart")
            prompt = entries(data, "UserPromptSubmit")
            self.assertEqual(session.count(OFFICIAL_SESSION), 1)
            self.assertEqual(prompt.count(OFFICIAL_PROMPT), 1)
            self.assertEqual(entries(data, "Stop"), [OFFICIAL_STOP])
            self.assertEqual(len([e for e in session if "personal-inject.py" in e["command"]]), 1)
            self.assertEqual(len([e for e in prompt if "personal-recall.py" in e["command"]]), 1)

    def test_uninstall_is_noop_on_files_without_personal_entries(self):
        trae = self.home / ".trae-cn" / "hooks.json"
        trae.parent.mkdir()
        trae.write_text(json.dumps({"version": 1, "hooks": {
            "SessionStart": [{"hooks": [OFFICIAL_SESSION]}],
            "Stop": [{"hooks": [OFFICIAL_STOP]}]}}, ensure_ascii=False, indent=2))
        before = trae.read_bytes()
        r = self.run_uninstall()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(trae.read_bytes(), before)
        self.assertFalse((trae.parent / "hooks.json.hindsight-backup").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
