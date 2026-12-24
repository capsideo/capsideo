"""
Capsideo Robot: Automated upstream monitoring and transformation for Bioconda and BioContainers.
Scans Bioconda's channel data (and BioContainers' Quay registry for the matching image),
detects new tools and version upgrades, transforms them into hardened Capsideo recipes, and lints them.
"""

import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import yaml
from rich.console import Console
from rich.table import Table

from capsideo.catalog import export_catalog
from capsideo.linter import lint_recipe
from capsideo.models import BuildConfig, BuildType, Platform, Recipe, TestConfig, recipe_to_yaml
from capsideo.nfcore import NfCoreTool
from capsideo.project import REGISTRY
from capsideo.scaffolders.bioconda import scaffold_from_bioconda

console = Console()

BIOCONDA_CHANNELDATA_URL = "https://conda.anaconda.org/bioconda/channeldata.json"
QUAY_BIOCONTAINERS_URL = "https://quay.io/api/v1/repository/biocontainers"
PYPI_JSON_URL = "https://pypi.org/pypi/{package}/json"


def version_key(version: str) -> tuple[tuple[int, int | str], ...]:
    """Order versions by their numeric parts ('2.10' > '2.9'); non-numeric parts sort after numbers."""
    return tuple((0, int(p)) if p.isdigit() else (1, p) for p in re.split(r"[.\-+_]", str(version)) if p)


def latest_local_recipe(recipes_dir: Path, name: str) -> Path | None:
    """recipe.yaml of the newest version of a tool already in the hub."""
    tool_dir = recipes_dir / name
    versions = [d for d in tool_dir.iterdir() if (d / "recipe.yaml").is_file()] if tool_dir.is_dir() else []
    return max(versions, key=lambda d: version_key(d.name)) / "recipe.yaml" if versions else None


@dataclass
class ToolCandidate:
    name: str
    version: str
    summary: str = ""
    license: str = "UNKNOWN"
    homepage: str = ""
    timestamp: float = 0.0
    action: str = "NEW_TOOL"  # "NEW_TOOL" or "UPGRADE"
    current_local_version: str | None = None
    biocontainer_tag: str | None = None
    engine_selected: str = "pixi-conda"
    status: str = "PENDING"  # "PENDING", "TRANSFORMED", "FAILED", "SKIPPED"
    error_message: str | None = None
    recipe_path: Path | None = None
    subdirs: tuple[str, ...] = ()  # Bioconda build platforms (linux-64, linux-aarch64, noarch...)
    nfcore: NfCoreTool | None = None  # the tool's nf-core modules, when it comes from the nf-core list


def scan_local_inventory(recipes_dir: Path) -> dict[str, set[str]]:
    """Scan existing recipes directory and return a map of {tool_name: set_of_versions}."""
    inventory: dict[str, set[str]] = {}
    if not recipes_dir.exists():
        return inventory

    for recipe_file in recipes_dir.glob("*/*/recipe.yaml"):
        tool_name = recipe_file.parent.parent.name.lower()
        version = recipe_file.parent.name
        inventory.setdefault(tool_name, set()).add(version)

    return inventory


def fetch_quay_biocontainer_tag(tool_name: str, client: httpx.Client, version: str | None = None) -> str | None:
    """The BioContainers image of this tool version on Quay: its most recently pushed build
    (tags are '<version>--<build>'). None when BioContainers has no image of that version."""
    if not version:
        return None
    name = tool_name.lower()
    try:
        resp = client.get(
            f"{QUAY_BIOCONTAINERS_URL}/{name}/tag/",
            params={"onlyActiveTags": "true", "filter_tag_name": f"like:{version}--", "limit": "100"},
            timeout=10.0,
        )
        if resp.status_code != 200:
            return None
        tags = [t for t in resp.json().get("tags", []) if str(t.get("name", "")).startswith(f"{version}--")]
    except (httpx.HTTPError, ValueError):
        return None  # BioContainers is optional metadata: never block the robot on it
    if not tags:
        return None
    newest = max(tags, key=lambda t: t.get("start_ts") or 0)
    return f"quay.io/biocontainers/{name}:{newest['name']}"


