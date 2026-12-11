"""聊天巡逻 — 配置模型 (v3.3.6)"""

from __future__ import annotations

from typing import Any, ClassVar, Literal

from pydantic import model_validator

from maibot_sdk import Field, PluginConfigBase

try:
    from .review_prompts import (
        DEFAULT_JEV_CRITERIA_FALSE,
        DEFAULT_JEV_CRITERIA_TRUE,
        DEFAULT_JEV_INSTRUCTIONS,
        DEFAULT_REVIEW_PROMPT,
    )
except (ImportError, ValueError):
    from review_prompts import (  # type: ignore
        DEFAULT_JEV_CRITERIA_FALSE,
        DEFAULT_JEV_CRITERIA_TRUE,
        DEFAULT_JEV_INSTRUCTIONS,
        DEFAULT_REVIEW_PROMPT,
    )


class PluginSectionConfig(PluginConfigBase):
    __ui_label__ = "插件开关"; __ui_icon__ = "power"; __ui_order__ = 0
    enabled: bool = Field(default=False, description="是否启用插件")
    config_version: str = Field(default="3.3.6", description="配置版本")


class AdminSectionConfig(PluginConfigBase):
    __ui_label__ = "管理员权限"; __ui_icon__ = "shield"; __ui_order__ = 1
    admins: list[str] = Field(default_factory=list, description="人类管理员QQ号列表")
    allow_group_owner: bool = Field(default=True, description="是否允许群主授权管理")
    owner_allowed_commands: list[str] = Field(default_factory=list, description="群主白名单")
    deny_response: str = Field(default="silent", description="非授权用户行为: silent/reply")
    allow_member_self_modify: bool = Field(default=False, description="允许普通成员修改设置")


class IdentitySectionConfig(PluginConfigBase):
    __ui_label__ = "身份标识"; __ui_icon__ = "user"; __ui_order__ = 2
    bot_nickname: str = Field(default="爱丽丝", description="Bot昵称")
    auto_detect: bool = Field(default=True, description="留空自动获取bot角色")
    bot_qq: str = Field(default="", description="Bot的QQ号,留空则从消息事件自动获取")
    override_roles: dict[str, str] = Field(default_factory=dict, description="手动覆盖指定群的bot角色")
    role_cache_ttl_seconds: int = Field(default=600, description="群成员身份缓存有效期(秒)")
    bot_role_refresh_seconds: int = Field(default=300, description="Bot自身角色刷新间隔(秒)")
    sender_role_refresh_seconds: int = Field(default=120, description="发言者身份主动刷新间隔(秒)")


class AutoModerateSectionConfig(PluginConfigBase):
    __ui_label__ = "自动审核"; __ui_icon__ = "zap"; __ui_order__ = 3
    enabled: bool = Field(default=True, description="是否启用自动管理")
    enabled_groups: list[str] = Field(default_factory=list, description="启用插件的群号白名单")


class SafeguardSectionConfig(PluginConfigBase):
    __ui_label__ = "安全管理"; __ui_icon__ = "shield-off"; __ui_order__ = 4
    max_mute_duration: int = Field(default=3600, description="最大禁言秒数")
    mute_cooldown: int = Field(default=300, description="同用户禁言最小间隔秒")
    daily_mute_limit: int = Field(default=10, description="每群每日禁言上限")
    protected_users: list[str] = Field(default_factory=list, description="全局保护名单")
    exempt_users: dict[str, list[str]] = Field(default_factory=dict, description="按群豁免列表")
    auto_exempt_admins: bool = Field(default=True, description="自动豁免群主/管理员")


class LoggingSectionConfig(PluginConfigBase):
    __ui_label__ = "日志与记录"; __ui_icon__ = "file-text"; __ui_order__ = 5
    max_log_entries: int = Field(default=2000, description="操作日志最大条数")
    default_log_lines: int = Field(default=10, description="默认日志行数")
    verbose_logging: bool = Field(default=False, description="详细日志输出")


