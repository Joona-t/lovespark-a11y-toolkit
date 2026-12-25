"""Regression and I/O-bound tests for ls-check.py single-pass walk & read cache."""

from __future__ import annotations

import builtins
import importlib.util
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load_ls_check():
    spec = importlib.util.spec_from_file_location("ls_check_mod", ROOT / "scripts" / "ls-check.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_extension_fixture(base: Path) -> Path:
    (base / "manifest.json").write_text(
        '{"manifest_version": 3, "name": "Demo", "permissions": ["storage"], '
        '"content_security_policy": {"extension_pages": "script-src \'self\'"}}'
    )
    (base / "popup.html").write_text(
        '<html lang="en"><body><div role="dialog" aria-labelledby="t">'
        '<h1 id="t">Demo</h1><link href="lib/lovespark-base.css">'
        '<script src="lib/lovespark-theme.js"></script></div></body></html>'
    )
    (base / "popup.css").write_text(
        "body { background: var(--ls-bg-gradient); }\n.btn { color: #fff; }\n"
    )
    (base / "background.js").write_text(
        "chrome.storage.local.set({ enabled: true });\n"
        "chrome.storage.local.get(['enabled'], () => {});\n"
    )
    (base / "content.js").write_text(
        "const el = document.getElementById('status');\n"
        "LoveSparkTheme.init();\n"
    )
    return base


def test_run_checks_reads_each_file_once_and_walks_once(tmp_path, monkeypatch):
    mod = _load_ls_check()
    ext_dir = _make_extension_fixture(tmp_path)

    open_counts: dict[str, int] = {}
    real_open = builtins.open

    def counting_open(file, *args, **kwargs):
        p = str(Path(file).resolve())
        if p.startswith(str(ext_dir.resolve())):
            open_counts[p] = open_counts.get(p, 0) + 1
        return real_open(file, *args, **kwargs)

    walk_calls = 0
    real_walk = os.walk

    def counting_walk(*args, **kwargs):
        nonlocal walk_calls
        walk_calls += 1
        return real_walk(*args, **kwargs)

    monkeypatch.setattr(builtins, "open", counting_open)
    monkeypatch.setattr(os, "walk", counting_walk)

    results = mod.run_checks(str(ext_dir), "extension", pre_commit=True)

    assert walk_calls == 1, f"expected 1 os.walk pass, got {walk_calls}"
    for fname in ("popup.html", "popup.css", "background.js", "content.js"):
        fpath = str((ext_dir / fname).resolve())
        assert open_counts.get(fpath, 0) == 1, f"{fname} opened {open_counts.get(fpath, 0)} times"
    assert results["security"][0].passed is True
    assert results["mv3"][0].passed is True


def test_read_cache_does_not_leak_between_runs(tmp_path):
    mod = _load_ls_check()
    ext_dir = _make_extension_fixture(tmp_path)

    r1 = mod.run_checks(str(ext_dir), "extension", pre_commit=True)
    sec1 = {c.check_id: c.passed for c in r1["security"]}
    assert sec1["SEC-INNERHTML"] is True

    # Mutate file on disk; next run_checks must see the fresh content immediately.
    (ext_dir / "content.js").write_text("el.innerHTML = 'bad';\n")
    r2 = mod.run_checks(str(ext_dir), "extension", pre_commit=True)
    sec2 = {c.check_id: c.passed for c in r2["security"]}
    assert sec2["SEC-INNERHTML"] is False
