"""The local dataset of real buildings (test-data/buildings, never pushed): see tools/dataset.py."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
import dataset  # noqa: E402

PHONES = dataset.phones()
pytestmark = pytest.mark.skipif(not PHONES, reason="local-only test-data/buildings not present")


@pytest.fixture(scope="module")
def results():
    return {(r["building"], r["phone"]): r for r in dataset.check(PHONES)}


@pytest.mark.parametrize("which", PHONES, ids="/".join)
def test_learns_the_right_cycle_and_keeps_it(results, which):
    r = results[which]
    assert r["cycle"] is not None, "never learned"
    assert r["cycle"] == pytest.approx(r["true_cycle"], rel=0.003)
    assert r["locked"] > 0.4


@pytest.mark.parametrize("building", sorted({b for b, _ in PHONES}))
def test_phones_in_one_building_agree(results, building):
    """Two phones must place the stops at the same moments (each was judged by itself)."""
    runs = [r for (b, _), r in results.items() if b == building and r["cycle"]]
    if len(runs) < 2:
        pytest.skip("one phone")
    a, b = ({int(t // 60): last for t, st, last, stale in r["states"] if st == "locked" and not stale} for r in runs[:2])
    cycle = runs[0]["true_cycle"]
    both = sorted(a.keys() & b.keys())
    assert len(both) > 60
    apart = [abs((a[m] - b[m] + cycle / 2) % cycle - cycle / 2) for m in both]
    assert sum(x < 10 for x in apart) / len(apart) > 0.95
