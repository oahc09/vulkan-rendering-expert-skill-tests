"""Host controls for tile_attachment archive pack/replay (FIX-03/FIX-06).

All archives are synthetic and judged without a GPU.  Negative cases map to
the audit list: 1 pin, 2 envelope hash, 3 report hash, 4 cross-run sample,
5 missing trial file, 6 missing trial record, 7 wrong-reference tamper,
8 path triple mismatch, 9 pixel result, 10 impossible ticks/availability,
11 median tamper, 12 plan shape, 13 extra file.
"""
import copy
import hashlib
import json
import os
from pathlib import Path
import runpy
import stat
import sys
import zipfile

import pytest


ROOT = Path(__file__).resolve().parents[1]
TOOL = runpy.run_path(str(ROOT / "checks19/replay_v22_bundle.py"))
TILE = runpy.run_path(str(ROOT / "tests/fixtures/tile_attachment_lab/run.py"))
SHA = TOOL["sha"]
DEVICE = "a" * 32
RUN_ID = "b" * 32
SHADERS = {name: SHA(name.encode()) for name in
           ("producer.spv", "sampled.spv", "input.spv", "fullscreen.spv")}


def info(arm, mode, *, legacy=False, **overrides):
    input_path = arm in ("auto", "input-store")
    row = {"device_uuid": DEVICE, "driver_version": 1, "queue_family": 0,
           "validation": int(mode == "correctness"), "input_supported": 1,
           "selected": "input_attachment" if input_path else "sampled_image",
           "intermediate_store": "DONT_CARE" if arm == "auto" else "STORE",
           "fallback": int(arm != "sampled" and not input_path),
           "timestamp_valid_bits": 32, "timestamp_period_ns": 1}
    if not legacy:
        row.update(queue_index=0, creation_fallback=0, run_id=RUN_ID)
    row.update(overrides)
    return row


def trial_stdout(arm, frames, mode, *, legacy=False, **info_overrides):
    rows = [info(arm, mode, legacy=legacy, **info_overrides)]
    for index in range(frames):
        if legacy:
            rows.append({"ticks": [100, 110]})
        else:
            rows.append({"frame_index": index, "ticks": [100, 110],
                         "available": [1, 1],
                         "host_start_ns": 1000 + index * 1000,
                         "host_end_ns": 1500 + index * 1000})
    rows.append({"status": "PASS", "pixel_count": 65 * 49})
    return ("\n".join(map(json.dumps, rows)) + "\n").encode()


def build(root, mode="correctness", *, legacy=False, with_shaders=True):
    root.mkdir(parents=True)
    trials = TILE["planned_trials"](mode)
    plan = {**copy.deepcopy(TILE["PLAN_CONSTANTS"]), "device_uuid": DEVICE,
            "binary_sha256": "c" * 64, "shader_sha256": dict(SHADERS),
            "trials": trials}
    if not legacy:
        plan.update(mode=mode, run_id=RUN_ID,
                    validation_environment={
                        key: ("VK_VALIDATION_FEATURE_ENABLE_SYNCHRONIZATION_VALIDATION_EXT"
                              if key == "VK_LAYER_ENABLES" else None)
                        for key in TILE["VALIDATION_ENV_KEYS"]})
    (root / "plan.json").write_text(json.dumps(plan, indent=2) + "\n")
    report = {"status": "PASS", "plan_sha256": SHA((root / "plan.json").read_bytes()),
              "attachment_comparison": "INPUT_ATTACHMENT_EXECUTED", "trials": {}}
    for name, arm, frames, wrong in trials:
        if wrong:
            stdout = (json.dumps(info(arm, mode, legacy=legacy)) + "\n").encode()
            stderr = b"pixel oracle mismatch\n"
            record = {"status": "EXPECTED_REFUSAL", "exit": 1}
        else:
            stdout = trial_stdout(arm, frames, mode, legacy=legacy)
            stderr = b""
            record = {"status": "PASS", "exit": 0,
                      "observed": info(arm, mode, legacy=legacy),
                      "samples": frames, "median_queue_ns": 10}
            if not legacy:
                record["timestamp_bound"] = "BOUNDED_BY_HOST_WINDOW"
        (root / f"{name}.stdout").write_bytes(stdout)
        (root / f"{name}.stderr").write_bytes(stderr)
        record["command"] = (["/build/tile_probe", "/build/shaders", DEVICE, arm, str(frames)]
                             + (["wrong-reference"] if wrong else [])
                             + ([] if legacy else [RUN_ID]))
        record["sha256"] = {f"{name}.stdout": SHA(stdout), f"{name}.stderr": SHA(stderr)}
        report["trials"][name] = record
    (root / "report.json").write_text(json.dumps(report, indent=2) + "\n")
    if with_shaders:
        (root / "shaders").mkdir()
        for name in SHADERS:
            (root / "shaders" / name).write_bytes(name.encode())
    return plan, report


