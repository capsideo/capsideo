"""Capsideo robot: never overwrites existing recipes; cleans up rejected ones."""

import capsideo.bot as bot
from capsideo.models import BuildConfig, Recipe, TestConfig


def _fake(monkeypatch, test_command="seqkit version"):
    def scaffold(name, version=None, prefer_pypi=True):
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


def _hub_recipe(root, name, version, build, test="tool --help", platforms=("linux/amd64", "linux/arm64")):
    import yaml

    d = root / name / version
    d.mkdir(parents=True)
    raw = {
        "name": name,
        "version": version,
        "description": f"{name} as reviewed in the hub",
        "homepage": "https://example.org",
        "license": "MIT",
        "platforms": list(platforms),
        "build": build,
        "test": {"command": test},
    }
    (d / "recipe.yaml").write_text(yaml.safe_dump(raw))
    return d / "recipe.yaml"


def _serve(monkeypatch, channeldata, pypi=None):
    import httpx

    requested = []

    def get(self, url, *a, **k):
        requested.append(url)
        if url == bot.BIOCONDA_CHANNELDATA_URL:
            return httpx.Response(200, json={"packages": channeldata}, request=httpx.Request("GET", url))
        for pkg, version in (pypi or {}).items():
            if url == bot.PYPI_JSON_URL.format(package=pkg):
                return httpx.Response(200, json={"info": {"version": version}}, request=httpx.Request("GET", url))
        return httpx.Response(404, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx.Client, "get", get)
    return requested


def test_tools_in_the_hub_are_checked_however_old_the_release(tmp_path, monkeypatch):
    """The hub must carry the newest version: an upstream release older than the lookback still counts."""
    import time

    now = time.time()
    _hub_recipe(tmp_path, "minimap2", "2.28", {"type": "pixi-conda", "conda_packages": ["minimap2==2.28"]})
    _hub_recipe(tmp_path, "bwa", "0.7.19", {"type": "pixi-conda", "conda_packages": ["bwa==0.7.19"]})
    _hub_recipe(tmp_path, "seqkit", "2.10.0", {"type": "pixi-conda", "conda_packages": ["seqkit==2.10.0"]})
    _serve(
        monkeypatch,
        {
            "minimap2": {"version": "2.31", "timestamp": now - 200 * 86400, "subdirs": ["linux-64"]},
            "bwa": {"version": "0.7.19", "timestamp": now - 60, "subdirs": ["linux-64"]},
            "seqkit": {"version": "2.9.0", "timestamp": now - 60, "subdirs": ["linux-64"]},  # older than the hub's
            "newtool": {"version": "1.0", "timestamp": now - 60, "subdirs": ["linux-64"]},
        },
    )
    got = bot.fetch_upstream_candidates(days=7, recipes_dir=tmp_path)
    assert [(c.name, c.version, c.action, c.current_local_version) for c in got] == [
        ("minimap2", "2.31", "UPGRADE", "2.28"),
        ("newtool", "1.0", "NEW_TOOL", None),
    ]


def test_pypi_tools_are_compared_with_pypi(tmp_path, monkeypatch):
    import time

    _hub_recipe(tmp_path, "multiqc", "1.25.1", {"type": "uv-pypi", "package": "multiqc==1.25.1"})
    # Bioconda lags behind PyPI here; the PyPI release is the one proposed
    _serve(
        monkeypatch,
        {"multiqc": {"version": "1.30", "timestamp": time.time(), "subdirs": ["noarch"]}},
        pypi={"multiqc": "1.35"},
    )
    got = bot.fetch_upstream_candidates(days=7, recipes_dir=tmp_path)
    assert [(c.name, c.version, c.action, c.engine_selected) for c in got] == [
        ("multiqc", "1.35", "UPGRADE", "uv-pypi")
    ]


