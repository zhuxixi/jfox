"""A10: no module may construct HybridSearchEngine directly (#609)."""

from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parents[2] / "jfox"

# Allowed direct constructions:
#   search_engine.py  - the class definition and get_search_engine()'s local branch
#   search_remote.py  - RemoteSearchEngine's lazy fallback engine
ALLOWED_FILES = {"search_engine.py", "search_remote.py"}


def test_no_direct_construction_outside_allowed_files():
    offenders = []
    for path in PACKAGE_ROOT.rglob("*.py"):
        if path.name in ALLOWED_FILES:
            continue
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if "HybridSearchEngine(" in line and not line.strip().startswith("#"):
                offenders.append(f"{path.relative_to(PACKAGE_ROOT)}:{lineno}: {line.strip()}")

    assert not offenders, "direct HybridSearchEngine construction found:\n" + "\n".join(offenders)
