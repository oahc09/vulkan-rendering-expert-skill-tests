"""Exact candidate identity/packaging only; never a final capability acceptance seal."""
import argparse
import hashlib
import json
import pathlib
import re
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
PAIRS = {
    "historical-v1.0.19": "coverage/v1.0.19/pair.json",
    "postmerge16-v1.0.20": "coverage/v1.0.20/postmerge-pair.json",
    "current-v1.0.20": "coverage/v1.0.20/current-pair.json",
    "current-v1.0.21": "coverage/v1.0.21/current-pair.json",
    "v1.0.22-r2-a": "coverage/v1.0.22/r2-a-pair.json",
    "v1.0.22-r2-04": "coverage/v1.0.22/r2-04-pair.json",
    "v1.0.22-r2-closeout": "coverage/v1.0.22/r2-closeout-pair.json",
    "v1.0.22-r2-final": "coverage/v1.0.22/r2-final-pair.json",
}
V21 = "current-v1.0.21"
R2_A = "v1.0.22-r2-a"
R2_04 = "v1.0.22-r2-04"
R2_CLOSEOUT = "v1.0.22-r2-closeout"
R2_FINAL = "v1.0.22-r2-final"
R2_PAIRS = {R2_A, R2_04, R2_CLOSEOUT, R2_FINAL}
V21_FORMAT_PAIRS = {V21, *R2_PAIRS}
# Expected Skill version per candidate pair; historical pairs keep 1.0.21.
PAIR_SKILL_VERSION = {pair: "1.0.21" for pair in V21_FORMAT_PAIRS} | {R2_FINAL: "1.0.22"}
CANDIDATE_PAIRS = {"current-v1.0.20", *V21_FORMAT_PAIRS}
G0_SKILL = "acd49f98d1243d8ebac6e8194848194d47e470a5"
G0_TESTS = "80a4f650ceebf182f9f83739e4cd76d1788b79fe"
FROZEN_PLAN = "b28086a1c1b5d390ad5826c10740fbced15a7e5d3efb5628922147d0a6fa955b"
FROZEN_TASKS = "9d908797e07a77910e778f1ab8e513e949a0fcf4de83b3f12302946561506c55"
R2_PLAN = "7776d8a73d9a77b21e5fd77c851214b0d71ece018c06c9cc5188544a5472a95d"
R2_INPUTS = {
    "v22_task_registry_sha256": "coverage/v1.0.22/tasks.json",
    "evidence_index_sha256": "coverage/v1.0.22/evidence-index-r2.json",
}


def r2_inputs(pair):
    if pair == R2_CLOSEOUT:
        return R2_INPUTS | {"closeout_evidence_index_sha256": "coverage/v1.0.22/evidence-index-r2-closeout.json"}
    if pair == R2_FINAL:
        # Frozen historical inputs stay pinned; final settlement files are
        # additive so old pair identities are never overwritten.
        return R2_INPUTS | {
            "closeout_evidence_index_sha256": "coverage/v1.0.22/evidence-index-r2-closeout.json",
            "final_verification_matrix_sha256": "coverage/v1.0.22/verification-matrix-r2-final.json",
            "final_evidence_index_sha256": "coverage/v1.0.22/evidence-index-r2-final.json",
        }
    return R2_INPUTS


def require(condition, message):
    if not condition:
        raise ValueError(message)


def git(path, *args):
    return subprocess.check_output(["git", *args], cwd=path, text=True).strip()


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_pair(pair):
    path = ROOT / PAIRS[pair]
    require(path.is_file(), f"exact manifest for {pair} has not been frozen")
    config = json.loads(path.read_text(encoding="utf-8"))
    validate_pair(pair, config)
    return config


def hex_pin(value, size):
    return isinstance(value, str) and re.fullmatch(rf"[0-9a-f]{{{size}}}", value) is not None


