# hindsight-personal-ext

给 [Hindsight](https://hindsight.ai) 加一个**个人记忆**维度。

Hindsight 官方的 coding-agent 插件做的是**仓库记忆**——每个项目一个库，存技术决策、代码事实、踩过的坑。这套加的是另一半：**关于你这个人**的记忆——你的偏好、你纠正过 AI 什么、你拍过什么板。它跨项目、跨 agent 跟着你走。

解决的问题很具体：**AI 反复被你纠正，下次还是犯同样的错。**

## 它解决什么问题

- **跨项目、跨工具失忆**：仓库记忆只在一个项目里有效，换个目录、换个宿主就从头开始。
- **纠正不产生持久学习**：你改的是这一版稿子，AI 没记住「为什么终版被你接受」，下次同类任务照样犯。
- **个人内容被埋在仓库里**：偏好、拍板混在项目库里，项目换库或结束就带不走。

这套做四件事：把个人内容从仓库库里**发现**出来（打标签）、搬进一个**独立的 personal 库**重新抽取、在每次会话和每次提问时**分层注入**回去、把库里不该留的**整理**出来（先出清单，你点头后才退役）。前三件事全程不需要你说「记一下」；整理要你自己跑、自己确认。

## 设计思想

下面每条都对应现有实现，不是愿景。

### 1. 写回交给官方插件，本仓库只做「搬运 + 注入 + 整理」

对话结束后把内容写回仓库库，这件事已经有官方 coding-agent 插件在做：它负责解析各宿主的 transcript、把路径映射成项目库、处理 MCP 连接。这些是和宿主强绑定、且官方持续维护的部分。

本仓库**不注册 Stop hook、不解析 transcript、不自己写回**，对仓库库只读。这样：

- 写回逻辑只有一份，官方插件升级时不会和我们打架；
- 本仓库的代码量集中在「怎么发现个人内容、怎么注入、怎么整理 personal 库」，不重复造轮子；
- 出了写回问题，边界很清楚——先查官方插件，再查搬运。

### 2. 个人记忆与项目记忆分库：隔离换来的「跟着你走」

Hindsight 的 bank 之间**完全隔离**。混在一个库里，就做不到「跨项目跟着你走」：项目库会随项目结束、换仓库、换机器而消失。

所以 personal 内容是**复制**到独立的 `personal` 库，不是移动——仓库库里的原文仍然保留。personal 库只有一份，跨项目、跨宿主；仓库库仍按项目分。两边的职责也不同：

| | 仓库库 | personal 库 |
|---|---|---|
| 归谁 | 某个项目 | 你这个人 |
| 分库 | 每项目一个 | 就一个 |
| 内容 | 技术决策、代码事实、踩过的坑 | 偏好、纠正、拍板、习惯 |
| 生命周期 | 项目结束就结束 | 跟着你走 |

实现上：安装器只往仓库库追加一组 `personal` 的 `entity_labels`，不动原有的 `knowledge` 组；搬运脚本只**读**仓库库，把内容写进 personal 库。

### 3. 两层注入：常驻原则与按需召回各管一段

如果把所有原则都在开场注入，结果是噪音墙——你在写代码，却被塞进「课程要一次性生成齐」。而且原则会越攒越多，开场注入会无限膨胀。

所以拆成两层，边界按「影响面」划分：

| | 常驻层（resident） | 按需层（recall） |
|---|---|---|
| 什么时候 | 会话开场（SessionStart） | 每次提问（UserPromptSubmit） |
| 放什么 | 影响每一次回复的通用沟通与协作原则 | 只在特定任务里用得上的原则（写 PPT、排查问题、做分享…） |
| 怎么来 | `reflect` 归纳，24 小时缓存 + 安装/cron 预热与后台刷新 | `recall` 按这句话检索，按分数过滤 |
| 成本 | 日常读缓存毫秒级；reflect 走预热或后台，不堵会话 | 秒级检索，不走 LLM 推理 |
| 不命中时 | 有旧缓存先用旧缓存；无可用文本则后台刷新、本次静默退出 | 没有达到阈值就什么都不注入 |

实现上：`personal-inject.py` 用 `MAX_AGE = 24h` 判断缓存是否新鲜，宿主 hook 带 `--hook` 调用（不在前台等网络），`HINDSIGHT_RESIDENT_REFLECT_TIMEOUT` 控制 reflect 超时（默认 300s）；`personal-recall.py` 只取 `types: ["observation"]`，按 `scores.final >= HINDSIGHT_RECALL_THRESHOLD` 过滤，最多 `HINDSIGHT_RECALL_MAX` 条；提问短于 4 个字符直接跳过。

### 4. 搬运的是原文，重抽的是 personal 库自己

仓库库抽取出来的 fact 会把多件事揉成一条。同一段对话，仓库库可能把「用户决定接吧」和「用户说没明白方案」揉进一条 fact；personal 库用原文重抽，能拆成两条。

揉过的 fact 文本再重抽也拆不开——信息在第一遍抽取时就已经丢了。所以搬运脚本取的是 `chunk_id` 对应的**原文**（`GET /chunks/{chunk_id}`），写进 personal 库后，由 personal 库自己的 `retain_mission` / `observations_mission` 做第二遍、更细的抽取。这是「发现」和「抽准」分开：仓库库的标签负责发现，personal 库的 mission 负责抽准。

### 5. reflect，而不是直接注入事件

自动抽取从对话里抽出来的天然是**事件**——「用户决定接吧」「用户选了 B」。直接注入事件对下次任务没用。

`reflect` 会多轮检索 + 推理，把事件归纳成**能照做的原则句**：

```
事件：用户说「没明白现在个人记忆放在哪、怎么放」
  ↓ reflect
原则：方案不清时要先讲清楚——用户表示不明白时，先把存储位置、存放方式和整体方案
      说明到用户理解，再推进实现。
```

所以常驻层注入的是 reflect 的产出，不是 observation 的原始复述。

### 6. 本地优先与隐私边界

本仓库没有服务端组件，脚本只连一个地址：`HINDSIGHT_API_URL`（默认 `http://localhost:8919`）。没有遥测、没有第三方上报、没有把数据发到别处。记忆的真相在你自己 Hindsight 的数据库里，仓库里只有脚本和配置模板。

隐私边界也要说清楚：抽取和 reflect 是 **Hindsight 后端模型**在做。如果你的 Hindsight 接的是外部 LLM，内容会按你的 Hindsight 配置发往对应服务——这由你的部署决定，不是本仓库发的。

### 7. 上下文预算：少注入、晚注入、按需注入

注入的内容会占 token，也会干扰当前任务。这里的取舍是：

- **常驻层只放通用原则**：开发机上实测 11 条 / 538 字符；不是把所有原则都塞进去。
- **按需层只注入相关的**：分数低于阈值不注入，宁可不注入也不凑数；最多 5 条。
- **用缓存与预热摊薄成本**：常驻层结果缓存 24h，安装收尾和每日搬运后预热，平时开场只读缓存（毫秒级）；缓存过期时先出旧缓存并后台刷新，reflect 不可用时也不挡住会话。
- **失败不打扰**：recall 服务不可用、没有命中、输入太短，都直接返回空，不往会话里塞错误。

### 8. 幂等、可卸载、不动用户数据

这是运维层面的四条硬约束：

- **参数有存档**：安装成功把仓库库 / 宿主 / cron 小时写到 `~/.hindsight/personal-ext-install.json`（不含任何密钥）；无参数重跑和 `update.sh` 直接复用，不要求用户记住参数。
- **安装幂等**：重复跑不会重复挂 hook、不会重复写 cron；写宿主配置前先备份成 `*.hindsight-backup`，再临时文件 + rename 原子写入，中断不会写坏全局配置。
- **可卸载**：`uninstall.sh` 只删自己注册的 hook、cron 行和脚本；用户自己的 hook、其它 cron、其它扩展原样保留。
- **不动数据**：卸载**不删** personal 库，也不动仓库库；搬运默认 dry-run，加 `--apply` 才写入；写入失败不消费去重状态，下次会重试。`personal-tidy.py --apply` 是本仓库里**唯一会改 personal 库状态**的操作，见下一节。

### 9. 整理：先出清单，你点头后才退役

搬运只往 personal 库里加。一次性的任务要求（「本次只读，不要 commit」）、单个项目里的一次性经过、重复和互相矛盾的内容会一直留着，被注入会话。`personal-tidy.py` 补上这一步，边界卡得很死：

| | 审计（默认） | 退役（`--apply 编号`） |
|---|---|---|
| 什么时候 | 每天搬运完自动跑，也可以随时手动跑 | 你看过清单、选了编号之后 |
| 动不动库 | **不动**，只写本机的状态和清单 | 把选中条目**底下的来源事实**标成失效，`--undo` 可撤销 |
| 做什么 | 逐条判断「以后还用不用得上」，找出重复和互相矛盾的 | 只动你选的编号；没有「按类别整体退役」 |

几条硬规则：

- **自动跑的只有审计。** 定时任务每天搬运完接着整理，有没审过的条目才调模型；退役永远要你自己选编号。
- **只能按编号退役。** 留不留是模型判断的，会错。清单是候选，不是结论。
- **退役前做同源检查。** 整合按标签分作用域，同一批来源事实会生成多条 observation。退役一条会连带影响同源的其它条目，所以选中的条目如果和没选中的有效观察共用来源、而且会把对方一起删掉，整次拒绝，并告诉你该补选哪些编号。
- **编号不复用。** 一条观察的正文第一次出现时拿到编号，之后一直不变；正文变了算新条目。旧清单上的编号不会指到别的条目。
- **退役有台账。** 退役过的原始记录如果又回来了（片段被重新搬运、文件被重新导入），下次审计会列在「退役过又出现」里。

实现上分两遍，都用 `reflect` 的结构化输出：第一遍逐条判断留不留；第二遍只拿留下来的条目，用 recall 找相近条目配成对，再逐对判断是不是重复或矛盾。默认模式只发 list / recall / reflect 三种请求，`tests/personal_tidy_test.py` 里有断言。

## 它怎么工作

```
你和 AI 说话
    │
    ├─ 宿主 hook 自动写回仓库库（Hindsight 官方插件，不经过本仓库）
    │      └─ 仓库库配了 entity_labels，抽取时自动给个人内容贴 personal:* 标签
    │
    ├─ 每天定时跑 personal-sync.py：捞带标签的原文片段，搬进 personal 库
    │      └─ personal 库用自己的 retain_mission 重抽：一条事实只讲一件事、只收个人内容
    │
    └─ 注入分两层
           ├─ 常驻层（会话开场）：reflect 把事件归纳成通用沟通原则，每日缓存
           └─ 按需层（你每次提问）：recall 按这句话召回，按相关度阈值过滤

整理（每天搬运后自动跑）：personal-tidy.py ──► 清单 ──► 你选编号 ──► --apply 把来源事实标成失效
```

边界要分清：**写回是官方插件的职责**，本仓库不碰；本仓库只做「搬运 + 注入 + 整理」。

## 架构

### 组件与职责

| 组件 | 文件 | 职责 | 触发方式 |
|---|---|---|---|
| 安装器 | `install.sh` + `scripts/setup.py` | 建/更新 personal 库、给仓库库加词表、挂 hook、写 cron、尽力预热常驻缓存；幂等、可回滚 | 手动执行 |
| npm CLI | `bin/cli.js` | 薄封装 `init` / `update` / `uninstall`，透传参数与退出码 | `hpe …` |
| 搬运 | `scripts/personal-sync.py` | 从仓库库捞出带 `personal:*` 标签的记忆，取 chunk 原文，写进 personal 库重抽；状态去重 | cron 每天一次 / 手动 |
| 常驻注入 | `scripts/personal-inject.py` | 会话开场调 `reflect` 归纳通用原则，结果缓存 24 小时；失败降级 | SessionStart hook |
| 按需注入 | `scripts/personal-recall.py` | 每次提问调 `recall`，按 `scores.final` 阈值过滤后注入 | UserPromptSubmit hook |
| Pi 扩展 | `scripts/pi/personal-memory.ts` | 在 Pi 上实现同样的两层（常驻只注入一次，按需每轮查） | Pi `before_agent_start` |
| 整理 | `scripts/personal-tidy.py` | 审计 personal 库出清单（对库只读）；`--apply 编号` 把选中条目的来源事实软退役，`--undo` 撤销 | cron 每天（搬运之后）/ 手动 |
| 配置模板 | `config/personal-bank.json`、`config/repo-bank-labels.json` | personal 库的 mission/词表；追加给仓库库的词表组 | 安装器读取 |
| 卸载 | `uninstall.sh` | 清 cron、宿主 hook、脚本、安装存档；不动 personal 库数据 | 手动执行 |
| 更新器 | `update.sh` | `git pull --ff-only` → 按安装存档重跑 `install.sh` | 手动执行 |

### 全链路数据流

```
① 采集 / 写回（官方插件，不经过本仓库）
   用户与 agent 对话
        └─ Stop hook ──► 仓库库 coding-agent::<项目>
                          抽取时按 entity_labels 给个人内容贴 personal:* 标签

② 同步 / 重抽（personal-sync.py，cron 每天）
   memories/list（tags=personal:*, tags_match=any_strict）
        └─► 按 chunk_id 分组
              └─► GET /chunks/{chunk_id} 取原文
                    └─► POST personal 库 /memories
                          context 明确区分 user / assistant，只让用户的话归给用户
                          └─► personal 库按自己的 retain_mission 重新抽取
   去重键：<repo_bank>::<chunk_id>，写成功才落状态；dry-run 默认不写

③ 注入 / 召回（宿主 hook）
   SessionStart ──► personal-inject.py --hook ──► 读缓存（新鲜直接用；过期先出旧缓存并后台刷新）
   UserPromptSubmit ──► personal-recall.py ──► recall（final ≥ 阈值）──► 相关条目
   Pi：同一个扩展里做两层；已注入过常驻层就不再重复，命中标记就跳过

④ 整理（cron 每天，搬运之后）
   memories/list（type=observation，state=valid）
        └─► 第一遍：reflect（结构化输出）逐条判断留不留
              └─► 第二遍：留下来的条目用 recall 找相近条目配成对，reflect 逐对判断重复 / 矛盾
                    └─► 清单 ──► --apply 编号：PATCH 选中条目的来源事实 state=invalidated（--undo 可撤销）
   常驻预热（同一 cron 行末尾）：personal-inject.py --refresh ──► 强制刷新常驻缓存（日志 personal-inject.log）

⑤ 验证（手动）
   personal-sync.py（dry-run）→ 看要搬哪些 chunk
   personal-inject.py         → 看常驻层注入内容
   personal-tidy.py           → 审计个人库，出整理清单（不改库）
   recall 的 scores.final     → 看按需层分数分布
```

### 数据与存储

- **personal 库**（Hindsight bank，默认名 `personal`）：存搬运进来后重新抽取的事实与 observation；`retain_mission` / `observations_mission` 由 `config/personal-bank.json` 下发。
- **仓库库**（每个项目一个）：本仓库只往里追加一组 `personal` 的 `entity_labels`，不动原有的 `knowledge` 组。
- **本机文件**：脚本装到 `~/.hindsight/`；去重状态 `personal-sync-state.json`、常驻层缓存 `personal-principles.json`、日志 `personal-sync.log` 也在这里。整理用的 `personal-tidy-state.json`（编号、判断结果、退役台账）和 `personal-tidy-report.md`（整理清单）也在这里，这两个文件里是记忆原文，权限 0600；常驻缓存也是 0600，旁边另有锁文件（`personal-principles.json.lock`）、失效标记（`.epoch`）和刷新日志 `personal-inject.log`。这些本地运行文件在卸载时都会保留，也**不随仓库分发**。
- **安装存档**：`~/.hindsight/personal-ext-install.json` 记仓库库 / 宿主 / cron 小时，供无参数重跑和 `update.sh` 使用；只存参数，不含密钥。
- **仓库本身**：只有脚本和配置模板，没有任何个人数据。

### 部署形态

单机部署，没有本仓库自己的服务端组件：

```
Hindsight（自托管：API 8919 + 控制台 18919 + Postgres/pgvector）
        ▲                    ▲
        │ 搬运/重抽          │ 注入/召回
        │                    │
~/.hindsight/ 脚本 ── cron 每天一次 ── 宿主 hook（SessionStart / UserPromptSubmit）
```

- 常驻进程只有 Hindsight 自己的；本仓库靠 cron + hook 触发，进程启动即结束。
- npm 全局安装只是把同一份脚本放进 `node_modules` 并由 `hpe` 调起，行为与 git clone 模式一致。
- 数据流单向：官方插件写回仓库库 → cron 搬进 personal 库 → hook 在开场/提问时注入。
- 宿主配置由安装器改写；写之前备份为 `*.hindsight-backup`，再原子写入。

### 关键生命周期

**会话进行中（写回）**：对话结束时，官方插件通过宿主注册的 Stop hook 把内容写回当前项目的仓库库（是否注册 Stop hook 由官方插件与宿主决定）。本仓库不参与这一步，也不注册 Stop hook。

**每天定时（同步）**：cron 执行 `personal-sync.py --apply --bank <库>`。脚本按 `personal:*` 标签捞记忆、按 `chunk_id` 去重、取原文、写进 personal 库。写成功才记状态；某条失败下次再试。默认 dry-run，cron 里显式加 `--apply`。

**每天定时（整理）**：搬运跑完后，`personal-tidy.py` 紧接着跑。它先把没审过的 observation 审一遍，再把新留下来的条目和相近条目配对判一遍（有没审过的才调模型，每批调一次 `reflect`，结果每批落盘），然后重写清单；这一步不改库。`--apply 编号` 才把选中条目底下的来源事实标成失效，对应的 observation 自动消失，或用剩下的来源重建。`--undo` 撤销上一次退役：原始事实恢复为有效，观察由整合自动重建（通常几秒内）。

**会话启动（常驻注入）**：宿主 hook 以 `personal-inject.py SessionStart --hook` 调用，绝不在前台等 reflect。缓存新鲜就直接输出；有旧缓存但已过期就先输出旧缓存并后台刷新；没有可用文本（缓存是失效占位/损坏文件，或还不存在）就拉起后台刷新并空输出退出。退役/撤销刚让旧缓存失效时，首场可能等后台刷新完才恢复注入——宁可这一场少注入，也不把刚退役的旧原则塞回去。手动不带 `--hook` 运行时：只有缓存文件完全不存在才前台同步 reflect（默认超时 300s）并落盘；已有缓存文件时与 `--hook` 一样优先读缓存/后台刷新。输出均为 `hookSpecificOutput.additionalContext`。所有刷新共用同一把文件锁，后台 worker 抢不到锁就退出，不会并发堆叠 LLM 调用。

**每次提问（按需召回）**：`personal-recall.py` 从 stdin 读宿主事件 JSON，取出 `prompt`；短于 4 字符跳过；调 `recall` 取 observation，按 `scores.final` 过滤、截断到最多 5 条；没有命中就什么都不输出。失败静默，不打断会话。

**会话结束（边界）**：本仓库没有自己的会话结束动作。个人内容的「入 personal 库」发生在下一次 cron，不在会话结束时；因此 personal 库与仓库库之间会有最多一天的延迟，这是设计上的取舍——换取不依赖宿主 Stop hook、不与官方插件抢写回。

### 设计取舍

为什么 personal 库要独立、为什么搬 chunk 原文而不是已经揉过的 fact、为什么用 reflect 而不是直接注入 observation、阈值是怎么测的——这些都记在 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)，包括走过的弯路。

