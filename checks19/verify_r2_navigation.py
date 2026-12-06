"""Verify the exact R2-04 navigation changes on the candidate checkout."""

from collections import Counter
import json
from pathlib import Path
import sys

from check_pair import R2_A, ROOT, git, load_pair, require


def main(skill):
    sys.path.insert(0, str(skill / "scripts"))
    sys.path.insert(0, str(ROOT / "tests"))
    from check_r2_navigation import CASE_INDEX, ROUTES, check_navigation, route_fragments
    from run_live_model_behavior import select_section

    paths = git(skill, "ls-files", "references").splitlines()
    texts = {path: (skill / path).read_text(encoding="utf-8")
             for path in paths if path.endswith(".md")}
    errors, inventory = check_navigation(texts)
    require(not errors, "\n".join(errors))
    baseline = load_pair(R2_A)["skill_sha"]
    prior_routes = Counter(route_fragments(git(skill, "show", f"{baseline}:{ROUTES}")))
    current_routes = Counter(route_fragments(texts[ROUTES]))
    require(not prior_routes - current_routes, "Historical route fragment removed")

    cases = inventory["cases"]
    require(bool(cases), "No case sections indexed")
    for anchor, case in cases.items():
        markdown = texts[case["path"]]
        heading = "Case: " + case["title"]
        require(select_section(markdown, "#" + anchor) == select_section(markdown, heading),
                f"Incorrect section for {anchor}")

    anchor, entry = next(iter(cases.items()))
    case_path = entry["path"]
    index = texts[CASE_INDEX]
    route_path = "../03_api_manual/07_rendering/mobile_tile_rendering.md#tile-capability-matrix"
    controls = {
        "missing_case_anchor": (
            case_path, texts[case_path].replace(f'<a id="{anchor}"></a>\n', "", 1),
            "case heading missing",
        ),
        "stale_case_count": (
            CASE_INDEX, index.replace("| 5 | black-screen", "| 4 | black-screen", 1),
            "case counts differ",
        ),
        "broken_route_fragment": (
            ROUTES, texts[ROUTES].replace(route_path, route_path + "-missing", 1),
            "missing/duplicate explicit anchor",
        ),
    }
    negative_controls = {}
    for name, (path, edited, expected) in controls.items():
        faults, _ = check_navigation({**texts, path: edited})
        require(any(expected in fault for fault in faults), f"{name} did not cause expected refusal")
        negative_controls[name] = {"status": "EXPECTED_REFUSAL", "errors": faults}

    print(json.dumps({
        "status": "PASS",
        "skill_sha": git(skill, "rev-parse", "HEAD"),
        "reference_count": inventory["reference_count"],
        "case_section_reads": len(cases),
        "case_counts": inventory["case_counts"],
        "legacy_route_targets": len(prior_routes),
        "route_fragment_occurrences": inventory["route_fragment_occurrences"],
        "negative_controls": negative_controls,
    }, indent=2))


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve(strict=True))