def validate_pair(pair, config):
    require(hex_pin(config["skill_sha"], 40), "Skill pin must be a full commit SHA")
    if pair in CANDIDATE_PAIRS:
        require(hex_pin(config["package_manifest_sha256"], 64),
                "package manifest pin must be a SHA-256")
        require(type(config["package_file_limit"]) is int and type(config["package_files"]) is int
                and 0 < config["package_files"] <= config["package_file_limit"],
                "invalid exact package size or budget")
    if pair in V21_FORMAT_PAIRS:
        require(config["skill_version"] == PAIR_SKILL_VERSION[pair] and config["package_file_limit"] == 200,
                f"{pair} requires Skill version {PAIR_SKILL_VERSION[pair]} and 200-file budget")
        require(hex_pin(config["skill_tree"], 40) and hex_pin(config["tests_baseline"], 40),
                "expected exact Skill tree and Tests base pins")
        require(config["plan_sha256"] == FROZEN_PLAN and config["task_registry_sha256"] == FROZEN_TASKS,
                "v1.0.21 must retain the frozen inherited plan and task registry")
    if pair in R2_PAIRS:
        require(config["candidate_scope"] == pair and config["r2_plan_sha256"] == R2_PLAN,
                "R2 candidate scope or plan mismatch")
        for key in r2_inputs(pair):
            require(hex_pin(config[key], 64), f"missing R2 input pin: {key}")
    require(config["release_status"] == "BLOCKED", "pair is not a release seal")


def clean_revision(repo, name):
    require(not git(repo, "status", "--porcelain=v1", "--untracked-files=all", "--ignore-submodules=none"),
            f"{name} worktree is not clean")
    return git(repo, "rev-parse", "HEAD"), git(repo, "rev-parse", "HEAD^{tree}")


def ancestor(repo, base, head):
    return subprocess.run(["git", "merge-base", "--is-ancestor", base, head],
                          cwd=repo, check=False).returncode == 0


def verify(skill, pair, config, *, emit=True):
    actual = git(skill, "rev-parse", "HEAD")
    require(actual == config["skill_sha"], f"Skill SHA mismatch: expected {config['skill_sha']}, got {actual}")
    require(sha256(ROOT / "docs/v1.0.19-original-plan.md") == config["plan_sha256"], "inherited plan hash mismatch")
    version = "1.0.19" if pair == "historical-v1.0.19" else config["skill_version"]
    skill_doc = (skill / "SKILL.md").read_text(encoding="utf-8")
    if pair in V21_FORMAT_PAIRS:
        frontmatter = re.match(r"\A---\n(?P<yaml>[\s\S]*?)\n---\n", skill_doc)
        require(frontmatter is not None, "Skill is missing candidate frontmatter")
        skill_doc = frontmatter["yaml"] + "\n"
    require(f"  version: {version}\n" in skill_doc and "  release-status: candidate-blocked\n" in skill_doc,
            "Skill version or candidate status mismatch")
    if pair != "historical-v1.0.19":
        require(not git(skill, "status", "--porcelain", "--untracked-files=all"), "Skill worktree is not clean")
        require(not git(ROOT, "status", "--porcelain", "--untracked-files=all"), "Tests worktree is not clean")
        require(git(skill, "rev-parse", "HEAD^{tree}") == config["skill_tree"], "Skill tree mismatch")
        require(sha256(ROOT / "coverage/v1.0.19/tasks.json") == config["task_registry_sha256"], "inherited task registry hash mismatch")
        tests_head = git(ROOT, "rev-parse", "HEAD")
        require(ancestor(ROOT, config["tests_baseline"], tests_head), "Tests HEAD does not descend from reviewed base")
        if pair in V21_FORMAT_PAIRS:
            clean_revision(skill, "Skill")
            clean_revision(ROOT, "Tests")
            require(ancestor(ROOT, G0_TESTS, config["tests_baseline"]) and ancestor(skill, G0_SKILL, actual),
                    "candidate pair does not descend from both reviewed G0 bases")
        if pair in R2_PAIRS:
            for key, relative in r2_inputs(pair).items():
                require(sha256(ROOT / relative) == config[key], f"R2 input hash mismatch: {relative}")
        if emit:
            print(f"Tests checkout {tests_head}; Skill checkout {actual}")
    if emit:
        print("PASS exact candidate identity; final acceptance remains BLOCKED")

