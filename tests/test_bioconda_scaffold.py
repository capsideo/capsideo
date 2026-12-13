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
