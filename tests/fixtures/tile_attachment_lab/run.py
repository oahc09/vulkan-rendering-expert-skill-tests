"""Run the bounded attachment comparison on an explicitly selected Vulkan device."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
from statistics import median


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def invoke(executable, shaders, device, output, name, arm, frames, wrong=False):
    command = [str(executable), str(shaders), device, arm, str(frames)]
    if wrong:
        command.append("wrong-reference")
    stdout, stderr = (output / (name + extension) for extension in (".stdout", ".stderr"))
    with stdout.open("xb") as log, stderr.open("xb") as err:
        result = subprocess.run(command, stdout=log, stderr=err, timeout=60, check=False)
    record = {"exit": result.returncode, "command": command,
              "sha256": {p.name: digest(p) for p in (stdout, stderr)}}
    if wrong:
        if result.returncode != 1 or "pixel oracle mismatch" not in stderr.read_text(encoding="utf-8"):
            raise ValueError("wrong-reference control did not fail with the expected oracle error")
        return record | {"status": "EXPECTED_REFUSAL"}
    if result.returncode:
        raise ValueError(f"{name}: exited {result.returncode}; see {stderr.name}")
    rows = [json.loads(line) for line in stdout.read_text(encoding="utf-8").splitlines()]
    if len(rows) != frames + 2 or rows[-1] != {"status": "PASS", "pixel_count": 65 * 49}:
        raise ValueError("missing timestamp samples or positive pixel result")
    info = rows[0]
    input_path = arm in ("auto", "input-store") and info["input_supported"]
    if (info["device_uuid"] != device
            or info["selected"] != ("input_attachment" if input_path else "sampled_image")
            or info["intermediate_store"] != ("DONT_CARE" if input_path and arm == "auto" else "STORE")
            or bool(info["fallback"]) != (arm != "sampled" and info["selected"] == "sampled_image")):
        raise ValueError("attachment path or device differs from plan")
    bits, period = info["timestamp_valid_bits"], info["timestamp_period_ns"]
    if not 1 <= bits <= 64 or not period > 0:
        raise ValueError("invalid selected queue clock")
    mask = (1 << bits) - 1
    samples = []
    for row in rows[1:-1]:
        start, end = row["ticks"]
        if any(type(tick) is not int or not 0 <= tick <= 2**64 - 1 for tick in (start, end)):
            raise ValueError("invalid raw queue ticks")
        samples.append(((end - start) & mask) * period)
    return record | {"status": "PASS", "observed": info, "samples": len(samples),
                     "median_queue_ns": median(samples) if samples else None}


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
    runs = [("sampled", "sampled", 16, False), ("input", "auto", 16, False),
            ("input-store", "input-store", 16, False),
            ("forced-fallback", "force-fallback", 16, False), ("wrong-reference", "auto", 0, True)]
    if args.timing:
        runs = [(f"round-{index}-{arm}", arm, 256, False)
                for index, order in enumerate((("sampled", "input-store", "auto"),
                                               ("auto", "input-store", "sampled"),
                                               ("input-store", "sampled", "auto")), 1)
                for arm in order]
    plan = {"scope": "DESKTOP_SERIALIZED_ATTACHMENT_ACCESS", "device_uuid": args.device,
            "format": "R8G8B8A8_UNORM", "extent": [65, 49], "samples_per_pixel": 1,
            "output_tolerance": 0, "external_memory_traffic": "NOT_OBSERVED",
            "comparisons": {"access_path": ["sampled", "input-store"],
                            "store_op": ["input-store", "auto"]},
            "binary_sha256": digest(executable),
            "shader_sha256": {path.name: digest(path) for path in sorted(shaders.glob("*.spv"))},
            "trials": runs}
    plan_path = args.out / "plan.json"
    plan_path.write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")
    report = {"status": "FAILED_OR_INCOMPLETE", "plan_sha256": digest(plan_path), "trials": {}}
    try:
        for name, arm, frames, wrong in runs:
            result = invoke(executable, shaders, args.device, args.out, name, arm, frames, wrong)
            report["trials"][name] = result
            if result["status"] == "PASS" and bool(result["observed"]["validation"]) == args.timing:
                raise ValueError(f"{name}: expected validation only during the correctness run")
        report["attachment_comparison"] = ("INPUT_ATTACHMENT_EXECUTED"
            if any(row.get("observed", {}).get("selected") == "input_attachment"
                   for row in report["trials"].values()) else "SAMPLED_FALLBACK_ONLY")
        report["status"] = "PASS"
    finally:
        (args.out / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"status": report["status"], "comparison": report["attachment_comparison"]}))


if __name__ == "__main__":
    main()
