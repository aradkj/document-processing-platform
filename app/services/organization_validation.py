"""Shared validation and Unicode normalization helpers for folders and tags."""

from __future__ import annotations

import unicodedata


class OrganizationValidationError(ValueError):
    """Raised when a folder or tag name/description fails validation."""


def _contains_control_chars(value: str) -> bool:
    """Return True if string contains NUL or ASCII control characters."""
    return "\0" in value or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def normalize_organization_name(
    raw_name: str,
    *,
    max_length: int,
    entity_label: str,
) -> tuple[str, str]:
    """Validate and normalize a folder or tag name.

    Returns `(display_name, normalized_name)` where `display_name` is NFKC-normalized
    and trimmed, and `normalized_name` is `display_name.casefold()` for Unicode-safe
    case-insensitive uniqueness.
    """
    if not isinstance(raw_name, str):
        raise OrganizationValidationError(f"{entity_label} name must be a string.")
    if _contains_control_chars(raw_name):
        raise OrganizationValidationError(
            f"{entity_label} name contains invalid control characters or null bytes."
        )

    display_name = unicodedata.normalize("NFKC", raw_name).strip()
    if not display_name:
        raise OrganizationValidationError(f"{entity_label} name must not be empty.")
    if len(display_name) > max_length:
        raise OrganizationValidationError(
            f"{entity_label} name must not exceed {max_length} characters."
        )

    normalized_name = display_name.casefold()
    if len(normalized_name) > max_length:
        raise OrganizationValidationError(
            f"Normalized {entity_label.lower()} name must not exceed {max_length} characters."
        )
    return display_name, normalized_name


def validate_optional_description(
    raw_description: str | None,
    *,
    max_length: int = 500,
) -> str | None:
    """Validate and normalize an optional folder description."""
    if raw_description is None:
        return None
    if not isinstance(raw_description, str):
        raise OrganizationValidationError("Description must be a string.")
    if _contains_control_chars(raw_description):
        raise OrganizationValidationError(
            "Description contains invalid control characters or null bytes."
        )
    cleaned = unicodedata.normalize("NFKC", raw_description).strip()
    if not cleaned:
        return None
    if len(cleaned) > max_length:
        raise OrganizationValidationError(f"Description must not exceed {max_length} characters.")
    return cleaned
