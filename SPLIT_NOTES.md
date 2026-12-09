# 拆分说明：只保留 3 + 4

## 来源

- 源备份：`C:\Users\Alice\maimai_group_admin_20261204_2147`（v3.3.3，34 个文件）
- 目标：`C:\Users\Alice\Doubao\chats\2026-12-02\new-chat\chat_patrol`
- 日期：2026-12-05

## 保留

- 第 3 类：确定性复读拦截、第一轮语义初筛、第二轮静默复核与自动处置
- 第 4 类：动态身份感知与提示词注入、回复守门、统一禁言护栏、自愈与持久化审计

## 移除

- `commands.py`：7 个 `#` 命令入口
- `tools.py`：`group_mute_user`、`group_unmute_user`
- `plugin.py` 中的 `CommandMixin`、`ToolMixin` 及其导入
- `admin_command_shortcut` Hook 与两个 `@Tool` 注册
- 仅服务于命令/工具的未注册辅助方法：`_resolve_tool_group_id`、`_tool_runtime_gate`、`_clear_sentinel_window`、`_preempt_review_for_manual`、`_restore_preempted_review`、`_cancel_group_reviews`
- 依赖已移除功能的测试：
  - `test_sentinel.py`（含旧 Embedding 分支与锚点测试）
  - `tests/test_regression.py`（工具/命令回归）
  - `tests/test_v33_fixes.py`（命令门禁回归）
- 旧 `.bak*` 文件、`logs/` 运行日志

## 行为变化

1. 群内不能再用 `#开启管理` / `#关闭管理` / `#禁言` / `#解禁` / `#免罚` / `#踢人`。
2. 自动巡检仍可运行，但停用只能改配置，不能在群里用 `#关闭管理`。
3. `admin_state.json` 仍被读取，但没有命令写入；旧的 disabled/exempt 状态可能继续生效，部署前要检查。
4. 自动禁言后没有 `#解禁` 批量解除入口；只能在 QQ 内手动解除或等过期。
5. 提示词已去掉 `group_mute_user` / `group_unmute_user` / `group_*` 工具指引，避免模型调用不存在的工具。
6. 回复守门保留，但不再依赖手动工具执行记录；它主要用于拦截无依据的“已禁言/已解禁”声明。
7. v3.3.4 取消 5 秒/30 秒高频条数阈值，只保留 60 秒内复读 4 次的确定性拦截。

## 配置变化

- `config.toml` / `config.toml.example` 重写为 3+4 配置。
- 默认 `local_guard` 使用 `/moderate`（与线上主副本一致），未带入备份中的 Embedding 锚点和 API Key。
- 旧 `config.toml` 中 `plugin.enabled=false`；聊天巡逻安装包默认保持 `enabled=false`，避免与仍在配置中的旧群管同时巡检；确认旧群管停用后再在 WebUI 打开。
- `prompts` 默认文案改为“只做自动巡检，不提供手动管理工具”。

## 部署注意

- 使用独立插件 id `alice.chat-patrol`，不会覆盖原 `deepseek-v4-pro.maimai-group-admin`。
- 两个插件可以并存，但不能同时启用；否则同一批消息会被两套巡检重复处理。
- 部署前备份：
  - 原插件目录
  - 原插件数据目录 `/opt/qq-bot/data/MaiMBot-plugin-data/deepseek-v4-pro.maimai-group-admin/`
- 本次已把本地拆分版安装到服务器，并在 WebUI 启用；本地 zip 仍保持 `enabled=false`，作为下次安装的安全默认值。原插件目录和原数据目录未改动。

## 版本管理

- 2026-12-05 在本地 `chat_patrol` 目录初始化 Git 仓库，默认分支 `main`。
- 运行数据（SQLite、日志、`admin_state.json` 等）不进入仓库；详见 `.gitignore`。
- 备份文件放在仓库外的 `backups/` 目录，服务端另存一份 tar.gz。
