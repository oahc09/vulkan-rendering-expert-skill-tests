"""Scope and fail-closed controls for the independent postmerge pair."""
import json
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
CHECK = ROOT / "checks19/check_pair.py"
pytestmark = pytest.mark.host_unit


def check(*args, optimized=False):
    return subprocess.run([sys.executable, *(["-O"] if optimized else []), str(CHECK), *args],
                          capture_output=True, text=True, check=False, timeout=5)


def test_resolve_discriminates_history_and_current():
    historical = json.loads((ROOT / "coverage/v1.0.19/pair.json").read_text())
    postmerge16 = json.loads((ROOT / "coverage/v1.0.20/postmerge-pair.json").read_text())
    current = json.loads((ROOT / "coverage/v1.0.20/current-pair.json").read_text())
    assert len({historical["skill_sha"], postmerge16["skill_sha"], current["skill_sha"]}) == 3
    assert postmerge16["skill_sha"] == "77c702cb7810e05e49c0499ab960295374442f8c"
    assert check("--resolve", "--pair", "postmerge16-v1.0.20").stdout.strip() == postmerge16["skill_sha"]
    assert check("--resolve").stdout.strip() == historical["skill_sha"]
    assert check("--resolve", "--pair", "current-v1.0.20").stdout.strip() == current["skill_sha"]
    assert check("--resolve", "--pair", "main").returncode == 2


def test_wrong_checkout_rejected_even_with_python_optimization():
    result = check("--pair", "current-v1.0.20", "--skill", str(ROOT), optimized=True)
    assert result.returncode == 1
    assert "Skill SHA mismatch" in result.stderr
    assert "PASS" not in result.stdout


def test_current_pair_does_not_promote_original_task_acceptance():
    rows = json.loads((ROOT / "coverage/v1.0.19/tasks.json").read_text())
    assert sum(row["id"].startswith("ALL19-") for row in rows) == 24
    assert sum(row["id"].startswith("E2E19-") for row in rows) == 12
    assert all(row["status"] == "UNVERIFIED" for row in rows)


def test_v21_cannot_repin_inherited_plan_or_tasks(monkeypatch, tmp_path):
    sys.path.insert(0, str(ROOT / "checks19"))
    try:
        import check_pair
    finally:
        sys.path.pop(0)
    monkeypatch.setattr(check_pair, "ROOT", tmp_path)
    path = tmp_path / check_pair.PAIRS[check_pair.V21]
    path.parent.mkdir(parents=True)
    config = {
        "skill_sha": "a" * 40, "skill_tree": "b" * 40, "tests_baseline": "c" * 40,
        "skill_version": "1.0.21", "package_manifest_sha256": "d" * 64,
        "package_files": 200, "package_file_limit": 200, "release_status": "BLOCKED",
        "plan_sha256": check_pair.FROZEN_PLAN, "task_registry_sha256": check_pair.FROZEN_TASKS,
    }
    path.write_text(json.dumps(config), encoding="utf-8")
    assert check_pair.load_pair(check_pair.V21) == config
    for field in ("plan_sha256", "task_registry_sha256"):
        path.write_text(json.dumps(config | {field: "e" * 64}), encoding="utf-8")
        with pytest.raises(ValueError, match="frozen inherited"):
            check_pair.load_pair(check_pair.V21)


def test_r2_a_pin_retains_inherited_pair_and_requires_its_own_inputs():
    sys.path.insert(0, str(ROOT / "checks19"))
    try:
        import check_pair
    finally:
        sys.path.pop(0)
    legacy = check_pair.load_pair(check_pair.V21)
    assert check_pair.PAIRS[check_pair.V21] != check_pair.PAIRS[check_pair.R2_A]
    config = legacy | {"candidate_scope": check_pair.R2_A, "r2_plan_sha256": check_pair.R2_PLAN,
                       "v22_task_registry_sha256": "a" * 64, "evidence_index_sha256": "b" * 64}
    check_pair.validate_pair(check_pair.R2_A, config)
    with pytest.raises(ValueError, match="scope or plan mismatch"):
        check_pair.validate_pair(check_pair.R2_A, config | {"r2_plan_sha256": "0" * 64})
    with pytest.raises(ValueError, match="missing R2 input pin"):
        check_pair.validate_pair(check_pair.R2_A, config | {"evidence_index_sha256": "short"})
