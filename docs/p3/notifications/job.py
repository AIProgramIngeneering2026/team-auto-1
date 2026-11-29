"""Job — одно уведомление со своим жизненным циклом.

Состояния и переходы взяты один в один из диаграммы состояний практики 2
(architecture.md, раздел 3):

    принято (accepted) -> отправляется (sending)   Dispatcher запустил отправку
    отправляется -> отправляется                   повторная попытка, attempts + 1
    отправляется -> доставлено (delivered)         канал подтвердил приём
    отправляется -> не доставлено (undelivered)    попытки исчерпаны / постоянная
                                                   ошибка / перезапуск сервиса
    принято -> отменено (cancelled)                 отмена клиентом

Всё остальное запрещено. Правило живёт ЗДЕСЬ, в классе Job, а не в
вызывающем коде: состояние Job можно изменить только методами-событиями
(start_sending / record_retry / mark_delivered / mark_undelivered /
interrupt / cancel), каждый из которых проверяет переход по таблице
``_TRANSITIONS`` и при недопустимости бросает InvalidTransitionError —
недопустимый переход отклоняется явной ошибкой, а не игнорируется молча.

Из вне Job выглядит неизменяемым: ``state`` — свойство только для чтения,
атрибуты ``id``/``channel``/``recipient``/``text`` после создания не
меняются (Job неизменяем после создания — см. таблицу запрещённых
переходов в architecture.md).

Восстановление сохранённого Job — ``Job._rehydrate()`` — внутренний
метод для слоя хранения (store): он проверяет не только формат, но и
инварианты «физически возможной истории» (успех ⇒ была попытка, attempts
в пределах 1..MAX, error только у undelivered и только из
допустимых кодов). Само же «воскрешение» — восстановление Job, уже
находящегося в терминальном состоянии, с другим состоянием — отклоняет
хранилище (см. notifications/store.py): там один Job на id и условная
запись, как условный UPDATE в ADR-0001.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum

from notifications.errors import InvalidTransitionError

#: Максимум попыток отправки (requirements.md, С5: «до 3 попыток»).
MAX_ATTEMPTS = 3

#: Коды, которые могут оказаться в поле error Job (tool-contract.md, раздел 2;
#: совпадает с enum FailureReason в docs/api/openapi.yaml).
ALLOWED_ERROR_CODES = frozenset(
    {
        "provider_timeout",
        "provider_unavailable",
        "rate_limited",
        "bad_provider_response",
        "recipient_rejected",
        "invalid_params",
        "interrupted",
        "internal_error",
    }
)


def _utc_now() -> datetime:
    """Текущее время в UTC для меток created_at и updated_at (openapi.yaml)."""
    return datetime.now(timezone.utc)


class JobState(str, Enum):
    """Пять состояний Job из требований (requirements.md, «Жизненный цикл Job»)."""

    ACCEPTED = "accepted"          # принято: создан, отправка ещё не начиналась
    SENDING = "sending"            # отправляется: исполнитель обращается к каналу
    DELIVERED = "delivered"        # доставлено: терминальное
    UNDELIVERED = "undelivered"    # не доставлено: терминальное
    CANCELLED = "cancelled"        # отменено: терминальное


#: Терминальные состояния: переходы из них запрещены, Job «не оживает».
TERMINAL_STATES = frozenset(
    {JobState.DELIVERED, JobState.UNDELIVERED, JobState.CANCELLED}
)


@dataclass(frozen=True)
class _TransitionRule:
    """Один шаг диаграммы состояний: событие -> целевое состояние.

    ``sources`` — состояния, из которых событие допустимо.
    Пара (событие, исходное состояние), отсутствующая в правиле, запрещена.
    """

    event: str
    target: JobState
    sources: frozenset[JobState]


#: Таблица разрешённых переходов — «источник истины» для машины состояний.
#: Ключ — имя события; запись читается так: «событие start переводит Job
#: в sending, и допустимо это только из accepted».
#: Остальные пары (событие, состояние) запрещены и дают InvalidTransitionError.
_TRANSITIONS: dict[str, _TransitionRule] = {
    # Dispatcher взял Job в работу (accepted -> sending).
    "start": _TransitionRule(
        event="start",
        target=JobState.SENDING,
        sources=frozenset({JobState.ACCEPTED}),
    ),
    # Повторная попытка канала (sending -> sending), attempts + 1.
    "retry": _TransitionRule(
        event="retry",
        target=JobState.SENDING,
        sources=frozenset({JobState.SENDING}),
    ),
    # Канал подтвердил приём (sending -> delivered).
    "deliver": _TransitionRule(
        event="deliver",
        target=JobState.DELIVERED,
        sources=frozenset({JobState.SENDING}),
    ),
    # Попытки исчерпаны или постоянная ошибка (sending -> undelivered).
    "fail": _TransitionRule(
        event="fail",
        target=JobState.UNDELIVERED,
        sources=frozenset({JobState.SENDING}),
    ),
    # Перезапуск сервиса (sending -> undelivered, error = interrupted).
    "interrupt": _TransitionRule(
        event="interrupt",
        target=JobState.UNDELIVERED,
        sources=frozenset({JobState.SENDING}),
    ),
    # Отмена клиентом до начала отправки (accepted -> cancelled).
    "cancel": _TransitionRule(
        event="cancel",
        target=JobState.CANCELLED,
        sources=frozenset({JobState.ACCEPTED}),
    ),
}


class Job:
    """Одно уведомление: содержимое + состояние жизненного цикла.

    Хранение — через интерфейс JobRepository (в памяти для модульных тестов
    и в SQLite для сервиса); контракт класса от способа хранения не зависит.
    """

    __slots__ = (
        "_id",
        "_channel",
        "_recipient",
        "_text",
        "_state",
        "_attempts",
        "_error",
        "_provider_message_id",
        "_created_at",
        "_updated_at",
    )

    def __init__(
        self,
        job_id: str,
        channel: str,
        recipient: str,
        text: str,
    ) -> None:
        """Новый Job: создаётся ТОЛЬКО в состоянии accepted.

        Подсунуть состояние через конструктор нельзя — иначе машина
        состояний обходилась бы без проверки переходов. Восстановить
        сохранённый Job из хранилища можно только через слой хранения
        (``InMemoryJobStore.restore`` / ``SQLiteJobRepository`` ->
        ``Job._rehydrate``), а перевести в другое состояние — только
        методами-событиями.
        """
        if not job_id or not channel or not recipient or not text:
            raise ValueError(
                "job_id, channel, recipient и text обязательны и не могут быть пустыми"
            )
        now = _utc_now()
        self._id = job_id
        self._channel = channel
        self._recipient = recipient
        self._text = text
        self._state = JobState.ACCEPTED
        self._attempts = 0
        self._error: str | None = None
        self._provider_message_id: str | None = None
        self._created_at: datetime = now
        self._updated_at: datetime = now

    @classmethod
    def _rehydrate(
        cls,
        job_id: str,
        channel: str,
        recipient: str,
        text: str,
        state: JobState,
        attempts: int = 0,
        error: str | None = None,
        provider_message_id: str | None = None,
        created_at: datetime | None = None,
        updated_at: datetime | None = None,
    ) -> "Job":
        """Восстановить Job из снимка хранилища. ВНУТРЕННИЙ метод.

        Точка входа для слоя хранения — ``InMemoryJobStore.restore()`` и
        ``SQLiteJobRepository``; напрямую из вызывающего кода восстановление
        не вызывается.
        Снимок обязан быть физически возможной историей Job — иначе
        ValueError (защита от злодейств З3–З6 через поддельный снимок):

        - accepted: attempts = 0, error = None;
        - sending: 1 <= attempts <= MAX, error = None (работа идёт);
        - delivered: attempts >= 1 (успех без работы невозможен — З5),
          error = None, provider_message_id может отсутствовать;
        - undelivered: attempts >= 1, error обязателен и только из
          ALLOWED_ERROR_CODES, provider_message_id = None;
        - cancelled: attempts = 0 (отмена только из accepted — З3),
          error = None.

        Гарантию «тот же id не воскресает в другом состоянии» даёт
        store.restore(): для уже известного id допустим только
        идентичный снимок.
        """
        if not job_id or not channel or not recipient or not text:
            raise ValueError(
                "job_id, channel, recipient и text обязательны и не могут быть пустыми"
            )
        if not isinstance(state, JobState):
            raise ValueError(
                f"state должно быть JobState, получено {state!r}"
            )
        if not isinstance(attempts, int) or isinstance(attempts, bool):
            raise ValueError(f"attempts должно быть int, получено {attempts!r}")

        if attempts > MAX_ATTEMPTS:
            raise ValueError(
                f"attempts не может превышать {MAX_ATTEMPTS}: {attempts}"
            )

        if state is JobState.ACCEPTED:
            if attempts != 0:
                raise ValueError(
                    "accepted без начатой отправки: attempts должен быть 0"
                )
            if error is not None or provider_message_id is not None:
                raise ValueError(
                    "accepted не может иметь error или provider_message_id"
                )

        elif state is JobState.SENDING:
            if attempts < 1:
                raise ValueError(
                    "sending означает начатую отправку: attempts должен быть >= 1"
                )
            if error is not None or provider_message_id is not None:
                raise ValueError(
                    "sending не может иметь error или provider_message_id"
                )

        elif state is JobState.DELIVERED:
            if attempts < 1:
                raise ValueError(
                    "delivered без единой попытки — успех без работы невозможен"
                )
            if error is not None:
                raise ValueError(
                    "delivered не может иметь error (причина есть только у неудачи)"
                )

        elif state is JobState.UNDELIVERED:
            if attempts < 1:
                raise ValueError(
                    "undelivered без единой попытки невозможен"
                )
            if not error:
                raise ValueError(
                    "восстановление undelivered без причины ошибки запрещено "
                    "(клиент должен видеть причину в error)"
                )
            if error not in ALLOWED_ERROR_CODES:
                raise ValueError(
                    f"недопустимый код ошибки: {error!r}; допустимы: "
                    f"{', '.join(sorted(ALLOWED_ERROR_CODES))}"
                )
            if provider_message_id is not None:
                raise ValueError(
                    "undelivered не может иметь provider_message_id"
                )

        elif state is JobState.CANCELLED:
            if attempts != 0:
                raise ValueError(
                    "отмена возможна только из accepted (до начала отправки): "
                    "attempts должен быть 0"
                )
            if error is not None or provider_message_id is not None:
                raise ValueError(
                    "cancelled не может иметь error или provider_message_id"
                )

        job = cls(job_id, channel, recipient, text)
        job._state = state
        job._attempts = attempts
        job._error = error
        job._provider_message_id = provider_message_id
        if created_at is not None:
            job._created_at = created_at
        if updated_at is not None:
            job._updated_at = updated_at
        elif created_at is not None:
            job._updated_at = created_at
        return job

    # ------------------------------------------------------------------
    # Только чтение: содержимое Job неизменяемо после создания,
    # состояние меняют только методы-события ниже.
    # ------------------------------------------------------------------

    @property
    def id(self) -> str:
        return self._id

    @property
    def channel(self) -> str:
        return self._channel

    @property
    def recipient(self) -> str:
        return self._recipient

    @property
    def text(self) -> str:
        return self._text

    @property
    def state(self) -> JobState:
        return self._state

    @property
    def attempts(self) -> int:
        return self._attempts

    @property
    def error(self) -> str | None:
        """Причина неудачи; заполняется при переходе в undelivered."""
        return self._error

    @property
    def provider_message_id(self) -> str | None:
        return self._provider_message_id

    @property
    def created_at(self) -> datetime:
        """Время создания Job (UTC); требуется контрактом openapi.yaml."""
        return self._created_at

    @property
    def updated_at(self) -> datetime:
        """Время последнего изменения состояния Job (UTC)."""
        return self._updated_at

    @property
    def is_terminal(self) -> bool:
        return self._state in TERMINAL_STATES

    # ------------------------------------------------------------------
    # Механика машины состояний. Вызывающий код её не видит и не может
    # обойти: прямого сеттера state нет, ``_apply`` — приватный.
    # ------------------------------------------------------------------

    def _apply(self, event: str) -> None:
        """Применить событие к текущему состоянию.

        Ищет правило события; если текущее состояние не входит в
        допустимые источники — InvalidTransitionError, состояние
        (и attempts, и error, и updated_at) не меняются.
        """
        rule = _TRANSITIONS[event]
        if self._state not in rule.sources:
            raise InvalidTransitionError(
                from_state=self._state.value,
                to_state=rule.target.value,
                event=event,
            )
        self._state = rule.target
        self._updated_at = _utc_now()

    # ------------------------------------------------------------------
    # События жизненного цикла. Каждый метод — одна стрелка диаграммы.
    # ------------------------------------------------------------------

    def start_sending(self) -> None:
        """Dispatcher взял Job в работу: accepted -> sending, attempts = 1.

        При запуске отправки начинается первая попытка — счётчик attempts
        сразу начинает расти (architecture.md, таблица переходов).
        """
        self._apply("start")
        self._attempts += 1

    def record_retry(self) -> None:
        """Временная ошибка канала: sending -> sending, attempts + 1.

        Стратегию повторов (когда, с какой паузой) решает Dispatcher, но
        предел — общий инвариант Job: всего не больше MAX_ATTEMPTS (3).
        После исчерпания попыток повтор отклоняется явной ошибкой — Job
        обязан уйти в undelivered (fail) или быть прерван (interrupt),
        «вечная работа» (З2) и неограниченные повторы исключены.
        """
        if self._attempts >= MAX_ATTEMPTS:
            raise InvalidTransitionError(
                from_state=self._state.value,
                to_state=JobState.SENDING.value,
                event="retry",
            )
        self._apply("retry")
        self._attempts += 1

    def mark_delivered(self, provider_message_id: str | None = None) -> None:
        """Канал подтвердил приём: sending -> delivered. Терминальное."""
        self._apply("deliver")
        self._provider_message_id = provider_message_id

    def mark_undelivered(self, error: str) -> None:
        """Попытки исчерпаны или постоянная ошибка: sending -> undelivered.

        Причина обязательна и должна входить в ALLOWED_ERROR_CODES: пустой
        или произвольный код оставил бы клиента без валидного ответа
        «почему не доставлено» (сценарий С2/С5) и сломал бы восстановление
        Job из БД в ``_rehydrate()``.
        """
        if not error:
            raise ValueError(
                "причина ошибки обязательна для перехода в undelivered"
            )
        if error not in ALLOWED_ERROR_CODES:
            raise ValueError(
                f"недопустимый код ошибки: {error!r}; допустимы: "
                f"{', '.join(sorted(ALLOWED_ERROR_CODES))}"
            )
        self._apply("fail")
        self._error = error

    def interrupt(self) -> None:
        """Перезапуск сервиса: sending -> undelivered, error = interrupted."""
        self._apply("interrupt")
        self._error = "interrupted"

    def cancel(self) -> None:
        """Отмена клиентом: accepted -> cancelled. Терминальное."""
        self._apply("cancel")

    # ------------------------------------------------------------------

    def __repr__(self) -> str:  # pragma: no cover - диагностика
        return (
            f"Job(id={self._id!r}, channel={self._channel!r}, "
            f"state={self._state.value!r}, attempts={self._attempts}, "
            f"error={self._error!r})"
        )
