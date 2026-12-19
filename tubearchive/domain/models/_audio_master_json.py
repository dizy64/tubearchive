"""독립 master 계약 파서의 strict JSON primitive."""

from __future__ import annotations

import json
import math
import re
from decimal import Decimal, InvalidOperation
from typing import Never


class AudioMasterValidationError(ValueError):
    """계약/PCM 불일치로 master 처리를 시작할 수 없다."""


def fail(path: str, message: str) -> Never:
    raise AudioMasterValidationError(f"{path}: {message}")


def object_fields(value: object, path: str, required: str, optional: str = "") -> dict[str, object]:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        fail(path, "must be an object with string keys")
    result: dict[str, object] = dict(value)
    for key in required.split():
        if key not in result:
            fail(f"{path}.{key}", "required field is missing")
    extra = result.keys() - set((required + " " + optional).split())
    if extra:
        fail(f"{path}.{min(extra)}", "unknown field")
    return result


def array(value: object, path: str, *, maximum: int | None = None) -> list[object]:
    if not isinstance(value, list) or not value or (maximum is not None and len(value) > maximum):
        fail(path, "must be a nonempty array with supported length")
    return list(value)


def string(value: object, path: str) -> str:
    if not isinstance(value, str):
        fail(path, "must be a string")
    return value


def choice(value: object, path: str, choices: str) -> str:
    result = string(value, path)
    if result not in choices.split():
        fail(path, f"must be one of {choices}")
    return result


def integer(value: object, path: str, minimum: int = 0, maximum: int | None = None) -> int:
    if type(value) is not int:
        fail(path, "must be an integer (not boolean or float)")
    if value < minimum or (maximum is not None and value > maximum):
        fail(path, "integer is outside the supported range")
    return value


def decimal_number(value: object, path: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        fail(path, "must be a finite number")
    result = Decimal(str(value))
    if not result.is_finite():
        fail(path, "must be a finite number")
    return result


def number(value: object, path: str, minimum: float, maximum: float | None = None) -> float:
    result = decimal_number(value, path)
    converted = float(result)
    if not math.isfinite(converted):
        fail(path, "must be a finite number")
    if result < Decimal(str(minimum)) or (maximum is not None and result > Decimal(str(maximum))):
        fail(path, "number is outside the supported range")
    return converted


def boolean(value: object, path: str) -> bool:
    if type(value) is not bool:
        fail(path, "must be a boolean")
    return value


def identifier(value: object, path: str) -> str:
    result = string(value, path)
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", result) is None:
        fail(path, "must be a supported id")
    return result


def digest(value: object, path: str) -> str:
    result = string(value, path)
    if re.fullmatch(r"[0-9a-f]{64}", result) is None:
        fail(path, "must be a lowercase SHA-256 digest")
    return result


def basename(value: object, path: str) -> str:
    result = string(value, path)
    if not result or result in {".", ".."} or any(c in result for c in "/\\\0\r\n"):
        fail(path, "must be a safe basename, not a path")
    return result


def unique[T](values: tuple[T, ...], path: str) -> tuple[T, ...]:
    if len(set(values)) != len(values):
        fail(path, "values must be unique")
    return values


def _pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            fail("$", f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _constant(value: str) -> Never:
    fail("$", f"non-finite JSON constant: {value}")


def decode_json(text: str, context: str) -> object:
    try:
        result: object = json.loads(
            text, object_pairs_hook=_pairs, parse_constant=_constant, parse_float=Decimal
        )
        return result
    except (InvalidOperation, RecursionError, ValueError) as exc:
        if isinstance(exc, AudioMasterValidationError):
            raise
        raise AudioMasterValidationError(f"{context}: invalid JSON") from exc
