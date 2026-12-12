"""Pack and replay bounded v22 evidence. Archived commands are data only."""
import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import runpy
import sys
import tempfile
import zipfile


FIXTURES = Path(__file__).resolve().parents[1] / "tests/fixtures"
SCHEMA = "v22-offline-evidence-v1"
KINDS = ("diagnostic", "static", "dynamic", "frame_ring", "reduction", "tile_attachment")
MAX_BYTES = 32_000_000


def require(condition, message):
    if not condition:
        raise ValueError(message)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def relative(name):
    require(isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9._/-]+", name) is not None,
            f"invalid bundle path: {name}")
    path = PurePosixPath(name)
    require(path.parts and not path.is_absolute() and ".." not in path.parts and path.as_posix() == name,
            f"invalid bundle path: {name}")
    reserved = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
    require(all(part == part.rstrip(".") and part.split(".", 1)[0].upper() not in reserved for part in path.parts),
            f"unsupported portable path: {name}")
    return path


def json_file(root, name):
    return json.loads((root / relative(name)).read_text(encoding="utf-8-sig"))


def static_order(plan):
    order = plan["order"]
    candidate = plan.get("candidate", "count")
    require(candidate in ("count", "fixed"), "invalid measurement candidate")
    require(isinstance(order, list) and len(order) == 3 and
            all(pair in (["cpu", candidate], [candidate, "cpu"]) for pair in order),
            "invalid static attempt plan")
    return [(i, arm, f"round-{i}-{arm}") for i, pair in enumerate(order, 1) for arm in pair]


def ring_model():
    fixture = FIXTURES / "engine_scale_lab"
    sys.path.insert(0, str(fixture))
    try:
        return runpy.run_path(str(fixture / "run_frame_ring.py"))
    finally:
        sys.path.pop(0)


def files_for(kind, root):
    if kind == "diagnostic":
        plan = json_file(root, "run-plan-v22.json")
        files = {"run-plan-v22.json", "run-ledger.jsonl", "manifest.json"}
        for attempt in plan["attempts"]:
            for suffix in (".jsonl", ".stderr"):
                path = relative(attempt["name"] + suffix)
                if (root / path).is_file():
                    files.add(path.as_posix())
        return files
    plan = json_file(root, "plan.json")
    if kind == "tile_attachment":
        files = {"plan.json", "report.json"}
        for name, *_ in plan["trials"]:
            files.update((name + ".stdout", name + ".stderr"))
        # Shader binaries are packed only when present beside the run
        # (shaders/<name>.spv); when packed their hashes are verified on
        # replay, when absent the plan hashes stay unverified and the
        # replay result says so.  The probe binary is never packed, so
        # plan.binary_sha256 is recorded identity only.
        for shader in plan.get("shader_sha256", {}):
            if (root / "shaders" / relative(shader)).is_file():
                files.add("shaders/" + shader)
        return files
    if kind in ("static", "dynamic", "frame_ring"):
        files = {"plan.json", "attempts.jsonl", "report.json"}
        order = ring_model()["trials"](plan) if kind == "frame_ring" else static_order(plan)
        for _, _, name in order:
            files.update((name + ".stdout", name + ".stderr"))
        return files
    files = {"plan.json", "reduce.spvasm", "shaders/reduce.comp.spv", reduction_binary(root)}
    for target in plan["targets"]:
        for mode in ("check", "wrong-reference", "timing"):
            files.update(target["name"] + "-" + mode + suffix
                         for suffix in (".stdout", ".stderr", ".exit"))
    return files


def reduction_binary(root):
    names = [name for name in ("reduce", "reduce.exe") if (root / name).is_file()]
    require(len(names) == 1, "expected exactly one archived reduction binary")
    return names[0]


def pack(kind, root, destination):
    root = root.resolve(strict=True)
    require(destination.resolve() != root and root not in destination.resolve().parents,
            "bundle destination must be outside evidence root")
    contents = {}
    size = 0
    for name in sorted(files_for(kind, root)):
        path = (root / relative(name)).resolve(strict=True)
        require(root in path.parents and path.is_file(), f"evidence outside root: {name}")
        size += path.stat().st_size
        require(size <= MAX_BYTES, "bundle exceeds byte limit")
        contents[name] = path.read_bytes()
    envelope = {"schema": SCHEMA, "kind": kind,
                "files": {name: sha(data) for name, data in contents.items()}}
    with zipfile.ZipFile(destination, "x") as archive:
        archive.writestr("bundle.json", json.dumps(envelope, sort_keys=True))
        for name, data in contents.items():
            archive.writestr(name, data, compress_type=zipfile.ZIP_DEFLATED)
    return {"kind": kind, "sha256": sha(destination.read_bytes()), "files": len(contents)}


