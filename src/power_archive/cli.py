"""Command line: run the fetchers, check their health, write the coverage report."""

import argparse
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

import psycopg
import requests

from . import alerts, coverage, health
from .http import Http
from .model import Source
from .registry import all_sources
from .runner import run_all
from .store import Store


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="power-archive")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="fetch everything published but not yet stored")
    run.add_argument("--minutes", type=float, default=20, help="stop starting new work after this long")
    run.add_argument("--only", default="", help="comma-separated beginnings of source names, such as ieso,smard")
    check = commands.add_parser("check", help="list failing sources, old data and database size")
    check.add_argument("--alert", action="store_true", help="open and close GitHub issues to match")
    report = commands.add_parser("coverage", help="write a report of what is stored")
    report.add_argument("path", type=Path)
    args = parser.parse_args(argv)

    now = datetime.now(UTC)
    sources = all_sources(Http())
    if args.command == "run" and args.only:
        sources = [s for s in sources if s.name.startswith(tuple(args.only.split(",")))]
        if not sources:
            parser.error(f"no source starts with {args.only}")
    try:
        store = Store.connect(os.environ["DATABASE_URL"])
    except Exception:
        # These logs are public. The driver's messages name the host and user, and a connection string it
        # can't read is quoted, password included. Not every such error is one of the driver's own types.
        print("Could not connect to the database. Check DATABASE_URL and that the project is running.", file=sys.stderr)
        return 1
    try:
        with store:
            return _command(args, sources, store, now)
    except psycopg.OperationalError as problem:
        print(f"The database stopped responding ({type(problem).__name__}).", file=sys.stderr)
        return 1


def _command(args: argparse.Namespace, sources: list[Source], store: Store, now: datetime) -> int:
    if args.command == "run":
        failing = run_all(sources, store, now, args.minutes * 60)
        return 1 if len(failing) == len(sources) else 0
    if args.command == "coverage":
        args.path.write_text(coverage.render(store.coverage(), now))
        return 0
    problems = health.check(store, sources, now)
    for problem in problems:
        print(f"{problem.title}: {problem.detail}")
    if args.alert:
        alerts.sync(problems, requests.Session(), os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_TOKEN"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
