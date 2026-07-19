"""Build the user-role prompt sent to an AI provider for one issue.

Security: ``frame.vars`` and frame context lines are excluded unconditionally.
They routinely carry request bodies, environment variables and tokens, and must
never leave the instance.
"""

from typing import Any

from .constants import (
    MAX_BREADCRUMBS,
    MAX_FIELD_LEN,
    MAX_FRAME_FIELD_LEN,
    MAX_FRAMES,
    MAX_PROMPT_CHARS,
)

INTRO = (
    "You are helping a developer debug an error captured by Sentinel, "
    "an error tracking tool."
)

INSTRUCTIONS = """Respond in plain language with three short sections:
1. What this error means
2. Most likely root cause
3. Suggested fix
Keep it under 400 words. Do not invent code that is not implied by the trace."""

TRUNCATION_NOTICE = "\n…(truncated by Sentinel)"


def _truncate_string(s: Any, max_len: int) -> str:
    """Safely truncates a string if it's not None."""
    if not s:
        return ""
    return str(s)[:max_len]


def _exception_values(event_data: dict | None) -> list[dict]:
    """Return the exception value dicts, tolerating both stored shapes.

    ``IssueEvent.data["exception"]`` is a list of exception values; older or
    raw-envelope shaped payloads nest them under ``{"values": [...]}``.
    """
    if not event_data:
        return []
    exception = event_data.get("exception")
    if isinstance(exception, dict):
        exception = exception.get("values")
    if not isinstance(exception, list):
        return []
    return [value for value in exception if isinstance(value, dict)]


def _select_frames(values: list[dict]) -> list[dict]:
    """Innermost-first frames, in_app preferred, capped at MAX_FRAMES."""
    for value in values:
        stacktrace = value.get("stacktrace")
        if not isinstance(stacktrace, dict):
            continue
        frames = stacktrace.get("frames")
        if not isinstance(frames, list):
            continue
        frames = [frame for frame in frames if isinstance(frame, dict)]
        frames.reverse()  # innermost first
        in_app = [frame for frame in frames if frame.get("in_app")]
        other = [frame for frame in frames if not frame.get("in_app")]
        return (in_app + other)[:MAX_FRAMES]
    return []


def _format_frame(frame: dict) -> str:
    filename = _truncate_string(
        frame.get("filename") or frame.get("abs_path"), MAX_FRAME_FIELD_LEN
    )
    function = _truncate_string(frame.get("function"), MAX_FRAME_FIELD_LEN)
    module = _truncate_string(frame.get("module"), MAX_FRAME_FIELD_LEN)
    lineno = frame.get("lineno")

    location = filename or module or "<unknown>"
    if isinstance(lineno, int):
        location = f"{location}:{lineno}"
    if function:
        return f"{location} in {function}"
    return location


def _breadcrumbs(event_data: dict | None) -> list[dict]:
    if not event_data:
        return []
    breadcrumbs = event_data.get("breadcrumbs")
    if isinstance(breadcrumbs, dict):
        breadcrumbs = breadcrumbs.get("values")
    if not isinstance(breadcrumbs, list):
        return []
    crumbs = [crumb for crumb in breadcrumbs if isinstance(crumb, dict)]
    return crumbs[-MAX_BREADCRUMBS:]


def build_prompt(issue, event_data: dict | None) -> str:
    metadata = issue.metadata if isinstance(issue.metadata, dict) else {}
    values = _exception_values(event_data)
    first = values[0] if values else {}

    exception_type = _truncate_string(
        first.get("type") or metadata.get("type"), MAX_FIELD_LEN
    )
    exception_value = _truncate_string(
        first.get("value") or metadata.get("value"), MAX_FIELD_LEN
    )

    lines = [INTRO, ""]
    lines.append(f"Title: {_truncate_string(issue.title, MAX_FIELD_LEN)}")
    lines.append(f"Culprit: {_truncate_string(issue.culprit, MAX_FIELD_LEN)}")
    if exception_type or exception_value:
        lines.append(f"Exception: {exception_type}: {exception_value}")

    frames = _select_frames(values)
    if frames:
        lines.append("")
        lines.append("Top stack frames (innermost first):")
        for index, frame in enumerate(frames, start=1):
            lines.append(f"  {index}. {_format_frame(frame)}")

    crumbs = _breadcrumbs(event_data)
    if crumbs:
        lines.append("")
        lines.append("Recent breadcrumbs:")
        for crumb in crumbs:
            level = _truncate_string(crumb.get("level"), MAX_FRAME_FIELD_LEN)
            category = _truncate_string(crumb.get("category"), MAX_FRAME_FIELD_LEN)
            message = _truncate_string(crumb.get("message"), MAX_FIELD_LEN)
            lines.append(f"  [{level}] {category}: {message}")

    lines.append("")
    lines.append(INSTRUCTIONS)

    prompt = "\n".join(lines)
    if len(prompt) > MAX_PROMPT_CHARS:
        prompt = prompt[:MAX_PROMPT_CHARS] + TRUNCATION_NOTICE
    return prompt
