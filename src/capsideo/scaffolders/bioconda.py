"""
Bioconda Scaffolder / Migrator: imports legacy meta.yaml recipes from Bioconda and modernizes them.
"""

import re
from collections.abc import Callable

import httpx
import yaml

from capsideo.models import BuildConfig, BuildType, Platform, Recipe, TestConfig

UNRESOLVED = "unresolved"
JINJA_FILTERS: dict[str, Callable[[str], str]] = {"lower": str.lower, "upper": str.upper, "trim": str.strip}


def clean_jinja_yaml(text: str) -> tuple[str, dict[str, str]]:
    """Extract Jinja2 {% set var = "value" %} variables and substitute into YAML string."""
    variables: dict[str, str] = {}

    # Extract set variables
    for line in text.splitlines():
        match = re.search(r"{%\s*set\s+([a-zA-Z0-9_]+)\s*=\s*[\"']?([^\"'%]+)[\"']?\s*%}", line)
        if match:
            k, v = match.group(1).strip(), match.group(2).strip()
            variables[k] = v

    # Replace placeholders {{ var }} and {{ var|lower }} (the usual form of the package name);
    # anything else, such as {{ compiler('c') }} or {{ PYTHON }}, becomes UNRESOLVED
    def placeholder(m: re.Match[str]) -> str:
        var, *filters = [p.strip() for p in m.group(1).split("|")]
        value = variables.get(var)
        if value is None or any(f not in JINJA_FILTERS for f in filters):
            return UNRESOLVED
        for f in filters:
            value = JINJA_FILTERS[f](value)
        return value

    cleaned = re.sub(r"\{%.*?%\}", "", text)
    cleaned = re.sub(r"\{\{(.*?)\}\}", placeholder, cleaned)

    return cleaned, variables


def choose_test(name: str, test_data: dict, is_python: bool) -> str:
    """
    One command that shows the package works, from the `test` section of its Bioconda recipe: a
    command that runs the tool, else a check that its program exists, else an import (libraries).
    """
    commands = test_data.get("commands")
    runs, exists = [], []
    for c in commands if isinstance(commands, list) else []:
        cmd = str(c).strip()
        # `pip` is not in the images, $PREFIX and the like only exist inside conda-build, and a test
        # must not depend on a download
        found = re.fullmatch(r"""test -[xef] ["']?\$\{?PREFIX\}?/bin/([\w.+-]+)["']?""", cmd)
        if found:
            exists.append(f"command -v {found.group(1)}")
        elif cmd and not re.search(rf"{UNRESOLVED}|PREFIX|https?://|^(python -m )?pip\b", cmd):
            runs.append(cmd)
    # A recipe may first check a dependency (deeparg: `diamond --help`): prefer the tool itself
    key = re.sub(r"[^a-z0-9]", "", name.lower())
    own = [c for c in runs if key in re.sub(r"[^a-z0-9]", "", c.lower())]
    if chosen := (own or runs or exists):
        return chosen[0]
    imports = test_data.get("imports")
    modules = [str(m) for m in imports if UNRESOLVED not in str(m)] if isinstance(imports, list) else []
    if modules:
        return f'python -c "import {modules[0]}"'
    if is_python:
        return f'python -c "import {name.replace("-", "_")}"'
    return f"{name} --version"


