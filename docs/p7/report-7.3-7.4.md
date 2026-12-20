# Практика 7. Перенос Job и проверка состояния сервиса

Команды выполняются в PowerShell из `docs/p3`. Для проверки использован отдельный экземпляр PostgreSQL 16.8 на порту 55473 и заглушка email.

## 7.4. Хранение и миграция

При заданном `DATABASE_URL` сервис хранит Job и историю переходов в PostgreSQL. Без этой переменной используется SQLite.

**Терминал 1.** Запуск API с тестовой базой SQLite.

```powershell
Remove-Item Env:DATABASE_URL -ErrorAction SilentlyContinue
$env:NOTIFICATIONS_DB = Join-Path $env:TEMP ("p7-" + [guid]::NewGuid() + ".db")
python -m notifications.storage.migrations --db $env:NOTIFICATIONS_DB
python -m uvicorn notifications.api.app:app --port 58173
```

**Терминал 2.** Создание Job. Перед переносом повторять GET до состояния `delivered`.

```powershell
$api = 'http://127.0.0.1:58173/api/v1'
$headers = @{'Idempotency-Key' = 'p7-demo'}
$body = '{"channel":"email","recipient":"demo@example.org","text":"Practice 7"}'
$job = Invoke-RestMethod -Method Post -Uri "$api/notifications" -Headers $headers -ContentType 'application/json' -Body $body
$jobUrl = "$api/notifications/$($job.id)"
Invoke-RestMethod $jobUrl
```

**Терминал 1.** После остановки Uvicorn через Ctrl+C применить миграции PostgreSQL, дважды запустить импорт для проверки повторяемости и снова запустить API.

```powershell
$env:DATABASE_URL = 'postgresql://p7@127.0.0.1:55473/postgres'
python -m notifications.storage.postgres_migrations
python -m notifications.storage.import_sqlite --source $env:NOTIFICATIONS_DB
python -m notifications.storage.import_sqlite --source $env:NOTIFICATIONS_DB
python -m uvicorn notifications.api.app:app --port 58173
```

**Терминал 2.** Проверка Job по прежнему адресу.

```powershell
curl.exe -i $jobUrl
```

Первый импорт добавил одну Job, повторный — ноль. GET вернул HTTP 200. ID `6e4b6731-9ef8-4747-9533-695a21386709`, состояние `delivered`, число попыток (1) и временные метки совпали с данными SQLite. История сохранилась в порядке `created → start_sending → delivered`.

## 7.3. Состояние сервиса

- `/livez` проверяет, отвечает ли API, без обращения к БД.
- `/readyz` проверяет соединение с PostgreSQL, доступ к таблицам и режим транзакции. При ошибке, режиме только для чтения или таймауте 5 секунд возвращает HTTP 503.
- `/healthz` дублирует `/readyz` для совместимости.

Во втором терминале при работающем API указать каталог данных **только тестового кластера** PostgreSQL.

```powershell
$data = Read-Host 'Каталог данных тестового PostgreSQL'
function Test-NotificationProbes {
    foreach ($path in 'readyz', 'livez', 'healthz') {
        curl.exe -i "$api/$path"
    }
}
Test-NotificationProbes
pg_ctl -D $data -m fast -w stop
Test-NotificationProbes
pg_ctl -D $data -l "$data/server.log" -o "-h 127.0.0.1 -p 55473" -w start
Test-NotificationProbes
curl.exe -i $jobUrl
```

| PostgreSQL | /api/v1/readyz | /api/v1/livez | /api/v1/healthz |
|---|---|---|---|
| Работает | 200 ok | 200 ok | 200 ok |
| Остановлен | 503 degraded | 200 ok | 503 degraded |
| Снова работает | 200 ok | 200 ok | 200 ok |

Готовность восстановилась без перезапуска приложения. На всех этапах Uvicorn работал с PID 17256. После запуска БД перенесённая Job снова была доступна по тому же адресу.
