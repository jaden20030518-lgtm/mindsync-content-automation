"""Safe, deterministic filenames for managed MindSync video deliveries."""

from __future__ import annotations

from typing import Any


def filename_component(value: Any, *, max_length: int = 80) -> str | None:
    """Return one filename-safe component without the underscore field separator."""

    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    cleaned: list[str] = []
    previous_separator = False
    for character in text:
        allowed = character.isalnum() or character in ".-"
        if allowed:
            cleaned.append(character)
            previous_separator = False
        elif not previous_separator:
            cleaned.append("-")
            previous_separator = True
    result = "".join(cleaned).strip(".-")[:max_length].rstrip(".-")
    return result or None


def _positive_integer(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        result = int(value)
    except (TypeError, ValueError):
        return None
    return result if result > 0 else None


def canonical_video_stem(metadata: dict[str, Any]) -> str | None:
    """Build 品牌_IP_口播N_段落_生成次数_秒数, or None for legacy jobs."""

    brand = filename_component(metadata.get("brand"))
    ip_role = filename_component(metadata.get("ip_role"))
    talking_head_number = _positive_integer(metadata.get("talking_head_number"))
    segment_number = _positive_integer(metadata.get("segment_number"))
    generation_attempt = _positive_integer(metadata.get("generation_attempt"))
    duration_seconds = _positive_integer(metadata.get("duration_seconds"))
    if not all(
        (
            brand,
            ip_role,
            talking_head_number,
            segment_number,
            generation_attempt,
            duration_seconds,
        )
    ):
        return None
    return (
        f"{brand}_{ip_role}_口播{talking_head_number}_{segment_number}_"
        f"{generation_attempt}_{duration_seconds}s"
    )