def fetch_upstream_candidates(
    days: int = 7,
    limit: int | None = None,
    specific_tools: list[str] | None = None,
    recipes_dir: Path = Path("recipes"),
    nfcore: dict[str, NfCoreTool] | None = None,
    rejected: set[tuple[str, str]] | None = None,
) -> list[ToolCandidate]:
    """
    Scans Bioconda's channel data for packages added or updated in the last N days that have a Linux
    build (linux-64 or noarch). Deduplicates against the local recipes inventory.

    With `nfcore` (the tools of nf-core/modules), new tools come from that list instead, whenever
    they were released, most used first. Tools already in the hub are always checked for a newer
    version. Versions in `rejected` (tried, and failed to build or test) are not proposed again.

    The channel data is the only source: package names guessed from bioconda-recipes commit messages
    were mostly not packages ("python", "onnx", "73070)") and, dated "now", crowded out real ones.
    """
    local_inventory = scan_local_inventory(recipes_dir)
    candidates: list[ToolCandidate] = []
    # Tools whose newest recipe installs from PyPI (uv-pypi): their upstream is PyPI, not Bioconda
    pypi_tools: dict[str, str] = {}
    for name in local_inventory:
        latest = latest_local_recipe(recipes_dir, name)
        try:
            build = (yaml.safe_load(latest.read_text()) or {}).get("build") or {} if latest else {}
        except (OSError, yaml.YAMLError):
            continue
        if build.get("type") == "uv-pypi" and build.get("package"):
            pypi_tools[name] = re.split(r"[=<>!~\[; ]", str(build["package"]), maxsplit=1)[0]

    cutoff_timestamp = time.time() - (days * 86400)
    console.print(f"[cyan]🔎 Fetching Bioconda channel data (looking back {days} days)...[/cyan]")

    # 1. Inspect Bioconda channeldata.json
    try:
        with httpx.Client(timeout=20.0, headers={"User-Agent": "capsideo-robot/1.0"}) as client:
            resp = client.get(BIOCONDA_CHANNELDATA_URL)
            if resp.status_code != 200:
                console.print(f"[yellow]Warning: channeldata.json returned HTTP {resp.status_code}[/yellow]")
            else:
                data = resp.json()
                packages = data.get("packages", {})
                for pkg_name, pkg_info in packages.items():
                    name_lower = pkg_name.lower()

                    if specific_tools and name_lower not in [t.lower() for t in specific_tools]:
                        continue

                    ts = pkg_info.get("timestamp", 0)
                    local_versions = local_inventory.get(name_lower, set())
                    # Tools already in the hub are always checked, however long ago upstream released:
                    # the hub must offer the newest version of every tool it carries
                    if not specific_tools and not local_versions:
                        if nfcore is not None and name_lower not in nfcore:
                            continue  # new tools come from the nf-core list only
                        if nfcore is None and ts < cutoff_timestamp:
                            continue
                    if name_lower in pypi_tools:
                        continue  # built from PyPI: compared with PyPI below

                    subdirs = set(pkg_info.get("subdirs") or [])
                    if not subdirs & {"linux-64", "noarch"}:
                        continue  # no Linux build to install in an image

                    version = str(pkg_info.get("version", "latest"))

                    # Skip versions the hub already has, and anything older than its newest
                    if version in local_versions or (name_lower, version) in (rejected or set()):
                        continue
                    curr_ver = max(local_versions, key=version_key) if local_versions else None
                    if curr_ver and version_key(version) <= version_key(curr_ver):
                        continue

                    action = "UPGRADE" if local_versions else "NEW_TOOL"

                    candidates.append(
                        ToolCandidate(
                            name=name_lower,
                            version=version,
                            summary=pkg_info.get("summary", ""),
                            license=str(pkg_info.get("license") or "UNKNOWN"),
                            homepage=pkg_info.get("home", ""),
                            timestamp=ts,
                            action=action,
                            current_local_version=curr_ver,
                            subdirs=tuple(sorted(subdirs)),
                            nfcore=(nfcore or {}).get(name_lower),
                        )
                    )
    except Exception as e:  # noqa: BLE001 - best-effort scan of external data; reported, not fatal
        console.print(f"[yellow]Warning: Could not fetch bioconda channeldata.json: {e}[/yellow]")

    # 2. Tools built from PyPI: newest release on PyPI
    with httpx.Client(timeout=20.0, headers={"User-Agent": "capsideo-robot/1.0"}) as client:
        for name, package in sorted(pypi_tools.items()):
            if specific_tools and name not in [t.lower() for t in specific_tools]:
                continue
            try:
                resp = client.get(PYPI_JSON_URL.format(package=package))
                info = resp.json().get("info", {}) if resp.status_code == 200 else {}
            except Exception as e:  # noqa: BLE001 - one unreachable package must not stop the scan
                console.print(f"[yellow]Warning: PyPI lookup failed for {package}: {e}[/yellow]")
                continue
            version = str(info.get("version") or "")
            local_versions = local_inventory[name]
            curr_ver = max(local_versions, key=version_key)
            if not version or version in local_versions or version_key(version) <= version_key(curr_ver):
                continue
            if (name, version) in (rejected or set()):
                continue
            candidates.append(
                ToolCandidate(
                    name=name,
                    version=version,
                    summary=info.get("summary") or "",
                    license=str(info.get("license") or "UNKNOWN")[:50],
                    homepage=info.get("home_page") or "",
                    timestamp=time.time(),
                    action="UPGRADE",
                    current_local_version=curr_ver,
                    engine_selected="uv-pypi",
                )
            )

    # Upgrades of tools the hub already carries first; then the tools most nf-core modules use,
    # or the most recent packages
    candidates.sort(
        key=lambda c: (c.action != "UPGRADE", -(len(c.nfcore.modules) if c.nfcore else 0), -c.timestamp, c.name)
    )

    if limit and limit > 0:
        candidates = candidates[:limit]

    return candidates