def replay_diagnostic(root):
    reference = json_file(root, "manifest.json")
    artifacts = reference["artifacts"]
    for name in ("run-plan-v22.json", "run-ledger.jsonl"):
        require(sha((root / name).read_bytes()) == artifacts[name], f"diagnostic artifact mismatch: {name}")
    model = runpy.run_path(str(FIXTURES / "engine_scale_lab/replay_ledger.py"))
    result = model["replay"]((root / "run-plan-v22.json").read_bytes(),
                             (root / "run-ledger.jsonl").read_text(encoding="utf-8"),
                             artifacts["run-plan-v22.json"])
    completed = {r["name"]: r for r in result["attempts"].values()
                 if r["status"] in ("PASS", "FAIL")}
    require(len(reference["runs"]) == len(completed), "diagnostic terminal observation lost or added")
    for row in reference["runs"]:
        name = row["name"]
        require(all(completed[name][key] == row[key] for key in ("status", "exit_code")),
                f"diagnostic run differs: {name}")
        for suffix, key in ((".jsonl", "stdout_sha256"), (".stderr", "stderr_sha256")):
            require(sha((root / relative(name + suffix)).read_bytes()) == row[key],
                    f"diagnostic output mismatch: {name}")
    return result


def replay_static(root, kind="static"):
    plan = json_file(root, "plan.json")
    reference = json_file(root, "report.json")
    plan_hash = sha((root / "plan.json").read_bytes())
    require(plan["scope"] == f"SERIALIZED_{kind.upper()}_OFFSCREEN" and reference["plan_sha256"] == plan_hash,
            "static scope or plan hash mismatch")
    if kind == "dynamic":
        require(plan.get("dynamic_updates") in ("sparse", "full") and plan.get("sample_identity") == "frame-pair-v2"
                and plan.get("instances") in (1000, 10000, 100000) and type(plan.get("force_low")) is bool
                and plan.get("candidate") in ("fixed", "count")
                and (not plan["force_low"] or plan["candidate"] == "fixed")
                and isinstance(plan.get("disabled_features", []), list)
                and all(name in ("firstInstance", "multiDrawIndirect", "drawIndirectCount")
                        for name in plan.get("disabled_features", []))
                and len(set(plan.get("disabled_features", [])))
                    == len(plan.get("disabled_features", [])),
                "invalid planned dynamic workload")
    else:
        require(not {"dynamic_updates", "force_low", "candidate", "disabled_features"} & plan.keys(),
                "dynamic selection is outside the static replay contract")
    journal = [json.loads(row) for row in (root / "attempts.jsonl").read_text(encoding="utf-8").splitlines()]
    order = static_order(plan)
    require(len(journal) == 2 * len(order) and len(reference["rounds"]) == 3,
            "missing or duplicate static attempt")
    ids = plan.get("run_ids", {})
    if plan.get("sample_identity") == "frame-pair-v2":
        require(set(ids) == {name for _, _, name in order} and len(set(ids.values())) == len(ids),
                "invalid planned sample run IDs")
    sys.path.insert(0, str(FIXTURES / "engine_scale_lab"))
    try:
        model = runpy.run_path(str(FIXTURES / "engine_scale_lab/run_static_measurement.py"))
    finally:
        sys.path.pop(0)
    rounds = [{}, {}, {}]
    identity = None
    for position, (index, arm, name) in enumerate(order):
        start, finish = journal[2 * position:2 * position + 2]
        recorded = reference["rounds"][index - 1][arm]
        for event, tag in ((start, "started"), (finish, "finished")):
            require(event["attempt_id"] == name and event["event"] == tag and
                    event["plan_sha256"] == plan_hash and event.get("run_id") == ids.get(name),
                    f"static journal identity or order mismatch: {name}")
        require(finish["unix_ns"] >= start["unix_ns"], f"inverted static attempt: {name}")
        require(recorded["status"] in ("PASS", "FAIL") and
                all(finish[key] == recorded[key] for key in ("status", "exit_code", "sha256")),
                f"static terminal record mismatch: {name}")
        for suffix in (".stdout", ".stderr"):
            file = name + suffix
            require(sha((root / file).read_bytes()) == recorded["sha256"][file],
                    f"static output mismatch: {file}")
        observed = {"status": recorded["status"], "exit_code": recorded["exit_code"]}
        if recorded["status"] == "PASS":
            require(recorded["exit_code"] == 0, f"successful attempt has nonzero exit: {name}")
            observed.update(model["inspect_output"](root / (name + ".stdout"), plan["device_uuid"],
                                                     arm, plan["frames"], run_id=ids.get(name),
                                                     warmup_frames=plan["warmup_frames"],
                                                     dynamic_updates=plan.get("dynamic_updates"),
                                                     instances=plan.get("instances"),
                                                     force_low=plan.get("force_low", False),
                                                     disabled_features=plan.get("disabled_features", ())))
            keys = observed.keys()
            if not ids and "validation_enabled" not in recorded:
                keys = keys - {"validation_enabled"}
            require(all(observed[key] == recorded[key] for key in keys), f"static replay differs: {name}")
            current = observed["capability_snapshot"], observed["validation_enabled"]
            identity = current if identity is None else identity
            require(current == identity, f"static execution scope changed: {name}")
        rounds[index - 1][arm] = observed
    decision = model["comparison"](rounds, plan["minimum_p95_improvement_fraction"],
                                   plan.get("candidate", "count"))
    require(decision["decision"] == reference["decision"]
            and decision.get("relative_p95_delta") == reference.get("relative_p95_delta"),
            "static adoption decision differs")
    return {"plan_sha256": plan_hash, "rounds": rounds, **decision}


