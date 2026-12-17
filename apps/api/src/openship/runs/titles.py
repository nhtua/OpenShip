"""Shared conversation title extraction, cleanup, and fallback helpers."""

from __future__ import annotations

import re
from collections.abc import Sequence

TITLE_MAX_LEN = 50
TITLE_PROMPT_SUFFIX = (
    "\n\nAfter your response, include a short 50-character summary on a new line "
    "prefixed with '## Title: '. This will be used as the conversation title. "
    "Do not include any other content after the title."
)


def clean_title(raw: object) -> str | None:
    """Normalize and bound a model-supplied title, or return None if empty."""
    if not isinstance(raw, str):
        return None
    normalized = " ".join(raw.split()).strip()
    if not normalized:
        return None
    return normalized[:TITLE_MAX_LEN].strip() or None


def fallback_title(user_content: str) -> str:
    """Derive a fallback conversation title from the first user message."""
    title = user_content.strip()
    if len(title) > TITLE_MAX_LEN:
        return title[:TITLE_MAX_LEN] + "..."
    return title


def extract_title_from_response(response: str) -> str | None:
    """Extract a standalone, at-most-50-character ``## Title:`` line."""
    match = re.search(r"(?m)^## Title:[ \t]*(.*)$", response)
    if not match:
        return None
    return clean_title(match.group(1))


def remove_title_from_response(response: str) -> str:
    """Remove complete standalone ``## Title:`` lines from the visible answer."""
    cleaned = re.sub(r"(?m)^## Title:[^\r\n]*(?:\r?\n|$)", "", response)
    return cleaned.strip() if cleaned != response else response


def is_first_user_turn(entries: Sequence) -> bool:
    """Return True iff entries contain only the initial user message and no assistant reply."""
    user_count = 0
    for entry in entries:
        msg = entry.get("message") if isinstance(entry, dict) else getattr(entry, "message", None)
        role = msg.get("role") if isinstance(msg, dict) else getattr(msg, "role", None)
        if role == "assistant":
            return False
        if role == "user":
            user_count += 1
    return user_count == 1
