"""Compile source scripts into reviewed, Seedance-ready prompts.

Python owns deterministic source segmentation, source-text preservation,
duration selection, reference policy, and final prompt rendering.  The model
only returns short performance annotations for already-fixed segments.
"""

from __future__ import annotations

import json
import hashlib
import math
import os
import re
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Literal, Protocol
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

import mindsync_cli


ReferenceMode = Literal["image", "video", "none"]
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tif", ".tiff"}
VIDEO_SUFFIXES = {".mp4", ".mov", ".m4v", ".webm", ".avi", ".mkv", ".mpeg", ".mpg"}
AUDIO_SUFFIXES = {".wav", ".mp3", ".m4a", ".aac", ".flac", ".ogg"}
MODE_VALUES = {"image", "video", "none"}
REFERENCE_TOKEN_PATTERN = re.compile(r"@(?:图片|视频|音频)\d+")
DEFAULT_SPEECH_RATE = 6.0
DEFAULT_PERFORMANCE_STYLE = "热情自然、有交流感，语气积极，重点词清晰有力，节奏随内容自然增强"
MIN_CLIP_SECONDS = 5
MAX_CLIP_SECONDS = 15
TARGET_CLIP_SECONDS_MIN = 11.0
TARGET_CLIP_SECONDS_MAX = 14.5
_CHINESE_DIGITS = "零一二三四五六七八九"
_SMALL_NUMBER_UNITS = ("", "十", "百", "千")
_LARGE_NUMBER_UNITS = ("", "万", "亿", "兆")
_MEASUREMENT_PRONUNCIATION_UNITS = {
    "mah": 3,  # 毫安时
    "kg": 2,  # 千克
    "ml": 2,  # 毫升
    "cm": 2,  # 厘米
    "mm": 2,  # 毫米
    "km": 2,  # 千米
    "g": 1,  # 克
    "l": 1,  # 升
    "m": 1,  # 米
}
_NUMBER_PATTERN = re.compile(
    r"(?P<number>\d[\d,]*(?:\.\d+)?)\s*(?P<unit>mah|kg|ml|cm|mm|km|g|l|m)?",
    re.IGNORECASE,
)
_PERCENT_PATTERN = re.compile(
    r"(?P<comparator>>=|<=|>|<|≥|≤)?\s*(?P<number>\d[\d,]*(?:\.\d+)?)\s*%"
)
_PRODUCTION_PREFIX_PATTERN = re.compile(
    r"(?m)^[ \t]*(?:脚本\s*\d*|口播\s*\d*|角色|画外音)[ \t]*[:：][ \t]*"
)
_PRODUCTION_NOTE_PATTERN = re.compile(
    r"(?:【|\[|（|\()(?:动作|时长|制作|镜头|备注)[^】\]\)）]*(?:】|\]|）|\))"
)
_FORBIDDEN_DEPENDENCY_PHRASES = (
    "同上",
    "延续上一段",
    "延续同一人物",
    "保持上一段服装",
    "延续同一场景",
)
_FORBIDDEN_ACTION_PATTERN = re.compile(
    r"比出.*(?:数字|手指)|快速乱挥|拍桌|指向镜头|遮挡面部|伸手靠近镜头|"
    r"大幅移动|拿取|展示产品|拆开|冲泡|饮用|佩戴|安装|拆装"
)
_SEMANTIC_EXECUTOR = ThreadPoolExecutor(
    max_workers=2, thread_name_prefix="mindsync-semantic"
)
_SEMANTIC_IN_FLIGHT: set[str] = set()
_SEMANTIC_IN_FLIGHT_LOCK = threading.Lock()


class CompilerError(ValueError):
    """A client-correctable compilation error with a stable machine code."""

    def __init__(self, code: str, message: str, *, status_code: int = 422) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


class ReferenceAssets(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_image: str = Field(default="@图片1", min_length=1, max_length=2_000)
    face_image: str | None = Field(default=None, max_length=2_000)
    motion_video: str | None = Field(default=None, max_length=2_000)
    voice_audio: str = Field(default="@音频1", min_length=1, max_length=2_000)


class CelebrityReferenceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    celebrity: str = Field(min_length=1, max_length=80)
    reference_mode: ReferenceMode | None = None
    reference_assets: ReferenceAssets = Field(default_factory=ReferenceAssets)


class SemanticSegment(BaseModel):
    """One contiguous source-text segment annotated by the semantic runner."""

    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=10_000)
    tone: str = Field(default="自然", max_length=200)
    performance_state: str = Field(default="自然口播", max_length=500)
    actions: list[str] = Field(min_length=2, max_length=4)
    risk_flags: list[str] = Field(default_factory=list, max_length=20)
    extra_timing_seconds: float = Field(default=0.0, ge=0.0, le=5.0)

    @field_validator("actions")
    @classmethod
    def actions_are_nonempty(cls, value: list[str]) -> list[str]:
        if any(not action.strip() for action in value):
            raise ValueError("actions must contain non-empty strings")
        if any(REFERENCE_TOKEN_PATTERN.search(action) for action in value):
            raise ValueError("semantic actions cannot contain reference tokens")
        if any(_FORBIDDEN_ACTION_PATTERN.search(action) for action in value):
            raise ValueError("semantic actions contain a forbidden or unsupported action")
        return [action.strip() for action in value]

    @field_validator("tone", "performance_state")
    @classmethod
    def semantic_text_has_no_reference_tokens(cls, value: str) -> str:
        if REFERENCE_TOKEN_PATTERN.search(value):
            raise ValueError("semantic annotations cannot contain reference tokens")
        return value

    @field_validator("risk_flags")
    @classmethod
    def risk_flags_have_no_reference_tokens(cls, value: list[str]) -> list[str]:
        if any(REFERENCE_TOKEN_PATTERN.search(item) for item in value):
            raise ValueError("risk flags cannot contain reference tokens")
        return value


class CompilationProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    segments: list[SemanticSegment] = Field(min_length=1, max_length=50)


class PerformanceAnnotation(BaseModel):
    """Short semantic guidance for one immutable local segment."""

    model_config = ConfigDict(extra="forbid")

    index: int = Field(ge=1, le=50)
    tone: str = Field(default="热情自然、有交流感", min_length=1, max_length=200)
    performance_state: str = Field(default="积极自然口播", min_length=1, max_length=500)
    actions: list[str] = Field(min_length=2, max_length=4)
    risk_flags: list[str] = Field(default_factory=list, max_length=20)
    extra_timing_seconds: float = Field(default=0.0, ge=0.0, le=5.0)

    @field_validator("actions")
    @classmethod
    def actions_are_safe(cls, value: list[str]) -> list[str]:
        cleaned = [action.strip() for action in value]
        if any(not action for action in cleaned):
            raise ValueError("actions must contain non-empty strings")
        if any(REFERENCE_TOKEN_PATTERN.search(action) for action in cleaned):
            raise ValueError("semantic actions cannot contain reference tokens")
        if any(_FORBIDDEN_ACTION_PATTERN.search(action) for action in cleaned):
            raise ValueError("semantic actions contain a forbidden or unsupported action")
        return cleaned

    @field_validator("tone", "performance_state")
    @classmethod
    def text_has_no_reference_tokens(cls, value: str) -> str:
        if REFERENCE_TOKEN_PATTERN.search(value):
            raise ValueError("semantic annotations cannot contain reference tokens")
        return value.strip()

    @field_validator("risk_flags")
    @classmethod
    def risks_have_no_reference_tokens(cls, value: list[str]) -> list[str]:
        if any(REFERENCE_TOKEN_PATTERN.search(item) for item in value):
            raise ValueError("risk flags cannot contain reference tokens")
        return [item.strip() for item in value if item.strip()]


class PerformanceProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    annotations: list[PerformanceAnnotation] = Field(min_length=1, max_length=50)


class _FastPerformanceAnnotation(BaseModel):
    """Compact wire format used only for the remote semantic call."""

    model_config = ConfigDict(extra="forbid")

    i: int = Field(ge=1, le=50)
    t: str = Field(min_length=1, max_length=120)
    s: str = Field(min_length=1, max_length=240)
    a: list[str] = Field(min_length=2, max_length=4)


class _FastPerformanceProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[_FastPerformanceAnnotation] = Field(min_length=1, max_length=50)


def _performance_proposal_from_compact(
    compact: _FastPerformanceProposal,
) -> PerformanceProposal:
    safe_fallbacks = ["轻微点头", "自然摊手", "开放手掌", "小幅说明"]
    annotations: list[PerformanceAnnotation] = []
    for item in compact.items:
        actions = [
            action.strip()
            for action in item.a
            if action.strip()
            and not REFERENCE_TOKEN_PATTERN.search(action)
            and not _FORBIDDEN_ACTION_PATTERN.search(action)
        ][:4]
        for fallback in safe_fallbacks:
            if len(actions) >= 2:
                break
            if fallback not in actions:
                actions.append(fallback)
        tone = item.t.strip()
        state = item.s.strip()
        if REFERENCE_TOKEN_PATTERN.search(tone):
            tone = "热情自然、有交流感，重点词清晰"
        if REFERENCE_TOKEN_PATTERN.search(state):
            state = "积极自然口播，节奏流畅"
        annotations.append(
            PerformanceAnnotation(
                index=item.i,
                tone=tone,
                performance_state=state,
                actions=actions,
            )
        )
    return PerformanceProposal(annotations=annotations)


class ScriptCompileRequest(BaseModel):
    """Input for one reviewed script compilation."""

    model_config = ConfigDict(extra="forbid")

    script: str = Field(min_length=1, max_length=50_000)
    celebrity: str = Field(min_length=1, max_length=80)
    ip_style: str = Field(
        default=DEFAULT_PERFORMANCE_STYLE,
        min_length=1,
        max_length=500,
    )
    speech_rate: float = Field(default=DEFAULT_SPEECH_RATE, ge=1.0, le=20.0)
    # A task-level mode overrides the profile mode.  One of them must exist.
    reference_mode: ReferenceMode | None = None
    reference_assets: ReferenceAssets | None = None
    celebrity_default: CelebrityReferenceConfig | None = None
    model: str = Field(default=mindsync_cli.DEFAULT_MODEL, min_length=1, max_length=128)
    duration_seconds: int | None = Field(
        default=None, ge=MIN_CLIP_SECONDS, le=MAX_CLIP_SECONDS
    )
    prompt_hint: str = Field(default="", max_length=5_000)
    pronunciation_replacements: dict[str, str] = Field(
        default_factory=dict,
        max_length=50,
        description="User-approved source spelling to spoken-text replacements.",
    )

    @model_validator(mode="after")
    def profile_matches_celebrity(self) -> "ScriptCompileRequest":
        if self.celebrity_default is not None and self.celebrity_default.celebrity != self.celebrity:
            raise ValueError("celebrity_default does not match celebrity")
        if REFERENCE_TOKEN_PATTERN.search(self.prompt_hint):
            raise ValueError("prompt_hint cannot contain reference tokens")
        if REFERENCE_TOKEN_PATTERN.search(self.ip_style):
            raise ValueError("ip_style cannot contain reference tokens")
        for source, spoken in self.pronunciation_replacements.items():
            if not source or not spoken or len(source) > 100 or len(spoken) > 100:
                raise ValueError("pronunciation replacements must contain non-empty values up to 100 characters")
            if REFERENCE_TOKEN_PATTERN.search(source) or REFERENCE_TOKEN_PATTERN.search(spoken):
                raise ValueError("pronunciation replacements cannot contain reference tokens")
        if any(
            phrase in value
            for value in (self.ip_style, self.prompt_hint)
            for phrase in _FORBIDDEN_DEPENDENCY_PHRASES
        ):
            raise ValueError("task instructions cannot depend on a previous segment")
        return self


class CompiledSegment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    index: int = Field(ge=1)
    source_text: str
    spoken_text: str
    prompt: str
    duration_seconds: int
    reference_mode: ReferenceMode
    pronunciation_units: int
    estimated_speech_seconds: float
    buffer_seconds: float
    risk_flags: list[str]
    cut_reason: str