def replay_tile(root):
    plan = json_file(root, "plan.json")
    report = json_file(root, "report.json")
    plan_hash = sha((root / "plan.json").read_bytes())
    model = runpy.run_path(str(FIXTURES / "tile_attachment_lab/run.py"))
    # The runner's own judge_report re-derives every trial from the raw
    # stdout/stderr bytes; archived commands are compared as data and are
    # never executed, and no archived binary is run.
    result = model["judge_report"](
        plan, report,
        lambda name, suffix: (root / relative(name + suffix)).read_bytes(),
        plan_sha256=plan_hash)
    packed_shaders = sorted(
        name for name in plan.get("shader_sha256", {})
        if (root / "shaders" / name).is_file())
    for name in packed_shaders:
        require(sha((root / "shaders" / name).read_bytes()) == plan["shader_sha256"][name],
                f"tile shader hash mismatch: {name}")
    result["plan_sha256"] = plan_hash
    result["shader_hashes_verified"] = packed_shaders == sorted(plan.get("shader_sha256", {}))
    result["binary_hash_verified"] = False
    return result


def unpack(archive, destination):
    with zipfile.ZipFile(archive) as bundle:
        names = bundle.namelist()
        require(len(names) == len({name.casefold() for name in names}) and
                sum(i.file_size for i in bundle.infolist()) <= MAX_BYTES,
                "duplicate entries or expanded archive exceeds byte limit")
        envelope = json.loads(bundle.read("bundle.json"))
        require(envelope["schema"] == SCHEMA and envelope["kind"] in KINDS, "unknown bundle schema or kind")
        files = envelope["files"]
        require(set(names) == {"bundle.json", *files} and "bundle.json" not in files, "bundle inventory mismatch")
        for name, digest in files.items():
            path = destination / relative(name)
            data = bundle.read(name)
            require(sha(data) == digest, f"bundle attachment hash mismatch: {name}")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
    kind = envelope["kind"]
    require(set(files) == files_for(kind, destination), "required payload missing or extra")
    return kind


def replay(archive, expected_sha256):
    require(archive.stat().st_size <= MAX_BYTES and sha(archive.read_bytes()) == expected_sha256,
            "archive hash mismatch or archive too large")
    with tempfile.TemporaryDirectory(prefix="v22-offline-replay-") as directory:
        root = Path(directory)
        kind = unpack(archive, root)
        if kind == "diagnostic":
            result = replay_diagnostic(root)
        elif kind in ("static", "dynamic"):
            result = replay_static(root, kind)
        elif kind == "frame_ring":
            result = ring_model()["replay_ring"](root)
        elif kind == "tile_attachment":
            result = replay_tile(root)
        else:
            model = runpy.run_path(str(FIXTURES / "compute_reduction_lab/verify.py"))
            result = model["verify"](root, reduction_binary(root))
    return {"schema": SCHEMA, "kind": kind, "status": "REPLAYED_ARCHIVED_EVIDENCE",
            "archive_sha256": expected_sha256, "execution": "NOT_RUN", "result": result}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="operation", required=True)
    make = subs.add_parser("pack")
    make.add_argument("kind", choices=KINDS)
    make.add_argument("root", type=Path)
    make.add_argument("archive", type=Path)
    inspect = subs.add_parser("replay")
    inspect.add_argument("archive", type=Path)
    inspect.add_argument("--expected-sha256", required=True)
    args = parser.parse_args()
    try:
        result = (pack(args.kind, args.root, args.archive) if args.operation == "pack"
                  else replay(args.archive, args.expected_sha256))
    except (ValueError, OSError, KeyError, TypeError, zipfile.BadZipFile) as exc:
        parser.error(str(exc))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
