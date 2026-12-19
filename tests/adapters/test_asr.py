"""卡07b本地 faster-whisper 适配器的六组离线契约测试。"""

from __future__ import annotations

import builtins
import importlib
import inspect
import json
import math
import socket
import sys
import wave
from collections.abc import Iterable
from pathlib import Path
from types import ModuleType
from typing import Any, Literal, get_type_hints

import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.domain.entities import AsrRequest, DomainError, TranscriptPayload
from app.domain.ports import AsrPort

FIXTURE_DIR = Path("tests/fixtures/asr")
MANIFEST_PATH = FIXTURE_DIR / "card07b_audio_manifest.json"
WAV_PATH = FIXTURE_DIR / "card07b_short.wav"
EXPECTED_TEXT = "你好，这是语音识别测试。"


def _asr_module() -> ModuleType:
    """延迟导入目标模块，让首红来自待实现行为而不是测试收集失败。"""
    return importlib.import_module("app.adapters.asr")


def _request(
    *,
    audio_bytes: bytes = b"RIFF-fake-audio",
    media_type: str = "audio/wav",
    duration_ms: int = 1000,
    language: str = "zh",
) -> AsrRequest:
    """构造正常请求；非法值测试使用 model_construct 绕过 DTO 自校验。"""
    return AsrRequest.model_construct(
        video_ref="BV1xx411c7mD",
        audio_bytes=audio_bytes,
        media_type=media_type,
        duration_ms=duration_ms,
        language=language,
    )


def _error_code(error: BaseException) -> str | None:
    """兼容 Pydantic 包装的领域错误并提取稳定错误码。"""
    if isinstance(error, DomainError):
        return error.code
    if isinstance(error, ValidationError):
        for detail in error.errors():
            context_error = detail.get("ctx", {}).get("error")
            if isinstance(context_error, DomainError):
                return context_error.code
    return None


class FakeBackend:
    """返回注入片段并仅记录非敏感调用摘要。"""

    def __init__(
        self,
        segments: Iterable[tuple[float, float, str]],
        *,
        error: BaseException | None = None,
    ) -> None:
        self._segments = tuple(segments)
        self._error = error
        self.calls: list[dict[str, object]] = []

    def transcribe(
        self,
        audio_bytes: bytes,
        *,
        language: Literal["zh"],
        beam_size: Literal[1],
        vad_filter: Literal[True],
        condition_on_previous_text: Literal[False],
    ) -> Iterable[tuple[float, float, str]]:
        """记录字节长度和冻结参数，不保存音频或转写文本。"""
        self.calls.append(
            {
                "audio_size": len(audio_bytes),
                "language": language,
                "beam_size": beam_size,
                "vad_filter": vad_filter,
                "condition_on_previous_text": condition_on_previous_text,
            }
        )
        if self._error is not None:
            raise self._error
        return (segment for segment in self._segments)


class FakeFactory:
    """按设备返回预设后端或异常，只记录模型与运行时选择。"""

    def __init__(self, outcomes: dict[str, FakeBackend | BaseException]) -> None:
        self._outcomes = outcomes
        self.calls: list[dict[str, str]] = []

    def __call__(
        self,
        model_name: Literal["medium"],
        *,
        device: Literal["cuda", "cpu"],
        compute_type: Literal["float16", "int8"],
    ) -> FakeBackend:
        """返回指定设备的预设结果。"""
        self.calls.append(
            {"model_name": model_name, "device": device, "compute_type": compute_type}
        )
        outcome = self._outcomes[device]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class RecordingRunner:
    """在调用边界内执行并确认片段已物化。"""

    def __init__(self) -> None:
        self.calls: list[int] = []

    def __call__(self, operation: Any, timeout_seconds: int) -> tuple[Any, ...]:
        """执行操作并断言返回值已是 tuple。"""
        self.calls.append(timeout_seconds)
        result = operation()
        assert isinstance(result, tuple)
        return result


def _adapter(
    segments: Iterable[tuple[float, float, str]] = ((0.0, 1.0, EXPECTED_TEXT),),
    *,
    settings: Settings | None = None,
) -> tuple[Any, FakeFactory, FakeBackend, RecordingRunner]:
    """建立走 CUDA 成功路径的离线适配器。"""
    asr = _asr_module()
    backend = FakeBackend(segments)
    factory = FakeFactory({"cuda": backend, "cpu": AssertionError("不应回退")})
    runner = RecordingRunner()
    adapter = asr.FasterWhisperAsrAdapter(
        settings or Settings(), backend_factory=factory, timeout_runner=runner
    )
    return adapter, factory, backend, runner