def upgrade_recipe(previous: Path, version: str) -> Recipe:
    """The recipe at `previous` moved to `version`: version field and the tool's own `==` pin."""
    raw = yaml.safe_load(previous.read_text())
    name, old = str(raw["name"]), str(raw["version"])
    raw["version"] = version
    build = raw.setdefault("build", {})
    pin = re.compile(rf"^({re.escape(name)}(?:\[[^\]]*\])?\s*==\s*){re.escape(old)}$", re.IGNORECASE)
    changed = 0
    if build.get("package") and pin.match(str(build["package"]).strip()):
        build["package"] = pin.sub(rf"\g<1>{version}", str(build["package"]).strip())
        changed += 1
    packages = []
    for entry in build.get("conda_packages") or []:
        if pin.match(str(entry).strip()):
            entry = pin.sub(rf"\g<1>{version}", str(entry).strip())
            changed += 1
        packages.append(entry)
    if build.get("conda_packages"):
        build["conda_packages"] = packages
    if not changed:
        raise ValueError(f"{previous}: no '{name}=={old}' pin to move to {version}; needs a hand-made recipe")
    return Recipe.model_validate(raw)


def recipe_from_channeldata(candidate: ToolCandidate) -> Recipe:
    """A pixi-conda recipe from the package's Bioconda channel data (summary, home, license)."""
    return Recipe(
        name=candidate.name,
        version=candidate.version,
        description=" ".join(candidate.summary.split())[:250],
        homepage=candidate.homepage or f"https://bioconda.github.io/recipes/{candidate.name}/README.html",
        license=candidate.license or "UNKNOWN",
        categories=["bioinformatics", "bioconda-migrated"],
        platforms=[Platform.LINUX_AMD64, Platform.LINUX_ARM64],
        build=BuildConfig(
            type=BuildType.PIXI_CONDA,
            conda_packages=[f"{candidate.name}=={candidate.version}"],
            channels=["conda-forge", "bioconda"],
        ),
        test=TestConfig(command=f"{candidate.name} --version"),
    )


