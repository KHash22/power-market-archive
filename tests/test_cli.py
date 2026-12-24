from datetime import UTC, datetime, timedelta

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

    def first_run(self, source):
        return datetime(2026, 1, 1, tzinfo=UTC)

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


COMMANDS = pytest.mark.parametrize("command", [["run"], ["check"], ["coverage", "COVERAGE.md"]], ids=lambda c: c[0])
SECRETS = ("fetcher", "abc", "hun", "ter2", "db.example")


@COMMANDS
@pytest.mark.parametrize("problem", [
    psycopg.OperationalError('connection to "db.example" failed for user "fetcher.abc"'),
    UnicodeError("label too long: db.example")], ids=lambda p: type(p).__name__)
def test_a_failed_connection_reveals_nothing_about_the_database(store, monkeypatch, capsys, command, problem):
    def refuse(dsn):
        raise problem
    monkeypatch.setattr(cli.Store, "connect", refuse)
    assert cli.main(command) == 1
    shown = "".join(capsys.readouterr())
    assert "database" in shown.lower() and not [part for part in SECRETS if part in shown]


@COMMANDS
@pytest.mark.parametrize("url", [
    " postgresql://fetcher.abc:hunter2@db.example/postgres",
    "postgresql://fetcher.abc:hun%ter2@db.example/postgres",
    "postgresql://fetcher.abc:hun ter2@db.example/postgres",
    "postgresql://fetcher.abc:hun\udc80ter2@db.example/postgres"],
    ids=["leading space", "percent sign", "space", "not text"])
def test_a_malformed_connection_string_is_never_quoted(monkeypatch, capsys, command, url):
    # The driver refuses these while reading them, before it connects to anything, and quotes what it couldn't read.
    monkeypatch.setenv("DATABASE_URL", url)
    assert cli.main(command) == 1
    shown = "".join(capsys.readouterr())
    assert "DATABASE_URL" in shown and not [part for part in SECRETS if part in shown]


@COMMANDS
def test_losing_the_connection_later_reveals_nothing_either(store, monkeypatch, capsys, command):
    def drop(*args):
        raise psycopg.OperationalError('lost "db.example" for user "fetcher.abc"')
    for name in ("log_run", "coverage", "last_success"):
        monkeypatch.setattr(store, name, drop)
    assert cli.main(command) == 1
    shown = "".join(capsys.readouterr())
    assert "OperationalError" in shown and not [part for part in SECRETS if part in shown]
