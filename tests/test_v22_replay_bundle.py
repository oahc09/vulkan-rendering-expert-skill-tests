"""Host controls for the R2 portable archive boundary."""
import json
from pathlib import Path
import runpy
import zipfile

import pytest


TOOL = runpy.run_path(str(Path(__file__).resolve().parents[1] / "checks19/replay_v22_bundle.py"))
SHA = TOOL["sha"]


def diagnostic(root, drop_failed=False):
    plan = {"schema": "engine-scale-diagnostic-plan-v22", "mode": "diagnostic", "registered_unix_ns": 1,
            "attempts": [{"attempt_id": "a", "name": "first"}, {"attempt_id": "b", "name": "next"}]}
    raw_plan = json.dumps(plan).encode()
    (root / "run-plan-v22.json").write_bytes(raw_plan)
    event = {"schema": "engine-scale-attempt-v22", "plan_sha256": SHA(raw_plan),
             "attempt_id": "a", "name": "first", "wall_unix_ns": 2}
    lines = [event | {"event": "started"}, event | {"event": "finished", "status": "FAIL", "exit_code": 7}]
    journal = ("\n".join(map(json.dumps, lines)) if not drop_failed else "").encode()
    (root / "run-ledger.jsonl").write_bytes(journal)
    (root / "first.jsonl").write_bytes(b'{"status":"FAIL"}')
    (root / "first.stderr").write_bytes(b"expected exit 7")
    manifest = {"runs": [{"name": "first", "status": "FAIL", "exit_code": 7,
                          "stdout_sha256": SHA(b'{"status":"FAIL"}'),
                          "stderr_sha256": SHA(b"expected exit 7")}],
                "artifacts": {"run-plan-v22.json": SHA(raw_plan), "run-ledger.jsonl": SHA(journal)}}
    (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


def test_portable_replay_preserves_failed_and_unstarted_attempts(tmp_path):
    original = tmp_path / "source"
    original.mkdir()
    diagnostic(original)
    zip_path = tmp_path / "archive.zip"
    sealed = TOOL["pack"]("diagnostic", original, zip_path)
    original.rename(tmp_path / "unavailable-at-source-path")
    report = TOOL["replay"](zip_path, sealed["sha256"])
    assert report["execution"] == "NOT_RUN"
    assert report["result"]["attempts"]["a"]["exit_code"] == 7
    assert report["result"]["attempts"]["b"]["status"] == "NOT_STARTED"


def test_resealed_bundle_cannot_drop_a_known_failed_attempt(tmp_path):
    original = tmp_path / "source"
    original.mkdir()
    diagnostic(original, drop_failed=True)
    zip_path = tmp_path / "changed.zip"
    sealed = TOOL["pack"]("diagnostic", original, zip_path)
    with pytest.raises(ValueError, match="terminal observation lost"):
        TOOL["replay"](zip_path, sealed["sha256"])


@pytest.mark.parametrize("name", ["../escape.json", "CON.txt"])
def test_portable_unpack_refuses_unsafe_paths(tmp_path, name):
    zip_path = tmp_path / "unsafe.zip"
    manifest = {"schema": TOOL["SCHEMA"], "kind": "diagnostic", "files": {name: SHA(b"{}")}}
    with zipfile.ZipFile(zip_path, "x") as bundle:
        bundle.writestr("bundle.json", json.dumps(manifest))
        bundle.writestr(name, b"{}")
    with pytest.raises(ValueError, match="path"):
        TOOL["replay"](zip_path, SHA(zip_path.read_bytes()))
    assert not (tmp_path / "escape.json").exists()
