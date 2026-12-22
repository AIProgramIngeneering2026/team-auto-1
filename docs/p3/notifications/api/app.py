"""HTTP API поверх ядра сервиса уведомлений (docs/api/openapi.yaml).

Запуск локально (после применения миграций):
    uvicorn notifications.api.app:app --reload
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import yaml
from fastapi import APIRouter, BackgroundTasks, FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from notifications.analysis import (
    DEFAULT_AGENT_TIMEOUT,
    AnalysisAgentTool,
    AnalysisService,
    DecisionChoice,
    InMemoryProposalRepository,
    MockAnalysisAgentTool,
    PostgresProposalRepository,
    ProposalRepository,
    SQLiteProposalRepository,
)
from notifications.api.errors import ApiError, ErrorDetail, register_error_handlers
from notifications.api.schemas import (
    serialize_decision,
    serialize_job,
    serialize_job_analysis,
    serialize_proposal,
)
from notifications.dispatcher import Dispatcher
from notifications.idempotency import canonical_request_hash
from notifications.job import Job, JobState
from notifications.registry import Registry, default_registry
from notifications.repository import JobRepository
from notifications.storage import (
    PostgresJobRepository,
    SQLiteJobRepository,
    configured_repository,
)
from notifications.tools.base import SendParams
from notifications.tools.email import EmailTool
from notifications.tools.http_adapter import HttpProviderAdapter
from notifications.tools.stub_adapter import StubAdapter
from notifications.tools.telegram import TelegramTool
from notifications.tools.webhook import WebhookTool
import logging
from notifications.api.middleware import CorrelationIdMiddleware
from notifications.observability import configure_logging, get_correlation_id, log_event

logger = logging.getLogger(__name__)

_MAX_IDEMPOTENCY_KEY_LEN = 128
_MAX_STARTUP_CONCURRENCY = 4


def _resolve_openapi_path() -> Path | None:
    env_path = os.environ.get("OPENAPI_SPEC_PATH")
    if env_path:
        candidate = Path(env_path)
        return candidate if candidate.is_file() else None

    here = Path(__file__).resolve()
    candidates = [
        here.parents[3] / "api" / "openapi.yaml",          # docs/p3/notifications/api/app.py
        here.parents[2] / "docs" / "api" / "openapi.yaml", # notifications/api/app.py в корне
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _validate_idempotency_key(raw_key: str | None) -> str:
    if raw_key is None or not raw_key.strip():
        raise ApiError(
            status_code=400,
            code="missing_idempotency_key",
            message="заголовок Idempotency-Key обязателен",
        )
    if len(raw_key) > _MAX_IDEMPOTENCY_KEY_LEN or not all(
        32 <= ord(ch) <= 126 for ch in raw_key
    ):
        raise ApiError(
            status_code=400,
            code="invalid_params",
            message="параметры запроса некорректны",
            details=[
                ErrorDetail(
                    field="Idempotency-Key",
                    issue="должен содержать 1–128 печатных ASCII-символов",
                )
            ],
        )
    return raw_key


async def _parse_json_object(request: Request) -> dict[str, Any]:
    raw_body = await request.body()
    try:
        data = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ApiError(
            status_code=400,
            code="bad_request",
            message="тело запроса не является корректным JSON",
        ) from None

    if not isinstance(data, dict):
        raise ApiError(
            status_code=400,
            code="bad_request",
            message="тело запроса должно быть JSON-объектом",
        )
    return data


def _extract_create_fields(body: dict[str, Any]) -> tuple[str, str, str]:
    channel = body.get("channel")
    if channel is None or not isinstance(channel, str) or not channel:
        raise ApiError(
            status_code=400,
            code="invalid_params",
            message="параметры запроса некорректны",
            details=[
                ErrorDetail(field="channel", issue="канал обязателен и должен быть строкой")
            ],
        )

    type_errors: list[ErrorDetail] = []
    recipient = body.get("recipient", "")
    text = body.get("text", "")

    if recipient is None:
        recipient = ""
    elif not isinstance(recipient, str):
        type_errors.append(ErrorDetail(field="recipient", issue="должен быть строкой"))

    if text is None:
        text = ""
    elif not isinstance(text, str):
        type_errors.append(ErrorDetail(field="text", issue="должен быть строкой"))

    if type_errors:
        raise ApiError(
            status_code=400,
            code="invalid_params",
            message="параметры запроса некорректны",
            details=type_errors,
        )

    return channel, recipient, text


def _build_registry(
    telegram_provider_url: str | None = None,
    telegram_timeout: float | None = None,
) -> Registry:
    url = telegram_provider_url or os.environ.get("TELEGRAM_PROVIDER_URL")
    if not url:
        return default_registry()
    if telegram_timeout is None:
        env_timeout = os.environ.get("TELEGRAM_PROVIDER_TIMEOUT")
        timeout = float(env_timeout) if env_timeout else 5.0
    else:
        timeout = telegram_timeout
    reg = Registry()
    reg.register(EmailTool(StubAdapter()))
    reg.register(TelegramTool(HttpProviderAdapter(base_url=url, timeout=timeout)))
    reg.register(WebhookTool(StubAdapter()))
    return reg


def _extract_decision_fields(body: dict[str, Any]) -> tuple[DecisionChoice, str]:
    errors: list[ErrorDetail] = []
    raw_decision = body.get("decision")
    raw_comment = body.get("comment")

    choice: DecisionChoice | None = None
    if not isinstance(raw_decision, str) or raw_decision not in ("accept", "reject"):
        errors.append(
            ErrorDetail(
                field="decision",
                issue="выбор оператора должен быть 'accept' или 'reject'",
            )
        )
    else:
        choice = DecisionChoice(raw_decision)

    comment = ""
    if not isinstance(raw_comment, str) or not raw_comment.strip():
        errors.append(
            ErrorDetail(
                field="comment",
                issue="комментарий оператора не может быть пустым",
            )
        )
    else:
        comment = raw_comment.strip()

    if errors or choice is None:
        raise ApiError(
            status_code=400,
            code="invalid_params",
            message="параметры запроса некорректны",
            details=errors,
        )

    return choice, comment


def _default_proposal_repository(job_repo: JobRepository) -> ProposalRepository:
    if isinstance(job_repo, SQLiteJobRepository):
        return SQLiteProposalRepository(job_repo._db_path)
    if isinstance(job_repo, PostgresJobRepository):
        return PostgresProposalRepository(job_repo._url)
    return InMemoryProposalRepository()


def create_app(
    repository: JobRepository | None = None,
    registry: Registry | None = None,
    dispatcher: Dispatcher | None = None,
    *,
    auto_dispatch: bool = True,
    telegram_provider_url: str | None = None,
    telegram_timeout: float | None = None,
    proposal_repository: ProposalRepository | None = None,
    analysis_agent: AnalysisAgentTool | None = None,
    agent_timeout: float = DEFAULT_AGENT_TIMEOUT,
) -> FastAPI:
    """Собрать FastAPI-приложение с внедрёнными зависимостями ядра."""
    repo = repository if repository is not None else configured_repository()
    reg = registry or _build_registry(telegram_provider_url, telegram_timeout)
    disp = dispatcher or Dispatcher(registry=reg, repository=repo)
    prop_repo = (
        proposal_repository
        if proposal_repository is not None
        else _default_proposal_repository(repo)
    )
    agent = analysis_agent if analysis_agent is not None else MockAnalysisAgentTool()
    analysis_service = AnalysisService(
        job_repository=repo,
        proposal_repository=prop_repo,
        agent=agent,
        agent_timeout=agent_timeout,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        # Перезапуск сервиса: Job в sending -> undelivered (error = interrupted)
        await run_in_threadpool(disp.recover_interrupted)

        # Подбираем Job, которые успели записаться в accepted до падения процесса,
        # ограничивая параллелизм, чтобы не создавать конкуренцию за запись в SQLite.
        startup_tasks: list[asyncio.Task[Any]] = []
        if auto_dispatch:
            semaphore = asyncio.Semaphore(_MAX_STARTUP_CONCURRENCY)

            async def _dispatch_bounded(job_id: str) -> None:
                async with semaphore:
                    await run_in_threadpool(disp.dispatch, job_id)

            pending = await run_in_threadpool(repo.find_by_state, JobState.ACCEPTED)
            for job in pending:
                startup_tasks.append(asyncio.create_task(_dispatch_bounded(job.id)))
        try:
            yield
        finally:
            if startup_tasks:
                await asyncio.gather(*startup_tasks, return_exceptions=True)

    app = FastAPI(title="Notification Service API", version="1.0.0", lifespan=lifespan)
    register_error_handlers(app)
    configure_logging()
    app.add_middleware(CorrelationIdMiddleware)


    # Контракт docs/api/openapi.yaml — единственный источник истины
    openapi_path = _resolve_openapi_path()
    if openapi_path is not None:
        openapi_spec = yaml.safe_load(openapi_path.read_text(encoding="utf-8"))
        app.openapi = lambda: openapi_spec  # type: ignore[method-assign]

    router = APIRouter(prefix="/api/v1")

    @router.post("/notifications", status_code=202)
    async def create_notification(
        request: Request, background_tasks: BackgroundTasks
    ) -> JSONResponse:
        correlation_id = (
            getattr(request.state, "correlation_id", None) or get_correlation_id()
        )
        idempotency_key = _validate_idempotency_key(request.headers.get("Idempotency-Key"))
        body = await _parse_json_object(request)
        channel, recipient, text = _extract_create_fields(body)

        tool = reg.get(channel)
        tool.ensure_valid(SendParams(recipient=recipient, text=text))

        job = Job(
            job_id=str(uuid.uuid4()),
            channel=channel,
            recipient=recipient,
            text=text,
        )
        stored, created = await run_in_threadpool(
            repo.add_idempotent,
            job,
            idempotency_key,
            canonical_request_hash(body),
        )

        if not created:
            log_event(
                logger,
                operation="create_notification",
                outcome="idempotent_replay",
                job_id=stored.id,
                channel=stored.channel,
                correlation_id=correlation_id,
            )
            return JSONResponse(status_code=200, content=serialize_job(stored))

        log_event(
            logger,
            operation="create_notification",
            outcome="accepted",
            job_id=stored.id,
            channel=stored.channel,
            correlation_id=correlation_id,
        )

        if auto_dispatch:
            background_tasks.add_task(
                disp.dispatch, stored.id, correlation_id=correlation_id
            )

        return JSONResponse(status_code=202, content=serialize_job(stored))

    @router.get("/notifications/{notification_id}", status_code=200)
    async def get_notification(notification_id: str, request: Request) -> JSONResponse:
        correlation_id = (
            getattr(request.state, "correlation_id", None) or get_correlation_id()
        )
        job = await run_in_threadpool(repo.get, notification_id)
        log_event(
            logger,
            operation="get_notification",
            outcome=job.state.value,
            job_id=job.id,
            channel=job.channel,
            error_code=job.error,
            correlation_id=correlation_id,
        )
        return JSONResponse(status_code=200, content=serialize_job(job))

    @router.post("/notifications/{notification_id}/cancel", status_code=200)
    async def cancel_notification(notification_id: str, request: Request) -> JSONResponse:
        correlation_id = (
            getattr(request.state, "correlation_id", None) or get_correlation_id()
        )
        job = await run_in_threadpool(
            disp.cancel, notification_id, correlation_id=correlation_id
        )
        return JSONResponse(status_code=200, content=serialize_job(job))

    @router.post("/notifications/{notification_id}/analysis", status_code=201)
    async def request_notification_analysis(
        notification_id: str, request: Request
    ) -> JSONResponse:
        correlation_id = (
            getattr(request.state, "correlation_id", None) or get_correlation_id()
        )
        proposal, created = await run_in_threadpool(
            analysis_service.request_analysis,
            notification_id,
            correlation_id=correlation_id,
        )
        return JSONResponse(
            status_code=201 if created else 200,
            content=serialize_proposal(proposal),
        )

    @router.get("/notifications/{notification_id}/analysis", status_code=200)
    async def get_notification_analysis(
        notification_id: str, request: Request
    ) -> JSONResponse:
        correlation_id = (
            getattr(request.state, "correlation_id", None) or get_correlation_id()
        )
        proposal, decision = await run_in_threadpool(
            analysis_service.get_analysis,
            notification_id,
            correlation_id=correlation_id,
        )
        return JSONResponse(
            status_code=200,
            content=serialize_job_analysis(notification_id, proposal, decision),
        )

    @router.post("/proposals/{proposal_id}/decision", status_code=201)
    async def record_proposal_decision(
        proposal_id: str, request: Request
    ) -> JSONResponse:
        correlation_id = (
            getattr(request.state, "correlation_id", None) or get_correlation_id()
        )
        body = await _parse_json_object(request)
        choice, comment = _extract_decision_fields(body)
        decision, created = await run_in_threadpool(
            analysis_service.record_decision,
            proposal_id,
            choice,
            comment,
            correlation_id=correlation_id,
        )
        return JSONResponse(
            status_code=201 if created else 200,
            content=serialize_decision(decision),
        )


    @router.get("/healthz", status_code=200)
    async def health_check() -> JSONResponse:
        try:
            await asyncio.wait_for(run_in_threadpool(repo.ping), timeout=5)
        except Exception:
            return JSONResponse(status_code=503, content={"status": "degraded"})
        return JSONResponse(status_code=200, content={"status": "ok"})

    router.add_api_route("/readyz", health_check, methods=["GET"], name="readiness")

    @router.get("/livez")
    async def liveness() -> JSONResponse:
        return JSONResponse(content={"status": "ok"})

    app.include_router(router)
    return app


app = create_app()

