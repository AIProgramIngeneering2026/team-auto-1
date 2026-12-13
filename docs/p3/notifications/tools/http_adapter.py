"""HTTP-адаптер внешней зависимости для канала telegram (практика 6, п. 6.1–6.2).

Контракт внешней операции (в стиле Telegram Bot API):
- Запрос:
    POST {base_url}/sendMessage
    Заголовки:
        - Content-Type: application/json
        - Accept: application/json
        - Idempotency-Key: <request.notification_id>
    Тело (JSON):
        {"chat_id": "987654321", "text": "..."}
- Успешный ответ по контракту:
    HTTP-статус: строго 200 OK
    Обязательные заголовки:
        - Content-Type: application/json (допускаются параметры вроде ; charset=utf-8)
        - X-Request-Id: непустая строка
    Тело (JSON):
        {"ok": true, "result": {"message_id": 1001}}
- Ошибки:
    - нарушение статуса/заголовков/формата тела -> bad_provider_response (transient)
    - таймаут -> provider_timeout (transient)
    - сетевая ошибка или 5xx -> provider_unavailable (transient)
    - 429 -> rate_limited (transient, с учётом Retry-After)
    - 403 -> recipient_rejected (permanent: бот заблокирован пользователем)
"""

from __future__ import annotations

import math
from urllib.parse import urlparse

import httpx

from notifications.tools.base import (
    Failure,
    ProviderAdapter,
    SendRequest,
    Success,
    ToolError,
    ToolResult,
)

EXPECTED_SUCCESS_STATUS = 200
EXPECTED_CONTENT_TYPE = "application/json"
REQUIRED_REQUEST_ID_HEADER = "X-Request-Id"


