"""
Unit tests for text replacement and overlapping span resolution.
"""

from secret_wards.contracts import (
    FieldType,
    FieldValue,
    PIISpan,
    PIIType,
    RecordLocation,
    RecordStatus,
    UnifiedRecord,
)
from secret_wards.detection.normalize import apply_normalization
from secret_wards.transform.replacer import (
    Replacement,
    apply_replacements,
    create_replacements_from_spans,
    sanitize_record_text,
)


def _make_record(text: str) -> UnifiedRecord:
    return UnifiedRecord(
        record_id="test:doc",
        location=RecordLocation.from_doc(),
        fields={"content": FieldValue(value=text, field_type=FieldType.STRING, path="content")},
        raw_text=text,
        normalized_text=text,
        offset_map=[],
        status=RecordStatus.PENDING,
    )


def test_non_overlapping_spans():
    text = "Patient Aarav Mehta called +919876543210 today."
    replacements = [
        Replacement(start=8, end=19, replacement="[NAME]", original_text="Aarav Mehta", pii_type=PIIType.NAME, confidence=0.9),
        Replacement(start=27, end=40, replacement="[PHONE]", original_text="+919876543210", pii_type=PIIType.PHONE, confidence=0.95),
    ]
    out, _ = apply_replacements(text, replacements)
    assert out == "Patient [NAME] called [PHONE] today."


def test_overlapping_spans_prefers_higher_confidence():
    text = "Phone: +919876543210 is active."
    replacements = [
        Replacement(start=7, end=20, replacement="[PHONE]", original_text="+919876543210", pii_type=PIIType.PHONE, confidence=0.95),
        Replacement(start=8, end=20, replacement="[UID]", original_text="919876543210", pii_type=PIIType.AADHAAR, confidence=0.6),
    ]
    out, _ = apply_replacements(text, replacements)
    assert out == "Phone: [PHONE] is active."


def test_nested_spans_no_corruption():
    text = "Patient Aarav Mehta presented with fever."
    replacements = [
        Replacement(start=0, end=19, replacement="[NAME]", original_text="Patient Aarav Mehta", pii_type=PIIType.NAME, confidence=0.85),
        Replacement(start=8, end=19, replacement="[ADDRESS]", original_text="Aarav Mehta", pii_type=PIIType.ADDRESS, confidence=0.70),
        Replacement(start=0, end=19, replacement="[NAME]", original_text="Patient Aarav Mehta", pii_type=PIIType.NAME, confidence=0.85),
    ]
    out, _ = apply_replacements(text, replacements)
    assert out == "[NAME] presented with fever."


def test_adjacent_spans():
    text = "Aarav+919876543210"
    replacements = [
        Replacement(start=0, end=5, replacement="[NAME]", original_text="Aarav", pii_type=PIIType.NAME, confidence=0.9),
        Replacement(start=5, end=18, replacement="[PHONE]", original_text="+919876543210", pii_type=PIIType.PHONE, confidence=0.95),
    ]
    out, _ = apply_replacements(text, replacements)
    assert out == "[NAME][PHONE]"


def test_unicode_and_hinglish_with_normalization():
    text = "रोगी\u200b रमेश कुमार, phone +919876543210, Dolo 650 mg BD"
    rec = _make_record(text)
    norm_text, offset_map = apply_normalization(rec)
    rec.normalized_text = norm_text
    rec.offset_map = offset_map

    name = "रमेश कुमार"
    n_start = norm_text.index(name)
    p_start = norm_text.index("+919876543210")

    spans = [
        PIISpan(start=n_start, end=n_start + len(name), pii_type=PIIType.NAME, confidence=0.9, original_text=name, context="", detector="test"),
        PIISpan(start=p_start, end=p_start + 13, pii_type=PIIType.PHONE, confidence=0.95, original_text="+919876543210", context="", detector="test"),
    ]
    repls = create_replacements_from_spans(rec, spans)
    out, _ = apply_replacements(rec.raw_text, repls)
    assert "[NAME]" in out
    assert "[PHONE]" in out
    assert "Dolo 650 mg BD" in out
    assert "रमेश कुमार" not in out
    assert "9876543210" not in out


def test_multiple_identifiers_in_sentence_preserves_clinical():
    text = (
        "Patient Aarav Mehta (Phone: +919876543210, Email: aarav.mehta@example.org, "
        "PAN: ABCDE1234F) presented with fever. Prescribed Dolo 650 mg TDS."
    )
    rec = _make_record(text)
    spans = [
        PIISpan(start=0, end=19, pii_type=PIIType.ADDRESS, confidence=0.6, original_text="Patient Aarav Mehta", context="", detector="test"),
        PIISpan(start=8, end=19, pii_type=PIIType.NAME, confidence=0.9, original_text="Aarav Mehta", context="", detector="test"),
        PIISpan(start=28, end=41, pii_type=PIIType.PHONE, confidence=0.95, original_text="+919876543210", context="", detector="test"),
        PIISpan(start=29, end=41, pii_type=PIIType.AADHAAR, confidence=0.6, original_text="919876543210", context="", detector="test"),
        PIISpan(start=50, end=73, pii_type=PIIType.EMAIL, confidence=0.95, original_text="aarav.mehta@example.org", context="", detector="test"),
        PIISpan(start=80, end=90, pii_type=PIIType.PAN, confidence=0.95, original_text="ABCDE1234F", context="", detector="test"),
    ]
    sr = sanitize_record_text(rec, spans)
    assert sr.transformed_text == (
        "Patient [NAME] (Phone: [PHONE], Email: [EMAIL], "
        "PAN: [PAN]) presented with fever. Prescribed Dolo 650 mg TDS."
    )
