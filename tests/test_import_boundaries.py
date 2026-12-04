"""Each package imports only the Qt modules its layer allows."""

import ast
from collections.abc import Iterator
from pathlib import Path

import pytest

import pam_analyzer

_SRC = Path(pam_analyzer.__file__).parent


def _imported_modules(path: Path) -> Iterator[str]:
    """Every absolute module path the file imports, with `from X import Y` also yielding X.Y."""
    for node in ast.walk(ast.parse(path.read_bytes(), filename=str(path))):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            yield node.module
            yield from (f"{node.module}.{alias.name}" for alias in node.names)


def _pyside_imports(package: str) -> list[tuple[str, str]]:
    """(file, module) for every PySide6 or shiboken6 module a file under package imports."""
    return [
        (str(path.relative_to(_SRC)), module)
        for path in sorted((_SRC / package).rglob("*.py"))
        for module in _imported_modules(path)
        if module.split(".")[0] in ("PySide6", "shiboken6")
    ]


@pytest.mark.parametrize("package", ["domain", "infrastructure"])
def test_domain_and_infrastructure_import_no_pyside6(package: str) -> None:
    assert _pyside_imports(package) == []


@pytest.mark.parametrize("package", ["runtime", "session", "orchestrators"])
def test_service_packages_import_only_qtcore_from_pyside6(package: str) -> None:
    assert (_SRC / package / "__init__.py").exists()
    offenders = [
        (path, module)
        for path, module in _pyside_imports(package)
        if module.split(".")[0] == "PySide6" and module != "PySide6" and module.split(".")[1] != "QtCore"
    ]
    assert offenders == []


def test_the_boundary_check_sees_a_qtwidgets_import(tmp_path: Path) -> None:
    module = tmp_path / "m.py"
    module.write_text("from PySide6 import QtWidgets\nfrom PySide6.QtGui import QAction\n")
    assert sorted(_imported_modules(module)) == ["PySide6", "PySide6.QtGui", "PySide6.QtGui.QAction", "PySide6.QtWidgets"]
