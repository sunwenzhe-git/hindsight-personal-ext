# 排查

## 先确认链路通到哪一环

```bash
# 1. Hindsight API 活着吗
curl -s http://localhost:8919/health

# 2. personal 库存在吗、有哪些库（GET /banks/{id} 是 405，要从列表里找）
curl -s "http://localhost:8919/v1/default/banks" | python3 -c "
import json,sys
d = json.load(sys.stdin); banks = d if isinstance(d, list) else d.get('banks', [])
print([b.get('bank_id') for b in banks])"

# 3. 仓库库贴上 personal 标签了吗
curl -s "http://localhost:8919/v1/default/banks/coding-agent%3A%3Amy-project/tags" | python3 -m json.tool

# 4. 搬运要搬什么（dry-run；库名换成你的）
python3 ~/.hindsight/personal-sync.py --bank coding-agent::my-project

# 5. 常驻层注入什么
python3 ~/.hindsight/personal-inject.py
```

哪一步断了，问题就在那一环。（若刚做过退役/撤销，旧常驻缓存已被标记失效，后台可能正在重新归纳；想立即前台看最新结果，跑 `python3 ~/.hindsight/personal-inject.py --refresh`。）

## 仓库库没有 personal 标签

**症状**：`personal-sync.py` 报「带 personal 标签的记忆 0 条」，但你确实聊过个人偏好。

**原因**：`entity_labels` 是**库级配置**，只对配置之后新写入的内容生效。

```bash
# 确认仓库库配了 personal 组
curl -s "http://localhost:8919/v1/default/banks/coding-agent%3A%3Amy-project/config" \
  | python3 -c "import json,sys; print([g['key'] for g in json.load(sys.stdin)['config'].get('entity_labels',[])])"
```

没有就重跑 `./install.sh --repo-bank coding-agent::my-project`。已有的老记忆不会被重标（要重标得 reprocess 文档，成本高）。

## cron 没跑

**症状**：personal 库好几天没更新。

```bash
crontab -l | grep personal-sync          # 条目还在吗
tail -20 ~/.hindsight/personal-sync.log  # 有日志吗
```

**没日志**：cron 可能没权限（macOS 的完全磁盘访问）。手动跑一次确认脚本本身没问题：

```bash
python3 ~/.hindsight/personal-sync.py --bank coding-agent::my-project --apply
```

**有日志但报连接被拒**：Hindsight API 当时挂了。keeper/守护进程拉起来之后下次就好。

## hook 没触发

**症状**：新会话开场没有〈个人记忆〉那段。

先手动跑脚本确认它能出内容：

```bash
python3 ~/.hindsight/personal-inject.py | head -c 300
```

- **有输出** → hook 没挂上或宿主没加载新配置。检查宿主配置：
  - Qoder：`~/.qoder/settings.json`（国际版）或 `~/.qoder-cn/settings.json`（中国版）的 `hooks.SessionStart`
  - Claude Code：`~/.claude/settings.json` 同结构
  - zcode：`~/.zcode/cli/config.json` 的 `hooks.events.SessionStart`
  - pi：`~/.pi/agent/settings.json` 的 `extensions`
  - Trae：`~/.trae-cn/hooks.json`（国际版 `~/.trae/hooks.json`）的 `hooks.SessionStart`
- **没输出** → 先看 `~/.hindsight/personal-inject.log`：可能是冷缓存后台刷新还没算完（等一两分钟再看）、刚退役/撤销后正在重算、personal 库还是空的，或者 reflect 报错/超时（默认 300s，见下）。

**Qoder 国际版没挂上 hook**：0.1.6 及更早版本写死了 `~/.qoder-cn`。升级到 ≥0.1.7 后：上次安装参数存档（`~/.hindsight/personal-ext-install.json`）里含 `qoder` 的（比如当时显式传过 `--host qoder`），执行 `npm update -g hindsight-personal-ext && hpe update` 会自动补写 `~/.qoder/settings.json`；存档里不含 `qoder` 的执行 `hpe init --host qoder`（或在 `hpe init` 引导里勾选 qoder）。新写的 Qoder 条目是整条 `command` 字符串（含 `SessionStart --hook`）；旧版 `command + args` 条目只会原地补 `--hook` 不强制改格式，要换成字符串形式就按 README「宿主支持」一节手动改。改完重启 Qoder。

