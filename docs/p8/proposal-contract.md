# Контракт предложения агента и решения оператора

Документ фиксирует контракт Tool-агента анализа (вход, выход, правила проверки) и
дополнения к HTTP API (`docs/api/openapi.yaml`).

---

## 1. Контракт Tool-агента (`AnalysisAgentTool`)

Агент подключается через интерфейс контракта Tool, аналогично исполнителям каналов
в `notifications/tools/`: вызывающий код знает только абстракцию (`analyze(context, timeout_seconds)`),
а в v1 используется детерминированная реализация `MockAnalysisAgentTool`.

### 1.1. Вход Tool (`AnalysisContext`)

Передаётся **строго по белому списку полей** из завершённого `Job`:

| Поле | Тип | Обязательность | Описание |
| --- | --- | --- | --- |
| `job_id` | `string` (UUID) | да | Идентификатор задания |
| `channel` | `string` | да | `email` \| `telegram` \| `webhook` |
| `state` | `string` | да | Терминальное состояние: `delivered` \| `undelivered` \| `cancelled` |
| `attempts` | `integer` | да | Число выполненных попыток (`0..3`) |
| `error_code` | `string \| null` | да | Код ошибки из `ALLOWED_ERROR_CODES` (для `undelivered`) или `null` |
| `has_provider_message_id` | `boolean` | да | Подтверждён ли ID сообщения у провайдера |
| `created_at` | `string` (date-time UTC) | да | Время создания `Job` |
| `updated_at` | `string` (date-time UTC) | да | Время последнего изменения `Job` |

**Пример входа Tool (неуспешный `Job` после таймаута):**

```json
{
  "job_id": "7c9e6679-7425-40de-944b-e07fc1f90ae7",
  "channel": "telegram",
  "state": "undelivered",
  "attempts": 3,
  "error_code": "provider_timeout",
  "has_provider_message_id": false,
  "created_at": "2026-12-20T11:55:00+00:00",
  "updated_at": "2026-12-20T11:58:00+00:00"
}
```

### 1.2. Выход Tool (`AgentProposalPayload`)

Агент возвращает JSON-объект со строго фиксированным набором из **четырёх** полей:

| Поле | Тип | Ограничения |
| --- | --- | --- |
| `action` | `string` | Строго из закрытого перечня `ProposalAction` |
| `reason` | `string` | Обязательная непустая строка (после `.strip()`), 1..1000 символов |
| `evidence` | `array<EvidenceItem>` | Непустой массив (`minItems: 1`) пар `{"field": string, "value": string \| int \| bool \| null}` |
| `confidence` | `number` | Конечное число `0.0 <= confidence <= 1.0` (`bool`, `NaN`, `Inf` запрещены) |

**Закрытый перечень допустимых рекомендаций (`ProposalAction`):**
- `check_delivery` — сверить статус доставки у внешнего провайдера перед ручным повтором;
- `retry_manually` — выполнить ручной повтор новым запросом после восстановления канала;
- `verify_recipient` — проверить реквизиты получателя или доступность бота/эндпоинта;
- `escalate_provider` — эскалировать сбой канала команде эксплуатации или провайдеру;
- `no_action` — дополнительных действий не требуется.

**Пример корректного ответа агента (для неуспешного `Job` с таймаутом):**

```json
{
  "action": "check_delivery",
  "reason": "Ответ провайдера не получен за 3 попытки. Перед ручным повтором стоит сверить статус доставки у провайдера.",
  "evidence": [
    {"field": "state", "value": "undelivered"},
    {"field": "error_code", "value": "provider_timeout"},
    {"field": "attempts", "value": 3}
  ],
  "confidence": 0.85
}
```

**Пример корректного ответа агента (для успешного `Job`):**

```json
{
  "action": "no_action",
  "reason": "Уведомление успешно доставлено каналом с первой попытки, дополнительных действий не требуется.",
  "evidence": [
    {"field": "state", "value": "delivered"},
    {"field": "has_provider_message_id", "value": true}
  ],
  "confidence": 0.95
}
```