## 前置依赖

- **Hindsight 自托管在跑**（API 默认 `http://localhost:8919`，Web 控制台 `18919`）。开发验证版本 **1.3.2**；脚本用到的 `bank config` / `reflect` / `tags_match` 接口都在这个版本上实测过。启动方式例如 `uvx hindsight-embed@1.3.2 -p local daemon start`（或你自己的部署）。
- 官方 coding-agent 插件已接好你的 coding agent，仓库记忆在自动写回。
- `python3` 3.8+（只用标准库，无第三方依赖）
- `crontab`（定时搬运用；没有可以手动跑）
- 用 pi 的话另需 Node.js（pi 1.7.0+，扩展是 `.ts`）

## 安装

两种方式，二选一。都要求 Hindsight 已经在跑；都需要 `bash`（macOS / Linux / WSL）。

### 方式一：npm 全局（推荐）

```bash
npm install -g hindsight-personal-ext
hpe init
```

`hpe init` 在终端里是**多选列表**（能探测的先探测成默认选中）：

1. 选要挂 hook 的宿主（自动探测已装的 `qoder` / `claude-code` / `zcode` / `pi` / `trae`）
2. 选要加 personal 词表的仓库库（自动列出已有的 `coding-agent::*`，列表可滚动）
3. 输入每天几点跑搬运（回车默认 3）

