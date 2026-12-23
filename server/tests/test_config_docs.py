"""Docs freshness: docs/CONFIG.md must equal what the generator
produces from server/album_config.py right now.

Run from the server/ directory:  python3 tests/test_config_docs.py
If this fails, someone changed the registry (or a behavior) without
regenerating the docs. Fix: python3 tools/gen_config_docs.py
"""
import importlib.util
import os

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
spec = importlib.util.spec_from_file_location(
    "gen", os.path.join(REPO, "tools", "gen_config_docs.py"))
gen = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gen)

expected = gen.render()
actual = open(os.path.join(REPO, "docs", "CONFIG.md")).read()
assert actual == expected, (
    "docs/CONFIG.md is stale. Run: python3 tools/gen_config_docs.py")
print("CONFIG DOCS FRESH")
