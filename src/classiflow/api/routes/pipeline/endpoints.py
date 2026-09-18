from collections.abc import AsyncGenerator
from http import HTTPStatus
from typing import Annotated

from dependency_injector.wiring import Provide, inject
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, UploadFile
from fastapi.responses import StreamingResponse

from classiflow.api.dependencies import (
    CurrentUser,
    CurrentUserFromQueryToken,
    get_audit_repo,
    get_current_user,
    get_document_steps_repo,
    get_job_repo,
    get_job_service,
    get_pipeline_service,
)
from classiflow.api.routes.pipeline.schemas import (
    BulkIngestResponse,
    DecisionRequest,
    DocumentStepSchema,
    IngestResponse,
    JobSummary,
    ReviewQueueItem,
    TimelineEntry,
)
from classiflow.domain.repositories.document_steps import IDocumentStepsRepository
from classiflow.domain.repositories.job import IJobRepository
from classiflow.events.broadcaster import EventBroadcaster
from classiflow.ingesta.config import get_allowed_formats
from classiflow.injections.production import Container
from classiflow.model_lifecycle.residency import build_default_residency
from classiflow.services.audit.repository import IAuditRepository
from classiflow.services.job.exceptions import JobNotFoundError
from classiflow.services.job.service import JobService
from classiflow.services.pipeline.service import PipelineService
from classiflow.settings import Settings

router = APIRouter(prefix="/pipeline", tags=["pipeline"], dependencies=[Depends(get_current_user)])


async def _read_bounded(file: UploadFile) -> bytes:
    # Streamed read that rejects oversized uploads before buffering the full body --
    # the old post-buffering check in FileReceptionNode ran after the response was
    # already sent, so it bounded nothing.
    limit = get_allowed_formats().max_file_size_bytes
    chunks: list[bytes] = []
    total = 0
    while chunk := await file.read(1024 * 1024):
        total += len(chunk)
        if total > limit:
            limit_mb = limit // (1024 * 1024)
            raise HTTPException(
                status_code=HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                detail=f"File exceeds maximum allowed size of {limit_mb} MB",
            )
        chunks.append(chunk)
    return b"".join(chunks)


# Separate router, same prefix, deliberately WITHOUT the router-level
# Depends(get_current_user) gate above -- EventSource can't send an Authorization
# header, so its one route (pipeline_events) authenticates via CurrentUserFromQueryToken
# instead, applied per-route rather than at the router level.
sse_router = APIRouter(prefix="/pipeline", tags=["pipeline"])


@router.post("/warmup", status_code=HTTPStatus.NO_CONTENT)
async def pipeline_warmup() -> None:
    """Unload the chat LLM so pipeline models have VRAM headroom."""
    await build_default_residency().reserve_for_pipeline()


@router.post("/ingest", status_code=202)
async def ingest(
    file: UploadFile,
    background_tasks: BackgroundTasks,
    pipeline: Annotated[PipelineService, Depends(get_pipeline_service)],
) -> IngestResponse:
    filename = file.filename or "unknown"
    file_bytes = await _read_bounded(file)
    job_id = await pipeline.start(background_tasks, filename, file_bytes)
    return IngestResponse(job_id=job_id)


@router.post("/ingest-bulk", status_code=202)
async def ingest_bulk(
    files: list[UploadFile],
    background_tasks: BackgroundTasks,
    pipeline: Annotated[PipelineService, Depends(get_pipeline_service)],
) -> BulkIngestResponse:
    max_files = Settings.ingest_max_bulk_files
    if len(files) > max_files:
        raise HTTPException(
            status_code=HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
            detail=f"Cannot ingest more than {max_files} files in one request",
        )
    job_ids = []
    for file in files:
        filename = file.filename or "unknown"
        file_bytes = await _read_bounded(file)
        job_ids.append(await pipeline.start(background_tasks, filename, file_bytes))
    return BulkIngestResponse(job_ids=job_ids)