def pack(root, archive):
    return TOOL["pack"]("tile_attachment", root, archive)


def rewrite(archive, destination, *, replace=None, drop=(), extra=None, reseal=False):
    with zipfile.ZipFile(archive) as bundle:
        entries = {name: bundle.read(name) for name in bundle.namelist()}
    for name in drop:
        entries.pop(name)
    entries.update(replace or {})
    entries.update(extra or {})
    if reseal:
        files = {name: SHA(data) for name, data in entries.items() if name != "bundle.json"}
        entries["bundle.json"] = json.dumps(
            {"schema": TOOL["SCHEMA"], "kind": "tile_attachment", "files": files},
            sort_keys=True).encode()
    with zipfile.ZipFile(destination, "x") as bundle:
        for name, data in entries.items():
            bundle.writestr(name, data)
    return destination


def resealed(tmp_path, mutate):
    """Build, pack, then mutate archived bytes and reseal the envelope."""
    root = tmp_path / "source"
    plan, report = build(root)
    archive = tmp_path / "archive.zip"
    pack(root, archive)
    with zipfile.ZipFile(archive) as bundle:
        entries = {name: bundle.read(name) for name in bundle.namelist()}
    mutate(entries, plan, report)
    changed = tmp_path / "changed.zip"
    rewrite(archive, changed, replace=entries, reseal=True)
    return changed


def refresh_trial(entries, report, name):
    for suffix in (".stdout", ".stderr"):
        report["trials"][name]["sha256"][name + suffix] = SHA(entries[name + suffix])
    entries["report.json"] = (json.dumps(report, indent=2) + "\n").encode()


@pytest.mark.parametrize("mode", ["correctness", "timing"])
def test_tile_pack_replay_rebuilds_report(tmp_path, mode):
    root = tmp_path / "source"
    _, report = build(root, mode)
    archive = tmp_path / "archive.zip"
    sealed = pack(root, archive)
    root.rename(tmp_path / "gone")
    replayed = TOOL["replay"](archive, sealed["sha256"])
    assert replayed["kind"] == "tile_attachment"
    assert replayed["execution"] == "NOT_RUN"
    result = replayed["result"]
    assert result["status"] == "PASS" and result["mode"] == mode
    assert result["run_id"] == RUN_ID
    assert result["attachment_comparison"] == "INPUT_ATTACHMENT_EXECUTED"
    assert result["timestamp_bound"] == "BOUNDED_BY_HOST_WINDOW"
    assert result["sync_validation_requested"] is True
    assert result["shader_hashes_verified"] is True
    assert result["binary_hash_verified"] is False
    for name, record in report["trials"].items():
        assert result["trials"][name]["status"] == record["status"]
        if record["status"] == "PASS":
            assert result["trials"][name]["median_queue_ns"] == record["median_queue_ns"]
            assert result["trials"][name]["observed"] == record["observed"]


