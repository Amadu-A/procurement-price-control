# app/infrastructure/embedding_reference.py
"""Версия контроля не зависит от версии подготовки товара или ревизии словаря."""

import base64
import math
import struct
from functools import lru_cache

from app.application.specification_name_matching import SearchUnavailable
from app.domain.catalog import fingerprint

PROBES = (
    "Контроль совместимости номенклатуры DN50 PN16",
    "Шкаф напольный IP54, сталь ≥1,5 мм, 600×800×400",
    "Stainless steel ball valve 3/4 inch, PTFE seat",
    "VVGнг-LS 3×2,5 мм² / ГОСТ 31996-2012",
)
_VERSION = 2
_TEXTS = fingerprint(PROBES)
_MINIMUM = 0.999
_MEAN = 0.9995
_MAX_DELTA = 0.015


def unit(vector: list | tuple, size: int) -> tuple[float, ...]:
    if not isinstance(vector, (list, tuple)) or len(vector) != size:
        raise SearchUnavailable("Размерность вектора Embedding не совпала")
    try:
        if not all(type(x) in (int, float) and math.isfinite(x) for x in vector):
            raise SearchUnavailable("Некорректные числа в векторе Embedding")
        norm = math.hypot(*vector)
    except OverflowError as exc:
        raise SearchUnavailable("Переполнение вектора Embedding") from exc
    if not norm or not math.isfinite(norm):
        raise SearchUnavailable("Некорректная норма вектора Embedding")
    return tuple(x / norm for x in vector)


def revision(data: dict, model: str) -> str | None:
    if data.get("model", model) != model:
        raise SearchUnavailable("Имя модели в ответе Embedding не совпало")
    fields = {
        k: data[k]
        for k in ("model_revision", "revision", "system_fingerprint")
        if data.get(k) is not None
    }
    if any(type(x) not in (int, str) or not str(x).strip() for x in fields.values()):
        raise SearchUnavailable("Некорректная ревизия модели Embedding")
    return fingerprint(fields) if fields else None


def make_reference(model: str, rev: str | None, vectors: list) -> dict:
    if len(vectors) != len(PROBES):
        raise SearchUnavailable("Неполный набор проб Embedding")
    size = len(vectors[0])
    # Все координаты в float32 LE, как в Qdrant. Около 86 КиБ при размере 4096.
    packed = b"".join(struct.pack(f"<{size}f", *unit(v, size)) for v in vectors)
    return dict(
        model=model,
        model_revision=rev,
        size=size,
        preparation=1,
        probe=vectors[0][:64],
        control_version=_VERSION,
        control_texts=_TEXTS,
        controls=base64.b64encode(packed).decode("ascii"),
    )


def modern(identity: dict) -> bool:
    return any(k in identity for k in ("control_version", "control_texts", "controls"))


@lru_cache(maxsize=4)
def _decode(encoded: str, size: int) -> tuple:
    length = size * 4 * len(PROBES)
    if not isinstance(encoded, str) or len(encoded) != (length + 2) // 3 * 4:
        raise SearchUnavailable("Неверная длина контрольных данных Embedding")
    try:
        packed = base64.b64decode(encoded, validate=True)
        if len(packed) != length:
            raise ValueError()
        return tuple(unit(v, size) for v in struct.iter_unpack(f"<{size}f", packed))
    except (ValueError, struct.error) as exc:
        raise SearchUnavailable("Повреждены контрольные данные Embedding") from exc


def controls(identity: dict) -> tuple:
    if identity.get("control_version") != _VERSION or identity.get("control_texts") != _TEXTS:
        raise SearchUnavailable("Неизвестная версия или состав контрольных проб Embedding")
    size = identity.get("size")
    if type(size) is not int or size < 1 or not isinstance(identity.get("controls"), str):
        raise SearchUnavailable("Неверный формат контрольных данных Embedding")
    return _decode(identity["controls"], size)


def compare(old: tuple, new: tuple) -> dict:
    """Сравнение полных нормированных векторов, один или все контрольные тексты."""
    scores, delta = [], 0.0
    for a, b in zip(old, new, strict=True):
        scores.append(sum(x * y for x, y in zip(a, b, strict=True)))
        delta = max(delta, max(abs(x - y) for x, y in zip(a, b, strict=True)))
    mean = sum(scores) / len(scores)
    if min(scores) < _MINIMUM or delta > _MAX_DELTA or (len(scores) > 1 and mean < _MEAN):
        raise SearchUnavailable(
            "Численное расхождение контрольных векторов Embedding "
            f"(min={min(scores):.6f}, mean={mean:.6f}, max_delta={delta:.6f})"
        )
    return dict(checked=len(scores), minimum=min(scores), mean=mean, max_delta=delta)
