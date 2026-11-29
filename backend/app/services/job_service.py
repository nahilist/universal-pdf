import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
import uuid
from typing import Dict, Optional

from app.core.config import settings
from app.core.exceptions import JobNotFoundError
from app.core.logging import logger
from app.schemas.job import JobCreate, JobListResponse, JobResponse, JobStatus


class JobService:
    """Run jobs with durable state for the current single-process deployment."""

    def __init__(self) -> None:
        self._jobs: Dict[str, JobResponse] = {}
        self._executor = ThreadPoolExecutor(
            max_workers=2, thread_name_prefix="pdf-translation"
        )
        self._lock = RLock()
        self._storage_dir = Path(settings.job_storage_dir).resolve()
        self._storage_dir.mkdir(parents=True, exist_ok=True)
        self._recover_jobs()

    def _job_dir(self, job_id: str) -> Path:
        return self._storage_dir / job_id

    def _metadata_path(self, job_id: str) -> Path:
        return self._job_dir(job_id) / "job.json"

    def _source_path(self, job_id: str) -> Path:
        return self._job_dir(job_id) / "source.pdf"

    def _output_path(self, job_id: str) -> Path:
        return self._job_dir(job_id) / "translated.pdf"

    def _persist_job(self, job: JobResponse) -> None:
        job_dir = self._job_dir(job.id)
        job_dir.mkdir(parents=True, exist_ok=True)
        destination = self._metadata_path(job.id)
        temporary = destination.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(job.model_dump(mode="json"), ensure_ascii=False),
            encoding="utf-8",
        )
        os.replace(temporary, destination)

    def _persist_bytes(self, destination: Path, content: bytes) -> None:
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_suffix(destination.suffix + ".tmp")
        temporary.write_bytes(content)
        os.replace(temporary, destination)

    def _recover_jobs(self) -> None:
        resumable: list[tuple[str, bytes, str, str]] = []
        for metadata_path in self._storage_dir.glob("*/job.json"):
            try:
                job = JobResponse.model_validate_json(
                    metadata_path.read_text(encoding="utf-8")
                )
                self._jobs[job.id] = job
                if job.status == JobStatus.COMPLETED:
                    if not self._output_path(job.id).is_file():
                        job.status = JobStatus.FAILED
                        job.error_message = "The translated file is missing. Please start the job again."
                        self._persist_job(job)
                    continue
                if job.status == JobStatus.FAILED:
                    continue
                source_path = self._source_path(job.id)
                if source_path.is_file():
                    job.status = JobStatus.PENDING
                    job.error_message = None
                    self._persist_job(job)
                    resumable.append(
                        (
                            job.id,
                            source_path.read_bytes(),
                            job.source_language,
                            job.target_language,
                        )
                    )
                else:
                    job.status = JobStatus.FAILED
                    job.error_message = (
                        "The source file is missing. Please upload it again."
                    )
                    self._persist_job(job)
            except Exception as exc:
                logger.warning(
                    "Could not recover job metadata from %s: %s", metadata_path, exc
                )

        for job_id, content, source, target in resumable:
            self._executor.submit(self._process_job, job_id, content, source, target)

    def _delete_job_files(self, job_id: str) -> None:
        job_dir = self._job_dir(job_id)
        filenames = (
            "job.json",
            "job.tmp",
            "source.pdf",
            "source.pdf.tmp",
            "translated.pdf",
            "translated.pdf.tmp",
        )
        for filename in filenames:
            path = job_dir / filename
            if path.is_file():
                path.unlink()
        if job_dir.is_dir():
            try:
                job_dir.rmdir()
            except OSError:
                logger.warning(
                    "Job directory %s contains unexpected files; leaving it in place",
                    job_dir,
                )

    def _evict_oldest_job(self) -> None:
        if not self._jobs:
            return
        oldest = min(self._jobs.values(), key=lambda item: item.created_at)
        self._jobs.pop(oldest.id, None)
        self._delete_job_files(oldest.id)

    def create_job(self, data: JobCreate, user_id: Optional[str] = None) -> JobResponse:
        from app.api.v1.files import uploaded_files

        job_id = str(uuid.uuid4())
        content = uploaded_files.pop(data.file_id, None) if data.file_id else None
        if content is None:
            raise JobNotFoundError(
                "The uploaded PDF was not found. Please upload it again."
            )
        job = JobResponse(
            id=job_id,
            filename=data.filename,
            source_language=data.source_language,
            target_language=data.target_language,
            status=JobStatus.PENDING,
            progress=5,
            created_at=datetime.now(timezone.utc),
            user_id=user_id,
        )
        with self._lock:
            while len(self._jobs) >= settings.job_retention_count:
                self._evict_oldest_job()
            self._jobs[job_id] = job
            self._persist_bytes(self._source_path(job_id), content)
            self._persist_job(job)
        self._executor.submit(
            self._process_job,
            job_id,
            content,
            data.source_language,
            data.target_language,
        )
        return job

    def _process_job(
        self, job_id: str, content: bytes, source: str, target: str
    ) -> None:
        from app.translation.engine import translation_engine

        def update_progress(progress: int) -> None:
            with self._lock:
                job = self._jobs.get(job_id)
                if job:
                    job.progress = progress
                    job.status = (
                        JobStatus.TRANSLATING
                        if progress < 85
                        else JobStatus.RECONSTRUCTING
                    )
                    self._persist_job(job)

        try:
            with self._lock:
                job = self._jobs.get(job_id)
                if job is None:
                    return
                job.status = JobStatus.PROCESSING
                job.progress = 10
                self._persist_job(job)
            translated = translation_engine.translate_pdf(
                content, source, target, update_progress
            )
            with self._lock:
                job = self._jobs.get(job_id)
                if job is None:
                    return
                self._persist_bytes(self._output_path(job_id), translated)
                job.status = JobStatus.COMPLETED
                job.progress = 100
                job.completed_at = datetime.now(timezone.utc)
                job.download_url = f"/api/v1/jobs/{job_id}/download"
                job.error_message = None
                self._persist_job(job)
                source_path = self._source_path(job_id)
                if source_path.is_file():
                    source_path.unlink()
        except Exception as exc:
            logger.exception("Translation job %s failed", job_id, exc_info=exc)
            with self._lock:
                failed_job = self._jobs.get(job_id)
                if failed_job:
                    failed_job.status = JobStatus.FAILED
                    failed_job.error_message = str(exc)
                    failed_job.completed_at = datetime.now(timezone.utc)
                    self._persist_job(failed_job)

    def get_translated_file(self, job_id: str) -> bytes:
        job = self.get_job(job_id)
        output_path = self._output_path(job_id)
        if job.status != JobStatus.COMPLETED or not output_path.is_file():
            raise JobNotFoundError("No translated PDF is available for this job.")
        return output_path.read_bytes()

    def get_job(self, job_id: str) -> JobResponse:
        with self._lock:
            if job_id not in self._jobs:
                raise JobNotFoundError(f"Job with ID {job_id} not found.")
            return self._jobs[job_id]

    def list_jobs(self, user_id: Optional[str] = None) -> JobListResponse:
        with self._lock:
            if user_id:
                jobs = [job for job in self._jobs.values() if job.user_id == user_id]
            else:
                jobs = list(self._jobs.values())
            jobs.sort(key=lambda item: item.created_at, reverse=True)
            return JobListResponse(jobs=jobs, total=len(jobs))

    def cancel_job(self, job_id: str) -> bool:
        with self._lock:
            if job_id not in self._jobs:
                raise JobNotFoundError(f"Job with ID {job_id} not found.")
            del self._jobs[job_id]
            self._delete_job_files(job_id)
            return True


job_service = JobService()
