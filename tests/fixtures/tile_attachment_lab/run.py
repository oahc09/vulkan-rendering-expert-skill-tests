"""Run the bounded attachment comparison on an explicitly selected Vulkan device.

The judgement logic (``inspect_trial`` / ``judge_report``) is pure: it only
reads recorded stdout/stderr text, so offline archive replay in
``checks19/replay_v22_bundle.py`` reuses exactly the same semantics as the
live runner instead of a second implementation.  Archived commands are
data; replay never executes them.
"""
import argparse
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import subprocess
from statistics import median
import uuid


def _load_timestamp_interval():
    path = Path(__file__).resolve().parents[1] / "engine_scale_lab" / "timestamp_interval.py"
    spec = importlib.util.spec_from_file_location("timestamp_interval", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


bounded_interval_ns = _load_timestamp_interval().bounded_interval_ns

SCOPE = "DESKTOP_SERIALIZED_ATTACHMENT_ACCESS"
PIXEL_COUNT = 65 * 49
# Environment actually recorded in the plan so a synchronization-validation
# claim can be checked against what was requested, not just asserted.
VALIDATION_ENV_KEYS = (
    "VK_LAYER_ENABLES",
    "VK_LAYER_PATH",
    "VK_LAYER_SETTINGS_PATH",
    "VK_INSTANCE_LAYERS",
    "VK_LOADER_LAYERS_ENABLE",
    "VK_DRIVER_FILES",
    "VK_ICD_FILENAMES",
)
PLAN_CONSTANTS = {
    "scope": SCOPE,
    "format": "R8G8B8A8_UNORM",
    "extent": [65, 49],
    "samples_per_pixel": 1,
    "output_tolerance": 0,
    "external_memory_traffic": "NOT_OBSERVED",
    "comparisons": {"access_path": ["sampled", "input-store"],
                    "store_op": ["input-store", "auto"]},
}


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def planned_trials(mode):
    """Canonical [name, arm, frames, wrong] list for a run mode."""
    if mode == "correctness":
        return [["sampled", "sampled", 16, False], ["input", "auto", 16, False],
                ["input-store", "input-store", 16, False],
                ["forced-fallback", "force-fallback", 16, False],
                ["wrong-reference", "auto", 0, True]]
    if mode == "timing":
        return [[f"round-{index}-{arm}", arm, 256, False]
                for index, order in enumerate((("sampled", "input-store", "auto"),
                                               ("auto", "input-store", "sampled"),
                                               ("input-store", "sampled", "auto")), 1)
                for arm in order]
    raise ValueError(f"unknown tile run mode: {mode!r}")


def inspect_trial(stdout_text, *, arm, frames, device_uuid, wrong=False,
                  bound_required=False, run_id=None):
    """Parse and judge one trial's stdout without executing anything.

    Returns the observed info, sample count, median queue interval and the
    timestamp-bound status.  Samples carrying host-window/availability
    fields are always bound-checked; samples without them are reported as
    ``BOUND_UNVERIFIED`` (legacy archives) unless ``bound_required``.
    """
    rows = [json.loads(line) for line in stdout_text.splitlines() if line.strip()]
    if wrong:
        if any(row.get("status") == "PASS" for row in rows if isinstance(row, dict)):
            raise ValueError("wrong-reference control reported PASS")
        if len(rows) != 1 or not isinstance(rows[0], dict) or "device_uuid" not in rows[0]:
            raise ValueError("wrong-reference control has unexpected stdout shape")
        if rows[0].get("device_uuid") != device_uuid \
                or rows[0].get("run_id") != run_id:
            raise ValueError("wrong-reference sample identity mismatch")
        return {"status": "EXPECTED_REFUSAL"}
    if len(rows) != frames + 2 or rows[-1] != {"status": "PASS", "pixel_count": PIXEL_COUNT}:
        raise ValueError("missing timestamp samples or positive pixel result")
    info = rows[0]
    if not isinstance(info, dict):
        raise ValueError("missing trial info row")
    input_supported = info.get("input_supported")
    if type(input_supported) is not int or input_supported not in (0, 1):
        raise ValueError("invalid input_supported observation")
    input_path = arm in ("auto", "input-store") and bool(input_supported)
    if (info.get("device_uuid") != device_uuid
            or info.get("run_id") != run_id
            or info.get("selected") != ("input_attachment" if input_path else "sampled_image")
            or info.get("intermediate_store") != ("DONT_CARE" if input_path and arm == "auto" else "STORE")
            or type(info.get("fallback")) is not int
            or bool(info["fallback"]) != (arm != "sampled" and info.get("selected") == "sampled_image")
            or type(info.get("validation")) is not int or info["validation"] not in (0, 1)):
        raise ValueError("attachment path or device differs from plan")
    if "queue_index" in info:
        if type(info["queue_index"]) is not int or info["queue_index"] < 0:
            raise ValueError("invalid queue_index observation")
    elif bound_required:
        raise ValueError("missing queue_index identity")
    if "creation_fallback" in info:
        if type(info["creation_fallback"]) is not int or info["creation_fallback"] not in (0, 1):
            raise ValueError("invalid creation_fallback observation")
        if info["creation_fallback"] and info["selected"] != "sampled_image":
            raise ValueError("creation fallback did not select the sampled path")
    elif bound_required:
        raise ValueError("missing creation_fallback observation")
    bits, period = info.get("timestamp_valid_bits"), info.get("timestamp_period_ns")
    if type(bits) is not int or not 1 <= bits <= 64 \
            or type(period) not in (int, float) or not math.isfinite(period) or period <= 0:
        raise ValueError("invalid selected queue clock")
    samples = []
    bound_status = "BOUNDED_BY_HOST_WINDOW"
    for index, row in enumerate(rows[1:-1]):
        if not isinstance(row, dict) or type(row.get("ticks")) is not list or len(row["ticks"]) != 2:
            raise ValueError("invalid timestamp sample row")
        start, end = row["ticks"]
        host_fields = [key for key in ("host_start_ns", "host_end_ns", "available") if key in row]
        if "frame_index" in row and row["frame_index"] != index:
            raise ValueError("timestamp sample frame identity mismatch")
        if host_fields:
            if len(host_fields) != 3 or "frame_index" not in row:
                raise ValueError("incomplete timestamp sample identity/bound fields")
            host_start, host_end = row["host_start_ns"], row["host_end_ns"]
            if type(host_start) is not int or type(host_end) is not int or host_end < host_start:
                raise ValueError("invalid enclosing host window")
            samples.append(bounded_interval_ns(
                start_tick=start, end_tick=end, valid_bits=bits, period_ns=period,
                available=row["available"],
                host_upper_bound_ns=host_end - host_start))
        elif bound_required:
            raise ValueError("BOUND_UNVERIFIED: sample lacks host window/availability")
        else:
            bound_status = "BOUND_UNVERIFIED"
            if any(type(tick) is not int or not 0 <= tick <= 2**64 - 1 for tick in (start, end)):
                raise ValueError("invalid raw queue ticks")
            samples.append(((end - start) & ((1 << bits) - 1)) * period)
    return {"status": "PASS", "observed": info, "samples": len(samples),
            "median_queue_ns": median(samples) if samples else None,
            "timestamp_bound": bound_status}


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def judge_report(plan, report, read_trial, *, plan_sha256=None):
    """Re-judge a whole tile run from plan/report plus raw trial bytes.

    ``read_trial(name, suffix)`` returns the archived ``.stdout``/``.stderr``
    bytes for a trial.  Nothing is executed.  Failure records are preserved
    and keep the overall status non-PASS; missing or extra rounds, hash
    mismatches and cross-run samples are rejected.
    """
    for key, value in PLAN_CONSTANTS.items():
        _require(plan.get(key) == value, f"tile plan constant mismatch: {key}")
    device = plan.get("device_uuid")
    _require(isinstance(device, str) and re.fullmatch("[0-9a-f]{32}", device),
             "invalid tile plan device UUID")
    _require(isinstance(plan.get("binary_sha256"), str)
             and re.fullmatch("[0-9a-f]{64}", plan["binary_sha256"]),
             "invalid tile plan binary hash")
    shader_hashes = plan.get("shader_sha256")
    _require(isinstance(shader_hashes, dict)
             and all(re.fullmatch(r"[A-Za-z0-9._-]+\.spv", name)
                     and isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value)
                     for name, value in shader_hashes.items()),
             "invalid tile plan shader hashes")
    mode = plan.get("mode")
    trials = plan.get("trials")
    if mode is None:  # legacy plan: infer the mode from the canonical shape
        for candidate in ("correctness", "timing"):
            if trials == planned_trials(candidate):
                mode = candidate
                break
        _require(mode is not None, "tile plan trials match no canonical mode")
    _require(trials == planned_trials(mode), "tile plan trials differ from canonical mode shape")
    new_format = "run_id" in plan or "mode" in plan or "validation_environment" in plan
    if new_format:
        _require(isinstance(plan.get("run_id"), str)
                 and re.fullmatch("[0-9a-f]{32}", plan["run_id"]),
                 "invalid tile plan run identity")
        environment = plan.get("validation_environment")
        _require(isinstance(environment, dict)
                 and set(environment) == set(VALIDATION_ENV_KEYS)
                 and all(value is None or isinstance(value, str)
                         for value in environment.values()),
                 "invalid recorded validation environment")
    if plan_sha256 is not None:
        _require(report.get("plan_sha256") == plan_sha256, "tile report plan hash mismatch")
    records = report.get("trials")
    _require(isinstance(records, dict)
             and set(records) == {name for name, *_ in trials},
             "tile report trial set differs from plan (missing or extra round)")
    judged = {}
    failures = []
    bound_status = "BOUNDED_BY_HOST_WINDOW"
    for name, arm, frames, wrong in trials:
        record = records[name]
        _require(isinstance(record, dict), f"{name}: invalid trial record")
        stdout = read_trial(name, ".stdout")
        stderr = read_trial(name, ".stderr")
        hashes = {name + ".stdout": hashlib.sha256(stdout).hexdigest(),
                  name + ".stderr": hashlib.sha256(stderr).hexdigest()}
        _require(record.get("sha256") == hashes, f"{name}: trial output hash mismatch")
        command = record.get("command")
        tail = (["wrong-reference"] if wrong else []) \
            + ([plan["run_id"]] if new_format else [])
        _require(isinstance(command, list) and len(command) == 5 + len(tail)
                 and all(isinstance(part, str) for part in command)
                 and command[2] == device and command[3] == arm
                 and command[4] == str(frames) and command[5:] == tail,
                 f"{name}: recorded command identity mismatch")
        status = record.get("status")
        if status == "FAIL":
            _require(isinstance(record.get("error"), str) and record["error"],
                     f"{name}: failure record lacks its error")
            _require(record.get("exit") is None or type(record.get("exit")) is int,
                     f"{name}: failure record exit mismatch")
            failures.append(name)
            judged[name] = {"status": "FAIL", "error": record["error"]}
            continue
        if wrong:
            _require(status == "EXPECTED_REFUSAL" and record.get("exit") == 1
                     and "pixel oracle mismatch" in stderr.decode("utf-8", "replace"),
                     f"{name}: wrong-reference control was not refused as expected")
            inspect_trial(stdout.decode("utf-8"), arm=arm, frames=frames,
                          device_uuid=device, wrong=True,
                          run_id=plan.get("run_id"))
            judged[name] = {"status": status}
            continue
        _require(status == "PASS" and record.get("exit") == 0,
                 f"{name}: trial status/exit mismatch")
        observed = inspect_trial(stdout.decode("utf-8"), arm=arm, frames=frames,
                                 device_uuid=device, bound_required=new_format,
                                 run_id=plan.get("run_id"))
        for key in ("observed", "samples", "median_queue_ns"):
            _require(record.get(key) == observed[key],
                     f"{name}: recorded {key} differs from raw samples")
        if new_format:
            _require(record.get("timestamp_bound") == observed["timestamp_bound"],
                     f"{name}: recorded timestamp bound differs from raw samples")
        elif "timestamp_bound" in record:
            _require(record["timestamp_bound"] == observed["timestamp_bound"],
                     f"{name}: recorded timestamp bound differs from raw samples")
        if observed["timestamp_bound"] != "BOUNDED_BY_HOST_WINDOW":
            bound_status = observed["timestamp_bound"]
        _require(bool(observed["observed"]["validation"]) == (mode == "correctness"),
                 f"{name}: expected validation only during the correctness run")
        judged[name] = {"status": "PASS", "observed": observed["observed"],
                        "samples": observed["samples"],
                        "median_queue_ns": observed["median_queue_ns"],
                        "timestamp_bound": observed["timestamp_bound"]}
    comparison = ("INPUT_ATTACHMENT_EXECUTED"
                  if any(row.get("observed", {}).get("selected") == "input_attachment"
                         for row in judged.values())
                  else "SAMPLED_FALLBACK_ONLY" if judged and not failures else None)
    expected_status = "FAILED_OR_INCOMPLETE" if failures else "PASS"
    _require(report.get("status") == expected_status,
             "tile report status differs from judged trials")
    if not failures:
        _require(report.get("attachment_comparison") == comparison,
                 "tile attachment comparison differs from judged trials")
    environment = plan.get("validation_environment") or {}
    enables = environment.get("VK_LAYER_ENABLES") or ""
    return {"status": expected_status, "mode": mode,
            "run_id": plan.get("run_id"),
            "attachment_comparison": comparison,
            "timestamp_bound": bound_status if not failures else "NOT_JUDGED_FAILED_TRIALS",
            "failed_trials": failures,
            "sync_validation_requested": (
                "SYNCHRONIZATION_VALIDATION" in enables.upper()
                if new_format else None),
            "trials": judged}


