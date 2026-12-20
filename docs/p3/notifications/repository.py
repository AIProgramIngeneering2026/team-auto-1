"""Хранилище Job: интерфейс и реализация в памяти.

Ядру нужно хранение, но по заданию оно не должно зависеть от БД, поэтому
Dispatcher работает с интерфейсом ``JobRepository``. Реализации для
PostgreSQL и SQLite находятся в пакете storage.

Главное требование к хранилищу — АТОМАРНОСТЬ двух операций, которые
конкурируют за один Job в состоянии «принято»:

* ``start_sending`` — Dispatcher берёт Job в работу;
* ``cancel``        — клиент отменяет Job.

Выполняется ровно одна из них (сценарий С3, «гонка отмены и запуска»).
"""

from __future__ import annotations

import threading
from abc import ABC, abstractmethod

from notifications.errors import (
    IdempotencyConflictError,
    InvalidTransitionError,
    JobNotFoundError,
)
from notifications.job import Job, JobState


class JobRepository(ABC):
    """Что ядро требует от хранилища."""

    @abstractmethod
    def ping(self) -> None:
        """При недоступности хранилища или схемы выбросить исключение."""

    @abstractmethod
    def add(self, job: Job) -> None:
        """Сохранить новый Job. Повторный ``id`` — ValueError."""

    @abstractmethod
    def add_idempotent(
        self, job: Job, idempotency_key: str, request_hash: str
    ) -> tuple[Job, bool]:
        """Создать Job под ключом идемпотентности (ADR-0002). Вернуть ``(job, created)``.

        * ключа ещё нет — Job сохранён, результат ``(job, True)``;
        * ключ есть и ``request_hash`` совпал — новый Job НЕ создаётся,
          результат ``(прежний Job, False)``;
        * ключ есть, а ``request_hash`` другой — IdempotencyConflictError.

        Два одновременных запроса с одним ключом не должны создать два Job:
        решает уникальность ключа в хранилище, а не проверка в коде.
        """

    @abstractmethod
    def get(self, job_id: str) -> Job:
        """Найти Job. Нет такого — JobNotFoundError."""

    @abstractmethod
    def start_sending(self, job_id: str) -> Job | None:
        """Атомарно: accepted -> sending (attempts = 1).

        Вернуть Job, если переход выполнен; ``None``, если Job уже не в
        ``accepted`` (его отменили или взял другой воркер) — тогда
        отправлять нечего. Нет такого Job — JobNotFoundError.
        """

    @abstractmethod
    def cancel(self, job_id: str) -> Job:
        """Атомарно: accepted -> cancelled.

        Не из ``accepted`` — InvalidTransitionError (в API это 409
        ``cannot_cancel``). Нет такого Job — JobNotFoundError.
        """

    @abstractmethod
    def save(self, job: Job) -> None:
        """Сохранить изменённое состояние Job (attempts, error, state).

        Dispatcher вызывает после каждого перехода, который сам сделал
        (повтор, доставлено, не доставлено, interrupted). Реализация поверх
        БД обязана записать их: без этого изменения остались бы только в
        памяти. Нет такого Job — JobNotFoundError.
        """

    @abstractmethod
    def find_by_state(self, state: JobState) -> list[Job]:
        """Все Job в заданном состоянии (нужно при перезапуске сервиса)."""


class InMemoryJobRepository(JobRepository):
    """Хранилище в памяти. Все операции под одним замком (потокобезопасно)."""

    def ping(self) -> None:
        """Хранилище в памяти доступно, пока работает процесс."""

    def __init__(self) -> None:
        self._jobs: dict[str, Job] = {}
        self._keys: dict[str, tuple[str, str]] = {}  # ключ -> (id Job, request_hash)
        self._lock = threading.Lock()

    def add(self, job: Job) -> None:
        with self._lock:
            if job.id in self._jobs:
                raise ValueError(f"Job с id {job.id!r} уже существует")
            self._jobs[job.id] = job

    def add_idempotent(
        self, job: Job, idempotency_key: str, request_hash: str
    ) -> tuple[Job, bool]:
        with self._lock:
            known = self._keys.get(idempotency_key)
            if known is not None:
                known_id, known_hash = known
                if known_hash != request_hash:
                    raise IdempotencyConflictError(idempotency_key)
                return self._get_locked(known_id), False
            if job.id in self._jobs:
                raise ValueError(f"Job с id {job.id!r} уже существует")
            self._jobs[job.id] = job
            self._keys[idempotency_key] = (job.id, request_hash)
            return job, True

    def get(self, job_id: str) -> Job:
        with self._lock:
            return self._get_locked(job_id)

    def start_sending(self, job_id: str) -> Job | None:
        with self._lock:
            job = self._get_locked(job_id)
            try:
                job.start_sending()
            except InvalidTransitionError:
                return None  # отменён или уже взят — проигравший пропускает Job
            return job

    def cancel(self, job_id: str) -> Job:
        with self._lock:
            job = self._get_locked(job_id)
            job.cancel()  # не из accepted -> InvalidTransitionError
            return job

    def save(self, job: Job) -> None:
        with self._lock:
            self._get_locked(job.id)  # нет такого Job — JobNotFoundError
            self._jobs[job.id] = job

    def find_by_state(self, state: JobState) -> list[Job]:
        with self._lock:
            return [job for job in self._jobs.values() if job.state is state]

    def _get_locked(self, job_id: str) -> Job:
        try:
            return self._jobs[job_id]
        except KeyError:
            raise JobNotFoundError(job_id) from None
