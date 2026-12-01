"""
LOCKMATE — FastAPI Backend for Frontend Integration

Provides REST API endpoints for file upload, pipeline processing,
job status, and result retrieval.

Deployment Security Note:
    By default, this server binds to 127.0.0.1:8000 for local offline use
    without built-in user authentication. Before exposing this API on any
    non-loopback interface or public network, place it behind an
    authenticated reverse proxy (TLS + bearer token / OAuth2 / mTLS) and
    enforce per-client rate limiting so `/api/process` and `/api/runs/*`
    are never publicly accessible unauthenticated.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import uuid
import zipfile
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel
from starlette.background import BackgroundTask

# Ensure we can import secret_wards
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from secret_wards.exceptions import LockmateError
from secret_wards.pipeline.full import run_pipeline
from secret_wards.security.safe_logging import LogSanitizer
from secret_wards.utils.logging import get_logger_adapter, setup_logging
from secret_wards.utils.metrics import ProcessingMetricsCollector

logger = get_logger_adapter("api.server")
_log_sanitizer = LogSanitizer()

# =============================================================================
# Configuration Helpers
# =============================================================================

SUPPORTED_EXTENSIONS = {".csv", ".tsv", ".json", ".txt", ".jsonl"}
UPLOAD_CHUNK_SIZE = 64 * 1024  # 64 KB streaming chunks
MANAGED_RUN_MARKER = ".lockmate_job"
_SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
    "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
}


def get_runs_base_dir() -> Path:
    """Return base directory for API job artifacts."""
    return Path(os.environ.get("LOCKMATE_RUNS_DIR", str(PROJECT_ROOT / "frontend_runs"))).resolve()


def get_max_file_size() -> int:
    """Return per-file upload limit in bytes (default 100 MB)."""
    return int(os.environ.get("LOCKMATE_MAX_FILE_SIZE_BYTES", str(100 * 1024 * 1024)))


def get_max_total_size() -> int:
    """Return total upload limit per job in bytes (default 2 GB)."""
    return int(os.environ.get("LOCKMATE_MAX_TOTAL_SIZE_BYTES", str(2 * 1024 * 1024 * 1024)))


def get_retention_seconds() -> int:
    """Return retention TTL for completed/failed jobs in seconds (default 24h)."""
    return int(os.environ.get("LOCKMATE_RETENTION_SECONDS", "86400"))


def get_cors_origins() -> List[str]:
    """Return explicit allowed frontend origins (never wildcard with credentials)."""
    raw = os.environ.get(
        "LOCKMATE_CORS_ORIGINS",
        "http://localhost:5173,http://127.0.0.1:5173",
    )
    origins = [o.strip() for o in raw.split(",") if o.strip() and o.strip() != "*"]
    return origins or ["http://localhost:5173", "http://127.0.0.1:5173"]


def _sanitize_error_text(message: str) -> str:
    """Scrub potential PII/secrets from error messages returned to clients."""
    if not message:
        return "Internal processing error"
    sanitized = str(_log_sanitizer.sanitize(message))
    return sanitized[:200]


def _remove_file_quietly(path: Path) -> None:
    """Delete a temporary file; note OS unlink does not guarantee SSD physical erasure."""
    try:
        if path.exists():
            path.unlink()
    except OSError:
        pass


def _remove_dir_quietly(path: Path) -> None:
    """Delete a directory tree; note OS removal does not guarantee SSD physical erasure."""
    try:
        if path.exists():
            shutil.rmtree(path, ignore_errors=True)
    except OSError:
        pass


# =============================================================================
# Job Management
# =============================================================================

@dataclass
class JobStatus:
    """Status of a processing job."""
    job_id: str
    status: str  # pending, running, completed, failed
    stage: str = "initializing"
    progress: Dict[str, Any] = field(default_factory=dict)
    error: Optional[str] = None
    input_files: List[Dict[str, Any]] = field(default_factory=list)
    output_dir: Optional[str] = None
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    started_at: Optional[str] = None
    completed_at: Optional[str] = None


jobs: Dict[str, JobStatus] = {}
jobs_lock = threading.Lock()

cancellation_flags: Dict[str, bool] = {}
cancellation_lock = threading.Lock()


def is_cancelled(job_id: str) -> bool:
    with cancellation_lock:
        return cancellation_flags.get(job_id, False)


def set_cancelled(job_id: str, value: bool = True) -> None:
    with cancellation_lock:
        cancellation_flags[job_id] = value


def get_job(job_id: str) -> Optional[JobStatus]:
    with jobs_lock:
        return jobs.get(job_id)


def set_job(job: JobStatus) -> None:
    with jobs_lock:
        jobs[job.job_id] = job


def list_jobs() -> List[JobStatus]:
    with jobs_lock:
        return list(jobs.values())


def cleanup_expired_runs(
    max_age_seconds: Optional[int] = None,
    now: Optional[float] = None,
) -> int:
    """
    Remove expired completed/failed job directories and orphaned run folders.

    Active jobs ('pending' or 'running') are never deleted.
    Note: Filesystem deletion removes directory entries; it does not claim
    secure physical erasure on SSD/wear-leveling storage.
    """
    ttl = get_retention_seconds() if max_age_seconds is None else max_age_seconds
    if ttl < 0:
        return 0

    current_ts = time.time() if now is None else now
    runs_base = get_runs_base_dir()
    removed = 0
    active_job_dirs: set[Path] = set()
    expired_ids: List[tuple[str, Optional[Path]]] = []

    with jobs_lock:
        for job_id, job in list(jobs.items()):
            if job.status in ("pending", "running"):
                if job.output_dir:
                    active_job_dirs.add(Path(job.output_dir).resolve())
                active_job_dirs.add((runs_base / job_id).resolve())
                continue

            ts_str = job.completed_at or job.created_at
            try:
                dt = datetime.fromisoformat(ts_str)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                age = current_ts - dt.timestamp()
            except Exception:
                age = ttl + 1

            if age >= ttl:
                job_dir = Path(job.output_dir).resolve() if job.output_dir else (runs_base / job_id).resolve()
                expired_ids.append((job_id, job_dir))

        for job_id, _ in expired_ids:
            jobs.pop(job_id, None)

    for job_id, job_dir in expired_ids:
        if job_dir is not None:
            _remove_dir_quietly(job_dir)
        removed += 1
        logger.info("expired_job_cleaned", job_id=job_id)

    # Sweep orphaned run directories on disk that are not active
    if runs_base.exists():
        for entry in runs_base.iterdir():
            if not entry.is_dir():
                continue
            resolved = entry.resolve()
            if resolved in active_job_dirs:
                continue
            with jobs_lock:
                tracked = entry.name in jobs
            if not tracked:
                if not (resolved / MANAGED_RUN_MARKER).is_file():
                    continue
                try:
                    age = current_ts - entry.stat().st_mtime
                except OSError:
                    continue
                if age >= ttl:
                    _remove_dir_quietly(resolved)
                    removed += 1

    return removed


# =============================================================================
# Secret & Path Validation
# =============================================================================

def validate_environment() -> bytes:
    """
    Validate and return RAKSHA_SECRET from environment.

    Never falls back to a hardcoded secret and never logs or exposes the secret.
    """
    secret_env = os.environ.get("RAKSHA_SECRET")
    if not secret_env or not secret_env.strip():
        raise LockmateError(
            "RAKSHA_SECRET environment variable is required (>=32 bytes, base64 or hex)."
        )

    secret_str = secret_env.strip()
    secret_bytes: Optional[bytes] = None

    # Try strict base64 first, then hex
    try:
        secret_bytes = base64.b64decode(secret_str, validate=True)
    except Exception:
        try:
            secret_bytes = bytes.fromhex(secret_str)
        except Exception:
            secret_bytes = None

    if secret_bytes is None:
        raise LockmateError(
            "RAKSHA_SECRET must be a valid base64 or hex encoded string."
        )

    if len(secret_bytes) < 32:
        raise LockmateError(
            f"RAKSHA_SECRET must be at least 32 bytes (got {len(secret_bytes)} bytes)."
        )

    return secret_bytes


def sanitize_upload_filename(raw_filename: Optional[str]) -> str:
    """
    Validate and sanitize a client-supplied upload filename.

    Rejects empty/whitespace-only names, null bytes and control characters,
    absolute paths, drive prefixes, path separators, traversal sequences,
    Windows reserved device names, trailing dots/spaces, and unsupported extensions.
    """
    if not raw_filename or not raw_filename.strip():
        raise HTTPException(status_code=400, detail="Missing upload filename")

    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_filename):
        raise HTTPException(status_code=400, detail="Invalid control characters in filename")

    if raw_filename != raw_filename.strip() or raw_filename.endswith((".", " ")):
        raise HTTPException(status_code=400, detail="Unsafe leading or trailing whitespace/dot in filename")

    # Reject any directory components, Windows/POSIX separators, or drive letters
    if "/" in raw_filename or "\\" in raw_filename or ":" in raw_filename or ".." in raw_filename:
        raise HTTPException(status_code=400, detail="Unsafe filename path components are not allowed")

    candidate = raw_filename
    if candidate in (".", "..") or candidate.startswith("."):
        raise HTTPException(status_code=400, detail="Invalid filename")

    ext = Path(candidate).suffix.lower()
    if ext not in SUPPORTED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file format: {ext or 'none'}. Supported: {', '.join(sorted(SUPPORTED_EXTENSIONS))}",
        )

    stem = Path(candidate).stem
    if not stem or stem.endswith((".", " ")) or stem.upper() in _WINDOWS_RESERVED_NAMES:
        raise HTTPException(status_code=400, detail="Reserved or unsafe filename")

    safe_stem = re.sub(r"[^A-Za-z0-9._-]", "_", stem).strip("._-")
    if not safe_stem or safe_stem.upper() in _WINDOWS_RESERVED_NAMES:
        raise HTTPException(status_code=400, detail="Reserved or unsafe filename")

    safe_name = f"{safe_stem}{ext}"
    if not _SAFE_FILENAME_RE.fullmatch(safe_name):
        raise HTTPException(status_code=400, detail="Invalid filename characters")

    return safe_name


def validate_config_path(config_path_str: str) -> Path:
    """Ensure config_path resolves inside PROJECT_ROOT and exists."""
    if not config_path_str or "\x00" in config_path_str or ".." in config_path_str:
        raise HTTPException(status_code=400, detail="Invalid configuration path")

    raw = Path(config_path_str)
    candidate = raw.resolve() if raw.is_absolute() else (PROJECT_ROOT / raw).resolve()
    try:
        candidate.relative_to(PROJECT_ROOT.resolve())
    except ValueError:
        raise HTTPException(status_code=400, detail="Configuration path outside project root")

    if not candidate.exists() or not candidate.is_file():
        raise HTTPException(status_code=400, detail="Configuration file not found")

    return candidate


# =============================================================================
# Pipeline Execution
# =============================================================================

def run_pipeline_job(job_id: str, input_dir: Path, config_path: Path, output_dir: Path) -> None:
    """Background task to run the LOCKMATE pipeline."""
    job = get_job(job_id)
    if not job:
        _remove_dir_quietly(input_dir)
        return

    job.status = "running"
    job.stage = "starting"
    job.started_at = datetime.now(timezone.utc).isoformat()
    job.output_dir = str(output_dir)
    set_job(job)

    try:
        secret = validate_environment()
        output_dir.mkdir(parents=True, exist_ok=True)

        metrics = ProcessingMetricsCollector()
        original_stage = metrics.stage

        def tracking_stage(name: str):
            ctx = original_stage(name)
            original_enter = ctx.__enter__

            def wrapped_enter():
                if is_cancelled(job_id):
                    raise LockmateError("Job cancelled by user")
                result = original_enter()
                job.stage = name
                job.progress = metrics.get_totals()
                set_job(job)
                return result

            ctx.__enter__ = wrapped_enter
            return ctx

        metrics.stage = tracking_stage

        run_pipeline(
            input_dir=input_dir,
            output_dir=output_dir,
            secret=secret,
            config_path=config_path,
            metrics_collector=metrics,
        )

        if is_cancelled(job_id):
            job.status = "failed"
            job.stage = "cancelled"
            job.error = "Job cancelled by user"
            job.completed_at = datetime.now(timezone.utc).isoformat()
            set_job(job)
            _remove_dir_quietly(output_dir)
            return

        job.status = "completed"
        job.stage = "completed"
        job.progress = metrics.get_totals()
        job.completed_at = datetime.now(timezone.utc).isoformat()
        set_job(job)
        logger.info("job_completed", job_id=job_id)

    except Exception as exc:
        logger.error("job_failed", job_id=job_id, error_type=type(exc).__name__)
        job.status = "failed"
        job.stage = "cancelled" if is_cancelled(job_id) else "failed"
        job.error = "Job cancelled by user" if is_cancelled(job_id) else _sanitize_error_text(str(exc))
        job.completed_at = datetime.now(timezone.utc).isoformat()
        set_job(job)
        # Clean up partial output artifacts on failure/cancellation
        _remove_dir_quietly(output_dir)
    finally:
        set_cancelled(job_id, False)
        _remove_dir_quietly(input_dir)


# =============================================================================
# Pydantic Models
# =============================================================================

class HealthResponse(BaseModel):
    status: str
    version: str
    timestamp: str


class ProcessResponse(BaseModel):
    job_id: str
    status: str
    message: str


class JobListResponse(BaseModel):
    jobs: List[Dict[str, Any]]


class JobStatusResponse(BaseModel):
    job_id: str
    status: str
    stage: str
    progress: Dict[str, Any]
    error: Optional[str]
    input_files: List[Dict[str, Any]]
    created_at: str
    started_at: Optional[str]
    completed_at: Optional[str]


class ReportResponse(BaseModel):
    job_id: str
    report: Dict[str, Any]


# =============================================================================
# FastAPI Application
# =============================================================================

@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_logging()
    cleanup_expired_runs()
    logger.info("api_started")
    yield
    logger.info("api_shutdown")


app = FastAPI(
    title="LOCKMATE API",
    description="Offline Healthcare Privacy Firewall - API for frontend integration",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=get_cors_origins(),
    allow_credentials=True,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization"],
)


# =============================================================================
# API Endpoints
# =============================================================================

@app.get("/api/health", response_model=HealthResponse)
async def health_check():
    """Health check endpoint."""
    return HealthResponse(
        status="healthy",
        version="1.0.0",
        timestamp=datetime.now(timezone.utc).isoformat(),
    )


@app.post("/api/process", response_model=ProcessResponse)
async def process_files(
    background_tasks: BackgroundTasks,
    files: List[UploadFile] = File(...),
    config_path: str = Form(default="config/policy.yaml"),
):
    """Upload files (streamed to isolated temp storage) and start pipeline."""
    if not files:
        raise HTTPException(status_code=400, detail="No files uploaded")

    # Fail safely if server secret is missing or invalid
    try:
        validate_environment()
    except LockmateError:
        logger.error("server_secret_invalid")
        raise HTTPException(
            status_code=503,
            detail="Server encryption secret is not configured or invalid",
        )

    validated_config = validate_config_path(config_path)
    cleanup_expired_runs()

    max_file_size = get_max_file_size()
    max_total_size = get_max_total_size()

    job_id = str(uuid.uuid4())[:8]
    runs_base = get_runs_base_dir()
    job_root = (runs_base / job_id).resolve()
    input_dir = (job_root / "input").resolve()
    input_dir.mkdir(parents=True, exist_ok=True)
    (job_root / MANAGED_RUN_MARKER).touch(exist_ok=True)

    total_size = 0
    input_files_info: List[Dict[str, Any]] = []
    seen_names: set[str] = set()

    try:
        for upload in files:
            safe_name = sanitize_upload_filename(upload.filename)
            if safe_name in seen_names:
                safe_name = f"{Path(safe_name).stem}_{uuid.uuid4().hex[:6]}{Path(safe_name).suffix}"
            seen_names.add(safe_name)

            dest_path = (input_dir / safe_name).resolve()
            if dest_path.parent != input_dir:
                raise HTTPException(status_code=400, detail="Invalid upload destination")

            file_size = 0
            with dest_path.open("wb") as out_f:
                while True:
                    chunk = await upload.read(UPLOAD_CHUNK_SIZE)
                    if not chunk:
                        break
                    file_size += len(chunk)
                    if file_size > max_file_size:
                        raise HTTPException(
                            status_code=413,
                            detail=f"Uploaded file exceeds maximum size limit ({max_file_size} bytes)",
                        )
                    total_size += len(chunk)
                    if total_size > max_total_size:
                        raise HTTPException(
                            status_code=413,
                            detail=f"Total upload size exceeds maximum limit ({max_total_size} bytes)",
                        )
                    out_f.write(chunk)

            if file_size == 0:
                raise HTTPException(status_code=400, detail="Empty files are not allowed")

            input_files_info.append({
                "filename": safe_name,
                "size": file_size,
                "format": Path(safe_name).suffix.lower().lstrip("."),
            })
    except HTTPException:
        _remove_dir_quietly(job_root)
        raise
    except Exception as exc:
        _remove_dir_quietly(job_root)
        logger.error("upload_stream_failed", job_id=job_id, error_type=type(exc).__name__)
        raise HTTPException(status_code=500, detail="Failed to process uploaded files")

    job = JobStatus(
        job_id=job_id,
        status="pending",
        stage="uploading",
        input_files=input_files_info,
        output_dir=str(job_root),
    )
    set_job(job)

    background_tasks.add_task(run_pipeline_job, job_id, input_dir, validated_config, job_root)

    return ProcessResponse(
        job_id=job_id,
        status="pending",
        message=f"Uploaded {len(input_files_info)} files. Processing started.",
    )


@app.get("/api/runs", response_model=JobListResponse)
async def list_runs():
    """List all processing runs."""
    cleanup_expired_runs()
    all_jobs = list_jobs()
    all_jobs.sort(key=lambda j: j.created_at, reverse=True)

    return JobListResponse(
        jobs=[{
            "job_id": j.job_id,
            "status": j.status,
            "stage": j.stage,
            "created_at": j.created_at,
            "started_at": j.started_at,
            "completed_at": j.completed_at,
            "file_count": len(j.input_files),
            "error": j.error,
        } for j in all_jobs]
    )


@app.get("/api/runs/{job_id}", response_model=JobStatusResponse)
async def get_run_status(job_id: str):
    """Get status of a specific job."""
    job = get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    return JobStatusResponse(
        job_id=job.job_id,
        status=job.status,
        stage=job.stage,
        progress=job.progress,
        error=job.error,
        input_files=job.input_files,
        created_at=job.created_at,
        started_at=job.started_at,
        completed_at=job.completed_at,
    )


@app.get("/api/runs/{job_id}/report", response_model=ReportResponse)
async def get_report(job_id: str):
    """Retrieve the sanitization report for a job."""
    job = get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.status != "completed":
        raise HTTPException(status_code=400, detail="Job not completed yet")
    if not job.output_dir:
        raise HTTPException(status_code=404, detail="Output directory not found")

    report_path = Path(job.output_dir) / "report.json"
    if not report_path.exists():
        raise HTTPException(status_code=404, detail="Report not found")

    report = json.loads(report_path.read_text(encoding="utf-8"))
    return ReportResponse(job_id=job_id, report=report)


@app.get("/api/runs/{job_id}/records")
async def get_records(job_id: str):
    """Download records.jsonl for a job."""
    job = get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.status != "completed":
        raise HTTPException(status_code=400, detail="Job not completed yet")
    if not job.output_dir:
        raise HTTPException(status_code=404, detail="Output directory not found")

    records_path = Path(job.output_dir) / "records.jsonl"
    if not records_path.exists():
        raise HTTPException(status_code=404, detail="Records file not found")

    return FileResponse(
        records_path,
        media_type="application/jsonl",
        filename=f"records_{job_id}.jsonl",
    )


@app.get("/api/runs/{job_id}/download")
async def download_sanitized(job_id: str):
    """Download sanitized files as a streamed temporary ZIP archive."""
    job = get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.status != "completed":
        raise HTTPException(status_code=400, detail="Job not completed yet")
    if not job.output_dir:
        raise HTTPException(status_code=404, detail="Output directory not found")

    sanitized_dir = Path(job.output_dir) / "sanitized"
    if not sanitized_dir.exists():
        raise HTTPException(status_code=404, detail="Sanitized output not found")

    fd, tmp_zip_name = tempfile.mkstemp(prefix=f"lockmate_{job_id}_", suffix=".zip")
    os.close(fd)
    tmp_zip_path = Path(tmp_zip_name)

    try:
        with zipfile.ZipFile(tmp_zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for file_path in sanitized_dir.rglob("*"):
                if file_path.is_file() and "quarantined" not in file_path.parts:
                    arcname = file_path.relative_to(sanitized_dir)
                    zf.write(file_path, arcname)
    except Exception:
        _remove_file_quietly(tmp_zip_path)
        raise HTTPException(status_code=500, detail="Failed to build download archive")

    return FileResponse(
        path=tmp_zip_path,
        media_type="application/zip",
        filename=f"sanitized_{job_id}.zip",
        background=BackgroundTask(_remove_file_quietly, tmp_zip_path),
    )


@app.post("/api/runs/{job_id}/cancel")
async def cancel_job(job_id: str):
    """Cancel a running or pending job."""
    job = get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.status not in ("pending", "running"):
        raise HTTPException(status_code=400, detail=f"Cannot cancel job with status: {job.status}")

    set_cancelled(job_id, True)
    return {"job_id": job_id, "status": "cancelling", "message": "Cancellation requested"}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8000)
