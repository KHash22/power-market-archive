"""Keeps one open GitHub issue per current problem. Issues are public."""

LABEL = "data-alert"
BOT = "github-actions[bot]"  # who issues opened with a workflow's GITHUB_TOKEN belong to


def sync(problems, session, repo, token):
    issues_url = f"https://api.github.com/repos/{repo}/issues"
    options = {
        "headers": {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
        "timeout": 30,
    }
    current = {problem.title: problem for problem in problems}
    already_open = _open_alerts(session, issues_url, options)

    open_titles = {issue["title"] for issue in already_open}
    for title, problem in current.items():
        if title not in open_titles:
            # GitHub emails people who watch the repo or are mentioned, and owners don't always watch.
            text = f"{problem.detail}\n\n@{repo.split('/')[0]}"
            body = {"title": title, "body": text, "labels": [LABEL]}
            session.post(issues_url, json=body, **options).raise_for_status()

    for issue in already_open:
        if issue["title"] not in current:
            url = f"{issues_url}/{issue['number']}"
            comment = {"body": "This check passes again, so the issue is being closed."}
            session.post(f"{url}/comments", json=comment, **options).raise_for_status()
            session.patch(url, json={"state": "closed"}, **options).raise_for_status()


def _open_alerts(session, url, options):
    found, params = [], {"labels": LABEL, "state": "open", "per_page": 100}
    while url:
        response = session.get(url, params=params, **options)
        response.raise_for_status()
        found += [issue for issue in response.json() if _is_ours(issue)]
        url, params = response.links.get("next", {}).get("url"), None  # the next link carries the filters
    return found


def _is_ours(issue):
    return (
        "pull_request" not in issue
        and issue["user"]["login"] == BOT
        and any(label["name"] == LABEL for label in issue["labels"])
    )
