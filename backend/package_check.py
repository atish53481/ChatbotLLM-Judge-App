"""Finds and repairs half-installed packages in the environment.

An interrupted upgrade can leave a package's metadata without its files, or the
metadata of two versions at once. `pip check` reads metadata only and calls that
fine; the app then fails on import. Run by update-packages.bat:

    python -m backend.package_check            lists damage, exit code 1 if any
    python -m backend.package_check --repair   reinstalls what is damaged first

Standard library only, so it runs when third-party packages are broken.
"""
from __future__ import annotations

import csv
import re
import shutil
import subprocess
import sys
import sysconfig
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path


def _site_packages() -> Path:
    return Path(sysconfig.get_path("purelib"))


def _name(info: Path) -> str:
    return re.sub(r"[-_.]+", "-", info.stem.rpartition("-")[0]).lower()


def _version(info: Path) -> str:
    return info.stem.rpartition("-")[2]


def _version_order(info: Path) -> list[int]:
    return [int(n) for n in re.findall(r"\d+", _version(info))]


def _metadata(site: Path) -> dict[str, list[Path]]:
    """Each package's .dist-info folders, oldest version first (normally one)."""
    found = defaultdict(list)
    for info in site.glob("*.dist-info"):
        found[_name(info)].append(info)
    return {name: sorted(infos, key=_version_order) for name, infos in sorted(found.items())}


def _files_missing(info: Path, site: Path) -> bool:
    record = info / "RECORD"
    if not record.exists():
        return False
    with record.open(encoding="utf8", newline="") as f:
        paths = [row[0] for row in csv.reader(f) if row]
    # Bytecode is disposable, and scripts live outside site-packages.
    return any(not (site / p).exists() for p in paths if not p.endswith(".pyc") and not p.startswith(".."))


def find_broken(site: Path | None = None) -> dict[str, str]:
    """{package: version to reinstall} for packages with missing files or duplicate metadata."""
    site = site or _site_packages()
    return {name: _version(infos[-1]) for name, infos in _metadata(site).items()
            if len(infos) > 1 or _files_missing(infos[-1], site)}


def _pip_install(requirement: str) -> bool:
    return subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check",
                           "--force-reinstall", "--no-deps", requirement]).returncode == 0


def repair(site: Path | None = None, install: Callable[[str], bool] = _pip_install) -> dict[str, str]:
    """Reinstalls every broken package; returns those still broken."""
    site = site or _site_packages()
    for name, version in find_broken(site).items():
        # pip would uninstall only one of two versions: hide the older metadata from it.
        hidden = [(info, info.rename(info.with_name(info.name + ".stale")))
                  for info in _metadata(site)[name][:-1]]
        ok = install(f"{name}=={version}")
        for info, stale in hidden:
            if ok:
                shutil.rmtree(stale)
            else:
                stale.rename(info)
    return find_broken(site)


def main(argv: list[str]) -> int:
    before = find_broken()
    broken = repair() if "--repair" in argv and before else before
    for name in sorted(before.keys() - broken.keys()):
        print(f"Repaired half-installed package: {name}")
    for name, version in broken.items():
        print(f"Half-installed package: {name} {version}. Close everything using .venv and start again, or run "
              f".venv\\Scripts\\python -m pip install --force-reinstall --no-deps {name}=={version}")
    return 1 if broken else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
