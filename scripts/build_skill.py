"""Build the installable Skill from tracked runtime sources only."""
import argparse
from pathlib import Path
import subprocess
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
NAME = "edr-gui-automation"
FILES = {
    "scripts/check_dependencies.py", "scripts/target/tests/smoke_mcp_client.py",
    "SKILL.md", "examples/open_logs.py", "scripts/edr_ga.py",
    "scripts/legacy_workflow.py", "references/element-click.md",
    "references/recording.md", "references/target-config.md",
    "scripts/target/product_specs/apps.json",
    "scripts/target/product_specs/README.md",
    "scripts/target/deploy.ps1", "scripts/target/deploy.sh",
}


def runtime_metadata():
    source = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    project, rest = source.split("[project.optional-dependencies]", 1)
    commands = "[project.scripts]" + rest.split("[project.scripts]", 1)[1]
    commands = commands.replace('packages = ["scripts/core", "scripts/target", "test_case"]',
                                'packages = ["core", "target", "test_case"]')
    extras = "[project.optional-dependencies]" + rest.split("[tool.pytest.ini_options]", 1)[0]
    return project + extras + commands.replace('"scripts/legacy_workflow.py"', '"legacy_workflow.py"').replace(
        '"config/targets.', '"../assets/targets.')


def build(output):
    paths = subprocess.check_output(["git", "ls-files", "-z", "--", "scripts/core",
                                     "scripts/target", "references"], cwd=ROOT).decode().split("\0")
    selected = set(FILES)
    for name in paths:
        path = Path(name)
        if {"tests", "tmp", "__pycache__"} & set(path.parts):
            continue
        if name.startswith(("references/", "scripts/core/")) or path.suffix == ".py" or (name.startswith("scripts/target/scripts/") and
                                   path.suffix in {".ps1", ".sh", ".swift", ".template"}):
            selected.add(name)
    with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
        for name in sorted(selected):
            archive.write(ROOT / name, f"{NAME}/{name}")
        support = subprocess.check_output(
            ["git", "ls-files", "-z", "--", "test_case/run*.py", "test_case/__init__.py",
             "test_case/conftest.py", "test_case/test_profiles.py", "sops/*.md"], cwd=ROOT,
        ).decode().split("\0")
        for path in filter(None, support):
            folder = "scripts" if path.startswith("test_case/") else "references"
            archive.write(ROOT / path, f"{NAME}/{folder}/{path}")
        for name in ("targets.example.json", "targets.schema.json"):
            archive.write(ROOT / "config" / name, f"{NAME}/assets/{name}")
        archive.writestr(f"{NAME}/scripts/pyproject.toml", runtime_metadata())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    build(parser.parse_args().output)