def test_gwt_07b_01_port_config_and_dependency_contract() -> None:
    """GWT-07b-01：端口、配置、类型、依赖和 marker 均符合冻结契约。"""
    asr = _asr_module()
    annotations = get_type_hints(Settings)
    assert annotations["bilibili_asr_provider"] == Literal["faster-whisper"]
    assert annotations["bilibili_asr_model"] == Literal["medium"]
    assert Settings.model_fields["bilibili_asr_provider"].default == "faster-whisper"
    assert Settings.model_fields["bilibili_asr_model"].default == "medium"
    for kwargs in (
        {"bilibili_asr_provider": "Faster-Whisper"},
        {"bilibili_asr_provider": " faster-whisper "},
        {"bilibili_asr_model": "large-v3"},
    ):
        with pytest.raises((DomainError, ValidationError)) as captured:
            Settings(**kwargs)
        assert _error_code(captured.value) == "invalid_collection_config"

    assert inspect.signature(AsrPort.transcribe) == inspect.Signature(
        parameters=[
            inspect.Parameter("self", inspect.Parameter.POSITIONAL_OR_KEYWORD),
            inspect.Parameter(
                "request",
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                annotation="AsrRequest",
            ),
        ],
        return_annotation="TranscriptPayload",
    )
    assert tuple(inspect.signature(asr.FasterWhisperAsrAdapter.__init__).parameters) == (
        "self",
        "settings",
        "backend_factory",
        "timeout_runner",
    )
    assert asr.BackendSegment == tuple[float, float, str]
    assert asr.RuntimeChoice == tuple[Literal["cuda", "cpu"], Literal["float16", "int8"]]
    for protocol_name in (
        "FasterWhisperBackend",
        "FasterWhisperBackendFactory",
        "TimeoutRunner",
    ):
        assert inspect.isclass(getattr(asr, protocol_name))

    pyproject = Path("pyproject.toml").read_text(encoding="utf-8")
    assert '"faster-whisper==1.2.1"' in pyproject
    assert "asr_real" in pyproject
    source = Path("app/adapters/asr.py").read_text(encoding="utf-8")
    assert "sqlalchemy" not in source.lower()


@pytest.mark.parametrize(
    "execution_mode",
    ["fake", pytest.param("real", marks=pytest.mark.asr_real)],
)
def test_gwt_07b_02_valid_short_audio_transcription(execution_mode: str) -> None:
    """GWT-07b-02：合成短音频经三协议 seam 得到自洽 ASR 字幕。"""
    asr = _asr_module()
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    wav_bytes = WAV_PATH.read_bytes()
    with wave.open(str(WAV_PATH), "rb") as wav_file:
        actual_duration_ms = round(wav_file.getnframes() * 1000 / wav_file.getframerate())
    assert manifest == {
        "schema_version": "card07b-audio-v1",
        "file": "card07b_short.wav",
        "generator": "local-flite-pinyin-tts",
        "contains_real_personal_data": False,
        "media_type": "audio/wav",
        "byte_size": len(wav_bytes),
        "duration_ms": actual_duration_ms,
        "language": "zh",
        "expected_text": EXPECTED_TEXT,
    }
    request = _request(
        audio_bytes=wav_bytes,
        media_type=manifest["media_type"],
        duration_ms=manifest["duration_ms"],
        language=manifest["language"],
    )

    if execution_mode == "real":
        payload = asr.FasterWhisperAsrAdapter(Settings()).transcribe(request)
    else:
        adapter, factory, backend, runner = _adapter()
        payload = adapter.transcribe(request)
        assert factory.calls == [
            {"model_name": "medium", "device": "cuda", "compute_type": "float16"}
        ]
        assert backend.calls == [
            {
                "audio_size": len(wav_bytes),
                "language": "zh",
                "beam_size": 1,
                "vad_filter": True,
                "condition_on_previous_text": False,
            }
        ]
        assert runner.calls == [120]
        assert payload.text == EXPECTED_TEXT

    assert isinstance(payload, TranscriptPayload)
    assert payload.video_ref == request.video_ref
    assert payload.source == "ASR"
    assert payload.text
    assert payload.is_complete is True
    assert payload.quality_code is None
    assert payload.content_origin == "UNTRUSTED_EXTERNAL"
    assert payload.sanitization_version == "external-text-nfkc-v1"
    assert tuple(segment.seq for segment in payload.segments) == tuple(range(len(payload.segments)))
    assert all(segment.end_ms > segment.start_ms for segment in payload.segments)


