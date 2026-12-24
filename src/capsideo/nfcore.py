"""
The tools of nf-core/modules, as the list of tools the hub carries.

Each module of https://github.com/nf-core/modules declares its Bioconda packages with exact versions
(environment.yml) and the command that prints each tool's version (main.nf). The packages used by
any module are the bioinformatics tools in production use; the version command becomes the recipe's
test, with the version it must print.
"""

import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

# Libraries, not tools: an image of each one would not be run on its own
LIBRARY_PREFIXES = ("r-", "bioconductor-", "perl-")

_DEP = re.compile(r"^bioconda::([A-Za-z0-9_.\-]+)\s*=")
# tuple val(...), val('tool'), eval("command"), topic: versions / emit: ...
_EVAL = re.compile(r"""val\((["'])([^"']+)\1\)\s*,\s*eval\((["'])(.*?)\3\)\s*,""")
# Older modules: `tool: \$(command)` lines in a versions.yml heredoc
_HEREDOC_LINE = re.compile(r"""^\s*["']?([A-Za-z0-9_.\-]+)["']?\s*:\s*\\\$\((.*)\)\s*$""")
# A Groovy interpolation (${x} or $x not escaped as \$): the command depends on the module's variables
_GROOVY_VAR = re.compile(r"(?<!\\)\$(?:\{|[A-Za-z_])")


@dataclass
class NfCoreTool:
    package: str
    modules: list[str] = field(default_factory=list)  # e.g. ["bwa/index", "bwa/mem"]
    version_commands: list[str] = field(default_factory=list)


def _unescape(command: str, quote: str) -> str | None:
    """The shell command a Groovy string literal holds, or None when it interpolates module variables."""
    if quote == '"' and _GROOVY_VAR.search(command):
        return None
    out = command.replace("\\\\", "\x00").replace("\\$", "$").replace(f"\\{quote}", quote)
    out = out.replace("\\t", "\t").replace("\\n", "\n")  # Groovy escapes: a real tab and newline
    return out.replace("\x00", "\\").strip() or None


def _version_commands(main_nf: str) -> dict[str, list[str]]:
    """{tool name (lowercase): [shell commands printing its version]} from a module's main.nf."""
    found: dict[str, list[str]] = {}
    for _, tool, quote, command in _EVAL.findall(main_nf):
        cmd = _unescape(command, quote)
        if cmd:
            # Nextflow unescapes an eval() command once more before running it
            cmd = cmd.replace("\\\\", "\\")
            found.setdefault(tool.lower(), []).append(cmd)
    # The stub section repeats the script's heredoc; the script comes first
    for block in re.findall(r"END_VERSIONS(.*?)END_VERSIONS", main_nf, flags=re.DOTALL)[:1]:
        for line in block.splitlines():
            m = _HEREDOC_LINE.match(line)
            if m and not _GROOVY_VAR.search(m.group(2).replace("\\$", "")):
                found.setdefault(m.group(1).lower(), []).append(_unescape(m.group(2), '"') or "")
    return {k: [c for c in v if c] for k, v in found.items() if any(v)}


def _same_tool(name: str, package: str) -> bool:
    """A module's name for a tool and the conda package it comes from ('gatk' and 'gatk4')."""
    a, b = (re.sub(r"[^a-z]", "", x.lower()) for x in (name, package))
    return bool(a and b) and (a in b or b in a)


def read_nfcore_modules(modules_dir: Path) -> dict[str, NfCoreTool]:
    """
    The Bioconda packages that nf-core modules install, from a checkout of nf-core/modules
    (`modules_dir` is its root, or its modules/nf-core directory). Libraries (R, Bioconductor,
    Perl packages) are left out.
    """
    root = modules_dir / "modules" / "nf-core" if (modules_dir / "modules" / "nf-core").is_dir() else modules_dir
    if not root.is_dir():
        raise ValueError(f"{modules_dir}: not a checkout of nf-core/modules")
    tools: dict[str, NfCoreTool] = {}
    for env in sorted(root.rglob("environment.yml")):
        try:
            data = yaml.safe_load(env.read_text()) or {}
        except (OSError, yaml.YAMLError):
            continue
        deps = [
            m.group(1).lower() for d in data.get("dependencies") or [] if isinstance(d, str) and (m := _DEP.match(d))
        ]
        if not deps:
            continue
        module = env.parent.relative_to(root).as_posix()
        main_nf = env.parent / "main.nf"
        commands = _version_commands(main_nf.read_text()) if main_nf.is_file() else {}
        for package in deps:
            if package.startswith(LIBRARY_PREFIXES):
                continue
            tool = tools.setdefault(package, NfCoreTool(package))
            tool.modules.append(module)
            cmds = commands.get(package) or [
                c for name, cs in commands.items() if _same_tool(name, package) for c in cs
            ]
            tool.version_commands.extend(c for c in cmds if c not in tool.version_commands)
    return tools


def read_rejected(path: Path | None) -> set[tuple[str, str]]:
    """(tool, version) pairs the robot tried and that failed: not retried until upstream has a new version.
    File format: one `tool<TAB>version<TAB>date<TAB>reason` line per rejection; '#' starts a comment."""
    if not path or not path.is_file():
        return set()
    rejected = set()
    for line in path.read_text().splitlines():
        parts = line.split("\t")
        if len(parts) >= 2 and not line.startswith("#"):
            rejected.add((parts[0].strip().lower(), parts[1].strip()))
    return rejected
