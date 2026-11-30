"""backend/package_check.py: finds and repairs half-installed packages, which
`pip check` does not see (it only reads metadata)."""
from backend import package_check


def make_package(site, name, version, files=("__init__.py",), write=True):
    info = site / f"{name}-{version}.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(f"Name: {name}\nVersion: {version}\n", encoding="utf8")
    rows = [f"{name}/{f}" for f in files] + [f"{info.name}/METADATA"]
    (info / "RECORD").write_text("".join(f"{r},,\n" for r in rows), encoding="utf8")
    if write:
        (site / name).mkdir(exist_ok=True)
        for f in files:
            (site / name / f).write_text("", encoding="utf8")
    return info


def test_complete_package_is_not_reported(tmp_path):
    make_package(tmp_path, "good", "1.0")
    assert package_check.find_broken(tmp_path) == {}


def test_package_with_missing_files_is_reported(tmp_path):
    make_package(tmp_path, "gone", "1.0", write=False)
    assert package_check.find_broken(tmp_path) == {"gone": "1.0"}


def test_missing_bytecode_and_scripts_are_not_damage(tmp_path):
    info = make_package(tmp_path, "good", "1.0")
    with (info / "RECORD").open("a", encoding="utf8") as f:
        f.write("good/__pycache__/x.cpython-313.pyc,,\n../../Scripts/good.exe,,\n")
    assert package_check.find_broken(tmp_path) == {}


def test_duplicate_metadata_is_reported_with_the_newest_version(tmp_path):
    make_package(tmp_path, "uuid_utils", "0.9.0", write=False)
    make_package(tmp_path, "uuid_utils", "0.20.0", write=False)
    assert package_check.find_broken(tmp_path) == {"uuid-utils": "0.20.0"}


def test_repair_reinstalls_the_broken_version_and_drops_stale_metadata(tmp_path):
    stale = make_package(tmp_path, "uuid_utils", "0.19.0", write=False)
    kept = make_package(tmp_path, "uuid_utils", "0.20.0", write=False)
    installed = []

    def install(requirement):
        installed.append(requirement)
        (tmp_path / "uuid_utils").mkdir()
        (tmp_path / "uuid_utils" / "__init__.py").write_text("", encoding="utf8")
        return True

    assert package_check.repair(tmp_path, install) == {}
    assert installed == ["uuid-utils==0.20.0"]
    assert kept.exists() and not stale.exists()


def test_repair_keeps_all_metadata_when_the_reinstall_fails(tmp_path):
    stale = make_package(tmp_path, "uuid_utils", "0.19.0", write=False)
    make_package(tmp_path, "uuid_utils", "0.20.0", write=False)
    assert package_check.repair(tmp_path, lambda requirement: False) == {"uuid-utils": "0.20.0"}
    assert stale.exists()