@router.get("/review-queue")
async def review_queue(
    job_service: Annotated[JobService, Depends(get_job_service)],
) -> list[ReviewQueueItem]:
    queue = await job_service.list_review_queue()
    return [
        ReviewQueueItem(
            job_id=job.job_id,
            filename=job.filename,
            status=job.status,
            rejection_reason=job.rejection_reason,
            created_at=job.created_at,
            document_steps=[DocumentStepSchema.from_model(s) for s in steps],
        )
        for job, steps in queue
    ]


@router.get("/jobs")
async def list_jobs(
    job_repo: Annotated[IJobRepository, Depends(get_job_repo)],
    status: str = "running",
) -> list[JobSummary]:
    all_jobs = await job_repo.list_all()
    if status == "running":
        jobs = [j for j in all_jobs if j.status in {"queued", "processing"}]
    else:
        jobs = all_jobs
    return [
        JobSummary(
            job_id=j.job_id,
            filename=j.filename,
            status=j.status,
            created_at=j.created_at,
            updated_at=j.updated_at,
        )
        for j in jobs
    ]


@router.get("/jobs/{job_id}/timeline")
async def job_timeline(
    job_id: str,
    job_repo: Annotated[IJobRepository, Depends(get_job_repo)],
    document_steps_repo: Annotated[IDocumentStepsRepository, Depends(get_document_steps_repo)],
    audit_repo: Annotated[IAuditRepository, Depends(get_audit_repo)],
) -> list[TimelineEntry]:
    if await job_repo.find_by_job_id(job_id) is None:
        raise JobNotFoundError(job_id)

    steps = await document_steps_repo.steps_for_job(job_id)
    audit_records = await audit_repo.list_for_job(job_id)

    entries = [
        TimelineEntry(
            node=s.node,
            status=s.status,
            passed=s.passed,
            detail=s.detail,
            timestamp=s.timestamp,
            duration_ms=s.duration_ms,
        )
        for s in steps
    ] + [
        TimelineEntry(
            node=a.node,
            status=a.event,
            passed=None,
            detail=a.detail,
            timestamp=a.timestamp,
            duration_ms=a.duration_ms,
        )
        for a in audit_records
    ]
    entries.sort(key=lambda e: e.timestamp)
    return entries


@sse_router.get("/{job_id}/events")
@inject
async def pipeline_events(
    job_id: str,
    current_user: CurrentUserFromQueryToken,
    job_service: Annotated[JobService, Depends(get_job_service)],
    broadcaster: Annotated[EventBroadcaster, Depends(Provide[Container.broadcaster])],
) -> StreamingResponse:
    del current_user  # only used to enforce authentication
    if await job_service.get_job(job_id) is None:
        raise JobNotFoundError(job_id)

    async def _stream() -> AsyncGenerator[str, None]:
        try:
            async for event in broadcaster.subscribe(job_id):
                yield event.to_sse()
        finally:
            await broadcaster.close(job_id)

    return StreamingResponse(_stream(), media_type="text/event-stream")


@router.delete("/jobs/{job_id}", status_code=HTTPStatus.NO_CONTENT)
async def discard_job(
    job_id: str,
    job_repo: Annotated[IJobRepository, Depends(get_job_repo)],
) -> None:
    job = await job_repo.find_by_job_id(job_id)
    if job is None:
        raise JobNotFoundError(job_id)
    if job.status not in {"queued", "failed"}:
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT,
            detail=f"Cannot discard a job in '{job.status}' state.",
        )
    await job_repo.delete(job_id)


@router.post("/{job_id}/decision")
async def submit_decision(
    job_id: str,
    body: DecisionRequest,
    current_user: CurrentUser,
    job_service: Annotated[JobService, Depends(get_job_service)],
) -> None:
    await job_service.submit_decision(
        job_id, decided_by=current_user.email, decision=body.decision, notes=body.notes
    )
