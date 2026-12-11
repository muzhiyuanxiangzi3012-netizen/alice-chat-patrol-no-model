# 聊天巡逻 v3.3.6-34only

本插件聚焦群聊安全巡检，**只保留第 3、4 类能力**：

- 第 3 类：自动安全巡检与处置
- 第 4 类：聊天辅助与风控保障

**不包含第 1、2 类能力**：没有管理员 `#` 快捷命令，也没有 `group_mute_user` / `group_unmute_user` 两个 LLM 工具。本插件不会注册任何手动禁言、解禁、踢人、免罚入口。

## 当前部署

- 插件 id：`alice.chat-patrol`
- 显示名称：`聊天巡逻`
- 服务器插件目录：`/opt/qq-bot/data/MaiMBot-bots/55837440382a4ea8839544779172744b/plugins/alice_chat-patrol`
- WebUI 状态：已启用并加载成功（`enabled=true`、`loaded=true`、`success`）
- 不要与其他巡检插件同时启用，避免双重巡检
- 本地安装包默认 `plugin.enabled=false`；服务器部署副本已通过 WebUI 启用
- 版本管理：本地 `chat_patrol` 目录使用 Git `main` 分支跟踪，初始提交记录见 `git log`

## 保留的能力

### 自动安全巡检与处置

- **确定性复读拦截**：仅保留 60 秒内完全相同内容复读 4 次拦截；5 秒超过 5 条、30 秒超过 15 条的高频条数阈值已取消，不再按消息密度判刷屏。
- **第一轮语义初筛**：支持 MaiBot LLM 与 Jev SystemOne 双后端，第一轮和第一轮降级各自二选一；Jev 使用独立的 URL、API Key、模型名与 noul 概率阈值。
- **第二轮静默复核与处置**：命中疑似违规后进入等待，抓取该用户后续消息，交由第二轮模型确认；确认后按“撤回原消息 → 禁言 → 系统通报”执行。撤回失败不阻断禁言；禁言失败不发通报。
- 第二轮上下文条数由 `second_round_context_messages` 控制，默认 3；没有独立开关，设为 0 会被 `or 3` 兜底为 3。

### 聊天辅助与风控保障

- **动态身份感知与提示词注入**：从结构化 `group_admin` 事件更新内存角色；向 Planner / Replyer 注入管理上下文；同一逻辑消息 300 秒内只注入一次。
- **回复防撒谎守门**：拦截“有权限却推脱没权限”和“没有实际执行却宣称已禁言/已解禁”的回复。守门不再依赖手动工具，只做自动巡检场景下的声明校验。
- **统一禁言护栏**：自动巡检的刷屏与语义处置统一应用每日 10 次上限、同用户 300 秒冷却、SQLite 当日累犯 ×2、最大 3600 秒；Bot 为群主时跳过每日/冷却/最大时长限制，但当日累犯 ×2 仍执行。本拆分版没有手动禁言路径，因此不存在跨通道共享问题。
- **自愈与持久化审计**：自动处置遇到 `ERR_NOT_GROUP_ADMIN` 时云端无缓存复查并降级；维护 `admin_state.json`、`punish_records.db`、`sentinel_audit.jsonl`。

## 已移除的能力

以下入口和文件已从本拆分版删除：

- `commands.py`：`#开启管理`、`#关闭管理`、`#禁言`、`#解除禁言`/`#解禁`、`#解禁`（批量）、`#免罚`、`#踢人`
- `tools.py`：`group_mute_user`、`group_unmute_user`

因此：

- 不能在群里用 `#关闭管理` 暂停巡检；需要停用请改 `config.toml` 或插件配置。
- 不能用 `#免罚` 动态改名单；请改 `[safeguard]` 的 `protected_users` / `exempt_users`。
- 不能用 `#解禁` 批量解禁；自动禁言只能等过期或在 QQ 内手动解除。
- `admin_state.json` 仍会被读取（用于兼容旧的 disabled/exempt 状态），但本插件没有写入入口。部署前建议检查该文件，避免旧状态继续生效。

## 权限边界

| 入口 | 调用者校验 | 说明 |
|---|---|---|
| Planner2 自动巡检 | 自动路径 | 仅 Bot 为群主/管理员时进入巡检；受统一护栏和目标保护检查 |
| 确定性复读拦截 | 自动路径 | 与自动巡检相同 |
| `#` 命令 | 不存在 | 已移除 |
| LLM 管理工具 | 不存在 | 已移除 |

本插件没有面向用户的“手动管理工具”，不要再把工具描述当成权限控制。

## 关键配置

```toml
[plugin]
enabled = false
config_version = "3.3.6"

[planner2]
enabled = true
second_round_model_name = ""
second_round_wait_seconds = 5.0
second_round_context_messages = 3
second_round_max_tokens = 1024
second_round_hard_timeout = 120.0

[local_guard]
enabled = false
base_url = "http://127.0.0.1:8477"
timeout_seconds = 3.0
recall_below_severity = 2
fallback_to_llm = true

[local_guard.mute_by_severity]
"1" = 60
"2" = 300
"3" = 600

[spam_guard]
enabled = true
repeat_limit = 4
repeat_window_seconds = 60
mute_seconds = 600
```