class PromptsSectionConfig(PluginConfigBase):
    __ui_label__ = "提示词"; __ui_icon__ = "message-square"; __ui_order__ = 6
    auto_moderate_system: str = Field(
        default=(
            "【群管理·自动巡检】你是本群 Bot，身份：{bot_role}；可用操作：{available_actions}。\n"
            "处理规则：本插件只做自动安全巡检与违规处置，不提供手动禁言/解禁工具；正常聊天不要误判。\n"
            "执行要求：不要声称执行过手动管理操作；自动处置以巡检结果和接口返回为准。"
        ),
        description="自动审核系统提示词（Replyer 用）",
    )
    planner_moderate_system: str = Field(
        default=(
            "# 群管理准则\n"
            "Bot 身份：{bot_role}；可用操作：{available_actions}。\n"
            "处理规则：本插件只做自动安全巡检；不调用手动管理工具。\n"
            "执行要求：遵循动态身份权限说明；未实际执行不得声称已禁言/已解禁。"
        ),
        description="规划器系统提示词（Planner 决策用）",
    )
    command_denied_message: str = Field(default="本插件只做自动巡检，不执行手动管理操作。", description="权限拒绝回复")


class Planner2SectionConfig(PluginConfigBase):
    __ui_label__ = "Planner2 独立巡检"; __ui_icon__ = "shield-alert"; __ui_order__ = 7
    enabled: bool = Field(default=True, description="是否启用 Planner2 独立安全巡检与快速处置")
    mute_duration: int = Field(default=600, description="Planner2 违规处置禁言秒数(默认600秒/10分钟)")
    cooldown_seconds: float = Field(default=30.0, description="同用户触发处置冷却时间(秒)")
    model_task_name: str = Field(default="replyer", description="第一轮 LLM 降级裁判使用的任务名")
    model_request_type: str = Field(default="sentinel.judge", description="LLM 审查请求类型")
    fallback_base_url: str = Field(default="", description="已弃用：兜底复用 LLMServiceClient，不再直连 HTTP")
    fallback_model_name: str = Field(default="", description="第一轮/第二轮服务内降级使用的目录模型；留空使用任务默认模型")
    second_round_task: str = Field(default="replyer", description="第二轮静默复核使用的模型任务名（日常聊天模型）")
    second_round_model_name: str = Field(default="", description="第二轮按次指定模型目录条目；留空使用任务默认模型")
    second_round_wait_seconds: float = Field(default=5.0, description="第一轮违规后静默等待秒数")
    second_round_context_messages: int = Field(default=3, description="第二轮抓取的后续消息条数上限")
    second_round_max_tokens: int = Field(default=1024, description="第二轮复核输出 Token 上限（含思考预算）")
    second_round_hard_timeout: float = Field(default=120.0, description="第二轮复核总超时秒数")
    second_round_sample_rate: float = Field(default=0.0, description="第一轮放行消息的抽样复核比例(0-1)，0=关闭")
    first_message_review: bool = Field(default=False, description="插件首次见到某成员发言时强制第二轮复核")
    idempotency_seconds: float = Field(default=10.0, description="处置幂等窗口：近期已处置则跳过")


