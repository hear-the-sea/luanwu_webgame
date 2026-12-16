"""Base validation types and generic field-level validator helpers."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, TypeGuard

# ---------------------------------------------------------------------------
# Validation result types
# ---------------------------------------------------------------------------


@dataclass
class ValidationError:
    """A single validation error with file context."""

    file: str
    path: str
    message: str

    def __str__(self) -> str:
        return f"[{self.file}] {self.path}: {self.message}"


@dataclass
class ValidationResult:
    """Aggregated validation result for one or more config files."""

    errors: list[ValidationError] = field(default_factory=list)

    @property
    def is_valid(self) -> bool:
        return len(self.errors) == 0

    def add(self, file: str, path: str, message: str) -> None:
        self.errors.append(ValidationError(file=file, path=path, message=message))

    def merge(self, other: ValidationResult) -> None:
        self.errors.extend(other.errors)


# ---------------------------------------------------------------------------
# Generic field-level validators
# ---------------------------------------------------------------------------


def _check_required_fields(
    entry: dict,
    required: list[str],
    *,
    result: ValidationResult,
    file: str,
    path: str,
) -> bool:
    """Return True if all required fields are present and non-None."""
    ok = True
    for field_name in required:
        if field_name not in entry or entry[field_name] is None:
            result.add(file, path, f"missing required field '{field_name}'")
            ok = False
    return ok


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _check_mapping(value: Any, *, result: ValidationResult, file: str, path: str) -> TypeGuard[dict[Any, Any]]:
    if not isinstance(value, dict):
        result.add(file, path, "expected a mapping")
        return False
    return True


def _check_type(
    value: Any,
    expected_type: type | tuple[type, ...],
    *,
    result: ValidationResult,
    file: str,
    path: str,
    field_name: str,
) -> bool:
    expected_tuple = (expected_type,) if isinstance(expected_type, type) else expected_type
    bool_rejected = isinstance(value, bool) and bool not in expected_tuple
    if bool_rejected or not isinstance(value, expected_type):
        actual = type(value).__name__
        expected = (
            expected_type.__name__ if isinstance(expected_type, type) else " | ".join(t.__name__ for t in expected_type)
        )
        result.add(file, path, f"field '{field_name}' expected {expected}, got {actual}")
        return False
    return True


def _check_positive_int(
    value: Any,
    *,
    result: ValidationResult,
    file: str,
    path: str,
    field_name: str,
    allow_zero: bool = False,
) -> bool:
    if not _is_int(value):
        result.add(file, path, f"field '{field_name}' expected int, got {type(value).__name__}")
        return False
    return _check_positive(value, result=result, file=file, path=path, field_name=field_name, allow_zero=allow_zero)


def _check_in(
    value: Any,
    allowed: set | list | tuple,
    *,
    result: ValidationResult,
    file: str,
    path: str,
    field_name: str,
) -> bool:
    if value not in allowed:
        result.add(file, path, f"field '{field_name}' value '{value}' not in allowed set {sorted(allowed)}")
        return False
    return True


def _check_positive(
    value: Any,
    *,
    result: ValidationResult,
    file: str,
    path: str,
    field_name: str,
    allow_zero: bool = True,
) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return True  # type check handles this separately
    if not math.isfinite(float(value)):
        result.add(file, path, f"field '{field_name}' must be finite, got {value}")
        return False
    lower = 0 if allow_zero else 1
    if value < lower:
        result.add(file, path, f"field '{field_name}' must be >= {lower}, got {value}")
        return False
    return True


def _check_unique_keys(
    items: list[dict],
    key_field: str,
    *,
    result: ValidationResult,
    file: str,
    context: str,
) -> None:
    """Ensure key_field values are unique across the list."""
    seen: dict[Any, int] = {}
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        key = item.get(key_field)
        if key is None:
            continue
        try:
            is_duplicate = key in seen
        except TypeError:
            result.add(
                file,
                f"{context}[{idx}]",
                f"field '{key_field}' must be a hashable scalar, got {type(key).__name__}",
            )
            continue
        if is_duplicate:
            result.add(
                file,
                f"{context}[{idx}]",
                f"duplicate {key_field} '{key}' (first seen at index {seen[key]})",
            )
        else:
            seen[key] = idx
