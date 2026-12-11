"""Each package imports only the Qt modules and the sibling packages its layer allows."""

import ast
from collections.abc import Iterator
from pathlib import Path

import pytest

import pam_analyzer

_SRC = Path(pam_analyzer.__file__).parent


def _imported_modules(path: Path, package: str = "") -> Iterator[str]:
    """Every module path the file imports, with `from X import Y` also yielding X.Y.

    Relative imports are resolved against package, the file's own dotted
    package, and skipped when it is not given.
    """
    for node in ast.walk(ast.parse(path.read_bytes(), filename=str(path))):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                base = node.module or ""
            elif package:
                parts = package.split(".")[: len(package.split(".")) - node.level + 1]
                base = ".".join([*parts, node.module] if node.module else parts)
            else:
                continue
            if base:
                yield base
                yield from (f"{base}.{alias.name}" for alias in node.names)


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


# The packages each package may import, so dependencies only point down the
# layers ARCHITECTURE.md describes. app is the composition root and may import all.
_ALLOWED_PACKAGES = {
    "domain": set(),
    "infrastructure": {"domain"},
    "runtime": set(),
    "session": {"domain", "infrastructure", "runtime"},
    "orchestrators": {"domain", "infrastructure", "runtime", "session"},
    "widgets": {"domain", "infrastructure"},
    "ui": {"domain", "infrastructure", "runtime", "session", "orchestrators", "widgets"},
}

# The only infrastructure names views may use directly, each with its reason.
# Everything else reaches them through a service.
_VIEW_INFRASTRUCTURE = {
    "widgets": {
        "pam_analyzer.infrastructure.audio_io",  # the spectrogram renderer reads audio itself
    },
    "ui": {
        "pam_analyzer.infrastructure.models_folder",  # the Open Models Folder menu entry
        "pam_analyzer.infrastructure.logging_setup",  # the Debug menu's log level switch
        "pam_analyzer.infrastructure.taxonomy_services.normalize_lang_code",  # shows legacy language codes
    },
}


def _package_imports(package: str) -> list[tuple[str, str]]:
    """(file, module) for every pam_analyzer module outside package that a file under package imports."""
    imports = []
    for path in sorted((_SRC / package).rglob("*.py")):
        dotted = ".".join(("pam_analyzer", *path.relative_to(_SRC).parent.parts))
        for module in _imported_modules(path, dotted):
            parts = module.split(".")
            if parts[0] == "pam_analyzer" and len(parts) > 1 and parts[1] != package and (_SRC / parts[1]).is_dir():
                imports.append((str(path.relative_to(_SRC)), module))
    return imports


@pytest.mark.parametrize("package", sorted(_ALLOWED_PACKAGES))
def test_packages_import_only_the_layers_below(package: str) -> None:
    offenders = [
        (path, module)
        for path, module in _package_imports(package)
        if module.split(".")[1] not in _ALLOWED_PACKAGES[package]
    ]
    assert offenders == []


@pytest.mark.parametrize("package", sorted(_VIEW_INFRASTRUCTURE))
def test_views_use_only_the_listed_infrastructure(package: str) -> None:
    allowed = _VIEW_INFRASTRUCTURE[package]
    # A from-import also yields its parent modules, which say nothing on their own
    parents = {".".join(m.split(".")[:i]) for m in allowed for i in range(2, m.count(".") + 1)}
    offenders = [
        (path, module)
        for path, module in _package_imports(package)
        if module.split(".")[1] == "infrastructure"
        and module not in parents
        and not any(module == m or module.startswith(f"{m}.") for m in allowed)
    ]
    assert offenders == []


def test_the_layer_check_resolves_relative_imports(tmp_path: Path) -> None:
    module = tmp_path / "m.py"
    module.write_text("from ...session import Project\nfrom . import toasts\nfrom ..models.m import M\n")
    assert sorted(_imported_modules(module, "pam_analyzer.ui.panels")) == [
        "pam_analyzer.session",
        "pam_analyzer.session.Project",
        "pam_analyzer.ui.models.m",
        "pam_analyzer.ui.models.m.M",
        "pam_analyzer.ui.panels",
        "pam_analyzer.ui.panels.toasts",
    ]
