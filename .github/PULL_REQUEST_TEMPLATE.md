## 本次改动摘要

一句话概括这个 PR 解决的问题和改动核心：

---

## 检查清单

- [ ] 本地 `bash tests/check.sh` 通过（与 GitHub Actions 同一条入口）
- [ ] 涉及安装 / 更新 / 注入行为：已在隔离环境验证（假 HOME + stub API + 假 crontab），没碰真实 `~/.hindsight`、crontab、宿主配置
- [ ] 涉及 npm 包：`npm pack --dry-run` 内容检查通过，没有把缓存 / 状态 / 安装存档打进去
- [ ] 涉及 personal 库词表：已说明「改词表不重标已有记忆」的影响
- [ ] 文档与代码行为一致

---

## 问题现象

在什么场景下发现了什么问题 / 误报 / 缺口：

---

## 核心决策与取舍

最终选择的解法，以及否决了哪些备选方案：

---

## 涉及改动面

- [ ] 安装 / 更新 / 卸载（`install.sh`、`update.sh`、`uninstall.sh`、`scripts/setup.py`）
- [ ] 搬运 / 注入 / 召回（`scripts/personal-*.py`、`scripts/pi/`）
- [ ] npm CLI（`bin/cli.js`、`package.json`）
- [ ] 库配置模板（`config/`）
- [ ] 文档（`README.md`、`docs/`）
- [ ] 测试 / CI（`tests/`、`.github/`）