多选键位：`↑/↓` 移动、`空格` 勾选/取消、`a` 全选/全不选、`i` 反选、`回车` 确认、`q` 或 `Esc` 取消。纯标准库实现，不装任何依赖。

每次 `init` 都会重新进入选择；默认勾选 = 上次存档（没有存档则自动探测），所以**一路回车就是保持原装**。要改哪项就改哪项。`init` / `update` / `uninstall` 开头都会打印 `hindsight-personal-ext vX.Y.Z`。

也可以叫全名 `hindsight-personal-ext init`。安装参数、存档、引导逻辑和脚本模式完全同一套。常用命令：

```bash
hpe update       # 按上次安装参数重装；提示用 npm 更新 CLI 本身
hpe uninstall    # 清理 hook / cron / 脚本，不删 personal 库
hpe --version
hpe --help
```

包已发布到 npm registry（`hindsight-personal-ext`）；也可以从 git 地址或本地路径安装：

```bash
npm install -g git+https://github.com/sunwenzhe-git/hindsight-personal-ext
npm install -g /path/to/hindsight-personal-ext   # 本地开发
```

### 方式二：git clone（脚本模式）

```bash
git clone https://github.com/sunwenzhe-git/hindsight-personal-ext
cd hindsight-personal-ext && ./install.sh
```

