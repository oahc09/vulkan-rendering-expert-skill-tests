"""Host controls for reduction timestamp bound replay (FIX-01)."""
import hashlib
import json
from pathlib import Path
import runpy

import pytest


VERIFY = runpy.run_path(str(
    Path(__file__).parent / "fixtures/compute_reduction_lab/verify.py"))["verify"]
UUID = "a" * 32
COUNT = 65537


def sha(data):
    return hashlib.sha256(data).hexdigest()


def output_row(workgroup, count, round_no=0, *, bound=True, ticks=(100, 110),
               available=(1, 1)):
    groups = max(1, (count + 127) // 128)
    row = {"workgroup": workgroup, "count": count, "groups": groups,
           "round": round_no,
           "total": sum((i * 73 + 19) & 1023 for i in range(count)),
           "reference": "PASS", "ticks": list(ticks)}
    if round_no == 0:
        row["segment_sums"] = [
            sum((i * 73 + 19) & 1023 for i in range(first, min(count, first + 128)))
            for first in range(0, max(1, count), 128)]
    if bound:
        row.update(available=list(available), queue_index=0,
                   host_start_ns=1000, host_end_ns=2000)
    return row


def capture(mode, rows):
    identity = {"device_uuid": UUID, "queue_family": 0,
                "timestamp_valid_bits": 32, "timestamp_period_ns": 1,
                "timestamps_selected": True}
    lines = [{"device": "fixture", "validation": int(mode == "check")},
             {"capability_snapshot": identity},
             {"subgroup_used": False}, *rows,
             {"status": "PASS", "mode": mode}]
    return ("\n".join(map(json.dumps, lines)) + "\n").encode()


def build(root, *, bound=True, timing_row=None):
    root.mkdir(parents=True)
    (root / "shaders").mkdir()
    (root / "reduce.exe").write_bytes(b"binary")
    (root / "shaders/reduce.comp.spv").write_bytes(b"shader")
    (root / "reduce.spvasm").write_text("SpecId 0\n")
    plan = {"scope": "V22_14_DESKTOP_INTEGER_REDUCTION", "workgroups": [32, 64],
            "segment": 128, "binary_sha256": sha(b"binary"),
            "shader_sha256": sha(b"shader"),
            "targets": [{"name": "fixture", "uuid": UUID}],
            "correct_counts": [0, 1], "timing_elements": COUNT, "samples_per_arm": 1, "warmup_per_arm": 1,
            "round_order": ["32/64"]}
    (root / "plan.json").write_text(json.dumps(plan))
    check_rows = [output_row(size, count, bound=bound)
                  for count in plan["correct_counts"] for size in plan["workgroups"]]
    files = {
        "check": (capture("check", check_rows),
                  b"Loading layer library VkLayer_khronos_validation.dll\n", 0),
        "wrong-reference": (b"", b"Reduction CPU reference mismatch\n", 1),
    }
    timing_rows = []
    for arm in (32, 64):
        for _ in range(2):  # one warmup + one measured sample
            timing_rows.append(timing_row(arm) if timing_row
                               else output_row(arm, COUNT, 1, bound=bound))
    files["timing"] = (capture("timing", timing_rows), b"", 0)
    for mode, (stdout, stderr, exit_code) in files.items():
        (root / f"fixture-{mode}.stdout").write_bytes(stdout)
        (root / f"fixture-{mode}.stderr").write_bytes(stderr)
        (root / f"fixture-{mode}.exit").write_text(str(exit_code))
    return root


def test_reduction_bounded_timestamps_replay(tmp_path):
    result = VERIFY(build(tmp_path / "run"))
    target = result["targets"]["fixture"]
    assert target["timestamp_bound"] == "BOUNDED_BY_HOST_WINDOW"
    assert target["timings"]["1"]["32"]["median_us"] == 0.01


def test_reduction_legacy_archive_is_unverified_not_passed_bound(tmp_path):
    result = VERIFY(build(tmp_path / "run", bound=False))
    assert result["targets"]["fixture"]["timestamp_bound"] == "UNVERIFIED_LEGACY"


@pytest.mark.parametrize("change,match", [
    ("impossible", "IMPLAUSIBLE_INTERVAL"),
    ("unavailable", "UNAVAILABLE"),
    ("partial", "partial timestamp bound"),
])
def test_reduction_rejects_bad_bound_evidence(tmp_path, change, match):
    def row(arm):
        if change == "impossible":
            return output_row(arm, COUNT, 1, ticks=(8, 1))
        if change == "unavailable":
            return output_row(arm, COUNT, 1, available=(0, 1))
        made = output_row(arm, COUNT, 1)
        if arm == 64:
            del made["available"]
        return made
    with pytest.raises(ValueError, match=match):
        VERIFY(build(tmp_path / "run", timing_row=row))
