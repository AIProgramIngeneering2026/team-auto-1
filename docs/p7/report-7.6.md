# Практика 7 (п. 7.6). Разбор отказа внешней зависимости по журналу

## 1. Сценарий и команда воспроизведения

Воспроизведён отказ внешней зависимости канала `telegram` (зависание HTTP-ответа провайдера) с помощью локального fake-сервера из практики 6, без реальной сети и токенов. Таймауты попытки, общий предел ожидания операции и ограниченные повторы из практики 6 сохранены.

**Команда воспроизведения (из директории `docs/p3`):**

```sh
python -m pytest tests/test_p7_log_investigation.py -v -s
```

**Шаги внутри автотеста ([test_p7_log_investigation.py](../p3/tests/test_p7_log_investigation.py)):**
1. Поднимается локальный fake Telegram API (`_HangingFakeTelegramServer`), который принимает `POST /sendMessage`, но не отправляет HTTP-ответ в пределах таймаута.
2. Клиент отправляет `POST /api/v1/notifications` (`channel = "telegram"`, заголовок `Idempotency-Key: p7-6-timeout-demo`, заголовок `X-Correlation-ID: req-create-p7-6`, а также тестовый секрет `Authorization: Bearer ARTIFICIAL_SECRET_P76` и конфиденциальный текст сообщения `CONFIDENTIAL_USER_ORDER_42`).
3. Сервис синхронно валидирует запрос, создаёт `Job`, отвечает `202 Accepted` и запускает фоновый `Dispatcher` (`timeout = 0.08 с`, `max_attempts = 3`, `base_delay = 0.02 с`, `operation_timeout = 5.0 с`), пробрасывая `correlation_id = req-create-p7-6`.
4. После исчерпания попыток клиент запрашивает статус через `GET /api/v1/notifications/{job_id}` с новым `X-Correlation-ID: req-status-p7-6`.

---

## 2. Безопасный фрагмент журнала одного запроса (JSON Lines)

Фактический вывод структурированного журнала из прогона `test_p7_6_reproduce_external_timeout_and_verify_correlated_safe_logs`:

```json
{"timestamp": "2026-12-20T14:25:59.841324+00:00", "level": "INFO", "logger": "notifications.api.app", "operation": "create_notification", "job_id": "09149929-79fd-471a-be2e-a593eca4b79b", "correlation_id": "req-create-p7-6", "outcome": "accepted", "channel": "telegram"}
{"timestamp": "2026-12-20T14:25:59.845953+00:00", "level": "INFO", "logger": "notifications.dispatcher", "operation": "job_dispatch", "job_id": "09149929-79fd-471a-be2e-a593eca4b79b", "correlation_id": "req-create-p7-6", "outcome": "started", "channel": "telegram", "attempt": 1}
{"timestamp": "2026-12-20T14:26:00.189676+00:00", "level": "WARNING", "logger": "notifications.dispatcher", "operation": "job_attempt", "job_id": "09149929-79fd-471a-be2e-a593eca4b79b", "correlation_id": "req-create-p7-6", "outcome": "retry", "error_code": "provider_timeout", "channel": "telegram", "attempt": 1, "retry_delay_seconds": 0.02}
{"timestamp": "2026-12-20T14:26:00.499624+00:00", "level": "WARNING", "logger": "notifications.dispatcher", "operation": "job_attempt", "job_id": "09149929-79fd-471a-be2e-a593eca4b79b", "correlation_id": "req-create-p7-6", "outcome": "retry", "error_code": "provider_timeout", "channel": "telegram", "attempt": 2, "retry_delay_seconds": 0.02}
{"timestamp": "2026-12-20T14:26:00.801941+00:00", "level": "WARNING", "logger": "notifications.dispatcher", "operation": "job_dispatch", "job_id": "09149929-79fd-471a-be2e-a593eca4b79b", "correlation_id": "req-create-p7-6", "outcome": "undelivered", "error_code": "provider_timeout", "channel": "telegram", "attempt": 3}
{"timestamp": "2026-12-20T14:26:00.806871+00:00", "level": "INFO", "logger": "notifications.api.app", "operation": "get_notification", "job_id": "09149929-79fd-471a-be2e-a593eca4b79b", "correlation_id": "req-status-p7-6", "outcome": "undelivered", "error_code": "provider_timeout", "channel": "telegram"}
```

**Проверка безопасности журнала:** ни токен (`ARTIFICIAL_SECRET_P76`), ни текст уведомления (`CONFIDENTIAL_USER_ORDER_42`), ни идентификатор получателя (`987654321`) в журнал не попали.