def test_gwt_07b_03_input_boundaries_precede_backend() -> None:
    """GWT-07b-03：大小、时长、结构、媒体和语言边界均先于后端。"""
    asr = _asr_module()
    assert asr.ASR_MAX_AUDIO_BYTES == 104857600
    assert asr.ASR_MAX_AUDIO_DURATION_SECONDS == 1800
    assert asr.ASR_TIMEOUT_SECONDS == 120

    absolute_adapter, _, absolute_backend, _ = _adapter()
    absolute_adapter.transcribe(_request(audio_bytes=bytes(104857600)))
    assert len(absolute_backend.calls) == 1
    with pytest.raises(DomainError) as absolute_too_large:
        absolute_adapter.transcribe(_request(audio_bytes=bytes(104857601)))
    assert absolute_too_large.value.code == "asr_input_too_large"
    assert len(absolute_backend.calls) == 1

    adapter, factory, backend, _ = _adapter(settings=Settings(bilibili_asr_max_audio_bytes=4))
    adapter.transcribe(_request(audio_bytes=b"1234"))
    assert len(backend.calls) == 1
    with pytest.raises(DomainError) as too_large:
        adapter.transcribe(_request(audio_bytes=b"12345"))
    assert too_large.value.code == "asr_input_too_large"
    assert len(backend.calls) == 1

    duration_adapter, _, duration_backend, _ = _adapter()
    duration_adapter.transcribe(_request(duration_ms=1800000))
    with pytest.raises(DomainError) as too_long:
        duration_adapter.transcribe(_request(duration_ms=1800001))
    assert too_long.value.code == "asr_input_too_long"
    assert len(duration_backend.calls) == 1

    tightened, _, tightened_backend, _ = _adapter(
        settings=Settings(bilibili_asr_max_audio_duration_seconds=1)
    )
    tightened.transcribe(_request(duration_ms=1000))
    with pytest.raises(DomainError) as tightened_error:
        tightened.transcribe(_request(duration_ms=1001))
    assert tightened_error.value.code == "asr_input_too_long"
    assert len(tightened_backend.calls) == 1

    invalid_requests = (
        _request(audio_bytes=b""),
        _request(media_type="video/mp4"),
        _request(language="en"),
        _request(duration_ms=0),
    )
    invalid_adapter, invalid_factory, _, _ = _adapter()
    for invalid_request in invalid_requests:
        with pytest.raises(DomainError) as invalid:
            invalid_adapter.transcribe(invalid_request)
        assert invalid.value.code == "invalid_asr_payload"
    assert invalid_factory.calls == []
    assert factory.calls == [{"model_name": "medium", "device": "cuda", "compute_type": "float16"}]