首次运行同样是上面的终端多选。答案会存到 `~/.hindsight/personal-ext-install.json`：以后 `hpe init` / `./install.sh` 会重新进入选择（默认值沿用存档，回车即保持原装）；`hpe update` / `./update.sh` 直接复用存档、不提问。脚本或 CI 里可以显式传参，完全不交互：

```bash
./install.sh --repo-bank coding-agent::my-project --host qoder --host zcode
```

Trae 的 hook 由 Trae 进程在精简 PATH 下执行（只有 `/usr/bin:/bin:/usr/sbin:/sbin`），所以装 Trae 时显式指定系统 python 的绝对路径，别用 pyenv shim 或 Homebrew 路径：

```bash
HINDSIGHT_PYTHON=/usr/bin/python3 ./install.sh --host zcode --host trae
```

无参数、无存档、且 stdin 不是终端时，会直接报错退出（不会挂起等输入）。这类环境要走引导，用 `--interactive --line-mode` 并喂入逗号分隔的答案；npm 模式同理：`hpe init --interactive --line-mode`。

参数（两种模式通用）：

| 参数 | 说明 |
|---|---|
| `--repo-bank <id>` | 要加 personal 词表的仓库库，可重复。库 id 就是 Hindsight 里那个名字，比如 `coding-agent::my-project` |
| `--host <name>` | 挂 hook 的宿主：`qoder` / `claude-code` / `zcode` / `pi` / `trae`，可重复 |
| `--cron-hour <n>` | 每天几点跑搬运，默认 3（或上次安装值） |
| `--interactive` | 强制进入首次安装引导（stdin 不是终端时也可用） |
| `--line-mode` | 不做终端多选，回退到逗号输入（脚本/非 TTY 用） |
| `--no-cron` / `--no-hooks` | 跳过对应步骤 |