---

## 3. Исход Job

- **Идентификатор:** `09149929-79fd-471a-be2e-a593eca4b79b`
- **Конечное состояние:** `undelivered` (терминальное)
- **Код ошибки:** `provider_timeout`
- **Число выполненных попыток:** `3` (попытки 1 и 2 завершились повтором с паузой `0.02 с`, попытка 3 исчерпала лимит `MAX_ATTEMPTS = 3`)
- **Ответ клиенту на `GET /api/v1/notifications/{id}`:** HTTP `200`, `state = "undelivered"`, `attempts = 3`, `error.code = "provider_timeout"`.

---

## 4. Разбор: факты, гипотезы и границы диагностики

### Подтверждённые журналом факты
1. **Запрос принят и Job создан:** в `14:25:59.841Z` операция `create_notification` (`correlation_id = req-create-p7-6`) успешно создала `Job 09149929-79fd-471a-be2e-a593eca4b79b` для канала `telegram` в состоянии `accepted`.
2. **Фоновая обработка запущена в контексте того же запроса:** через ~5 мс (`14:25:59.845Z`) `Dispatcher` начал `job_dispatch` (`outcome = started`, `attempt = 1`) с тем же `correlation_id = req-create-p7-6` и тем же `job_id`.
3. **Выполнено 3 попытки, все завершились таймаутом провайдера:**
   - попытка 1 → `job_attempt` (`outcome = retry`, `error_code = provider_timeout`, `retry_delay_seconds = 0.02`);
   - попытка 2 → `job_attempt` (`outcome = retry`, `error_code = provider_timeout`, `retry_delay_seconds = 0.02`);
   - попытка 3 → `job_dispatch` (`outcome = undelivered`, `error_code = provider_timeout`, `attempt = 3`, `14:26:00.801Z`).
4. **Проверка статуса связана с тем же Job, но отделима по запросу:** в `14:26:00.806Z` выполнен `get_notification` с новым `correlation_id = req-status-p7-6`, который вернул итог `undelivered` и `error_code = provider_timeout` для того же `job_id`.
5. **Внутренних багов адаптера/диспетчера не было:** уровень событий — `INFO`/`WARNING`, записей `level = ERROR` или `error_code = internal_error` нет.

### Гипотезы о причине сбоя
- **Г1 (деградация/зависание провайдера до обработки):** Telegram API (или балансировщик перед ним) не успел обработать входящие запросы за отведённый таймаут и не принял сообщение.
- **Г2 (потеря ответа после фактического приёма):** внешний провайдер успел принять запрос и поставить/выполнить доставку сообщения, но ответ задержался или потерялся в сети до истечения таймаута на стороне нашего адаптера.
- **Г3 (сетевая проблема на участке между сервисом и провайдером):** потеря пакетов, деградация канала, неверный/перегруженный прокси или фаервол, вызывающий обрыв/подвисание TCP-соединения.

### Чего по журналу установить нельзя
1. **Произошёл ли внешний побочный эффект (ушло ли сообщение получателю).** Таймаут (`provider_timeout`) означает только то, что *наш сервис не получил ответ вовремя*, но **не доказывает**, что провайдер не обработал запрос. Это отдельно подтверждается тестом `test_p7_6_timeout_logs_are_indistinguishable_when_provider_accepted_before_hang`: при приёме сообщения до зависания журнал нашего сервиса выглядит абсолютно идентично (`undelivered / provider_timeout`).
2. **На каком именно сетевом участке произошла задержка** (DNS, TCP-рукопожатие, TLS, отправка запроса или ожидание ответа после передачи тела).
3. **Причину деградации на стороне провайдера** (перегрузка, rate-limit без ответа, инцидент на стороне Telegram API).

### Какие данные нужны для проверки гипотез
1. **Журнал / аудит внешнего провайдера по ключу дедупликации `Idempotency-Key = 09149929-79fd-471a-be2e-a593eca4b79b`** (адаптер передаёт `job_id` в заголовке `Idempotency-Key` при каждой попытке) — позволит достоверно отличить Г1 (запрос не дошёл / не обработан) от Г2 (сообщение принято, ответ потерялся).
2. **Подтверждение со стороны получателя / чата** (пришло ли сообщение в Telegram) — прямая проверка наличия внешнего эффекта при отсутствии логов провайдера.
3. **Сетевые метрики / логи прокси или ingress/egress-балансировщика** (RTT, TCP resets, коды шлюза 504, время до первого байта) за интервал `14:25:59Z–14:26:01Z` — позволят проверить Г3 и локализовать границу задержки.
