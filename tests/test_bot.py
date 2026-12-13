"""Capsideo robot: never overwrites existing recipes; cleans up rejected ones."""

import capsideo.bot as bot
from capsideo.models import BuildConfig, Recipe, TestConfig


def _fake(monkeypatch, test_command="seqkit version"):
    def scaffold(name, version=None):
        return Recipe(
            name=name,
            version=version or "2.8.2",
            description="FASTA/Q toolkit for testing",
            homepage="https://example.org",
            license="MIT",
            build=BuildConfig(type="pixi-conda", conda_packages=[f"{name}==2.8.2"]),
            test=TestConfig(command=test_command),
        )

    monkeypatch.setattr(bot, "scaffold_from_bioconda", scaffold)
    monkeypatch.setattr(bot, "fetch_quay_biocontainer_tag", lambda *a, **k: None)


def test_existing_recipe_is_never_touched(tmp_path, monkeypatch):
    _fake(monkeypatch, test_command="true")  # would fail lint if written
    existing = tmp_path / "seqkit" / "2.8.2" / "recipe.yaml"
    existing.parent.mkdir(parents=True)
    existing.write_text("hand-edited\n")
    c = bot.transform_candidate(bot.ToolCandidate(name="seqkit", version="2.8.2"), tmp_path)
    assert c.status == "SKIPPED"
    assert existing.read_text() == "hand-edited\n"


def test_rejected_recipe_is_removed_with_its_new_directories(tmp_path, monkeypatch):
    _fake(monkeypatch, test_command="true")
    c = bot.transform_candidate(bot.ToolCandidate(name="seqkit", version="2.8.2"), tmp_path)
    assert c.status == "FAILED"
    assert not (tmp_path / "seqkit").exists()


def test_valid_recipe_is_written(tmp_path, monkeypatch):
    _fake(monkeypatch)
    c = bot.transform_candidate(bot.ToolCandidate(name="seqkit", version="2.8.2"), tmp_path)
    assert c.status == "TRANSFORMED"
    assert (tmp_path / "seqkit" / "2.8.2" / "recipe.yaml").is_file()


def test_candidates_come_from_channeldata_only(tmp_path, monkeypatch):
    """Recent packages with a Linux build, newest first; old, macOS-only and existing versions skipped."""
    import time

    import httpx

    now = time.time()
    packages = {
        "newtool": {"version": "1.0", "timestamp": now - 3600, "subdirs": ["linux-64", "osx-64"]},
        "pyonly": {"version": "0.2", "timestamp": now - 60, "subdirs": ["noarch"]},
        "mactool": {"version": "3.0", "timestamp": now - 60, "subdirs": ["osx-arm64"]},
        "oldtool": {"version": "2.0", "timestamp": now - 30 * 86400, "subdirs": ["linux-64"]},
        "seqkit": {"version": "2.8.2", "timestamp": now - 60, "subdirs": ["linux-64"]},
    }
    (tmp_path / "seqkit" / "2.8.2").mkdir(parents=True)
    (tmp_path / "seqkit" / "2.8.2" / "recipe.yaml").write_text("name: seqkit\n")
    requested = []

    def get(self, url, *a, **k):
        requested.append(url)
        return httpx.Response(200, json={"packages": packages}, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx.Client, "get", get)
    got = bot.fetch_upstream_candidates(days=7, recipes_dir=tmp_path)
    assert [(c.name, c.action) for c in got] == [("pyonly", "NEW_TOOL"), ("newtool", "NEW_TOOL")]
    assert requested == [bot.BIOCONDA_CHANNELDATA_URL]


def test_platforms_follow_bioconda_builds(tmp_path, monkeypatch):
    _fake(monkeypatch)
    for subdirs, arm in ((("linux-64", "osx-64"), False), (("linux-64", "linux-aarch64"), True), (("noarch",), True)):
        out = tmp_path / "-".join(subdirs)
        c = bot.transform_candidate(bot.ToolCandidate(name="seqkit", version="2.8.2", subdirs=subdirs), out)
        assert c.status == "TRANSFORMED"
        text = (out / "seqkit/2.8.2/recipe.yaml").read_text()
        assert "linux/amd64" in text and ("linux/arm64" in text) is arm, subdirs
