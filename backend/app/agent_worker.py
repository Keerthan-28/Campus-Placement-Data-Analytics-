import argparse
import json
import logging
import os
import signal
import socket
import threading
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID, uuid4

from langgraph.types import Command
from sqlalchemy import and_, func, or_, select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from .agent_orchestrator import AgentOrchestrator
from .data_ingestion import DataIngestionError
from .database import database_ready, get_database_url, get_engine
from .llm_service import LLMServiceError
from .models import (
    AuditLog,
    ProcessingJob,
    UploadedFile,
    WorkflowExecution,
)


_LOGGER = logging.getLogger("campus_placement.agent_worker")


class StructuredLogFormatter(logging.Formatter):
    _standard_fields = set(logging.makeLogRecord({}).__dict__)

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "timestamp": datetime.fromtimestamp(
                record.created, timezone.utc
            ).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "event": record.getMessage(),
        }
        payload.update(
            {
                key: value
                for key, value in record.__dict__.items()
                if key not in self._standard_fields and not key.startswith("_")
            }
        )
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str, separators=(",", ":"))


@dataclass(frozen=True)
class WorkerSettings:
    poll_interval_seconds: float = 2
    lease_seconds: int = 900
    concurrency: int = 1
    retry_base_seconds: int = 5

    @classmethod
    def from_env(cls) -> "WorkerSettings":
        settings = cls(
            poll_interval_seconds=float(
                os.getenv("AGENT_WORKER_POLL_INTERVAL_SECONDS", "2")
            ),
            lease_seconds=int(os.getenv("AGENT_WORKER_LEASE_SECONDS", "900")),
            concurrency=int(os.getenv("AGENT_WORKER_CONCURRENCY", "1")),
            retry_base_seconds=int(
                os.getenv("AGENT_WORKER_RETRY_BASE_SECONDS", "5")
            ),
        )
        if not 0.2 <= settings.poll_interval_seconds <= 60:
            raise ValueError(
                "AGENT_WORKER_POLL_INTERVAL_SECONDS must be between 0.2 and 60"
            )
        if not 30 <= settings.lease_seconds <= 7200:
            raise ValueError("AGENT_WORKER_LEASE_SECONDS must be between 30 and 7200")
        if not 1 <= settings.concurrency <= 8:
            raise ValueError("AGENT_WORKER_CONCURRENCY must be between 1 and 8")
        if not 1 <= settings.retry_base_seconds <= 300:
            raise ValueError(
                "AGENT_WORKER_RETRY_BASE_SECONDS must be between 1 and 300"
            )
        return settings


@dataclass(frozen=True)
class ClaimedJob:
    job_id: UUID
    upload_id: UUID
    workflow_id: UUID
    resume_action: dict[str, Any] | None


