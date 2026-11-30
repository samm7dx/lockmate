"""
LOCKMATE — Output Pipeline

Serializes sanitized URM records to their original formats, runs an
independent residual PII security gate, and writes atomic outputs:
- output/sanitized/
- output/report.json
- output/records.jsonl
"""

from __future__ import annotations

import csv
import io
import json
import os
import re
import shutil
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..contracts import (
    FileReportEntry,
    FormatType,
    FullReport,
    ParsedDocument,
    QuarantineReason,
    QuarantineResult,
    RecordsEntry,
    ReportResources,
    ReportTiming,
    ReportTotals,
    SanitizedRecord,
)
from ..utils.logging import get_logger_adapter
from ..utils.metrics import ProcessingMetricsCollector

logger = get_logger_adapter("output.pipeline")

# Independent residual high-confidence PII patterns for the output gate
_RESIDUAL_PATTERNS = [
    ("canary", re.compile(r"LOCKMATE_CANARY_[A-Za-z0-9_\-]+")),
    ("aadhaar_labeled", re.compile(r"(?i)\b(?:aadhaar|aadhar|uid)\s*[:#\-]?\s*\d{4}[\s\-]?\d{4}[\s\-]?\d{4}\b")),
    ("pan", re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b")),
    ("email", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
    ("phone_in", re.compile(r"(?:\+91[\s\-]?)[6-9]\d{9}\b")),
]


def _atomic_write_text(target_path: Path, content: str, encoding: str = "utf-8") -> None:
    """Write text atomically using a temporary file in the target directory."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=".tmp_",
        suffix=target_path.suffix,
        dir=str(target_path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline="") as f:
            f.write(content)
        os.replace(tmp_path, target_path)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def _scan_residual_pii(text: str) -> List[str]:
    """Independent security gate scan for high-confidence residual PII."""
    hits: List[str] = []
    for name, pattern in _RESIDUAL_PATTERNS:
        if pattern.search(text):
            hits.append(name)
    return hits


class OutputPipeline:
    """
    Coordinates sanitized output serialization, output security gate,
    and report.json / records.jsonl generation.
    """

    def __init__(self, output_dir: Path):
        self.output_dir = Path(output_dir)
        self.sanitized_dir = self.output_dir / "sanitized"
        self.quarantined_dir = self.output_dir / "quarantined"
        self._gate_quarantined: Dict[str, QuarantineResult] = {}

    def _safe_filename(self, parsed_doc: ParsedDocument) -> str:
        """Generate PII-free filename from input SHA-256 prefix and extension."""
        sha_prefix = parsed_doc.source_file.sha256[:16]
        ext = parsed_doc.source_file.path.suffix.lower()
        if not ext:
            fmt = parsed_doc.source_file.format
            ext = {
                FormatType.CSV: ".csv",
                FormatType.TSV: ".tsv",
                FormatType.JSON: ".json",
                FormatType.FHIR: ".json",
                FormatType.TEXT: ".txt",
            }.get(fmt, ".txt")
        return f"{sha_prefix}{ext}"

    def _serialize_document(
        self,
        parsed_doc: ParsedDocument,
        sanitized_records: List[SanitizedRecord],
        pseudonym_map: Dict[str, str],
    ) -> str:
        """Serialize sanitized records back into the document's original format."""
        fmt = parsed_doc.source_file.format

        if fmt in (FormatType.CSV, FormatType.TSV):
            delimiter = parsed_doc.format_specific.get(
                "delimiter", "\t" if fmt == FormatType.TSV else ","
            )
            has_header = parsed_doc.format_specific.get("has_header", True)
            headers: List[str] = list(parsed_doc.format_specific.get("headers") or [])
            if not headers and sanitized_records:
                headers = list(sanitized_records[0].transformed_fields.keys())

            has_any_pseudonym = any(
                (pseudonym_map.get(sr.record.record_id) or sr.pseudonym)
                for sr in sanitized_records
            )

            buf = io.StringIO()
            writer = csv.writer(buf, delimiter=delimiter, lineterminator="\n")
            if has_header and headers:
                out_headers = list(headers)
                if has_any_pseudonym and "patient_pseudonym" not in out_headers:
                    out_headers.append("patient_pseudonym")
                writer.writerow(out_headers)

            for sr in sanitized_records:
                row_vals = [
                    sr.transformed_fields.get(h, "") for h in headers
                ] if headers else list(sr.transformed_fields.values())
                if has_any_pseudonym and "patient_pseudonym" not in headers:
                    row_vals.append(pseudonym_map.get(sr.record.record_id) or sr.pseudonym or "")
                writer.writerow(row_vals)
            return buf.getvalue()

        if fmt in (FormatType.JSON, FormatType.FHIR):
            items: List[Dict[str, Any]] = []
            for sr in sanitized_records:
                obj = dict(sr.transformed_fields)
                psn = pseudonym_map.get(sr.record.record_id) or sr.pseudonym
                if psn:
                    obj["patient_pseudonym"] = psn
                items.append(obj)
            payload: Any = items[0] if len(items) == 1 else items
            return json.dumps(payload, indent=2, ensure_ascii=False)

        # Plain text
        parts: List[str] = []
        for sr in sanitized_records:
            parts.append(sr.transformed_text)
        return "\n".join(parts)

    def _quarantine_output_failure(
        self,
        parsed_doc: ParsedDocument,
        reason: QuarantineReason,
        details: str,
    ) -> QuarantineResult:
        """Quarantine a file that failed the output security gate."""
        self.quarantined_dir.mkdir(parents=True, exist_ok=True)
        src = parsed_doc.source_file
        q_name = f"{src.sha256}{src.path.suffix}"
        q_path = self.quarantined_dir / q_name
        try:
            shutil.copy2(src.path, q_path)
        except Exception as exc:
            details = f"{details}; quarantine copy failed: {exc}"
        return QuarantineResult(
            input_file=src,
            reason=reason,
            output_path=q_path,
            records_affected=len(parsed_doc.records),
            details=details,
        )

    def write_sanitized_output(
        self,
        parsed_docs: List[ParsedDocument],
        sanitized_records_by_doc: Dict[str, List[SanitizedRecord]],
        pseudonym_map: Dict[str, str],
    ) -> Dict[str, Path]:
        """Serialize, security-check, and atomically write sanitized files."""
        self.sanitized_dir.mkdir(parents=True, exist_ok=True)
        self._gate_quarantined.clear()
        output_paths: Dict[str, Path] = {}

        for parsed_doc in parsed_docs:
            sha = parsed_doc.source_file.sha256
            sanitized_records = sanitized_records_by_doc.get(sha, [])
            serialized = self._serialize_document(
                parsed_doc, sanitized_records, pseudonym_map
            )

            residual_hits = _scan_residual_pii(serialized)
            if residual_hits:
                logger.warning(
                    "output_gate_failed",
                    file_sha256=sha[:16],
                    hits=residual_hits,
                )
                self._gate_quarantined[sha] = self._quarantine_output_failure(
                    parsed_doc,
                    QuarantineReason.RESIDUAL_PII,
                    f"Residual PII detected by output gate: {', '.join(residual_hits)}",
                )
                continue

            out_name = self._safe_filename(parsed_doc)
            out_path = self.sanitized_dir / out_name
            _atomic_write_text(out_path, serialized, encoding="utf-8")
            output_paths[sha] = out_path
            logger.info("sanitized_file_written", file_sha256=sha[:16], output=out_name)

        return output_paths

    def finalize_output(
        self,
        parsed_docs: List[ParsedDocument],
        sanitized_records_by_doc: Dict[str, List[SanitizedRecord]],
        quarantine_results: List[QuarantineResult],
        output_paths: Dict[str, Path],
        pseudonym_map: Dict[str, str],
        metrics_collector: ProcessingMetricsCollector,
        total_duration_ms: int = 0,
        peak_memory_mb: int = 0,
    ) -> FullReport:
        """Write records.jsonl and report.json atomically from real measured metrics."""
        records_lines: List[str] = []
        file_entries: List[FileReportEntry] = []
        entity_counts: Counter[str] = Counter()

        total_records_processed = 0
        total_identifiers_detected = 0
        total_records_linked = 0
        total_records_quarantined = 0

        for parsed_doc in parsed_docs:
            sha = parsed_doc.source_file.sha256
            if sha in self._gate_quarantined:
                continue

            out_path = output_paths.get(sha)
            rel_file = (
                out_path.relative_to(self.sanitized_dir).as_posix()
                if out_path is not None
                else self._safe_filename(parsed_doc)
            )

            srs = sanitized_records_by_doc.get(sha, [])
            stage_metrics = metrics_collector.get_stage(f"sanitize_{sha[:8]}")
            file_duration_ms = stage_metrics.duration_ms if stage_metrics else 0
            file_peak_mem = int(stage_metrics.peak_memory_mb) if stage_metrics else 0

            file_identifiers = 0
            file_linked = 0
            for sr in srs:
                spans = getattr(sr.record, "pii_spans", []) or []
                file_identifiers += len(spans)
                for sp in spans:
                    entity_counts[sp.pii_type.value] += 1

                psn = pseudonym_map.get(sr.record.record_id)
                if psn is None and sr.pseudonym and not sr.pseudonym.startswith("PSN-PLACEHOLDER-"):
                    psn = sr.pseudonym
                if psn:
                    file_linked += 1

                entry = RecordsEntry(
                    file=rel_file,
                    loc=sr.record.location.value,
                    patient=psn,
                )
                records_lines.append(entry.to_jsonl())

            total_records_processed += len(srs)
            total_identifiers_detected += file_identifiers
            total_records_linked += file_linked

            file_entries.append(
                FileReportEntry(
                    input_sha256=sha,
                    output=rel_file,
                    status="sanitized",
                    processing_duration_ms=file_duration_ms,
                    peak_memory_mb=file_peak_mem,
                    records_processed=len(srs),
                    identifiers_detected=file_identifiers,
                    records_linked=file_linked,
                    records_generalized=0,
                    records_suppressed=0,
                    records_quarantined=0,
                )
            )

        all_quarantined = list(quarantine_results) + list(self._gate_quarantined.values())
        for qr in all_quarantined:
            total_records_quarantined += qr.records_affected
            file_entries.append(
                FileReportEntry(
                    input_sha256=qr.input_file.sha256,
                    output=None,
                    status="quarantined",
                    quarantine_reason=qr.reason.value,
                    processing_duration_ms=0,
                    peak_memory_mb=0,
                    records_processed=0,
                    identifiers_detected=0,
                    records_linked=0,
                    records_generalized=0,
                    records_suppressed=0,
                    records_quarantined=qr.records_affected,
                )
            )

        collector_totals = metrics_collector.get_totals()
        measured_duration_ms = total_duration_ms or collector_totals.get("total_duration_ms", 0)
        measured_peak_mem = int(
            peak_memory_mb or collector_totals.get("peak_memory_mb", 0)
        )

        report = FullReport(
            schema="raksha-report/1",
            files=file_entries,
            counts=ReportTotals(
                files_total=len(file_entries),
                files_sanitized=len(output_paths),
                files_quarantined=len(all_quarantined),
                records_processed=total_records_processed,
                identifiers_detected=total_identifiers_detected,
                records_linked=total_records_linked,
                records_generalized=0,
                records_suppressed=0,
                records_quarantined=total_records_quarantined,
                total_processing_duration_ms=measured_duration_ms,
                peak_memory_mb=measured_peak_mem,
            ),
            timing=ReportTiming(seconds=round(measured_duration_ms / 1000.0, 3)),
            resources=ReportResources(peak_rss_mb=measured_peak_mem),
            entities=dict(sorted(entity_counts.items())),
        )

        records_content = ("\n".join(records_lines) + "\n") if records_lines else ""
        _atomic_write_text(self.output_dir / "records.jsonl", records_content, encoding="utf-8")
        _atomic_write_text(self.output_dir / "report.json", report.to_json(), encoding="utf-8")

        logger.info(
            "output_finalized",
            files_total=report.counts.files_total,
            files_sanitized=report.counts.files_sanitized,
            files_quarantined=report.counts.files_quarantined,
            records_processed=report.counts.records_processed,
        )
        return report