def test_tile_legacy_archive_replays_with_bound_unverified(tmp_path):
    root = tmp_path / "source"
    build(root, legacy=True, with_shaders=False)
    archive = tmp_path / "archive.zip"
    sealed = pack(root, archive)
    result = TOOL["replay"](archive, sealed["sha256"])["result"]
    assert result["status"] == "PASS"
    assert result["timestamp_bound"] == "BOUND_UNVERIFIED"
    assert result["run_id"] is None
    assert result["sync_validation_requested"] is None
    assert result["shader_hashes_verified"] is False


def test_tile_failure_record_is_preserved_not_passed(tmp_path):
    def mutate(entries, plan, report):
        record = report["trials"]["sampled"]
        record.update(status="FAIL", exit=3, error="sampled: exited 3")
        report["status"] = "FAILED_OR_INCOMPLETE"
        entries["report.json"] = (json.dumps(report, indent=2) + "\n").encode()
    archive = resealed(tmp_path, mutate)
    result = TOOL["replay"](archive, SHA(archive.read_bytes()))["result"]
    assert result["status"] == "FAILED_OR_INCOMPLETE"
    assert result["failed_trials"] == ["sampled"]
    assert result["trials"]["sampled"]["status"] == "FAIL"


def test_negative_01_outer_pin_mismatch(tmp_path):
    root = tmp_path / "source"
    build(root)
    archive = tmp_path / "archive.zip"
    pack(root, archive)
    with pytest.raises(ValueError, match="archive hash mismatch"):
        TOOL["replay"](archive, "0" * 64)


def test_negative_02_stdout_byte_change_breaks_envelope(tmp_path):
    root = tmp_path / "source"
    build(root)
    archive = tmp_path / "archive.zip"
    pack(root, archive)
    with zipfile.ZipFile(archive) as bundle:
        stdout = bytearray(bundle.read("input.stdout"))
    stdout[-3] ^= 1
    changed = rewrite(archive, tmp_path / "changed.zip",
                      replace={"input.stdout": bytes(stdout)})
    with pytest.raises(ValueError, match="attachment hash mismatch"):
        TOOL["replay"](changed, SHA(changed.read_bytes()))


def test_negative_03_resealed_envelope_still_fails_report_hash(tmp_path):
    def mutate(entries, plan, report):
        entries["input.stdout"] = entries["input.stdout"].replace(b"[100, 110]", b"[100, 111]", 1)
    archive = resealed(tmp_path, mutate)
    with pytest.raises(ValueError, match="trial output hash mismatch"):
        TOOL["replay"](archive, SHA(archive.read_bytes()))


@pytest.mark.parametrize("field,value", [("run_id", "d" * 32), ("device_uuid", "d" * 32)])
def test_negative_04_cross_run_sample_rejected(tmp_path, field, value):
    def mutate(entries, plan, report):
        entries["input.stdout"] = trial_stdout("auto", 16, "correctness", **{field: value})
        report["trials"]["input"]["observed"] = info("auto", "correctness", **{field: value})
        refresh_trial(entries, report, "input")
    archive = resealed(tmp_path, mutate)
    with pytest.raises(ValueError, match="identity|differs from plan"):
        TOOL["replay"](archive, SHA(archive.read_bytes()))


def test_negative_05_missing_trial_file_rejected(tmp_path):
    root = tmp_path / "source"
    build(root)
    archive = tmp_path / "archive.zip"
    pack(root, archive)
    changed = rewrite(archive, tmp_path / "changed.zip",
                      drop=("input.stdout",), reseal=True)
    with pytest.raises(ValueError, match="payload missing or extra"):
        TOOL["replay"](changed, SHA(changed.read_bytes()))


@pytest.mark.parametrize("name", ["input", "wrong-reference"])
def test_negative_06_07_missing_trial_record_rejected(tmp_path, name):
    def mutate(entries, plan, report):
        del report["trials"][name]
        entries["report.json"] = (json.dumps(report, indent=2) + "\n").encode()
    archive = resealed(tmp_path, mutate)
    with pytest.raises(ValueError, match="missing or extra round"):
        TOOL["replay"](archive, SHA(archive.read_bytes()))