class TrialFailure(ValueError):
    """A judged trial failure that still carries its evidence record."""

    def __init__(self, message, record):
        super().__init__(message)
        self.record = record


def invoke(executable, shaders, device, output, name, arm, frames, wrong=False,
           run_id=None):
    command = [str(executable), str(shaders), device, arm, str(frames)]
    if wrong:
        command.append("wrong-reference")
    if run_id:
        command.append(run_id)
    stdout, stderr = (output / (name + extension) for extension in (".stdout", ".stderr"))
    with stdout.open("xb") as log, stderr.open("xb") as err:
        result = subprocess.run(command, stdout=log, stderr=err, timeout=60, check=False)
    record = {"exit": result.returncode, "command": command,
              "sha256": {p.name: digest(p) for p in (stdout, stderr)}}
    try:
        if wrong:
            if result.returncode != 1 or "pixel oracle mismatch" not in stderr.read_text(encoding="utf-8"):
                raise ValueError("wrong-reference control did not fail with the expected oracle error")
            inspect_trial(stdout.read_text(encoding="utf-8"), arm=arm, frames=frames,
                          device_uuid=device, wrong=True, run_id=run_id)
            return record | {"status": "EXPECTED_REFUSAL"}
        if result.returncode:
            raise ValueError(f"{name}: exited {result.returncode}; see {stderr.name}")
        judged = inspect_trial(stdout.read_text(encoding="utf-8"), arm=arm, frames=frames,
                               device_uuid=device, bound_required=True, run_id=run_id)
    except ValueError as exc:
        raise TrialFailure(str(exc), record) from exc
    return record | judged


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--exe", type=Path, required=True)
    cli.add_argument("--shaders", type=Path, required=True)
    cli.add_argument("--device", required=True)
    cli.add_argument("--out", type=Path, required=True)
    cli.add_argument("--timing", action="store_true")
    args = cli.parse_args()
    if not re.fullmatch("[0-9a-f]{32}", args.device):
        cli.error("expected an explicit lowercase Vulkan device UUID")
    executable = args.exe.resolve(strict=True)
    shaders = args.shaders.resolve(strict=True)
    args.out.mkdir(parents=True, exist_ok=False)
    mode = "timing" if args.timing else "correctness"
    runs = planned_trials(mode)
    plan = {**PLAN_CONSTANTS, "device_uuid": args.device, "mode": mode,
            "run_id": uuid.uuid4().hex,
            "validation_environment": {key: os.environ.get(key)
                                       for key in VALIDATION_ENV_KEYS},
            "binary_sha256": digest(executable),
            "shader_sha256": {path.name: digest(path) for path in sorted(shaders.glob("*.spv"))},
            "trials": runs}
    plan_path = args.out / "plan.json"
    plan_path.write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")
    report = {"status": "FAILED_OR_INCOMPLETE", "plan_sha256": digest(plan_path), "trials": {}}
    try:
        # Every planned trial is attempted and recorded, including failures,
        # so a missing round can never masquerade as a complete run.
        for name, arm, frames, wrong in runs:
            try:
                result = invoke(executable, shaders, args.device, args.out,
                                name, arm, frames, wrong, run_id=plan["run_id"])
                if result["status"] == "PASS" and bool(result["observed"]["validation"]) == args.timing:
                    result = result | {"status": "FAIL",
                                       "error": f"{name}: expected validation only during the correctness run"}
            except TrialFailure as exc:
                result = exc.record | {"status": "FAIL", "error": str(exc)}
            except (OSError, subprocess.TimeoutExpired) as exc:
                result = {"status": "FAIL", "exit": None, "error": str(exc),
                          "command": [str(executable), str(shaders), args.device, arm, str(frames)]
                                     + (["wrong-reference"] if wrong else [])
                                     + [plan["run_id"]],
                          "sha256": {p.name: digest(p) for p in
                                     (args.out / (name + ".stdout"), args.out / (name + ".stderr"))
                                     if p.is_file() or not p.touch()}}
            report["trials"][name] = result
        judged = judge_report(
            plan, {**report, "status": "PASS" if all(
                row["status"] in ("PASS", "EXPECTED_REFUSAL")
                for row in report["trials"].values()) else "FAILED_OR_INCOMPLETE",
                "attachment_comparison": (
                    "INPUT_ATTACHMENT_EXECUTED"
                    if any(row.get("observed", {}).get("selected") == "input_attachment"
                           for row in report["trials"].values())
                    else "SAMPLED_FALLBACK_ONLY")},
            lambda name, suffix: (args.out / (name + suffix)).read_bytes(),
            plan_sha256=report["plan_sha256"])
        report["status"] = judged["status"]
        report["attachment_comparison"] = judged["attachment_comparison"]
    finally:
        (args.out / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"status": report["status"],
                      "comparison": report.get("attachment_comparison")}))
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