本拆分版默认使用 `/moderate`，与线上主副本一致；没有带入备份里的 Embedding 锚点配置。若要改回 Embedding，需要自行补 `mode`、`base_url`、`api_key`、`model`、`similarity_threshold` 和 `embedding_anchors`。

安装包中的 `plugin.enabled` 默认是 `false`，避免和旧群管同时巡检；服务器上的“聊天巡逻”已通过 WebUI 启用并加载成功。换机部署时请先确认旧群管已停用，再打开开关。

## 第一轮后端与本地模型

第一轮审议（`review_first`）和它的降级（`review_first_fallback`）各有三种后端，由 `backend_type` 选择：

- `llm`：走 MaiBot 自己的模型服务，**开箱即用，不需要任何外部依赖**。`model_name = "__default__"` 表示用任务默认模型。发行包默认就是这一档。
- `jev`：走 TypeSafe Jev SystemOne，需要在 `jev_api_key` 填自己的 key。
- `local`：走插件 `model/` 目录里的本地模型，**需要额外的推理服务，见下**。

### local 模式必须自备推理服务

插件进程本身不加载模型，代码里没有 torch / transformers / onnxruntime，它只是一个 HTTP 客户端。`model/` 目录只提供权重，**不含推理引擎**。选择 `local` 前必须自行起一个服务，并在 `[local_service] base_url` 指向它（环境变量 `LOCAL_MODEL_URL` 优先级更高）。

- 插件与推理服务同机同网络：填 `http://127.0.0.1:8788`
- 插件跑在 Docker 容器里、服务在宿主机：填宿主网关，例如 `http://172.18.0.1:8788`。**容器内的 `127.0.0.1` 指向容器自身，填错会导致本地模型静默不可用。**

服务需要实现以下接口（FastAPI/Flask 均可，参考依赖 `torch`、`transformers`、`onnxruntime`、`tokenizers`）：

```
GET  /health                 -> {"status":"ok"}
GET  /v1/models              -> {"models":[{"id":"<目录名>","kind":"classifier|causal"}]}
POST /v1/moderate            <- {"text":"..."}
                             -> {"violation":bool,"severity":int,"labels":[...],
                                 "scores":{...},"model":"<目录名>","kind":"classifier"}
POST /v1/chat/completions    <- {"model":"...","messages":[...],"max_tokens":512}
                             -> OpenAI 兼容响应（causal LLM 用）
GET  /admin/status           -> {"loaded_model":...,"desired_model":...,"lease_remaining":...}
POST /admin/activate         <- {"model":"...","preload":true,"lease_seconds":90}
POST /admin/heartbeat        <- {"model":"...","lease_seconds":90}
POST /admin/deactivate       -> {}
```

模型 ID 就是 `model/<目录名>`，目录内必须有 `config.json`。服务按 `architectures` 区分类型：`*ForSequenceClassification` 走分类器（优先加载 `onnx/model_quantized.onnx`），`*ForCausalLM` / `*LMHeadModel` 走 `AutoModelForCausalLM`。

租约机制：插件 `on_load` 调 `/admin/activate` 预加载，之后每 20 秒 `/admin/heartbeat` 续租，`on_unload` 调 `/admin/deactivate`。服务端租约默认 90 秒，超时未续租应自行卸载模型释放内存。**同一时间只驻留一个模型**，因此主后端与降级后端的 `local_model` 必须一致（配置层有强制校验）。

若服务不可达，插件不会崩溃，只在日志打 `[本地模型] 服务请求失败` 警告并让本轮审议失败。**没有推理服务时请不要选 local**，否则语义审核会静默失效，只剩确定性的复读拦截仍在工作。

## 数据与部署

- 处罚账本：`/MaiMBot/data/plugins/alice.chat-patrol/punish_records.db`
- 管理员状态：同目录 `admin_state.json`
- 二审审计：同目录 `sentinel_audit.jsonl`，按 20 MB 轮转
- 本插件使用独立 id `alice.chat-patrol`；若与其他巡检插件同时启用会造成双重巡检，部署后只应启用其中一个。
- 部署前先备份原插件目录和原插件数据目录；聊天巡逻的数据目录会在首次运行时自动创建。

## 模块

- `plugin_core.py`：生命周期、身份缓存、API、统一处罚护栏、保护名单与清理。
- `handlers.py`：结构化权限事件、提示词注入、回复守门、巡检门禁。
- `sentinel.py`：防刷屏、第一轮、第二轮、自动处置、审计与自愈。
- `ledger.py` / `admin_state.py`：SQLite 账本与持久化状态。
- `config_model.py` / `config.toml`：配置模型与默认配置。

## 回归

```bash
python -m unittest discover -v -s tests -p 'test*.py'
```

保留的测试覆盖：

- `tests/test_restore_v31.py`：防刷屏与窗口重置
- `tests/test_restore_v32.py`：第一轮/第二轮并发、改判、失败分类与幂等

命令与工具相关测试已随 `commands.py` / `tools.py` 移除。