幂等，重复跑不会重复挂。写宿主配置前会把原文件备份成 `*.hindsight-backup`（已有备份不覆盖），再原子写入。cron 里会自动带上 `--repo-bank` 指定的库，不会搬错库。

**常驻层预热**：安装最后会做尽力预热（`--preheat`：缓存已新鲜或已有刷新在跑就不调 LLM 直接跳过；无新鲜缓存才同步调一次 reflect）。慢 LLM 后端首次 reflect 实测可能需要几十秒到 3 分钟甚至更久（有实测 165s 的案例），所以安装时会先打印提示；预热放在安装参数存档落盘之后，超时（reflect 超时 + 60s）或失败只告警、不影响安装成功。每日 cron 按「搬运 → 整理 → `personal-inject.py --refresh`」顺序强制刷新缓存（用 `--refresh` 而不是普通调用，避免缓存年龄差几分钟不满 24h 被误判新鲜而一直跳过）。预热/刷新日志统一在常驻缓存同目录的 `personal-inject.log`（默认 `~/.hindsight/personal-inject.log`）。

**词表只对新写入生效（安装后的合理预期）**：安装器给仓库库追加的 `entity_labels` 只对**之后新写入**的记忆自动打 `personal:*` 标签，历史已写入的未打标记忆不会自动补标。因此新装的 `personal` 库一开始是空的，**不会装完立刻就有历史个人原则**；`personal-sync.py` 按 `personal:*` 标签捞片段（`any_strict`），只搬已经带标签的内容——装完手动跑一次 `personal-sync.py` 也不会把未打标的历史对话搬进来。想快速积累靠后续对话自然沉淀；确需回填历史文档要在 Hindsight 里 reprocess（成本高，先确认值得做）。