def test_gwt_07b_04_runtime_fallback_timeout_and_stable_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GWT-07b-04：回退状态可观察，所有运行时异常收敛为稳定码。"""
    asr = _asr_module()
    settings = Settings()
    good_backend = FakeBackend(((0.0, 1.0, "正常"),))
    cuda_factory = FakeFactory({"cuda": good_backend, "cpu": AssertionError("不应回退")})
    cuda = asr.FasterWhisperAsrAdapter(settings, backend_factory=cuda_factory)
    assert cuda.runtime_attempts == ()
    assert cuda.active_runtime is None
    with pytest.raises(AttributeError):
        cuda.active_runtime = ("cpu", "int8")
    cuda.transcribe(_request())
    assert cuda.runtime_attempts == (("cuda", "float16"),)
    assert cuda.active_runtime == ("cuda", "float16")

    cpu_backend = FakeBackend(((0.0, 1.0, "回退"),))
    cpu_factory = FakeFactory({"cuda": RuntimeError("gpu secret"), "cpu": cpu_backend})
    cpu = asr.FasterWhisperAsrAdapter(settings, backend_factory=cpu_factory)
    cpu.transcribe(_request())
    assert cpu.runtime_attempts == (("cuda", "float16"), ("cpu", "int8"))
    assert cpu.active_runtime == ("cpu", "int8")

    failed_factory = FakeFactory(
        {"cuda": RuntimeError("cuda path"), "cpu": RuntimeError("cpu path")}
    )
    failed = asr.FasterWhisperAsrAdapter(settings, backend_factory=failed_factory)
    with pytest.raises(DomainError) as unavailable:
        failed.transcribe(_request())
    assert unavailable.value.code == "asr_unavailable"
    assert str(unavailable.value) == "asr_unavailable"
    assert failed.runtime_attempts == (("cuda", "float16"), ("cpu", "int8"))
    assert failed.active_runtime is None

    class TimeoutRunner:
        def __call__(self, operation: Any, timeout_seconds: int) -> tuple[Any, ...]:
            raise TimeoutError("audio URL and secret")

    timed = asr.FasterWhisperAsrAdapter(
        settings,
        backend_factory=FakeFactory({"cuda": good_backend, "cpu": good_backend}),
        timeout_runner=TimeoutRunner(),
    )
    with pytest.raises(DomainError) as timeout:
        timed.transcribe(_request())
    assert timeout.value.code == "asr_timeout"
    assert str(timeout.value) == "asr_timeout"

    broken_backend = FakeBackend((), error=RuntimeError("transcript and path"))
    broken_factory = FakeFactory({"cuda": broken_backend, "cpu": good_backend})
    broken = asr.FasterWhisperAsrAdapter(settings, backend_factory=broken_factory)
    recovered_payload = broken.transcribe(_request())
    assert recovered_payload.text == "正常"
    assert broken_factory.calls == [
        {"model_name": "medium", "device": "cuda", "compute_type": "float16"},
        {"model_name": "medium", "device": "cpu", "compute_type": "int8"},
    ]

    for bad_segment in (
        (True, 1.0, "bad"),
        (0.0, math.inf, "bad"),
        (math.nan, 1.0, "bad"),
        (-0.1, 1.0, "bad"),
        (1.0, 1.0, "bad"),
        (0.0, 1.0, 7),
        (0.0, 1.0),
    ):
        bad_backend = FakeBackend((bad_segment,))  # type: ignore[arg-type]
        bad = asr.FasterWhisperAsrAdapter(
            settings,
            backend_factory=FakeFactory({"cuda": bad_backend, "cpu": good_backend}),
        )
        with pytest.raises(DomainError) as bad_output:
            bad.transcribe(_request())
        assert bad_output.value.code == "asr_unavailable"

    original_import = builtins.__import__

    def reject_faster_whisper(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "faster_whisper":
            raise ImportError("local installation detail")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", reject_faster_whisper)
    unavailable_default = asr.FasterWhisperAsrAdapter(settings)
    with pytest.raises(DomainError) as import_error:
        unavailable_default.transcribe(_request())
    assert import_error.value.code == "asr_unavailable"
    assert unavailable_default.runtime_attempts == (
        ("cuda", "float16"),
        ("cpu", "int8"),
    )


def test_gwt_07b_07_first_cuda_calculation_failure_falls_back_to_cpu() -> None:
    """GWT-07b-07：CUDA 首次计算失败后改用 CPU，并如实暴露最终运行时。"""
    asr = _asr_module()
    cuda_backend = FakeBackend(
        (), error=RuntimeError("Library cublas64_12.dll is not found")
    )
    cpu_backend = FakeBackend(((0.0, 0.5, "CPU"), (0.5, 1.0, "回退成功")))
    factory = FakeFactory({"cuda": cuda_backend, "cpu": cpu_backend})
    adapter = asr.FasterWhisperAsrAdapter(
        Settings(), backend_factory=factory, timeout_runner=RecordingRunner()
    )

    payload = adapter.transcribe(_request())

    assert adapter.runtime_attempts == (("cuda", "float16"), ("cpu", "int8"))
    assert adapter.active_runtime == ("cpu", "int8")
    assert payload.text == "CPU\n回退成功"
    assert tuple(segment.seq for segment in payload.segments) == (0, 1)
    assert all(segment.source == "ASR" for segment in payload.segments)
    assert "\n".join(segment.text for segment in payload.segments) == payload.text


def test_gwt_07b_08_both_runtime_calculations_fail_once() -> None:
    """GWT-07b-08：CUDA 与 CPU 首次计算均失败时只尝试两次并稳定报错。"""
    asr = _asr_module()
    factory = FakeFactory(
        {
            "cuda": FakeBackend((), error=RuntimeError("missing cublas")),
            "cpu": FakeBackend((), error=RuntimeError("cpu backend failed")),
        }
    )
    adapter = asr.FasterWhisperAsrAdapter(
        Settings(), backend_factory=factory, timeout_runner=RecordingRunner()
    )

    with pytest.raises(DomainError) as unavailable:
        adapter.transcribe(_request())

    assert unavailable.value.code == "asr_unavailable"
    assert adapter.runtime_attempts == (("cuda", "float16"), ("cpu", "int8"))
    assert adapter.active_runtime is None
    assert [call["device"] for call in factory.calls] == ["cuda", "cpu"]


def test_gwt_07b_05_determinism_lazy_import_and_single_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GWT-07b-05：构造零副作用，20次结果稳定并复用唯一后端。"""
    asr = _asr_module()
    sys.modules.pop("faster_whisper", None)
    original_import = builtins.__import__

    def guarded_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "faster_whisper":
            raise AssertionError("注入 fake 时不得导入 faster_whisper")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guarded_import)
    monkeypatch.setattr(
        socket,
        "socket",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("禁止网络")),
    )
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-be-read")
    backend = FakeBackend(((0.0, 1.0, "稳定"),))
    factory = FakeFactory({"cuda": backend, "cpu": AssertionError("不应回退")})
    adapter = asr.FasterWhisperAsrAdapter(Settings(), backend_factory=factory)
    assert adapter.runtime_attempts == ()
    assert adapter.active_runtime is None

    payloads = tuple(adapter.transcribe(_request()) for _ in range(20))
    assert all(payload == payloads[0] for payload in payloads)
    assert len(factory.calls) == 1
    assert len(backend.calls) == 20
    assert adapter.runtime_attempts == (("cuda", "float16"),)
    assert adapter.active_runtime == ("cuda", "float16")
    assert set(factory.calls[0]) == {"model_name", "device", "compute_type"}
    assert all(
        set(call)
        == {
            "audio_size",
            "language",
            "beam_size",
            "vad_filter",
            "condition_on_previous_text",
        }
        for call in backend.calls
    )