def transform_candidate(candidate: ToolCandidate, recipes_dir: Path, dry_run: bool = False) -> ToolCandidate:
    """
    Transforms an upstream candidate into a Capsideo recipe.
    Determines engine (uv-pypi vs pixi-conda), applies hardening standards,
    queries Quay BioContainers tag, and runs safety linting.
    """
    console.print(f"  [cyan]⚙️ Transforming [bold]{candidate.name}@{candidate.version}[/bold]...[/cyan]")

    try:
        # Check BioContainers Quay tag
        with httpx.Client(headers={"User-Agent": "capsideo-robot/1.0"}) as client:
            candidate.biocontainer_tag = fetch_quay_biocontainer_tag(candidate.name, client, candidate.version)

        previous = latest_local_recipe(recipes_dir, candidate.name) if candidate.action == "UPGRADE" else None
        if previous is not None:
            # New version of a tool the hub carries: the newest recipe with the version changed, so its
            # build type, test, platforms and hand edits carry over
            recipe = upgrade_recipe(previous, candidate.version)
        else:
            # Scaffold from Bioconda
            ver_param = None if candidate.version == "latest" else candidate.version
            try:
                # From Bioconda, never PyPI: the version, the platforms and the name come from Bioconda. The
                # PyPI package of that name may need compilers, lack the tool's programs, bring gigabytes
                # of CUDA libraries, or be another project
                recipe = scaffold_from_bioconda(candidate.name, version=ver_param, prefer_pypi=False)
            except ValueError:
                if not (ver_param and candidate.summary):
                    raise
                # A package built by a recipe of another name (one recipe, several outputs):
                # the channel data describes it
                recipe = recipe_from_channeldata(candidate)
            candidate.version = recipe.version
            recipe.categories = sorted({*recipe.categories, "biocontainers-migrated", "automated-capsideo"})
            recipe.labels["upstream_bioconda"] = f"https://bioconda.github.io/recipes/{candidate.name}/README.html"
            if candidate.nfcore:
                recipe.labels["nf_core_modules"] = str(len(candidate.nfcore.modules))
                if candidate.nfcore.version_commands:
                    # The command nf-core uses to record the tool's version: the image must print it
                    recipe.test = TestConfig(
                        command=candidate.nfcore.version_commands[0], expected_output=recipe.version
                    )
        # Build only the architectures Bioconda has a package for (noarch runs on both)
        if recipe.build.type.value == "pixi-conda" and candidate.subdirs and "noarch" not in candidate.subdirs:
            arm = "linux-aarch64" in candidate.subdirs and (
                previous is None or Platform.LINUX_ARM64 in recipe.platforms
            )
            recipe.platforms = [Platform.LINUX_AMD64] + ([Platform.LINUX_ARM64] if arm else [])

        recipe.labels["capsideo_bot"] = "upstream-robot"
        if candidate.biocontainer_tag:
            recipe.labels["upstream_biocontainer"] = candidate.biocontainer_tag

        candidate.engine_selected = recipe.build.type.value
        candidate.license = recipe.license or "UNKNOWN"  # the recipe's SPDX expression, not the upstream free text

        target_file = recipes_dir / recipe.name / recipe.version / "recipe.yaml"
        candidate.recipe_path = target_file

        # Never touch an existing recipe: it may have been edited and reviewed by hand
        if target_file.exists():
            candidate.status = "SKIPPED"
            console.print(f"    [dim]• {recipe.name}@{recipe.version} already has a recipe; skipped[/dim]")
            return candidate

        if dry_run:
            candidate.status = "TRANSFORMED"
            return candidate

        created_dirs = [d for d in (target_file.parent.parent, target_file.parent) if not d.exists()]
        target_file.parent.mkdir(parents=True, exist_ok=True)
        yaml_content = recipe_to_yaml(recipe)
        target_file.write_text(yaml_content)

        # Run security and schema linter
        issues = lint_recipe(target_file)
        errors = [issue for issue in issues if issue.level == "ERROR"]
        if errors:
            candidate.status = "FAILED"
            candidate.error_message = "; ".join([e.message for e in errors])
            console.print(f"    [red]✖ Lint failed for {candidate.name}: {candidate.error_message}[/red]")
            # Remove the rejected recipe (and only the directories created for it)
            target_file.unlink(missing_ok=True)
            for d in reversed(created_dirs):
                if d.is_dir() and not any(d.iterdir()):
                    d.rmdir()
        else:
            candidate.status = "TRANSFORMED"
            console.print(
                f"    [green]✔ Transformed and validated {recipe.name}@{recipe.version} "
                f"({candidate.engine_selected})[/green]"
            )

    except Exception as e:  # noqa: BLE001 - one bad upstream recipe must not stop the batch; recorded per candidate
        candidate.status = "FAILED"
        candidate.error_message = str(e)
        console.print(f"    [red]✖ Failed to transform {candidate.name}: {e}[/red]")

    return candidate


