"""Agent-maintained session descriptions: what a session is doing, and its fuller status.

The fields are independent of lifecycle state. They are written only through
``SessionRepository.update_description`` so a stale in-memory ``Session`` saved by
the generic update can never overwrite a fresher description.

The same targeted write carries ``display_name`` (LEX-3096): the readable name the
apps show for a session ("Trainer", "Health"), separate from its RFC 1123 ``name``
handle. Unlike the descriptions it is never folded or cut: a value that breaks the
contract below is refused, so what the caller sent is exactly what is shown.
"""

from __future__ import annotations

import re
import unicodedata

from pydantic import BaseModel, ConfigDict, field_validator

SHORT_DESCRIPTION_MAX_CHARS = 140
DESCRIPTION_MAX_CHARS = 4000

DESCRIPTION_FIELDS = ("short_description", "description")

#: Longest accepted display name, in characters after trimming. Part of the published
#: API contract the iPhone and Mac clients lay out against, not a tunable.
DISPLAY_NAME_MAX_CHARS = 40
DISPLAY_NAME_FIELD = "display_name"
#: Every key the targeted description write accepts.
PATCH_FIELDS = (*DESCRIPTION_FIELDS, DISPLAY_NAME_FIELD)

_WHITESPACE = re.compile(r"\s+")


def normalize_short_description(value: str | None) -> str | None:
    """One line of plain text: whitespace collapsed, truncated; blank means unset."""
    if value is None:
        return None
    collapsed = _WHITESPACE.sub(" ", value).strip()
    return collapsed[:SHORT_DESCRIPTION_MAX_CHARS].rstrip() or None


def _is_control(char: str) -> bool:
    # Cc: C0/C1 controls (newline, tab, escape …); Zl/Zp: Unicode line/paragraph breaks.
    return unicodedata.category(char) in {"Cc", "Zl", "Zp"}


def normalize_display_name(value: str | None) -> str | None:
    """A session's readable name: trimmed; blank means unset; refused when invalid.

    Free text, case and inner spaces kept, 1 to ``DISPLAY_NAME_MAX_CHARS`` characters.
    Raises ``ValueError`` naming the fix for a control character (newlines included)
    or a value that is too long; it is never shortened or folded.
    """
    if value is None:
        return None
    trimmed = value.strip()
    if not trimmed:
        return None
    if any(_is_control(char) for char in value):
        raise ValueError(
            "display_name must be one line of text without control characters or newlines"
        )
    if len(trimmed) > DISPLAY_NAME_MAX_CHARS:
        raise ValueError(
            f"display_name is {len(trimmed)} characters; use at most {DISPLAY_NAME_MAX_CHARS}"
        )
    return trimmed


def normalize_description(value: str | None) -> str | None:
    """Free-form markdown status, stripped and truncated; blank means unset."""
    if value is None:
        return None
    stripped = value.strip()
    return stripped[:DESCRIPTION_MAX_CHARS].rstrip() or None


class SessionDescriptionPatch(BaseModel):
    """A partial description write.

    A key that is present replaces the stored value (``None`` clears it); an omitted
    key leaves the stored value unchanged. ``model_fields_set`` tells the two apart.
    """

    model_config = ConfigDict(extra="forbid")

    short_description: str | None = None
    description: str | None = None
    display_name: str | None = None

    @field_validator("short_description")
    @classmethod
    def _normalize_short(cls, value: str | None) -> str | None:
        return normalize_short_description(value)

    @field_validator("description")
    @classmethod
    def _normalize_long(cls, value: str | None) -> str | None:
        return normalize_description(value)

    @field_validator("display_name")
    @classmethod
    def _normalize_display_name(cls, value: str | None) -> str | None:
        return normalize_display_name(value)

    def changes(self) -> dict[str, str | None]:
        """The normalized values of the keys the caller actually sent."""
        return {name: getattr(self, name) for name in PATCH_FIELDS if name in self.model_fields_set}