class LocalGuardSectionConfig(PluginConfigBase):
    __ui_label__ = "本地语义审核"; __ui_icon__ = "cpu"; __ui_order__ = 8
    enabled: bool = Field(default=True, description="启用本地语义模型做第一次裁决")
    mode: str = Field(default="moderate", description="local_guard 模式：moderate / embedding / auto")
    base_url: str = Field(default="http://172.18.0.1:8477", description="toxicity-guard 服务地址")
    api_key: str = Field(default="", description="Embedding 服务 API Key（仅 embedding 模式需要）")
    model: str = Field(default="", description="Embedding 模型名（仅 embedding 模式需要）")
    timeout_seconds: float = Field(default=3.0, description="单次判定超时(秒)")
    similarity_threshold: float = Field(default=0.68, description="Embedding 余弦相似度送审阈值")
    direct_punish_threshold: float = Field(default=0.85, description="Embedding 直接处置阈值")
    ignore_proxy: bool = Field(default=True, description="调用 Embedding 服务时绕过系统代理")
    recall_below_severity: int = Field(default=2, description="低于该严重度交由第二轮复核，不直接处置(0-3)")
    mute_by_severity: dict[str, int] = Field(
        default_factory=lambda: {"1": 60, "2": 300, "3": 600},
        description="严重度对应禁言秒数（单调递增）",
    )
    fallback_to_llm: bool = Field(default=True, description="本地不可用时先用LLM降级第一轮；双路失败仍强制第二轮")
    embedding_anchors: dict[str, list[str]] = Field(
        default_factory=dict,
        description="Embedding 锚点；留空则 embedding 模式不可用，需自行配置",
    )


class SpamGuardSectionConfig(PluginConfigBase):
    __ui_label__ = "确定性复读拦截"; __ui_icon__ = "activity"; __ui_order__ = 9
    enabled: bool = Field(default=True, description="启用零模型复读拦截")
    repeat_limit: int = Field(default=4, description="重复窗口内完全相同内容达到该次数判定刷屏")
    repeat_window_seconds: int = Field(default=60, description="重复判定窗口(秒)")
    mute_seconds: int = Field(default=600, description="刷屏禁言秒数(阶梯翻倍前)")


