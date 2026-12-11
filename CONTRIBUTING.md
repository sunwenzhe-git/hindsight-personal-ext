# 参与贡献

欢迎 Issue 和 PR。这个仓库规模不大，规则尽量少：**改行为要带测试，改文档要和行为一致，不把个人数据带进仓库。**

## 提 PR 的流程

1. 从 `main` 开分支，名字随意但建议 `fix/...`、`feat/...`、`docs/...`。
2. 改完后在本地跑与 CI 同一条门槛入口：

   ```bash
   bash tests/check.sh
   ```

3. 用 PR 模板填写：改动摘要、检查清单、问题、决策、涉及改动面。
4. 检查通过后合入。仓库**没有启用分支保护**（与 atlas 现状一致），合入方式不限（squash / merge / rebase 都可以），不自动删分支。

## 必须绿的检查

`bash tests/check.sh` 会依次检查：

- 必需文件齐全；
- `install.sh` / `uninstall.sh` / `update.sh` 的 shell 语法；
- `scripts/*.py` 的 Python 语法；
- `bin/cli.js` 的 node 语法，以及 `--version` / `--help` / 未知命令退出码；
- `npm pack --dry-run` 的包内容：必需文件在，缓存/状态/安装存档不在。

GitHub Actions 在 PR 和 push 到 `main` 时跑同一条命令。检查失败不允许合入——这是约定，不是机器强制。

## 改安装 / 更新 / 注入行为

- 必须在**隔离环境**验证：假 `HOME`、stub Hindsight API、假 `crontab`。不要碰真实的 `~/.hindsight`、crontab 或宿主配置。
- 首次引导有两套交互：TTY 下是终端多选（`↑/↓` 移动、`空格` 勾选、`a` 全选/全不选、`i` 反选、`回车` 确认、`q`/`Esc` 取消），非 TTY 或 `--line-mode` 回退逗号输入。改交互要**两条路径都验证**（TUI 用 pty 冒烟）。
- 说明幂等性：重复安装是否会重复挂 hook / 重复写 cron；失败时留下什么。
- 不要删除或改写用户的 personal 库数据。

## 改 personal 库词表 / 配置模板

- `config/personal-bank.json` 与线上配置是对应的；改词表不会重标已有记忆，PR 里要写明这个影响。
- 不要把任何真实记忆、token、机器路径写进模板。

## 不要做的事

- 不要提交个人数据、密钥、真实用户路径。
- 不要把包发布到 npm registry（`package.json` 里 `private: true` 就是为此）。
- 不要在 PR 里顺带改无关文件；保持改动面可审。

## 验证命令

```bash
bash tests/check.sh
```

涉及从零安装的改动，另外手动跑一次（用临时目录，避免污染本机）：

```bash
HOME=/tmp/hpe-test bash install.sh --repo-bank coding-agent::my-project --host qoder
```
