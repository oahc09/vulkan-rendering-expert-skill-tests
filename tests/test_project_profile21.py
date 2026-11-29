from tools.project_profile21 import capture, git


def test_capture_keeps_an_independent_snapshot(tmp_path):
    git(tmp_path, "init", "-q")
    source = tmp_path / "renderer.cpp"
    source.write_text("void submit() {}\nvoid present() {}\n", encoding="utf-8")
    git(tmp_path, "add", source.name)
    git(tmp_path, "-c", "user.name=Profile Test", "-c", "user.email=profile@example.invalid",
        "-c", "commit.gpgsign=false", "commit", "-qm", "source")
    config = {
        "project": "renderer",
        "inputs": {"reviewed_sha": git(tmp_path, "rev-parse", "HEAD").decode().strip(),
                   "build_config": {"CMAKE_BUILD_TYPE": "Debug"}},
        "bindings": [{"role": "submit", "path": source.name, "anchors": ["void submit"]}],
        "unknown": {"runtime": ["device"]},
    }
    previous = capture(tmp_path, config)
    assert previous["bindings"][0]["disposition"] == "INITIAL"
    assert capture(tmp_path, config, previous)["bindings"][0]["disposition"] == "REUSED"

    config["bindings"][0]["anchors"][0] = "void present"
    config["unknown"]["runtime"].append("driver")
    assert previous["bindings"][0]["binding"]["anchors"] == ["void submit"]
    assert previous["unknown"] == {"runtime": ["device"]}
    assert capture(tmp_path, config, previous)["bindings"][0]["disposition"] == "REVIEW_REQUIRED"

    config["bindings"][0]["anchors"][0] = "void submit"
    config["inputs"]["build_config"]["CMAKE_BUILD_TYPE"] = "Release"
    current = capture(tmp_path, config, previous)
    assert previous["inputs"]["build_config"]["CMAKE_BUILD_TYPE"] == "Debug"
    assert previous["bindings"][0]["inputs"]["build_config"]["CMAKE_BUILD_TYPE"] == "Debug"
    assert current["bindings"][0]["disposition"] == "REVIEW_REQUIRED"