def prepare_v21(skill, pair=V21):
    """Produce a reviewable pin from clean committed inputs and the official audit."""
    skill_before = clean_revision(skill, "Skill")
    tests_before = clean_revision(ROOT, "Tests")
    require(ancestor(ROOT, G0_TESTS, tests_before[0]) and ancestor(skill, G0_SKILL, skill_before[0]),
            "candidate pair does not descend from both reviewed G0 bases")
    output = subprocess.run([sys.executable, str(skill / "scripts/agensi_audit_and_pack.py"), str(skill)],
                            cwd=skill, capture_output=True, encoding="utf-8", check=True)
    audit = json.loads(output.stdout)
    files = audit["files"]
    count = len(files)
    require(audit["status"] == "PASS" and audit["revision"] == skill_before[0]
            and len({row["path"] for row in files}) == count == audit["package_files"],
            "candidate audit or inventory mismatch")
    canonical = json.dumps(sorted(files, key=lambda row: row["path"]),
                           sort_keys=True, separators=(",", ":")).encode()
    config = dict(skill_sha=skill_before[0], skill_tree=skill_before[1], skill_version=PAIR_SKILL_VERSION[pair],
                  tests_baseline=tests_before[0], plan_sha256=FROZEN_PLAN, task_registry_sha256=FROZEN_TASKS,
                  release_status="BLOCKED", package_file_limit=200, package_files=count,
                  package_manifest_sha256=hashlib.sha256(canonical).hexdigest())
    if pair in R2_PAIRS:
        config.update(candidate_scope=pair, r2_plan_sha256=R2_PLAN)
        config.update({key: sha256(ROOT / relative) for key, relative in r2_inputs(pair).items()})
    validate_pair(pair, config)
    verify(skill, pair, config, emit=False)
    require(clean_revision(skill, "Skill") == skill_before and clean_revision(ROOT, "Tests") == tests_before,
            "candidate identity changed during audit")
    return config


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skill", type=pathlib.Path)
    parser.add_argument("--resolve", action="store_true")
    parser.add_argument("--prepare-v21", action="store_true", help="print a clean candidate pin for review")
    parser.add_argument("--prepare-r2-a", action="store_true", help="print the R2 A candidate pin")
    parser.add_argument("--prepare-r2-final", action="store_true", help="print the R2 final candidate pin")
    parser.add_argument("--pair", choices=PAIRS, default="historical-v1.0.19")
    args = parser.parse_args()
    if args.prepare_v21 or args.prepare_r2_a or args.prepare_r2_final:
        expected = R2_FINAL if args.prepare_r2_final else R2_A if args.prepare_r2_a else V21
        if args.resolve or not args.skill or args.pair != expected or sum(
                (args.prepare_v21, args.prepare_r2_a, args.prepare_r2_final)) > 1:
            parser.error(f"preparation requires --skill and --pair {expected}")
        try:
            print(json.dumps(prepare_v21(args.skill.resolve(), expected), indent=2))
        except (ValueError, OSError, KeyError, subprocess.CalledProcessError) as error:
            parser.exit(1, f"Pair preparation failed: {error}\n")
        return
    if args.resolve == bool(args.skill):
        parser.error("provide either --resolve or --skill")
    try:
        config = load_pair(args.pair)
        if args.resolve:
            print(config["skill_sha"])
        else:
            verify(args.skill.resolve(), args.pair, config)
    except (ValueError, OSError, KeyError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"Pair verification failed: {error}\n")


if __name__ == "__main__":
    main()
