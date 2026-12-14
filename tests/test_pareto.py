import pytest

from every_travel.pareto import dominates, pareto_front


def test_dominates_requires_strictly_better_somewhere():
    assert dominates((1, 1), (2, 1))
    assert dominates((1, 1), (2, 2))
    assert not dominates((1, 1), (1, 1))  # equal: no dominance
    assert not dominates((1, 3), (2, 2))  # trade-off
    assert not dominates((2, 2), (1, 3))


def test_dominates_length_mismatch():
    with pytest.raises(ValueError):
        dominates((1,), (1, 2))


def test_front_removes_dominated_and_keeps_tradeoffs():
    items = [(100, 60), (50, 300), (120, 70), (80, 120), (80, 130)]
    front = pareto_front(items, key=lambda x: x)
    assert front == [(100, 60), (50, 300), (80, 120)]


def test_front_keeps_ties():
    items = [("a", (10, 10)), ("b", (10, 10)), ("c", (11, 11))]
    front = pareto_front(items, key=lambda x: x[1])
    assert [name for name, _ in front] == ["a", "b"]


def test_front_three_criteria():
    # Same price and duration, fewer self-transfers wins.
    items = [(50, 100, 2), (50, 100, 0), (40, 200, 3)]
    assert pareto_front(items, key=lambda x: x) == [(50, 100, 0), (40, 200, 3)]


def test_front_empty():
    assert pareto_front([], key=lambda x: x) == []


def test_no_member_of_front_is_dominated_property():
    import random

    rng = random.Random(42)
    items = [(rng.randint(0, 20), rng.randint(0, 20), rng.randint(0, 3)) for _ in range(200)]
    front = pareto_front(items, key=lambda x: x)
    for f in front:
        assert not any(dominates(o, f) for o in items)
    for item in items:
        if item not in front:
            assert any(dominates(f, item) for f in front)