**Trae 的 hook 找不到解释器**：Trae 进程的 PATH 只有 `/usr/bin:/bin:/usr/sbin:/sbin`，`/opt/homebrew/bin` 和 pyenv shim 都不在其中。hook 命令里必须是稳定绝对路径，直接手动把 `hooks.json` 里 personal 条目的解释器改成 `/usr/bin/python3` 即可；或用 `HINDSIGHT_PYTHON=/usr/bin/python3` 重装——重装前若要重置已有条目，注意 `./uninstall.sh` 会删掉 `personal-ext-install.json` 安装存档，先备份它，或重装时显式带全 `--repo-bank`/`--host` 参数。

**常驻层超时或开场等很久**：宿主 hook 自身超时只有 60 秒，所以 0.1.7 起新装/迁移后的 hook 带 `--hook`，绝不在前台等 reflect（快/慢 LLM 都不会让开场卡住）。反映耗时长属于后端速度问题：默认 reflect 超时已从写死 120s 提到 300s，可用环境变量 `HINDSIGHT_RESIDENT_REFLECT_TIMEOUT` 调整（非正数、`nan`、`inf` 等非法值回退 300）。注意宿主 hook 和 cron 读的是**各自进程的环境变量**，只写在 shell `.zshrc` 里对 GUI 启动的宿主和 cron 不一定生效；慢后端建议靠安装预热与每日 cron 末尾的 `--refresh` 提前把缓存算好，临时手动预热/强制刷新用 `python3 ~/.hindsight/personal-inject.py --refresh`。日志在常驻缓存同目录的 `personal-inject.log`（默认 `~/.hindsight/personal-inject.log`）。

**配置改了不生效**：多数宿主在启动时读配置，重启一次。

## 按需层召回不准

**症状**：该注入的没注入，或者注入了不相关的。

看分数分布：

```bash
curl -s -X POST "http://localhost:8919/v1/default/banks/personal/memories/recall" \
  -H "Content-Type: application/json" \
  -d '{"query":"你的实际提问","types":["observation"],"prefer_observations":true}' \
  | python3 -c "
import json,sys
for m in json.load(sys.stdin)['results'][:5]:
    print(round(m['scores']['final'],4), (m.get('text') or '')[:60])
"
```

真相关的应该 > 0.5，不相关的 < 0.07。如果你的数据分布不是这样，调 `HINDSIGHT_RECALL_THRESHOLD`。

**什么都不注入**：这通常是对的——说明没有真正相关的原则。别为了「有注入」把阈值降到 0。

## 记忆把 AI 的话算成你说的

**症状**：personal 库里出现「用户说 XXX」，但那其实是 AI 说的。

**原因**：搬运时 `context` 没区分说话人。`scripts/personal-sync.py` 里已经写死了区分（user turns / assistant turns），如果你改过这段，检查一下。

修已有数据：跑一遍整理，在清单里找到它，`--apply 编号`。

**不能直接 PATCH observation**：服务器会返回 400（observation 是从来源派生的，会重新生成）。要做的是把它底下的来源事实标成失效：

```bash
# 1. 找到这条 observation，看它的 source_memory_ids
curl -s "http://localhost:8919/v1/default/banks/personal/memories/list?type=observation&q=说错的那几个字" | python3 -m json.tool

# 2. 对每个来源事实做软退役（可逆：把 state 改回 valid 就恢复）
curl -s -X PATCH "http://localhost:8919/v1/default/banks/personal/memories/{来源事实的 id}" \
  -H "Content-Type: application/json" \
  -d '{"state":"invalidated","reason":"归属错误"}'
```

## 整理清单

每天搬运完会自动审计一次。下面是手动跑、手动处理的命令：

