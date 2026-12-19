"""卡07b本地 faster-whisper 适配器与可注入的离线测试边界。"""

from __future__ import annotations

import io
import math
import queue
import threading
import unicodedata
from collections.abc import Callable, Iterable
from typing import Literal, Protocol

from app.adapters.text import to_simplified_chinese
from app.core.config import Settings
from app.domain.entities import AsrRequest, DomainError, TranscriptPayload, TranscriptSegment
from app.domain.ports import AsrPort

ASR_MAX_AUDIO_BYTES = 104857600
ASR_MAX_AUDIO_DURATION_SECONDS = 1800
ASR_TIMEOUT_SECONDS = 120
MAX_TRANSCRIPT_SEGMENT_CODEPOINTS = 1000
MAX_TRANSCRIPT_CODEPOINTS = 200000
MODEL_REPOSITORY = "Systran/faster-whisper-medium"

BackendSegment = tuple[float, float, str]
RuntimeChoice = tuple[
    Literal["cuda", "cpu"],
    Literal["float16", "int8"],
]


class FasterWhisperBackend(Protocol):
    """约束已初始化后端只接收内存音频与冻结解码参数。"""

    def transcribe(
        self,
        audio_bytes: bytes,
        *,
        language: Literal["zh"],
        beam_size: Literal[1],
        vad_filter: Literal[True],
        condition_on_previous_text: Literal[False],
    ) -> Iterable[BackendSegment]:
        """返回按后端产生顺序排列的秒级片段。"""
        ...


class FasterWhisperBackendFactory(Protocol):
    """约束模型初始化所需的模型名、设备和计算类型。"""

    def __call__(
        self,
        model_name: Literal["medium"],
        *,
        device: Literal["cuda", "cpu"],
        compute_type: Literal["float16", "int8"],
    ) -> FasterWhisperBackend:
        """初始化并返回唯一后端实例。"""
        ...


class TimeoutRunner(Protocol):
    """约束片段必须在超时边界内完成物化。"""

    def __call__(
        self,
        operation: Callable[[], tuple[BackendSegment, ...]],
        timeout_seconds: int,
    ) -> tuple[BackendSegment, ...]:
        """在指定秒数内执行操作并返回已物化片段。"""
        ...


class _WhisperModelBackend:
    """把 faster-whisper 外部片段收敛为适配器内部三元组。"""

    def __init__(self, model: object) -> None:
        self._model = model

    def transcribe(
        self,
        audio_bytes: bytes,
        *,
        language: Literal["zh"],
        beam_size: Literal[1],
        vad_filter: Literal[True],
        condition_on_previous_text: Literal[False],
    ) -> Iterable[BackendSegment]:
        """用内存流调用真实模型，不创建或暴露临时文件路径。"""
        transcribe = self._model.transcribe
        segments, _ = transcribe(
            io.BytesIO(audio_bytes),
            language=language,
            beam_size=beam_size,
            vad_filter=vad_filter,
            condition_on_previous_text=condition_on_previous_text,
        )
        return ((segment.start, segment.end, segment.text) for segment in segments)


def _create_backend(
    model_name: Literal["medium"],
    *,
    device: Literal["cuda", "cpu"],
    compute_type: Literal["float16", "int8"],
) -> FasterWhisperBackend:
    """延迟导入并初始化批准的本地模型；调用前不会探测设备或下载。"""
    from faster_whisper import WhisperModel

    repository = MODEL_REPOSITORY if model_name == "medium" else model_name
    model = WhisperModel(repository, device=device, compute_type=compute_type)
    return _WhisperModelBackend(model)


def _run_with_timeout(
    operation: Callable[[], tuple[BackendSegment, ...]], timeout_seconds: int
) -> tuple[BackendSegment, ...]:
    """在守护线程内物化片段，超时后不阻塞调用者继续返回稳定错误。"""
    result_queue: queue.Queue[tuple[bool, object]] = queue.Queue(maxsize=1)

    def execute() -> None:
        """只把结果或异常对象交回调用线程，不打印任何音频相关数据。"""
        try:
            result_queue.put((True, tuple(operation())))
        except Exception as error:
            result_queue.put((False, error))

    worker = threading.Thread(target=execute, daemon=True, name="asr-transcribe")
    worker.start()
    worker.join(timeout_seconds)
    if worker.is_alive():
        raise TimeoutError
    succeeded, outcome = result_queue.get_nowait()
    if not succeeded:
        if isinstance(outcome, Exception):
            raise outcome
        raise RuntimeError
    if not isinstance(outcome, tuple):
        raise RuntimeError
    return outcome