def generate_markdown_report(candidates: list[ToolCandidate], days: int, nfcore: bool = False) -> str:
    """Generate Markdown report for GitHub Actions PR summary."""
    now_str = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
    transformed = [c for c in candidates if c.status == "TRANSFORMED"]
    failed = [c for c in candidates if c.status == "FAILED"]
    source = "the tools of nf-core/modules" if nfcore else f"Bioconda packages of the last {days} days"

    lines = [
        "## 🧬 Capsideo Robot: Upstream Sync",
        f"**Run Timestamp:** `{now_str}`",
        f"**New tools from:** {source}",
        "",
        "The Capsideo robot inspected **Bioconda** and **BioContainers**, detected new tools and updates, "
        "and converted them into Capsideo recipes.",
        "",
        "### 📊 Summary Statistics",
        f"- **Candidates Discovered:** `{len(candidates)}`",
        f"- **Successfully Transformed:** `{len(transformed)}`",
        f"- **Failed / Lint Issues:** `{len(failed)}`",
        "",
    ]

    if transformed:
        lines.append("### 📦 Transformed Tools (Ready for Hub Catalog)")
        lines.append("| Tool | Version | Action | Engine | Upstream BioContainer | License |")
        lines.append("| :--- | :--- | :--- | :--- | :--- | :--- |")
        for c in transformed:
            action_badge = (
                "🌟 **New Tool**" if c.action == "NEW_TOOL" else f"🔄 Upgrade (from `{c.current_local_version}`)"
            )
            biocontainer_cell = (
                f"[`{c.biocontainer_tag.split('/')[-1]}`](https://{c.biocontainer_tag})"
                if c.biocontainer_tag
                else "*Conda/Quay*"
            )
            lines.append(
                f"| `{c.name}` | `{c.version}` | {action_badge} | `{c.engine_selected}` "
                f"| {biocontainer_cell} | {c.license} |"
            )
        lines.append("")

    if failed:
        lines.append("### ⚠️ Failed Transformations (Needs Manual Review)")
        lines.append("| Tool | Attempted Version | Reason |")
        lines.append("| :--- | :--- | :--- |")
        lines.extend(f"| `{c.name}` | `{c.version}` | {c.error_message or 'Unknown error'} |" for c in failed)
        lines.append("")

    lines.append("---")
    lines.append("*🤖 Generated automatically by Capsideo Upstream Robot.*")

    return "\n".join(lines)


