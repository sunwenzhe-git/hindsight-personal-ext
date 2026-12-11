# hindsight-personal-ext

给 [Hindsight](https://hindsight.ai) 加一个**个人记忆**维度。

Hindsight 官方的 coding-agent 插件做的是**仓库记忆**——每个项目一个库，存技术决策、代码事实、踩过的坑。这套加的是另一半：**关于你这个人**的记忆——你的偏好、你纠正过 AI 什么、你拍过什么板。它跨项目、跨 agent 跟着你走。

解决的问题很具体：**AI 反复被你纠正，下次还是犯同样的错。**

## 它怎么工作

```
你和 AI 说话
    │
    ├─ 宿主 hook 自动写回仓库库（Hindsight 官方插件）
    │      └─ 仓库库配了 entity_labels，抽取时自动给个人内容贴 personal:* 标签
    │
    ├─ 每天定时跑 personal-sync.py：捞带标签的原文片段，搬进 personal 库
    │      └─ personal 库用自己的 retain_mission 重抽：一条事实只讲一件事、只收个人内容
    │
    └─ 注入分两层
           ├─ 常驻层（会话开场）：reflect 把事件归纳成通用沟通原则，每日缓存
           └─ 按需层（你每次提问）：recall 按这句话召回，按相关度阈值过滤
```

全程不需要你说「记一下」，也不需要 AI 自觉判断该不该记。

### 为什么分两层

全量注入 26 条原则是噪音墙——你在写代码，却被注入「课程要一次性生成齐」。而且原则会越攒越多。

- **常驻层**只放影响每一次回复的：怎么说话、怎么提问、怎么推进（实测 11 条，538 字符）
- **按需层**按你这句话去 recall，只注入真正相关的。你说「帮我写个 PPT」才捞到「分享稿按现场说话写」；你说「写代码」就什么都不注入。

阈值用 `recall` 返回的 `scores.final`：实测真相关的第一名 > 0.5，不相关的 < 0.07，默认卡 0.15。这是开发机上的实测值，**你的数据分布可能不同**——先跑几次看分数，再用 `HINDSIGHT_RECALL_THRESHOLD` 调。

### 为什么中间要有 reflect

自动抽取从对话里抽出来的天然是**事件**——「用户决定接吧」「用户选了 B」。这些对下次任务毫无用处。

`reflect` 会多轮检索 + 推理，把事件归纳成**能照做的原则句**：

```
事件：用户说「没明白现在个人记忆放在哪、怎么放」
  ↓ reflect
原则：方案不清时要先讲清楚——用户表示不明白时，先把存储位置、存放方式和整体方案
      说明到用户理解，再推进实现。
```

## 前置依赖

- **Hindsight 自托管在跑**（API 默认 `http://localhost:8919`，Web 控制台 `18919`）。开发验证版本 **1.3.2**；脚本用到的 `bank config` / `reflect` / `tags_match` 接口都在这个版本上实测过。启动方式例如 `uvx hindsight-embed@1.3.2 -p local daemon start`（或你自己的部署）。
- 官方 coding-agent 插件已接好你的 coding agent，仓库记忆在自动写回。
- `python3` 3.8+（只用标准库，无第三方依赖）
- `crontab`（定时搬运用；没有可以手动跑）
- 用 pi 的话另需 Node.js（pi 1.7.0+，扩展是 `.ts`）

## 安装

```bash
git clone https://github.com/sunwenzhe-git/hindsight-personal-ext
cd hindsight-personal-ext

./install.sh --repo-bank coding-agent::my-project --host qoder --host zcode
```

参数：

| 参数 | 说明 |
|---|---|
| `--repo-bank <id>` | 要加 personal 词表的仓库库，可重复。库 id 就是 Hindsight 里那个名字，比如 `coding-agent::my-project` |
| `--host <name>` | 挂 hook 的宿主：`qoder` / `claude-code` / `zcode` / `pi`，可重复 |
| `--cron-hour <n>` | 每天几点跑搬运，默认 3 |
| `--no-cron` / `--no-hooks` | 跳过对应步骤 |

幂等，重复跑不会重复挂。写宿主配置前会把原文件备份成 `*.hindsight-backup`（已有备份不覆盖），再原子写入。

## 验证

```bash
# 库名换成你安装时 --repo-bank 给的那个
python3 ~/.hindsight/personal-sync.py --bank coding-agent::my-project            # dry-run，看要搬什么
python3 ~/.hindsight/personal-sync.py --bank coding-agent::my-project --apply    # 真搬一次
python3 ~/.hindsight/personal-inject.py          # 看常驻层注入内容
```

（cron 里的库名是安装时自动写进去的；手动跑要自己带 `--bank`，或设 `HINDSIGHT_REPO_BANKS`。）

然后开一个新会话，开场应该看到〈个人记忆 · Hindsight personal 库〉那段；提一个具体任务（比如「帮我写个 PPT」），应该额外看到〈个人记忆 · 按需召回〉。

## 宿主支持

| 宿主 | 仓库记忆 | 个人常驻层 | 个人按需层 |
|---|---|---|---|
| Claude Code | 官方插件 | ✓ | ✓ |
| Qoder | 用 Claude Code 的 hook 入口（官方无 Qoder 集成，但 hook 协议一致） | ✓ | ✓ |
| zcode | 官方插件 | ✓ | ✓ |
| pi | 官方插件 | ✓ | ✓ |
| 其他官方支持的 harness | ✓ | 需要照 `scripts/setup.py` 里的格式加一个分支 | |

Qoder 的 hook 协议实测与 Claude Code 一致（stdin 带 `session_id` / `transcript_path` / `cwd` / `hook_event_name` / `stop_hook_active`，transcript 是同构 JSONL），所以直接用 Claude Code 的 hook 入口。

## 配置

全部走环境变量，默认值开箱可用：

| 变量 | 默认 | 说明 |
|---|---|---|
| `HINDSIGHT_API_URL` | `http://localhost:8919` | Hindsight API |
| `HINDSIGHT_PERSONAL_BANK` | `personal` | personal 库名 |
| `HINDSIGHT_REPO_BANKS` | — | 逗号分隔的仓库库，供 `personal-sync.py` 使用；安装时仍用 `--repo-bank`，并会写进 cron |
| `HINDSIGHT_RECALL_THRESHOLD` | `0.15` | 按需层相关度阈值 |
| `HINDSIGHT_RECALL_MAX` | `5` | 按需层最多注入几条 |
| `HINDSIGHT_RESIDENT_QUERY` | 内置问句 | 常驻层归纳用的提问 |
| `HINDSIGHT_CACHE_FILE` | `~/.hindsight/personal-principles.json` | 常驻层缓存 |
| `HINDSIGHT_STATE_FILE` | `~/.hindsight/personal-sync-state.json` | 搬运去重状态 |
| `HINDSIGHT_PYTHON` | `python3` | python 解释器 |
| `HINDSIGHT_HOME` | `~/.hindsight` | 脚本安装目录 |

**词表可以改**：`config/personal-bank.json` 里的 `entity_labels` 定义了七个类型（纠正 / 拍板 / 偏好 / 表态 / 新事实 / 踩坑 / 差值）。改成你自己的分类，重新跑 `install.sh` 即可——但注意**改词表不重标已有记忆**，只对新写入生效。

## 卸载

```bash
./uninstall.sh
```

清掉 cron、hook、脚本。**不删 personal 库里的数据**——那是你的记忆。

## 数据主权

所有数据都在你自己的 Hindsight 里。这个仓库只发脚本和配置模板，不含任何个人数据，脚本只连 `HINDSIGHT_API_URL`（默认 localhost）。注意：记忆的**抽取与 reflect 归纳由你配置的 Hindsight 后端模型完成**，如果那个模型接的是外部 LLM，内容会按你的 Hindsight 配置发往对应服务——这由你的部署决定，不是本仓库发的。

## 文档

- [ARCHITECTURE.md](docs/ARCHITECTURE.md) — 设计取舍、阈值怎么定的、踩过什么坑
- [TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md) — API 挂了、cron 没跑、召回不准怎么查

## License

Apache-2.0