class ReviewSectionBase(PluginConfigBase):
    """第一轮/降级审议的公共字段：LLM 与 Jev 双后端。"""

    _backend_prompt_required: ClassVar[bool] = True

    backend_type: Literal["llm", "jev", "local"] = Field(
        default="llm",
        description="模型类型：MaiBot LLM、Jev SystemOne 或本地模型",
        json_schema_extra={
            "label": "模型类型",
            "x-widget": "select",
            "hint": "LLM 直接使用 MaiBot 已有模型；Jev 单独填写 URL/Key；本地模型从插件 model/ 目录加载 HuggingFace causal LLM",
        },
    )
    model_name: str = Field(
        default="__default__",
        description="MaiBot 模型名称；__default__/留空表示使用任务默认模型",
        json_schema_extra={
            "label": "MaiBot 模型",
            "x-widget": "select",
            "choices": ["__default__"],
            "depends_on": "backend_type",
            "depends_value": "llm",
            "hint": "仅 LLM 模式显示；直接复用 MaiBot 模型目录，__default__ 表示任务默认模型",
        },
    )
    local_model: str = Field(
        default="",
        description="插件 model/ 下的模型目录名",
        json_schema_extra={
            "label": "本地模型",
            "x-widget": "select",
            "choices": [],
            "depends_on": "backend_type",
            "depends_value": "local",
            "hint": "仅本地模型模式显示；从插件 model/ 目录扫描，目录名即模型 ID；支持 causal LLM 与序列分类器",
        },
    )
    temperature: float = Field(
        default=0.1,
        description="LLM 采样温度",
        json_schema_extra={
            "label": "温度", "x-widget": "number", "min": 0, "max": 2, "step": 0.1,
            "depends_on": "backend_type", "depends_value": "llm",
        },
    )
    max_tokens: int = Field(
        default=512,
        description="LLM 最大输出 Token",
        json_schema_extra={
            "label": "最大输出", "x-widget": "number", "min": 1, "max": 8192, "step": 1,
            "depends_on": "backend_type", "depends_value": "llm",
        },
    )
    jev_base_url: str = Field(
        default="https://api.typesafe.ai/v1",
        description="Jev SystemOne 基础 URL",
        json_schema_extra={
            "label": "Jev 基础 URL",
            "x-widget": "input",
            "placeholder": "https://api.typesafe.ai/v1",
            "depends_on": "backend_type",
            "depends_value": "jev",
            "hint": "仅 Jev 模式显示；会拼成 {base_url}/systemone，兼容 jevmodel.org 等网关",
        },
    )
    jev_api_key: str = Field(
        default="",
        description="Jev API Key",
        json_schema_extra={
            "label": "Jev API Key",
            "x-widget": "password",
            "input_type": "password",
            "placeholder": "填写 Jev API Key",
            "depends_on": "backend_type",
            "depends_value": "jev",
            "hint": "仅 Jev 模式显示；MaiBot 没有 Jev 提供商，需要在这里单独填写",
        },
    )
    jev_model: str = Field(
        default="jev-latest",
        description="Jev 模型名",
        json_schema_extra={
            "label": "Jev 模型",
            "x-widget": "input",
            "placeholder": "jev-latest",
            "depends_on": "backend_type",
            "depends_value": "jev",
            "hint": "仅 Jev 模式显示；Jev 模型不能从 MaiBot 模型目录借用",
        },
    )
    jev_threshold: float = Field(
        default=0.7,
        description="Jev noul 概率判定阈值",
        json_schema_extra={
            "label": "Jev 判定阈值", "x-widget": "number", "min": 0, "max": 1, "step": 0.05,
            "depends_on": "backend_type", "depends_value": "jev",
            "hint": "仅 Jev 模式显示；noul 概率大于等于该值则判定命中",
        },
    )
    timeout_seconds: float = Field(
        default=30.0,
        description="单次审议请求超时秒数",
        json_schema_extra={"label": "请求超时", "x-widget": "number", "min": 1, "max": 300, "step": 1},
    )
    prompt: str = Field(
        default=DEFAULT_REVIEW_PROMPT,
        description="LLM 提示词 / Jev 判定问题",
        json_schema_extra={
            "label": "提示词",
            "x-widget": "textarea",
            "rows": 14,
            "hint": "LLM 模式必填，支持 {text} 占位符；Jev 模式作为判定问题，可留空并使用默认问题",
        },
    )

    @model_validator(mode="after")
    def _validate_backend_prompt(self):
        if (
            self.backend_type in ("llm", "local")
            and not str(self.prompt or "").strip()
            and bool(self._backend_prompt_required)
        ):
            raise ValueError("LLM/本地模型模式提示词不能为空")
        if self.backend_type == "local" and not str(self.local_model or "").strip():
            raise ValueError("本地模型模式必须选择 model/ 下的模型")
        return self


class FirstReviewConfig(ReviewSectionBase):
    __ui_label__ = "第一轮审议主模型"; __ui_icon__ = "cpu"; __ui_order__ = 10
    prompt: str = Field(
        default=DEFAULT_REVIEW_PROMPT,
        description="第一轮 LLM 提示词 / Jev 判定问题",
        json_schema_extra={
            "label": "第一轮提示词 / Jev 判定问题",
            "x-widget": "textarea",
            "rows": 14,
            "hint": "LLM 模式必填，支持 {text} 占位符；Jev 模式可留空，留空使用默认判定问题",
        },
    )


class FirstReviewFallbackConfig(ReviewSectionBase):
    __ui_label__ = "第一轮审议主模型降级后"; __ui_icon__ = "git-branch"; __ui_order__ = 11
    _backend_prompt_required: ClassVar[bool] = False
    prompt: str = Field(
        default="",
        description="第一轮降级提示词 / Jev 判定问题；留空继承第一轮提示词",
        json_schema_extra={
            "label": "降级后提示词 / Jev 判定问题",
            "x-widget": "textarea",
            "rows": 14,
            "hint": "LLM 模式可留空，留空继承第一轮提示词；Jev 模式可留空，留空使用默认判定问题",
        },
    )