def test_upgrade_keeps_the_reviewed_recipe(tmp_path, monkeypatch):
    """Build type, test, platforms and other fields carry over; only the version and the tool's pin move."""
    monkeypatch.setattr(bot, "fetch_quay_biocontainer_tag", lambda *a, **k: None)
    monkeypatch.setattr(bot, "scaffold_from_bioconda", lambda *a, **k: (_ for _ in ()).throw(AssertionError))
    _hub_recipe(
        tmp_path,
        "multiqc",
        "1.25.1",
        {"type": "uv-pypi", "package": "multiqc==1.25.1", "python_version": "3.12"},
        test="python -c 'import multiqc'",
    )
    _hub_recipe(
        tmp_path,
        "samtools",
        "1.19",
        {"type": "pixi-conda", "conda_packages": ["samtools==1.19", "htslib==1.19"]},
        test="samtools --help",
        platforms=("linux/amd64",),
    )
    c = bot.transform_candidate(
        bot.ToolCandidate(name="multiqc", version="1.35", action="UPGRADE", current_local_version="1.25.1"), tmp_path
    )
    assert c.status == "TRANSFORMED", c.error_message
    import yaml

    from capsideo.models import Recipe

    r = Recipe.model_validate(yaml.safe_load((tmp_path / "multiqc/1.35/recipe.yaml").read_text()))
    assert (r.version, r.build.type.value, r.build.package, r.test.command) == (
        "1.35",
        "uv-pypi",
        "multiqc==1.35",
        "python -c 'import multiqc'",
    )
    # Bioconda has arm64 now, but the reviewed recipe chose amd64 only: that choice is kept
    c = bot.transform_candidate(
        bot.ToolCandidate(name="samtools", version="1.20", action="UPGRADE", subdirs=("linux-64", "linux-aarch64")),
        tmp_path,
    )
    assert c.status == "TRANSFORMED", c.error_message
    r = Recipe.model_validate(yaml.safe_load((tmp_path / "samtools/1.20/recipe.yaml").read_text()))
    assert r.build.conda_packages == ["samtools==1.20", "htslib==1.19"]
    assert [p.value for p in r.platforms] == ["linux/amd64"]


def test_upgrade_without_a_pin_fails_and_leaves_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "fetch_quay_biocontainer_tag", lambda *a, **k: None)
    _hub_recipe(tmp_path, "odd", "1.0", {"type": "pixi-conda", "conda_packages": ["odd-core==1.0"]})
    c = bot.transform_candidate(bot.ToolCandidate(name="odd", version="2.0", action="UPGRADE"), tmp_path)
    assert c.status == "FAILED" and "hand-made" in c.error_message
    assert not (tmp_path / "odd" / "2.0").exists()


def test_version_order_is_numeric():
    assert bot.version_key("2.10") > bot.version_key("2.9")
    assert bot.version_key("1.25.1") < bot.version_key("1.35")


def test_biocontainer_tag_is_the_newest_build_of_the_same_version(monkeypatch):
    import httpx

    seen = {}

    def get(self, url, params=None, **k):
        seen.update(url=url, params=params)
        tags = [
            {"name": "2.31--h577a1d6_0", "start_ts": 100, "last_modified": "Wed, 01 Jan 2026"},
            {"name": "2.31--h577a1d6_1", "start_ts": 200, "last_modified": "Mon, 02 Feb 2026"},
            {"name": "2.24--h7132678_1", "start_ts": 300, "last_modified": "Thu, 03 Mar 2022"},
        ]
        return httpx.Response(200, json={"tags": tags}, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx.Client, "get", get)
    with httpx.Client() as client:
        assert (
            bot.fetch_quay_biocontainer_tag("minimap2", client, "2.31")
            == "quay.io/biocontainers/minimap2:2.31--h577a1d6_1"
        )
        assert bot.fetch_quay_biocontainer_tag("minimap2", client, "9.9") is None
        assert bot.fetch_quay_biocontainer_tag("minimap2", client, None) is None
    assert seen["params"]["filter_tag_name"] == "like:9.9--"