## 更新

npm 全局模式：

```bash
hpe update
```

命令开头会打印 `hindsight-personal-ext vX.Y.Z`，并提示用 `npm update -g hindsight-personal-ext`（或重新 `npm install -g <源>`）更新 CLI 本身——**不会自动执行**；然后按 `~/.hindsight/personal-ext-install.json` 里的参数重跑安装并提示重启宿主。`update` **不会重新提问**。

git clone 模式：

```bash
cd hindsight-personal-ext && ./update.sh
```

`update.sh` 做三件事：`git pull --ff-only` → 按安装存档重跑 `install.sh` → 提示重启宿主。可重复执行。

出错时会给下一步：

- 目录不是 git 仓库：重新 clone（npm 模式用 `hpe update`，不走 git pull）；
- 没有安装存档：先跑一次 `./install.sh` 或 `hpe init`；
- pull 失败（本地改动 / 网络 / 分叉）：先 `git status` 处理。

版本：npm 包版本见 `package.json`（从 `0.1.0` 起）；git clone 模式以 git 历史为准。手动更新仍然是拉代码 + 重装：

```bash
cd hindsight-personal-ext
git pull
./install.sh
```

（有存档后不带参数即可；传参会覆盖存档里的对应项。）

- **脚本会被覆盖**：`~/.hindsight/` 下的四个 python 脚本和 Pi 扩展会更新成仓库版本。
- **hook 幂等与存量迁移**：已有的 personal 条目不会重复挂。安装器只给「安装器自己生成的独立组」里的存量 `personal-inject.py` 条目原地补 `--hook`（参数形式在 `args` 末尾加、字符串形式在 `command` 末尾加，解释器和脚本路径不动，首次改动前照常备份，再跑一次零写入）；混在官方 hook 同组、带 shell/env 包装或额外参数的自定义条目**不改写**。自定义条目想完全非阻塞可手动在命令末尾加 `--hook`（不加时过期缓存也会立即返回）。若要卸载后重装重置 hook，注意 `uninstall.sh` 会删除 `personal-ext-install.json` 安装存档——先备份该文件，或重装时显式带上原来的 `--repo-bank`/`--host` 参数，否则非 TTY 下无参重跑会报错。
- **cron 幂等**：先删掉旧的 `personal-sync.py` 行再写新行（一行里串了搬运、整理、常驻缓存刷新，卸载也按 `personal-sync.py` 整行移除），不会重复；新行会带 `--bank`。不传 `--repo-bank` 时跳过 cron，原有 cron 不动；没有 cron 时也仍有过期先出旧缓存 + 后台刷新兜底。
- **要重启宿主**：hook 配置在宿主启动时读取，新增或改动的条目重启后生效；只更新脚本文件的话，下一次 hook 调用就用新脚本。
- **数据不动**：personal 库、仓库库、去重状态都不迁移、不清空。
- **常驻缓存刷新**：常驻层缓存 24h 有效，安装与每日 cron 预热；要立刻按当前库内容重新生成，运行 `python3 ~/.hindsight/personal-inject.py --refresh`（不要手动删缓存文件——删文件后 `--hook` 首场只能先起后台刷新、当场无注入）。

