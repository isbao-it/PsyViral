"""卡01可由环境变量覆盖且不会泄露密钥的配置。"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import ClassVar, Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import SecretStr, ValidationInfo, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.domain.entities import DomainError

# 卡16四重开发闸门的冻结字面值；改动即改变启用边界，必须同步任务卡与测试。
_DEV_STUB_ACK = "I_ACCEPT_FAKE_LOCAL_CONTENT"
_DEV_STUB_DATA_PATH = "data/dev-llm-stub"

# 卡17真实Provider边界：远端强制HTTPS；只有逐字命中的本机主机可HTTP且必须显式带端口。
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
# 卡17裁决§4.3：REST调用超时范围1～120秒，越界即启动失败。
_LLM_TIMEOUT_MAX_SECONDS = 120


@dataclass(frozen=True, slots=True)
class LexiconWeeklyConfig:
    """冻结卡09周词库窗口、合并阈值与三个算法版本。"""

    window_days: int = 7
    hot_window_weeks: int = 4
    active_weeks_min: int = 3
    documents_floor: int = 8
    documents_percentile: float = 0.75
    percentile_method: Literal["nearest_rank"] = "nearest_rank"
    merge_prefilter_document_count_min: int = 3
    merge_prefilter_active_weeks_min: int = 2
    min_merge_chars: int = 4
    edit_ratio_max: float = 0.20
    bigram_jaccard_min: float = 0.75
    llm_merge_confidence_min: float = 0.90
    llm_semantic_merge_confidence_min: float = 0.95
    pipeline_version: str = "lexicon-v1"
    normalization_version: str = "lexicon-nfkc-casefold-pz-remove-v1"
    extraction_prompt_version: str = "weekly-lexicon-extract-v1"


@dataclass(frozen=True, slots=True)
class ScoringConfig:
    """冻结卡06评分算法、权重、窗口和文本规范版本。"""

    config_version: str = "scoring-v1"
    category_weight: float = 0.35
    heat_weight: float = 0.30
    relevance_weight: float = 0.35
    keyword_weight: float = 0.60
    ngram_weight: float = 0.40
    hot_window_weeks: int = 4
    character_ngram_n: int = 3
    support_case_limit: int = 3
    top_n: int = 3
    score_decimal_places: int = 12
    text_normalization_version: str = "nfkc_casefold_pz_space_v1"


class Settings(BaseSettings):
    """汇总模型路由、评分、时间窗口与封闭测试配额配置。"""

    model_config: ClassVar[SettingsConfigDict] = SettingsConfigDict(
        env_prefix="",  # 环境变量前缀为空，直接使用变量名
        env_file=".env",
        env_parse_none_str="null",  # 让JSON null进入字段校验，禁止静默回退默认来源。
        extra="ignore",  # 忽略额外的配置项
    )

    # API密钥配置，使用SecretStr确保安全
    openai_api_key: SecretStr | None = None
    anthropic_api_key: SecretStr | None = None
    deepseek_api_key: SecretStr | None = None
    glm_api_key: SecretStr | None = None

    # 模型配置：当前阶段默认按用户指令落到 deepseek-chat，换厂商只改配置不改代码。
    batch_model: str = "deepseek-chat"  # 批处理模型（分析/周词库）
    creative_model: str = "deepseek-chat"  # 创意模型（热点/共创）
    format_repair_retries: int = 1  # 格式修复重试次数

    # 评分配置
    scoring_version: str = "score-v1"  # 评分版本
    scoring_category_weight: float = 0.35  # 分类权重
    scoring_heat_weight: float = 0.30  # 热度权重
    scoring_relevance_weight: float = 0.35  # 相关性权重

    # 时间窗口配置
    weekly_days: int = 7  # 每周天数
    hot_window_weeks: int = 4  # 热点窗口周数
    timezone: str = "Asia/Shanghai"  # 时区设置
    data_path: str = "data"  # 数据路径
    proxy_url: str | None = None  # 代理URL

    # 卡12f只信任逐字命中的浏览器Origin；生产必须用环境变量覆盖为公开HTTPS站点。
    allowed_origins: tuple[str, ...] = (
        "https://testserver",
        "http://127.0.0.1:8012",
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    )
    cookie_secure: bool = True

    # 配额管理
    guest_total_limit: int = 5  # 封闭测试默认值；公网开放前必须另行批准配额政策。
    quota_enabled: bool = False  # 是否启用配额管理
    quota_policy_key: str | None = None  # 配额策略键

    # 卡04最终九键：后两键由04b独立校验，不能复用通用timezone或开放失败分支。
    jwt_secret: SecretStr | None = None
    jwt_algorithm: Literal["HS256"] = "HS256"
    jwt_access_ttl_seconds: int = 3600
    jwt_issuer: str = "bao-kuan-xin-fa"
    jwt_audience: str = "bao-kuan-xin-fa-api"
    guest_device_hmac_secret: SecretStr | None = None
    guest_quota_policy_version: str = "guest-total-v1"
    quota_business_timezone: str = "Asia/Shanghai"
    failed_generation_policy: Literal["SETTLE_AND_COUNT"] = "SETTLE_AND_COUNT"

    # 卡07a安全上限：只能收紧，放宽会扩大音频资源消耗或绕过冻结语言边界。
    bilibili_asr_enabled: bool = False
    bilibili_asr_language: Literal["zh"] = "zh"
    bilibili_asr_provider: Literal["faster-whisper"] = "faster-whisper"
    bilibili_asr_model: Literal["medium"] = "medium"
    bilibili_asr_timeout_seconds: int = 120
    bilibili_asr_max_audio_bytes: int = 104857600
    bilibili_asr_max_audio_duration_seconds: int = 1800
    bilibili_author_hmac_secret: SecretStr | None = None
    bilibili_http_enabled: bool = False
    bilibili_daily_video_limit: int = 100  # 卡19用户拍板：UTC日新增默认100，硬上限500。
    bilibili_batch_max_minutes: int = 60  # 卡19用户拍板：单批默认60分钟，硬上限120。
    bilibili_daily_enabled: bool = False
    scheduler_poll_seconds: int = 5
    scheduler_lease_seconds: int = 300
    scheduler_max_attempts: int = 3

    # 卡16开发桩四闸：默认关闭，绝不因缺少模型key自动回退本地桩。
    app_env: Literal["production", "development"] = "production"
    llm_provider: Literal["disabled", "dev_stub", "openai_compatible"] = "disabled"
    dev_llm_stub_ack: Literal["I_ACCEPT_FAKE_LOCAL_CONTENT"] | None = None

    # 卡17通用OpenAI兼容真实Provider：换厂商只改 base_url/key来源/模型名，不分叉代码。
    # 默认值按用户2026-09-21指令指向DeepSeek官方OpenAI兼容端点与deepseek-chat；
    # 默认 llm_provider 仍是 disabled，因此这些默认值不会自动联网。
    llm_base_url: str | None = "https://api.deepseek.com/v1"
    llm_api_key: SecretStr | None = None
    llm_api_key_source: Literal["generic", "openai", "deepseek", "glm", "none"] = "deepseek"
    llm_structured_output_mode: Literal["prompt_json", "json_schema"] = "prompt_json"
    llm_timeout_seconds: int = 30
    # 费率与来源是显式配置：本地自建可填0，但来源必须说明不含硬件电费（裁决§4.4）。
    llm_input_price_per_million: float | None = None
    llm_output_price_per_million: float | None = None
    llm_price_source: str | None = None

    @field_validator("allowed_origins", mode="before")
    @classmethod
    def validate_allowed_origins(cls, value: object) -> tuple[str, ...]:
        """校验可信来源为非空、无重复的绝对HTTP(S) Origin集合。

        Args:
            value: JSON环境变量解析后的列表，或代码直接传入的元组。

        Returns:
            保留原字符串及顺序的来源元组，不做任何归一化。

        Raises:
            DomainError: 集合为空、重复，或任一项不是严格Origin。
        """
        if not isinstance(value, (list, tuple)) or not value:
            raise DomainError("auth_configuration_invalid")
        origins = tuple(value)
        if any(not isinstance(origin, str) for origin in origins):
            raise DomainError("auth_configuration_invalid")
        if len(set(origins)) != len(origins):
            raise DomainError("auth_configuration_invalid")
        for origin in origins:
            if not origin or origin in {"*", "null"}:
                raise DomainError("auth_configuration_invalid")
            if any(character.isspace() for character in origin):
                raise DomainError("auth_configuration_invalid")
            parsed = urlsplit(origin)
            try:
                parsed_port = parsed.port
            except ValueError as error:
                raise DomainError("auth_configuration_invalid") from error
            if (
                parsed.scheme not in {"http", "https"}
                or parsed.hostname is None
                or parsed.username is not None
                or parsed.password is not None
                or parsed.path
                or parsed.query
                or parsed.fragment
                or "*" in parsed.netloc
                or parsed.netloc.endswith(":")
                or (parsed_port is not None and not 1 <= parsed_port <= 65_535)
            ):
                raise DomainError("auth_configuration_invalid")
        return origins

    @field_validator("bilibili_asr_language", mode="before")
    @classmethod
    def validate_bilibili_asr_language(cls, value: object) -> object:
        """冻结卡07a的 ASR 语言，非法值统一为采集配置错误。"""
        if value != "zh":
            raise DomainError("invalid_collection_config")
        return value

    @field_validator("bilibili_http_enabled", mode="before")
    @classmethod
    def validate_bilibili_http_enabled(cls, value: object) -> object:
        """在布尔解析前拒绝非严格true/false的采集开关文本。"""
        if value not in (True, False, "true", "false", "True", "False"):
            raise DomainError("invalid_collection_config")
        return value

    @field_validator("bilibili_daily_video_limit", "bilibili_batch_max_minutes", mode="before")
    @classmethod
    def validate_bilibili_batch_gates(cls, value: object, info: ValidationInfo) -> int:
        """校验卡19的每日新增数与单批时长上限；非法值拒绝启动采集。

        Args:
            value: 原始配置值。
            info: 当前配置字段名。

        Returns:
            范围内的整数配置值。
        """
        ceilings = {"bilibili_daily_video_limit": 500, "bilibili_batch_max_minutes": 120}
        if isinstance(value, str) and value.isdecimal():
            value = int(value)
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or not 1 <= value <= ceilings[info.field_name]
        ):
            raise DomainError("invalid_collection_config")
        return value

    @field_validator(
        "scheduler_poll_seconds",
        "scheduler_lease_seconds",
        "scheduler_max_attempts",
        mode="before",
    )
    @classmethod
    def validate_scheduler_settings(cls, value: object, info: ValidationInfo) -> int:
        """校验调度轮询、租约与任务尝试次数的冻结范围。"""
        bounds = {
            "scheduler_poll_seconds": (1, 60),
            "scheduler_lease_seconds": (120, 900),
            "scheduler_max_attempts": (1, 5),
        }
        if isinstance(value, str) and value.isdecimal():
            value = int(value)
        if isinstance(value, bool) or not isinstance(value, int):
            raise DomainError("invalid_collection_config")
        minimum, maximum = bounds[info.field_name]
        if not minimum <= value <= maximum:
            raise DomainError("invalid_collection_config")
        return value

    @field_validator("bilibili_asr_provider", "bilibili_asr_model", mode="before")
    @classmethod
    def validate_bilibili_asr_backend_literals(cls, value: object, info: ValidationInfo) -> object:
        """在 Literal 解析前严格校验卡07b的本地后端与模型。"""
        expected = "faster-whisper" if info.field_name == "bilibili_asr_provider" else "medium"
        if value != expected:
            raise DomainError("invalid_collection_config")
        return value

    @field_validator(
        "bilibili_asr_timeout_seconds",
        "bilibili_asr_max_audio_bytes",
        "bilibili_asr_max_audio_duration_seconds",
        mode="after",
    )
    @classmethod
    def validate_bilibili_asr_limits(cls, value: int, info: ValidationInfo) -> int:
        """确保 ASR 配置为正数且不超过卡07a安全上限。"""
        maximums = {
            "bilibili_asr_timeout_seconds": 120,
            "bilibili_asr_max_audio_bytes": 104857600,
            "bilibili_asr_max_audio_duration_seconds": 1800,
        }
        if isinstance(value, bool) or value <= 0 or value > maximums[info.field_name]:
            raise DomainError("invalid_collection_config")
        return value

    @field_validator("bilibili_author_hmac_secret", mode="after")
    @classmethod
    def validate_bilibili_author_secret(cls, value: SecretStr | None) -> SecretStr | None:
        """拒绝不足32字节的作者专用 HMAC 密钥。"""
        if value is not None and len(value.get_secret_value().encode("utf-8")) < 32:
            raise DomainError("invalid_collection_config")
        return value

    @field_validator(
        "app_env",
        "llm_provider",
        "llm_api_key_source",
        "llm_structured_output_mode",
        mode="before",
    )
    @classmethod
    def validate_dev_stub_literals(cls, value: object, info: ValidationInfo) -> object:
        """在Literal解析前把非法枚举值统一为稳定配置错误码。

        Args:
            value: 环境变量或构造参数提供的原值。
            info: 当前配置字段信息。

        Returns:
            与冻结枚举一致的原值。

        Raises:
            DomainError: 任一字段不是该字段的批准值（三模式互斥、非法档位一律启动失败）。
        """
        allowed = {
            "app_env": ("production", "development"),
            "llm_provider": ("disabled", "dev_stub", "openai_compatible"),
            "llm_api_key_source": ("generic", "openai", "deepseek", "glm", "none"),
            "llm_structured_output_mode": ("prompt_json", "json_schema"),
        }
        if value not in allowed[info.field_name]:
            raise DomainError("invalid_config_value")
        return value

    @field_validator("llm_timeout_seconds", mode="after")
    @classmethod
    def validate_llm_timeout(cls, value: int) -> int:
        """真实Provider调用超时只允许1～120秒；越界即启动失败。

        Raises:
            DomainError: 超时不是整秒范围内的正数（布尔也会被拒绝）。
        """
        if isinstance(value, bool) or not 1 <= value <= _LLM_TIMEOUT_MAX_SECONDS:
            raise DomainError("invalid_config_value")
        return value

    @model_validator(mode="after")
    def validate_openai_compatible_provider(self) -> Settings:
        """真实Provider模式必须凑齐URL、模型、密钥来源、费率与来源，否则启动失败。

        为什么在启动期校验：运行期才发现缺失配置会导致半途发起请求或静默使用错密钥，
        违反“非法配置启动失败、零HTTP副作用、不自动回退桩”（裁决§4.6）。

        Returns:
            校验通过后的当前配置。

        Raises:
            DomainError: 任一真实模式必备项缺失或非法。
        """
        if self.llm_provider != "openai_compatible":
            return self
        self._validate_llm_endpoint()
        self._validate_llm_models()
        self._validate_llm_secret()
        self._validate_llm_prices()
        return self

    def _validate_llm_endpoint(self) -> None:
        """校验端点为绝对http(s)、无userinfo/query/fragment，远端强制HTTPS。

        Raises:
            DomainError: URL缺失、含用户信息/查询/片段、远端用HTTP、或本机未显式带端口。
        """
        base_url = self.llm_base_url
        if base_url is None or not base_url.strip() or base_url != base_url.strip():
            raise DomainError("invalid_config_value")
        try:
            parsed = urlsplit(base_url)
            port = parsed.port
        except ValueError as error:
            raise DomainError("invalid_config_value") from error
        if (
            parsed.scheme not in {"http", "https"}
            or parsed.hostname is None
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise DomainError("invalid_config_value")
        # 为什么单独处理loopback：本机自建端点常无key且用HTTP；但必须是逐字主机加显式端口，
        # `0.0.0.0` 是监听地址而不是客户端目标，一律拒绝。
        if parsed.hostname.lower() in _LOOPBACK_HOSTS:
            if port is None:
                raise DomainError("invalid_config_value")
        elif parsed.scheme != "https":
            raise DomainError("invalid_config_value")

    def _validate_llm_models(self) -> None:
        """两个模型槽都必须是非空文本，模型名是配置值而不是代码常量。

        Raises:
            DomainError: 批处理或创意模型为空。
        """
        for model in (self.batch_model, self.creative_model):
            if not isinstance(model, str) or not model.strip():
                raise DomainError("invalid_config_value")

    def _validate_llm_secret(self) -> None:
        """密钥来源必须指向一把非空密钥；`none` 只允许loopback且不发Authorization。

        Raises:
            DomainError: 远端使用 `none`，或所选来源对应的密钥缺失/为空。
        """
        source = self.llm_api_key_source
        if source == "none":
            parsed = urlsplit(self.llm_base_url or "")
            if parsed.hostname is None or parsed.hostname.lower() not in _LOOPBACK_HOSTS:
                raise DomainError("invalid_config_value")
            return
        selected = {
            "generic": self.llm_api_key,
            "openai": self.openai_api_key,
            "deepseek": self.deepseek_api_key,
            "glm": self.glm_api_key,
        }[source]
        if selected is None or not selected.get_secret_value().strip():
            raise DomainError("invalid_config_value")

    def _validate_llm_prices(self) -> None:
        """费率与价格来源必须显式给出；费率非负且有限。

        Raises:
            DomainError: 任一费率为空/负数/非有限，或价格来源为空。
        """
        rates = (self.llm_input_price_per_million, self.llm_output_price_per_million)
        if any(rate is None or not math.isfinite(rate) or rate < 0 for rate in rates):
            raise DomainError("invalid_config_value")
        if not self.llm_price_source or not self.llm_price_source.strip():
            raise DomainError("invalid_config_value")

    @field_validator("dev_llm_stub_ack", mode="before")
    @classmethod
    def validate_dev_stub_ack(cls, value: object) -> object:
        """只接受逐字确认短语或空值，其余在Literal解析前拒绝。"""
        if value is None or value == "":
            return None
        if value != _DEV_STUB_ACK:
            raise DomainError("invalid_config_value")
        return value

    @model_validator(mode="after")
    def validate_dev_llm_stub_gates(self) -> Settings:
        """dev_stub 必须同时满足development、确认短语与固定数据目录。

        Returns:
            联合闸门通过后的当前配置。

        Raises:
            DomainError: 任一闸门缺失或数据目录不是规范开发目录。
        """
        if self.llm_provider == "dev_stub":
            if (
                self.app_env != "development"
                or self.dev_llm_stub_ack != _DEV_STUB_ACK
                or self.data_path != _DEV_STUB_DATA_PATH
            ):
                raise DomainError("invalid_config_value")
        return self

    @field_validator(
        "format_repair_retries",
        "weekly_days",
        "hot_window_weeks",
        "guest_total_limit",
        mode="after",
    )
    @classmethod
    def validate_non_negative_or_positive(cls, value: int, info: ValidationInfo) -> int:
        """校验重试次数非负，其余窗口与限额为正数。
        Args:
            value: Pydantic 已解析的整数。
            info: 当前配置字段信息。

        Returns:
            满足范围约束的整数。

        Raises:
            DomainError: 值超出字段允许范围。
        """
        minimum = 0 if info.field_name == "format_repair_retries" else 1
        if value < minimum:
            raise DomainError("invalid_config_value")
        return value

    @field_validator("jwt_access_ttl_seconds", mode="after")
    @classmethod
    def validate_jwt_ttl(cls, value: int) -> int:
        """确保访问令牌期限为正数。

        Args:
            value: Pydantic已解析的秒数。

        Returns:
            大于零的原秒数。

        Raises:
            DomainError: 秒数不为正。
        """
        if value <= 0:
            raise DomainError("auth_configuration_invalid")
        return value

    @field_validator("jwt_issuer", "jwt_audience", "guest_quota_policy_version", mode="after")
    @classmethod
    def validate_auth_text(cls, value: str) -> str:
        """确保认证签发者、受众与游客策略标识非空。

        Args:
            value: 待验证的认证配置文本。

        Returns:
            非空原文本。

        Raises:
            DomainError: 文本为空。
        """
        if not value:
            raise DomainError("auth_configuration_invalid")
        return value

    @field_validator("jwt_algorithm", "failed_generation_policy", mode="before")
    @classmethod
    def validate_frozen_auth_literals(cls, value: object, info: ValidationInfo) -> object:
        """在Literal解析前把冻结值错误统一为稳定领域码。

        Args:
            value: 环境变量或构造参数提供的原值。
            info: 当前配置字段信息。

        Returns:
            与冻结值一致的原值。

        Raises:
            DomainError: 算法或失败计次策略不是批准值。
        """
        expected = "HS256" if info.field_name == "jwt_algorithm" else "SETTLE_AND_COUNT"
        if value != expected:
            raise DomainError("auth_configuration_invalid")
        return value

    @field_validator("quota_business_timezone", mode="after")
    @classmethod
    def validate_quota_business_timezone(cls, value: str) -> str:
        """冻结用量业务日为上海时区且独立于通用时区配置。

        Args:
            value: 用量事件归属业务日使用的IANA时区。

        Returns:
            精确的Asia/Shanghai配置值。

        Raises:
            DomainError: 值不是卡04批准的专用时区。
        """
        if value != "Asia/Shanghai":
            raise DomainError("auth_configuration_invalid")
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError as error:
            raise DomainError("auth_configuration_invalid") from error
        return value

    @model_validator(mode="after")
    def validate_auth_secrets(self) -> Settings:
        """校验已配置的两把认证密钥长度足够且彼此独立。

        Returns:
            密钥约束通过后的当前配置。

        Raises:
            DomainError: 任一已提供密钥短于32字节或两者相同。
        """
        jwt_value = None if self.jwt_secret is None else self.jwt_secret.get_secret_value()
        guest_value = (
            None
            if self.guest_device_hmac_secret is None
            else self.guest_device_hmac_secret.get_secret_value()
        )
        if jwt_value is not None and len(jwt_value.encode("utf-8")) < 32:
            raise DomainError("auth_configuration_invalid")
        if guest_value is not None and len(guest_value.encode("utf-8")) < 32:
            raise DomainError("auth_configuration_invalid")
        if jwt_value is not None and guest_value is not None and jwt_value == guest_value:
            raise DomainError("auth_configuration_invalid")
        return self

    @model_validator(mode="after")
    def validate_bilibili_http_gate(self) -> Settings:
        """启用真实HTTP采集时要求作者HMAC密钥已配置。"""
        if self.bilibili_http_enabled and self.bilibili_author_hmac_secret is None:
            raise DomainError("invalid_collection_config")
        return self

    @field_validator(
        "scoring_category_weight",
        "scoring_heat_weight",
        "scoring_relevance_weight",
        mode="after",
    )
    @classmethod
    def validate_weight_range(cls, value: float) -> float:
        """确保每项评分权重位于闭区间零到一。

        Args:
            value: Pydantic 已解析的评分权重。

        Returns:
            满足范围约束的权重。

        Raises:
            DomainError: 权重超出零到一。
        """
        if not 0 <= value <= 1:
            raise DomainError("invalid_config_value")
        return value

    @field_validator("scoring_relevance_weight", mode="after")
    @classmethod
    def validate_weight_total(cls, value: float, info: ValidationInfo) -> float:
        """确保 C、H、R 三项权重总和为一。

        Args:
            value: 已通过单项范围校验的 R 权重。
            info: 包含先前 C、H 权重的校验上下文。

        Returns:
            总和约束通过后的 R 权重。

        Raises:
            DomainError: 三项权重总和不为一。
        """
        total = (
            info.data.get("scoring_category_weight", 0.0)
            + info.data.get("scoring_heat_weight", 0.0)
            + value
        )
        if abs(total - 1.0) > 1e-9:
            raise DomainError("invalid_config_value")
        return value

    @field_validator("timezone", mode="after")
    @classmethod
    def validate_timezone(cls, value: str) -> str:
        """验证配置使用系统可识别的 IANA 时区。

        Args:
            value: IANA 时区名称。

        Returns:
            可加载的原时区名称。

        Raises:
            DomainError: 系统时区库中不存在该名称。
        """
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError as error:
            raise DomainError("invalid_config_value") from error
        return value
