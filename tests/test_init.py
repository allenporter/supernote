"""Tests for top-level supernote package initialization, exports, and repository structure conformance."""

import subprocess
import sys
from pathlib import Path

import pytest

import supernote

# Repository paths
REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = REPO_ROOT / "supernote"
TEST_ROOT = REPO_ROOT / "tests"

# Required top-level package exports for supernote/__init__.py
REQUIRED_PACKAGE_EXPORTS = {"notebook", "models"}

# Test file names and directories globally excluded from 1:1 module path matching
IGNORED_TEST_FILENAMES = {"__init__.py", "conftest.py"}
IGNORED_TEST_DIRNAMES = {"fixtures", "integration"}

# Module and test naming constants for package init files
INIT_MODULE_NAME = "__init__.py"
INIT_TEST_NAME = "test_init.py"

# Test files that do not currently follow the strict 1:1 path pattern.
# As test files are renamed or refactored to match 1:1 source module paths,
# remove them from this set.
ALLOWLIST_NON_CONFORMING_TESTS = {
    # Cross-module integration test spanning conversion, metadata, OCR, embedding, and summary stages.
    "server/components/processor/test_pdf_mark_pipeline.py",
}


def test_package_exports() -> None:
    """Verify top-level package exports and attribute integrity for supernote."""
    assert hasattr(supernote, "__all__")
    assert REQUIRED_PACKAGE_EXPORTS.issubset(supernote.__all__)


def test_top_level_package_lazy_imports() -> None:
    """Verify subpackages are lazily loaded via PEP 562 __getattr__."""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, supernote; assert 'supernote.server' not in sys.modules; assert 'supernote.client' not in sys.modules",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert supernote.notebook is not None
    with pytest.raises(AttributeError):
        _ = supernote.nonexistent_submodule


def test_all_test_files_conform_to_1to1_mapping():
    """Verify each test file in tests/ corresponds 1:1 to a source module in supernote/."""
    expected_1to1 = {
        p.relative_to(SRC_ROOT).parent
        / (INIT_TEST_NAME if p.name == INIT_MODULE_NAME else f"test_{p.name}")
        for p in SRC_ROOT.rglob("*.py")
        if not any(part.startswith(".") for part in p.parts)
    }

    non_conforming = [
        str(t.relative_to(TEST_ROOT))
        for t in TEST_ROOT.rglob("*.py")
        if not any(part.startswith(".") for part in t.parts)
        and t.name not in IGNORED_TEST_FILENAMES
        and not any(
            part in IGNORED_TEST_DIRNAMES for part in t.relative_to(TEST_ROOT).parts
        )
        and t.relative_to(TEST_ROOT) not in expected_1to1
        and str(t.relative_to(TEST_ROOT)) not in ALLOWLIST_NON_CONFORMING_TESTS
    ]

    assert not non_conforming, (
        f"Found {len(non_conforming)} test file(s) that do not match the 1:1 source module structure:\n"
        + "\n".join(f"  - tests/{t}" for t in non_conforming)
        + "\n\nPlease rename/refactor the test file to match 1:1 or add it to ALLOWLIST_NON_CONFORMING_TESTS."
    )
