"""
API security, upload hardening, retention, and integration tests for LOCKMATE FastAPI server.
"""

from __future__ import annotations

import base64
import io
import os
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from secret_wards.api import server


VALID_SECRET_B64 = base64.b64encode(b"0123456789abcdef0123456789abcdef").decode("ascii")


@pytest.fixture(autouse=True)
def _isolated_api_state(tmp_path, monkeypatch):
    """Isolate runs directory, secret, and in-memory job state per test."""
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("LOCKMATE_RUNS_DIR", str(runs_dir))
    monkeypatch.setenv("RAKSHA_SECRET", VALID_SECRET_B64)
    monkeypatch.delenv("LOCKMATE_MAX_FILE_SIZE_BYTES", raising=False)
    monkeypatch.delenv("LOCKMATE_MAX_TOTAL_SIZE_BYTES", raising=False)
    monkeypatch.delenv("LOCKMATE_RETENTION_SECONDS", raising=False)
    monkeypatch.delenv("LOCKMATE_CORS_ORIGINS", raising=False)

    with server.jobs_lock:
        server.jobs.clear()
    with server.cancellation_lock:
        server.cancellation_flags.clear()
    yield
    with server.jobs_lock:
        server.jobs.clear()
    with server.cancellation_lock:
        server.cancellation_flags.clear()


def test_missing_or_invalid_raksha_secret(monkeypatch):
    monkeypatch.delenv("RAKSHA_SECRET", raising=False)
    with pytest.raises(server.LockmateError):
        server.validate_environment()

    monkeypatch.setenv("RAKSHA_SECRET", "short")
    with pytest.raises(server.LockmateError):
        server.validate_environment()

    monkeypatch.setenv("RAKSHA_SECRET", "not-valid-base64-or-hex!!!")
    with pytest.raises(server.LockmateError):
        server.validate_environment()

    client = TestClient(server.app)
    resp = client.post(
        "/api/process",
        files={"files": ("patients.csv", b"patient_name\nAarav Mehta\n", "text/csv")},
    )
    assert resp.status_code == 503
    assert "short" not in resp.text
    assert VALID_SECRET_B64 not in resp.text


@pytest.mark.parametrize(
    "bad_name",
    [
        "../../etc/passwd.csv",
        "../secret.txt",
        "..\\..\\Windows\\win.ini.csv",
        "subdir/patients.csv",
        "subdir\\patients.csv",
        "/etc/passwd.csv",
        "C:\\temp\\patients.csv",
        "D:patients.csv",
        "bad\x00name.csv",
        "bad\nname.csv",
        "   ",
        "CON.csv",
        "nul.txt",
        "COM1.json",
        "patients.csv.",
        "patients.csv ",
        "patients..csv",
        ".hidden.csv",
        "malware.exe",
        "",
    ],
)
def test_sanitize_upload_filename_unit(bad_name):
    """Direct unit test for filename sanitizer without TestClient."""
    with pytest.raises(server.HTTPException) as exc_info:
        server.sanitize_upload_filename(bad_name)
    assert exc_info.value.status_code == 400


def test_sanitize_upload_filename_valid_unit():
    assert server.sanitize_upload_filename("patients_01.csv") == "patients_01.csv"
    assert server.sanitize_upload_filename("notes.txt") == "notes.txt"


