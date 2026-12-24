"""Bioconda meta.yaml import: Jinja variables with filters, name and unresolved fields."""

import httpx
import pytest

from capsideo.scaffolders import bioconda

META = """{% set name = "MitoSAlt" %}
{% set version = '1.1.2' %}

package:
  name: {{ name|lower }}
  version: {{ version }}

source:
  url: https://github.com/larsson-lab/{{ name }}/archive/v{{ version }}.tar.gz

requirements:
  build:
    - {{ compiler('c') }}

test:
  commands:
    - {{ PYTHON }} -c "import mitosalt"
    - mitosalt --help

about:
  home: https://github.com/larsson-lab/{{ name }}
  summary: Mitochondrial structural alterations
  license: GPL-3.0
"""


def test_filters_and_unhandled_placeholders():
    cleaned, variables = bioconda.clean_jinja_yaml(META)
    assert variables == {"name": "MitoSAlt", "version": "1.1.2"}
    assert "name: mitosalt" in cleaned
    assert "larsson-lab/MitoSAlt/archive/v1.1.2" in cleaned
    assert "- unresolved" in cleaned  # compiler('c')


def _serve(monkeypatch, text, status=200):
    monkeypatch.setattr(
        httpx.Client,
        "get",
        lambda self, url, *a, **k: httpx.Response(status, text=text, request=httpx.Request("GET", url)),
    )
    monkeypatch.setattr(
        httpx.Client, "head", lambda self, url, *a, **k: httpx.Response(404, request=httpx.Request("HEAD", url))
    )


def test_recipe_uses_package_name_and_skips_unresolved_tests(monkeypatch):
    _serve(monkeypatch, META)
    r = bioconda.scaffold_from_bioconda("mitosalt")
    assert (r.name, r.version) == ("mitosalt", "1.1.2")
    assert r.test.command == "mitosalt --help"
    assert r.homepage == "https://github.com/larsson-lab/MitoSAlt"
    assert r.build.conda_packages == ["mitosalt==1.1.2"]


def test_unresolvable_version_is_an_error(monkeypatch):
    _serve(monkeypatch, "package:\n  name: x\n  version: {{ GIT_DESCRIBE_TAG }}\n")
    with pytest.raises(ValueError, match="version"):
        bioconda.scaffold_from_bioconda("x")


def test_empty_sections_are_accepted(monkeypatch):
    # diamond, mapad: `run:` with nothing under it; glactools: `about:` or `build:` alone
    _serve(monkeypatch, "package:\n  name: x\n  version: 1.0\nbuild:\nrequirements:\n  run:\ntest:\nabout:\n")
    r = bioconda.scaffold_from_bioconda("x")
    assert (r.version, r.test.command) == ("1.0", "x --version")


@pytest.mark.parametrize(
    ("test", "is_python", "expected"),
    [
        ({"commands": ["pip check", "vcf2zarr --help"]}, True, "vcf2zarr --help"),
        ({"commands": ["test -x ${PREFIX}/bin/vt", 'vt 2>&1 | grep "Help page"']}, False, 'vt 2>&1 | grep "Help page"'),
        ({"commands": ['test -x "$PREFIX/bin/tabix"']}, False, "command -v tabix"),
        ({"commands": ["diamond --help", "x -h"]}, True, "x -h"),
        ({"commands": ["wget https://example.org/x.vcf", "xsort -h"]}, False, "xsort -h"),
        ({"imports": ["pangolin_data"]}, True, 'python -c "import pangolin_data"'),
        ({}, True, 'python -c "import x"'),
        ({}, False, "x --version"),
    ],
)
def test_choice_of_test(test, is_python, expected):
    assert bioconda.choose_test("x", test, is_python) == expected


def test_pypi_only_when_preferred(monkeypatch):
    _serve(monkeypatch, "package:\n  name: x\n  version: 1.0\nrequirements:\n  run:\n    - python\n")
    monkeypatch.setattr(
        httpx.Client, "head", lambda self, url, *a, **k: httpx.Response(200, request=httpx.Request("HEAD", url))
    )
    assert bioconda.scaffold_from_bioconda("x").build.package == "x==1.0"
    assert bioconda.scaffold_from_bioconda("x", prefer_pypi=False).build.conda_packages == ["x==1.0"]