class SecondReviewConfig(PluginConfigBase):
    __ui_label__ = "第二轮审议主模型"; __ui_icon__ = "shield-check"; __ui_order__ = 12

    model_name: str = Field(
        default="__default__",
        description="MaiBot 模型名称；__default__/留空表示使用 planner2 第二轮模型或任务默认模型",
        json_schema_extra={
            "label": "MaiBot 模型",
            "x-widget": "select",
            "choices": ["__default__"],
            "hint": "来自 MaiBot 模型配置；__default__ 回退到 planner2 第二轮模型/任务默认",
        },
    )
    temperature: float = Field(
        default=0.1,
        description="LLM 采样温度",
        json_schema_extra={"label": "温度", "x-widget": "number", "min": 0, "max": 2, "step": 0.1},
    )
    max_tokens: int = Field(
        default=1024,
        description="第二轮最大输出 Token",
        json_schema_extra={"label": "最大输出", "x-widget": "number", "min": 1, "max": 8192, "step": 1},
    )
    timeout_seconds: float = Field(
        default=60.0,
        description="单次模型请求超时秒数",
        json_schema_extra={"label": "请求超时", "x-widget": "number", "min": 1, "max": 300, "step": 1},
    )
    wait_seconds: float = Field(
        default=5.0,
        description="第一轮命中后静默等待秒数",
        json_schema_extra={"label": "静默等待", "x-widget": "number", "min": 0, "max": 60, "step": 1},
    )
    context_messages: int = Field(
        default=3,
        description="第二轮抓取后续消息条数",
        json_schema_extra={"label": "上下文条数", "x-widget": "number", "min": 0, "max": 20, "step": 1},
    )
    hard_timeout: float = Field(
        default=120.0,
        description="第二轮复核总超时秒数",
        json_schema_extra={"label": "复核总超时", "x-widget": "number", "min": 5, "max": 300, "step": 1},
    )
    prompt: str = Field(
        default=DEFAULT_REVIEW_PROMPT,
        description="第二轮 LLM 审议提示词",
        json_schema_extra={
            "label": "第二轮 LLM 提示词",
            "x-widget": "textarea",
            "rows": 14,
            "hint": "必填，支持 {text} 和 {context} 占位符",
        },
    )

    @model_validator(mode="after")
    def _validate_prompt(self):
        if not str(self.prompt or "").strip():
            raise ValueError("第二轮 LLM 提示词不能为空")
        return self


class JevSectionConfig(PluginConfigBase):
    __ui_label__ = "Jev 连接（仅 Jev 模式）"; __ui_icon__ = "cpu"; __ui_order__ = 13

    base_url: str = Field(
        default="https://api.typesafe.ai/v1",
        description="Jev SystemOne 基础 URL",
        json_schema_extra={
            "label": "基础 URL",
            "x-widget": "input",
            "placeholder": "https://api.typesafe.ai/v1",
            "hint": "会拼成 {base_url}/systemone；兼容 jevmodel.org 等网关",
        },
    )
    api_key: str = Field(
        default="",
        description="Jev API Key",
        json_schema_extra={"label": "API Key", "x-widget": "password", "input_type": "password"},
    )
    model: str = Field(
        default="jev-latest",
        description="Jev 默认模型名",
        json_schema_extra={"label": "Jev 模型", "x-widget": "input", "placeholder": "jev-latest"},
    )
    timeout_seconds: float = Field(
        default=30.0,
        description="Jev 单次请求超时秒数",
        json_schema_extra={"label": "请求超时", "x-widget": "number", "min": 1, "max": 300, "step": 1},
    )
    threshold: float = Field(
        default=0.7,
        description="Jev noul 概率判定阈值",
        json_schema_extra={"label": "判定阈值", "x-widget": "number", "min": 0, "max": 1, "step": 0.05},
    )
    instructions: str = Field(
        default=DEFAULT_JEV_INSTRUCTIONS,
        description="Jev 默认判定问题",
        json_schema_extra={"label": "默认判定问题", "x-widget": "textarea", "rows": 4},
    )
    criteria_true: str = Field(
        default=DEFAULT_JEV_CRITERIA_TRUE,
        description="Jev 判定为是的标准",
        json_schema_extra={"label": "为是的标准", "x-widget": "textarea", "rows": 2},
    )
    criteria_false: str = Field(
        default=DEFAULT_JEV_CRITERIA_FALSE,
        description="Jev 判定为否的标准",
        json_schema_extra={"label": "为否的标准", "x-widget": "textarea", "rows": 2},
    )


