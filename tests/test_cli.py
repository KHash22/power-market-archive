from datetime import timedelta

import psycopg
import pytest

from power_archive import cli
from power_archive.model import Plan, Source


class Store:
    size = 100 * 1024 * 1024

    def __init__(self):
        self.runs = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def seen(self, source):
        return {}

    def log_run(self, source, *rest):
        self.runs.append(source)

    def last_success(self, source):
        return None

    def last_error(self, source):
        return "boom"

    def size_bytes(self):
        return self.size

    def coverage(self):
        return []


def broken(seen, now):
    raise OSError("down")


@pytest.fixture
def store(monkeypatch):
    fake = Store()
    monkeypatch.setenv("DATABASE_URL", "postgresql://fetcher.abc:hunter2@db.example/postgres")
    monkeypatch.setattr(cli.Store, "connect", lambda dsn: fake)
    good = Source("alpha_one", lambda seen, now: Plan([]), None, max_silence=timedelta(hours=6))
    monkeypatch.setattr(cli, "all_sources", lambda http: [good, Source("beta_one", broken, None)])
    return fake


def test_run_succeeds_when_only_some_sources_fail(store):
    assert cli.main(["run", "--minutes", "1"]) == 0
    assert store.runs == ["alpha_one", "beta_one"]


def test_run_fails_when_every_source_fails(store):
    assert cli.main(["run", "--only", "beta"]) == 1


def test_only_picks_sources_by_the_start_of_their_name(store):
    cli.main(["run", "--only", "alpha"])
    assert store.runs == ["alpha_one"]


def test_an_unknown_source_is_refused(store):
    with pytest.raises(SystemExit):
        cli.main(["run", "--only", "nothing"])


def test_check_lists_problems_without_failing_the_job(store, capsys):
    assert cli.main(["check"]) == 0
    assert "Data source failing: alpha_one" in capsys.readouterr().out


def test_check_can_raise_alerts(store, monkeypatch):
    calls = []
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setattr(cli.alerts, "sync", lambda problems, session, repo, token: calls.append((len(problems), repo, token)))
    assert cli.main(["check", "--alert"]) == 0
    assert calls == [(2, "o/r", "t")]


def test_coverage_writes_the_report(store, tmp_path):
    assert cli.main(["coverage", str(tmp_path / "COVERAGE.md")]) == 0
    assert (tmp_path / "COVERAGE.md").read_text().startswith("# Coverage")


def test_a_failed_connection_reveals_nothing_about_the_database(store, monkeypatch, capsys):
    def refuse(dsn):
        raise psycopg.OperationalError('connection to "db.example" failed for user "fetcher.abc"')
    monkeypatch.setattr(cli.Store, "connect", refuse)
    assert cli.main(["run"]) == 1
    shown = "".join(capsys.readouterr())
    assert "database" in shown.lower() and "abc" not in shown and "db.example" not in shown
