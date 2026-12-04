"""Library code must not import private modules or names from third-party packages.

A private module (``opentelemetry.sdk._logs``) or name (``from x import _y``) can
change or disappear in any upstream minor or patch release, which breaks installs
that resolve within our declared ranges. Arcade's own packages and the standard
library are exempt.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

LIBS_DIR = Path(__file__).resolve().parents[1]
FIRST_PARTY_PREFIX = "arcade_"


def _is_private(segment: str) -> bool:
    return segment.startswith("_") and not (segment.startswith("__") and segment.endswith("__"))


def _is_third_party(module: str) -> bool:
    top_level = module.split(".")[0]
    return not top_level.startswith(FIRST_PARTY_PREFIX) and top_level not in sys.stdlib_module_names


def private_third_party_imports(source: str) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _is_third_party(alias.name) and any(
                    _is_private(part) for part in alias.name.split(".")
                ):
                    found.append((node.lineno, alias.name))
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            if not _is_third_party(node.module):
                continue
            if any(_is_private(part) for part in node.module.split(".")):
                found.append((node.lineno, node.module))
            found.extend(
                (node.lineno, f"{node.module}.{alias.name}")
                for alias in node.names
                if _is_private(alias.name)
            )
    return found


def _library_sources() -> list[Path]:
    return sorted(
        path
        for path in LIBS_DIR.glob("arcade-*/arcade_*/**/*.py")
        if "templates" not in path.relative_to(LIBS_DIR).parts
    )


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("from opentelemetry.sdk._logs import LoggerProvider", ["opentelemetry.sdk._logs"]),
        ("import opentelemetry._logs", ["opentelemetry._logs"]),
        ("from opentelemetry import _logs", ["opentelemetry._logs"]),
        ("from loguru import logger", []),
        ("from opentelemetry import __version__", []),
        ("from os import _exit", []),
        ("from arcade_serve.fastapi import _arcade_telemetry", []),
        ("from ._internal import helper", []),
    ],
)
def test_detects_private_third_party_imports(source: str, expected: list[str]) -> None:
    assert [name for _, name in private_third_party_imports(source)] == expected


def test_library_sources_are_scanned() -> None:
    assert any(path.name == "telemetry.py" for path in _library_sources())


def test_libraries_do_not_import_private_third_party_modules() -> None:
    violations = [
        f"{path.relative_to(LIBS_DIR)}:{lineno}: {name}"
        for path in _library_sources()
        for lineno, name in private_third_party_imports(path.read_text(encoding="utf-8"))
    ]
    assert violations == []