class LocalServiceConfig(PluginConfigBase):
    __ui_label__ = "本地模型服务"; __ui_icon__ = "server"; __ui_order__ = 14
    base_url: str = Field(
        default="http://127.0.0.1:8788",
        description="本地推理服务地址；环境变量 LOCAL_MODEL_URL 优先于此项",
        json_schema_extra={
            "label": "服务地址",
            "hint": "插件与推理服务同机同网络时填 127.0.0.1；插件在 Docker 容器内时填宿主网关（如 172.18.0.1）。环境变量 LOCAL_MODEL_URL 优先。",
        },
    )


class GroupAdminConfig(PluginConfigBase):
    plugin: PluginSectionConfig = Field(default_factory=PluginSectionConfig)
    admin: AdminSectionConfig = Field(default_factory=AdminSectionConfig)
    identity: IdentitySectionConfig = Field(default_factory=IdentitySectionConfig)
    auto_moderate: AutoModerateSectionConfig = Field(default_factory=AutoModerateSectionConfig)
    safeguard: SafeguardSectionConfig = Field(default_factory=SafeguardSectionConfig)
    logging: LoggingSectionConfig = Field(default_factory=LoggingSectionConfig)
    prompts: PromptsSectionConfig = Field(default_factory=PromptsSectionConfig)
    planner2: Planner2SectionConfig = Field(default_factory=Planner2SectionConfig)
    local_guard: LocalGuardSectionConfig = Field(default_factory=LocalGuardSectionConfig)
    local_service: LocalServiceConfig = Field(default_factory=LocalServiceConfig)
    spam_guard: SpamGuardSectionConfig = Field(default_factory=SpamGuardSectionConfig)
    review_first: FirstReviewConfig = Field(default_factory=FirstReviewConfig)
    review_first_fallback: FirstReviewFallbackConfig = Field(default_factory=FirstReviewFallbackConfig)
    review_second: SecondReviewConfig = Field(default_factory=SecondReviewConfig)
    jev: JevSectionConfig = Field(default_factory=JevSectionConfig)

    @model_validator(mode="after")
    def _validate_review_prompts(self):
        first = self.review_first
        fallback = self.review_first_fallback
        if first.backend_type in ("llm", "local") and not str(first.prompt or "").strip():
            raise ValueError("第一轮 LLM/本地模型提示词不能为空")
        if fallback.backend_type in ("llm", "local"):
            effective = str(fallback.prompt or "").strip() or str(first.prompt or "").strip()
            if not effective:
                raise ValueError("第一轮降级 LLM/本地模型提示词不能为空；第一轮为 Jev 时必须单独填写")
        if (
            first.backend_type == "local"
            and fallback.backend_type == "local"
            and str(first.local_model or "").strip() != str(fallback.local_model or "").strip()
        ):
            raise ValueError("第一轮与降级不能选择不同的本地模型；本地服务同一时间只驻留一个模型")
        for section_name, section in (
            ("第一轮", first),
            ("第一轮降级", fallback),
        ):
            if section.backend_type != "jev":
                continue
            base_url = str(section.jev_base_url or self.jev.base_url or "").strip()
            model = str(section.jev_model or self.jev.model or "").strip()
            if not base_url:
                raise ValueError(f"{section_name} Jev 模式必须填写 Jev 基础 URL")
            if not model:
                raise ValueError(f"{section_name} Jev 模式必须填写 Jev 模型名")
        return self

