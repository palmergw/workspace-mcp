"""workspace-mcp: shared, versioned memory for AI agents."""


def _version() -> str:
    """The version from pyproject.toml beside the package (a checkout or the image), else from the installed
    package's metadata. One source of truth: bump it in pyproject.toml only."""
    from pathlib import Path
    src = Path(__file__).resolve().parent.parent / "pyproject.toml"
    if src.is_file():
        import tomllib
        with src.open("rb") as f:
            project = tomllib.load(f).get("project", {})
        if project.get("name") == "workspace-mcp":
            return project["version"]
    from importlib.metadata import PackageNotFoundError, version
    try:
        return version("workspace-mcp")
    except PackageNotFoundError:
        return "unknown"


__version__ = _version()
