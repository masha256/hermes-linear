"""Catalog-compliance checks on the shipped metadata and README (RET-185).

The Hermes plugin guide and the catalog admission rules ask for things no unit of plugin
code exercises: a masked install prompt for secrets, a pyproject that Hermes's package
manager treats as "installs nothing", truthful versions, and README disclosures (rule 13).
"""

from __future__ import annotations

import ast
import importlib
import re
import sys
import tomllib

import pytest

from conftest import REPO_ROOT
from hermes_yaml import safe_load

from hermes_linear.constants import PLUGIN_VERSION

MANIFEST = safe_load((REPO_ROOT / "plugin.yaml").read_text())
PYPROJECT = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())
README = (REPO_ROOT / "README.md").read_text()


def test_required_secrets_are_masked_at_install():
    # `hermes plugins install` masks the prompt only on `secret: true`
    # (hermes_cli/plugins_cmd_install.py); `password: true` is the gateway setup UI's key.
    for spec in MANIFEST["requires_env"]:
        assert spec.get("secret") is True, spec["name"]
        assert spec.get("password") is True, spec["name"]


def test_versions_agree():
    assert str(MANIFEST["version"]) == PYPROJECT["project"]["version"] == PLUGIN_VERSION


def test_manifest_v2_metadata():
    assert MANIFEST["license"] == "MIT"
    assert MANIFEST["homepage"] == "https://github.com/masha256/hermes-linear"
    assert {"gateway", "linear"} <= set(MANIFEST["tags"])


AIOHTTP_REQUIREMENT = "aiohttp>=3.14.5,<4"

# Top-level modules Hermes itself provides; every other non-stdlib import is third-party.
HERMES_CORE_MODULES = {
    "agent", "gateway", "hermes_cli", "hermes_constants", "hermes_yaml", "model_tools",
    "plugins", "pm", "tools",
}


def test_pyproject_does_not_build_the_plugin_as_a_package():
    """A pyproject with [build-system] makes Hermes's PM build the plugin as an editable
    package into every environment generation, even with no dependencies."""
    assert "build-system" not in PYPROJECT
    assert "entry-points" not in PYPROJECT["project"]


def test_pyproject_declares_aiohttp():
    """Hermes ships aiohttp in its base install only on Python 3.14+; on 3.11-3.13 it comes
    with the messaging extras alone, so the plugin must declare it (catalog review of
    NousResearch/hermes-agent#160596, RET-256). The floor matches Hermes's own pin
    (3.14.5: patched CVE family)."""
    assert PYPROJECT["project"]["dependencies"] == [AIOHTTP_REQUIREMENT]


def test_plugin_yaml_has_no_python_dependencies():
    """With a [project] table, pyproject.toml owns the declaration and Hermes ignores
    plugin.yaml python_dependencies (pm.plugin_declarations.read_python_declaration).
    A copy there would drift silently."""
    assert "python_dependencies" not in MANIFEST
    assert "pip_dependencies" not in MANIFEST


def test_hermes_reads_aiohttp_and_no_package_build():
    """What Hermes's package manager itself reads from this checkout."""
    try:
        decl = importlib.import_module("pm.plugin_declarations")
    except ImportError:
        pytest.skip("pm.plugin_declarations not in this Hermes")
    read = getattr(decl, "read_python_declaration", None)
    if read is None:
        pytest.skip("read_python_declaration not in this Hermes")
    result = read(REPO_ROOT)
    if not hasattr(result, "pyproject_installs"):
        pytest.skip("PythonDeclaration has no pyproject_installs in this Hermes")
    assert result.pyproject_installs is False
    assert tuple(result.install_requirements) == (AIOHTTP_REQUIREMENT,)


def _third_party_imports() -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for path in sorted((REPO_ROOT / "hermes_linear").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(), str(path))):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module]
            else:
                continue
            for name in names:
                top = name.split(".")[0]
                if top not in sys.stdlib_module_names and top not in HERMES_CORE_MODULES:
                    found.setdefault(top, []).append(f"{path.name}:{node.lineno}")
    return found


def test_every_third_party_import_is_declared():
    declared = {re.split(r"[\s<>=!~;\[]", req, maxsplit=1)[0].lower()
                for req in PYPROJECT["project"]["dependencies"]}
    imported = _third_party_imports()
    assert "aiohttp" in imported  # the scan itself works
    undeclared = {mod: where for mod, where in imported.items() if mod.lower() not in declared}
    assert not undeclared, f"declare in pyproject.toml [project].dependencies: {undeclared}"


def test_readme_not_affiliated_with_linear():
    assert re.search(r"not affiliated with Linear", README)
    assert "not an official" in README


@pytest.mark.parametrize("needle", [
    "api.linear.app",
    "/oauth/token",
    "storage.googleapis.com",
    "tailscale status --json",
    "hermes linear test",
    "plugin-data/linear/data.db",
    "`git`",
    "plugins.isolation: host",
])
def test_readme_discloses(needle):
    assert needle in README, needle


def test_readme_screenshots_exist():
    shots = re.findall(r"\]\((docs/screenshots/[^)]+)\)", README)
    assert len(shots) == 4
    for rel in shots:
        assert (REPO_ROOT / rel).is_file(), rel
