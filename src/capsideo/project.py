"""
Where Capsideo lives: GitHub repositories and the OCI registry namespace.

Single source of truth -- every default URL, registry prefix and upstream repository
is derived from here. The project was called Capsid until December 2026; the `capsid` GitHub
organisation and the `capsid` PyPI package belong to an unrelated tool (CaPSID).
"""

ENGINE_REPO = "capsideo/capsideo"
HUB_REPO = "capsideo/hub"
ENGINE_URL = f"https://github.com/{ENGINE_REPO}"
HUB_URL = f"https://github.com/{HUB_REPO}"

# Images are published as <REGISTRY>/<tool>:<version>
REGISTRY = "ghcr.io/capsideo"

VENDOR = "LaBiOmicS, Universidade de Mogi das Cruzes (UMC)"

# Engine version recorded in image labels and SBOMs (keep equal to pyproject.toml)
VERSION = "0.1.0"

# Hub website (GitHub Pages of the capsideo/capsideo.github.io repository), built by `capsideo site`
HUB_SITE = "https://capsideo.github.io"
