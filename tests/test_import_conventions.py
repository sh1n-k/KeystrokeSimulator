import ast
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
REMOVED_LEGACY_MODULES = {
    "i18n",
    "keystroke_capturer",
    "keystroke_event_editor",
    "keystroke_event_graph",
    "keystroke_event_importer",
    "keystroke_models",
    "keystroke_modkeys",
    "keystroke_processor",
    "keystroke_profile_storage",
    "keystroke_profiles",
    "keystroke_quick_event_editor",
    "keystroke_settings",
    "keystroke_simulator_app",
    "keystroke_sounds",
    "keystroke_sort_events",
    "keystroke_utils",
    "main",
    "profile_display",
    "runtime_toggle_sound_assets",
    "runtime_toggle_utils",
}


def _project_python_files() -> list[Path]:
    files: list[Path] = []
    for path in PROJECT_ROOT.rglob("*.py"):
        relative_parts = path.relative_to(PROJECT_ROOT).parts
        if any(part.startswith(".") for part in relative_parts):
            continue
        if "__pycache__" in relative_parts:
            continue
        files.append(path)
    return sorted(files)


def _legacy_import_violations(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    violations: list[str] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                import_root = alias.name.split(".", 1)[0]
                if import_root in REMOVED_LEGACY_MODULES:
                    violations.append(f"line {node.lineno}: import {alias.name}")
        elif isinstance(node, ast.ImportFrom) and node.module:
            import_root = node.module.split(".", 1)[0]
            if import_root in REMOVED_LEGACY_MODULES:
                violations.append(f"line {node.lineno}: from {node.module} import ...")

    return violations


APP_ROOT = PROJECT_ROOT / "app"
GUI_TOOLKIT_MODULES = {"tkinter", "PySide6"}
OS_SERVICE_MODULES = {
    "AppKit",
    "ApplicationServices",
    "Quartz",
    "ScreenCaptureKit",
    "ctypes",
    "mss",
    "objc",
    "pynput",
}
APP_PACKAGES = ("domain", "engine", "platform", "presenters", "storage", "ui", "utils")
# 패키지별로 import해도 되는 다른 app 패키지. 자기 패키지는 항상 허용한다.
ALLOWED_APP_PACKAGE_IMPORTS = {
    "domain": {"utils"},
    "utils": set(),
    "platform": {"domain", "utils"},
    "storage": {"domain", "utils"},
    "engine": {"domain", "platform", "utils"},
    "presenters": {"domain", "engine", "platform", "storage", "utils"},
    "ui": set(APP_PACKAGES),
}
# OS 모듈(OS_SERVICE_MODULES, win32*, pywintypes*)을 import하면 안 되는 패키지.
OS_MODULE_FORBIDDEN_PACKAGES = ("domain", "presenters", "storage", "utils")


def _app_python_files(package: str | None = None) -> list[Path]:
    base = APP_ROOT / package if package else APP_ROOT
    return sorted(
        path for path in base.rglob("*.py") if "__pycache__" not in path.parts
    )


DYNAMIC_IMPORT_FUNCS = {"import_module", "__import__"}
# 모듈 이름을 변수로 받는 동적 import helper. 이름을 정적으로 알 수 없어 경계 검사를
# 우회하므로 OS 모듈만 다루는 이 파일들에만 허용한다.
NON_LITERAL_DYNAMIC_IMPORT_ALLOWLIST = {
    "app/engine/screen_backend.py",
    "app/platform/system.py",
}


def _dynamic_import_names(tree: ast.AST) -> set[str]:
    """동적 import 함수를 부르는 이름. `from importlib import import_module as im` 별칭 포함."""
    names = set(DYNAMIC_IMPORT_FUNCS)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "importlib":
            names.update(
                alias.asname or alias.name
                for alias in node.names
                if alias.name == "import_module"
            )
    return names


def _dynamic_import_call(node: ast.AST, names: set[str]) -> ast.Call | None:
    """`importlib.import_module(...)`/`import_module(...)`/`__import__(...)` 호출."""
    if not isinstance(node, ast.Call):
        return None
    func = node.func
    if isinstance(func, ast.Attribute):
        is_dynamic = func.attr in DYNAMIC_IMPORT_FUNCS
    else:
        is_dynamic = isinstance(func, ast.Name) and func.id in names
    return node if is_dynamic else None


def _literal_module_name(call: ast.Call) -> str | None:
    """정적으로 알 수 있는 절대 모듈 이름. 변수·상대 이름(".x")이면 None."""
    first = (
        call.args[0]
        if call.args
        else next((kw.value for kw in call.keywords if kw.arg == "name"), None)
    )
    if (
        isinstance(first, ast.Constant)
        and isinstance(first.value, str)
        and first.value
        and not first.value.startswith(".")
    ):
        return first.value
    return None


def _non_literal_dynamic_imports(path: Path) -> list[int]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names = _dynamic_import_names(tree)
    return [
        call.lineno
        for node in ast.walk(tree)
        if (call := _dynamic_import_call(node, names)) is not None
        and _literal_module_name(call) is None
    ]


def _imported_modules(path: Path) -> list[tuple[int, str]]:
    """Return (line, dotted module) for every import, including nested ones.

    문자열 리터럴로 부르는 `importlib.import_module("X")`도 import로 센다.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names = _dynamic_import_names(tree)
    modules: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if (call := _dynamic_import_call(node, names)) is not None:
            if (module := _literal_module_name(call)) is not None:
                modules.append((call.lineno, module))
        elif isinstance(node, ast.Import):
            modules.extend((node.lineno, alias.name) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                raise AssertionError(
                    f"{path.relative_to(PROJECT_ROOT)}:{node.lineno}: "
                    "relative imports are not used in app/"
                )
            module = node.module or ""
            modules.append((node.lineno, module))
            # `from app import ui` imports the subpackage app.ui.
            modules.extend(
                (node.lineno, f"{module}.{alias.name}") for alias in node.names
            )
    return modules


def _is_under(module: str, package: str) -> bool:
    return module == package or module.startswith(package + ".")


def _is_os_service_module(module: str) -> bool:
    root = module.split(".", 1)[0]
    return root in OS_SERVICE_MODULES or root.startswith(("win32", "pywintypes"))


def _forbidden_app_package_import(package: str) -> Callable[[str], bool]:
    allowed = ALLOWED_APP_PACKAGE_IMPORTS[package] | {package}
    return lambda module: any(
        _is_under(module, f"app.{other}")
        for other in APP_PACKAGES
        if other not in allowed
    )


def _boundary_violations(
    files: list[Path], forbidden: Callable[[str], bool]
) -> list[str]:
    violations: list[str] = []
    for path in files:
        rel_path = path.relative_to(PROJECT_ROOT)
        for lineno, module in _imported_modules(path):
            if forbidden(module):
                violations.append(f"{rel_path}:{lineno}: {module}")
    return sorted(set(violations))


class TestImportConventions(unittest.TestCase):
    def test_project_does_not_import_removed_legacy_root_modules(self):
        violations: list[str] = []

        for path in _project_python_files():
            path_violations = _legacy_import_violations(path)
            if not path_violations:
                continue

            rel_path = path.relative_to(PROJECT_ROOT)
            violations.extend(
                f"{rel_path}: {violation}" for violation in path_violations
            )

        self.assertEqual(
            violations,
            [],
            "Removed legacy root modules must not be imported:\n"
            + "\n".join(violations),
        )

    def test_removed_legacy_root_files_are_absent(self):
        existing_paths = [
            str((PROJECT_ROOT / f"{module_name}.py").relative_to(PROJECT_ROOT))
            for module_name in sorted(REMOVED_LEGACY_MODULES)
            if (PROJECT_ROOT / f"{module_name}.py").exists()
        ]
        self.assertEqual(existing_paths, [], "\n".join(existing_paths))


class TestPackageBoundaries(unittest.TestCase):
    def test_tkinter_is_not_imported(self):
        violations = _boundary_violations(
            _project_python_files(),
            lambda module: module.split(".", 1)[0] in {"tkinter", "_tkinter"},
        )
        self.assertEqual(
            violations, [], "The UI is Qt-only:\n" + "\n".join(violations)
        )

    def test_gui_toolkits_are_imported_only_in_ui(self):
        ui_root = APP_ROOT / "ui"
        files = [path for path in _app_python_files() if ui_root not in path.parents]
        violations = _boundary_violations(
            files, lambda module: module.split(".", 1)[0] in GUI_TOOLKIT_MODULES
        )
        self.assertEqual(
            violations,
            [],
            "tkinter/PySide6 may only be imported under app/ui:\n"
            + "\n".join(violations),
        )

    def test_matrix_covers_every_app_package(self):
        packages = {
            path.name
            for path in APP_ROOT.iterdir()
            if path.is_dir() and (path / "__init__.py").exists()
        }
        self.assertEqual(packages, set(APP_PACKAGES))

    def test_app_packages_import_only_allowed_app_packages(self):
        violations = [
            violation
            for package in APP_PACKAGES
            for violation in _boundary_violations(
                _app_python_files(package), _forbidden_app_package_import(package)
            )
        ]
        self.assertEqual(
            violations,
            [],
            "app packages may only import packages listed in "
            "ALLOWED_APP_PACKAGE_IMPORTS:\n" + "\n".join(violations),
        )

    def test_os_modules_are_not_imported_outside_platform_engine_ui(self):
        files = [
            path
            for package in OS_MODULE_FORBIDDEN_PACKAGES
            for path in _app_python_files(package)
        ]
        violations = _boundary_violations(files, _is_os_service_module)
        self.assertEqual(
            violations,
            [],
            "domain/presenters/storage/utils must not import OS modules "
            "(use app/platform):\n" + "\n".join(violations),
        )

    def test_non_literal_dynamic_imports_are_allowlisted(self):
        violations = [
            f"{rel}:{lineno}"
            for path in _app_python_files()
            if (rel := path.relative_to(PROJECT_ROOT).as_posix())
            not in NON_LITERAL_DYNAMIC_IMPORT_ALLOWLIST
            for lineno in _non_literal_dynamic_imports(path)
        ]
        self.assertEqual(
            violations,
            [],
            "Dynamic imports must use a string literal so boundary checks see "
            "them:\n" + "\n".join(violations),
        )

    def test_boundary_checker_detects_forbidden_imports(self):
        sample = "\n".join(
            [
                "import importlib",
                "from importlib import import_module",
                "import tkinter as tk",
                "from app import ui",
                "from app.platform.keys import KeyUtils",
                "def f():",
                "    import win32api",
                "    from Quartz import CGEventTapCreate",
                "    importlib.import_module('AppKit')",
                "    import_module('PySide6.QtWidgets')",
                "    __import__('objc')",
                "    importlib.import_module(name)",
                "from importlib import import_module as im",
                "im('ScreenCaptureKit')",
                "importlib.import_module(name='mss')",
                "importlib.import_module('.sibling', 'app.ui')",
            ]
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sample.py"
            path.write_text(sample, encoding="utf-8")
            modules = {module for _line, module in _imported_modules(path)}
            non_literal = _non_literal_dynamic_imports(path)
        self.assertTrue(
            {
                "tkinter",
                "app.ui",
                "win32api",
                "Quartz",
                "AppKit",
                "PySide6.QtWidgets",
                "objc",
                "ScreenCaptureKit",
                "mss",
            }
            <= modules
        )
        self.assertEqual(sorted(non_literal), [12, 16])
        self.assertTrue(_is_under("app.platform.keys", "app.platform"))
        self.assertFalse(_is_under("app.platformx", "app.platform"))
        self.assertTrue(_is_os_service_module("win32api"))
        self.assertTrue(_is_os_service_module("Quartz"))
        self.assertFalse(_is_os_service_module("PIL.Image"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