def test_negative_07_wrong_reference_changed_to_pass_rejected(tmp_path):
    def mutate(entries, plan, report):
        report["trials"]["wrong-reference"].update(status="PASS", exit=0)
        entries["report.json"] = (json.dumps(report, indent=2) + "\n").encode()
    archive = resealed(tmp_path, mutate)
    with pytest.raises(ValueError, match="wrong-reference"):
        TOOL["replay"](archive, SHA(archive.read_bytes()))


def test_negative_08_path_triple_mismatch_rejected(tmp_path):
    def mutate(entries, plan, report):
        overrides = {"selected": "sampled_image", "intermediate_store": "DONT_CARE"}
        entries["input.stdout"] = trial_stdout("auto", 16, "correctness", **overrides)
        report["trials"]["input"]["observed"] = info("auto", "correctness", **overrides)
        refresh_trial(entries, report, "input")
    archive = resealed(tmp_path, mutate)
    with pytest.raises(ValueError, match="attachment path"):
        TOOL["replay"](archive, SHA(archive.read_bytes()))


@pytest.mark.parametrize("tail", [b'{"status": "PASS", "pixel_count": 1}',
                                  b'{"status": "FAIL", "pixel_count": 3185}'])
def test_negative_09_pixel_result_rejected(tmp_path, tail):
    def mutate(entries, plan, report):
        lines = entries["input.stdout"].splitlines()
        lines[-1] = tail
        entries["input.stdout"] = b"\n".join(lines) + b"\n"
        refresh_trial(entries, report, "input")
    archive = resealed(tmp_path, mutate)
    with pytest.raises(ValueError, match="pixel result"):
        TOOL["replay"](archive, SHA(archive.read_bytes()))


@pytest.mark.parametrize("change", ["impossible", "unavailable", "frame_index"])
def test_negative_10_timestamp_identity_and_bound_rejected(tmp_path, change):
    def mutate(entries, plan, report):
        rows = [json.loads(line) for line in entries["input.stdout"].splitlines()]
        if change == "impossible":
            rows[1].update(ticks=[8, 1], host_end_ns=rows[1]["host_start_ns"] + 60)
        elif change == "unavailable":
            rows[1]["available"] = [0, 1]
        else:
            rows[1]["frame_index"] = 9
        entries["input.stdout"] = ("\n".join(map(json.dumps, rows)) + "\n").encode()
        refresh_trial(entries, report, "input")
    archive = resealed(tmp_path, mutate)
    with pytest.raises(ValueError, match="IMPLAUSIBLE_INTERVAL|UNAVAILABLE|frame identity"):
        TOOL["replay"](archive, SHA(archive.read_bytes()))


def test_negative_11_median_tamper_rejected(tmp_path):
    def mutate(entries, plan, report):
        report["trials"]["input"]["median_queue_ns"] = 999
        entries["report.json"] = (json.dumps(report, indent=2) + "\n").encode()
    archive = resealed(tmp_path, mutate)
    with pytest.raises(ValueError, match="median_queue_ns differs"):
        TOOL["replay"](archive, SHA(archive.read_bytes()))


@pytest.mark.parametrize("change", ["order", "frames"])
def test_negative_12_plan_shape_rejected(tmp_path, change):
    def mutate(entries, plan, report):
        if change == "order":
            plan["trials"][0], plan["trials"][1] = plan["trials"][1], plan["trials"][0]
        else:
            plan["trials"][0][2] = 15
        entries["plan.json"] = (json.dumps(plan, indent=2) + "\n").encode()
        report["plan_sha256"] = SHA(entries["plan.json"])
        entries["report.json"] = (json.dumps(report, indent=2) + "\n").encode()
    archive = resealed(tmp_path, mutate)
    with pytest.raises(ValueError, match="canonical"):
        TOOL["replay"](archive, SHA(archive.read_bytes()))