更新后按下一节验证。

## 验证

```bash
# 库名换成你安装时 --repo-bank 给的那个
python3 ~/.hindsight/personal-sync.py --bank coding-agent::my-project            # dry-run，看要搬什么
python3 ~/.hindsight/personal-sync.py --bank coding-agent::my-project --apply    # 真搬一次
python3 ~/.hindsight/personal-inject.py          # 看常驻层注入内容
python3 ~/.hindsight/personal-tidy.py            # 审计个人库，出整理清单（不改库）
python3 ~/.hindsight/personal-tidy.py --show     # 再看一遍清单，不连 API
```

（cron 里的库名是安装时自动写进去的；手动跑要自己带 `--bank`，或设 `HINDSIGHT_REPO_BANKS`。）

整理清单里确认要退役的，用 `--apply 编号`（可以写 `3,5-9`）；确认要留的用 `--keep 编号`；退错了 `--undo`。清单是候选不是结论，先过一眼再动手。

然后开一个新会话，开场应该看到〈个人记忆 · Hindsight personal 库〉那段；提一个具体任务（比如「帮我写个 PPT」），应该额外看到〈个人记忆 · 按需召回〉。

## 宿主支持

| 宿主 | 仓库记忆 | 个人常驻层 | 个人按需层 |
|---|---|---|---|
| Claude Code | 官方插件 | ✓ | ✓ |
| Qoder（国际版 / 中国版） | 用 Claude Code 的 hook 入口（官方无 Qoder 集成，但 hook 协议一致） | ✓ | ✓ |
| zcode | 官方插件 | ✓ | ✓ |
| pi | 官方插件 | ✓ | ✓ |
| Trae（Trae CN / 国际版） | 官方插件 | ✓ | ✓ |
| 其他官方支持的 harness | ✓ | 需要照 `scripts/setup.py` 里的格式加一个分支 | |

Qoder 国际版配置在 `~/.qoder/settings.json`，中国版在 `~/.qoder-cn/settings.json`：安装器自动探测时识别任一目录；显式传 `--host qoder` 时存在哪个写哪个、两个都存在就都写、都不存在则跳过且不创建目录。`uninstall.sh` 同样清理这两个文件里的 personal 条目。Qoder 的 hook 协议实测与 Claude Code 一致（stdin 带 `session_id` / `transcript_path` / `cwd` / `hook_event_name` / `stop_hook_active`，transcript 是同构 JSONL），所以直接用 Claude Code 的 hook 入口；用户级 `settings.json` 里统一写整条 `command` 字符串（按 shell 引号规则拼绝对路径，不生成 `args` 字段，也不加 Trae 的 `version: 1`）。从旧版升级的存量 Qoder `args` 条目只会原地补 `--hook`、不强制改格式；如果想换成字符串形式，手动把 `command` 改为 `<python绝对路径> <personal-inject.py绝对路径> SessionStart --hook` 并删掉 `args`（用展开后的绝对路径，别在引号里写 shell 不会展开的 `~`）。

