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

哪一步断了，问题就在那一环。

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
  - Qoder：`~/.qoder-cn/settings.json` 的 `hooks.SessionStart`
  - Claude Code：`~/.claude/settings.json` 同结构
  - zcode：`~/.zcode/cli/config.json` 的 `hooks.events.SessionStart`
  - pi：`~/.pi/agent/settings.json` 的 `extensions`
- **没输出** → personal 库是空的，或者 reflect 不可用。回到第 2 步。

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

修已有数据：PATCH 那条记忆 `state: invalidated` 软退役。

```bash
curl -s -X PATCH "http://localhost:8919/v1/default/banks/personal/memories/{memory_id}" \
  -H "Content-Type: application/json" \
  -d '{"state":"invalidated","reason":"归属错误"}'
```

## 删一条记忆

`DELETE /memories/{id}` 是 405。正确的做法是软退役（见上），或者按条件批量删（`DELETE /memories?type=world`）。

## 常见 API 细节

| 坑 | 正确做法 |
|---|---|
| 建库 | `PUT /v1/default/banks/{id}`（`POST /banks` 是 405），幂等 upsert |
| 查库是否存在 | `GET /banks/{id}` 是 **405**，要从 `GET /v1/default/banks` 列表里找 |
| 改配置 | `PATCH /banks/{id}/config`，body **必须包一层** `{"updates": {...}}` |
| reflect | `POST /banks/{id}/reflect`（没有 `/memories` 前缀） |
| bank id 里的 `::` | URL 编码成 `%3A%3A` |
| 验证抽取 | `POST /banks/{id}/memories/dry-run-extract`，会话内容要指定 `"strategy": "conversation"` |
