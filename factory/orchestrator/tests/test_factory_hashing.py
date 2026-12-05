"""The staleness hash: issue facts only, order-free, and stable across releases."""

from factory.orchestrator.hashing import input_hash

BASE = {"title": "t", "body": "b", "is_open": True, "parked": False, "sub_issues": [], "work_docs": []}


def test_each_fact_changes_the_hash():
    base = input_hash(**BASE)
    changes = [
        {"title": "t2"},
        {"body": "b2"},
        {"is_open": False},
        {"parked": True},
        {"sub_issues": ["o/r#1"]},
        {"work_docs": [("1-x.md", "abc")]},
    ]
    hashes = {input_hash(**(BASE | change)) for change in changes}
    assert len(hashes) == len(changes) and base not in hashes


def test_order_of_sub_issues_and_work_docs_does_not_matter():
    one = input_hash(**(BASE | {"sub_issues": ["o/r#1", "o/r#2"], "work_docs": [("a.md", "1"), ("b.md", "2")]}))
    two = input_hash(**(BASE | {"sub_issues": ["o/r#2", "o/r#1"], "work_docs": [("b.md", "2"), ("a.md", "1")]}))
    assert one == two


def test_title_and_body_are_not_confused():
    assert input_hash(**(BASE | {"title": "ab", "body": "c"})) != input_hash(**(BASE | {"title": "a", "body": "bc"}))


def test_the_value_is_pinned():
    # Changing the hash makes every assessed issue look stale at once, and every one of
    # them is then assessed again. If this fails, that is what the change does.
    assert input_hash(**BASE) == "59e4b5d34438b3169236e29b4124cb96c1d5066cf25ede181b529f0fa22c13ca"