def scaffold_from_bioconda(package_name: str, version: str | None = None, prefer_pypi: bool = True) -> Recipe:
    """
    Fetch meta.yaml from Bioconda GitHub repository and convert to modern Recipe. With `prefer_pypi`,
    a Python tool that is also on PyPI is installed from there; otherwise always from Bioconda.
    """
    # Bioconda stores recipes at recipes/{package}/meta.yaml
    url = f"https://raw.githubusercontent.com/bioconda/bioconda-recipes/master/recipes/{package_name}/meta.yaml"

    with httpx.Client(timeout=15.0) as client:
        resp = client.get(url)
        if resp.status_code != 200:
            raise ValueError(f"Could not find Bioconda recipe for '{package_name}' at {url} (HTTP {resp.status_code})")
        raw_text = resp.text

    cleaned_text, vars_dict = clean_jinja_yaml(raw_text)

    try:
        data = yaml.safe_load(cleaned_text) or {}
    except yaml.YAMLError as e:
        raise ValueError(f"Could not parse the Bioconda recipe for '{package_name}': {e}") from e
    if not isinstance(data, dict):
        raise ValueError(f"Unexpected Bioconda recipe format for '{package_name}'")

    pkg_info = data.get("package") or {}
    # The conda package name is what gets installed; meta.yaml may spell it differently (MitoSAlt)
    name = package_name.lower()
    resolved_version = str(version or pkg_info.get("version") or vars_dict.get("version") or "")
    if not resolved_version or UNRESOLVED in resolved_version:
        raise ValueError(f"Could not determine the version of '{package_name}' from its Bioconda recipe")

    # A section may be present but empty (`about:` alone), which YAML reads as None
    about = data.get("about") or {}
    summary = str(about.get("summary") or "").strip()
    if not summary or UNRESOLVED in summary:
        summary = f"{name} bioinformatics tool"
    homepage = str(about.get("home") or "")
    if not homepage or UNRESOLVED in homepage:
        homepage = f"https://bioconda.github.io/recipes/{name}/README.html"
    license_str = str(about.get("license") or "UNKNOWN")

    # Test info
    test_data = data.get("test")
    test_data = test_data if isinstance(test_data, dict) else {}

    # Check if this is a Python tool or Conda tool
    build_dict = data.get("build") or {}
    reqs = data.get("requirements")
    run_reqs = (reqs.get("run") or []) if isinstance(reqs, dict) else []

    is_python = build_dict.get("noarch") == "python" or any("python" in str(r) for r in run_reqs)
    # A compiled module names Python among its host requirements (pysam)
    host_reqs = (reqs.get("host") or []) if isinstance(reqs, dict) else []
    test_cmd = choose_test(name, test_data, is_python or any(str(r).split()[:1] == ["python"] for r in host_reqs))

    # Check if package is actually accessible on PyPI
    has_pypi = False
    if is_python and prefer_pypi:
        try:
            with httpx.Client(timeout=3.0) as client:
                has_pypi = client.head(f"https://pypi.org/pypi/{name}/json").status_code == 200
        except httpx.HTTPError:
            has_pypi = False  # PyPI unreachable: fall back to the conda package

    if is_python and has_pypi:
        # Preferred: modernize to uv-pypi if package exists on PyPI
        build_cfg = BuildConfig(type=BuildType.UV_PYPI, package=f"{name}=={resolved_version}", python_version="3.12")
    else:
        # Use Pixi with Bioconda / Conda-Forge channels for 100% compatibility and instant build!
        build_cfg = BuildConfig(
            type=BuildType.PIXI_CONDA,
            conda_packages=[f"{name}=={resolved_version}"],
            channels=["conda-forge", "bioconda"],
        )

    return Recipe(
        name=name.lower(),
        version=resolved_version,
        description=summary,
        homepage=homepage,
        license=license_str,
        categories=["bioinformatics", "bioconda-migrated"],
        platforms=[Platform.LINUX_AMD64, Platform.LINUX_ARM64],
        build=build_cfg,
        test=TestConfig(command=test_cmd, expected_output=None),
    )


# Programs that a Python tool may call and that the rule in missing_programs() would not recognise:
# from conda-forge (no Bioconda recipe), or aligners whose recipes require Python for their scripts
KNOWN_PROGRAMS = {"r-base", "openjdk", "git", "bowtie", "bowtie2", "mafft"}


def _bioconda_requirements(package: str, client: httpx.Client) -> tuple[list[str], bool] | None:
    """(run requirements, whether Python is one of the run or host requirements) of a Bioconda recipe;
    None when Bioconda has no recipe of that name."""
    resp = client.get(f"https://raw.githubusercontent.com/bioconda/bioconda-recipes/master/recipes/{package}/meta.yaml")
    if resp.status_code == 404:
        return None
    resp.raise_for_status()
    try:
        data = yaml.safe_load(clean_jinja_yaml(resp.text)[0])
    except yaml.YAMLError:
        return None
    reqs = data.get("requirements") if isinstance(data, dict) else None
    reqs = reqs if isinstance(reqs, dict) else {}

    def names(section: str) -> list[str]:
        return [m.group(0).lower() for r in reqs.get(section) or [] if (m := re.match(r"[\w.-]+", str(r)))]

    return names("run"), "python" in names("run") + names("host")


def missing_programs(package: str, requirements_lock: str) -> list[str]:
    """
    The non-Python packages (diamond, hmmer, R...) that the Bioconda recipe of a tool requires at run
    time and an image installed from PyPI lacks: PyPI installs only the tool's Python part, so its
    `--version` works and its analyses fail. Raises httpx.HTTPError when Bioconda cannot be read.
    """

    def norm(name: str) -> str:
        return re.sub(r"[-_.]+", "-", name.lower())

    locked = {norm(n) for n in re.findall(r"^([A-Za-z0-9_.-]+)==", requirements_lock, flags=re.MULTILINE)}
    with httpx.Client(timeout=20.0) as client:
        tool = _bioconda_requirements(package, client)
        missing = []
        for dep in dict.fromkeys(tool[0] if tool else []):
            if dep in ("python", UNRESOLVED) or norm(dep) in locked or dep.startswith(("lib", "htslib")):
                continue
            if dep in KNOWN_PROGRAMS:
                missing.append(dep)
                continue
            found = _bioconda_requirements(dep, client)
            if found and not found[1]:  # a Bioconda package that is not itself a Python library
                missing.append(dep)
    return missing