Trae 的 hooks 在 `~/.trae-cn/hooks.json`（国际版 `~/.trae/hooks.json`），格式与 Claude Code 一致（整条 `command` 字符串、`timeout` 秒、顶层 `version: 1`），并且与官方 coding-agent 插件共用同一个文件；安装器只追加/移除含 `personal-inject.py` / `personal-recall.py` 的条目，不碰官方 hook。Trae 进程的 PATH 只有 `/usr/bin:/bin:/usr/sbin:/sbin`，安装时请用 `HINDSIGHT_PYTHON=/usr/bin/python3` 指定系统 python 的绝对路径。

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
| `HINDSIGHT_RESIDENT_REFLECT_TIMEOUT` | `300` | 常驻层一次 reflect 的超时秒数（非法、非有限或 ≤0 回退 300）；需对宿主 / cron 进程环境可见才生效 |
| `HINDSIGHT_CACHE_FILE` | `~/.hindsight/personal-principles.json` | 常驻层缓存 |
| `HINDSIGHT_STATE_FILE` | `~/.hindsight/personal-sync-state.json` | 搬运去重状态 |
| `HINDSIGHT_TIDY_STATE` | `~/.hindsight/personal-tidy-state.json` | 整理的编号、判断结果、退役台账 |
| `HINDSIGHT_TIDY_REPORT` | `~/.hindsight/personal-tidy-report.md` | 整理清单 |
| `HINDSIGHT_TIDY_BATCH` | `40` | 整理第一遍每批送审几条 |
| `HINDSIGHT_TIDY_DEBUG` | 关 | 设为 `1`：把每批送审内容和模型的原样返回记到状态文件旁的 `.debug.log` |
| `HINDSIGHT_PYTHON` | `python3` | python 解释器（Trae 宿主建议显式传 `/usr/bin/python3`） |
| `HINDSIGHT_HOME` | `~/.hindsight` | 脚本安装目录 |

**词表可以改**：`config/personal-bank.json` 里的 `entity_labels` 定义了七个类型（纠正 / 拍板 / 偏好 / 表态 / 新事实 / 踩坑 / 差值）。改成你自己的分类，重新跑 `install.sh` 即可——但注意**改词表不重标已有记忆**，只对新写入生效。

## 卸载

```bash
./uninstall.sh
```

清掉 cron、hook、脚本。**不删 personal 库里的数据**——那是你的记忆。

## 已知限制

- **personal 库需要时间积累**。刚建库时 observation 还停在事件复述阶段，要跑几天、有多条证据后 reflect 才能归纳出稳定原则。
- **抽取由 LLM 判定，会错也会漏**。`optional` 默认 true，模型觉得不适用就不贴。
- **personal 库比仓库库晚最多一天**。同步靠 cron，不在会话结束时触发。
- **改词表不重标老记忆**。要重标得 reprocess 文档（成本高）。
- **page 搜索不能按 tag 过滤**（Hindsight 服务端不支持），别设计成靠 tag 精确取全部；召回走 recall/reflect。
- **Qoder 的 MCP 侧 workspace 是 `/`**（hook 侧 cwd 正确）。跨 bank 的 MCP 工具要靠 `HINDSIGHT_MCP_PROJECT_CWD` 修正。
- **cron 依赖宿主系统**：macOS 上可能需要在「完全磁盘访问」里给 cron 权限；没有 crontab 就手动跑。
- **pi 的按需层**依赖 `BeforeAgentStartUserEvent.prompt` 字段（1.7.0 有）。
- **阈值是实测值**：0.15 来自开发机的少量 query，不是普适最优。
- **整理清单是候选，不是结论**。留不留由模型判断，会错，所以只能按编号退役，不能按类别整体退役。
- **整理只审 observation**。没有生成 observation 的原始事实不会被审到，它们仍可能被常驻层的 reflect 读到。
- **有些矛盾库里找不到**。推翻某条说法的那句话如果不在库里，脚本无从对比。
- **撤销恢复的是原始事实**。观察由整合自动重建，是否重建、怎么措辞由整合决定。
- **整理的判断有波动**。同一批条目多跑几次，结论会变一些，所以清单是候选：拿不准的先 `--keep`，确认是一次性的再退。

## 数据主权

所有数据都在你自己的 Hindsight 里。这个仓库只发脚本和配置模板，不含任何个人数据，脚本只连 `HINDSIGHT_API_URL`（默认 localhost）。注意：记忆的**抽取与 reflect 归纳由你配置的 Hindsight 后端模型完成**，如果那个模型接的是外部 LLM，内容会按你的 Hindsight 配置发往对应服务——这由你的部署决定，不是本仓库发的。整理时会把 observation 的正文发给 `reflect` 做判断，走的也是这个后端；整理清单和状态文件里是记忆原文，只在本机，权限 0600。

## 文档

- [ARCHITECTURE.md](docs/ARCHITECTURE.md) — 设计取舍、阈值怎么定的、踩过什么坑
- [TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md) — API 挂了、cron 没跑、召回不准怎么查

## 贡献 / PR

见 [CONTRIBUTING.md](CONTRIBUTING.md)。本地门槛检查与 GitHub Actions 是同一条入口：

```bash
bash tests/check.sh
```

`main` 启用了 ruleset（要求 PR 与 `Repo checks` 通过，创建者配置了 bypass 可直推，详见 `CONTRIBUTING.md`）；PR 模板在 `.github/PULL_REQUEST_TEMPLATE.md`。

## License

Apache-2.0
