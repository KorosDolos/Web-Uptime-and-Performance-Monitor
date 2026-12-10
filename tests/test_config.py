import pytest

from monitor.config import ConfigError, load_targets, normalize_database_url, parse_target


def test_normalize_database_url():
    assert normalize_database_url("postgres://u:p@h/db") == "postgresql+psycopg2://u:p@h/db"
    assert normalize_database_url("postgresql://u:p@h/db?sslmode=require") == (
        "postgresql+psycopg2://u:p@h/db?sslmode=require"
    )
    assert normalize_database_url("postgresql+psycopg2://u:p@h/db").startswith("postgresql+psycopg2://")
    assert normalize_database_url("sqlite://").startswith("sqlite")


def test_parse_target_defaults():
    t = parse_target({"name": "A", "url": "https://a.test"}, 0)
    assert (t.method, t.interval_seconds, t.timeout_seconds) == ("GET", 60, 10.0)
    assert t.status_ok(200) and t.status_ok(301) and not t.status_ok(500)


def test_parse_target_expected_status_and_keyword():
    t = parse_target({"name": "A", "url": "http://a.test", "expected_status": 204, "keyword": "ok"}, 0)
    assert t.expected_status == (204,) and t.keyword == "ok"
    assert t.status_ok(204) and not t.status_ok(200)


@pytest.mark.parametrize(
    "raw",
    [
        {"url": "https://a.test"},
        {"name": "A"},
        {"name": "A", "url": "ftp://a.test"},
        {"name": "A", "url": "https://a.test", "interval_seconds": 1},
        {"name": "A", "url": "https://a.test", "timeout_seconds": 0},
        {"name": "A", "url": "https://a.test", "headers": ["x"]},
        "not a mapping",
    ],
)
def test_parse_target_invalid(raw):
    with pytest.raises(ConfigError):
        parse_target(raw, 0)


def test_load_targets_ok_and_duplicates(tmp_path):
    good = tmp_path / "t.yaml"
    good.write_text("targets:\n  - {name: A, url: 'https://a.test'}\n  - {name: B, url: 'https://b.test'}\n")
    assert [t.name for t in load_targets(good)] == ["A", "B"]

    dup = tmp_path / "d.yaml"
    dup.write_text("targets:\n  - {name: A, url: 'https://a.test'}\n  - {name: A, url: 'https://b.test'}\n")
    with pytest.raises(ConfigError, match="Duplicate"):
        load_targets(dup)


def test_load_targets_missing_and_empty(tmp_path):
    with pytest.raises(ConfigError):
        load_targets(tmp_path / "nope.yaml")
    empty = tmp_path / "e.yaml"
    empty.write_text("targets: []\n")
    with pytest.raises(ConfigError):
        load_targets(empty)
