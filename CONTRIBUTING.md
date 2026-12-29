# 参与贡献

欢迎 Issue 和 PR。这个仓库规模不大，规则尽量少：**改行为要带测试，改文档要和行为一致，不把个人数据带进仓库。**

## 提 PR 的流程

1. 从 `main` 开分支，名字随意但建议 `fix/...`、`feat/...`、`docs/...`。
2. 改完后在本地跑与 CI 同一条门槛入口：

   ```bash
   bash tests/check.sh
   ```

3. 用 PR 模板填写：改动摘要、检查清单、问题、决策、涉及改动面。
4. 检查通过后合入。`main` 启用了规则（`protect-main` / `protect-main-pr-checks`）：禁止删除、强推、新建 `main`；仓库创建者有绕过（与 atlas 一致），可以直推。其他人必须走 PR，GitHub Actions 的「Repo checks」通过且分支不落后于 `main` 才能合并；不要求审批。合入方式不限（squash / merge / rebase 都可以），不自动删分支。

## 必须绿的检查

`bash tests/check.sh` 会依次检查：

- 必需文件齐全；
- `install.sh` / `uninstall.sh` / `update.sh` 的 shell 语法；
- `scripts/*.py` 和 `tests/*.py` 的 Python 语法；
- `bin/cli.js` 的 node 语法，以及 `--version` / `--help` / 未知命令退出码；
- `npm pack --dry-run` 的包内容：必需文件在，缓存/状态/清单/安装存档不在；
- `personal-tidy.py`、`personal-sync.py` 和 `personal-inject.py` 的行为：进程里起假 Hindsight API 记录请求，断言「不该改库的时候零写请求」，并用真子进程验证 reflect 超时配置、`--hook` 非阻塞、后台 worker 单飞、退役缓存失效竞态与 cron 预热行（`tests/personal_tidy_test.py`）；
- 宿主 hook（Trae、Qoder 双目录、Claude、zcode、Pi 参数）与卸载的行为：在隔离 HOME 里验证安装幂等、保留官方 coding-agent hook、存量独立组补 `--hook`、卸载只清 personal 条目（`tests/setup_hooks_test.py`）。

GitHub Actions 在 PR 和 push 到 `main` 时跑同一条命令。ruleset 对非 bypass 角色机器强制要求 `Repo checks` 通过（创建者按上面的 bypass 配置可直推）。

## 改安装 / 更新 / 注入行为

- 必须在**隔离环境**验证：假 `HOME`、stub Hindsight API、假 `crontab`。不要碰真实的 `~/.hindsight`、crontab 或宿主配置。
- 首次引导有两套交互：TTY 下是终端多选（`↑/↓` 移动、`空格` 勾选、`a` 全选/全不选、`i` 反选、`回车` 确认、`q`/`Esc` 取消），非 TTY 或 `--line-mode` 回退逗号输入。改交互要**两条路径都验证**（TUI 用 pty 冒烟）。
- 说明幂等性：重复安装是否会重复挂 hook / 重复写 cron；失败时留下什么。
- 不要删除或改写用户的 personal 库数据。唯一的例外是 `personal-tidy.py --apply`，它必须同时满足：默认模式对库只读、只按用户选的编号、退役前做同源检查、`--undo` 能撤销。新增任何会改库的代码，都要有「不该写的时候零写请求」的断言。

## 改整理脚本（personal-tidy.py）

- 测试放 `tests/`，不要放 `scripts/`：`package.json` 的 `files` 含 `scripts/`，放进去会被打进 npm 包。
- 改了提示词（`PROMPT_KEEP` / `PROMPT_PAIRS`）、留不留的口径或配对规则，要在临时自测库上用真实 Hindsight 跑一遍审计，把结果写进 PR。模型判断不稳，一次结果好不代表稳定。
- Hindsight 升级后复验两件事：对 observation 直接 PATCH 仍应返回 400；reflect 仍只使用检索类工具（接口文档的工具清单里有 `learn`，「审计不改库」依赖这一点）。
- 兼容 Python 3.8：CI 跑的是 3.12，3.9 以上才有的语法在那边抓不到。

## 改 personal 库词表 / 配置模板

- `config/personal-bank.json` 与线上配置是对应的；改词表不会重标已有记忆，PR 里要写明这个影响。
- 不要把任何真实记忆、token、机器路径写进模板。

## 不要做的事

- 不要提交个人数据、密钥、真实用户路径。
- 不要在 PR 里自己发 npm 版本：包是公开的（`hindsight-personal-ext`），版本号一旦发出去改不回来，发版由维护者从 `main` 做。
- 不要在 PR 里顺带改无关文件；保持改动面可审。

## 验证命令

```bash
bash tests/check.sh
python3 tests/personal_tidy_test.py     # 只跑行为测试，输出比 check.sh 详细
```

涉及从零安装的改动，另外手动跑一次（用临时目录，避免污染本机）：

```bash
HOME=/tmp/hpe-test bash install.sh --repo-bank coding-agent::my-project --host qoder
```
