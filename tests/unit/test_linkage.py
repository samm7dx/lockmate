"""
Unit tests for patient identity resolution and pseudonymization.
"""

from secret_wards.contracts import (
    FieldType,
    FieldValue,
    PIISpan,
    PIIType,
    RecordLocation,
    RecordStatus,
    SanitizedRecord,
    UnifiedRecord,
)
from secret_wards.linkage.clustering import ClusteringConfig, cluster_records
from secret_wards.linkage.pseudonym import PseudonymManager


def _make_sanitized_csv_record(
    record_id: str,
    name: str = "",
    phone: str = "",
    aadhaar: str = "",
    email: str = "",
) -> SanitizedRecord:
    fields = {}
    t_fields = {}
    if name:
        fields["patient_name"] = FieldValue(value=name, field_type=FieldType.STRING, path="patient_name", is_identifier_field=True)
        t_fields["patient_name"] = "[NAME]"
    if phone:
        fields["phone"] = FieldValue(value=phone, field_type=FieldType.STRING, path="phone", is_identifier_field=True)
        t_fields["phone"] = "[PHONE]"
    if aadhaar:
        fields["aadhaar"] = FieldValue(value=aadhaar, field_type=FieldType.STRING, path="aadhaar", is_identifier_field=True)
        t_fields["aadhaar"] = "[UID]"
    if email:
        fields["email"] = FieldValue(value=email, field_type=FieldType.STRING, path="email", is_identifier_field=True)
        t_fields["email"] = "[EMAIL]"

    urm = UnifiedRecord(
        record_id=record_id,
        location=RecordLocation.from_row(0),
        fields=fields,
        raw_text="",
        normalized_text="",
        offset_map=[],
        status=RecordStatus.PROCESSED,
    )
    return SanitizedRecord(record=urm, transformed_text="", transformed_fields=t_fields)


def _config() -> ClusteringConfig:
    return ClusteringConfig(
        min_link_score=0.85,
        min_candidate_score=0.7,
        ambiguity_threshold=0.1,
        require_strong_id_for_high_confidence=True,
    )


def test_cross_hospital_same_patient_links_deterministically():
    secret = b"0123456789abcdef0123456789abcdef"
    hosp_a = _make_sanitized_csv_record("h1:row:0", name="Aarav Mehta", phone="+919876543210", aadhaar="234123412341")
    hosp_b = _make_sanitized_csv_record("h2:row:0", name="Aarav Mehta", phone="9876543210", email="aarav.mehta@example.org")

    res1 = cluster_records([hosp_a, hosp_b], config=_config())
    pm1 = PseudonymManager(secret)
    pm1.assign_pseudonyms(res1.clusters)

    assert len(res1.clusters) == 1
    psn1 = res1.clusters[0].pseudonym
    assert psn1 is not None and psn1.startswith("PSN-")

    # Determinism check with same secret
    res2 = cluster_records([hosp_a, hosp_b], config=_config())
    pm2 = PseudonymManager(secret)
    pm2.assign_pseudonyms(res2.clusters)
    assert res2.clusters[0].pseudonym == psn1

    # Different secret yields different pseudonym
    pm_other = PseudonymManager(b"fedcba9876543210fedcba9876543210")
    pm_other.assign_pseudonyms(res2.clusters)
    assert res2.clusters[0].pseudonym != psn1


def test_distinct_patients_receive_different_pseudonyms():
    secret = b"0123456789abcdef0123456789abcdef"
    p1 = _make_sanitized_csv_record("f1:row:0", name="Aarav Mehta", phone="+919876543210", aadhaar="234123412341")
    p2 = _make_sanitized_csv_record("f1:row:1", name="Priya Nair", phone="9123456789", aadhaar="345234523452")

    res = cluster_records([p1, p2], config=_config())
    pm = PseudonymManager(secret)
    pm.assign_pseudonyms(res.clusters)

    assert len(res.clusters) == 2
    psns = {c.pseudonym for c in res.clusters}
    assert len(psns) == 2
    assert None not in psns


def test_common_name_alone_does_not_link():
    secret = b"0123456789abcdef0123456789abcdef"
    r1 = _make_sanitized_csv_record("h1:row:0", name="Rahul Sharma")
    r2 = _make_sanitized_csv_record("h2:row:0", name="Rahul Sharma")

    res = cluster_records([r1, r2], config=_config())
    pm = PseudonymManager(secret)
    pm.assign_pseudonyms(res.clusters)

    assert len(res.clusters) == 2
    assert all(not c.is_confident for c in res.clusters)
    assert all(c.pseudonym is None for c in res.clusters)


def test_conflicting_strong_ids_with_same_name_do_not_merge():
    secret = b"0123456789abcdef0123456789abcdef"
    r1 = _make_sanitized_csv_record("h1:row:0", name="Rahul Sharma", aadhaar="234123412341", phone="9876543210")
    r2 = _make_sanitized_csv_record("h2:row:0", name="Rahul Sharma", aadhaar="987654321098", phone="9123456789")

    res = cluster_records([r1, r2], config=_config())
    pm = PseudonymManager(secret)
    pm.assign_pseudonyms(res.clusters)

    assert len(res.clusters) == 2
    psns = {c.pseudonym for c in res.clusters}
    assert len(psns) == 2


def test_missing_identifiers_assigned_null_pseudonym():
    secret = b"0123456789abcdef0123456789abcdef"
    urm = UnifiedRecord(
        record_id="f1:doc",
        location=RecordLocation.from_doc(),
        fields={"content": FieldValue(value="Fever 101F", field_type=FieldType.STRING, path="content")},
        raw_text="Fever 101F",
        normalized_text="Fever 101F",
        offset_map=[],
        status=RecordStatus.PROCESSED,
    )
    sr = SanitizedRecord(record=urm, transformed_text="Fever 101F", transformed_fields={"content": "Fever 101F"})

    res = cluster_records([sr], config=_config())
    pm = PseudonymManager(secret)
    pm.assign_pseudonyms(res.clusters)

    assert len(res.clusters) == 1
    assert res.clusters[0].is_confident is False
    assert res.clusters[0].pseudonym is None


def test_transitive_linkage_with_conflicting_ids_does_not_merge_a_and_c():
    """A matches B (phone), B matches C (email), but A and C have conflicting Aadhaar."""
    secret = b"0123456789abcdef0123456789abcdef"
    rec_a = _make_sanitized_csv_record(
        "h1:row:0", name="Aarav Mehta", phone="9876543210", aadhaar="234123412341"
    )
    rec_b = _make_sanitized_csv_record(
        "h2:row:0", name="Aarav Mehta", phone="9876543210", email="shared@example.org"
    )
    rec_c = _make_sanitized_csv_record(
        "h3:row:0", name="Aarav Mehta", email="shared@example.org", aadhaar="987654321098"
    )

    res = cluster_records([rec_a, rec_b, rec_c], config=_config())
    pm = PseudonymManager(secret)
    pm.assign_pseudonyms(res.clusters)

    # A and C must NOT end up in the same cluster
    cluster_for_a = next(c for c in res.clusters if any(r.record.record_id == "h1:row:0" for r in c.records))
    cluster_for_c = next(c for c in res.clusters if any(r.record.record_id == "h3:row:0" for r in c.records))
    assert cluster_for_a.cluster_id != cluster_for_c.cluster_id
    assert cluster_for_a.pseudonym != cluster_for_c.pseudonym
