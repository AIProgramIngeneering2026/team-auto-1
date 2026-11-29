"""Ключ идемпотентности: канонический хэш тела запроса (ADR-0002).

Хэш не должен зависеть от форматирования тела: порядка полей, пробелов,
переносов строк. Поэтому он считается от разобранного JSON, а не от сырых байтов.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any


def canonical_request_hash(body: dict[str, Any]) -> str:
    """SHA-256 (hex, 64 символа) от канонического вида тела запроса.

    Канонический вид: ключи отсортированы, без пробелов, ASCII-экранирование
    (одинокие суррогаты из JSON вроде ``\\ud800`` не ломают кодирование в байты).
    """
    canonical = json.dumps(
        body, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    )
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()