### 1.3. Обязательные правила валидации ответа агента (до сохранения)

Ответ агента отклоняется с ошибкой `502 invalid_agent_response` (без записи в БД), если нарушено хотя бы одно условие:
1. Ответ не является JSON-объектом (`dict`).
2. Отсутствует любое из обязательных полей (`action`, `reason`, `evidence`, `confidence`).
3. Присутствуют любые **лишние поля** (`additionalProperties: false`), в том числе попытки подмены решения оператора или состояния `Job` (`decision`, `operator_decision`, `operator_comment`, `auto_approve`, `status`, `state`, `job_state`).
4. `action` не входит в закрытый перечень `ProposalAction`.
5. `reason` не является строкой или пуст после `.strip()`.
6. `confidence` имеет тип `bool`, не является конечным числом или выходит за пределы `[0.0, 1.0]`.
7. `evidence` не является списком или пуст (`len == 0`), либо элемент не является объектом ровно с ключами `{"field", "value"}`.
8. Хотя бы в одном элементе `evidence` поле `field` отсутствует в переданном `AnalysisContext`, либо `value` не совпадает (с учётом типа, например `True != 1`) со значением этого поля в `AnalysisContext`.

Если агент превысил выделенный таймаут, возвращается `504 agent_timeout`, предложение не сохраняется.

---

## 2. Операции HTTP API

Машиночитаемая спецификация закреплена в `docs/api/openapi.yaml` (базовый префикс `/api/v1`).

| Метод и путь | Назначение | Успешный ответ | Ошибки (`Error.code`) |
| --- | --- | --- | --- |
| `POST /api/v1/notifications/{id}/analysis` | Запросить анализ завершённого `Job` (1 предложение на завершённую попытку) | `201` — создано предложение (`status: pending_decision`); `200` — для этой попытки предложение уже существует | `404 notification_not_found`, `409 job_not_completed`, `502 invalid_agent_response`, `504 agent_timeout`, `500 internal_error` |
| `GET /api/v1/notifications/{id}/analysis` | Прочитать предложение и решение оператора по ID `Job` (анализ не запускает) | `200` — `{"job_id", "proposal": Proposal \| null, "decision": OperatorDecision \| null}` | `404 notification_not_found`, `500 internal_error` |
| `POST /api/v1/proposals/{proposal_id}/decision` | Записать окончательное решение оператора (`accept` / `reject` + обязательный `comment`) | `201` — решение записано; `200` — точный повтор (те же `decision` и `comment`, исходное `decided_at`) | `400 bad_request`, `400 invalid_params`, `404 proposal_not_found`, `409 decision_conflict`, `500 internal_error` |

### Разделение предложения агента и решения оператора

- **Хранение:** предложение хранится в `job_proposals` (содержимое совета неизменяемо после создания), решение оператора — в отдельной таблице `proposal_decisions` (`proposal_id`, `decision`, `comment`, `decided_at`).
- **API:** в ответе `GET /api/v1/notifications/{id}/analysis` поля `proposal` и `decision` разнесены в отдельные объекты:
  - до запроса анализа: `proposal: null`, `decision: null`;
  - после успешного анализа: `proposal.status = "pending_decision"`, `decision: null`;
  - после решения оператора: `proposal.status = "accepted" | "rejected"`, `decision = {"proposal_id", "job_id", "decision", "comment", "decided_at"}`.
- **Окончательность решения и повторы:**
  - `comment` нормализуется `.strip()` и не может быть пустым (`400 invalid_params` с `details.field = "comment"`).
  - `decided_at` всегда выставляется сервером в UTC при первой записи.
  - Повторный запрос с тем же `decision` и тем же `comment` возвращает `200 OK` с исходной записью (включая исходное `decided_at`).
  - Попытка записать другой `decision` или другой `comment` после сохранения даёт `409 decision_conflict`.
  - Запись решения до появления предложения (несуществующий `proposal_id`) даёт `404 proposal_not_found`.