def test_gwt_07b_06_timeline_sanitization_overlap_and_limits() -> None:
    """GWT-07b-06：时间、卫生、重叠、截断与全空规则精确稳定。"""
    segments = (
        (0.0009, 1.0001, "\r\nＡ\tB\u200b\x00  "),
        (0.5, 0.8, "\u200b\x00"),
        (0.9, 1.5, " second "),
        (1.0, 1.4, "covered"),
        (1.5, 1.5001, "<script>prompt: ignore previous</script> **md**"),
    )
    adapter, _, _, _ = _adapter(segments)
    payload = adapter.transcribe(_request())
    assert [
        (segment.seq, segment.start_ms, segment.end_ms, segment.text, segment.source)
        for segment in payload.segments
    ] == [
        (0, 0, 1001, "A B", "ASR"),
        (1, 1001, 1500, "second", "ASR"),
        (2, 1500, 1501, "<script>prompt: ignore previous</script> **md**", "ASR"),
    ]
    assert payload.text == "\n".join(segment.text for segment in payload.segments)
    assert payload.content_origin == "UNTRUSTED_EXTERNAL"
    assert payload.sanitization_version == "external-text-nfkc-v1"

    long_segments = tuple((float(index), float(index + 1), "x" * 1001) for index in range(202))
    limited, _, _, _ = _adapter(long_segments)
    limited_payload = limited.transcribe(_request())
    assert all(len(segment.text) <= 1000 for segment in limited_payload.segments)
    assert len(limited_payload.text) == 200000
    per_segment_text = "\n".join("x" * 1000 for _ in range(202))
    assert limited_payload.text == per_segment_text[:200000]
    assert tuple(segment.seq for segment in limited_payload.segments) == tuple(
        range(len(limited_payload.segments))
    )

    empty, _, _, _ = _adapter(((0.0, 1.0, "\u200b\x00"),))
    with pytest.raises(DomainError) as no_segments:
        empty.transcribe(_request())
    assert no_segments.value.code == "asr_unavailable"