@pytest.mark.parametrize(
    "bad_name",
    [
        "../../etc/passwd.csv",
        "../secret.txt",
        "..\\..\\Windows\\win.ini.csv",
        "subdir/patients.csv",
        "subdir\\patients.csv",
        "/etc/passwd.csv",
        "C:\\temp\\patients.csv",
        "D:patients.csv",
        "bad\x00name.csv",
        "bad\nname.csv",
        "   ",
        "CON.csv",
        "nul.txt",
        "COM1.json",
        "patients.csv.",
        "patients.csv ",
        "patients..csv",
        ".hidden.csv",
        "malware.exe",
        "",
    ],
)
def test_path_traversal_and_malformed_filenames_rejected(bad_name):
    boundary = "LOCKMATEBOUNDARY"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="files"; filename="{bad_name}"\r\n'
        f"Content-Type: text/csv\r\n\r\n"
        f"patient_name\nAarav\n\r\n"
        f"--{boundary}--\r\n"
    ).encode("utf-8", errors="surrogateescape")
    client = TestClient(server.app)
    resp = client.post(
        "/api/process",
        content=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    if bad_name == "C:\\temp\\patients.csv" and resp.status_code == 200:
        # python-multipart strips <drive>:\ prefixes (legacy IE behavior) before FastAPI sees it;
        # verify only the safe basename is recorded and no directory traversal occurred.
        job_id = resp.json()["job_id"]
        job = server.get_job(job_id)
        assert job is not None
        assert job.input_files[0]["filename"] == "patients.csv"
    else:
        assert resp.status_code in (400, 422)


def test_config_path_traversal_rejected():
    client = TestClient(server.app)
    resp = client.post(
        "/api/process",
        files={"files": ("patients.csv", b"patient_name\nAarav\n", "text/csv")},
        data={"config_path": "../../etc/passwd"},
    )
    assert resp.status_code == 400


def test_upload_per_file_and_total_size_limits(monkeypatch):
    monkeypatch.setenv("LOCKMATE_MAX_FILE_SIZE_BYTES", "50")
    monkeypatch.setenv("LOCKMATE_MAX_TOTAL_SIZE_BYTES", "80")
    client = TestClient(server.app)

    # Single file > 50 bytes
    resp = client.post(
        "/api/process",
        files={"files": ("big.csv", b"a" * 60, "text/csv")},
    )
    assert resp.status_code == 413
    assert list(server.get_runs_base_dir().iterdir()) == []

    # Two files each <= 50 bytes, combined > 80 bytes
    resp2 = client.post(
        "/api/process",
        files=[
            ("files", ("part1.csv", b"a" * 45, "text/csv")),
            ("files", ("part2.csv", b"b" * 45, "text/csv")),
        ],
    )
    assert resp2.status_code == 413
    assert list(server.get_runs_base_dir().iterdir()) == []


def test_cors_restrictions(monkeypatch):
    monkeypatch.setenv("LOCKMATE_CORS_ORIGINS", "http://localhost:5173,*")
    origins = server.get_cors_origins()
    assert "*" not in origins
    assert origins == ["http://localhost:5173"]

    client = TestClient(server.app)
    ok_resp = client.options(
        "/api/health",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert ok_resp.headers.get("access-control-allow-origin") == "http://localhost:5173"

    bad_resp = client.options(
        "/api/health",
        headers={
            "Origin": "https://untrusted.example",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert "access-control-allow-origin" not in bad_resp.headers


def test_retention_cleanup_and_active_job_protection():
    runs_base = server.get_runs_base_dir()
    old_ts = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()

    expired_dir = runs_base / "expired1"
    expired_dir.mkdir(parents=True)
    (expired_dir / "report.json").write_text("{}", encoding="utf-8")

    active_dir = runs_base / "active01"
    active_dir.mkdir(parents=True)
    (active_dir / "marker.txt").write_text("running", encoding="utf-8")

    server.set_job(
        server.JobStatus(
            job_id="expired1",
            status="completed",
            output_dir=str(expired_dir),
            created_at=old_ts,
            completed_at=old_ts,
        )
    )
    server.set_job(
        server.JobStatus(
            job_id="active01",
            status="running",
            output_dir=str(active_dir),
            created_at=old_ts,
        )
    )

    removed = server.cleanup_expired_runs(max_age_seconds=3600)
    assert removed == 1
    assert not expired_dir.exists()
    assert server.get_job("expired1") is None
    assert active_dir.exists()
    assert server.get_job("active01") is not None


def test_retention_cleanup_preserves_unmarked_dirs_and_cleans_marked_orphans():
    runs_base = server.get_runs_base_dir()
    runs_base.mkdir(parents=True, exist_ok=True)

    # Unmarked directory (e.g., tracked repo fixture) must never be deleted
    fixture_dir = runs_base / "fixture1"
    fixture_dir.mkdir(parents=True)
    (fixture_dir / "report.json").write_text("{}", encoding="utf-8")

    # Marked orphan directory (created by API job before restart) must be cleaned
    orphan_dir = runs_base / "orphan01"
    orphan_dir.mkdir(parents=True)
    (orphan_dir / server.MANAGED_RUN_MARKER).touch()
    (orphan_dir / "report.json").write_text("{}", encoding="utf-8")

    future_now = time.time() + 7200
    removed = server.cleanup_expired_runs(max_age_seconds=3600, now=future_now)
    assert removed == 1
    assert fixture_dir.exists()
    assert not orphan_dir.exists()


def test_failed_and_cancelled_job_cleanup(monkeypatch):
    runs_base = server.get_runs_base_dir()
    job_id = "cancel01"
    job_dir = runs_base / job_id
    in_dir = job_dir / "input"
    in_dir.mkdir(parents=True)
    (in_dir / "patients.csv").write_text("patient_name\nAarav Mehta\n", encoding="utf-8")

    server.set_job(server.JobStatus(job_id=job_id, status="pending", output_dir=str(job_dir)))
    server.set_cancelled(job_id, True)

    server.run_pipeline_job(job_id, in_dir, server.PROJECT_ROOT / "config" / "policy.yaml", job_dir)

    job = server.get_job(job_id)
    assert job is not None
    assert job.status == "failed"
    assert job.stage == "cancelled"
    assert not in_dir.exists()
    assert not job_dir.exists()

    # Failed job due to missing secret also cleans up input and output dirs
    fail_id = "fail0001"
    fail_dir = runs_base / fail_id
    fail_in = fail_dir / "input"
    fail_in.mkdir(parents=True)
    (fail_in / "patients.csv").write_text("patient_name\nAarav Mehta\n", encoding="utf-8")
    server.set_job(server.JobStatus(job_id=fail_id, status="pending", output_dir=str(fail_dir)))
    monkeypatch.delenv("RAKSHA_SECRET", raising=False)

    server.run_pipeline_job(fail_id, fail_in, server.PROJECT_ROOT / "config" / "policy.yaml", fail_dir)

    fail_job = server.get_job(fail_id)
    assert fail_job is not None
    assert fail_job.status == "failed"
    assert "RAKSHA_SECRET" in (fail_job.error or "")
    assert not fail_in.exists()
    assert not fail_dir.exists()


def test_large_streamed_upload_and_zip_download():
    # Multi-chunk CSV (> UPLOAD_CHUNK_SIZE = 64 KB)
    header = "patient_name,phone,diagnosis,clinical_note\n"
    note_padding = "Follow up for blood pressure and routine lab checkup. " * 40
    row = f"Aarav Mehta,+919876543210,Diabetes,{note_padding}\n"
    payload = (header + row * 45).encode("utf-8")
    assert len(payload) > server.UPLOAD_CHUNK_SIZE

    with TestClient(server.app) as client:
        resp = client.post(
            "/api/process",
            files={"files": ("large_patients.csv", payload, "text/csv")},
        )
        assert resp.status_code == 200
        job_id = resp.json()["job_id"]

        status_resp = client.get(f"/api/runs/{job_id}")
        assert status_resp.status_code == 200
        assert status_resp.json()["status"] == "completed"

        dl_resp = client.get(f"/api/runs/{job_id}/download")
        assert dl_resp.status_code == 200
        assert dl_resp.headers["content-type"] == "application/zip"

        with zipfile.ZipFile(io.BytesIO(dl_resp.content), "r") as zf:
            names = zf.namelist()
            assert len(names) == 1
            csv_text = zf.read(names[0]).decode("utf-8")
            assert "Aarav Mehta" not in csv_text
            assert "9876543210" not in csv_text
            assert "Diabetes" in csv_text
