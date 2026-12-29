# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Revok Contributors
#
# Regression tests for v0.4.1: the Inspector viewer ships as package-data, not
# as a package.  v0.4.0 wheels contained only `revok/inspector.py`, so
# `revok/inspector/index.html` and `revok/inspector/vendor/**` were missing and
# `build_app` crashed at import of the static route with
# `ValueError: '.../revok/inspector/vendor' does not exist` — even when the
# Inspector was disabled in config.

from __future__ import annotations

import dataclasses
import tomllib
from fnmatch import fnmatch
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

import revok
from revok.config import Config, InspectorConfig
from revok.entity_matcher import EntityMatcher
from revok.proxy import build_app
from revok.scoring import ScoringEngine
from revok.state_store import SqliteStateStore

PACKAGE_DIR = Path(revok.__file__).parent
INSPECTOR_DIR = PACKAGE_DIR / "inspector"

# Assets the viewer page loads at runtime; absence breaks `GET /inspector`.
REQUIRED_ASSETS = (
    Path("index.html"),
    Path("vendor/cytoscape.min.js"),
)


def _repo_root() -> Path | None:
    """Return the repo root if these tests run from a source checkout."""
    root = Path(__file__).resolve().parent.parent
    return root if (root / "pyproject.toml").is_file() else None


# ---------------------------------------------------------------------------
# Installed-layout assertions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("relative", REQUIRED_ASSETS, ids=lambda p: p.as_posix())
def test_inspector_asset_installed_next_to_package(relative: Path) -> None:
    """Inspector static assets sit next to the installed `revok` package."""
    asset = INSPECTOR_DIR / relative
    assert asset.is_file(), (
        f"{asset} is missing — the inspector assets are not being packaged. "
        f"Check [tool.setuptools.package-data] in pyproject.toml."
    )
    assert asset.stat().st_size > 0, f"{asset} is empty"


def test_inspector_vendor_fonts_installed() -> None:
    """The vendored webfonts are packaged too (no CDN fetch at runtime)."""
    fonts = sorted((INSPECTOR_DIR / "vendor" / "fonts").glob("*.woff2"))
    assert fonts, "no .woff2 files found under revok/inspector/vendor/fonts/"


def test_inspector_dir_is_not_a_package() -> None:
    """`revok/inspector/` stays data-only; a package would shadow inspector.py."""
    assert not (INSPECTOR_DIR / "__init__.py").exists()


# ---------------------------------------------------------------------------
# Build-configuration assertions (source checkout only)
# ---------------------------------------------------------------------------


def test_package_data_covers_every_inspector_file() -> None:
    """Every file under revok/inspector/ matches a declared package-data glob.

    Guards against adding an asset (a stylesheet, another vendored script)
    without extending the globs, which would silently drop it from wheels.
    """
    root = _repo_root()
    if root is None:
        pytest.skip("not running from a source checkout")

    with (root / "pyproject.toml").open("rb") as handle:
        pyproject = tomllib.load(handle)

    setuptools_cfg = pyproject["tool"]["setuptools"]
    patterns = setuptools_cfg["package-data"]["revok"]
    assert setuptools_cfg.get("include-package-data") is True

    for path in sorted((root / "revok" / "inspector").rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root / "revok").as_posix()
        assert any(fnmatch(relative, pattern) for pattern in patterns), (
            f"{relative} matches no package-data glob in {patterns}"
        )


def test_declared_package_data_globs_all_match_files() -> None:
    """No declared glob is dead — each one resolves to at least one file."""
    root = _repo_root()
    if root is None:
        pytest.skip("not running from a source checkout")

    with (root / "pyproject.toml").open("rb") as handle:
        patterns = tomllib.load(handle)["tool"]["setuptools"]["package-data"]["revok"]

    for pattern in patterns:
        assert list((root / "revok").glob(pattern)), f"glob matches nothing: {pattern}"


def test_version_matches_pyproject() -> None:
    """`revok.__version__` and the distribution version stay in lockstep."""
    root = _repo_root()
    if root is None:
        pytest.skip("not running from a source checkout")

    with (root / "pyproject.toml").open("rb") as handle:
        assert tomllib.load(handle)["project"]["version"] == revok.__version__


# ---------------------------------------------------------------------------
# Server startup — the failure mode the missing assets actually caused
# ---------------------------------------------------------------------------


async def _assert_server_starts(config: Config) -> None:
    """Build and start a server for *config*, asserting it comes up cleanly."""
    matcher = EntityMatcher(config.entity_matcher)
    scorer = ScoringEngine(config.scoring)
    store = SqliteStateStore(config.state_store)
    await store.open()
    try:
        app = build_app(config, store, matcher, scorer)
        async with TestClient(TestServer(app)) as client:
            resp = await client.get("/inspector")
            assert resp.status == 200
            assert "text/html" in resp.headers["Content-Type"]

            resp = await client.get("/inspector/vendor/cytoscape.min.js")
            assert resp.status == 200
            assert int(resp.headers["Content-Length"]) > 0
    finally:
        await store.close()


async def test_build_app_starts_with_inspector_enabled(minimal_config: Config) -> None:
    """build_app serves the viewer and its vendor assets when enabled."""
    config = dataclasses.replace(minimal_config, inspector=InspectorConfig(enabled=True))
    await _assert_server_starts(config)


async def test_build_app_starts_with_inspector_disabled(minimal_config: Config) -> None:
    """build_app must not raise on the static route when the Inspector is off.

    The v0.4.0 crash happened at route-registration time, so a disabled
    Inspector was no protection.
    """
    config = dataclasses.replace(
        minimal_config, inspector=InspectorConfig(enabled=False)
    )
    matcher = EntityMatcher(config.entity_matcher)
    scorer = ScoringEngine(config.scoring)
    store = SqliteStateStore(config.state_store)
    await store.open()
    try:
        app = build_app(config, store, matcher, scorer)
        async with TestClient(TestServer(app)) as client:
            resp = await client.get("/v1/inspector/graph")
            assert resp.status == 503
            assert (await resp.json())["error"] == "inspector_disabled"
    finally:
        await store.close()


async def test_build_app_survives_missing_vendor_dir(
    minimal_config: Config,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A broken install degrades to "no viewer", it does not fail to boot.

    Simulates the v0.4.0 wheel by pointing the package directory at a tree with
    `inspector.py` but no `inspector/` assets.
    """
    fake_package_dir = tmp_path / "site-packages" / "revok"
    fake_package_dir.mkdir(parents=True)
    monkeypatch.setattr("revok.proxy.__file__", str(fake_package_dir / "proxy.py"))

    matcher = EntityMatcher(minimal_config.entity_matcher)
    scorer = ScoringEngine(minimal_config.scoring)
    store = SqliteStateStore(minimal_config.state_store)
    await store.open()
    try:
        app = build_app(minimal_config, store, matcher, scorer)
        async with TestClient(TestServer(app)) as client:
            resp = await client.get("/inspector")
            assert resp.status == 404
    finally:
        await store.close()