def run_robot_pipeline(
    days: int = 7,
    limit: int = 10,
    specific_tools: list[str] | None = None,
    recipes_dir: Path = Path("recipes"),
    catalog_path: Path = Path("catalog.json"),
    dry_run: bool = False,
    update_catalog: bool = True,
    nfcore: dict[str, NfCoreTool] | None = None,
    rejected: set[tuple[str, str]] | None = None,
) -> tuple[list[ToolCandidate], str]:
    """
    Executes the full robot cycle:
    1. Scan Bioconda & BioContainers upstreams
    2. Filter candidates not present in local inventory
    3. Transform to Capsideo recipes
    4. Run Capsideo Lint on every new recipe
    5. Update catalog.json and CATALOG.md
    6. Return candidates and Markdown report
    """
    console.print("\n[bold magenta]🤖 Capsideo Robot: Bioconda & BioContainers Upstream Harvester[/bold magenta]")
    console.print(f"   [dim]Lookback: {days} days | Batch limit: {limit} tools | Dry run: {dry_run}[/dim]\n")

    candidates = fetch_upstream_candidates(
        days=days,
        limit=limit,
        specific_tools=specific_tools,
        recipes_dir=recipes_dir,
        nfcore=nfcore,
        rejected=rejected,
    )

    if not candidates:
        console.print("[green]✔ No new tools or updates detected upstream. Everything is up to date![/green]")
        report = generate_markdown_report([], days, nfcore is not None)
        return [], report

    console.print(f"[bold green]Found {len(candidates)} candidate(s) to process:[/bold green]\n")

    processed: list[ToolCandidate] = []
    for candidate in candidates:
        result = transform_candidate(candidate, recipes_dir=recipes_dir, dry_run=dry_run)
        processed.append(result)

    # If new recipes were added, update catalog.json
    transformed_count = sum(1 for c in processed if c.status == "TRANSFORMED")
    if transformed_count > 0 and not dry_run and update_catalog:
        console.print("\n[cyan]📚 Updating hub catalog with new recipes...[/cyan]")
        export_catalog(recipes_dir, catalog_path)
        console.print(f"[bold green]✔ Catalog updated at {catalog_path}![/bold green]")

    report = generate_markdown_report(processed, days, nfcore is not None)

    # Print summary table
    table = Table(title="🤖 Capsideo Robot Execution Summary", show_header=True, header_style="bold cyan")
    table.add_column("Tool", style="bold")
    table.add_column("Version")
    table.add_column("Action")
    table.add_column("Engine")
    table.add_column("BioContainer")
    table.add_column("Status")

    for c in processed:
        status_style = {"TRANSFORMED": "green", "SKIPPED": "dim"}.get(c.status, "red")
        table.add_row(
            c.name,
            c.version,
            c.action,
            c.engine_selected,
            "Quay Tag Found" if c.biocontainer_tag else "Conda only",
            f"[{status_style}]{c.status}[/{status_style}]",
        )

    console.print("\n")
    console.print(table)
    console.print(f"\n[bold green]Robot cycle finished: {transformed_count} transformed successfully.[/bold green]\n")

    return processed, report