class DurableAgentWorker:
    def __init__(
        self,
        orchestrator: AgentOrchestrator,
        *,
        engine: Engine | None = None,
        settings: WorkerSettings | None = None,
    ):
        self.engine = engine or get_engine()
        self.session_factory = sessionmaker(
            bind=self.engine, expire_on_commit=False
        )
        self.orchestrator = orchestrator
        self.settings = settings or WorkerSettings.from_env()
        self.worker_id = (
            f"{socket.gethostname()}:{os.getpid()}:{uuid4().hex[:12]}"
        )

    def claim_next_job(self) -> ClaimedJob | None:
        now = datetime.now(timezone.utc)
        stale_before = now - timedelta(seconds=self.settings.lease_seconds)
        eligible = or_(
            and_(
                ProcessingJob.status == "queued",
                ProcessingJob.available_at <= now,
            ),
            and_(
                ProcessingJob.status == "processing",
                ProcessingJob.locked_at.is_not(None),
                ProcessingJob.locked_at < stale_before,
            ),
        )
        with self.session_factory.begin() as session:
            job = session.scalar(
                select(ProcessingJob)
                .where(
                    ProcessingJob.job_type == "process_upload",
                    eligible,
                )
                .order_by(ProcessingJob.available_at, ProcessingJob.created_at)
                .with_for_update(skip_locked=True)
                .limit(1)
            )
            if job is None:
                return None

            upload = session.get(UploadedFile, job.uploaded_file_id)
            if upload is None:
                job.status = "failed"
                job.last_error = "The uploaded file no longer exists"
                job.locked_at = None
                job.locked_by = None
                return None

            workflow = session.scalar(
                select(WorkflowExecution)
                .where(WorkflowExecution.uploaded_file_id == upload.id)
                .with_for_update()
            )
            if workflow is None:
                workflow = WorkflowExecution(
                    workflow_name="placement_dataset_ingestion",
                    idempotency_key=f"upload:{upload.id.hex}",
                    uploaded_file_id=upload.id,
                    status="queued",
                    current_stage="queued",
                    triggered_by_user_id=upload.owner_user_id,
                )
                session.add(workflow)
                session.flush()

            payload = dict(job.payload or {})
            resume_action = payload.get("resume_action")
            previous_status = job.status
            job.status = "processing"
            if resume_action is None or previous_status == "processing":
                job.attempt_count += 1
            job.locked_at = now
            job.locked_by = self.worker_id
            job.last_error = None
            job.payload = {**payload, "workflow_id": str(workflow.id)}
            upload.status = "processing"
            workflow.status = "running"
            workflow.current_stage = workflow.current_stage or "dataset_inspection"
            workflow.retry_count = max(
                workflow.retry_count,
                job.attempt_count - 1,
            )
            if workflow.started_at is None:
                workflow.started_at = now
            workflow.error_details = {}
            workflow.error_message = None
            session.add(
                AuditLog(
                    actor_user_id=workflow.triggered_by_user_id,
                    action=(
                        "workflow.resumed"
                        if resume_action is not None
                        else "workflow.started"
                    ),
                    entity_type="workflow_execution",
                    entity_id=workflow.id,
                    details={
                        "uploaded_file_id": str(upload.id),
                        "attempt": job.attempt_count,
                    },
                )
            )
            return ClaimedJob(
                job_id=job.id,
                upload_id=upload.id,
                workflow_id=workflow.id,
                resume_action=resume_action if isinstance(resume_action, dict) else None,
            )

    def run_once(self) -> bool:
        claimed = self.claim_next_job()
        if claimed is None:
            return False
        self._process_claimed_job(claimed)
        return True

    def run_forever(self, stop_event: threading.Event) -> None:
        active: set[Future[None]] = set()
        with ThreadPoolExecutor(
            max_workers=self.settings.concurrency,
            thread_name_prefix="agent-workflow",
        ) as executor:
            while not stop_event.is_set():
                while (
                    not stop_event.is_set()
                    and len(active) < self.settings.concurrency
                ):
                    claimed = self.claim_next_job()
                    if claimed is None:
                        break
                    active.add(executor.submit(self._process_claimed_job, claimed))

                if active:
                    completed, active = wait(
                        active,
                        timeout=self.settings.poll_interval_seconds,
                        return_when=FIRST_COMPLETED,
                    )
                    for future in completed:
                        future.result()
                else:
                    stop_event.wait(self.settings.poll_interval_seconds)

    def _process_claimed_job(self, claimed: ClaimedJob) -> None:
        heartbeat_stop = threading.Event()
        heartbeat = threading.Thread(
            target=self._heartbeat,
            args=(claimed.job_id, heartbeat_stop),
            name=f"heartbeat-{claimed.job_id.hex[:8]}",
            daemon=True,
        )
        heartbeat.start()
        config = self.orchestrator.config(claimed.workflow_id)
        try:
            snapshot = self.orchestrator.graph.get_state(config)
            if snapshot.values:
                if claimed.resume_action is not None and snapshot.interrupts:
                    result = self.orchestrator.graph.invoke(
                        Command(resume=claimed.resume_action), config
                    )
                elif "human_clarification" in snapshot.next:
                    self._mark_waiting_for_review(claimed)
                    return
                elif snapshot.next:
                    result = self.orchestrator.graph.invoke(None, config)
                else:
                    result = snapshot.values
            else:
                with self.session_factory() as session:
                    workflow = session.get(WorkflowExecution, claimed.workflow_id)
                    upload = session.get(UploadedFile, claimed.upload_id)
                    if workflow is None or upload is None:
                        raise RuntimeError("The workflow or upload no longer exists")
                    initial = self.orchestrator.initial_state(workflow, upload)
                result = self.orchestrator.graph.invoke(initial, config)

            final_snapshot = self.orchestrator.graph.get_state(config)
            if "human_clarification" in final_snapshot.next:
                self._mark_waiting_for_review(claimed)
                return
            if final_snapshot.next:
                raise RuntimeError(
                    "The workflow stopped before reaching a terminal state"
                )
            state = dict(final_snapshot.values or result)
            if state.get("execution_status") == "failed":
                self._mark_terminal_failure(
                    claimed,
                    state.get("error_details", {}).get(
                        "message", "The dataset could not be processed"
                    ),
                    error_code=state.get("error_details", {}).get(
                        "code", "workflow_failed"
                    ),
                )
                return

            self.orchestrator.finalize(state)
            self._mark_completed(claimed)
        except DataIngestionError as error:
            self._mark_terminal_failure(
                claimed, str(error), error_code="dataset_ingestion_failed"
            )
        except Exception as error:
            _LOGGER.exception(
                "workflow_execution_failed",
                extra={
                    "workflow_id": str(claimed.workflow_id),
                    "upload_id": str(claimed.upload_id),
                    "error_type": type(error).__name__,
                },
            )
            self._schedule_retry(claimed, error)
        finally:
            heartbeat_stop.set()
            heartbeat.join(timeout=2)

    def _heartbeat(self, job_id: UUID, stop_event: threading.Event) -> None:
        interval = max(5, self.settings.lease_seconds // 3)
        while not stop_event.wait(interval):
            try:
                with self.session_factory.begin() as session:
                    job = session.scalar(
                        select(ProcessingJob)
                        .where(
                            ProcessingJob.id == job_id,
                            ProcessingJob.status == "processing",
                            ProcessingJob.locked_by == self.worker_id,
                        )
                        .with_for_update()
                    )
                    if job is None:
                        return
                    job.locked_at = datetime.now(timezone.utc)
            except SQLAlchemyError:
                _LOGGER.exception(
                    "workflow_lease_heartbeat_failed",
                    extra={"job_id": str(job_id)},
                )

    def _mark_waiting_for_review(self, claimed: ClaimedJob) -> None:
        with self.session_factory.begin() as session:
            job = session.scalar(
                select(ProcessingJob)
                .where(ProcessingJob.id == claimed.job_id)
                .with_for_update()
            )
            workflow = session.scalar(
                select(WorkflowExecution)
                .where(WorkflowExecution.id == claimed.workflow_id)
                .with_for_update()
            )
            if job is None or workflow is None:
                raise RuntimeError("The workflow job disappeared while pausing")
            payload = dict(job.payload or {})
            payload.pop("resume_action", None)
            job.payload = payload
            job.status = "waiting_review"
            job.locked_at = None
            job.locked_by = None
            upload = session.get(UploadedFile, claimed.upload_id)
            if upload is not None:
                upload.status = "requires_review"
            workflow.status = "awaiting_clarification"
            workflow.current_stage = "human_clarification"
            workflow.output_data = {
                **(workflow.output_data or {}),
                "progress_percent": (workflow.output_data or {}).get(
                    "progress_percent", 0
                ),
            }
            _LOGGER.info(
                "workflow_waiting_for_review",
                extra={
                    "workflow_id": str(claimed.workflow_id),
                    "upload_id": str(claimed.upload_id),
                },
            )

    def _mark_completed(self, claimed: ClaimedJob) -> None:
        with self.session_factory.begin() as session:
            job = session.scalar(
                select(ProcessingJob)
                .where(ProcessingJob.id == claimed.job_id)
                .with_for_update()
            )
            if job is None:
                raise RuntimeError("The workflow job disappeared before completion")
            job.status = "completed"
            job.locked_at = None
            job.locked_by = None
            job.last_error = None
            payload = dict(job.payload or {})
            payload.pop("resume_action", None)
            job.payload = payload
            _LOGGER.info(
                "workflow_completed",
                extra={
                    "workflow_id": str(claimed.workflow_id),
                    "upload_id": str(claimed.upload_id),
                },
            )

    def _schedule_retry(self, claimed: ClaimedJob, error: Exception) -> None:
        with self.session_factory.begin() as session:
            job = session.scalar(
                select(ProcessingJob)
                .where(ProcessingJob.id == claimed.job_id)
                .with_for_update()
            )
            workflow = session.scalar(
                select(WorkflowExecution)
                .where(WorkflowExecution.id == claimed.workflow_id)
                .with_for_update()
            )
            upload = session.get(UploadedFile, claimed.upload_id)
            if job is None or workflow is None or upload is None:
                raise RuntimeError("The workflow records disappeared during retry")
            error_details = {
                "code": type(error).__name__,
                "message": str(error)[:500],
            }
            if claimed.resume_action is not None:
                job.attempt_count += 1
            workflow.retry_count = job.attempt_count
            workflow.error_details = error_details
            workflow.error_message = error_details["message"]
            if job.attempt_count < job.max_attempts:
                delay = min(
                    self.settings.retry_base_seconds
                    * 2 ** max(0, job.attempt_count - 1),
                    300,
                )
                job.status = "queued"
                job.available_at = datetime.now(timezone.utc) + timedelta(
                    seconds=delay
                )
                workflow.status = "queued"
                upload.status = "queued"
                _LOGGER.warning(
                    "workflow_retry_scheduled",
                    extra={
                        "workflow_id": str(claimed.workflow_id),
                        "attempt": job.attempt_count,
                        "retry_in_seconds": delay,
                        "error_type": type(error).__name__,
                    },
                )
            else:
                job.status = "failed"
                job.last_error = error_details["message"]
                workflow.status = "failed"
                workflow.finished_at = datetime.now(timezone.utc)
                upload.status = "failed"
                upload.error_message = error_details["message"]
                session.add(
                    AuditLog(
                        actor_user_id=workflow.triggered_by_user_id,
                        action="workflow.failed",
                        entity_type="workflow_execution",
                        entity_id=workflow.id,
                        details={"error_code": error_details["code"]},
                    )
                )
            job.locked_at = None
            job.locked_by = None

    def _mark_terminal_failure(
        self,
        claimed: ClaimedJob,
        message: str,
        *,
        error_code: str,
    ) -> None:
        message = message[:500]
        with self.session_factory.begin() as session:
            job = session.scalar(
                select(ProcessingJob)
                .where(ProcessingJob.id == claimed.job_id)
                .with_for_update()
            )
            workflow = session.scalar(
                select(WorkflowExecution)
                .where(WorkflowExecution.id == claimed.workflow_id)
                .with_for_update()
            )
            upload = session.get(UploadedFile, claimed.upload_id)
            if job is None or workflow is None or upload is None:
                raise RuntimeError("The workflow records disappeared on failure")
            job.status = "failed"
            job.last_error = message
            job.locked_at = None
            job.locked_by = None
            workflow.status = "failed"
            workflow.error_details = {"code": error_code, "message": message}
            workflow.error_message = message
            workflow.finished_at = datetime.now(timezone.utc)
            upload.status = "failed"
            upload.error_message = message
            session.add(
                AuditLog(
                    actor_user_id=workflow.triggered_by_user_id,
                    action="workflow.failed",
                    entity_type="workflow_execution",
                    entity_id=workflow.id,
                    details={"error_code": error_code},
                )
            )


def _checkpoint_connection_string() -> str:
    url = get_database_url().set(drivername="postgresql")
    return url.render_as_string(hide_password=False)


def _run_healthcheck() -> int:
    return 0 if database_ready() else 1


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--healthcheck", action="store_true")
    args = parser.parse_args()
    handler = logging.StreamHandler()
    handler.setFormatter(StructuredLogFormatter())
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        handlers=[handler],
    )
    if args.healthcheck:
        raise SystemExit(_run_healthcheck())

    from langgraph.checkpoint.postgres import PostgresSaver

    settings = WorkerSettings.from_env()
    stop_event = threading.Event()
    signal.signal(signal.SIGTERM, lambda _signum, _frame: stop_event.set())
    signal.signal(signal.SIGINT, lambda _signum, _frame: stop_event.set())
    with PostgresSaver.from_conn_string(_checkpoint_connection_string()) as saver:
        saver.setup()
        orchestrator = AgentOrchestrator(saver)
        worker = DurableAgentWorker(orchestrator, settings=settings)
        _LOGGER.info(
            "agent_worker_started",
            extra={
                "worker_id": worker.worker_id,
                "concurrency": settings.concurrency,
            },
        )
        worker.run_forever(stop_event)


if __name__ == "__main__":
    main()