class HttpProviderAdapter(ProviderAdapter):
    """Адаптер внешней зависимости поверх HTTP (httpx) для Telegram.

    Адрес зависимости (``base_url``) задаётся при создании и подменяется в тестах
    (в тестах — URL fake-сервера). Для повторов POST нужен шлюз, который
    дедуплицирует отправки по Idempotency-Key и возвращает сохранённый результат.
    Ожидаемые отказы сети и нарушения контракта возвращаются как ``Failure``,
    а не бросаются исключениями наружу (контракт Tool).
    """

    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = 5.0,
        client: httpx.Client | None = None,
    ) -> None:
        normalized = base_url.strip().rstrip("/")
        if not normalized.startswith(("http://", "https://")):
            raise ValueError(
                f"base_url должен начинаться с http:// или https://, получено: {base_url!r}"
            )
        if (
            not isinstance(timeout, (int, float))
            or isinstance(timeout, bool)
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise ValueError(f"timeout должен быть положительным, получено: {timeout}")

        self._base_url = normalized
        self._timeout = float(timeout)
        self._client = client

    @property
    def base_url(self) -> str:
        return self._base_url

    @property
    def timeout(self) -> float:
        """Таймаут одной попытки обращения к внешнему сервису (в секундах)."""
        return self._timeout

    def deliver(self, channel: str, request: SendRequest) -> ToolResult:
        effective_timeout = self._resolve_timeout(request.timeout_seconds)
        if effective_timeout is None:
            return Failure(
                ToolError(
                    code="provider_timeout",
                    kind="transient",
                    message="истёк общий предел ожидания операции",
                )
            )

        url = f"{self._base_url}/sendMessage"
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Idempotency-Key": request.notification_id,
        }
        payload = {
            "chat_id": request.params.recipient,
            "text": request.params.text,
        }

        try:
            response = self._post(
                url, headers=headers, payload=payload, timeout=effective_timeout
            )
        except httpx.TimeoutException:
            return Failure(
                ToolError(
                    code="provider_timeout",
                    kind="transient",
                    message="Telegram API не ответил за отведённый таймаут",
                )
            )
        except httpx.RequestError as exc:
            return Failure(
                ToolError(
                    code="provider_unavailable",
                    kind="transient",
                    message=f"сетевая ошибка при обращении к Telegram API: {exc}",
                )
            )

        status_error = self._check_status(response)
        if status_error is not None:
            return status_error

        header_error = self._check_headers(response)
        if header_error is not None:
            return header_error

        return self._parse_body(response)

    # ------------------------------------------------------------------
    # Внутренние шаги: отправка, проверка контракта, разбор тела
    # ------------------------------------------------------------------

    def _resolve_timeout(self, remaining_budget: float | None) -> float | None:
        """Ограничить таймаут попытки остатком общего лимита операции."""
        if remaining_budget is None:
            return self._timeout
        if remaining_budget <= 0:
            return None
        return min(self._timeout, float(remaining_budget))

    def _post(
        self,
        url: str,
        *,
        headers: dict[str, str],
        payload: dict[str, object],
        timeout: float,
    ) -> httpx.Response:
        if self._client is not None:
            return self._client.post(
                url, json=payload, headers=headers, timeout=timeout
            )
        hostname = urlparse(url).hostname
        trust_env = hostname not in {"127.0.0.1", "localhost", "::1"}
        with httpx.Client(timeout=timeout, trust_env=trust_env) as client:
            return client.post(url, json=payload, headers=headers)

    def _check_status(self, response: httpx.Response) -> Failure | None:
        code = response.status_code

        if code == EXPECTED_SUCCESS_STATUS:
            return None

        if code == 429:
            return Failure(
                ToolError(
                    code="rate_limited",
                    kind="transient",
                    message="Telegram API ограничил частоту запросов (HTTP 429)",
                    retry_after_seconds=self._parse_retry_after(
                        response.headers.get("Retry-After")
                    ),
                )
            )

        if 500 <= code < 600:
            return Failure(
                ToolError(
                    code="provider_unavailable",
                    kind="transient",
                    message=f"Telegram API временно недоступен (HTTP {code})",
                )
            )

        if code == 403:
            return Failure(
                ToolError(
                    code="recipient_rejected",
                    kind="permanent",
                    message="бот заблокирован пользователем или нет доступа к чату (HTTP 403)",
                )
            )

        return Failure(
            ToolError(
                code="bad_provider_response",
                kind="transient",
                message=(
                    f"нарушен контракт статуса: ожидался HTTP {EXPECTED_SUCCESS_STATUS}, "
                    f"получен HTTP {code}"
                ),
            )
        )

    def _check_headers(self, response: httpx.Response) -> Failure | None:
        raw_content_type = response.headers.get("Content-Type")
        if not raw_content_type:
            return self._contract_violation("отсутствует обязательный заголовок Content-Type")

        media_type = raw_content_type.split(";", 1)[0].strip().lower()
        if media_type != EXPECTED_CONTENT_TYPE:
            return self._contract_violation(
                f"некорректный Content-Type: ожидался {EXPECTED_CONTENT_TYPE}, "
                f"получен {raw_content_type!r}"
            )

        request_id = response.headers.get(REQUIRED_REQUEST_ID_HEADER)
        if request_id is None or not request_id.strip():
            return self._contract_violation(
                f"отсутствует или пуст обязательный заголовок {REQUIRED_REQUEST_ID_HEADER}"
            )

        return None

    def _parse_body(self, response: httpx.Response) -> ToolResult:
        try:
            data = response.json()
        except ValueError:
            return self._contract_violation("тело ответа не является корректным JSON")

        if not isinstance(data, dict):
            return self._contract_violation("тело ответа должно быть JSON-объектом")

        if data.get("ok") is not True:
            return self._contract_violation("в ответе Telegram API отсутствует ok=true")

        result = data.get("result")
        if not isinstance(result, dict):
            return self._contract_violation("в ответе Telegram API отсутствует объект result")

        message_id = result.get("message_id")
        if not isinstance(message_id, int) or isinstance(message_id, bool) or message_id <= 0:
            return self._contract_violation(
                "в result отсутствует положительное целочисленное поле message_id"
            )

        return Success(provider_message_id=str(message_id))

    @staticmethod
    def _contract_violation(detail: str) -> Failure:
        return Failure(
            ToolError(
                code="bad_provider_response",
                kind="transient",
                message=f"нарушен контракт ответа провайдера: {detail}",
            )
        )

    @staticmethod
    def _parse_retry_after(raw: str | None) -> int | None:
        if raw is None:
            return None
        stripped = raw.strip()
        if stripped.isascii() and stripped.isdigit():
            return int(stripped)
        return None
