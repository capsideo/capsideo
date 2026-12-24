"""The nf-core/modules list of tools: packages, version commands, rejections, robot ordering."""

import time

import yaml

import capsideo.bot as bot
from capsideo.nfcore import read_nfcore_modules, read_rejected

ENV = """channels: [conda-forge, bioconda]
dependencies:
{deps}
"""


def _module(root, path, deps, main_nf=""):
    d = root / "modules" / "nf-core" / path
    d.mkdir(parents=True)
    (d / "environment.yml").write_text(ENV.format(deps="\n".join(f"  - {x}" for x in deps)))
    (d / "main.nf").write_text(main_nf)


def test_packages_and_version_commands(tmp_path):
    _module(
        tmp_path,
        "bwa/mem",
        ["bioconda::bwa=0.7.19", "bioconda::samtools=1.22.1", "conda-forge::pigz=2.8"],
        """
    tuple val("${task.process}"), val('bwa'), eval('bwa 2>&1 | sed -n "s/^Version: //p"'), topic: versions, emit: v
    tuple val("${task.process}"), val('samtools'), eval("samtools version | sed '1!d;s/.* //'"), emit: s
""",
    )
    _module(
        tmp_path,
        "gatk4/markduplicates",
        ["bioconda::gatk4=4.6.2.0"],
        "tuple val(\"${task.process}\"), val('gatk4'), eval(\"gatk --version | sed -n '/GATK.*v/s/.*v//p'\"), emit: v",
    )
    # Old style: versions.yml heredoc; a Groovy variable makes the command unusable
    _module(
        tmp_path,
        "fastqc",
        ["bioconda::fastqc=0.12.1"],
        """
    script:
    \"\"\"
    cat <<-END_VERSIONS > versions.yml
    "${task.process}":
        fastqc: \\$( fastqc --version | sed '/FastQC v/!d; s/.*v//' )
        other: \\$( echo ${VERSION} )
    END_VERSIONS
    \"\"\"
""",
    )
    _module(tmp_path, "deseq2", ["bioconda::bioconductor-deseq2=1.44.0"])  # a library
    tools = read_nfcore_modules(tmp_path)
    assert sorted(tools) == ["bwa", "fastqc", "gatk4", "samtools"]  # conda-forge and R libraries left out
    assert tools["bwa"].version_commands == ['bwa 2>&1 | sed -n "s/^Version: //p"']
    assert tools["samtools"].version_commands == ["samtools version | sed '1!d;s/.* //'"]
    assert tools["gatk4"].version_commands == ["gatk --version | sed -n '/GATK.*v/s/.*v//p'"]
    assert tools["fastqc"].version_commands == ["fastqc --version | sed '/FastQC v/!d; s/.*v//'"]
    assert tools["bwa"].modules == ["bwa/mem"]


def test_rejected_file(tmp_path):
    f = tmp_path / "rejected.tsv"
    f.write_text("# tool\tversion\tdate\treason\nSentieon\t202503\t2026-12-14\ttest failed\n")
    assert read_rejected(f) == {("sentieon", "202503")}
    assert read_rejected(tmp_path / "missing.tsv") == set()


def _serve(monkeypatch, channeldata):
    import httpx

    def get(self, url, *a, **k):
        if url == bot.BIOCONDA_CHANNELDATA_URL:
            return httpx.Response(200, json={"packages": channeldata}, request=httpx.Request("GET", url))
        return httpx.Response(404, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx.Client, "get", get)


def test_new_tools_come_from_nfcore_most_used_first(tmp_path, monkeypatch):
    old = time.time() - 900 * 86400
    _module(tmp_path / "nf", "bwa/mem", ["bioconda::bwa=0.7.19", "bioconda::samtools=1.22"])
    _module(tmp_path / "nf", "samtools/sort", ["bioconda::samtools=1.22"])
    _module(tmp_path / "nf", "sentieon/dedup", ["bioconda::sentieon=202503"])
    _serve(
        monkeypatch,
        {
            "bwa": {"version": "0.7.19", "timestamp": old, "subdirs": ["linux-64"]},
            "samtools": {"version": "1.23", "timestamp": old, "subdirs": ["linux-64"]},
            "sentieon": {"version": "202503", "timestamp": old, "subdirs": ["linux-64"]},
            "brandnew": {"version": "1.0", "timestamp": time.time(), "subdirs": ["linux-64"]},  # not in nf-core
        },
    )
    recipes = tmp_path / "recipes"
    got = bot.fetch_upstream_candidates(
        recipes_dir=recipes,
        nfcore=read_nfcore_modules(tmp_path / "nf"),
        rejected={("sentieon", "202503")},
    )
    assert [(c.name, c.action) for c in got] == [("samtools", "NEW_TOOL"), ("bwa", "NEW_TOOL")]


def test_nfcore_version_command_becomes_the_test(tmp_path, monkeypatch):
    from test_bot import _fake

    _fake(monkeypatch)
    _module(
        tmp_path / "nf",
        "seqkit/stats",
        ["bioconda::seqkit=2.13.0"],
        """tuple val("${task.process}"), val('seqkit'), eval("seqkit version | sed 's/^.*v//'"), emit: v""",
    )
    nf = read_nfcore_modules(tmp_path / "nf")
    c = bot.ToolCandidate(name="seqkit", version="2.14.0", subdirs=("linux-64",), nfcore=nf["seqkit"])
    out = bot.transform_candidate(c, recipes_dir=tmp_path / "recipes")
    assert out.status == "TRANSFORMED", out.error_message
    raw = yaml.safe_load(out.recipe_path.read_text())
    assert raw["test"]["command"] == "seqkit version | sed 's/^.*v//'"
    assert raw["test"]["expected_output"] == "2.14.0"
    assert raw["labels"]["nf_core_modules"] == "1"
    assert raw["platforms"] == ["linux/amd64"]


