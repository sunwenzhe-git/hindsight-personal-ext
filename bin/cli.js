#!/usr/bin/env node
"use strict";

// 薄封装：只负责找包内脚本、透传参数和退出码，不复制安装逻辑。
// 真正的安装/更新/卸载都在 install.sh / update.sh / uninstall.sh 里。

const { spawnSync } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");

const REAL = fs.realpathSync(__filename);
const ROOT = path.resolve(path.dirname(REAL), "..");
const pkg = JSON.parse(fs.readFileSync(path.join(ROOT, "package.json"), "utf8"));

const USAGE = `hindsight-personal-ext ${pkg.version}

用法：
  hpe init [安装参数...]      首次安装；无参数且在终端里会进入引导
  hpe update [安装参数...]    按上次安装参数重装（CLI 自身用 npm 更新）
  hpe uninstall               清理 hook / cron / 脚本（不删 personal 库）
  hpe --version | -v
  hpe --help | -h

安装参数（同 install.sh）：
  --repo-bank <id>            要加 personal 词表的仓库库，可重复
  --host <name>               qoder / claude-code / zcode / pi / trae，可重复
  --cron-hour <n>             每天几点跑搬运，默认 3（或上次安装值）
  --no-cron / --no-hooks      跳过对应步骤
  --interactive               强制进入首次安装引导（stdin 不是终端时也可用）
`;

function runScript(script, args) {
  const r = spawnSync("bash", [path.join(ROOT, script), ...args], {
    cwd: ROOT,
    stdio: "inherit",
    env: { ...process.env, HPE_CLI_VERSION: pkg.version, HPE_HEADER_PRINTED: "1" },
  });
  if (r.error) {
    console.error(`无法执行 ${script}：${r.error.message}`);
    return 1;
  }
  if (r.signal) {
    console.error(`${script} 被信号中断：${r.signal}`);
    return 1;
  }
  return r.status === null ? 1 : r.status;
}

function main(argv) {
  const first = argv[0];

  if (!first || first === "--help" || first === "-h") {
    console.log(USAGE);
    return 0;
  }
  if (first === "--version" || first === "-v") {
    console.log(pkg.version);
    return 0;
  }

  const rest = argv.slice(1);

  if (first === "init" || first === "update" || first === "uninstall") {
    console.log(`hindsight-personal-ext v${pkg.version}`);
  }

  switch (first) {
    case "init":
      return runScript("install.sh", rest);

    case "update": {
      console.log("更新 CLI 本身：npm update -g hindsight-personal-ext（不会自动执行）");
      console.log("从 git 安装的也可重新 npm install -g <源>。");
      console.log("按上次安装参数重跑安装…\n");
      const code = runScript("install.sh", ["--reuse-saved", ...rest]);
      if (code === 0) {
        console.log("\n更新完成。宿主在启动时读取 hook 配置，请重启宿主后再开新会话。");
      }
      return code;
    }

    case "uninstall": {
      const code = runScript("uninstall.sh", rest);
      if (code === 0) {
        console.log("如需移除全局命令：npm uninstall -g hindsight-personal-ext");
      }
      return code;
    }

    default:
      console.error(`未知命令：${first}\n`);
      console.log(USAGE);
      return 2;
  }
}

process.exit(main(process.argv.slice(2)));