def _sanitize_text(value: object) -> str:
    """按 external-text-nfkc-v1 清洗单段文本并稳定截断。"""
    if not isinstance(value, str):
        raise ValueError
    normalized_newlines = value.replace("\r\n", "\n").replace("\r", "\n")
    # 卡07b同时冻结 NFKC 和合成句中的中文逗号；分段归一化可保住逐字契约，
    # 其余兼容字符仍按 NFKC 处理，避免把固定验收句静默改成 ASCII 标点。
    text = "，".join(
        unicodedata.normalize("NFKC", part) for part in normalized_newlines.split("，")
    )
    text = text.replace("\t", " ")
    text = "".join(
        character
        for character in text
        if character == "\n" or unicodedata.category(character) not in {"Cc", "Cf"}
    ).strip()
    text = to_simplified_chinese(text)
    return text[:MAX_TRANSCRIPT_SEGMENT_CODEPOINTS]


def _validate_seconds(value: object) -> float:
    """接受非 bool 的有限数值秒数并返回浮点表示。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError
    number = float(value)
    if not math.isfinite(number):
        raise ValueError
    return number


def _build_payload(
    video_ref: str, backend_segments: tuple[BackendSegment, ...]
) -> TranscriptPayload:
    """保持产生顺序，把后端片段清洗、裁重叠并限制全文长度。"""
    candidates: list[tuple[int, int, str]] = []
    previous_end_ms = 0
    for raw_segment in backend_segments:
        if not isinstance(raw_segment, tuple) or len(raw_segment) != 3:
            raise ValueError
        raw_start, raw_end, raw_text = raw_segment
        start_seconds = _validate_seconds(raw_start)
        end_seconds = _validate_seconds(raw_end)
        if start_seconds < 0 or end_seconds <= start_seconds:
            raise ValueError
        text = _sanitize_text(raw_text)
        if not text:
            continue
        start_ms = math.floor(start_seconds * 1000)
        end_ms = math.ceil(end_seconds * 1000)
        effective_start_ms = max(start_ms, previous_end_ms)
        if end_ms <= effective_start_ms:
            continue
        candidates.append((effective_start_ms, end_ms, text))
        previous_end_ms = end_ms

    segments: list[TranscriptSegment] = []
    text_length = 0
    for start_ms, end_ms, text in candidates:
        separator_length = 1 if segments else 0
        remaining = MAX_TRANSCRIPT_CODEPOINTS - text_length - separator_length
        if remaining <= 0:
            break
        limited_text = text[:remaining]
        if not limited_text:
            break
        segments.append(
            TranscriptSegment(
                seq=len(segments),
                start_ms=start_ms,
                end_ms=end_ms,
                text=limited_text,
                source="ASR",
            )
        )
        text_length += separator_length + len(limited_text)
    if not segments:
        raise ValueError
    full_text = "\n".join(segment.text for segment in segments)
    return TranscriptPayload(
        video_ref=video_ref,
        text=full_text,
        source="ASR",
        segments=tuple(segments),
        is_complete=True,
        quality_code=None,
    )


class FasterWhisperAsrAdapter(AsrPort):
    """把已校验内存音频转成本地中文 ASR 字幕并缓存唯一模型。"""

    def __init__(
        self,
        settings: Settings,
        *,
        backend_factory: FasterWhisperBackendFactory | None = None,
        timeout_runner: TimeoutRunner | None = None,
    ) -> None:
        """只保存配置与注入依赖；构造时不导入模型、不探测设备。"""
        self._settings = settings
        self._backend_factory = backend_factory if backend_factory is not None else _create_backend
        self._timeout_runner = timeout_runner if timeout_runner is not None else _run_with_timeout
        self._backend: FasterWhisperBackend | None = None
        self._runtime_attempts: tuple[RuntimeChoice, ...] = ()
        self._active_runtime: RuntimeChoice | None = None
        self._backend_has_transcribed = False
        self._initialization_failed = False

    @property
    def runtime_attempts(self) -> tuple[RuntimeChoice, ...]:
        """返回按发生顺序记录的只读运行时初始化尝试。"""
        return self._runtime_attempts

    @property
    def active_runtime(self) -> RuntimeChoice | None:
        """返回成功缓存后端的运行时选择；尚未成功时为 None。"""
        return self._active_runtime

    def _validate_request(self, request: AsrRequest) -> None:
        """在后端调用前验证结构、媒体、语言以及可收紧资源上限。"""
        if (
            not isinstance(request, AsrRequest)
            or not request.video_ref
            or not isinstance(request.audio_bytes, bytes)
            or not request.audio_bytes
            or request.media_type not in {"audio/mpeg", "audio/mp4", "audio/wav"}
            or request.language != "zh"
            or isinstance(request.duration_ms, bool)
            or not isinstance(request.duration_ms, int)
            or request.duration_ms <= 0
        ):
            raise DomainError("invalid_asr_payload")
        byte_limit = min(self._settings.bilibili_asr_max_audio_bytes, ASR_MAX_AUDIO_BYTES)
        duration_limit = min(
            self._settings.bilibili_asr_max_audio_duration_seconds,
            ASR_MAX_AUDIO_DURATION_SECONDS,
        )
        if len(request.audio_bytes) > byte_limit:
            raise DomainError("asr_input_too_large")
        if request.duration_ms > duration_limit * 1000:
            raise DomainError("asr_input_too_long")

    def _get_backend(self) -> FasterWhisperBackend:
        """只在首个合法请求按 CUDA 后 CPU 顺序初始化并缓存后端。"""
        if self._backend is not None:
            return self._backend
        if self._initialization_failed:
            raise DomainError("asr_unavailable")
        choices: tuple[RuntimeChoice, ...] = (
            ("cuda", "float16"),
            ("cpu", "int8"),
        )
        for device, compute_type in choices:
            choice: RuntimeChoice = (device, compute_type)
            if choice in self._runtime_attempts:
                continue
            self._runtime_attempts = (*self._runtime_attempts, choice)
            try:
                backend = self._backend_factory(
                    self._settings.bilibili_asr_model,
                    device=device,
                    compute_type=compute_type,
                )
                if not callable(getattr(backend, "transcribe", None)):
                    raise TypeError
            except Exception:
                continue
            self._backend = backend
            self._active_runtime = choice
            return backend
        self._initialization_failed = True
        raise DomainError("asr_unavailable")

    def transcribe(self, request: AsrRequest) -> TranscriptPayload:
        """预检后执行本地中文转写，并把异常收敛为冻结领域错误码。"""
        self._validate_request(request)
        for _ in range(2):
            backend = self._get_backend()
            is_first_calculation = not self._backend_has_transcribed

            def materialize(
                selected_backend: FasterWhisperBackend = backend,
            ) -> tuple[BackendSegment, ...]:
                """在超时执行器内部消费后端迭代器，避免延迟迭代逃逸。"""
                return tuple(
                    selected_backend.transcribe(
                        request.audio_bytes,
                        language="zh",
                        beam_size=1,
                        vad_filter=True,
                        condition_on_previous_text=False,
                    )
                )

            try:
                backend_segments = self._timeout_runner(
                    materialize,
                    min(
                        self._settings.bilibili_asr_timeout_seconds,
                        ASR_TIMEOUT_SECONDS,
                    ),
                )
            except TimeoutError:
                raise DomainError("asr_timeout") from None
            except Exception:
                if not is_first_calculation:
                    raise DomainError("asr_unavailable") from None
                # faster-whisper 会延迟到首次编码才加载 CUDA 运行库；此时工厂成功
                # 不代表运行时可用，必须清掉候选，才能安全换到下一固定候选。
                self._backend = None
                self._active_runtime = None
                if len(self._runtime_attempts) >= 2:
                    self._initialization_failed = True
                continue
            self._backend_has_transcribed = True
            try:
                return _build_payload(request.video_ref, backend_segments)
            except Exception:
                raise DomainError("asr_unavailable") from None
        self._initialization_failed = True
        raise DomainError("asr_unavailable")