def test_amd64_only(tmp_path):
    from test_bot import _hub_recipe

    p = _hub_recipe(tmp_path, "bwa", "0.7.19", {"type": "pixi-conda", "conda_packages": ["bwa==0.7.19"]})
    bot.restrict_to_amd64(p)
    assert yaml.safe_load(p.read_text())["platforms"] == ["linux/amd64"]


def test_package_without_a_recipe_of_its_name_uses_channeldata(tmp_path, monkeypatch):
    def no_recipe(name, version=None, prefer_pypi=True):
        raise ValueError(f"Could not find Bioconda recipe for '{name}'")

    monkeypatch.setattr(bot, "scaffold_from_bioconda", no_recipe)
    monkeypatch.setattr(bot, "fetch_quay_biocontainer_tag", lambda *a, **k: None)
    c = bot.ToolCandidate(
        name="gatk4-lite",
        version="4.7.0.0",
        summary="GATK4 published local JAR with a compact Java 17 runtime",
        license="Apache-2.0",
        homepage="https://github.com/broadinstitute/gatk",
        subdirs=("linux-64", "osx-64"),
    )
    out = bot.transform_candidate(c, recipes_dir=tmp_path)
    assert out.status == "TRANSFORMED", out.error_message
    raw = yaml.safe_load(out.recipe_path.read_text())
    assert raw["build"]["conda_packages"] == ["gatk4-lite==4.7.0.0"]
    assert raw["platforms"] == ["linux/amd64"]


def test_relax_test(tmp_path):
    from test_bot import _hub_recipe

    p = _hub_recipe(tmp_path, "plink", "1.90", {"type": "pixi-conda", "conda_packages": ["plink==1.90"]})
    raw = yaml.safe_load(p.read_text())
    raw["test"] = {"command": "plink --version 2>&1 | sed 's/^PLINK v//'", "expected_output": "1.90"}
    p.write_text(yaml.safe_dump(raw))
    assert bot.relax_test(p)
    test = yaml.safe_load(p.read_text())["test"]
    assert test["command"] == "command -v plink >/dev/null && ( plink --version 2>&1 | sed 's/^PLINK v//' )"
    assert "expected_output" not in test
    assert not bot.relax_test(p)  # nothing left to relax


def test_escapes_in_eval_commands():
    from capsideo.nfcore import _version_commands

    nf = r"""
    tuple val("${task.process}"), val('sambamba'), eval("sambamba --version 2>&1 | grep -oPm1 'sambamba \\\\K[0-9.]+'"), topic: versions
    tuple val("${task.process}"), val('snpeff'), eval("snpEff -version 2>&1 | cut -f 2 -d '\t'"), topic: versions
"""  # noqa: E501 - as in nf-core/modules
    assert _version_commands(nf) == {
        "sambamba": [r"sambamba --version 2>&1 | grep -oPm1 'sambamba \K[0-9.]+'"],
        "snpeff": ["snpEff -version 2>&1 | cut -f 2 -d '\t'"],
    }


def test_relax_test_finds_the_program(tmp_path):
    from test_bot import _hub_recipe

    for i, (command, program) in enumerate(
        [("HOME_DIR=. simpleaf --version", "simpleaf"), ("(atlas 2>&1) | grep Atlas", "atlas")]
    ):
        p = _hub_recipe(tmp_path / str(i), "x", "1.0", {"type": "pixi-conda", "conda_packages": ["x==1.0"]})
        raw = yaml.safe_load(p.read_text())
        raw["test"] = {"command": command, "expected_output": "1.0"}
        p.write_text(yaml.safe_dump(raw))
        assert bot.relax_test(p)
        assert yaml.safe_load(p.read_text())["test"]["command"].startswith(f"command -v {program} >/dev/null")


def test_bioconda_test_replaces_the_command(tmp_path, monkeypatch):
    from test_bot import _fake, _hub_recipe

    _fake(monkeypatch, test_command="GLIMPSE2_chunk --help")
    p = _hub_recipe(tmp_path, "glimpse-bio", "2.1.0", {"type": "pixi-conda", "conda_packages": ["glimpse-bio==2.1.0"]})
    assert bot.use_bioconda_test(p)
    assert yaml.safe_load(p.read_text())["test"]["command"] == "GLIMPSE2_chunk --help"
    assert not bot.use_bioconda_test(p)  # already that test


def test_unpublished_recipes(tmp_path, monkeypatch):
    import httpx
    from test_bot import _hub_recipe

    build = {"type": "pixi-conda", "conda_packages": ["x==1"]}
    for name in ("complete", "unsigned", "missing", "unknown"):
        _hub_recipe(tmp_path, name, "1.0", build)
    digest = {"docker-content-digest": "sha256:ab"}

    def request(self, url, *a, params=None, **k):
        req = httpx.Request("GET", url)
        if "unknown" in f"{url}{params}":
            return httpx.Response(503, request=req)
        if url.endswith("/token"):
            return httpx.Response(403 if "missing" in params["scope"] else 200, json={"token": "t"}, request=req)
        found = url.endswith("/1.0") or "complete" in url
        return httpx.Response(200 if found else 404, headers=digest, request=req)

    monkeypatch.setattr(httpx.Client, "get", request)
    monkeypatch.setattr(httpx.Client, "head", request)
    got = {p.parent.parent.name: gap for p, gap in bot.find_unpublished(tmp_path)}
    assert got == {"unsigned": "signature", "missing": "image"}  # a registry error is not a gap