```bash
python3 ~/.hindsight/personal-tidy.py                  # 审计：不改库，写清单
python3 ~/.hindsight/personal-tidy.py --show           # 再看一遍清单，不连 API
python3 ~/.hindsight/personal-tidy.py --apply 3,5-9    # 退役：只动你选的编号
python3 ~/.hindsight/personal-tidy.py --keep 7         # 标记保留，正文不变就不再报
python3 ~/.hindsight/personal-tidy.py --undo           # 撤销上一次退役
```

清单有五节：建议退役 / 重复 / 互相矛盾 / 同源重复（仅供参考）/ 退役过又出现。前三节是模型判断的候选；后两节不经过模型，是脚本直接算出来的（同源重复看来源关系，退役过又出现看退役台账）。

**这条明显该留，却被放到「建议退役」里**：模型判错了。`--keep 编号` 标记保留，正文不变就不再报。

**想看模型为什么这么判**：加 `HINDSIGHT_TIDY_DEBUG=1` 再跑审计，每批送审的内容和模型的原样返回会记到 `~/.hindsight/personal-tidy-state.json.debug.log`。已经审过的条目不会重审，所以只有新条目会留下记录；想重审整库，把 `HINDSIGHT_TIDY_STATE` 指到一个新文件——等于整库重审，会重新花一次审计的 token，编号也会从头编。

**退役时提示「和下面这些来自同样的原始记录」**：同源检查生效了。那些条目共用来源，单独退役会把它们一起删掉。确认要一起退役，就按提示把编号补上；不想动它们，就别退这一条。

**退役过的内容又出现了**：清单的「退役过又出现」一节会列出来，选编号再退一次。多半是片段被重新搬运，或者记忆文件被重新导入；后一种情况应该改源文件。

**提示「状态文件 … 读不了」**：`~/.hindsight/personal-tidy-state.json` 坏了。它存着编号和退役台账，脚本故意停下来。修不好就把它挪走，代价是编号从头编、退役台账清空。

**搬运报「去重状态 … 读不了」**：`~/.hindsight/personal-sync-state.json` 坏了。脚本故意停下来，因为继续跑会把搬过的片段全部重搬，退役过的记忆也会回来。确认不需要保留去重记录，再把这个文件挪走。

**第一次审计比较慢**：第一次要把整库审一遍，之后只审新条目。第一遍每批 40 条，大约 45 秒；之后还要给留下来的条目配对判一遍。想分小批设 `HINDSIGHT_TIDY_BATCH`。

**整理没自动跑**：`tail -20 ~/.hindsight/personal-tidy.log` 看日志。搬运、整理和常驻缓存刷新在同一行定时任务里，前两个日志在 `~/.hindsight/`（自定义 `HINDSIGHT_HOME` 时在你指定的目录），常驻刷新日志在常驻缓存同目录的 `personal-inject.log`（默认 `~/.hindsight/personal-inject.log`）。

**撤销后某条观察没回来**：撤销恢复的是原始事实，观察由整合自动重建，是否重建、怎么措辞由整合决定；一次性内容整合时本来就可能不生成观察。

## 删一条记忆

`DELETE /memories/{id}` 是 405。正确的做法是软退役（见上），或者按条件批量删（`DELETE /memories?type=world`）。软退役的对象只能是原始事实（world / experience）；observation 退役不了，退役它的来源它就消失。

## 常见 API 细节

| 坑 | 正确做法 |
|---|---|
| 建库 | `PUT /v1/default/banks/{id}`（`POST /banks` 是 405），幂等 upsert |
| 查库是否存在 | `GET /banks/{id}` 是 **405**，要从 `GET /v1/default/banks` 列表里找 |
| 改配置 | `PATCH /banks/{id}/config`，body **必须包一层** `{"updates": {...}}` |
| reflect | `POST /banks/{id}/reflect`（没有 `/memories` 前缀） |
| bank id 里的 `::` | URL 编码成 `%3A%3A` |
| 验证抽取 | `POST /banks/{id}/memories/dry-run-extract`，会话内容要指定 `"strategy": "conversation"` |
