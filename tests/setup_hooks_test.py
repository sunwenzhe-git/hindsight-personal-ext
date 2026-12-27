#!/usr/bin/env python3
"""setup.py 挂宿主 hook 与 uninstall.sh 清 hook 的行为测试（重点是 Trae）。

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
        self.assertTrue(inject[0]["command"].endswith(" SessionStart"))

        recall = entries(data, "UserPromptSubmit")
        self.assertEqual(len(recall), 1)
        self.assertEqual(recall[0]["timeout"], 20)
        self.assertIn(str(self.hindsight / "personal-recall.py"), recall[0]["command"])
        self.assertFalse(recall[0]["command"].endswith("SessionStart"))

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