class SourceVerification(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_characters: int
    joined_characters: int
    added_content: bool
    omitted_content: bool
    modified_text: bool
    modified_punctuation: bool
    reordered: bool
    exact_match: bool


class CompiledScript(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    celebrity: str
    reference_mode: ReferenceMode
    reference_assets: ReferenceAssets
    model: str
    input_script: str
    source_script: str
    pronunciation_replacements: dict[str, str]
    original_visible_characters: int
    pronunciation_units: int
    speech_rate: float
    estimated_total_speech_seconds: float
    theoretical_minimum_generations: int
    actual_generations: int
    original_generation_total_seconds: int
    source_verification: SourceVerification
    segments: list[CompiledSegment]
    timings_ms: dict[str, float] = Field(default_factory=dict)
    review_required: Literal[True] = True


class SemanticRunner(Protocol):
    def __call__(
        self,
        *,
        segments: list[str],
        celebrity: str,
        ip_style: str,
        speech_rate: float,
        prompt_hint: str,
    ) -> PerformanceProposal: ...


SYSTEM_INSTRUCTIONS = """为已切好的Seedance单人口播片段做简短表演标注。只输出JSON，不复制或改写台词。
格式严格为{"items":[{"i":1,"t":"语气","s":"状态","a":["动作1","动作2"]}]}。每个输入片段按原顺序输出一项：i=序号，t=热情自然且有交流感的具体语气，s=简短表演状态，a=2至4个简单自然动作。
不得因人物姓名预设沉稳、克制或冷淡。禁止第二人物/人声、画外音、比数字手势、复杂连续手势、快速乱挥、拍桌、指镜头、遮脸、靠近镜头、大幅移动及操作不存在的道具。不得输出任何@引用或依赖前段的表达。
"""


class OpenAICompilerRunner:
    """Structured-output runner. Import OpenAI lazily so local tests need no key."""

    def __init__(
        self,
        *,
        model: str | None = None,
        api_key: str | None = None,
        base_url: str | None = None,
        reasoning_effort: str | None = None,
    ) -> None:
        self.model = model or os.environ.get("OPENAI_MODEL", "gpt-5.6")
        self.api_key = api_key or os.environ.get("OPENAI_API_KEY")
        self.base_url = base_url or os.environ.get("OPENAI_BASE_URL")
        self.reasoning_effort = reasoning_effort or os.environ.get(
            "OPENAI_REASONING_EFFORT", "high"
        )
        if self.reasoning_effort not in {
            "none",
            "minimal",
            "low",
            "medium",
            "high",
            "xhigh",
        }:
            raise CompilerError(
                "MODEL_RUNNER_INVALID",
                "OPENAI_REASONING_EFFORT must be none, minimal, low, medium, high, or xhigh.",
                status_code=503,
            )

    def __call__(
        self,
        *,
        segments: list[str],
        celebrity: str,
        ip_style: str,
        speech_rate: float,
        prompt_hint: str,
    ) -> PerformanceProposal:
        if not self.api_key:
            raise CompilerError(
                "MODEL_AUTH_REQUIRED",
                "Set OPENAI_API_KEY before semantic compilation; no paid MindSync task was created.",
                status_code=503,
            )
        try:
            from openai import OpenAI

            client = OpenAI(api_key=self.api_key, base_url=self.base_url)
            user_payload = json.dumps(
                {
                    "style": ip_style,
                    "hint": prompt_hint,
                    "segments": [
                        [index, text]
                        for index, text in enumerate(segments, start=1)
                    ],
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
            timeout = float(os.environ.get("OPENAI_TIMEOUT_SECONDS", "90"))
            if self.model.lower().startswith("gemini"):
                response = client.with_options(timeout=timeout).chat.completions.create(
                    model=self.model,
                    messages=[
                        {"role": "system", "content": SYSTEM_INSTRUCTIONS},
                        {"role": "user", "content": user_payload},
                    ],
                    response_format={"type": "json_object"},
                    temperature=0.2,
                )
                content = (response.choices[0].message.content or "").strip()
                if content.startswith("```"):
                    content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content)
                compact = _FastPerformanceProposal.model_validate_json(content)
                return _performance_proposal_from_compact(compact)
            response = client.with_options(timeout=float(os.environ.get("OPENAI_TIMEOUT_SECONDS", "90"))).responses.parse(
                model=self.model,
                reasoning={"effort": self.reasoning_effort},
                input=[
                    {"role": "system", "content": SYSTEM_INSTRUCTIONS},
                    {
                        "role": "user",
                        "content": user_payload,
                    },
                ],
                text_format=_FastPerformanceProposal,
            )
            parsed = getattr(response, "output_parsed", None)
            compact = (
                parsed
                if isinstance(parsed, _FastPerformanceProposal)
                else _FastPerformanceProposal.model_validate(parsed)
            )
            return _performance_proposal_from_compact(compact)
        except CompilerError:
            raise
        except Exception as exc:
            raise CompilerError("MODEL_CALL_FAILED", f"Semantic model call failed: {exc}", status_code=502) from exc


class CodexCompilerRunner:
    """Optional local Codex CLI runner selected with MINDSYNC_PROMPT_RUNNER=codex."""

    def __init__(self, *, executable: str | None = None, model: str | None = None) -> None:
        configured = executable or os.environ.get("CODEX_CLI")
        local_codex = Path("~/.local/bin/codex").expanduser()
        self.executable = configured or (str(local_codex) if local_codex.is_file() else "codex")
        self.model = model or os.environ.get("CODEX_MODEL")
        try:
            self.timeout_seconds = max(
                10, min(300, float(os.environ.get("MINDSYNC_PROMPT_TIMEOUT_SECONDS", "90")))
            )
        except ValueError as exc:
            raise CompilerError(
                "MODEL_RUNNER_INVALID",
                "MINDSYNC_PROMPT_TIMEOUT_SECONDS must be numeric.",
                status_code=503,
            ) from exc

    def __call__(
        self,
        *,
        segments: list[str],
        celebrity: str,
        ip_style: str,
        speech_rate: float,
        prompt_hint: str,
    ) -> PerformanceProposal:
        payload = json.dumps(
            {
                "celebrity": celebrity,
                "ip_style": ip_style,
                "speech_rate": speech_rate,
                "prompt_hint": prompt_hint,
                "segments": [
                    {"index": index, "text": text}
                    for index, text in enumerate(segments, start=1)
                ],
            },
            ensure_ascii=False,
        )
        with tempfile.TemporaryDirectory(prefix="mindsync-compiler-") as temporary:
            root = Path(temporary)
            schema_path = root / "schema.json"
            output_path = root / "output.json"
            schema_path.write_text(
                json.dumps(PerformanceProposal.model_json_schema(), ensure_ascii=False),
                encoding="utf-8",
            )
            command = [
                self.executable,
                "exec",
                "--sandbox",
                "read-only",
                "--ephemeral",
                "--skip-git-repo-check",
                "--cd",
                str(root),
                "--output-schema",
                str(schema_path),
                "--output-last-message",
                str(output_path),
            ]
            if self.model:
                command.extend(["--model", self.model])
            command.append("-")
            try:
                completed = subprocess.run(
                    command,
                    input=f"{SYSTEM_INSTRUCTIONS}\n\n输入：{payload}",
                    text=True,
                    capture_output=True,
                    timeout=self.timeout_seconds,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise CompilerError("MODEL_CALL_FAILED", f"Codex semantic runner failed: {exc}", status_code=502) from exc
            if completed.returncode != 0:
                detail = completed.stderr.strip()[-500:] or "unknown Codex CLI error"
                raise CompilerError("MODEL_CALL_FAILED", f"Codex semantic runner failed: {detail}", status_code=502)
            try:
                return PerformanceProposal.model_validate_json(output_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise CompilerError("MODEL_OUTPUT_INVALID", "Codex returned invalid semantic JSON.", status_code=502) from exc


def semantic_runner_from_environment() -> SemanticRunner:
    runner = os.environ.get("MINDSYNC_PROMPT_RUNNER", "openai").strip().lower()
    if runner == "openai":
        return OpenAICompilerRunner()
    if runner == "codex":
        return CodexCompilerRunner()
    raise CompilerError("MODEL_RUNNER_INVALID", "MINDSYNC_PROMPT_RUNNER must be openai or codex.", status_code=503)


def _is_token(value: str, token: str) -> bool:
    return value.strip() == token


def _suffix(value: str) -> str:
    return Path(value.split("?", 1)[0]).suffix.lower()


def _validate_asset_value(value: str, expected: str, suffixes: set[str]) -> None:
    if _is_token(value, expected):
        return
    if value.startswith("@"):
        raise CompilerError("REFERENCE_ASSET_MISMATCH", f"{expected} must be supplied; got {value}")
    if _suffix(value) not in suffixes:
        raise CompilerError("REFERENCE_ASSET_TYPE_INVALID", f"{expected} has an unsupported file type: {value}")


def validate_reference_config(mode: str | None, assets: ReferenceAssets | None) -> tuple[ReferenceMode, ReferenceAssets]:
    if mode not in MODE_VALUES:
        raise CompilerError("REFERENCE_MODE_REQUIRED", "reference_mode must be explicitly set to image, video, or none.")
    if assets is None:
        assets = ReferenceAssets()
    _validate_asset_value(assets.base_image, "@图片1", IMAGE_SUFFIXES)
    _validate_asset_value(assets.voice_audio, "@音频1", AUDIO_SUFFIXES)
    if mode == "image":
        if not assets.face_image:
            raise CompilerError("REFERENCE_ASSET_MISSING", "image mode requires face_image (@图片2).")
        _validate_asset_value(assets.face_image, "@图片2", IMAGE_SUFFIXES)
        if assets.motion_video is not None:
            raise CompilerError("REFERENCE_ASSET_MISMATCH", "image mode cannot include motion_video (@视频1).")
    elif mode == "video":
        if not assets.motion_video:
            raise CompilerError("REFERENCE_ASSET_MISSING", "video mode requires motion_video (@视频1).")
        _validate_asset_value(assets.motion_video, "@视频1", VIDEO_SUFFIXES)
        if assets.face_image is not None:
            raise CompilerError("REFERENCE_ASSET_MISMATCH", "video mode cannot include face_image (@图片2).")
    else:
        if assets.face_image is not None or assets.motion_video is not None:
            raise CompilerError("REFERENCE_ASSET_MISMATCH", "none mode cannot include face_image or motion_video.")
    return mode, assets


def _section_to_chinese(value: int) -> str:
    result = ""
    zero_pending = False
    for position, unit in enumerate(_SMALL_NUMBER_UNITS):
        digit = value % 10
        value //= 10
        if digit:
            if zero_pending and result:
                result = "零" + result
            result = _CHINESE_DIGITS[digit] + unit + result
            zero_pending = False
        elif result and value:
            zero_pending = True
    return result


def _integer_to_spoken_chinese(raw: str) -> str:
    digits = raw.replace(",", "")
    if not digits:
        return ""
    if len(digits) > 1 and digits.startswith("0"):
        return "".join(_CHINESE_DIGITS[int(digit)] for digit in digits)
    value = int(digits)
    if value == 0:
        return "零"
    if value >= 10_000 ** len(_LARGE_NUMBER_UNITS):
        return "".join(_CHINESE_DIGITS[int(digit)] for digit in digits)

    result = ""
    section_index = 0
    zero_between_sections = False
    while value:
        section = value % 10_000
        value //= 10_000
        if section:
            if zero_between_sections and result:
                result = "零" + result
            result = (
                _section_to_chinese(section)
                + _LARGE_NUMBER_UNITS[section_index]
                + result
            )
            zero_between_sections = section < 1_000 and value > 0
        elif result and value:
            zero_between_sections = True
        section_index += 1
    if result.startswith("一十"):
        result = result[1:]
    return result


def _number_pronunciation_units(raw: str, *, digit_by_digit: bool = False) -> int:
    normalized = raw.replace(",", "")
    if digit_by_digit:
        return sum(character.isdigit() for character in normalized)
    integer, separator, fraction = normalized.partition(".")
    units = len(_integer_to_spoken_chinese(integer))
    if separator:
        units += 1 + len(fraction)  # “点”加逐位读出的小数部分
    return units


def spoken_script_from_input(script: str) -> str:
    """Remove only explicit production labels/notes, never dialogue content."""

    cleaned = _PRODUCTION_PREFIX_PATTERN.sub("", script)
    cleaned = _PRODUCTION_NOTE_PATTERN.sub("", cleaned)
    cleaned = cleaned.strip()
    if not cleaned:
        raise CompilerError(
            "NO_SPOKEN_SCRIPT",
            "The selected input contains no spoken dialogue after production labels were removed.",
        )
    return cleaned


def effective_pronunciation_units(script: str) -> int:
    """Count spoken units; punctuation and whitespace do not consume speech time."""
    units = 0
    cursor = 0
    while cursor < len(script):
        percent_match = _PERCENT_PATTERN.match(script, cursor)
        if percent_match:
            comparator = percent_match.group("comparator") or ""
            # 百分之 = 3 units; > / ≥ is spoken as 超过 / 不低于, while
            # < / ≤ is spoken as 低于 / 不超过.
            comparator_units = {
                ">": 2,
                "≥": 3,
                ">=": 3,
                "<": 2,
                "≤": 3,
                "<=": 3,
            }.get(comparator, 0)
            units += comparator_units + 3 + _number_pronunciation_units(
                percent_match.group("number")
            )
            cursor = percent_match.end()
            continue
        number_match = _NUMBER_PATTERN.match(script, cursor)
        if number_match:
            raw_number = number_match.group("number")
            unit = (number_match.group("unit") or "").lower()
            next_character = script[number_match.end() : number_match.end() + 1]
            units += _number_pronunciation_units(
                raw_number,
                digit_by_digit=next_character == "年",
            )
            units += _MEASUREMENT_PRONUNCIATION_UNITS.get(unit, 0)
            cursor = number_match.end()
            continue
        character = script[cursor]
        if "\u4e00" <= character <= "\u9fff" or character.isalpha():
            units += 1
        cursor += 1
    return units


def estimated_speech_seconds(
    script: str, speech_rate: float, *, extra_timing_seconds: float = 0.0
) -> float:
    return effective_pronunciation_units(script) / speech_rate + extra_timing_seconds


def _eligible_talking_head_durations(model: str) -> tuple[int, ...]:
    try:
        allowed = mindsync_cli.video_durations_for_model(model)
    except mindsync_cli.CliError as exc:
        raise CompilerError("MODEL_OPTION_INVALID", str(exc)) from exc
    eligible = tuple(
        value
        for value in allowed
        if MIN_CLIP_SECONDS <= value <= MAX_CLIP_SECONDS
    )
    if not eligible:
        raise CompilerError(
            "MODEL_OPTION_INVALID",
            f"{model} has no supported duration between 5 and 15 seconds.",
        )
    return eligible


def choose_duration(
    script: str,
    model: str,
    requested: int | None,
    speech_rate: float = DEFAULT_SPEECH_RATE,
    *,
    extra_timing_seconds: float = 0.0,
) -> int:
    allowed = _eligible_talking_head_durations(model)
    if requested is not None:
        if requested not in allowed:
            raise CompilerError(
                "DURATION_UNSUPPORTED",
                f"duration_seconds is not supported by {model}; allowed values: {', '.join(map(str, allowed))}",
            )
        return requested
    pronunciation_units = effective_pronunciation_units(script)
    if pronunciation_units == 0:
        raise CompilerError("NO_SPOKEN_SCRIPT", "The segment contains no effective pronunciation units.")
    estimate = pronunciation_units / speech_rate + extra_timing_seconds
    candidates = [value for value in allowed if value + 1e-9 >= estimate]
    if not candidates:
        raise CompilerError(
            "SEGMENT_TOO_LONG",
            f"The segment needs {estimate:.2f}s, exceeding the 15-second talking-head limit.",
        )
    return candidates[0]


_STRONG_BOUNDARIES = "。！？!?；;"
_SOFT_BOUNDARIES = "，,：:\n"


def _natural_script_spans(script: str) -> list[str]:
    """Split after visible sentence/clause boundaries while preserving every byte."""
    spans: list[str] = []
    start = 0
    cursor = 0
    boundaries = _STRONG_BOUNDARIES + _SOFT_BOUNDARIES
    while cursor < len(script):
        if script[cursor] not in boundaries:
            cursor += 1
            continue
        cursor += 1
        while cursor < len(script) and script[cursor] in boundaries:
            cursor += 1
        spans.append(script[start:cursor])
        start = cursor
    if start < len(script):
        spans.append(script[start:])
    return [span for span in spans if span]


def _safe_character_boundary(text: str, position: int) -> bool:
    if position <= 0 or position >= len(text):
        return True
    left = text[position - 1]
    right = text[position]
    # Never split a brand/model/number token such as B10, 32G, 450g or WiFi.
    return not (left.isascii() and right.isascii() and left.isalnum() and right.isalnum())


def _prefix_near_units(text: str, target_units: float, max_units: float) -> int:
    low, high = 1, len(text) - 1
    best = 1
    while low <= high:
        middle = (low + high) // 2
        units = effective_pronunciation_units(text[:middle])
        if units <= max_units:
            best = middle
            if units < target_units:
                low = middle + 1
            else:
                high = middle - 1
        else:
            high = middle - 1
    candidates = [
        position
        for position in range(max(1, best - 12), min(len(text), best + 13))
        if _safe_character_boundary(text, position)
        and effective_pronunciation_units(text[:position]) <= max_units
    ]
    if not candidates:
        return best
    return min(
        candidates,
        key=lambda position: (
            abs(effective_pronunciation_units(text[:position]) - target_units),
            0 if text[position - 1] in _STRONG_BOUNDARIES else 1,
            0 if text[position - 1] in _SOFT_BOUNDARIES else 1,
            -position,
        ),
    )


def _split_oversized_span(span: str, max_units: float) -> list[str]:
    parts: list[str] = []
    remaining = span
    while effective_pronunciation_units(remaining) > max_units:
        total = effective_pronunciation_units(remaining)
        part_count = max(2, math.ceil(total / max_units))
        position = _prefix_near_units(remaining, total / part_count, max_units)
        if position <= 0 or position >= len(remaining):
            raise CompilerError(
                "DETERMINISTIC_SEGMENTATION_FAILED",
                "A long clause could not be split without breaking a model or number token.",
            )
        parts.append(remaining[:position])
        remaining = remaining[position:]
    if remaining:
        parts.append(remaining)
    return parts


def _boundary_cost(text: str) -> int:
    # Preserve an explicit line break as a candidate meaning boundary.  Using
    # rstrip() here erased newlines and could make the optimiser prefer a later
    # dangling comma, e.g. split "支持夜彩模式，|画面是彩色的".
    ending = text.rstrip(" \t\r")[-1:]
    if ending in _STRONG_BOUNDARIES:
        return 0
    if ending == "\n":
        return 0
    if ending in _SOFT_BOUNDARIES:
        return 2
    return 8


def deterministic_segment_texts(
    script: str,
    *,
    model: str,
    speech_rate: float,
    requested_duration: int | None = None,
    pronunciation_replacements: dict[str, str] | None = None,
) -> list[str]:
    """Choose the fewest legal contiguous segments without consulting a model."""
    replacements = pronunciation_replacements or {}
    allowed = _eligible_talking_head_durations(model)
    maximum_seconds = requested_duration or max(allowed)
    maximum_units = maximum_seconds * speech_rate
    full_spoken = apply_pronunciation_replacements(script, replacements)
    full_estimate = estimated_speech_seconds(full_spoken, speech_rate)
    try:
        full_duration = choose_duration(
            full_spoken, model, requested_duration, speech_rate
        )
    except CompilerError as exc:
        if exc.code != "SEGMENT_TOO_LONG":
            raise
    else:
        if full_duration - full_estimate > 1.0 + 1e-9:
            raise CompilerError(
                "SEGMENT_BUFFER_EXCEEDED",
                f"The script leaves {full_duration - full_estimate:.2f}s of buffer; add spoken content or adjust duration.",
            )
    spans: list[str] = []
    for span in _natural_script_spans(script):
        spoken = apply_pronunciation_replacements(span, replacements)
        if effective_pronunciation_units(spoken) > maximum_units:
            spans.extend(_split_oversized_span(span, maximum_units))
        else:
            spans.append(span)
    if not spans:
        raise CompilerError("NO_SPOKEN_SCRIPT", "The script contains no deterministic segments.")

    count = len(spans)
    best: list[tuple[int, float, int] | None] = [None] * (count + 1)
    previous = [-1] * (count + 1)
    best[0] = (0, 0.0, 0)
    target_seconds = (
        float(requested_duration)
        if requested_duration is not None
        else min(TARGET_CLIP_SECONDS_MAX, float(maximum_seconds))
    )
    for start in range(count):
        if best[start] is None:
            continue
        combined = ""
        for end in range(start + 1, count + 1):
            combined += spans[end - 1]
            spoken = apply_pronunciation_replacements(combined, replacements)
            estimate = estimated_speech_seconds(spoken, speech_rate)
            if estimate > maximum_seconds + 1e-9:
                break
            try:
                duration = choose_duration(
                    spoken,
                    model,
                    requested_duration,
                    speech_rate,
                )
            except CompilerError:
                continue
            buffer_seconds = duration - estimate
            if buffer_seconds < -1e-9 or buffer_seconds > 1.0 + 1e-9:
                continue
            candidate = (
                best[start][0] + 1,
                best[start][1]
                + _boundary_cost(combined)
                + abs(estimate - target_seconds),
                start,
            )
            current = best[end]
            if current is None or candidate[:2] < current[:2]:
                best[end] = candidate
                previous[end] = start
    if best[count] is None:
        raise CompilerError(
            "DETERMINISTIC_SEGMENTATION_FAILED",
            "The local segmenter could not satisfy complete-boundary, 5–15 second, and one-second-buffer constraints.",
        )
    result: list[str] = []
    end = count
    while end > 0:
        start = previous[end]
        if start < 0:
            raise CompilerError(
                "DETERMINISTIC_SEGMENTATION_FAILED",
                "The local segment plan could not be reconstructed.",
            )
        result.append("".join(spans[start:end]))
        end = start
    result.reverse()
    if "".join(result) != script:
        raise CompilerError(
            "SOURCE_TEXT_CHANGED",
            "The deterministic segmenter did not reconstruct the source exactly.",
        )
    return result


def _conditional_constraints(segment: SemanticSegment) -> list[str]:
    text = segment.text
    flags = set(segment.risk_flags)
    constraints: list[str] = []
    if re.search(r"点击下方链接|下载|搜索|点击头像", text) or "引导性台词" in flags:
        constraints.append("不向下、画面角落或镜头指，不模拟点击或操作手机。")
    if re.search(r"抢|薅|赶紧冲|带走|抄作业", text) or "促销行动" in flags:
        constraints.append("促销行动只用语气增强，不招手、不指向镜头、不做引导性动作。")
    quantities = re.findall(
        r"(?:\d+(?:\.\d+)?|[一二三四五六七八九十百千万两]+)"
        r"(?:个|件|罐|盒|克|斤|毫升|片|杯|套|份|元)",
        text,
    )
    if len(quantities) >= 2 or "密集数量" in flags:
        constraints.append("不比出具体手指数目。")
    if re.search(r"冲泡|饮用|佩戴|安装|拆装|拆开|展示|使用", text) or "产品操作" in flags:
        constraints.append("若@图片1中没有对应产品或道具，不模拟操作，不生成产品、包装或道具。")
    if "地点清单" in flags:
        constraints.append("地点只进行口播，不切换背景，不生成对应地点画面。")
    return constraints


def _local_risk_flags(text: str) -> list[str]:
    """Derive prompt constraints locally so the model only handles performance."""

    flags: list[str] = []
    if re.search(r"点击下方链接|下载|搜索|点击头像", text):
        flags.append("引导性台词")
    if re.search(r"抢|薅|赶紧冲|带走|抄作业", text):
        flags.append("促销行动")
    quantities = re.findall(
        r"(?:\d+(?:\.\d+)?|[一二三四五六七八九十百千万两]+)"
        r"(?:个|件|罐|盒|克|斤|毫升|片|杯|套|份|元)",
        text,
    )
    if len(quantities) >= 2:
        flags.append("密集数量")
    if re.search(r"冲泡|饮用|佩戴|安装|拆装|拆开|展示|使用", text):
        flags.append("产品操作")
    location_mentions = re.findall(
        r"[\u4e00-\u9fff]{1,8}(?:省|市|区|县|州|旗|镇|乡)", text
    )
    if len(location_mentions) >= 3:
        flags.append("地点清单")
    return flags


def _local_performance_proposal(segments: list[str]) -> PerformanceProposal:
    """Return an immediate, safe performance plan while remote refinement runs."""

    annotations: list[PerformanceAnnotation] = []
    for index, text in enumerate(segments, start=1):
        if re.search(r"抢|赶紧|快来|现在来|别错过|机会", text):
            tone = "热情有交流感，关键词加重，结尾有力收束"
            state = "积极口播，节奏逐步增强，行动词只用语气强调"
        elif re.search(r"[？?]|为什么|怎么|是不是|还在等", text):
            tone = "热情自然，提问处轻微上扬，回答清楚有力"
            state = "像面对面交流，问答语气有自然反差"
        elif re.search(r"(?:重要|重点|记住|就是|高达|免费|不花)", text):
            tone = "热情自然，重点词清晰加重"
            state = "积极说明卖点，节奏随重点自然增强"
        else:
            tone = "热情自然、有交流感，重点词清晰"
            state = "积极自然口播，节奏流畅"
        action_sets = (
            ["轻微点头", "自然摊手", "身体小幅前倾"],
            ["开放手掌", "小幅说明", "轻微点头"],
            ["轻微摆手", "自然摊手", "轻微点头"],
        )
        annotations.append(
            PerformanceAnnotation(
                index=index,
                tone=tone,
                performance_state=state,
                actions=action_sets[(index - 1) % len(action_sets)],
            )
        )
    return PerformanceProposal(annotations=annotations)


def _cut_reason(text: str, *, final: bool) -> str:
    if final:
        return "原文结束，完整收束。"
    ending = text.rstrip(" \t\r")[-1:]
    if ending == "\n":
        return "原文换行后的完整意群。"
    if ending in "。？！?!":
        return "句号、问号或感叹号后的完整意群。"
    if ending in "，,；;：:":
        return "表达完整的逗号或分号意群。"
    return "完整的转折、因果、问答或独立卖点边界。"


def render_prompt(
    segment: SemanticSegment,
    *,
    mode: ReferenceMode,
    assets: ReferenceAssets,
    ip_style: str,
    prompt_hint: str = "",
    spoken_text: str | None = None,
) -> str:
    if mode == "image":
        reference = "@图片2是@图片1人物五官和自然表情的静态参考。"
    elif mode == "video":
        reference = "@视频1是@图片1人物五官、头部动态和自然表情的动态参考。"
    else:
        reference = ""
    actions = "；".join(segment.actions)
    lines = [
        (
            "无字幕，无屏幕文字，无背景音乐，固定镜头。最高优先级：全程保持@图片1原始构图不变，"
            "人物在画面中的占比、头顶位置、身体和背景可见范围均不变；禁止特写、裁切放大、"
            "重新构图、推近、拉远、切镜、跳镜或突然变焦。"
        ),
        (
            "保持@图片1背景、场景、服装和人物空间位置不变；只能出现@图片1已有的人物、物品和背景，"
            "禁止添加新元素。"
        ),
    ]
    if reference:
        lines.append(reference)
    lines.extend(
        [
            (
                "仅由@图片1人物完成全部口播，不出现第二人物、第二人声或画外音。"
                "口播参考@音频1的声音、音色、语速、停顿、重音和情绪，口型逐字同步。"
            ),
            (
                "人物第一帧立即开口，动作与口播同时发生；每1～3秒自然眨眼，眼球自然微动，"
                "双手跟随口播自然运动。"
            ),
            (
                f"整体口播状态：{ip_style}；本段状态：{segment.performance_state}；"
                f"语气：{segment.tone}；安排动作：{actions}；其余时间正常口播。"
            ),
        ]
    )
    lines.extend(_conditional_constraints(segment))
    lines.extend(
        [
            f"@图片1人物面向镜头口播：“{spoken_text if spoken_text is not None else segment.text}”",
            "台词结束后自然闭嘴，轻微呼吸、眨眼、放松；不增加口播、动作或其他人声。",
        ]
    )
    prompt = "\n".join(lines)
    if any(phrase in prompt for phrase in _FORBIDDEN_DEPENDENCY_PHRASES):
        raise CompilerError(
            "PROMPT_DEPENDS_ON_PREVIOUS_SEGMENT",
            "Every segment must be self-contained and cannot depend on a previous result.",
        )
    return prompt


def apply_pronunciation_replacements(text: str, replacements: dict[str, str]) -> str:
    """Apply approved read-aloud spellings once without cascading replacements."""
    if not replacements:
        return text
    pattern = re.compile("|".join(re.escape(value) for value in sorted(replacements, key=len, reverse=True)))
    return pattern.sub(lambda match: replacements[match.group(0)], text)


def _compact_semantic_labels(values: list[str], *, limit: int, max_length: int) -> str:
    """Keep merged annotations bounded while preserving their first signals."""
    unique: list[str] = []
    for value in values:
        cleaned = value.strip()
        if cleaned and cleaned not in unique:
            unique.append(cleaned)
        if len(unique) >= limit:
            break
    result = "、".join(unique) or "自然口播"
    return result[:max_length]


def _merge_semantic_group(group: list[SemanticSegment]) -> SemanticSegment:
    if len(group) == 1:
        return group[0]
    actions: list[str] = []
    risks: list[str] = []
    for segment in group:
        for action in segment.actions:
            if action not in actions:
                actions.append(action)
        for risk in segment.risk_flags:
            if risk not in risks:
                risks.append(risk)
    return SemanticSegment(
        text="".join(segment.text for segment in group),
        tone=_compact_semantic_labels([segment.tone for segment in group], limit=2, max_length=200),
        performance_state=_compact_semantic_labels(
            [segment.performance_state for segment in group], limit=2, max_length=500
        ),
        actions=actions[:4],
        risk_flags=risks[:20],
        extra_timing_seconds=sum(segment.extra_timing_seconds for segment in group),
    )


def _restore_whitespace_only_source(
    proposal: CompilationProposal, source: str
) -> CompilationProposal:
    """Restore exact source slices when the model changed whitespace only."""
    joined = "".join(segment.text for segment in proposal.segments)
    if joined == source:
        return proposal
    compact = lambda value: "".join(character for character in value if not character.isspace())
    if compact(joined) != compact(source):
        raise CompilerError(
            "SOURCE_TEXT_CHANGED",
            "Semantic segments do not concatenate to the original script; generation stopped.",
        )

    restored: list[SemanticSegment] = []
    cursor = 0
    for index, segment in enumerate(proposal.segments):
        needed = sum(not character.isspace() for character in segment.text)
        if needed == 0:
            raise CompilerError(
                "SOURCE_TEXT_CHANGED",
                "Semantic output contains an empty text segment; generation stopped.",
            )
        start = cursor
        consumed = 0
        while cursor < len(source) and consumed < needed:
            if not source[cursor].isspace():
                consumed += 1
            cursor += 1
        if consumed != needed:
            raise CompilerError(
                "SOURCE_TEXT_CHANGED",
                "Semantic segments cannot be aligned to the original script; generation stopped.",
            )
        if index == len(proposal.segments) - 1:
            cursor = len(source)
        else:
            while cursor < len(source) and source[cursor].isspace():
                cursor += 1
        restored.append(segment.model_copy(update={"text": source[start:cursor]}))
    if cursor != len(source) or "".join(segment.text for segment in restored) != source:
        raise CompilerError(
            "SOURCE_TEXT_CHANGED",
            "Semantic segments cannot be aligned to the original script; generation stopped.",
        )
    return CompilationProposal(segments=restored)


def _rebalance_segments(
    proposal: CompilationProposal,
    model: str,
    speech_rate: float,
    maximum_seconds: int | None = None,
) -> CompilationProposal:
    """Merge over-segmented model output to the fewest legal-duration clips.

    The model still chooses semantic boundaries.  This pass only joins adjacent
    boundaries, so source text remains exact and no new words are invented.
    """
    segments = proposal.segments
    if len(segments) < 2:
        return proposal
    try:
        allowed_durations = _eligible_talking_head_durations(model)
    except CompilerError:
        raise
    units = [
        effective_pronunciation_units(segment.text)
        + segment.extra_timing_seconds * speech_rate
        for segment in segments
    ]
    total_units = sum(units)
    max_seconds = min(
        MAX_CLIP_SECONDS,
        max(allowed_durations),
        maximum_seconds or MAX_CLIP_SECONDS,
    )
    max_units = max_seconds * speech_rate
    target_count = max(1, math.ceil(total_units / max_units))
    if target_count >= len(segments):
        return proposal

    # Find contiguous groups closest to an even speech load while keeping each
    # group within the model's maximum duration whenever possible.
    prefix = [0]
    for value in units:
        prefix.append(prefix[-1] + value)
    target_units = total_units / target_count
    infinity = float("inf")
    costs = [[infinity] * (len(segments) + 1) for _ in range(target_count + 1)]
    previous = [[-1] * (len(segments) + 1) for _ in range(target_count + 1)]
    costs[0][0] = 0.0
    for group_count in range(1, target_count + 1):
        for end in range(group_count, len(segments) + 1):
            for start in range(group_count - 1, end):
                if costs[group_count - 1][start] == infinity:
                    continue
                group_units = prefix[end] - prefix[start]
                if group_units > max_units and end - start > 1:
                    continue
                cost = costs[group_count - 1][start] + (group_units - target_units) ** 2
                if cost < costs[group_count][end]:
                    costs[group_count][end] = cost
                    previous[group_count][end] = start

    if costs[target_count][len(segments)] == infinity:
        # A single model segment can itself be longer than the model limit.  In
        # that rare case retain the semantic output rather than inventing a cut.
        return proposal
    boundaries: list[tuple[int, int]] = []
    end = len(segments)
    for group_count in range(target_count, 0, -1):
        start = previous[group_count][end]
        if start < 0:
            return proposal
        boundaries.append((start, end))
        end = start
    boundaries.reverse()
    merged = [_merge_semantic_group(segments[start:end]) for start, end in boundaries]
    return CompilationProposal(segments=merged)


class PromptCompiler:
    def __init__(
        self,
        state_root: Path,
        runner: SemanticRunner | None = None,
        allowed_roots: tuple[Path, ...] = (),
    ) -> None:
        self.state_root = state_root.expanduser().resolve()
        self.compilation_root = self.state_root / "compilations"
        self.semantic_cache_root = self.state_root / "semantic-cache"
        self.compilation_root.mkdir(parents=True, exist_ok=True)
        self.semantic_cache_root.mkdir(parents=True, exist_ok=True)
        self.runner = runner or semantic_runner_from_environment()
        self.allowed_roots = tuple(root.expanduser().resolve() for root in allowed_roots)

    def _semantic_cache_key(
        self, request: ScriptCompileRequest, segments: list[str]
    ) -> str:
        runner_signature = {
            "type": type(self.runner).__name__,
            "model": getattr(self.runner, "model", None),
            "base_url": getattr(self.runner, "base_url", None),
            "reasoning_effort": getattr(self.runner, "reasoning_effort", None),
        }
        payload = {
            "instructions": SYSTEM_INSTRUCTIONS,
            "segments": segments,
            "celebrity": request.celebrity,
            "ip_style": request.ip_style,
            "speech_rate": request.speech_rate,
            "prompt_hint": request.prompt_hint,
            "runner": runner_signature,
        }
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    @staticmethod
    def _validate_semantic_indices(
        proposal: PerformanceProposal, segment_count: int
    ) -> None:
        expected_indices = list(range(1, segment_count + 1))
        actual_indices = [annotation.index for annotation in proposal.annotations]
        if actual_indices != expected_indices:
            raise CompilerError(
                "MODEL_OUTPUT_INVALID",
                "The semantic model must return exactly one ordered annotation for each local segment.",
                status_code=502,
            )

    @staticmethod
    def _write_semantic_cache(target: Path, proposal: PerformanceProposal) -> None:
        temporary = target.with_name(f"{target.name}.{uuid4().hex}.part")
        try:
            temporary.write_text(proposal.model_dump_json(), encoding="utf-8")
            temporary.replace(target)
            target.with_suffix(".error.json").unlink(missing_ok=True)
        finally:
            temporary.unlink(missing_ok=True)

    def _schedule_semantic_refinement(
        self,
        *,
        key: str,
        target: Path,
        request: ScriptCompileRequest,
        segments: list[str],
    ) -> None:
        with _SEMANTIC_IN_FLIGHT_LOCK:
            if key in _SEMANTIC_IN_FLIGHT:
                return
            _SEMANTIC_IN_FLIGHT.add(key)

        def refine() -> None:
            try:
                proposal = self.runner(
                    segments=segments,
                    celebrity=request.celebrity,
                    ip_style=request.ip_style,
                    speech_rate=request.speech_rate,
                    prompt_hint=request.prompt_hint,
                )
                if not isinstance(proposal, PerformanceProposal):
                    proposal = PerformanceProposal.model_validate(proposal)
                self._validate_semantic_indices(proposal, len(segments))
                self._write_semantic_cache(target, proposal)
            except Exception as exc:
                # The deterministic result remains usable; a later request may retry.
                error_target = target.with_suffix(".error.json")
                try:
                    error_target.write_text(
                        json.dumps(
                            {
                                "type": type(exc).__name__,
                                "message": str(exc)[:1_000],
                                "created_at": time.time(),
                            },
                            ensure_ascii=False,
                        ),
                        encoding="utf-8",
                    )
                except OSError:
                    pass
            finally:
                with _SEMANTIC_IN_FLIGHT_LOCK:
                    _SEMANTIC_IN_FLIGHT.discard(key)

        _SEMANTIC_EXECUTOR.submit(refine)

    def _semantic_proposal(
        self, request: ScriptCompileRequest, segments: list[str]
    ) -> tuple[PerformanceProposal, str]:
        key = self._semantic_cache_key(request, segments)
        target = self.semantic_cache_root / f"{key}.json"
        try:
            return (
                PerformanceProposal.model_validate_json(target.read_text(encoding="utf-8")),
                "cache",
            )
        except (OSError, ValueError):
            pass
        background_enabled = os.environ.get(
            "MINDSYNC_PROMPT_BACKGROUND_SEMANTICS", "0"
        ).strip().lower() in {"1", "true", "yes", "on"}
        if background_enabled and isinstance(self.runner, OpenAICompilerRunner):
            self._schedule_semantic_refinement(
                key=key,
                target=target,
                request=request,
                segments=segments,
            )
            return _local_performance_proposal(segments), "background"
        proposal = self.runner(
            segments=segments,
            celebrity=request.celebrity,
            ip_style=request.ip_style,
            speech_rate=request.speech_rate,
            prompt_hint=request.prompt_hint,
        )
        if not isinstance(proposal, PerformanceProposal):
            proposal = PerformanceProposal.model_validate(proposal)
        self._validate_semantic_indices(proposal, len(segments))
        self._write_semantic_cache(target, proposal)
        return proposal, "synchronous"

    @staticmethod
    def _resolve_mode_and_assets(request: ScriptCompileRequest) -> tuple[ReferenceMode, ReferenceAssets]:
        profile = request.celebrity_default
        mode = request.reference_mode or (profile.reference_mode if profile else None)
        assets = request.reference_assets or (profile.reference_assets if profile else None)
        return validate_reference_config(mode, assets)

    def compile(self, request: ScriptCompileRequest) -> CompiledScript:
        total_started = time.perf_counter()
        mode, assets = self._resolve_mode_and_assets(request)
        if self.allowed_roots:
            for label, value, suffixes in (
                ("base_image", assets.base_image, IMAGE_SUFFIXES),
                ("face_image", assets.face_image, IMAGE_SUFFIXES),
                ("motion_video", assets.motion_video, VIDEO_SUFFIXES),
                ("voice_audio", assets.voice_audio, AUDIO_SUFFIXES),
            ):
                if value is None or value.startswith("@"):
                    continue
                candidate = Path(value).expanduser()
                try:
                    resolved = candidate.resolve(strict=True)
                except FileNotFoundError as exc:
                    raise CompilerError("REFERENCE_ASSET_MISSING", f"{label} does not exist: {value}") from exc
                if not resolved.is_file() or resolved.suffix.lower() not in suffixes:
                    raise CompilerError("REFERENCE_ASSET_TYPE_INVALID", f"{label} is not an allowed media file: {value}")
                if not any(
                    root == resolved or root in resolved.parents for root in self.allowed_roots
                ):
                    raise CompilerError(
                        "REFERENCE_ASSET_PATH_NOT_ALLOWED",
                        f"{label} must be inside an allowed local asset root.",
                    )
        spoken_script = spoken_script_from_input(request.script)
        missing_replacements = [
            source for source in request.pronunciation_replacements if source not in spoken_script
        ]
        if missing_replacements:
            raise CompilerError(
                "PRONUNCIATION_SOURCE_NOT_FOUND",
                "Pronunciation replacement source was not found in the spoken script: "
                + "、".join(missing_replacements),
            )
        segmentation_started = time.perf_counter()
        local_segments = deterministic_segment_texts(
            spoken_script,
            model=request.model,
            speech_rate=request.speech_rate,
            requested_duration=request.duration_seconds,
            pronunciation_replacements=request.pronunciation_replacements,
        )
        segmentation_ms = (time.perf_counter() - segmentation_started) * 1_000
        spoken_request = request.model_copy(update={"script": spoken_script})
        semantic_started = time.perf_counter()
        semantic, semantic_source = self._semantic_proposal(
            spoken_request, local_segments
        )
        semantic_ms = (time.perf_counter() - semantic_started) * 1_000
        render_started = time.perf_counter()
        proposal = CompilationProposal(
            segments=[
                SemanticSegment(
                    text=text,
                    tone=annotation.tone,
                    performance_state=annotation.performance_state,
                    actions=annotation.actions,
                    risk_flags=list(
                        dict.fromkeys(
                            [*annotation.risk_flags, *_local_risk_flags(text)]
                        )
                    ),
                    extra_timing_seconds=annotation.extra_timing_seconds,
                )
                for text, annotation in zip(
                    local_segments, semantic.annotations, strict=True
                )
            ]
        )
        compiled_segments: list[CompiledSegment] = []
        for index, segment in enumerate(proposal.segments, start=1):
            spoken_text = apply_pronunciation_replacements(
                segment.text, request.pronunciation_replacements
            )
            units = effective_pronunciation_units(spoken_text)
            estimate = estimated_speech_seconds(
                spoken_text,
                request.speech_rate,
                extra_timing_seconds=segment.extra_timing_seconds,
            )
            duration = choose_duration(
                spoken_text,
                request.model,
                request.duration_seconds,
                request.speech_rate,
                extra_timing_seconds=segment.extra_timing_seconds,
            )
            buffer_seconds = duration - estimate
            if buffer_seconds < -1e-9:
                raise CompilerError(
                    "SEGMENT_TOO_LONG",
                    f"Segment {index} needs {estimate:.2f}s but only {duration}s was selected.",
                )
            if buffer_seconds > 1.0 + 1e-9:
                raise CompilerError(
                    "SEGMENT_BUFFER_EXCEEDED",
                    f"Segment {index} leaves {buffer_seconds:.2f}s of buffer; adjust semantic cut points.",
                )
            prompt = render_prompt(
                segment,
                mode=mode,
                assets=assets,
                ip_style=request.ip_style,
                prompt_hint=request.prompt_hint,
                spoken_text=spoken_text,
            )
            if "@图片1" not in prompt or "@音频1" not in prompt:
                raise CompilerError("REFERENCE_RENDER_FAILED", "Every compiled prompt must include @图片1 and @音频1.")
            if mode == "image" and "@视频1" in prompt:
                raise CompilerError("REFERENCE_MODE_CONFLICT", "image mode prompt contains @视频1.")
            if mode in {"video", "none"} and "@图片2" in prompt:
                raise CompilerError("REFERENCE_MODE_CONFLICT", f"{mode} mode prompt contains @图片2.")
            compiled_segments.append(
                CompiledSegment(
                    index=index,
                    source_text=segment.text,
                    spoken_text=spoken_text,
                    prompt=prompt,
                    duration_seconds=duration,
                    reference_mode=mode,
                    pronunciation_units=units,
                    estimated_speech_seconds=round(estimate, 3),
                    buffer_seconds=round(buffer_seconds, 3),
                    risk_flags=list(segment.risk_flags),
                    cut_reason=_cut_reason(
                        segment.text, final=index == len(proposal.segments)
                    ),
                )
            )
        joined = "".join(segment.source_text for segment in compiled_segments)
        exact_match = joined == spoken_script
        if not exact_match:
            raise CompilerError(
                "SOURCE_TEXT_CHANGED",
                "Compiled segments do not reconstruct the spoken source exactly.",
            )
        full_spoken_text = apply_pronunciation_replacements(
            spoken_script, request.pronunciation_replacements
        )
        total_units = effective_pronunciation_units(full_spoken_text)
        total_extra_seconds = sum(
            segment.extra_timing_seconds for segment in proposal.segments
        )
        total_estimate = total_units / request.speech_rate + total_extra_seconds
        verification = SourceVerification(
            source_characters=len(spoken_script),
            joined_characters=len(joined),
            added_content=False,
            omitted_content=False,
            modified_text=False,
            modified_punctuation=False,
            reordered=False,
            exact_match=True,
        )
        render_validation_ms = (time.perf_counter() - render_started) * 1_000
        total_ms = (time.perf_counter() - total_started) * 1_000
        result = CompiledScript(
            id=uuid4().hex[:24],
            celebrity=request.celebrity,
            reference_mode=mode,
            reference_assets=assets,
            model=request.model,
            input_script=request.script,
            source_script=spoken_script,
            pronunciation_replacements=request.pronunciation_replacements,
            original_visible_characters=sum(
                not character.isspace() for character in spoken_script
            ),
            pronunciation_units=total_units,
            speech_rate=request.speech_rate,
            estimated_total_speech_seconds=round(total_estimate, 3),
            theoretical_minimum_generations=max(
                1, math.ceil(total_estimate / MAX_CLIP_SECONDS)
            ),
            actual_generations=len(compiled_segments),
            original_generation_total_seconds=sum(
                segment.duration_seconds for segment in compiled_segments
            ),
            source_verification=verification,
            segments=compiled_segments,
            timings_ms={
                "local_segmentation": round(segmentation_ms, 3),
                "semantic_model": round(semantic_ms, 3),
                "semantic_cache_hit": 1.0 if semantic_source == "cache" else 0.0,
                "semantic_background_pending": 1.0
                if semantic_source == "background"
                else 0.0,
                "render_and_validation": round(render_validation_ms, 3),
                "total": round(total_ms, 3),
            },
        )
        target = self.compilation_root / f"{result.id}.json"
        target.write_text(result.model_dump_json(indent=2), encoding="utf-8")
        return result

    def load(self, compilation_id: str) -> dict[str, Any]:
        if not re.fullmatch(r"[0-9a-f]{24}", compilation_id):
            raise CompilerError("COMPILATION_NOT_FOUND", "compilation not found", status_code=404)
        path = self.compilation_root / f"{compilation_id}.json"
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise CompilerError("COMPILATION_NOT_FOUND", "compilation not found", status_code=404) from exc