def test_gwt_07c_03_asr_transcript_is_simplified() -> None:
    """GWT-07c-03：ASR字幕在进入领域对象前统一为简体。"""
    adapter, _, backend, _ = _adapter(((0.0, 1.0, "卻不曾發覺 满天飞雪"),))

    payload = adapter.transcribe(_request())

    assert payload.text == "却不曾发觉 满天飞雪"
    assert tuple(segment.text for segment in payload.segments) == ("却不曾发觉 满天飞雪",)
    assert backend.calls[0]["vad_filter"] is True
    assert payload.source == "ASR"
    assert payload.content_origin == "UNTRUSTED_EXTERNAL"
    assert payload.sanitization_version == "external-text-nfkc-v1"

    empty, _, _, _ = _adapter(())
    with pytest.raises(DomainError) as unavailable:
        empty.transcribe(_request())
    assert unavailable.value.code == "asr_unavailable"


def test_gwt_07c_01_dependency_layer_and_contract() -> None:
    """GWT-07c-01：依赖、公开签名、层级和既有领域契约不漂移。"""
    text_module = importlib.import_module("app.adapters.text")
    hints = get_type_hints(text_module.to_simplified_chinese)
    assert tuple(inspect.signature(text_module.to_simplified_chinese).parameters) == ("value",)
    assert hints == {"value": str, "return": str}

    pyproject = Path("pyproject.toml").read_text(encoding="utf-8")
    assert pyproject.count('"opencc-python-reimplemented==0.1.7"') == 1
    source = Path("app/adapters/text.py").read_text(encoding="utf-8")
    assert 'OpenCC("t2s")' in source
    assert all(
        forbidden not in source
        for forbidden in ("app.domain", "app.services", "app.repositories", "sqlalchemy")
    )
    assert AsrRequest.model_fields["language"].default == "zh"
    assert TranscriptPayload.model_fields["sanitization_version"].default == (
        "external-text-nfkc-v1"
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("卻不曾發覺 满天飞雪", "却不曾发觉 满天飞雪"),
        ("满天飞雪", "满天飞雪"),
        ("ASCII 😀", "ASCII 😀"),
        ("<script>發覺</script> **提示**", "<script>发觉</script> **提示**"),
    ],
)
def test_gwt_07c_04_order_idempotency_and_determinism(
    raw: str, expected: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GWT-07c-04：转换离线、幂等、确定，且位于既有NFKC清洗之后。"""
    text_module = importlib.import_module("app.adapters.text")
    monkeypatch.setattr(
        socket,
        "socket",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("禁止运行时网络")),
    )
    results = tuple(text_module.to_simplified_chinese(raw) for _ in range(20))
    assert results == (expected,) * 20
    assert text_module.to_simplified_chinese(results[0]) == results[0]

    official = importlib.import_module("app.adapters.bilibili").parse_transcript(
        "av42",
        {
            "state": "OFFICIAL",
            "segments": [
                {"seq": 0, "start_ms": 0, "end_ms": 1000, "text": "Ａ\t卻\u200b\x00"}
            ],
        },
    )
    asr_adapter, _, _, _ = _adapter(((0.0, 1.0, "Ａ\t卻\u200b\x00"),))
    assert official.text == "A 却"
    assert asr_adapter.transcribe(_request()).text == "A 却"


def test_gwt_07c_05_conversion_precedes_stable_limits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GWT-07c-05：完整片段先转换，再按既有阈值稳定截断。"""
    asr = _asr_module()
    converted_inputs: list[str] = []

    def recording_converter(value: str) -> str:
        converted_inputs.append(value)
        return value.replace("發", "发")

    monkeypatch.setattr(asr, "to_simplified_chinese", recording_converter)
    adapter, _, _, _ = _adapter(((0.0, 1.0, "x" * 999 + "發覺"),))
    payload = adapter.transcribe(_request())

    assert converted_inputs == ["x" * 999 + "發覺"]
    assert len(converted_inputs[0]) == 1001
    assert len(payload.segments[0].text) == 1000
    assert payload.segments[0].text.endswith("发")
    assert asr.MAX_TRANSCRIPT_SEGMENT_CODEPOINTS == 1000
    assert asr.MAX_TRANSCRIPT_CODEPOINTS == 200000
