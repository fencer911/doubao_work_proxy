"""音频生成请求的对外字段：对齐火山音频生成文档的 text_prompt/references/audio_config。"""
from __future__ import annotations

from typing import Any

from .constants import AUDIO_TEXT_PROMPT_MAX_CHARS
from .errors import DoubaoError

# Seed Audio 技能实际交付 wav；其他格式需要转码，当前直接拒绝而不是静默改档。
_AUDIO_OUTPUT_FORMATS = {"wav"}
_AUDIO_RATE_FIELDS = (
    ("speech_rate", "语速"),
    ("loudness_rate", "音量"),
    ("pitch_rate", "音高"),
)


def extract_audio_text_prompt(body: dict[str, Any]) -> str:
    """text_prompt 为主字段，保留 prompt/input 兼容别名。"""
    for key in ("text_prompt", "prompt", "input"):
        value = body.pop(key, None)
        if value is None:
            continue
        if not isinstance(value, str) or not value.strip():
            raise DoubaoError(f"{key} must be a non-empty string")
        prompt = value.strip()
        if len(prompt) > AUDIO_TEXT_PROMPT_MAX_CHARS:
            raise DoubaoError(
                f"text_prompt must be at most {AUDIO_TEXT_PROMPT_MAX_CHARS} characters"
            )
        return prompt
    raise DoubaoError("text_prompt is required")


def normalize_audio_config(config: Any) -> list[str]:
    """校验 audio_config，并把技能能理解的语速/音量/音高转成提示词。"""
    if config is None:
        return []
    if not isinstance(config, dict):
        raise DoubaoError("audio_config must be an object")
    output_format = config.get("format")
    if output_format not in (None, ""):
        normalized = str(output_format).strip().lower()
        if normalized not in _AUDIO_OUTPUT_FORMATS:
            raise DoubaoError(
                "audio_config.format supports wav only; "
                f"{normalized} requires audio transcoding"
            )
    sample_rate = config.get("sample_rate")
    hints: list[str] = []
    if sample_rate not in (None, ""):
        if (
            isinstance(sample_rate, bool)
            or not isinstance(sample_rate, int)
            or sample_rate <= 0
        ):
            raise DoubaoError("audio_config.sample_rate must be a positive integer")
        hints.append(f"采样率：{sample_rate}Hz")
    for key, label in _AUDIO_RATE_FIELDS:
        value = config.get(key)
        if value in (None, ""):
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise DoubaoError(f"audio_config.{key} must be a number")
        hints.append(f"{label}：{value}")
    if config.get("enable_subtitle") not in (None, False):
        raise DoubaoError(
            "audio_config.enable_subtitle is not supported by the Seed Audio "
            "skill route"
        )
    return hints


def compose_audio_prompt(
    text_prompt: str, reference_notes: list[str], config_hints: list[str]
) -> str:
    guidance = [*reference_notes, *config_hints]
    if not guidance:
        return text_prompt
    return text_prompt + "\n\n" + "\n".join(guidance)