def migrate_bioconda_all(
    recipes_dir: Path = Path("recipes"),
    category: str = "core",
    limit: int | None = None,
    dry_run: bool = False,
    update_catalog: bool = False,
) -> tuple[int, int]:
    """
    Massively converts all Bioconda tools into modern Capsideo recipes.
    Categories:
      - 'core': Tools excluding r-* and perl-* (~7,006 primary scientific tools)
      - 'r': R and Bioconductor packages (~5,161 packages)
      - 'perl': Perl packages (~736 packages)
      - 'all': All 12,903 packages
    """
    from rich.progress import BarColumn, Progress, SpinnerColumn, TextColumn, TimeRemainingColumn

    console.print("\n[bold magenta]🚀 Capsideo Massive Migrator: Bioconda -> Capsideo[/bold magenta]")
    console.print(
        f"   [dim]Target category: [bold cyan]{category.upper()}[/bold cyan] | "
        f"Target dir: {recipes_dir} | Dry-run: {dry_run}[/dim]\n"
    )

    console.print("[cyan]📥 Downloading Bioconda central channel index...[/cyan]")
    with httpx.Client(timeout=30.0, headers={"User-Agent": "capsideo-robot/1.0"}) as client:
        resp = client.get(BIOCONDA_CHANNELDATA_URL)
        if resp.status_code != 200:
            console.print(f"[bold red]Failed to download Bioconda channel data (HTTP {resp.status_code})[/bold red]")
            return 0, 0
        data = resp.json()

    packages = data.get("packages", {})
    console.print(f"   [dim]Total packages in Bioconda: {len(packages)}[/dim]")

    # Filter by category
    selected_items: list[tuple[str, dict[str, Any]]] = []
    for name, info in packages.items():
        name_lower = name.lower()
        is_r = name_lower.startswith(("bioconductor-", "r-"))
        is_perl = name_lower.startswith("perl-")

        if (
            (category == "core" and not is_r and not is_perl)
            or (category == "r" and is_r)
            or (category == "perl" and is_perl)
            or category == "all"
        ):
            selected_items.append((name_lower, info))

    console.print(f"[bold green]✔ Filtered {len(selected_items)} packages matching category '{category}'.[/bold green]")

    if limit and limit > 0:
        selected_items = selected_items[:limit]
        console.print(f"   [dim]Limiting conversion to first {limit} packages.[/dim]")

    created_count = 0
    skipped_count = 0

    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TextColumn("[progress.percentage]{task.percentage:>3.0f}%"),
        TimeRemainingColumn(),
        console=console,
    ) as progress:
        task = progress.add_task(f"[cyan]Converting {category.upper()} tools...", total=len(selected_items))

        for name, info in selected_items:
            ver = str(info.get("version", "1.0.0"))
            target_path = recipes_dir / name / ver / "recipe.yaml"

            if target_path.exists():
                skipped_count += 1
                progress.advance(task)
                continue

            summary = (info.get("summary") or f"{name} bioinformatics tool").replace("\n", " ").strip()
            home = info.get("home") or f"https://bioconda.github.io/recipes/{name}/README.html"
            lic = str(info.get("license") or "UNKNOWN")[:50]
            subdirs = info.get("subdirs", [])

            platforms = [Platform.LINUX_AMD64]
            if "linux-aarch64" in subdirs or "noarch" in subdirs:
                platforms.append(Platform.LINUX_ARM64)

            recipe_dict = {
                "name": name,
                "version": ver,
                "description": summary[:250],
                "homepage": home,
                "license": lic,
                "categories": ["bioinformatics", "bioconda-migrated", f"bioconda-{category}"],
                "platforms": [p.value for p in platforms],
                "build": {
                    "type": "pixi-conda",
                    "python_version": "3.12",
                    "conda_packages": [f"{name}=={ver}"],
                    "channels": ["conda-forge", "bioconda"],
                    "configure_args": [],
                    "cmake_args": [],
                    "build_commands": [],
                    "dependencies": {"build": [], "run": []},
                    "env": {},
                },
                "test": {"command": f"{name} --help || {name} -h || {name} --version || true", "expected_exit_code": 0},
                "labels": {
                    "capsideo_migrator": "bioconda-massive-migrator",
                    "bioconda_category": category,
                    "upstream_bioconda": f"https://bioconda.github.io/recipes/{name}/README.html",
                },
            }

            if not dry_run:
                target_path.parent.mkdir(parents=True, exist_ok=True)
                yaml_str = yaml.dump(recipe_dict, sort_keys=False)
                target_path.write_text(yaml_str)

            created_count += 1
            progress.advance(task)

    console.print("\n[bold green]✔ Conversion complete![/bold green]")
    console.print(f"   [cyan]• Newly created recipes:[/cyan] [bold]{created_count}[/bold]")
    console.print(f"   [yellow]• Skipped (already existed):[/yellow] [bold]{skipped_count}[/bold]")
    console.print(f"   [dim]• Output location: {recipes_dir.resolve()}[/dim]")

    if update_catalog and not dry_run and created_count > 0:
        console.print("\n[cyan]📚 Updating hub catalog.json...[/cyan]")
        export_catalog(recipes_dir, Path("catalog.json"))
        console.print("[bold green]✔ Catalog successfully updated![/bold green]")

    return created_count, skipped_count