def test_negative_13_extra_file_rejected(tmp_path):
    root = tmp_path / "source"
    build(root)
    archive = tmp_path / "archive.zip"
    pack(root, archive)
    changed = rewrite(archive, tmp_path / "changed.zip",
                      extra={"extra.txt": b"surprise"}, reseal=True)
    with pytest.raises(ValueError, match="payload missing or extra|inventory"):
        TOOL["replay"](changed, SHA(changed.read_bytes()))


FAKE_PROBE = '''#!/usr/bin/env python3
import json, sys
device, arm, frames = sys.argv[2], sys.argv[3], int(sys.argv[4])
rest = sys.argv[5:]
wrong = "wrong-reference" in rest
run_id = next((a for a in rest if a != "wrong-reference"), None)
input_path = arm in ("auto", "input-store")
print(json.dumps({"device_uuid": device, "driver_version": 1, "queue_family": 0,
                  "queue_index": 0, "validation": 1, "input_supported": 1,
                  "selected": "input_attachment" if input_path else "sampled_image",
                  "intermediate_store": "DONT_CARE" if arm == "auto" else "STORE",
                  "fallback": int(arm != "sampled" and not input_path),
                  "creation_fallback": 0, "run_id": run_id,
                  "timestamp_valid_bits": 32, "timestamp_period_ns": 1}))
if wrong:
    print("pixel oracle mismatch", file=sys.stderr)
    raise SystemExit(1)
if arm == "force-fallback" and FAIL_FALLBACK:
    print("boom", file=sys.stderr)
    raise SystemExit(3)
for index in range(frames):
    print(json.dumps({"frame_index": index, "ticks": [100, 110],
                      "available": [1, 1], "host_start_ns": 1000 + index * 1000,
                      "host_end_ns": 1500 + index * 1000}))
print(json.dumps({"status": "PASS", "pixel_count": 3185}))
'''


@pytest.mark.parametrize("fail_fallback", [False, True])
def test_runner_records_every_trial_including_failures(tmp_path, monkeypatch, fail_fallback):
    exe = tmp_path / "tile_probe"
    exe.write_text(FAKE_PROBE.replace("FAIL_FALLBACK", str(fail_fallback)))
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    shaders = tmp_path / "shaders"
    shaders.mkdir()
    for name in SHADERS:
        (shaders / name).write_bytes(name.encode())
    out = tmp_path / "run"
    monkeypatch.setenv("VK_LAYER_ENABLES",
                       "VK_VALIDATION_FEATURE_ENABLE_SYNCHRONIZATION_VALIDATION_EXT")
    monkeypatch.setattr(sys, "argv", ["run.py", "--exe", str(exe), "--shaders",
                                      str(shaders), "--device", DEVICE,
                                      "--out", str(out)])
    assert TILE["main"]() == int(fail_fallback)
    plan = json.loads((out / "plan.json").read_text())
    report = json.loads((out / "report.json").read_text())
    assert plan["mode"] == "correctness" and len(plan["run_id"]) == 32
    assert "SYNCHRONIZATION" in plan["validation_environment"]["VK_LAYER_ENABLES"]
    assert set(report["trials"]) == {name for name, *_ in plan["trials"]}
    assert report["trials"]["wrong-reference"]["status"] == "EXPECTED_REFUSAL"
    if fail_fallback:
        assert report["status"] == "FAILED_OR_INCOMPLETE"
        assert report["trials"]["forced-fallback"]["status"] == "FAIL"
        assert report["trials"]["forced-fallback"]["exit"] == 3
    else:
        assert report["status"] == "PASS"
        archive = tmp_path / "archive.zip"
        sealed = pack(out, archive)
        result = TOOL["replay"](archive, sealed["sha256"])["result"]
        assert result["status"] == "PASS"
        assert result["shader_hashes_verified"] is False  # shaders not beside run
