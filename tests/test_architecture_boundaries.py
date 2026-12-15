"""Static package boundaries and Python 3.12 syntax for the streamed runtime."""

import ast
import importlib.util
import pathlib
import sys
import unittest

import dotfleet

SRC_ROOT = pathlib.Path(dotfleet.__file__).resolve().parent


def _imported_modules(tree: ast.AST, path: pathlib.Path) -> set[str]:
    """Resolve imports against the containing package, including relative forms."""
    package = ".".join(("dotfleet", *path.relative_to(SRC_ROOT).parts[:-1]))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                module = importlib.util.resolve_name("." * node.level + module, package)
            imported.add(module)
            imported.update(f"{module}.{alias.name}" for alias in node.names)
    return imported


def _in_package(module: str, package: str) -> bool:
    return module == package or module.startswith(package + ".")


class ArchitectureBoundaryTests(unittest.TestCase):
    def test_contract_and_target_runtime_use_py312_syntax_and_stdlib_imports(
        self,
    ) -> None:
        files = [
            *(SRC_ROOT / "contract").glob("*.py"),
            *(SRC_ROOT / "target_runtime").glob("*.py"),
        ]
        for path in files:
            with self.subTest(file=str(path.relative_to(SRC_ROOT))):
                tree = ast.parse(
                    path.read_text(encoding="utf-8"),
                    filename=str(path),
                    feature_version=(3, 12),
                )
                modules = _imported_modules(tree, path)
                for module in modules:
                    if module == "dotfleet" or _in_package(module, "dotfleet.contract"):
                        continue
                    if path.parent.name == "target_runtime" and _in_package(
                        module, "dotfleet.target_runtime"
                    ):
                        continue
                    self.assertTrue(
                        module.split(".", 1)[0] in sys.stdlib_module_names,
                        f"{path.name} imports non-stdlib module {module!r}",
                    )

    def test_controller_import_boundaries(self) -> None:
        boundaries = {
            "domain": (
                "dotfleet.adapters",
                "dotfleet.application",
                "dotfleet.cli",
                "dotfleet.target_runtime",
            ),
            "adapters": ("dotfleet.application", "dotfleet.cli"),
            "application": (
                "dotfleet.cli",
                "dotfleet.target_runtime",
                "shlex",
                "difflib",
            ),
            "cli": (
                "dotfleet.adapters",
                "dotfleet.target_runtime",
                "dotfleet.domain.merge",
                "dotfleet.domain.structured",
            ),
        }
        # Controller remotes.toml shares the account's private state root.
        runtime_importers = {
            "runtime_bundle.py",
            "target_transport.py",
            "controller_configuration.py",
        }
        for layer, forbidden_modules in boundaries.items():
            for path in sorted((SRC_ROOT / layer).glob("*.py")):
                modules = _imported_modules(
                    ast.parse(path.read_text(encoding="utf-8")), path
                )
                forbidden = forbidden_modules
                if layer == "adapters" and path.name not in runtime_importers:
                    forbidden += ("dotfleet.target_runtime",)
                for module in forbidden:
                    with self.subTest(
                        file=str(path.relative_to(SRC_ROOT)), forbidden=module
                    ):
                        self.assertFalse(
                            any(_in_package(item, module) for item in modules),
                            f"{layer}/{path.name} must not import {module}",
                        )


if __name__ == "__main__":
    unittest.main()