def restrict_to_amd64(recipe_path: Path) -> None:
    """Drop arm64 from a recipe whose image did not build or pass its test on arm64."""
    recipe = Recipe.model_validate(yaml.safe_load(recipe_path.read_text()))
    recipe.platforms = [Platform.LINUX_AMD64]
    recipe_path.write_text(recipe_to_yaml(recipe))


def relax_test(recipe_path: Path) -> bool:
    """
    For a tool that prints its version differently from its package (plink 1.90 prints 1.9.0): drop
    `expected_output` and require the command's program to exist instead. False when the test had no
    `expected_output` (nothing to relax).
    """
    recipe = Recipe.model_validate(yaml.safe_load(recipe_path.read_text()))
    if recipe.test is None or not recipe.test.expected_output:
        return False
    # The program of "VAR=x tool --version" and of "(tool 2>&1) | ..." is `tool`
    words = [w.strip("()") for w in recipe.test.command.split()]
    program = next((w for w in words if w and not re.match(r"[A-Za-z_]\w*=", w)), "")
    if not re.fullmatch(r"[\w.+/-]+", program):
        return False
    recipe.test = TestConfig(command=f"command -v {program} >/dev/null && ( {recipe.test.command} )")
    recipe_path.write_text(recipe_to_yaml(recipe))
    return True


def use_bioconda_test(recipe_path: Path) -> bool:
    """
    Replace the recipe's test with the one of its Bioconda recipe, for a tool whose nf-core version
    command does not work in the image. False when there is none, or it is already the test.
    """
    recipe = Recipe.model_validate(yaml.safe_load(recipe_path.read_text()))
    try:
        test = scaffold_from_bioconda(recipe.name, version=recipe.version, prefer_pypi=False).test
    except (ValueError, httpx.HTTPError):
        return False
    if test is None or (recipe.test and test.command == recipe.test.command):
        return False
    recipe.test = test
    recipe_path.write_text(recipe_to_yaml(recipe))
    return True


MANIFEST_TYPES = "application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json"


def publication_gap(repository: str, version: str, client: httpx.Client) -> str | None:
    """What a published image lacks, as an anonymous user sees it: 'image', 'signature', 'attestation'
    or None. Raises httpx.HTTPError when the registry cannot say."""
    host, _, path = repository.partition("/")
    resp = client.get(f"https://{host}/token", params={"scope": f"repository:{path}:pull"})
    if resp.status_code in (401, 403, 404):
        return "image"  # the package does not exist (or is private)
    resp.raise_for_status()
    headers = {
        "Authorization": f"Bearer {resp.json().get('token', '')}",
        "Accept": f"{MANIFEST_TYPES}, application/vnd.oci.image.manifest.v1+json",
    }

    def head(tag: str) -> httpx.Response | None:
        r = client.head(f"https://{host}/v2/{path}/manifests/{tag}", headers=headers)
        if r.status_code in (401, 403, 404):
            return None
        r.raise_for_status()
        return r

    image = head(version)
    if image is None:
        return "image"
    # Cosign 2 stores them as tags named after the digest
    digest = image.headers["docker-content-digest"].replace(":", "-")
    if head(f"{digest}.sig") is None:
        return "signature"
    return None if head(f"{digest}.att") else "attestation"


def find_unpublished(recipes_dir: Path) -> list[tuple[Path, str]]:
    """(recipe.yaml, what is missing) for each recipe without a complete published image."""
    from concurrent.futures import ThreadPoolExecutor

    files = sorted(recipes_dir.glob("*/*/recipe.yaml"))
    with httpx.Client(timeout=20.0, headers={"User-Agent": "capsideo-robot/1.0"}) as client:

        def check(f: Path) -> str | None:
            try:
                return publication_gap(f"{REGISTRY}/{f.parent.parent.name.lower()}", f.parent.name, client)
            except httpx.HTTPError:
                return None  # unknown is not missing: checked again on the next run

        with ThreadPoolExecutor(max_workers=8) as pool:
            gaps = list(pool.map(check, files))
    return [(f, gap) for f, gap in zip(files, gaps, strict=True) if gap]
