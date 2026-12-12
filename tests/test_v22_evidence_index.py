"""Host tests for checks19/verify_v22_evidence_index.py.

Unavailable evidence must be reported structurally, never counted as
verified and never crash with a traceback.
"""
import hashlib
import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "verify_v22_evidence_index", ROOT / "checks19/verify_v22_evidence_index.py")
verify = importlib.util.module_from_spec(spec)
spec.loader.exec_module(verify)


def write_index(tmp_path, entries, schema="v22-evidence-index-r2-final-v1"):
    path = tmp_path / "index.json"
    path.write_text(json.dumps({"schema": schema, "entries": entries}))
    return path


def unavailable_entry():
    return {
        "id": "frame-ring-48000",
        "task_ids": ["V22-10"],
        "identity": {"skill_sha": "a" * 40, "tests_sha": "b" * 40},
        "archive": {"kind": "unavailable", "access": "LOCAL_ONLY",
                    "fresh_checkout": "NOT_INCLUDED"},
        "integrity": "EVIDENCE_UNAVAILABLE",
        "unavailable_reason": "originals held outside the repository",
        "missing_fields": ["replay zip sha256", "binary sha256"],
    }


def local_entry(tmp_path):
    receipt = {"status": "ok"}
    body = json.dumps(receipt).encode()
    (tmp_path / "receipt.json").write_bytes(body)
    return {
        "id": "local-ok",
        "task_ids": ["V22-09"],
        "identity": {"skill_sha": "a" * 40},
        "archive": {"kind": "local", "access": "LOCAL_ONLY"},
        "receipt": {"path": "receipt.json",
                    "sha256": hashlib.sha256(body).hexdigest(),
                    "attachment_count": 0},
        "integrity": "LOCAL_HASHED",
    }


def run(capsys, *args):
    code = verify.main([str(a) for a in args])
    return code, json.loads(capsys.readouterr().out)


def test_unavailable_entry_is_structured_not_verified(tmp_path, capsys):
    index = write_index(tmp_path, [unavailable_entry()])
    code, report = run(capsys, index, "--root", tmp_path)
    assert code == 3
    assert report["status"] == "PARTIAL_EVIDENCE_UNAVAILABLE"
    assert report["checked"] == []
    assert report["unavailable"][0]["id"] == "frame-ring-48000"


def test_local_entry_hash_verified(tmp_path, capsys):
    index = write_index(tmp_path, [local_entry(tmp_path)])
    code, report = run(capsys, index, "--root", tmp_path)
    assert code == 0
    assert report["status"] == "HASHES_VERIFIED"
    assert report["checked"][0]["id"] == "local-ok"


def test_missing_local_evidence_does_not_traceback(tmp_path, capsys):
    entry = local_entry(tmp_path)
    (tmp_path / "receipt.json").unlink()
    index = write_index(tmp_path, [entry])
    code, report = run(capsys, index, "--root", tmp_path)
    assert code == 3
    assert report["unavailable"][0]["id"] == "local-ok"


def test_hash_mismatch_fails(tmp_path, capsys):
    entry = local_entry(tmp_path)
    entry["receipt"]["sha256"] = "0" * 64
    index = write_index(tmp_path, [entry])
    code, report = run(capsys, index, "--root", tmp_path)
    assert code == 1
    assert report["status"] == "FAILED"


def test_local_cannot_claim_verified_integrity(tmp_path, capsys):
    entry = local_entry(tmp_path)
    entry["integrity"] = "VERIFIED_ARCHIVE_AND_ATTACHMENTS"
    index = write_index(tmp_path, [entry])
    code, report = run(capsys, index, "--root", tmp_path)
    assert code == 1
    assert "VERIFIED" in report["error"]


def test_duplicate_ids_rejected(tmp_path, capsys):
    index = write_index(tmp_path, [unavailable_entry(), unavailable_entry()])
    code, report = run(capsys, index, "--root", tmp_path)
    assert code == 1
    assert "duplicate" in report["error"]


def test_unavailable_requires_reason_and_missing_fields(tmp_path, capsys):
    entry = unavailable_entry()
    del entry["missing_fields"]
    index = write_index(tmp_path, [entry])
    code, report = run(capsys, index, "--root", tmp_path)
    assert code == 1
    assert "missing_fields" in report["error"]


def test_repository_closeout_index_is_structurally_valid(tmp_path, capsys):
    index = ROOT / "coverage/v1.0.22/evidence-index-r2-closeout.json"
    code, report = run(capsys, index, "--root", ROOT)
    # Fresh checkout: local originals absent, CI archives not downloaded.
    assert code == 3
    assert report["checked"] == []
    assert {u["id"] for u in report["unavailable"]} == {
        "desktop-dynamic", "android-emulator", "spec-applicability"}
    assert len(report["not_checked"]) == 3
