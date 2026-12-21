import asyncio
import io
import json
import re
import time
from datetime import UTC, datetime, timedelta

import pytest

from tavla import board as core

REAL_GRAPHQL = core.graphql  # the autouse fixture swaps in a fake

NOW = datetime.now(UTC).isoformat()
JOBS = {
    "aaaa1111": {"name": "fix flaky deploy", "state": "blocked", "intent": "https://github.com/acme/infra/issues/7 look", "updatedAt": NOW, "cwd": "/Users/me/Code/my repo"},
    "bbbb2222": {"name": "chart bump", "state": "working", "intent": "bump it", "children": [{"kind": "pr", "href": "https://github.com/acme/charts/pull/40"}], "updatedAt": NOW},
    "cccc3333": {"name": "random question", "state": "done", "intent": "what is x", "output": {"result": "x is y"}, "updatedAt": NOW},
    "rev1": {"name": "review infra change", "state": "idle", "intent": "/code-review https://github.com/acme/infra/pull/60", "updatedAt": NOW},
}


def item(repo, number, title, status):
    content = {"__typename": "Issue", "number": number, "title": title, "url": f"https://github.com/{repo}/issues/{number}", "repository": {"nameWithOwner": repo}}
    return {"id": f"PVTI_{number}", "status": {"name": status}, "content": content}


PROJECTS = {
    "team": [item("acme/infra", 7, "Deploy is flaky", "Blocked")],
    "me": [item("acme/infra", 11, "Personal todo", "Todo"), item("acme/infra", 12, "Finished thing", "Done")],
    "extra": [],
}


def closed_item(repo, number, title, days_ago):
    closed_at = (datetime.now(UTC) - timedelta(days=days_ago)).isoformat()
    return {"content": {"__typename": "Issue", "number": number, "title": title, "url": f"https://github.com/{repo}/issues/{number}", "closedAt": closed_at, "repository": {"nameWithOwner": repo}}}


# The backlog project's closed items: GitHub filters on the update date only, so one closed before the window can come back.
CLOSED_PROJECTS = {"me": [closed_item("me/todo", 5, "Shipped report", 5), closed_item("me/todo", 4, "Ancient chore", 45)]}
CLOSED = {"acme/infra#20", "acme/infra#31", "me/todo#5", "me/todo#4"}
GRAPHQL_CALLS: list[str] = []
STATUS_SETS: list[dict] = []
RESUMED: list[dict] = []
# Another session's attached tab, and a shell that only mentions the session: neither is a tab on aaaa1111.
PS_OUTPUT = "ttys003  claude attach cccc3333\nttys004  grep claude attach aaaa1111\n??       claude --bg aaaa1111\n"


def fake_run(argv, timeout=60, cwd=None):
    cmd = " ".join(argv)
    if cmd.startswith("claude agents"):
        # Real shape: background rows carry id/state, interactive rows only sessionId/status.
        return json.dumps(
            [
                {"kind": "background", "id": "aaaa1111", "sessionId": "aaaa1111-x", "name": "fix flaky deploy", "state": "blocked", "status": None},
                {"kind": "interactive", "sessionId": "eeee5555-0000-0000", "name": "side chat", "status": "idle", "cwd": "/w", "startedAt": 1},
            ]
        )
    if cmd.startswith("gh search issues") and "closed" in argv:
        GRAPHQL_CALLS.append("search closed")
        assert argv[argv.index("--closed") + 1] == f">={(datetime.now(UTC) - timedelta(days=30)).date()}"
        closed_at = (datetime.now(UTC) - timedelta(days=2)).isoformat()
        return json.dumps([{"repository": {"nameWithOwner": "acme/infra"}, "number": 20, "title": "Rotated the key", "url": "https://github.com/acme/infra/issues/20", "closedAt": closed_at}])
    if cmd.startswith("gh search issues"):
        GRAPHQL_CALLS.append("search")  # gh search spends the GraphQL budget too
        return json.dumps([{"repository": {"nameWithOwner": "acme/infra"}, "number": 9, "title": "Assigned but untouched", "url": "https://github.com/acme/infra/issues/9", "updatedAt": NOW}])
    if cmd.startswith("gh issue create"):
        repo = argv[argv.index("--repo") + 1]
        return f"\nCreating issue in {repo}\n\nhttps://github.com/{repo}/issues/77\n"
    if cmd.startswith("claude --bg") and "--resume" in argv:
        RESUMED.append({"argv": argv, "cwd": cwd})
        return f"backgrounded · {argv[-1][:8]} (idle — send a prompt to start)\n"
    if cmd.startswith("claude --bg"):
        return "Started background session dddd4444\n"
    if cmd.startswith("ps "):
        return PS_OUTPUT
    raise AssertionError(f"unexpected command: {cmd}")


def parent_node(repo, number, title, total=0, completed=0):
    return {
        "number": number,
        "title": title,
        "url": f"https://github.com/{repo}/issues/{number}",
        "state": "OPEN",
        "repository": {"nameWithOwner": repo},
        "subIssuesSummary": {"total": total, "completed": completed},
    }


# Issues' own statuses (GitHub's native issue status), by key; most issues have none.
ISSUE_STATUS: dict[str, dict] = {}

# The flaky deploy belongs to an epic that has no card; the personal todo is a sub-issue of another card.
PARENTS = {"acme/infra#7": parent_node("acme/platform", 2, "Reliable rollouts", 4, 1), "acme/infra#11": parent_node("acme/infra", 9, "Assigned but untouched", 1, 0)}


def fake_graphql(query, variables=None):
    if query.strip().startswith("{ rateLimit"):
        return {"data": {"rateLimit": {"remaining": 10, "resetAt": "2030-01-01T00:00:00Z"}}}
    if "updateProjectV2ItemFieldValue" in query:
        STATUS_SETS.append(variables)
        return {"data": {"updateProjectV2ItemFieldValue": {"projectV2Item": {"id": variables["item"]}}}}
    if 'field(name: "Status")' in query:
        options = [{"id": "opt-todo", "name": "Todo"}, {"id": "opt-progress", "name": "In progress"}, {"id": "opt-blocked", "name": "Blocked"}, {"id": "opt-done", "name": "Done"}]
        GRAPHQL_CALLS.append(f"status field {variables['owner']}")
        return {"data": {"repositoryOwner": {"projectV2": {"id": f"PVT_{variables['owner']}", "field": {"id": "PVTSSF_status", "options": options}}}}}
    if "search(type: ISSUE" in query:
        GRAPHQL_CALLS.append("review search")
        assert variables["q"].startswith("is:pr")

        def pr(repo, n, author, decision, state, body=""):
            return {
                "number": n, "title": f"Change {n}", "url": f"https://github.com/{repo}/pull/{n}", "body": body, "updatedAt": NOW, "reviewDecision": decision,
                "author": {"login": author}, "repository": {"nameWithOwner": repo}, "labels": {"nodes": []},
                "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": state}}}]},
            }  # fmt: skip

        nodes = [pr("acme/infra", 412, "alice", None, "SUCCESS", "Adds a **retry** to the worker."), {}, pr("acme/web", 88, "bob", "APPROVED", "PENDING")]
        return {"data": {"search": {"nodes": nodes}}}
    if "closedAt" in query and "projectV2" in query:
        GRAPHQL_CALLS.append(f"closed project {variables['owner']}")
        assert variables["filter"].startswith("is:closed is:issue updated:>=")
        page = {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": CLOSED_PROJECTS[variables["owner"]]}
        return {"data": {"repositoryOwner": {"projectV2": {"items": page}}}}
    if "projectV2" in query:
        GRAPHQL_CALLS.append(f"project {variables['owner']}")
        page = {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": PROJECTS[variables["owner"]]}
        return {"data": {"repositoryOwner": {"projectV2": {"items": page}}}}
    GRAPHQL_CALLS.append("refs")
    data = {}
    for alias, owner, repo, num in re.findall(r'(r\d+): repository\(owner: "([^"]+)", name: "([^"]+)"\) \{ issueOrPullRequest\(number: (\d+)', query):

        def issue(n, t, r=f"{owner}/{repo}"):
            rich = n == 7
            return {
                "__typename": "Issue", "number": n, "title": t, "body": "Fails **twice** a day." if rich else "", "url": f"https://github.com/{r}/issues/{n}", "state": "CLOSED" if f"{r}#{n}" in CLOSED else "OPEN", "updatedAt": NOW,
                "repository": {"nameWithOwner": r},
                "labels": {"nodes": [{"name": "bug [p1]", "color": "d73a4a"}] if rich else []},
                "subIssuesSummary": {"total": 3 if rich else 0, "completed": 1 if rich else 0},
                "assignees": {"nodes": []},
                "parent": PARENTS.get(f"{r}#{n}"),
                "status": ISSUE_STATUS.get(f"{r}#{n}"),
                "closedByPullRequestsReferences": {"nodes": [{"number": 50, "state": "OPEN", "url": f"https://github.com/{r}/pull/50", "repository": {"nameWithOwner": r}}] if rich else []},
            }  # fmt: skip

        if repo == "infra" and num == "60":
            data[alias] = {
                "issueOrPullRequest": {
                    "__typename": "PullRequest",
                    "number": 60,
                    "state": "OPEN",
                    "url": "https://github.com/acme/infra/pull/60",
                    "repository": {"nameWithOwner": "acme/infra"},
                    "closingIssuesReferences": {"nodes": [issue(5, "Reviewed change")]},
                }
            }
        elif repo == "charts":
            data[alias] = {
                "issueOrPullRequest": {
                    "__typename": "PullRequest",
                    "number": 40,
                    "state": "MERGED",
                    "url": "https://github.com/acme/charts/pull/40",
                    "repository": {"nameWithOwner": "acme/charts"},
                    "closingIssuesReferences": {"nodes": [issue(3, "Upgrade chart", "acme/charts")]},
                }
            }
        else:
            data[alias] = {"issueOrPullRequest": issue(int(num), "Deploy is flaky" if num == "7" else f"Issue {num}")}
    return {"data": data}


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    jobs = tmp_path / "jobs"
    for jid, st in JOBS.items():
        (jobs / jid).mkdir(parents=True)
        (jobs / jid / "state.json").write_text(json.dumps(st))
    monkeypatch.setattr(core, "JOBS", jobs)
    monkeypatch.setattr(core, "TRANSCRIPTS", tmp_path / "projects")
    monkeypatch.setattr(core, "CONFIG", tmp_path / "config")
    monkeypatch.setattr(
        core, "PROJECTS", [{"owner": "me", "number": "1", "is_backlog": True}, {"owner": "team", "number": "23", "is_backlog": False}, {"owner": "extra", "number": "2", "is_backlog": False}]
    )
    monkeypatch.setattr(core, "ISSUE_REPOS", [("me/todo", "Personal"), ("team/tracker", "Team")])
    monkeypatch.setattr(core, "SESSION_CWD", tmp_path)
    monkeypatch.setattr(core, "THEME", "tavla")
    monkeypatch.setattr(core, "TERMINAL", "iterm2")
    monkeypatch.setattr(core, "UNLINKED_DAYS", 10)
    monkeypatch.setattr(core, "STATUS_FIELDS", {})
    monkeypatch.setattr(core, "REVIEW_QUERY", "")
    monkeypatch.setattr(core, "REVIEW_SKILL", "/code-review")
    monkeypatch.setattr(core, "REVIEW_AGENT", "")
    monkeypatch.setattr(core, "COORDINATOR_AGENT", "")
    monkeypatch.setattr(core, "AUTO_REVIEW", False)
    monkeypatch.setattr(core, "AUTO_COORDINATE", False)
    monkeypatch.setattr(core, "DISPATCH_MAX", 3)
    monkeypatch.setattr(core, "REVIEW_CLEANUP", True)
    monkeypatch.setattr(core, "REVIEW_CLEANUP_HOURS", 24)
    monkeypatch.setattr(core, "DETAIL_HEIGHT", 14)
    monkeypatch.setattr(core, "DETAIL_LEFT", "description")
    monkeypatch.setattr(core, "run", fake_run)
    monkeypatch.setattr(core, "graphql", fake_graphql)
    GRAPHQL_CALLS.clear()
    STATUS_SETS.clear()
    RESUMED.clear()


def test_routine_refresh_reads_github_metadata_from_cache():
    core.build_board()
    first = list(GRAPHQL_CALLS)
    assert first.count("refs") == 1 and {"search", "project team", "project me", "project extra"} <= set(first)
    assert first.count("search closed") == 1 and [c for c in first if c.startswith("closed project")] == ["closed project me"]  # backlog projects only
    GRAPHQL_CALLS.clear()
    core.build_board()
    assert GRAPHQL_CALLS == []  # search, projects and issue metadata all served from cache
    core.build_board(force=True)
    assert {"search", "refs", "project team"} <= set(GRAPHQL_CALLS)


def test_project_lists_ask_github_for_open_issues_only(monkeypatch):
    queries = []
    monkeypatch.setattr(core, "graphql", lambda query, variables=None: queries.append(query) or fake_graphql(query, variables))
    core.build_board()
    project_queries = [q for q in queries if "fieldValueByName" in q]
    assert len(project_queries) == 3 and all('query: "is:open is:issue"' in q for q in project_queries)


def test_rate_limit_pauses_github_calls_and_keeps_failing_fast(monkeypatch):
    def limited(argv, timeout=60, cwd=None):
        if argv[:3] == ["gh", "search", "issues"]:
            raise core.RateLimited("gh search issues: API rate limit exceeded")
        if argv[:3] == ["gh", "api", "rate_limit"]:
            return json.dumps({"resources": {"graphql": {"remaining": 10, "reset": 0}, "search": {"remaining": 0, "reset": 4_000_000_000}}})
        return fake_run(argv, timeout, cwd)

    monkeypatch.setattr(core, "run", limited)
    board = core.build_board()
    assert core.backoff_until() == 4_000_000_000  # the search budget's reset, not the 90s default
    assert board["isOffline"] and "paused until" in board["errors"][0]
    # Nothing about the sessions' issues is cached yet, so every recent session is unlinked.
    assert [s["id"] for s in board["unlinked"]] == ["aaaa1111", "bbbb2222", "cccc3333"]
    assert all(not c["sessions"] for c in board["cards"])

    calls = []
    monkeypatch.setattr(core, "run", lambda *a, **k: calls.append(a) or "")
    monkeypatch.setattr(core, "graphql", lambda *a, **k: calls.append(a) or {})
    board = core.build_board(force=True)
    assert [c for c in calls if c[0][:1] != ["claude"]] == []  # no GitHub call while paused; the local session listing still runs
    assert board["isOffline"] and len(board["unlinked"]) == 3


def test_paused_board_links_sessions_from_cached_github_data(monkeypatch):
    online = core.build_board()
    (core.CONFIG / "backoff.json").write_text(json.dumps({"until": 4_000_000_000}))
    calls = []
    monkeypatch.setattr(core, "run", lambda argv, timeout=60, cwd=None: calls.append(argv) or (fake_run(argv) if argv[0] == "claude" else ""))
    monkeypatch.setattr(core, "graphql", lambda *a, **k: calls.append(a) or {})
    paused = core.build_board()
    assert [c for c in calls if c[0] != "claude"] == []  # only the local session listing ran
    assert paused["isOffline"] and "cached GitHub data" in paused["errors"][0]

    def strip(b):
        return [(c["key"], [s["id"] for s in c["sessions"]]) for c in b["cards"]]

    assert strip(paused) == strip(online)
    assert [s["id"] for s in paused["unlinked"]] == [s["id"] for s in online["unlinked"]]


def test_unreachable_github_keeps_the_cached_board(monkeypatch):
    online = core.build_board()

    def no_network(argv, timeout=60, cwd=None):
        if argv[0] == "gh":
            raise RuntimeError("gh search issues: error connecting to api.github.com")
        return fake_run(argv, timeout, cwd)

    def no_graphql(query, variables=None):
        raise json.JSONDecodeError("no answer", "", 0)

    monkeypatch.setattr(core, "run", no_network)
    monkeypatch.setattr(core, "graphql", no_graphql)
    offline = core.build_board(force=True)  # every cache is asked to refresh, and none can

    def strip(b):
        return [(c["key"], c["status"], c["statusItem"], [s["id"] for s in c["sessions"]]) for c in b["cards"]]

    assert strip(offline) == strip(online)
    assert any("not readable" in e for e in offline["errors"])
    assert not core.backoff_until()  # a dead network is not a rate limit: the next refresh asks again


def test_one_unreadable_project_keeps_its_cached_statuses(monkeypatch):
    core.build_board()
    monkeypatch.setitem(PROJECTS, "me", [item("acme/infra", 11, "Personal todo", "In progress")])

    def team_down(query, variables=None):
        return {} if "projectV2" in query and variables["owner"] == "team" else fake_graphql(query, variables)

    monkeypatch.setattr(core, "graphql", team_down)
    status = {c["key"]: c["status"] for c in core.build_board(force=True)["cards"]}
    assert status["acme/infra#11"] == "In progress"  # the readable project is fresh
    assert status["acme/infra#7"] == "Blocked"  # the unreadable one keeps its last answer


def test_tui_draws_the_cached_board_before_github_answers(monkeypatch):
    import threading

    from tavla import tui

    core.build_board()  # an earlier run left its caches
    for name in ("assigned", "projects", "closed"):  # long expired, as at a morning's first start
        cache = json.loads((core.CONFIG / f"{name}-cache.json").read_text())
        (core.CONFIG / f"{name}-cache.json").write_text(json.dumps({**cache, "at": 0}))
    release = threading.Event()

    def slow_graphql(query, variables=None):
        release.wait(10)
        return fake_graphql(query, variables)

    monkeypatch.setattr(core, "graphql", slow_graphql)
    monkeypatch.setitem(PROJECTS, "team", [item("acme/infra", 7, "Deploy is flaky", "In progress")])

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(180, 40)) as pilot:
            for _ in range(100):
                if app.data["cards"]:
                    break
                await pilot.pause(0.05)
            assert str(app.query_one("#count-blocked").render()) == "1"  # the cached status, while GitHub is still out
            assert "refreshing" in str(app.query_one("#status").render())
            release.set()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert str(app.query_one("#count-blocked").render()) == "0"  # the refresh replaced it
            assert "updated" in str(app.query_one("#status").render())

    try:
        asyncio.run(scenario())
    finally:
        release.set()


def test_exhausted_graphql_budget_pauses_until_its_reset(monkeypatch):
    (core.CONFIG).mkdir(parents=True, exist_ok=True)

    def exhausted(query, variables=None):
        if query.strip().startswith("{ rateLimit"):
            return {"data": {"rateLimit": {"remaining": 0, "resetAt": "2096-10-06T12:00:00Z"}}}
        raise core.RateLimited("graphql: RATE_LIMIT API rate limit already exceeded")

    monkeypatch.setattr(core, "graphql", exhausted)
    assert core.build_board()["isOffline"]
    assert core.backoff_until() == core.parse_time_ms("2096-10-06T12:00:00Z") / 1000


def test_graphql_detects_rate_limits_from_errors_not_from_data(monkeypatch):
    class Done:
        def __init__(self, stdout, stderr=""):
            self.stdout, self.stderr, self.returncode = stdout, stderr, 0

    title = json.dumps({"data": {"r0": {"issueOrPullRequest": {"title": "Handle the API rate limit in the poller"}}}})
    monkeypatch.setattr(core.subprocess, "run", lambda *a, **k: Done(title))
    assert REAL_GRAPHQL("query { x }")["data"]["r0"]["issueOrPullRequest"]["title"].endswith("poller")

    limited = json.dumps({"errors": [{"type": "RATE_LIMIT", "message": "API rate limit already exceeded for user ID 1."}]})
    monkeypatch.setattr(core.subprocess, "run", lambda *a, **k: Done(limited))
    with pytest.raises(core.RateLimited):
        REAL_GRAPHQL("query { x }")


def test_groups_by_issue_status_with_session_badges():
    text = core.summary(core.build_board(), "status")
    # Not-started statuses (todo, backlog, none) share Todo; Blocked keeps its own column after In Progress.
    assert "## Todo (3)\n- acme/charts#3 Upgrade chart [~ 1s/1 live]" in text
    assert "- acme/infra#11 Personal todo" in text and "- acme/infra#9 Assigned but untouched" in text
    assert "## In Progress (0)\n## Blocked (1)\n- acme/infra#7 Deploy is flaky [! 1s/1 live]\n  - aaaa1111" in text
    assert "## Done (0)" in text and "Finished thing" not in text
    cards = {c["key"]: c for c in core.build_board()["cards"]}
    assert cards["acme/infra#7"]["statusColumn"] == "blocked"  # its own status survives the merge
    assert "## Unlinked sessions (1)\n- cccc3333" in text


def native_status(name, category):
    return {"name": name, "category": {"key": category}}


def test_issue_on_no_project_is_placed_by_its_own_status(monkeypatch):
    monkeypatch.setitem(ISSUE_STATUS, "acme/infra#9", native_status("In progress", "started"))
    cards = {c["key"]: c for c in core.build_board()["cards"]}
    assert (cards["acme/infra#9"]["status"], cards["acme/infra#9"]["statusColumn"]) == ("In progress", "progress")
    assert "## In Progress (1)\n- acme/infra#9 Assigned but untouched" in core.summary(core.build_board(), "status")


def test_tui_issue_on_no_project_with_its_own_in_progress_status_shows_under_in_progress(monkeypatch):
    from tavla import tui

    monkeypatch.setitem(ISSUE_STATUS, "acme/infra#9", native_status("In progress", "started"))

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert [it.card["key"] for it in app.query_one("#col-progress").children] == ["acme/infra#9"]
            assert str(app.query_one("#count-progress").render()) == "1"
            await pilot.press("g")  # by session state the card names its status
            await pilot.pause()
            card = next(it for it in app.query(tui.CardItem) if it.card["key"] == "acme/infra#9")
            assert "In progress" in str(card.query_one(".card-meta", tui.Label).render())

    asyncio.run(scenario())


def test_project_status_wins_over_the_issue_own_status(monkeypatch):
    monkeypatch.setitem(ISSUE_STATUS, "acme/infra#7", native_status("In progress", "started"))
    card = next(c for c in core.build_board()["cards"] if c["key"] == "acme/infra#7")
    assert (card["status"], card["statusColumn"], card["statusFromIssue"]) == ("Blocked", "blocked", False)


def test_issue_with_no_status_anywhere_stays_in_todo():
    card = next(c for c in core.build_board()["cards"] if c["key"] == "acme/infra#9")
    assert (card["status"], card["statusColumn"]) == ("", "none")
    assert core.STATUS_BUCKET[card["statusColumn"]] == "todo"


def test_issue_own_todo_status_is_not_moved_to_in_progress_on_a_project(monkeypatch):
    # On a project without a status there, a session start must not write the project's status from the issue's own one.
    monkeypatch.setitem(PROJECTS, "me", [item("acme/infra", 23, "Untriaged", None)])
    monkeypatch.setitem(ISSUE_STATUS, "acme/infra#23", native_status("Todo", "planned"))
    card = next(c for c in core.build_board()["cards"] if c["key"] == "acme/infra#23")
    assert (card["status"], card["statusColumn"], card["statusItem"]) == ("Todo", "todo", {"project": "me/1", "itemId": "PVTI_23"})
    assert core.start_progress(card) is False and STATUS_SETS == []


def test_metadata_cached_before_issue_status_is_fetched_again(monkeypatch):
    core.build_board()
    cache_file = core.CONFIG / "meta-cache.json"
    cache = json.loads(cache_file.read_text())
    for entry in cache.values():
        for i in [entry["info"]] if (entry.get("info") or {}).get("kind") == "Issue" else (entry.get("info") or {}).get("closes") or []:
            i.pop("issueStatus")
    cache_file.write_text(json.dumps(cache))
    monkeypatch.setitem(ISSUE_STATUS, "acme/infra#9", native_status("Backlog", "backlog"))
    GRAPHQL_CALLS.clear()
    card = next(c for c in core.build_board()["cards"] if c["key"] == "acme/infra#9")
    assert "refs" in GRAPHQL_CALLS and (card["status"], card["statusColumn"]) == ("Backlog", "backlog")


def test_metadata_query_github_rejects_is_reported_and_cached_metadata_kept(monkeypatch):
    core.build_board()
    rejected = {"errors": [{"type": "undefinedField", "message": "Field 'status' doesn't exist on type 'Issue'"}]}

    def refs_rejected(query, variables=None):
        return rejected if "issueOrPullRequest" in query else fake_graphql(query, variables)

    monkeypatch.setattr(core, "graphql", refs_rejected)
    board = core.build_board(force=True)
    assert "graphql: Field 'status' doesn't exist on type 'Issue'" in board["errors"]
    assert next(c for c in board["cards"] if c["key"] == "acme/infra#7")["labels"] == [{"name": "bug [p1]", "color": "d73a4a"}]

    def one_missing(query, variables=None):
        answer = fake_graphql(query, variables)
        if "issueOrPullRequest" in query:
            answer["data"]["r0"] = None
            answer["errors"] = [{"type": "NOT_FOUND", "path": ["r0"], "message": "Could not resolve to a Repository."}]
        return answer

    monkeypatch.setattr(core, "graphql", one_missing)
    assert not any(e.startswith("graphql:") for e in core.build_board(force=True)["errors"])  # the other aliases answered


def test_cards_carry_prs_labels_and_sub_issues():
    cards = {c["key"]: c for c in core.build_board()["cards"]}
    flaky = cards["acme/infra#7"]
    assert flaky["prs"] == [{"key": "acme/infra#50", "url": "https://github.com/acme/infra/pull/50", "state": "OPEN"}]
    assert flaky["labels"] == [{"name": "bug [p1]", "color": "d73a4a"}]
    assert flaky["subIssues"] == {"total": 3, "completed": 1}
    assert flaky["body"] == "Fails **twice** a day."
    # A session's own PR counts on the card it works on.
    assert [(p["key"], p["state"]) for p in cards["acme/charts#3"]["prs"]] == [("acme/charts#40", "MERGED")]
    # Issues known only from search are enriched too.
    assert cards["acme/infra#9"]["labels"] == [] and cards["acme/infra#9"]["prs"] == []


def test_groups_by_session_state():
    text = core.summary(core.build_board(), "session")
    # Needs-you and working share Active, needs-you first.
    assert "## Active (2)\n- acme/infra#7 Deploy is flaky [Blocked]\n  - aaaa1111 blocked" in text
    assert "\n- acme/charts#3 Upgrade chart\n  - bbbb2222 working" in text.split("## Idle")[0]
    assert "## No session (2)" in text


def test_link_moves_session_onto_issue_and_unlink_moves_it_back():
    assert core.main(["link", "cccc3333", "acme/infra#9"]) == 0
    text = core.summary(core.build_board(), "session")
    assert "## Unlinked sessions (0)" in text and "## Idle (1)\n- acme/infra#9" in text
    assert core.main(["unlink", "cccc3333"]) == 0
    assert "## Unlinked sessions (1)" in core.summary(core.build_board(), "session")


def test_new_session_names_and_links_it(monkeypatch):
    calls, cwds = [], []
    monkeypatch.setattr(core, "run", lambda argv, timeout=60, cwd=None: calls.append(argv) or cwds.append(cwd) or fake_run(argv))
    assert core.new_session("https://github.com/acme/infra/issues/9", "", "Assigned but untouched") == "dddd4444"
    assert cwds[-1] == core.SESSION_CWD
    argv = calls[-1]
    assert argv[:4] == ["claude", "--bg", "--name", "infra#9 Assigned but untouched"]
    assert argv[4].startswith("https://github.com/acme/infra/issues/9\n\n")
    assert core.load_links() == {"dddd4444": ["acme/infra#9"]}


def test_new_session_with_a_prompt_leaves_the_name_to_claude(monkeypatch):
    calls = []
    monkeypatch.setattr(core, "run", lambda argv, timeout=60, cwd=None: calls.append(argv) or fake_run(argv))
    core.new_session("acme/infra#9", "why is the plan failing?", "Assigned but untouched")
    assert "--name" not in calls[-1]
    assert calls[-1][2] == "https://github.com/acme/infra/issues/9\n\nwhy is the plan failing?"


def test_interactive_sessions_are_listed_and_linkable_but_not_attached(capsys):
    board = core.build_board()
    assert not board["errors"]
    assert [s["id"] for s in board["cards"][0]["sessions"]] == ["aaaa1111"]  # background row not duplicated
    core.main(["link", "eeee5555", "acme/infra#9"])
    card = next(c for c in core.build_board()["cards"] if c["key"] == "acme/infra#9")
    assert [(s["id"], s["state"], s["isInteractive"]) for s in card["sessions"]] == [("eeee5555", "idle", True)]
    assert core.main(["attach", "eeee5555", "--dry-run"]) == 1
    assert "interactive session" in capsys.readouterr().err


def test_attach_opens_a_named_ghostty_tab_when_the_terminal_is_ghostty(monkeypatch):
    calls = []
    monkeypatch.setattr(core, "run", lambda argv, timeout=60, cwd=None: calls.append(argv) or "")
    monkeypatch.setattr(core, "TERMINAL", "ghostty")
    cmd = core.attach("aaaa1111", "fix flaky deploy", cwd="/Users/me/Code/my repo")
    osa = calls[-1]
    assert osa[0] == "osascript" and 'tell application "Ghostty"' in osa[2] and "iTerm2" not in osa[2]
    # The same shell line as in iTerm2, plus the tab name for the name override.
    assert osa[3:] == [cmd, "fix flaky deploy"] and "cd '/Users/me/Code/my repo' && " in cmd
    core.attach("bbbb2222")
    assert calls[-1][4] == "bbbb2222"


def test_config_picks_the_terminal_and_rejects_an_unknown_one(monkeypatch):
    core.CONFIG.mkdir(parents=True, exist_ok=True)
    (core.CONFIG / "config.toml").write_text('terminal = "Ghostty"\n')
    core.load_config()
    assert core.TERMINAL == "ghostty"
    # Without the key the detected terminal stays.
    (core.CONFIG / "config.toml").write_text("")
    core.load_config()
    assert core.TERMINAL == "ghostty"
    (core.CONFIG / "config.toml").write_text('terminal = "xterm"\n')
    with pytest.raises(ValueError, match="terminal must be one of iterm2, ghostty"):
        core.load_config()


def test_attach_opens_an_iterm_tab_in_the_session_directory(monkeypatch):
    calls = []
    real_run = core.run
    monkeypatch.setattr(core, "run", lambda argv, timeout=60, cwd=None: calls.append(argv) or ("" if argv[0] == "osascript" else real_run(argv, timeout)))
    assert core.main(["attach", "aaaa1111"]) == 0
    osa = calls[-1]
    assert osa[0] == "osascript" and 'tell application "iTerm2"' in osa[2]
    # The tail closes the tab once the session is deleted: its job directory is then gone.
    assert osa[3:] == [
        f"printf '\\033]1;%s\\007' 'fix flaky deploy' && cd '/Users/me/Code/my repo' && CLAUDE_CODE_DISABLE_TERMINAL_TITLE=1 claude attach aaaa1111; [ -d {core.JOBS / 'aaaa1111'} ] || exit",
        "",  # no tab is attached to it yet
    ]
    # A session with no recorded directory starts where new sessions do.
    core.attach("bbbb2222", "chart bump")
    assert calls[-1][3] == f"printf '\\033]1;%s\\007' 'chart bump' && cd {core.SESSION_CWD} && CLAUDE_CODE_DISABLE_TERMINAL_TITLE=1 claude attach bbbb2222; [ -d {core.JOBS / 'bbbb2222'} ] || exit"


def test_attach_switches_to_the_iterm_tab_already_attached_to_the_session(monkeypatch, capsys):
    calls = []
    ps = "ttys003  claude attach cccc3333\nttys007  /opt/homebrew/bin/claude attach aaaa1111\n"
    monkeypatch.setattr(core, "run", lambda argv, timeout=60, cwd=None: calls.append(argv) or ("focused\n" if argv[0] == "osascript" else ps))
    assert core.main(["attach", "aaaa1111"]) == 0
    assert calls[-1][0] == "osascript" and calls[-1][4] == "/dev/ttys007"
    assert capsys.readouterr().out.strip() == "switched to the tab already attached to aaaa1111"
    # ps failing falls back to a new tab rather than failing the attach.
    monkeypatch.setattr(core, "run", lambda argv, timeout=60, cwd=None: calls.append(argv) or ("opened\n" if argv[0] == "osascript" else (_ for _ in ()).throw(RuntimeError("ps: denied"))))
    assert core.attach("aaaa1111", "fix flaky deploy").endswith("|| exit") and calls[-1][4] == ""


def test_tui_says_when_attach_switched_to_an_existing_tab(monkeypatch):
    from tavla import tui

    monkeypatch.setattr(core, "attach", lambda sid, title="", dry_run=False, cwd="": "")
    notes = []

    async def go():
        app = tui.BoardApp()
        async with app.run_test(size=(160, 40)) as pilot:
            await app.workers.wait_for_complete()
            app.notify = lambda msg, **kw: notes.append(msg)
            app.attach({"id": "aaaa1111", "name": "fix flaky deploy"})
            await app.workers.wait_for_complete()
            await pilot.pause()

    asyncio.run(go())
    assert notes == ["Attached aaaa1111 in its existing iTerm2 tab"]


def test_tui_draws_columns_and_attaches_selected_session(monkeypatch):
    from tavla import tui

    attached = []
    monkeypatch.setattr(core, "attach", lambda sid, title="", dry_run=False, cwd="": attached.append((sid, cwd)) or "")

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(180, 40)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert str(app.query_one("#count-blocked").render()) == "1"
            blocked = app.query_one("#col-blocked")
            blocked.focus()
            blocked.index = 0
            await pilot.pause()
            assert app.query_one("#detail-body", tui.Markdown).source == "Fails **twice** a day."  # the body, not the card again
            assert str(app.query_one("#detail-link").render()) == "infra #7"

            card = app.query_one("#col-blocked CardItem")
            texts = [str(lb.render()) for lb in card.query("Label")]
            assert texts[0] == "Deploy is flaky"  # the title leads the card
            meta = next(t for t in texts if "PR" in t)
            assert "needs you" in meta and "1 PR" in meta and "☑ 1/3" in meta and "Blocked" not in meta  # the column already says it
            assert any("bug [p1]" in t for t in texts)  # label text is escaped, not read as markup
            link = card.query_one(tui.IssueLink)
            assert (str(link.render()), link.url) == ("infra #7", "https://github.com/acme/infra/issues/7")

            opened = []
            app.open_url = lambda url, new_tab=True: opened.append(url)
            # Cards mount asynchronously; click only once the layout has settled so the link is where it is drawn.
            await pilot.wait_for_scheduled_animations()
            await pilot.pause(0.1)
            await pilot.click(link)
            await pilot.pause()
            assert opened == ["https://github.com/acme/infra/issues/7"]
            assert not app.query_one("#sessions").has_focus  # the click did not select the card
            blocked.focus()
            await pilot.pause()
            await pilot.press("enter")  # card -> its sessions
            await pilot.press("enter")  # session -> attach
            await app.workers.wait_for_complete()
            await pilot.press("g")
            await pilot.pause()
            assert str(app.query_one("#count-active").render()) == "2"
            assert app.query_one("#header-active").has_class("alert")  # a card in it needs you

    asyncio.run(scenario())
    assert attached == [("aaaa1111", "/Users/me/Code/my repo")]


def test_tui_footer_clips_key_hints_in_a_narrow_terminal():
    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(60, 40)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            footer = app.query_one(tui.Footer)
            assert footer.virtual_size.width > footer.size.width  # the hints overflow
            assert footer.scrollable_content_region.height == 1  # still drawn, no scrollbar in their place

    asyncio.run(scenario())


def test_tui_refresh_keeps_focus_and_selection():
    import copy
    import inspect

    async def settle(result):
        if inspect.isawaitable(result):
            await result

    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(180, 50)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            col = app.query_one("#col-todo")
            col.focus()
            await pilot.press("down", "down")  # second card in No status
            await pilot.pause()
            picked = app.item_key(col.highlighted_child)
            assert picked is not None and col.index == 1
            before = list(col.children)

            # A refresh that changes another column and leaves this one alone.
            data = copy.deepcopy(app.data)
            data["unlinked"][0]["name"] = "Renamed elsewhere"
            await settle(app.apply(data))
            await pilot.pause()
            assert app.focused is col and col.index == 1 and app.item_key(col.highlighted_child) == picked
            assert list(col.children) == before  # unchanged column was not redrawn
            assert app.current_key() == picked  # the detail panel stayed on the picked card

            # A refresh that changes this column keeps the same card highlighted.
            data = copy.deepcopy(data)
            for c in data["cards"]:
                if core.column_of(c, "status") == "todo":
                    c["title"] += " (edited)"
            await settle(app.apply(data))
            await pilot.pause()
            assert app.focused is col and app.item_key(col.highlighted_child) == picked
            assert app.current_key() == picked

    asyncio.run(scenario())


def test_tui_list_view_groups_rows_and_keeps_the_cursor_off_headings(monkeypatch):
    from tavla import tui

    attached = []
    monkeypatch.setattr(core, "attach", lambda sid, title="", dry_run=False, cwd="": attached.append(sid) or "")

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.press("v")
            await pilot.pause()
            lv = app.query_one("#col-list")
            groups = [(r.group["title"], r.group["count"], r.has_class("alert")) for r in lv.query(tui.GroupRow)]
            assert ("Blocked", 1, True) in groups and groups[-1][0] == "Unlinked"
            assert not any(count == 0 for _, count, _ in groups)  # empty groups are left out
            lv.focus()
            lv.index = None
            await pilot.press("down")
            await pilot.pause()
            assert isinstance(lv.highlighted_child, tui.CardRow)  # the first heading is stepped over
            for _ in range(len(lv.children)):
                if app.current_key() == "card:acme/infra#7":
                    break
                await pilot.press("down")
            assert str(app.query_one("#detail-link").render()) == "infra #7"
            await pilot.press("enter", "enter")  # row -> its sessions -> attach
            await app.workers.wait_for_complete()
            await pilot.press("g")  # grouping switches within the list view
            await pilot.pause()
            assert next(r.group["title"] for r in app.query(tui.GroupRow)) == "Active"
            assert app.current_key() == "card:acme/infra#7"
            await pilot.press("v")  # and back to columns
            await pilot.pause()
            assert app.query_one("#count-active") and not app.query("#col-list")

    asyncio.run(scenario())
    assert attached == ["aaaa1111"]


def test_tui_list_view_tab_moves_between_groups_then_to_sessions():
    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.press("v")
            await pilot.pause()
            lv = app.query_one("#col-list")
            lv.focus()
            titles = [r.group["title"] for r in lv.query(tui.GroupRow)]

            def group_of_cursor():
                return next(n.group["title"] for n in reversed(lv.children[: lv.index]) if isinstance(n, tui.GroupRow))

            await pilot.pause()
            assert group_of_cursor() == titles[0]  # focusing the list highlights its first row
            seen = [titles[0]]
            for _ in titles[1:]:
                await pilot.press("tab")
                seen.append(group_of_cursor())
                assert not lv.children[lv.index].disabled  # lands on the group's first row, not its heading
            assert seen == titles
            await pilot.press("shift+tab")
            assert group_of_cursor() == titles[-2]
            await pilot.press("tab", "tab")  # past the last group: on to the sessions panel
            assert app.focused is app.query_one("#sessions")
            await pilot.press("shift+tab")  # back into the list
            assert app.focused is lv

    asyncio.run(scenario())


def test_tui_tab_to_another_column_shows_its_card_in_the_detail():
    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            cols = [lv for lv in app.query(".col ListView").results(tui.CardList) if lv.children]
            assert len(cols) > 1
            for lv in reversed(cols):  # every column already has a highlighted card, so tab moves no cursor
                lv.focus()
                lv.index = 0
                await pilot.pause()
            assert app.current is not None and app.current is tui.BoardApp.payload(cols[0].highlighted_child)
            while True:  # tab past any empty column to the next card
                await pilot.press("tab")
                await pilot.pause()
                if app.focused in cols:
                    break
            assert app.focused is not cols[0]
            assert app.current_key() == tui.BoardApp.item_key(app.focused.highlighted_child)
            sessions = app.current.get("sessions", [app.current])
            assert [r.sess["id"] for r in app.query_one("#sessions").children] == [s["id"] for s in sessions]

    asyncio.run(scenario())


def test_tui_home_and_end_jump_to_the_first_and_last_row():
    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            col = next(lv for lv in app.query(".col ListView").results(tui.CardList) if len(lv.children) > 1)
            col.focus()
            await pilot.press("end")
            assert col.index == len(col.children) - 1
            await pilot.press("home")
            assert col.index == 0
            await pilot.press("v")
            await pilot.pause()
            lv = app.query_one("#col-list")
            lv.focus()
            await pilot.press("end")
            assert lv.index == len(lv.children) - 1
            assert app.current_key() == tui.BoardApp.item_key(lv.children[-1])  # the detail follows the jump
            await pilot.press("home")
            assert lv.index == 1  # the first row, not the group heading above it

    asyncio.run(scenario())


def test_tui_enter_on_a_single_session_card_opens_its_sessions_without_attaching(monkeypatch):
    from tavla import tui

    attached = []
    monkeypatch.setattr(core, "attach", lambda sid, title="", dry_run=False, cwd="": attached.append(sid) or "")

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            blocked = app.query_one("#col-blocked")
            blocked.focus()
            blocked.index = 0
            await pilot.pause()
            assert len(app.current["sessions"]) == 1
            # Enter reaching the app rather than the list (nothing focused) must not attach either.
            app.set_focus(None)
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            assert app.focused is app.query_one("#sessions") and attached == []
            await pilot.press("enter")  # from the sessions panel it attaches
            await app.workers.wait_for_complete()
            assert attached == ["aaaa1111"]

    asyncio.run(scenario())


def test_tui_clicking_a_card_selects_it_and_keeps_the_focus_on_the_board():
    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.wait_for_scheduled_animations()
            await pilot.pause(0.1)
            blocked = app.query_one("#col-blocked")
            card = blocked.query_one(tui.CardItem)
            assert card.card["sessions"]  # a card with sessions, which enter would move to
            await pilot.click(card.query_one(".card-title"))
            await pilot.pause()
            assert app.focused is blocked and blocked.highlighted_child is card
            assert app.current_key() == tui.BoardApp.item_key(card)

            await pilot.press("v")
            await pilot.pause()
            await pilot.wait_for_scheduled_animations()
            await pilot.pause(0.1)
            lv = app.query_one("#col-list")
            row = next(r for r in lv.children if isinstance(r, tui.CardRow) and r.card["sessions"])
            await pilot.click(row)
            await pilot.pause()
            assert app.focused is lv and lv.highlighted_child is row
            assert app.current_key() == tui.BoardApp.item_key(row)

    asyncio.run(scenario())


def test_create_issue_assigns_me_and_shows_on_the_next_refresh_without_a_search(monkeypatch):
    core.build_board()  # fills the assigned-issue cache
    calls = []
    monkeypatch.setattr(core, "run", lambda argv, timeout=60, cwd=None: calls.append(argv) or fake_run(argv))
    issue = core.create_issue("me/todo", " Write it down ", "why")
    assert issue == {"key": "me/todo#77", "url": "https://github.com/me/todo/issues/77", "title": "Write it down"}
    assert calls[-1] == ["gh", "issue", "create", "--repo", "me/todo", "--title", "Write it down", "--body", "why", "--assignee", "@me"]
    keys = [c["key"] for c in core.build_board()["cards"]]
    assert "me/todo#77" in keys and "acme/infra#9" in keys
    assert not any(a[:3] == ["gh", "search", "issues"] for a in calls)  # the cache was still fresh

    core.create_issue("team/tracker", "Team thing", assign=False)
    assert "--assignee" not in calls[-1]
    with pytest.raises(ValueError):
        core.create_issue("me/todo", "  ")


def test_tui_new_issue_defaults_to_personal_then_starts_and_attaches_a_session(monkeypatch):
    from tavla import tui

    created, started, attached = [], [], []
    monkeypatch.setattr(
        core,
        "create_issue",
        lambda repo, title, body="", assign=True: created.append((repo, title, body, assign)) or {"key": f"{repo}#77", "url": f"https://github.com/{repo}/issues/77", "title": title},
    )
    monkeypatch.setattr(core, "new_session", lambda target, prompt="", title="", coordinator=False: started.append((target, prompt)) or "dddd4444")
    monkeypatch.setattr(core, "attach", lambda sid, title="", dry_run=False, cwd="": attached.append(sid) or "")

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.press("i")
            await pilot.pause()
            assert isinstance(app.screen, tui.NewIssue)
            await pilot.press("enter")  # no title yet: stays open
            await pilot.pause()
            assert isinstance(app.screen, tui.NewIssue) and created == []
            await pilot.press(*"Personal one")
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert created == [("me/todo", "Personal one", "", True)]
            assert isinstance(app.screen, tui.AskPrompt)
            long = "go " * 40  # wider than the box: it wraps onto more lines instead of scrolling
            await pilot.press(*long)
            await pilot.pause()
            box = app.screen.query_one("#prompt")
            assert box.region.height > 3 and box.wrapped_document.height > 1
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            assert started == [("https://github.com/me/todo/issues/77", long.strip())] and attached == ["dddd4444"]

            # The team repo is one pick away; board keys typed on the dialog's controls do nothing.
            await pilot.press("i")
            await pilot.pause()
            await pilot.press(*"Team one")
            await pilot.press("shift+tab")
            await pilot.pause()
            assert isinstance(app.focused, tui.RadioSet)
            await pilot.press("down", "enter", "v", "n")
            await pilot.pause()
            assert app.view == "board" and isinstance(app.screen, tui.NewIssue)
            await pilot.press("ctrl+s")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert created[-1][0] == "team/tracker"
            await pilot.press("escape")  # no session this time
            await app.workers.wait_for_complete()
            assert len(started) == 1

    asyncio.run(scenario())


def test_start_progress_moves_a_todo_card_on_its_own_project_and_the_next_refresh_shows_it():
    cards = {c["key"]: c for c in core.build_board()["cards"]}
    todo, blocked = cards["acme/infra#11"], cards["acme/infra#7"]
    assert todo["statusItem"] == {"project": "me/1", "itemId": "PVTI_11"}
    assert core.start_progress(blocked) is False and STATUS_SETS == []  # only Todo moves
    assert core.start_progress(todo) is True
    assert STATUS_SETS == [{"project": "PVT_me", "item": "PVTI_11", "field": "PVTSSF_status", "option": "opt-progress"}]
    GRAPHQL_CALLS.clear()
    card = next(c for c in core.build_board()["cards"] if c["key"] == "acme/infra#11")
    assert (card["status"], card["statusColumn"]) == ("In progress", "progress")
    assert not any(c.startswith("project") for c in GRAPHQL_CALLS)  # from the patched cache


def test_set_status_moves_a_card_to_any_status_of_its_project_and_reads_the_options_once():
    cards = {c["key"]: c for c in core.build_board()["cards"]}
    GRAPHQL_CALLS.clear()
    assert core.set_status(cards["acme/infra#7"], "done") == "Done"  # the name is matched ignoring case
    assert core.set_status(cards["acme/infra#7"], "Todo") == "Todo"
    assert STATUS_SETS == [{"project": "PVT_team", "item": "PVTI_7", "field": "PVTSSF_status", "option": o} for o in ("opt-done", "opt-todo")]
    assert GRAPHQL_CALLS == ["status field team"]
    card = next(c for c in core.build_board()["cards"] if c["key"] == "acme/infra#7")
    assert (card["status"], card["statusColumn"]) == ("Todo", "todo")
    with pytest.raises(RuntimeError, match="has no Status option Parked"):
        core.set_status(card, "Parked")
    with pytest.raises(RuntimeError, match="acme/infra#9 is on none of the configured projects"):
        core.set_status(cards["acme/infra#9"], "Done")


def test_an_issue_with_no_status_takes_one_on_the_first_project_it_is_on(monkeypatch):
    monkeypatch.setitem(PROJECTS, "me", [item("acme/infra", 11, "Personal todo", None)])
    monkeypatch.setitem(PROJECTS, "team", [item("acme/infra", 11, "Personal todo", None)])
    card = next(c for c in core.build_board()["cards"] if c["key"] == "acme/infra#11")
    assert (card["status"], card["statusItem"]) == ("", {"project": "me/1", "itemId": "PVTI_11"})
    # A project that does give it a status wins over an earlier one that gives none.
    monkeypatch.setitem(PROJECTS, "team", [item("acme/infra", 11, "Personal todo", "Blocked")])
    card = next(c for c in core.build_board(force=True)["cards"] if c["key"] == "acme/infra#11")
    assert (card["status"], card["statusItem"]) == ("Blocked", {"project": "team/23", "itemId": "PVTI_11"})


def test_tui_u_lists_the_project_statuses_and_a_number_or_enter_sets_one(monkeypatch):
    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()

            async def press_u(column, key):
                col = app.query_one(f"#col-{column}")
                col.focus()
                col.index = next(i for i, it in enumerate(col.children) if getattr(it, "card", {}).get("key") == key)
                await pilot.pause()
                await pilot.press("u")
                await app.workers.wait_for_complete()
                await pilot.pause()

            await press_u("todo", "acme/infra#11")
            assert isinstance(app.screen, tui.PickStatus)
            options = app.screen.query_one("#statuses", tui.OptionList)
            assert [str(o.prompt).split("  ")[1] for o in options.options] == ["Todo", "In progress", "Blocked", "Done"]
            assert options.highlighted == 0 and "current" in str(options.options[0].prompt)
            await pilot.press("3")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert not isinstance(app.screen, tui.PickStatus)
            assert STATUS_SETS == [{"project": "PVT_me", "item": "PVTI_11", "field": "PVTSSF_status", "option": "opt-blocked"}]
            assert "acme/infra#11" in [it.card["key"] for it in app.query_one("#col-blocked").children]

            await press_u("blocked", "acme/infra#11")
            assert app.screen.query_one("#statuses", tui.OptionList).highlighted == 2
            await pilot.press("up", "enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert STATUS_SETS[-1]["option"] == "opt-progress" and len(STATUS_SETS) == 2

            await press_u("progress", "acme/infra#11")
            await pilot.press("enter")  # the current status: nothing to set
            await app.workers.wait_for_complete()
            await press_u("progress", "acme/infra#11")
            await pilot.press("escape")
            await app.workers.wait_for_complete()
            assert not isinstance(app.screen, tui.PickStatus) and len(STATUS_SETS) == 2

            await press_u("todo", "acme/infra#9")  # assigned, on no project
            assert not isinstance(app.screen, tui.PickStatus)
            assert any("acme/infra#9 is on none of the projects" in str(n.message) for n in app._notifications)

    asyncio.run(scenario())


def test_tui_new_session_offers_in_progress_only_on_todo_cards(monkeypatch):
    from tavla import tui

    started, moved = [], []
    monkeypatch.setattr(core, "new_session", lambda target, prompt="", title="", coordinator=False: started.append(target) or "dddd4444")
    monkeypatch.setattr(core, "start_progress", lambda card: moved.append(card["key"]) or True)

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()

            async def select(column, key):
                col = app.query_one(f"#col-{column}")
                col.focus()
                col.index = next(i for i, it in enumerate(col.children) if it.card["key"] == key)
                await pilot.pause()

            await select("todo", "acme/infra#11")
            await pilot.press("n")
            await pilot.pause()
            assert app.screen.query_one("#to-progress", tui.Checkbox).value is True
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            assert started == ["https://github.com/acme/infra/issues/11"] and moved == ["acme/infra#11"]

            await select("todo", "acme/infra#11")
            await pilot.press("n")
            await pilot.pause()
            await pilot.press("tab", "space", "enter")  # untick it
            await app.workers.wait_for_complete()
            assert len(started) == 2 and moved == ["acme/infra#11"]

            await select("todo", "acme/infra#9")  # assigned, on no project: no status to move
            await pilot.press("n")
            await pilot.pause()
            assert not app.screen.query("#to-progress")
            await pilot.press("escape")

            await select("blocked", "acme/infra#7")
            await pilot.press("n")
            await pilot.pause()
            assert not app.screen.query("#to-progress")

    asyncio.run(scenario())


BACKLOG = [item("acme/infra", 21, "Someday thing", "Backlog"), item("acme/infra", 11, "Personal todo", "Todo"), item("acme/infra", 22, "Another someday", "Backlog")]


def test_backlog_cards_sort_after_the_other_todo_cards(monkeypatch):
    monkeypatch.setitem(PROJECTS, "me", BACKLOG)
    board = core.build_board()
    todo = [c["key"] for c in core.column_cards(board["cards"], "todo", "status")]
    assert todo[-2:] == ["acme/infra#21", "acme/infra#22"] and len(todo) == 5
    # By session state nothing is reordered.
    assert core.column_cards(board["cards"], "backlog", "session") == [c for c in board["cards"] if c["sessionColumn"] == "backlog"]
    text = core.summary(board, "status")
    assert text.index("Personal todo") < text.index("Someday thing")


def test_start_progress_moves_a_backlog_card_too(monkeypatch):
    monkeypatch.setitem(PROJECTS, "me", BACKLOG)
    card = next(c for c in core.build_board()["cards"] if c["key"] == "acme/infra#21")
    assert core.start_progress(card) is True
    assert STATUS_SETS == [{"project": "PVT_me", "item": "PVTI_21", "field": "PVTSSF_status", "option": "opt-progress"}]


def test_tui_backlog_cards_sit_dimmed_under_a_divider_at_the_bottom_of_todo(monkeypatch):
    from tavla import tui

    monkeypatch.setitem(PROJECTS, "me", BACKLOG)

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            todo = app.query_one("#col-todo")
            kinds = [type(it).__name__ for it in todo.children]
            assert kinds == ["CardItem"] * 3 + ["Divider"] + ["CardItem"] * 2
            assert [it.card["key"] for it in todo.children[4:]] == ["acme/infra#21", "acme/infra#22"]
            assert [it.has_class("is-backlog") for it in todo.children if isinstance(it, tui.CardItem)] == [False] * 3 + [True] * 2
            divider = todo.children[3]
            assert [str(lb.render()) for lb in divider.query(tui.Label)] == ["Backlog", "2"]
            assert str(app.query_one("#count-todo").render()) == "5"  # the divider is not counted
            assert todo.index is None  # a fresh column starts with no cursor, not on the card under the divider
            todo.focus()
            todo.index = 2
            await pilot.press("down")
            await pilot.pause()
            assert todo.index == 4 and app.current["key"] == "acme/infra#21"  # the cursor steps over the divider
            await pilot.press("up")
            assert todo.index == 2

            await pilot.press("slash", *"someday", "enter")  # only Backlog cards left: the divider still heads them
            await pilot.pause()
            assert [type(it).__name__ for it in todo.children] == ["Divider", "CardItem", "CardItem"]
            assert app.current["key"] == "acme/infra#21"
            await pilot.press("slash", "escape")
            await pilot.pause()

            await pilot.press("v")
            await pilot.pause()
            lv = app.query_one("#col-list")
            names = [type(it).__name__ for it in lv.children]
            at = names.index("Divider")
            assert names.count("Divider") == 1 and names[at + 1 : at + 3] == ["CardRow", "CardRow"]
            assert [it.card["key"] for it in lv.children[at + 1 : at + 3]] == ["acme/infra#21", "acme/infra#22"]
            assert all(it.has_class("is-backlog") for it in lv.children[at + 1 : at + 3])
            assert next(r.group for r in lv.query(tui.GroupRow) if r.group["title"] == "Todo")["count"] == 5

            await pilot.press("g")  # by session state Backlog is an ordinary status again
            await pilot.pause()
            assert not app.query(tui.Divider) and not app.query(".is-backlog")

    asyncio.run(scenario())


def test_tui_new_session_on_a_backlog_card_offers_in_progress_unticked(monkeypatch):
    from tavla import tui

    monkeypatch.setitem(PROJECTS, "me", BACKLOG)
    started, moved = [], []
    monkeypatch.setattr(core, "new_session", lambda target, prompt="", title="", coordinator=False: started.append(target) or "dddd4444")
    monkeypatch.setattr(core, "start_progress", lambda card: moved.append(card["key"]) or True)

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()

            async def select(key):
                col = app.query_one("#col-todo")
                col.focus()
                col.index = next(i for i, it in enumerate(col.children) if app.item_key(it) == f"card:{key}")
                await pilot.pause()

            await select("acme/infra#21")
            await pilot.press("n")
            await pilot.pause()
            box = app.screen.query_one("#to-progress", tui.Checkbox)
            assert box.value is False and str(box.label) == "Move the issue from Backlog to In Progress"
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            assert len(started) == 1 and moved == []

            await select("acme/infra#21")
            await pilot.press("n")
            await pilot.pause()
            await pilot.press("tab", "space", "enter")  # tick it
            await app.workers.wait_for_complete()
            assert len(started) == 2 and moved == ["acme/infra#21"]

    asyncio.run(scenario())


def test_tui_new_session_attaches_only_when_ticked(monkeypatch):
    from tavla import tui

    attached = []
    monkeypatch.setattr(core, "new_session", lambda target, prompt="", title="", coordinator=False: "dddd4444")
    monkeypatch.setattr(core, "new_unlinked_session", lambda prompt, name="": "eeee5555")
    monkeypatch.setattr(core, "attach", lambda sid, title="", dry_run=False, cwd="": attached.append(sid) or "")

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            col = app.query_one("#col-blocked")
            col.focus()
            col.index = next(i for i, it in enumerate(col.children) if it.card["key"] == "acme/infra#7")
            await pilot.pause()
            await pilot.press("n")
            await pilot.pause()
            assert app.screen.query_one("#attach-now", tui.Checkbox).value is False
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            assert attached == []

            col.focus()
            await pilot.pause()
            await pilot.press("n")
            await pilot.pause()
            await pilot.press("tab", "space", "enter")
            await app.workers.wait_for_complete()
            assert attached == ["dddd4444"]

            await pilot.press("N")
            await pilot.pause()
            await pilot.press(*"what is x", "tab", "space", "enter")
            await app.workers.wait_for_complete()
            assert attached == ["dddd4444", "eeee5555"]

    asyncio.run(scenario())


def test_filter_matches_every_word_across_title_ref_status_labels_and_sessions():
    board = core.build_board()
    cards = {c["key"]: c for c in board["cards"]}
    flaky = cards["acme/infra#7"]
    for query in ("FLAKY", "infra#7", "blocked", "p1", "deploy bug", "fix flaky deploy"):
        assert core.matches(flaky, query), query
    assert not core.matches(flaky, "deploy chart")  # every word must match
    assert [k for k, c in cards.items() if core.matches(c, "chart")] == ["acme/charts#3"]  # its session is "chart bump"
    side = next(s for s in board["unlinked"] if s["name"] == "random question")
    assert core.matches(side, "question") and core.matches(side, "cccc") and not core.matches(side, "flaky")


def test_tui_slash_filters_board_and_list_then_enter_selects_and_esc_clears():
    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()

            def keys(column):
                return [app.item_key(it) for it in app.query_one(f"#col-{column}").children]

            all_todo = keys("todo")
            await pilot.press("slash", "escape")  # nothing selected yet: focus still lands on a list
            await pilot.pause()
            assert isinstance(app.focused, tui.ListView)
            await pilot.press("slash")
            await pilot.pause()
            assert app.focused is app.query_one("#filter")
            await pilot.press(*"personal v")  # board keys typed in the box are text, not actions
            await pilot.pause()
            assert app.view == "board"
            await pilot.press("backspace", "backspace")
            await pilot.pause()
            assert keys("todo") == ["card:acme/infra#11"] and keys("blocked") == [] and keys("unlinked") == []
            assert str(app.query_one("#count-todo").content) == "1"
            assert "1 of 6 issues" in str(app.query_one("#status").content)  # the two recently closed ones count: the filter reaches them

            await pilot.press("enter")
            await pilot.pause()
            assert app.focused is app.query_one("#col-todo") and app.current["key"] == "acme/infra#11"

            await pilot.press("v")  # the filter carries over to the list view
            await pilot.pause()
            rows = app.query_one("#col-list").children
            assert [app.item_key(r) for r in rows if not r.disabled] == ["card:acme/infra#11"]

            await pilot.press("slash", "escape")
            await pilot.pause()
            assert app.filter == "" and not app.query_one("#filter").display
            assert app.focused is app.query_one("#col-list")
            await pilot.press("v")
            await pilot.pause()
            assert keys("todo") == all_todo

    asyncio.run(scenario())


def test_recently_closed_issues_are_search_only_cards_off_the_board():
    board = core.build_board()
    cards = {c["key"]: c for c in board["cards"]}
    # Assigned to me, or in a backlog project; one closed before the 30 days is left out.
    assert {k for k, c in cards.items() if c["searchOnly"]} == {"acme/infra#20", "me/todo#5"}
    rotated = cards["acme/infra#20"]
    assert (rotated["isOpen"], rotated["status"], rotated["statusColumn"], rotated["sessions"]) == (False, "Closed", "done", [])
    assert core.matches(rotated, "rotated key") and core.matches(cards["me/todo#5"], "todo#5 closed")
    text = core.summary(board, "status")
    assert "Rotated the key" not in text and "Shipped report" not in text and "## Done (0)" in text


def test_finished_issue_with_only_an_old_session_is_search_only(tmp_path):
    old = (datetime.now(UTC) - timedelta(days=10)).isoformat()
    (tmp_path / "jobs" / "ffff6666").mkdir()
    (tmp_path / "jobs" / "ffff6666" / "state.json").write_text(json.dumps({"name": "tidy logs", "state": "done", "intent": "acme/infra#31 tidy", "updatedAt": old}))
    board = core.build_board()
    card = next(c for c in board["cards"] if c["key"] == "acme/infra#31")
    assert card["searchOnly"] and [s["id"] for s in card["sessions"]] == ["ffff6666"]
    assert all(s["id"] != "ffff6666" for s in board["unlinked"])


def test_tui_search_finds_recently_closed_issues_and_starts_a_session_on_one(monkeypatch):
    from tavla import tui

    started = []
    monkeypatch.setattr(core, "new_session", lambda target, prompt="", title="", coordinator=False: started.append(target) or "dddd4444")

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()

            def keys(column):
                return [app.item_key(it) for it in app.query_one(f"#col-{column}").children]

            assert keys("done") == [] and str(app.query_one("#count-done").content) == "0"
            await pilot.press("slash", *"rotated")
            await pilot.pause()
            assert keys("done") == ["card:acme/infra#20"] and keys("todo") == []
            await pilot.press("enter")
            await pilot.pause()
            assert app.current["key"] == "acme/infra#20"

            await pilot.press("n")
            await pilot.pause()
            assert not app.screen.query("#to-progress")  # a closed issue has no status to move
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert started == ["https://github.com/acme/infra/issues/20"]

            await pilot.press("slash", "escape")
            await pilot.pause()
            assert keys("done") == []

    asyncio.run(scenario())


def test_toggle_hidden_hides_then_shows_an_issue_and_survives_a_reload():
    assert core.load_hidden() == set()
    assert core.toggle_hidden("acme/infra#11") == {"acme/infra#11"}
    assert core.toggle_hidden("acme/infra#7") == {"acme/infra#11", "acme/infra#7"}
    assert core.toggle_hidden("acme/infra#11") == {"acme/infra#7"}
    assert core.load_hidden() == {"acme/infra#7"}


def test_tui_h_hides_a_card_from_board_and_list_and_shift_h_shows_hidden_ones():
    from tavla import tui

    async def scenario(hidden_at_start):
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()

            def keys(column):
                return [app.item_key(it) for it in app.query_one(f"#col-{column}").children]

            if hidden_at_start:  # a fresh start reads hidden.json and leaves hidden cards out
                assert "card:acme/infra#11" not in keys("todo") and "1 hidden" in str(app.query_one("#status").content)
                return
            todo = app.query_one("#col-todo")
            todo.focus()
            todo.index = keys("todo").index("card:acme/infra#11")
            await pilot.pause()
            assert app.current["key"] == "acme/infra#11"
            await pilot.press("h")
            await pilot.pause()
            assert "card:acme/infra#11" not in keys("todo") and core.load_hidden() == {"acme/infra#11"}
            assert app.current is None or app.current.get("key") != "acme/infra#11"  # the detail follows the highlight
            assert "1 hidden" in str(app.query_one("#status").content)

            await pilot.press("H")
            await pilot.pause()
            item = next(it for it in todo.children if app.item_key(it) == "card:acme/infra#11")
            assert item.has_class("is-hidden")
            await pilot.press("v")
            await pilot.pause()
            row = next(r for r in app.query_one("#col-list").children if app.item_key(r) == "card:acme/infra#11")
            assert row.has_class("is-hidden")
            await pilot.press("H")
            await pilot.pause()
            assert "card:acme/infra#11" not in [app.item_key(r) for r in app.query_one("#col-list").children]
            await pilot.press("v", "H")
            await pilot.pause()

            todo = app.query_one("#col-todo")
            todo.focus()
            todo.index = keys("todo").index("card:acme/infra#11")
            await pilot.pause()
            await pilot.press("h")  # unhide
            await pilot.pause()
            assert core.load_hidden() == set()
            assert not next(it for it in todo.children if app.item_key(it) == "card:acme/infra#11").has_class("is-hidden")
            await pilot.press("h", "H")  # hide again, and hidden cards go back out of view
            await pilot.pause()
            assert "card:acme/infra#11" not in keys("todo")

    asyncio.run(scenario(False))
    asyncio.run(scenario(True))


def test_new_unlinked_session_needs_a_prompt_and_links_nothing(monkeypatch):
    calls, cwds = [], []
    monkeypatch.setattr(core, "run", lambda argv, timeout=60, cwd=None: calls.append(argv) or cwds.append(cwd) or fake_run(argv))
    assert core.new_unlinked_session("  what is x  ") == "dddd4444"
    assert calls[-1] == ["claude", "--bg", "what is x"] and cwds[-1] == core.SESSION_CWD  # Claude Code names it
    assert core.main(["start", "what", "is", "y", "--name", "side question"]) == 0
    assert calls[-1] == ["claude", "--bg", "--name", "side question", "what is y"]
    assert core.load_links() == {}
    with pytest.raises(ValueError):
        core.new_unlinked_session("  ")


def test_tui_shift_n_and_n_off_a_card_start_an_unlinked_session(monkeypatch):
    from tavla import tui

    started, on_issue = [], []
    monkeypatch.setattr(core, "new_unlinked_session", lambda prompt, name="": started.append(prompt) or "dddd4444")
    monkeypatch.setattr(core, "new_session", lambda target, prompt="", title="", coordinator=False: on_issue.append(target) or "dddd4444")

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.press("N")
            await pilot.pause()
            assert isinstance(app.screen, tui.AskPrompt) and not app.screen.query("#to-progress")
            await pilot.press("enter")  # no prompt yet: stays open
            await pilot.pause()
            assert isinstance(app.screen, tui.AskPrompt) and started == []
            await pilot.press(*"what is x", "enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert started == ["what is x"] and not isinstance(app.screen, tui.AskPrompt)

            unlinked = app.query_one("#col-unlinked")
            unlinked.focus()
            unlinked.index = 0
            await pilot.pause()
            assert "sessions" not in app.current
            await pilot.press("n", *"another", "enter")
            await app.workers.wait_for_complete()
            assert started == ["what is x", "another"] and on_issue == []

    asyncio.run(scenario())


def test_rm_deletes_a_background_session_and_drops_its_links_and_refuses_interactive_ones(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(core, "run", lambda argv, timeout=60, cwd=None: calls.append(argv) or (f"removed {argv[2]}\n" if argv[:2] in (["claude", "rm"], ["claude", "stop"]) else fake_run(argv)))
    core.link("cccc3333", "acme/infra#9")
    assert core.main(["stop", "cccc3333"]) == 0
    assert calls[-1] == ["claude", "stop", "cccc3333"] and core.load_links() == {"cccc3333": ["acme/infra#9"]}
    assert core.main(["rm", "cccc3333"]) == 0
    assert calls[-1] == ["claude", "rm", "cccc3333"] and core.load_links() == {}
    assert core.main(["rm", "eeee5555"]) == 1
    assert "interactive session" in capsys.readouterr().err and calls[-1][:2] == ["claude", "agents"]


def test_self_flag_links_and_deletes_the_session_the_command_runs_in(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(core, "run", lambda argv, timeout=60, cwd=None: calls.append(argv) or f"removed {argv[2]}\n")
    monkeypatch.delenv("CLAUDE_JOB_DIR", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    assert core.main(["rm", "--self"]) == 1
    assert "only inside a Claude Code session" in capsys.readouterr().err
    # A background session is its job directory; no `claude agents` call is needed to find it.
    monkeypatch.setenv("CLAUDE_JOB_DIR", str(core.JOBS / "cccc3333"))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "ffff6666-0000-0000")
    assert core.main(["link", "--self", "acme/infra#9"]) == 0
    assert core.load_links() == {"cccc3333": ["acme/infra#9"]} and calls == []
    assert core.main(["link", "--self"]) == 1 and core.main(["rm", "cccc3333", "--self"]) == 1 and core.main(["rm"]) == 1
    assert core.main(["rm", "--self"]) == 0
    assert calls == [["claude", "rm", "cccc3333"]] and core.load_links() == {}
    # An interactive session has no job directory: it links by its short session id and is not deleted.
    monkeypatch.delenv("CLAUDE_JOB_DIR")
    assert core.main(["link", "--self", "acme/infra#9"]) == 0
    assert core.load_links() == {"ffff6666": ["acme/infra#9"]}
    assert core.main(["rm", "--self"]) == 1
    assert "interactive session" in capsys.readouterr().err and len(calls) == 1


def test_rm_keeps_the_links_when_claude_refuses_to_delete(monkeypatch, capsys):
    def refuse(argv, timeout=60, cwd=None):
        if argv[:2] == ["claude", "rm"]:
            raise RuntimeError("worktree has unpushed commits")
        return fake_run(argv)

    monkeypatch.setattr(core, "run", refuse)
    core.link("cccc3333", "acme/infra#9")
    assert core.main(["rm", "cccc3333"]) == 1
    assert "unpushed commits" in capsys.readouterr().err and core.load_links() == {"cccc3333": ["acme/infra#9"]}


def test_tui_ctrl_x_stops_or_deletes_the_selected_session(monkeypatch):
    from tavla import tui

    done = []
    monkeypatch.setattr(core, "stop_session", lambda sid: done.append(("stop", sid)) or "")
    monkeypatch.setattr(core, "delete_session", lambda sid: done.append(("delete", sid)) or "")

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            unlinked = app.query_one("#col-unlinked")
            unlinked.focus()
            unlinked.index = 0
            await pilot.pause()
            await pilot.press("ctrl+x")
            await pilot.pause()
            assert isinstance(app.screen, tui.StopOrDelete)
            await pilot.press("escape")
            await pilot.pause()
            assert not isinstance(app.screen, tui.StopOrDelete) and done == []
            await pilot.press("ctrl+x", "s")
            await app.workers.wait_for_complete()
            await pilot.press("ctrl+x", "d")
            await app.workers.wait_for_complete()
            assert done == [("stop", "cccc3333"), ("delete", "cccc3333")]

            # A card with one session acts on it; the dialog's own keys don't reach the board.
            blocked = app.query_one("#col-blocked")
            blocked.focus()
            blocked.index = 0
            await pilot.pause()
            await pilot.press("ctrl+x")
            await pilot.pause()
            assert app.screen.sess["id"] == "aaaa1111"
            await pilot.press("n")
            await pilot.pause()
            assert isinstance(app.screen, tui.StopOrDelete)
            await pilot.press("escape")

    asyncio.run(scenario())


def test_tui_names_the_terminal_tab_while_running_and_restores_it(monkeypatch):
    import io

    from tavla import tui

    out = io.StringIO()
    seen = []
    monkeypatch.setattr(tui.BoardApp, "run", lambda self: seen.append(out.getvalue()))
    tui.run(out)
    assert seen == ["\x1b[22;1t\x1b]1;Tavla\x07"]
    assert out.getvalue().endswith("\x1b[23;1t")
    # Ghostty names a tab after the window title.
    monkeypatch.setattr(core, "TERMINAL", "ghostty")
    out = io.StringIO()
    tui.run(out)
    assert seen[-1] == "\x1b[22;2t\x1b]2;Tavla\x07" and out.getvalue().endswith("\x1b[23;2t")


def test_tui_deleting_the_selected_session_drops_it_from_the_detail_panel(monkeypatch):
    import shutil

    from tavla import tui

    def delete(sid):
        shutil.rmtree(core.JOBS / sid)
        return f"removed {sid}"

    monkeypatch.setattr(core, "delete_session", delete)

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()

            def panel():
                return [it.sess["id"] for it in app.query_one("#sessions").children]

            async def select(key):
                lv, i = next((lv, i) for lv in app.query(".col ListView").results(tui.CardList) for i, it in enumerate(lv.children) if app.item_key(it) == key)
                lv.focus()
                lv.index = i
                await pilot.pause()

            # An unlinked session, and a card on the board only through its session's PR.
            for key, sid in [("sess:cccc3333", "cccc3333"), ("card:acme/charts#3", "bbbb2222")]:
                await select(key)
                assert panel() == [sid]
                app.stop_or_delete(app.focused_session(), "delete")
                await app.workers.wait_for_complete()
                await pilot.pause()
                assert sid not in panel() and app.current_key() != key
                assert app.current_key() == app.item_key(app.focused.highlighted_child)  # the detail follows the cursor

    asyncio.run(scenario())


def test_tui_refresh_asked_for_mid_load_runs_after_it(monkeypatch):
    from tavla import tui

    builds = []
    real = core.build_board
    monkeypatch.setattr(core, "build_board", lambda force=False: builds.append(force) or real(force))

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            builds.clear()
            app.loading = True  # a load is under way
            app.action_refresh()
            app.action_refresh(True)
            assert builds == []
            await app.apply(app.data)  # that load lands
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert builds == [True] and not app.loading and app.refresh_queued is None

    asyncio.run(scenario())


def test_tui_new_session_refreshes_before_moving_the_issue_to_in_progress(monkeypatch):
    from tavla import tui

    order = []
    monkeypatch.setattr(core, "new_session", lambda target, prompt="", title="", coordinator=False: "dddd4444")
    monkeypatch.setattr(core, "start_progress", lambda card: order.append("progress") or True)

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            monkeypatch.setattr(app, "action_refresh", lambda force=False: order.append("refresh"))
            card = next(c for c in app.data["cards"] if c["key"] == "acme/infra#11")
            app.start_session(card, "go", progress=True)
            await app.workers.wait_for_complete()
            assert order == ["refresh", "progress", "refresh"]

    asyncio.run(scenario())


def test_tui_prompt_box_moves_by_word_and_edits_in_external_editor(tmp_path, monkeypatch):
    import contextlib

    from tavla import tui

    editor = tmp_path / "editor.sh"
    editor.write_text('#!/bin/sh\nprintf "first line\\nsecond line\\n" > "$1"\n')
    editor.chmod(0o755)
    monkeypatch.setenv("VISUAL", str(editor))
    answers = []

    class Host(tui.App):
        def on_mount(self) -> None:
            self.push_screen(tui.AskPrompt("New background session"), answers.append)

    async def scenario():
        app = Host()
        async with app.run_test() as pilot:
            app.suspend = contextlib.nullcontext  # the headless driver cannot hand the terminal over
            box = app.screen.query_one("#prompt", tui.PromptArea)
            box.focus()
            await pilot.press(*"fix the deploy")
            await pilot.press("alt+left")
            assert box.cursor_location == (0, 8)
            await pilot.press("alt+left", "alt+shift+right")
            assert box.selected_text == "the"
            await pilot.press("alt+up")
            assert box.cursor_location == (0, 0)
            await pilot.press("ctrl+g")
            await pilot.pause()
            assert box.text == "first line\nsecond line"  # the editor's trailing newline is dropped
            assert box.cursor_location == (1, 11)
            await pilot.press("enter")
            await pilot.pause()

    asyncio.run(scenario())
    assert answers == [("first line\nsecond line", False, False, False)]


def test_tui_one_line_fields_move_by_word():
    from tavla import tui

    class Host(tui.App):
        def compose(self):
            yield tui.WordInput(value="owner/repo issue title")

    async def scenario():
        app = Host()
        async with app.run_test() as pilot:
            field = app.query_one(tui.WordInput)
            field.focus()
            field.cursor_position = len(field.value)
            await pilot.press("alt+left")
            assert field.cursor_position == len("owner/repo issue ")
            await pilot.press("alt+shift+left")
            assert field.selected_text == "issue "

    asyncio.run(scenario())


def test_config_file_sets_projects_issue_repos_session_dir_and_theme(monkeypatch):
    core.CONFIG.mkdir(parents=True)
    (core.CONFIG / "config.toml").write_text(
        'session_dir = "~/somewhere"\ntheme = "nord"\n\n'
        '[[projects]]\nowner = "octo"\nnumber = 4\nbacklog = true\n\n[[projects]]\nowner = "octo-org"\nnumber = 9\n\n'
        '[[issue_repos]]\nrepo = "octo/todo"\nlabel = "Mine"\n\n[[issue_repos]]\nrepo = "octo-org/tracker"\n'
    )
    core.load_config()
    assert core.PROJECTS == [{"owner": "octo", "number": "4", "is_backlog": True}, {"owner": "octo-org", "number": "9", "is_backlog": False}]
    assert core.ISSUE_REPOS == [("octo/todo", "Mine"), ("octo-org/tracker", "octo-org/tracker")]
    assert core.SESSION_CWD == core.Path.home() / "somewhere" and core.THEME == "nord"


def test_finished_unlinked_sessions_stay_listed_for_the_configured_number_of_days():
    def age(days):
        st = {**JOBS["cccc3333"], "updatedAt": (datetime.now(UTC) - timedelta(days=days)).isoformat()}
        (core.JOBS / "cccc3333" / "state.json").write_text(json.dumps(st))
        return [s["id"] for s in core.build_board()["unlinked"]]

    assert age(9) == ["cccc3333"] and age(11) == []  # 10 days without a config file
    core.CONFIG.mkdir(parents=True, exist_ok=True)
    (core.CONFIG / "config.toml").write_text("unlinked_days = 0.5\n")
    core.load_config()
    assert age(0.4) == ["cccc3333"] and age(1) == []
    (core.CONFIG / "config.toml").write_text('unlinked_days = "soon"\n')
    with pytest.raises(ValueError, match="unlinked_days must be a number of days"):
        core.load_config()


def test_load_reviews_maps_search_to_rows(monkeypatch):
    monkeypatch.setattr(core, "REVIEW_QUERY", "is:open review-requested:@me -author:bot[bot]")
    rows, fresh = core.load_reviews(False, [])
    assert fresh is True
    assert [r["key"] for r in rows] == ["acme/infra#412", "acme/web#88"]
    assert {k: rows[0][k] for k in ("author", "reviewDecision", "ci")} == {"author": "alice", "reviewDecision": "", "ci": "SUCCESS"}
    assert rows[1]["reviewDecision"] == "APPROVED"
    assert GRAPHQL_CALLS.count("review search") == 1


def test_load_reviews_uses_cache_within_ttl(monkeypatch):
    monkeypatch.setattr(core, "REVIEW_QUERY", "review-requested:@me")
    core.load_reviews(False, [])
    rows, fresh = core.load_reviews(False, [])
    assert fresh is False and len(rows) == 2
    assert GRAPHQL_CALLS.count("review search") == 1


def test_load_reviews_without_query_calls_nothing(monkeypatch):
    monkeypatch.setattr(core, "REVIEW_QUERY", "")
    assert core.load_reviews(True, []) == ([], False)
    assert "review search" not in GRAPHQL_CALLS


def test_load_reviews_keeps_the_cache_when_github_gives_no_answer(monkeypatch):
    monkeypatch.setattr(core, "REVIEW_QUERY", "review-requested:@me")
    core.load_reviews(False, [])
    before = (core.CONFIG / "reviews-cache.json").read_text()
    for body in ({}, {"errors": [{"message": "bad query"}]}):
        monkeypatch.setattr(core, "graphql", lambda query, variables=None, body=body: body)
        errors: list[str] = []
        rows, fresh = core.load_reviews(True, errors)
        assert [r["key"] for r in rows] == ["acme/infra#412", "acme/web#88"] and fresh is False and len(errors) == 1
        assert (core.CONFIG / "reviews-cache.json").read_text() == before


def test_load_reviews_force_bypasses_the_cache(monkeypatch):
    monkeypatch.setattr(core, "REVIEW_QUERY", "review-requested:@me")
    core.load_reviews(False, [])
    _, fresh = core.load_reviews(True, [])
    assert fresh is True and GRAPHQL_CALLS.count("review search") == 2


def test_load_reviews_lets_rate_limits_through(monkeypatch):
    monkeypatch.setattr(core, "REVIEW_QUERY", "review-requested:@me")

    def limited(query, variables=None):
        raise core.RateLimited("graphql: API rate limit exceeded")

    monkeypatch.setattr(core, "graphql", limited)
    with pytest.raises(core.RateLimited):
        core.load_reviews(False, [])


def test_review_search_adds_is_pr():
    assert core.review_search("review-requested:@me") == "is:pr review-requested:@me"
    assert core.review_search("is:pr is:open") == "is:pr is:open"


def test_load_config_reads_review_keys():
    core.CONFIG.mkdir(parents=True, exist_ok=True)
    (core.CONFIG / "config.toml").write_text('review_query = "review-requested:@me"\nreview_skill = "/my-review"\n')
    core.load_config()
    assert (core.REVIEW_QUERY, core.REVIEW_SKILL) == ("review-requested:@me", "/my-review")


def test_load_config_rejects_non_string_review_query():
    core.CONFIG.mkdir(parents=True, exist_ok=True)
    (core.CONFIG / "config.toml").write_text("review_query = 3\n")
    with pytest.raises(ValueError, match="review_query"):
        core.load_config()


def test_config_file_with_a_broken_entry_is_reported_with_its_path(capsys):
    core.CONFIG.mkdir(parents=True)
    (core.CONFIG / "config.toml").write_text('[[issue_repos]]\nrepo = "not-a-repo"\n')
    assert core.main(["dump"]) == 1
    err = capsys.readouterr().err
    assert "config.toml" in err and "owner/repo" in err


def test_without_a_config_the_board_shows_assigned_and_linked_issues_and_reads_no_project(monkeypatch):
    monkeypatch.setattr(core, "PROJECTS", [])
    monkeypatch.setattr(core, "ISSUE_REPOS", [])
    core.load_config()  # no config.toml: the defaults stay
    board = core.build_board(force=True)
    assert {"acme/infra#7", "acme/infra#9"} <= {c["key"] for c in board["cards"]}
    assert not [c for c in GRAPHQL_CALLS if c.startswith("project")] and not board["errors"]
    assert core.main(["create", "A title"]) == 1


def test_tui_new_issue_without_a_configured_repo_says_where_to_add_one(monkeypatch):
    from tavla import tui

    monkeypatch.setattr(core, "ISSUE_REPOS", [])

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 50)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.press("i")
            await pilot.pause()
            assert not isinstance(app.screen, tui.NewIssue)
            assert any("issue_repos" in str(n.message) for n in app._notifications)

    asyncio.run(scenario())


def delete_job(monkeypatch, jid, session_id):
    """Give the job a session id, then make `claude rm` remove its directory as the real one does."""
    import shutil

    state = core.JOBS / jid / "state.json"
    state.write_text(json.dumps({**json.loads(state.read_text()), "sessionId": session_id}))

    def run(argv, timeout=60, cwd=None):
        if argv[:2] == ["claude", "rm"]:
            shutil.rmtree(core.JOBS / argv[2])
            return f"removed {argv[2]}\n"
        return fake_run(argv, timeout, cwd)

    monkeypatch.setattr(core, "run", run)


def test_deleted_session_stays_on_its_card_and_resumes_under_the_same_id(monkeypatch, capsys):
    delete_job(monkeypatch, "cccc3333", "cccc3333-aaaa-bbbb")
    core.link("cccc3333", "acme/infra#9")
    card = next(c for c in core.build_board()["cards"] if c["key"] == "acme/infra#9")
    assert [s["id"] for s in card["sessions"]] == ["cccc3333"] and card["pastSessions"] == []
    core.delete_session("cccc3333")
    assert core.load_links() == {}
    board = core.build_board()
    card = next(c for c in board["cards"] if c["key"] == "acme/infra#9")
    assert card["sessions"] == [] and card["sessionColumn"] == "backlog"  # a deleted session places no card
    [past] = card["pastSessions"]
    assert (past["id"], past["name"], past["state"], past["isPast"], past["result"]) == ("cccc3333", "random question", "deleted", True, "x is y")
    assert core.matches(card, "random question")
    assert all(s["id"] != "cccc3333" for s in board["unlinked"])

    assert core.main(["resume", "cccc"]) == 0
    assert RESUMED == [{"argv": ["claude", "--bg", "--name", "random question", "--resume", "cccc3333-aaaa-bbbb"], "cwd": core.SESSION_CWD}]
    assert core.load_links() == {"cccc3333": ["acme/infra#9"]}  # back on its card once it is listed again
    assert "Resumed cccc3333" in capsys.readouterr().out
    assert core.main(["resume", "nope"]) == 1 and "no recorded session" in capsys.readouterr().err


def test_resume_leaves_a_session_that_is_still_listed_alone():
    state = core.JOBS / "aaaa1111" / "state.json"
    state.write_text(json.dumps({**JOBS["aaaa1111"], "sessionId": "aaaa1111-x"}))
    core.build_board()
    assert core.resume_session("aaaa1111")["id"] == "aaaa1111" and RESUMED == []


def test_session_deleting_itself_before_any_board_saw_it_is_still_recorded(monkeypatch):
    delete_job(monkeypatch, "cccc3333", "cccc3333-aaaa-bbbb")
    core.link("cccc3333", "acme/infra#9")
    core.delete_session("cccc3333")
    card = next(c for c in core.build_board()["cards"] if c["key"] == "acme/infra#9")
    assert [(s["id"], s["sessionId"], s["name"]) for s in card["pastSessions"]] == [("cccc3333", "cccc3333-aaaa-bbbb", "random question")]


def test_sessions_deleted_before_history_existed_are_found_through_their_links_and_transcripts(tmp_path):
    project = core.TRANSCRIPTS / "-w-notes"
    project.mkdir(parents=True)
    rows = [{"type": "agent-name", "agentName": "old digging"}, "not an object", {"type": "user", "cwd": str(tmp_path)}]
    (project / "ffff6666-1111-2222.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n{broken\n")
    core.save_links({"ffff6666": ["acme/infra#9"], "99990000": ["acme/infra#9"]})  # the second has no conversation left
    card = next(c for c in core.build_board()["cards"] if c["key"] == "acme/infra#9")
    assert [(s["id"], s["sessionId"], s["name"], s["cwd"]) for s in card["pastSessions"]] == [("ffff6666", "ffff6666-1111-2222", "old digging", str(tmp_path))]
    assert core.resume_session("ffff6666")["cwd"] == str(tmp_path) and RESUMED[0]["cwd"] == tmp_path
    (project / "ffff6666-1111-2222.jsonl").unlink()
    core.build_board()  # read once: the record, not the file, carries it from here on
    assert set(core.load_history()) >= {"ffff6666", "99990000"}


def test_ended_interactive_session_is_not_past_while_claude_agents_fails(monkeypatch):
    core.link("eeee5555", "acme/infra#9")
    core.build_board()

    def run(argv, timeout=60, cwd=None):
        if argv[:2] == ["claude", "agents"]:
            raise RuntimeError("claude: not found")
        return fake_run(argv, timeout, cwd)

    monkeypatch.setattr(core, "run", run)
    card = next(c for c in core.build_board()["cards"] if c["key"] == "acme/infra#9")
    assert card["pastSessions"] == []
    monkeypatch.setattr(core, "run", lambda argv, timeout=60, cwd=None: "[]" if argv[:2] == ["claude", "agents"] else fake_run(argv, timeout, cwd))
    card = next(c for c in core.build_board()["cards"] if c["key"] == "acme/infra#9")
    assert [(s["id"], s["state"]) for s in card["pastSessions"]] == [("eeee5555", "ended")]


def test_tui_deleted_sessions_come_last_under_a_divider_and_enter_resumes_and_attaches(monkeypatch):
    from tavla import tui

    delete_job(monkeypatch, "cccc3333", "cccc3333-aaaa-bbbb")
    core.link("cccc3333", "acme/infra#7")
    core.build_board()
    core.delete_session("cccc3333")
    attached, stopped = [], []
    monkeypatch.setattr(core, "attach", lambda sid, title="", dry_run=False, cwd="": attached.append((sid, title, cwd)) or "")
    monkeypatch.setattr(core, "stop_session", lambda sid: stopped.append(sid) or "")

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            blocked = app.query_one("#col-blocked")
            blocked.focus()
            blocked.index = 0
            await pilot.pause()
            rows = list(app.query_one("#sessions").children)
            assert [type(r).__name__ for r in rows] == ["SessDetailRow", "Divider", "SessDetailRow"]
            assert rows[0].sess["id"] == "aaaa1111" and rows[2].sess["id"] == "cccc3333" and rows[2].has_class("is-past")
            assert str(app.query_one("#count-sessions").render()) == "1"  # live sessions only
            assert rows[1].region.y - rows[0].region.y == 2  # a blank line sets the divider off from the live sessions
            await pilot.press("enter", "down")  # into the sessions, over the divider
            await pilot.pause()
            assert app.query_one("#sessions").highlighted_child is rows[2]
            # Only enter acts on a deleted session.
            await pilot.press("ctrl+x")
            await pilot.pause()
            assert not isinstance(app.screen, tui.StopOrDelete) and any("enter resumes it" in str(n.message) for n in app._notifications)
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert [r["argv"][-1] for r in RESUMED] == ["cccc3333-aaaa-bbbb"] and stopped == []
            assert attached == [("cccc3333", "random question", str(core.SESSION_CWD))]
            assert core.load_links()["cccc3333"] == ["acme/infra#7"]

    asyncio.run(scenario())


def test_tui_enter_on_a_card_with_only_deleted_sessions_lands_on_the_first_of_them(monkeypatch):
    from tavla import tui

    delete_job(monkeypatch, "cccc3333", "cccc3333-aaaa-bbbb")
    core.link("cccc3333", "acme/infra#9")
    core.build_board()
    core.delete_session("cccc3333")

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            todo = app.query_one("#col-todo")
            todo.focus()
            todo.index = next(i for i, it in enumerate(todo.children) if getattr(it, "card", {}).get("key") == "acme/infra#9")
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            sessions = app.query_one("#sessions")
            assert app.focused is sessions and sessions.highlighted_child.sess["id"] == "cccc3333"
            assert sessions.children[0].region.y == sessions.region.y  # no blank line above a divider that comes first

    asyncio.run(scenario())


def test_cards_carry_their_parent_issue_and_a_filter_matches_it():
    cards = {c["key"]: c for c in core.build_board()["cards"]}
    flaky = cards["acme/infra#7"]
    assert flaky["parent"] == {"key": "acme/platform#2", "title": "Reliable rollouts", "url": "https://github.com/acme/platform/issues/2", "isOpen": True, "subIssues": {"total": 4, "completed": 1}}
    assert cards["acme/charts#3"]["parent"] is None
    for query in ("rollouts", "platform#2", "acme/platform#2", "flaky reliable"):
        assert core.matches(flaky, query), query
    assert [k for k, c in cards.items() if not c["searchOnly"] and core.matches(c, "reliable rollouts")] == ["acme/infra#7"]


def test_groups_by_parent_issue_with_a_parent_card_leading_its_own_group():
    board = core.build_board()
    groups = {g["id"]: g for g in core.groups([c for c in board["cards"] if not c["searchOnly"]], "parent")}
    assert [c["key"] for c in groups["acme/platform#2"]["cards"]] == ["acme/infra#7"]
    assert [c["key"] for c in groups["acme/infra#9"]["cards"]] == ["acme/infra#9", "acme/infra#11"]  # the parent is a card too, and leads
    assert list(groups)[-1] == "none" and [c["key"] for c in groups["none"]["cards"]] == ["acme/charts#3"]
    text = core.summary(board, "parent")
    assert "## Reliable rollouts (1) [acme/platform#2 1/4 done]\n- acme/infra#7 Deploy is flaky [Blocked]" in text
    assert "## No parent (1)\n- acme/charts#3" in text


def test_tui_card_and_list_row_name_the_parent_issue():
    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert str(app.query_one("#col-blocked CardItem .card-parent").render()) == "2 ↳ platform #2 Reliable rollouts"
            todo = {c.card["key"]: c for c in app.query("#col-todo CardItem")}
            assert str(todo["acme/infra#11"].query_one(".card-parent").render()) == "1 ↳ #9 Assigned but untouched"  # same repository: the number is enough
            assert not todo["acme/charts#3"].query(".card-parent")
            await pilot.press("v")
            await pilot.pause()
            rows = {r.card["key"]: r for r in app.query(tui.CardRow)}
            assert str(rows["acme/infra#7"].query_one(".c-parent").render()) == "2 ↳ platform #2 Reliable rollouts"
            assert str(rows["acme/charts#3"].query_one(".c-parent").render()) == ""

    asyncio.run(scenario())


def test_tui_list_view_groups_by_parent_issue_and_the_board_does_not():
    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.press("g", "g")  # the board has two groupings
            await pilot.pause()
            assert app.grouping == "status"
            await pilot.press("v", "g", "g")
            await pilot.pause()
            assert app.grouping == "parent" and "grouped by parent issue" in str(app.query_one("#status").render())
            heads = [(r.group["title"], r.group["count"], str(r.query_one(".group-note").render())) for r in app.query(tui.GroupRow)]
            assert heads == [("Reliable rollouts", 1, "2 platform #2  ☑ 1/4"), ("Assigned but untouched", 2, "1 infra #9  ☑ 0/1"), ("No parent", 1, ""), ("Unlinked", 1, "")]
            rows = {r.card["key"]: r for r in app.query(tui.CardRow)}
            cells = [str(lb.render()) for lb in rows["acme/infra#7"].query("Label")]
            assert "Blocked" in cells and not any("Reliable" in c for c in cells)  # the heading names the parent, the row keeps its status
            await pilot.press("v")  # back on the board the columns are by status again
            await pilot.pause()
            assert app.grouping == "status" and app.query_one("#count-blocked")

    asyncio.run(scenario())


def test_tui_number_keys_filter_on_a_parent_issue():
    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()

            def shown():
                return sorted(c.card["key"] for c in app.query(tui.CardItem)), len(app.query(tui.SessItem))

            everything = shown()
            assert everything[1] == 1
            await pilot.press("1")  # acme/infra#9, the first parent in key order
            await pilot.pause()
            assert shown() == (["acme/infra#11", "acme/infra#9"], 0)  # the parent's own card stays, unlinked sessions go
            status = str(app.query_one("#status").render())
            assert "parent 1 Assigned but untouched" in status and "2 of " in status
            await pilot.press("2")  # another parent replaces the first
            await pilot.pause()
            assert shown() == (["acme/infra#7"], 0)
            await pilot.press("v")  # the list view keeps the filter
            await pilot.pause()
            assert [r.card["key"] for r in app.query(tui.CardRow)] == ["acme/infra#7"]
            await pilot.press("v", "2")  # the same key again shows everything
            await pilot.pause()
            assert shown() == everything and "parent" not in str(app.query_one("#status").render()).split("grouped by")[1]
            await pilot.press("1", "escape")  # so does esc
            await pilot.pause()
            assert shown() == everything and app.parent_filter is None
            await pilot.press("5")
            await pilot.pause()
            assert shown() == everything  # no fifth parent: nothing changes

    asyncio.run(scenario())


def test_tui_parents_on_the_board_get_distinct_colours():
    from tavla import tui

    keys = [f"acme/infra#{n}" for n in range(1, 9)]
    tui.assign_parent_colors([{"parent": {"key": k}} for k in keys] + [{"parent": None}])
    assert len({tui.parent_color(k) for k in keys}) == 8
    first = {k: tui.parent_color(k) for k in keys}
    tui.assign_parent_colors([{"parent": {"key": k}} for k in reversed(keys)])
    assert {k: tui.parent_color(k) for k in keys} == first  # the same set of parents gets the same colours


def test_metadata_cached_without_a_parent_is_fetched_again_at_once():
    core.build_board()
    cache_file = core.CONFIG / "meta-cache.json"
    cache = json.loads(cache_file.read_text())
    del cache["acme/infra#7"]["info"]["parent"]  # as a version before parents wrote it
    cache_file.write_text(json.dumps(cache))
    GRAPHQL_CALLS.clear()
    cards = {c["key"]: c for c in core.build_board()["cards"]}
    assert GRAPHQL_CALLS.count("refs") == 1 and cards["acme/infra#7"]["parent"]["key"] == "acme/platform#2"
    GRAPHQL_CALLS.clear()
    core.build_board()
    assert "refs" not in GRAPHQL_CALLS  # and then it is cached like the rest


def test_review_session_places_no_issue_card():
    board = core.build_board()
    assert "acme/infra#5" not in {c["key"] for c in board["cards"]}
    assert "rev1" not in {s["id"] for s in board["unlinked"]}


def test_manual_review_link_is_not_an_issue_link():
    core.link_review("aaaa1111", "acme/infra#7")
    sess = next(s for s, _ in core.read_sessions(core.load_links(), []) if s["id"] == "aaaa1111")
    assert sess["reviews"] == ["acme/infra#7"] and "acme/infra#7" not in sess["issues"]


def test_work_session_keeps_card_when_same_pr_is_reviewed():
    (core.JOBS / "rev2").mkdir()
    (core.JOBS / "rev2" / "state.json").write_text(json.dumps({"name": "review chart bump", "state": "idle", "intent": "/code-review https://github.com/acme/charts/pull/40", "updatedAt": NOW}))
    board = core.build_board()
    card = next(c for c in board["cards"] if c["key"] == "acme/charts#3")
    assert [s["id"] for s in card["sessions"]] == ["bbbb2222"]
    assert "rev2" not in {s["id"] for s in board["unlinked"]}


def test_review_session_whose_pr_is_also_its_child_places_no_issue_card():
    st = {**JOBS["rev1"], "children": [{"kind": "pr", "href": "https://github.com/acme/infra/pull/60"}]}
    (core.JOBS / "rev1" / "state.json").write_text(json.dumps(st))
    board = core.build_board()
    assert "acme/infra#5" not in {c["key"] for c in board["cards"]}
    assert "rev1" not in {s["id"] for s in board["unlinked"]}


# "review:owner/repo#N" parses as no ref by itself; a URL after the prefix would, without the split.
@pytest.mark.parametrize("pr", ["acme/infra#60", "https://github.com/acme/infra/pull/60"])
def test_manual_review_link_places_no_issue_card(pr, monkeypatch):
    queries = []
    monkeypatch.setattr(core, "graphql", lambda query, variables=None: queries.append(query) or fake_graphql(query, variables))
    (core.JOBS / "rev1" / "state.json").write_text(json.dumps({**JOBS["rev1"], "intent": "look at this"}))
    core.link_review("rev1", pr)
    board = core.build_board()
    assert not any("issueOrPullRequest(number: 60)" in q for q in queries)  # the reviewed PR is not resolved for issues
    assert "acme/infra#5" not in {c["key"] for c in board["cards"]}
    assert "rev1" not in {s["id"] for s in board["unlinked"]}


def test_custom_prompt_review_places_no_issue_card():
    (core.JOBS / "rev1" / "state.json").write_text(json.dumps({**JOBS["rev1"], "intent": "look at the migration\n\nhttps://github.com/acme/infra/pull/60"}))
    core.link_review("rev1", "acme/infra#60")
    board = core.build_board()
    assert "acme/infra#5" not in {c["key"] for c in board["cards"]}
    assert "rev1" not in {s["id"] for s in board["unlinked"]}


def needs_card(key, in_search=True):
    return {"key": key, "inSearch": in_search}


def test_reviews_grouped_needs_and_approved(monkeypatch):
    monkeypatch.setattr(core, "REVIEW_QUERY", "review-requested:@me")
    board = core.build_board()
    reviews = board["reviews"]
    assert [c["key"] for c in reviews["needs"]] == ["acme/infra#412"] and [c["key"] for c in reviews["approved"]] == ["acme/web#88"]
    assert all(c["isReview"] and c["inSearch"] for c in reviews["needs"] + reviews["approved"])
    assert (reviews["needs"][0]["status"], reviews["approved"][0]["status"]) == ("Needs review", "Approved")
    assert board["reviewsFresh"] is True and board["reviewsConfigured"] is True


def test_review_with_live_session_stays_after_leaving_search(monkeypatch):
    monkeypatch.setattr(core, "REVIEW_QUERY", "review-requested:@me")
    job = core.JOBS / "rev412"
    job.mkdir()
    (job / "state.json").write_text(json.dumps({"name": "review infra 412", "state": "working", "intent": "/code-review https://github.com/acme/infra/pull/412", "updatedAt": NOW}))
    first = core.build_board()["reviews"]["needs"]
    assert [c["key"] for c in first] == ["acme/infra#412"] and [s["id"] for s in first[0]["sessions"]] == ["rev412"]
    assert first[0]["sessionColumn"] == "working"

    def without_412(query, variables=None):
        body = fake_graphql(query, variables)
        if "search(type: ISSUE" in query:
            body["data"]["search"]["nodes"] = [n for n in body["data"]["search"]["nodes"] if n.get("number") != 412]
        return body

    monkeypatch.setattr(core, "graphql", without_412)
    kept = core.build_board(force=True)["reviews"]["needs"]
    assert [(c["key"], c["inSearch"]) for c in kept] == [("acme/infra#412", False)]
    old = (datetime.now(UTC) - timedelta(seconds=core.RECENT_S + 60)).isoformat()
    (job / "state.json").write_text(json.dumps({"name": "review infra 412", "state": "idle", "intent": "/code-review https://github.com/acme/infra/pull/412", "updatedAt": old}))
    assert core.build_board(force=True)["reviews"]["needs"] == []


def test_first_review_answer_seeds_without_alert():
    assert core.take_review_alerts([needs_card("acme/infra#412")]) == []
    assert core.load_review_state()["inNeeds"] == ["acme/infra#412"]


def test_review_alerts_on_entry_and_reentry():
    core.take_review_alerts([needs_card("a/b#1")])
    assert [c["key"] for c in core.take_review_alerts([needs_card("a/b#1"), needs_card("a/b#2")])] == ["a/b#2"]
    core.take_review_alerts([needs_card("a/b#2")])  # #1 left Needs review
    assert [c["key"] for c in core.take_review_alerts([needs_card("a/b#1"), needs_card("a/b#2")])] == ["a/b#1"]


def test_review_alerts_ignore_cards_out_of_search():
    core.take_review_alerts([])
    assert core.take_review_alerts([needs_card("a/b#3", in_search=False)]) == []


def test_cached_board_reviews_are_not_fresh(monkeypatch):
    monkeypatch.setattr(core, "REVIEW_QUERY", "review-requested:@me")
    core.build_board()
    board = core.cached_board()
    assert board["reviewsFresh"] is False
    assert [c["key"] for c in board["reviews"]["needs"]] == ["acme/infra#412"]


def test_review_state_reads_empty_when_missing_or_unreadable():
    assert core.load_review_state() == {"inNeeds": None, "known": {}}
    core.CONFIG.mkdir(parents=True, exist_ok=True)
    (core.CONFIG / "reviews.json").write_text("{not json")
    assert core.load_review_state() == {"inNeeds": None, "known": {}}


def test_review_state_reads_empty_when_wrong_shape():
    core.CONFIG.mkdir(parents=True, exist_ok=True)
    (core.CONFIG / "reviews.json").write_text(json.dumps({"inNeeds": "a/b#1", "known": {"a/b#2": {"title": "no key"}}}))
    assert core.load_review_state() == {"inNeeds": None, "known": {}}


def test_board_keeps_reviews_when_review_state_cannot_be_saved(monkeypatch):
    monkeypatch.setattr(core, "REVIEW_QUERY", "review-requested:@me")

    def fail(state):
        raise OSError("disk full")

    monkeypatch.setattr(core, "save_review_state", fail)
    board = core.build_board()
    assert board["cards"] and [c["key"] for c in board["reviews"]["needs"]] == ["acme/infra#412"]
    assert any(e.startswith("reviews.json:") for e in board["errors"])


def test_review_state_is_saved_without_leftover_files():
    core.save_review_state({"inNeeds": ["a/b#1"], "known": {}})
    assert [p.name for p in core.CONFIG.iterdir()] == ["reviews.json"]
    assert core.load_review_state()["inNeeds"] == ["a/b#1"]


def review_app(monkeypatch, query="review-requested:@me"):
    from tavla import tui

    monkeypatch.setattr(core, "REVIEW_QUERY", query)
    return tui.BoardApp()


def test_alert_text_one_and_many():
    from tavla import tui

    one = [{"key": "acme/infra#412", "title": "Add retry"}]
    assert tui.alert_text(one) == "Review requested: infra #412 Add retry"
    assert tui.alert_text(one * 3) == "Review requests: 3 PRs need your review"
    assert not tui.alert_text(one * 12)[0].isdigit()  # Ghostty reads OSC 9;12 as a ConEmu sequence and shows nothing


def test_alert_text_strips_control_characters_and_cuts_length():
    from tavla import tui

    text = tui.alert_text([{"key": "a/b#1", "title": "x\x1b]0;pwned\x07y\n\x7f\x9bz"}])
    assert not any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in text)
    assert text == "Review requested: b #1 x]0;pwnedyz"
    assert len(tui.alert_text([{"key": "a/b#1", "title": "t" * 500}])) == 200


def test_desktop_alert_writes_osc9_only_with_a_real_driver(monkeypatch):
    from tavla import tui

    app = tui.BoardApp()
    notes, written = [], []
    monkeypatch.setattr(app, "notify", lambda text, **kw: notes.append(text))
    app.desktop_alert("hi")  # no driver yet
    assert notes == ["hi"]
    monkeypatch.setattr(app, "_driver", type("D", (), {"is_headless": False, "write": lambda self, d: written.append(d)})())
    app.desktop_alert("hi")
    assert written == ["\x1b]9;hi\x07"] and notes == ["hi", "hi"]
    monkeypatch.setattr(app, "_driver", type("D", (), {"is_headless": True, "write": lambda self, d: written.append(d)})())
    app.desktop_alert("hi")
    assert written == ["\x1b]9;hi\x07"]


def alert_app(monkeypatch):
    app = review_app(monkeypatch)
    alerts = []
    monkeypatch.setattr(app, "desktop_alert", alerts.append)
    return app, alerts


def test_tui_alerts_once_for_new_needs_review(monkeypatch):
    app, alerts = alert_app(monkeypatch)
    core.save_review_state({**core.load_review_state(), "inNeeds": []})

    async def scenario():
        async with app.run_test(size=(200, 50)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()

    asyncio.run(scenario())
    assert len(alerts) == 1 and alerts[0].startswith("Review requested: infra #412 ")


def test_tui_alert_title_with_markup_is_shown_literally(monkeypatch):
    app = review_app(monkeypatch)
    toasts = []
    real_notify = app.notify
    monkeypatch.setattr(app, "notify", lambda text, **kw: toasts.append((text, kw)) or real_notify(text, **kw))
    title = "[WIP] x [/oops] y"

    async def scenario():
        async with app.run_test(size=(200, 50)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            core.save_review_state({**core.load_review_state(), "inNeeds": []})
            card = {"key": "acme/infra#7", "title": title, "inSearch": True}
            await app.apply({**app.data, "reviewsFresh": True, "reviews": {"needs": [card], "approved": []}})
            await pilot.pause()

    asyncio.run(scenario())
    assert [(t, kw.get("markup")) for t, kw in toasts] == [(f"Review requested: infra #7 {title}", False)]


def test_tui_no_alert_from_cached_board(monkeypatch):
    core.REVIEW_QUERY = "review-requested:@me"
    core.build_board()  # fills the caches and seeds the alert set
    cache = json.loads((core.CONFIG / "reviews-cache.json").read_text())
    cache["items"].append({**cache["items"][0], "key": "acme/infra#999", "number": 999})
    (core.CONFIG / "reviews-cache.json").write_text(json.dumps(cache))
    app, alerts = alert_app(monkeypatch)
    drawn = []
    real_show = app.show_board
    monkeypatch.setattr(app, "show_board", lambda data: drawn.append([c["key"] for c in data["reviews"]["needs"]]) or real_show(data))

    async def scenario():
        async with app.run_test(size=(200, 50)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()

    asyncio.run(scenario())
    assert any("acme/infra#999" in keys for keys in drawn)
    assert alerts == []


def test_tui_unwritable_review_state_is_a_toast_not_a_crash(monkeypatch):
    app, alerts = alert_app(monkeypatch)
    toasts = []
    monkeypatch.setattr(app, "notify", lambda text, **kw: toasts.append((text, kw.get("severity"))))

    def refuse(needs):
        raise OSError("read-only")

    monkeypatch.setattr(core, "take_review_alerts", refuse)

    async def scenario():
        async with app.run_test(size=(200, 50)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert app.data["fetchedAt"]  # the board still drew

    asyncio.run(scenario())
    assert alerts == [] and any(sev == "error" and "read-only" in t for t, sev in toasts)


def test_tui_R_shows_review_columns_and_back(monkeypatch):
    app = review_app(monkeypatch)

    async def scenario():
        async with app.run_test(size=(200, 50)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.press("R")
            await pilot.pause()
            assert app.mode == "reviews"
            assert app.query("#col-review-needs") and app.query("#col-review-approved") and not app.query("#col-todo")
            assert (str(app.query_one("#count-review-needs").content), str(app.query_one("#count-review-approved").content)) == ("1", "1")
            assert [app.item_key(it) for it in app.query_one("#col-review-approved").children] == ["pr:acme/web#88"]
            await pilot.press("R")
            await pilot.pause()
            assert app.mode == "board" and app.query("#col-todo") and not app.query("#col-review-needs")
            await pilot.press("R", "escape")  # esc also goes back to the board
            await pilot.pause()
            assert app.mode == "board" and app.query("#col-todo")

    asyncio.run(scenario())


def test_tui_status_line_counts_reviews_on_board(monkeypatch):
    from tavla import tui

    app = review_app(monkeypatch)

    async def scenario():
        async with app.run_test(size=(200, 50)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "reviews 1 (+1 approved)" in str(app.query_one("#status").render())
            await pilot.press("R")
            await pilot.pause()
            status = str(app.query_one("#status").render())
            assert "review view" in status and "reviews 1 (+1 approved)" in status

    assert tui.review_indicator({"needs": [], "approved": []}) == ""
    assert tui.review_indicator({"needs": [], "approved": [needs_card("a/b#1")]}) == "reviews 0 (+1 approved)"
    assert tui.review_indicator({"needs": [needs_card("a/b#1")], "approved": []}) == "[$warning]reviews 1 (+0 approved)[/]"
    asyncio.run(scenario())


def test_tui_status_line_counts_only_prs_still_in_the_search():
    from tavla import tui

    kept = needs_card("a/b#1", in_search=False)
    assert tui.review_indicator({"needs": [kept], "approved": [kept]}) == ""
    assert tui.review_indicator({"needs": [kept, needs_card("a/b#2")], "approved": [kept]}) == "[$warning]reviews 1 (+0 approved)[/]"


def test_tui_refresh_during_column_rebuild_is_drawn_after_it(monkeypatch):
    app = review_app(monkeypatch)

    async def scenario():
        async with app.run_test(size=(200, 50)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            data = app.data
            # R mid-rebuild: the mode has changed and the review columns are not mounted yet when the refresh lands.
            app.mode, app.rebuilding = "reviews", True
            await app.apply(data)
            app.rebuilding = False
            await app.build_columns()
            await app.fill_columns()
            await pilot.pause()
            assert [app.item_key(it) for it in app.query_one("#col-review-approved").children] == ["pr:acme/web#88"]

    asyncio.run(scenario())


def test_tui_failed_refresh_does_not_alert_again(monkeypatch):
    app, alerts = alert_app(monkeypatch)
    taken = []

    async def scenario():
        async with app.run_test(size=(200, 50)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert app.data["reviewsFresh"]

            def fail(force=False):
                raise RuntimeError("gh down")

            monkeypatch.setattr(core, "build_board", fail)
            monkeypatch.setattr(core, "take_review_alerts", lambda needs: taken.append(needs) or [])
            app.action_refresh()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert app.data["errors"] == ["gh down"]

    asyncio.run(scenario())
    assert taken == [] and alerts == []


def test_tui_board_only_keys_do_nothing_in_review_view(monkeypatch):
    app = review_app(monkeypatch)

    async def scenario():
        async with app.run_test(size=(200, 50)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.press("R", "g", "1", "h", "n")
            await pilot.pause()
            assert (app.mode, app.grouping, app.view, app.parent_filter) == ("reviews", "status", "board", None)
            assert len(app.screen_stack) == 1  # n opened no session box
            assert not app.check_action("status", ()) and app.check_action("open", ())

    asyncio.run(scenario())


def test_tui_review_view_without_query_says_which_key(monkeypatch):
    app = review_app(monkeypatch, query="")

    async def scenario():
        async with app.run_test(size=(200, 50)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "reviews" not in str(app.query_one("#status").render())
            await pilot.press("R")
            await pilot.pause()
            rows = [str(label.render()) for label in app.query(".col ListView Label")]
            assert any("review_query" in r for r in rows)
            assert not app.query("#col-review-needs")

    asyncio.run(scenario())


def test_tui_search_filters_review_cards(monkeypatch):
    app = review_app(monkeypatch)

    async def scenario():
        async with app.run_test(size=(200, 50)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.press("R", "slash", *"bob")
            await pilot.pause()
            assert list(app.query_one("#col-review-needs").children) == []
            assert [app.item_key(it) for it in app.query_one("#col-review-approved").children] == ["pr:acme/web#88"]

    asyncio.run(scenario())


def test_tui_board_and_review_view_keep_their_own_search(monkeypatch):
    app = review_app(monkeypatch)

    async def scenario():
        async with app.run_test(size=(200, 50)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            box = app.query_one("#filter")

            def review_keys():
                return [app.item_key(it) for col in ("needs", "approved") for it in app.query_one(f"#col-review-{col}").children]

            await pilot.press("slash", *"zzz", "enter")
            await pilot.pause()
            app.query(".col ListView").first().focus()  # nothing matched, so enter left the focus in the box
            await pilot.press("R")
            await pilot.pause()
            assert (app.mode, app.filter, box.value, box.display) == ("reviews", "", "", False)
            assert len(review_keys()) > 1

            await pilot.press("slash", *"bob", "enter", "R")
            await pilot.pause()
            assert (app.mode, app.filter, box.value, box.display) == ("board", "zzz", "zzz", True)
            assert not app.query(".col CardItem")

            await pilot.press("R")
            await pilot.pause()
            assert (app.mode, app.filter, box.value, box.display) == ("reviews", "bob", "bob", True)
            assert review_keys() == ["pr:acme/web#88"]

            await pilot.press("slash", "escape", "R")
            await pilot.pause()
            assert (app.mode, app.filter, box.display) == ("board", "zzz", True)  # esc cleared only the review search

    asyncio.run(scenario())


def test_tui_review_card_selects_and_shows_body(monkeypatch):
    from tavla import tui

    app = review_app(monkeypatch)

    async def scenario():
        async with app.run_test(size=(200, 50)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.press("R", "down")
            await pilot.pause()
            assert app.current_key() == "pr:acme/infra#412"
            assert "#412" in str(app.query_one("#detail-link").render())
            assert app.query_one("#detail-body", tui.Markdown).source == "Adds a **retry** to the worker."
            card = app.query_one(tui.ReviewItem)
            text = " ".join(str(label.render()) for label in card.query(tui.Label))
            assert "alice · " in text and "✓ CI" in text

    asyncio.run(scenario())


def test_tui_v_shows_reviews_as_a_list_and_each_view_keeps_its_own_layout(monkeypatch):
    from tavla import tui

    app = review_app(monkeypatch)

    async def scenario():
        async with app.run_test(size=(200, 50)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.press("R", "v")
            await pilot.pause()
            assert (app.review_view, app.view) == ("list", "board")
            lv = app.query_one("#col-list")
            assert [(r.group["title"], r.group["count"]) for r in lv.query(tui.GroupRow)] == [("Needs review", 1), ("Approved", 1)]
            assert [app.item_key(it) for it in lv.query(tui.PrRow)] == ["pr:acme/infra#412", "pr:acme/web#88"]
            row = " ".join(str(label.render()) for label in lv.query_one(tui.PrRow).query(tui.Label))
            assert "alice" in row and "✓ CI" in row
            assert app.item_key(lv.highlighted_child) == "pr:acme/infra#412"  # the cursor starts past the heading
            await pilot.press("down", "up")
            await pilot.pause()
            assert app.current_key() == "pr:acme/infra#412"
            assert app.query_one("#detail-body", tui.Markdown).source == "Adds a **retry** to the worker."
            await pilot.press("R")  # the board keeps its columns
            await pilot.pause()
            assert app.query("#col-todo") and not app.query("#col-list")
            await pilot.press("R")  # and the review view comes back as a list
            await pilot.pause()
            assert app.query("#col-list")
            await pilot.press("v")
            await pilot.pause()
            assert app.review_view == "board" and app.query("#col-review-needs") and not app.query("#col-list")

    asyncio.run(scenario())


def test_tui_v_and_R_keep_working_on_an_empty_review_list(monkeypatch):
    monkeypatch.setattr(core, "load_reviews", lambda force, errors, offline=False: ([], True))
    app = review_app(monkeypatch)

    async def scenario():
        async with app.run_test(size=(200, 50)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.press("R", "v")
            await pilot.pause()
            assert app.review_view == "list" and app.query("#col-list")
            assert app.focused is app.query_one("#col-list")  # not the review column the rebuild removed
            await pilot.press("v")
            await pilot.pause()
            assert app.review_view == "board" and app.query("#col-review-needs")
            await pilot.press("v", "R")
            await pilot.pause()
            assert app.mode == "board" and app.query("#col-todo")
            await pilot.press("g")  # the other rebuild of the columns
            await pilot.pause()
            assert app.focused is not None and app.focused.is_attached

    asyncio.run(asyncio.wait_for(scenario(), 30))


def test_tui_review_session_box_is_centered(monkeypatch):
    from tavla import tui

    app = review_app(monkeypatch)

    async def scenario():
        async with app.run_test(size=(200, 50)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.press("R", "down", "n")
            await pilot.pause()
            assert isinstance(app.screen, tui.AskReview)
            box = app.screen.query_one("#ask").region
            assert abs(box.x - (200 - box.right)) <= 1 and abs(box.y - (50 - box.bottom)) <= 1

    asyncio.run(scenario())


def test_review_prompt_skill_line_and_custom():
    url = "https://github.com/acme/infra/pull/412"
    assert core.review_prompt(url) == f"/code-review {url}"
    assert core.review_prompt(url, "look at the migration") == f"look at the migration\n\n{url}"
    assert core.review_prompt(url, f"check {url} please") == f"check {url} please"


def test_new_review_session_starts_and_links_as_review(monkeypatch):
    calls = []
    monkeypatch.setattr(core, "run", lambda argv, timeout=60, cwd=None: calls.append(argv) or fake_run(argv))
    pr = {"key": "acme/infra#412", "url": "https://github.com/acme/infra/pull/412", "title": "Add a retry"}
    assert core.new_review_session(pr) == "dddd4444"
    argv = calls[-1]
    assert argv[:4] == ["claude", "--bg", "--name", "review infra#412 Add a retry"] and argv[4] == "/code-review https://github.com/acme/infra/pull/412"
    assert core.load_links() == {"dddd4444": ["review:acme/infra#412"]}
    assert core.new_review_session(pr, "look at the migration") == "dddd4444"
    assert calls[-1] == ["claude", "--bg", "look at the migration\n\nhttps://github.com/acme/infra/pull/412"]  # Claude Code names it


def test_tui_n_on_review_card_runs_skill_by_default(monkeypatch):
    from tavla import tui

    calls = []
    monkeypatch.setattr(core, "run", lambda argv, timeout=60, cwd=None: calls.append(argv) or fake_run(argv))
    app = review_app(monkeypatch)

    async def scenario():
        async with app.run_test(size=(200, 50)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.press("R", "down")
            await pilot.pause()
            assert app.current_key() == "pr:acme/infra#412"
            await pilot.press("n")
            await pilot.pause()
            assert isinstance(app.screen, tui.AskReview)
            assert app.screen.query_one("#attach-now", tui.Checkbox).value is False
            assert app.screen.query_one("#prompt").disabled
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            assert not isinstance(app.screen, tui.AskReview)
            started = [c for c in calls if c[:2] == ["claude", "--bg"]]
            assert [c[-1] for c in started] == ["/code-review https://github.com/acme/infra/pull/412"]
            assert core.load_links()["dddd4444"] == ["review:acme/infra#412"]

    asyncio.run(scenario())


def test_tui_n_on_review_card_custom_prompt(monkeypatch):
    from tavla import tui

    calls = []
    monkeypatch.setattr(core, "run", lambda argv, timeout=60, cwd=None: calls.append(argv) or fake_run(argv))
    app = review_app(monkeypatch)

    async def scenario():
        async with app.run_test(size=(200, 50)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.press("R", "down", "n")
            await pilot.pause()
            assert isinstance(app.screen, tui.AskReview)
            app.screen.query_one("#review-custom", tui.RadioButton).value = True
            await pilot.pause()
            await pilot.press("enter")  # custom with no text keeps the box open
            await pilot.pause()
            assert isinstance(app.screen, tui.AskReview) and not any(c[:2] == ["claude", "--bg"] for c in calls)
            app.screen.query_one("#prompt").focus()
            await pilot.press(*"look at the migration")
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            assert [c for c in calls if c[:2] == ["claude", "--bg"]] == [["claude", "--bg", "look at the migration\n\nhttps://github.com/acme/infra/pull/412"]]
            assert core.load_links()["dddd4444"] == ["review:acme/infra#412"]

    asyncio.run(scenario())


def test_load_config_reads_agent_keys():
    core.CONFIG.mkdir(parents=True, exist_ok=True)
    (core.CONFIG / "config.toml").write_text('review_agent = "tavla:pr-reviewer"\ncoordinator_agent = " tavla:issue-coordinator "\n')
    core.load_config()
    assert (core.REVIEW_AGENT, core.COORDINATOR_AGENT) == ("tavla:pr-reviewer", "tavla:issue-coordinator")


def test_new_review_session_runs_the_review_agent_when_set(monkeypatch):
    calls = []
    monkeypatch.setattr(core, "run", lambda argv, timeout=60, cwd=None: calls.append(argv) or fake_run(argv))
    monkeypatch.setattr(core, "REVIEW_AGENT", "tavla:pr-reviewer")
    pr = {"key": "acme/infra#412", "url": "https://github.com/acme/infra/pull/412", "title": "Add a retry"}
    assert core.new_review_session(pr) == "dddd4444"
    assert calls[-1] == ["claude", "--bg", "--agent", "tavla:pr-reviewer", "--name", "review infra#412 Add a retry", "https://github.com/acme/infra/pull/412"]
    assert core.load_links() == {"dddd4444": ["review:acme/infra#412"]}
    core.new_review_session(pr, "look at the migration")  # a custom prompt stays a plain session
    assert calls[-1] == ["claude", "--bg", "look at the migration\n\nhttps://github.com/acme/infra/pull/412"]


def test_new_session_as_coordinator_runs_the_coordinator_agent(monkeypatch):
    calls = []
    monkeypatch.setattr(core, "run", lambda argv, timeout=60, cwd=None: calls.append(argv) or fake_run(argv))
    with pytest.raises(ValueError, match="coordinator_agent"):
        core.new_session("acme/infra#9", "", "Assigned but untouched", coordinator=True)
    monkeypatch.setattr(core, "COORDINATOR_AGENT", "tavla:issue-coordinator")
    assert core.main(["new", "acme/infra#9", "--coordinator"]) == 0
    assert calls[-1] == ["claude", "--bg", "--agent", "tavla:issue-coordinator", "--name", "coordinator infra#9", "https://github.com/acme/infra/issues/9"]
    core.new_session("acme/infra#9", "start with the tests", "Assigned but untouched", coordinator=True)
    assert calls[-1][4:] == ["--name", "coordinator infra#9 Assigned but untouched", "https://github.com/acme/infra/issues/9\n\nstart with the tests"]
    assert core.load_links() == {"dddd4444": ["acme/infra#9"]}
    core.new_session("acme/infra#9", "", "Assigned but untouched")  # without the flag nothing changes
    assert "--agent" not in calls[-1]


def bash(command, agent_type="", session_id="s-1", agent_id=None):
    return {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command}, "session_id": session_id, "agent_type": agent_type, "agent_id": agent_id}


def denied(event):
    answer = core.gate(event)
    return bool(answer) and answer["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_gate_keeps_a_review_session_from_writing_to_github():
    for command in (
        "gh pr review 412 --approve",
        "gh pr review --help",
        "cd repo && gh pr merge 412 --squash",
        "gh pr comment 412 --body-file r.md",
        "gh issue comment 9 --body hi",
        "git push origin HEAD",
        "git -C /w/repo push",
        "gh api repos/acme/infra/pulls/412/reviews -f event=APPROVE",
        "gh api -X POST repos/acme/infra/issues/9/comments --input c.json",
        "gh api graphql -f query='mutation { addPullRequestReview(input: {}) { clientMutationId } }'",
    ):
        assert denied(bash(command, "tavla:pr-reviewer")), command
    for command in (
        "gh pr view 412 --comments",
        "gh pr diff 412",
        "gh pr checks 412",
        "git log --grep push",
        "git fetch origin && git diff origin/main...HEAD",
        "gh api repos/acme/infra/pulls/412/files",
        "gh api -X GET search/issues -f q=repo:acme/infra",
        "gh api graphql -f query='{ viewer { login } }'",
    ):
        assert core.gate(bash(command, "tavla:pr-reviewer")) is None, command


def test_gate_holds_every_agent_in_a_gated_session_to_its_role():
    assert core.gate({"hook_event_name": "SessionStart", "session_id": "s-1", "agent_type": "tavla:pr-reviewer"}) is None
    assert (core.CONFIG / "roles" / "s-1").read_text() == "review\n"
    assert denied(bash("gh pr review 412 --approve", "general-purpose", agent_id="a1"))  # a subagent reports its own type
    assert core.gate(bash("gh pr review 412 --approve", "general-purpose", session_id="s-2", agent_id="a1")) is None  # another session
    assert core.gate(bash("gh pr review 412 --approve", "", session_id="s-3")) is None  # a plain session
    assert not (core.CONFIG / "roles" / "s-3").exists()


def ask(question, answer, session_id="s-1", response=True):
    event = {"hook_event_name": "PostToolUse", "tool_name": "AskUserQuestion", "session_id": session_id, "agent_type": "", "tool_input": {"questions": [{"question": question}]}}
    if response:
        event["tool_response"] = {"questions": [{"question": question}], "answers": {question: answer}}
    else:
        event["tool_input"]["answers"] = {question: answer}
    return core.gate(event)


@pytest.fixture
def origins(monkeypatch):
    """The GitHub remote of each made-up checkout, as `git remote get-url` answers it."""
    remotes = {"/w/infra": "git@github.com:acme/infra.git", "/w/web": "https://github.com/acme/web"}

    def fake(argv, timeout=60, cwd=None):
        if argv[:2] == ["git", "-C"] and argv[3:5] == ["remote", "get-url"] and argv[2] in remotes:
            return remotes[argv[2]] + "\n"
        raise RuntimeError(f"not a git repository: {argv[2]}")

    monkeypatch.setattr(core, "run", fake)


def test_gate_lets_a_coordinator_session_push_and_open_prs_but_not_merge(origins):
    core.gate({"hook_event_name": "SessionStart", "session_id": "s-1", "agent_type": "tavla:issue-coordinator"})
    ask("Approve the plan? Repos: acme/infra", "Approve plan")
    for command in ("git push -u origin fix-retry", "gh pr create --draft --title x --body y", "gh issue comment 9 --body done"):
        assert core.gate({**bash(command, "tavla:issue-worker", agent_id="a1"), "cwd": "/w/infra"}) is None, command
    for command in ("gh pr merge 412 --squash", "gh pr ready 412", "gh pr review 412 --approve", "gh api -X PUT repos/acme/infra/pulls/412/merge"):
        assert denied(bash(command, "tavla:issue-worker", agent_id="a1")), command
    # Its review of its own diff runs as the review agent, which is held to both roles.
    assert denied(bash("git push", "tavla:pr-review-lens", agent_id="a2"))


def test_gate_keeps_a_coordinator_from_writing_to_github_before_the_user_approves(origins):
    core.gate({"hook_event_name": "SessionStart", "session_id": "s-1", "agent_type": "tavla:issue-coordinator"})
    writes = ("git push -u origin fix-retry", "cd /w/infra && gh pr create --draft --title x", "gh issue comment 9 --repo acme/infra --body hi")
    for command in writes:
        assert denied({**bash(command, "tavla:issue-worker", agent_id="a1"), "cwd": "/w/infra"}), command
    # Reading, committing and local tavla calls need no approval.
    for command in ("gh pr view 412", "git commit -m wip", "git log --grep push", "tavla status --self 'plan: waiting'"):
        assert core.gate({**bash(command, "tavla:issue-coordinator"), "cwd": "/w/infra"}) is None, command
    # A question the user did not answer with Approve, or that names no repository, approves nothing.
    ask("Approve the plan? Repos: acme/infra", "Change step 2")
    ask("Approve the plan?", "Approve")
    assert not (core.CONFIG / "approvals" / "s-1.json").exists()
    # Answers the agent wrote into its own tool input are not the user's.
    ask("Approve the plan? Repos: acme/infra", "Approve", response=False)
    assert not (core.CONFIG / "approvals" / "s-1.json").exists()
    ask("Implementation plan, 2 steps.\nRepos: acme/infra, acme/Web\nApprove?", "Approve (Recommended)")
    assert json.loads((core.CONFIG / "approvals" / "s-1.json").read_text()) == {"repos": ["acme/infra", "acme/web"]}
    for command in writes:
        assert core.gate({**bash(command, "tavla:issue-worker", agent_id="a1"), "cwd": "/w/infra"}) is None, command


HEREDOC_BODY = "gh issue close 5 -R acme/infra\ngh api graphql -f query='mutation { closeIssue(input: {}) { clientMutationId } }'\n"


def test_gate_allows_a_heredoc_that_only_writes_a_file(origins):
    core.gate({"hook_event_name": "SessionStart", "session_id": "s-1", "agent_type": "tavla:issue-coordinator"})
    core.gate({"hook_event_name": "SessionStart", "session_id": "s-2", "agent_type": "tavla:pr-reviewer"})
    for opening, closing in (
        ("cat > /tmp/x.sh <<'EOF'", "EOF"),
        ("cat >> /tmp/x.sh <<EOF", "EOF"),
        ('cat <<"EOF" > /tmp/x.sh', "EOF"),
        ("cat <<EOF >> /tmp/x.sh", "EOF"),
        ("tee /tmp/x.sh <<'EOF'", "EOF"),
        ("tee -a /tmp/x.sh <<EOF >/dev/null", "EOF"),
        ("cat > /tmp/x.sh <<-EOF", "\tEOF"),
    ):
        command = f"{opening}\n{HEREDOC_BODY}{closing}\nbash -n /tmp/x.sh"
        for session in ("s-1", "s-2"):
            assert core.gate({**bash(command, session_id=session), "cwd": "/w/infra"}) is None, (session, command)


def test_gate_still_matches_a_heredoc_fed_to_a_program_or_a_write_after_it(origins):
    core.gate({"hook_event_name": "SessionStart", "session_id": "s-1", "agent_type": "tavla:issue-coordinator"})
    core.gate({"hook_event_name": "SessionStart", "session_id": "s-2", "agent_type": "tavla:pr-reviewer"})
    for command in (
        f"bash <<'EOF'\n{HEREDOC_BODY}EOF",
        f"sh <<EOF\n{HEREDOC_BODY}EOF",
        f"cat <<'EOF' | sh\n{HEREDOC_BODY}EOF",
        f"tee /tmp/x.sh <<EOF | bash\n{HEREDOC_BODY}EOF",
        f"cat <<EOF\n{HEREDOC_BODY}EOF",
        "cat > /tmp/x.md <<'EOF'\nnotes\nEOF\ngh issue close 5 -R acme/infra",
        f"cat > /tmp/x.md <<EOF\n{HEREDOC_BODY}  EOF2\nEOF\ngh issue close 5 -R acme/infra",
    ):
        for session in ("s-1", "s-2"):
            assert denied({**bash(command, session_id=session), "cwd": "/w/infra"}), (session, command)
    # The mutation only a review session is held from: in a body fed to gh it is still matched.
    assert denied(bash('gh api graphql --input - <<\'EOF\'\n{"query": "mutation { closeIssue(input: {}) { clientMutationId } }"}\nEOF', session_id="s-2"))


def test_gate_matches_a_command_substitution_in_an_unquoted_heredoc_written_to_a_file(origins):
    core.gate({"hook_event_name": "SessionStart", "session_id": "s-1", "agent_type": "tavla:issue-coordinator"})
    core.gate({"hook_event_name": "SessionStart", "session_id": "s-2", "agent_type": "tavla:pr-reviewer"})
    for body in ("result: $(gh pr merge 1)\n", "result: `gh pr merge 1`\n"):
        for session in ("s-1", "s-2"):
            for opening in ("cat > /tmp/x.md <<EOF", "tee /tmp/x.md <<EOF"):
                assert denied({**bash(f"{opening}\n{body}EOF", session_id=session), "cwd": "/w/infra"}), (session, opening, body)
            # A quoted delimiter keeps bash from expanding the body, so it stays text.
            for opening in ("cat > /tmp/x.md <<'EOF'", 'cat > /tmp/x.md <<"EOF"'):
                assert core.gate({**bash(f"{opening}\n{body}EOF", session_id=session), "cwd": "/w/infra"}) is None, (session, opening, body)


def test_gate_holds_a_coordinator_to_the_repositories_approved(origins):
    core.gate({"hook_event_name": "SessionStart", "session_id": "s-1", "agent_type": "tavla:issue-coordinator"})
    ask("Repos: acme/infra — approve?", "Approve")
    for command, cwd in (
        ("git -C /w/web push", "/w/infra"),
        ("git push", "/w/web"),
        ("cd /w/web && git push origin HEAD", "/w/infra"),
        ("git push git@github.com:acme/other.git HEAD", "/w/infra"),
        ("gh pr create -R acme/other --draft", "/w/infra"),
        ("gh api -X POST repos/acme/other/issues/9/comments -f body=hi", "/w/infra"),
        ("git push && cd /w/web && git push", "/w/infra"),
        ("git push", "/not/a/checkout"),
    ):
        assert denied({**bash(command, "tavla:issue-worker", agent_id="a1"), "cwd": cwd}), command
    for command, cwd in (
        ("git -C /w/infra push -u origin fix", "/w/web"),
        ("gh api repos/acme/infra/issues/9/comments -f body=hi", "/w/web"),
        ("gh api graphql -f query='mutation { addSubIssue(input: {}) { clientMutationId } }'", "/w/web"),
    ):
        assert core.gate({**bash(command, "tavla:issue-worker", agent_id="a1"), "cwd": cwd}) is None, command
    # Another session's approvals don't count, nor does a plain session's answer.
    core.gate({"hook_event_name": "SessionStart", "session_id": "s-2", "agent_type": "tavla:issue-coordinator"})
    assert denied({**bash("git push", "tavla:issue-coordinator", session_id="s-2"), "cwd": "/w/infra"})
    ask("Repos: acme/infra — approve?", "Approve", session_id="s-3")
    assert not (core.CONFIG / "approvals" / "s-3.json").exists()


def test_gate_counts_the_agents_named_in_the_config_file(monkeypatch):
    monkeypatch.setattr(core, "REVIEW_AGENT", "mine:careful-reviewer")
    assert denied(bash("gh pr review 412 --approve", "mine:careful-reviewer"))
    assert core.gate(bash("gh pr review 412 --approve", "mine:other", session_id="s-2")) is None


def test_gate_command_answers_the_hook_on_stdout(monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(bash("gh pr merge 412", "tavla:pr-reviewer"))))
    assert core.main(["gate"]) == 0
    assert json.loads(capsys.readouterr().out)["hookSpecificOutput"]["permissionDecision"] == "deny"
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(bash("gh pr view 412", "tavla:pr-reviewer"))))
    assert core.main(["gate"]) == 0 and capsys.readouterr().out == ""


def test_tui_new_session_offers_the_coordinator_when_configured(monkeypatch):
    from tavla import tui

    started = []
    monkeypatch.setattr(core, "new_session", lambda target, prompt="", title="", coordinator=False: started.append((target, coordinator)) or "dddd4444")
    monkeypatch.setattr(core, "start_progress", lambda card: True)

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            col = app.query_one("#col-todo")
            col.focus()
            col.index = next(i for i, it in enumerate(col.children) if it.card["key"] == "acme/infra#11")
            await pilot.pause()
            await pilot.press("n")
            await pilot.pause()
            assert not app.screen.query("#as-coordinator")  # no coordinator_agent: the box is as before
            await pilot.press("escape")
            monkeypatch.setattr(core, "COORDINATOR_AGENT", "tavla:issue-coordinator")
            await pilot.press("n")
            await pilot.pause()
            box = app.screen.query_one("#as-coordinator", tui.Checkbox)
            assert box.value is False
            box.value = True
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            assert started == [("https://github.com/acme/infra/issues/11", True)]

    asyncio.run(scenario())


def test_coordinator_session_leads_its_card_and_carries_its_status(monkeypatch, capsys):
    older = dict(JOBS["aaaa1111"], sessionId="coord-full-id", name="coordinator infra#7", updatedAt="2020-01-01T00:00:00Z")
    (core.JOBS / "ffff6666").mkdir()
    (core.JOBS / "ffff6666" / "state.json").write_text(json.dumps(older))
    core.gate({"hook_event_name": "SessionStart", "session_id": "coord-full-id", "agent_type": "tavla:issue-coordinator"})
    monkeypatch.setenv("CLAUDE_JOB_DIR", str(core.JOBS / "ffff6666"))
    assert core.main(["status", "--self", "plan:", "waiting  for approval"]) == 0
    card = next(c for c in core.build_board()["cards"] if any(s["id"] == "ffff6666" for s in c["sessions"]))
    assert len(card["sessions"]) > 1  # the oldest session, yet first
    first = card["sessions"][0]
    assert (first["id"], first["role"], first["status"]) == ("ffff6666", "coordinator", "plan: waiting for approval")
    assert all(s["role"] == "" and s["status"] == "" for s in card["sessions"][1:])
    capsys.readouterr()
    core.main(["dump"])
    out = capsys.readouterr().out
    assert "[coordinator]" in out and "      plan: waiting for approval" in out
    assert core.main(["status", "--self"]) == 0 and core.load_statuses()["ffff6666"]["text"] == ""
    assert core.main(["status", "nope"]) == 1


def test_tui_coordinator_row_is_marked_and_shows_its_status():
    from tavla import tui

    plain = {"kind": "idle", "state": "done", "name": "fix it", "updatedAt": 0, "id": "aaaa1111", "result": "", "detail": "", "role": "", "status": "ignored"}
    row = tui.SessDetailRow({**plain, "role": "coordinator", "status": "plan: waiting for approval"})
    assert row.has_class("is-coordinator", "has-status")
    assert tui.SessDetailRow({**plain, "role": "coordinator", "status": ""}).has_class("is-coordinator") and not tui.SessDetailRow({**plain, "role": "coordinator", "status": ""}).has_class(
        "has-status"
    )
    assert not tui.SessDetailRow(plain).has_class("is-coordinator") and not tui.SessDetailRow(plain).has_class("has-status")
    assert not tui.SessDetailRow({**plain, "role": "coordinator", "isPast": True}).has_class("is-coordinator")


def test_tui_sessions_panel_lists_the_coordinator_first_on_two_lines():
    from tavla import tui

    (core.JOBS / "ffff6666").mkdir()
    (core.JOBS / "ffff6666" / "state.json").write_text(json.dumps(dict(JOBS["aaaa1111"], sessionId="coord-full-id", name="coordinator infra#7", updatedAt="2020-01-01T00:00:00Z")))
    core.gate({"hook_event_name": "SessionStart", "session_id": "coord-full-id", "agent_type": "tavla:issue-coordinator"})
    core.set_session_status("ffff6666", "plan: waiting for approval")

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            for col in app.query(tui.CardList):
                hit = [i for i, it in enumerate(col.children) if getattr(it, "card", {}).get("key") == "acme/infra#7"]
                if hit and col.id != "sessions":
                    col.focus()
                    col.index = hit[0]
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            rows = [r for r in app.query_one("#sessions").children if isinstance(r, tui.SessDetailRow)]
            assert rows[0].sess["id"] == "ffff6666" and rows[0].size.height == 2 and rows[1].size.height == 1
            assert str(rows[0].query_one(".s-status", tui.Label).content) == "plan: waiting for approval"
            assert str(rows[0].query_one(".s-name", tui.Label).content).startswith("◆ ")

    asyncio.run(scenario())


def test_load_config_reads_dispatch_keys():
    core.CONFIG.mkdir(parents=True, exist_ok=True)
    cfg = core.CONFIG / "config.toml"
    cfg.write_text('review_query = "review-requested:@me"\ncoordinator_agent = "tavla:issue-coordinator"\nauto_review = true\nauto_coordinate = true\ndispatch_max = 2\n')
    core.load_config()
    assert (core.AUTO_REVIEW, core.AUTO_COORDINATE, core.DISPATCH_MAX) == (True, True, 2)
    for text, word in (("auto_review = true\n", "review_query"), ("auto_coordinate = true\n", "coordinator_agent"), ('auto_review = "yes"\n', "true or false"), ("dispatch_max = 0\n", "dispatch_max")):
        cfg.write_text(text)
        core.REVIEW_QUERY = core.COORDINATOR_AGENT = ""  # a key left out keeps the value loaded before
        with pytest.raises(ValueError, match=word):
            core.load_config()


def dispatch_board(issues=(), reviews=(), with_session=()):
    """A board and its caches as GitHub just answered them: assigned issues and PRs needing review, by number."""
    core.CONFIG.mkdir(parents=True, exist_ok=True)
    items = [{"repository": {"nameWithOwner": "acme/infra"}, "number": n} for n in issues]
    (core.CONFIG / "assigned-cache.json").write_text(json.dumps({"at": time.time(), "items": items}))
    (core.CONFIG / "reviews-cache.json").write_text(json.dumps({"at": time.time(), "items": []}))
    sessions = lambda n: [{"id": "old"}] if n in with_session else []
    cards = [{"key": f"acme/infra#{n}", "url": f"https://github.com/acme/infra/issues/{n}", "title": f"Issue {n}", "isOpen": True, "sessions": sessions(n), "pastSessions": []} for n in issues]
    needs = [{"key": f"acme/infra#{n}", "url": f"https://github.com/acme/infra/pull/{n}", "title": f"PR {n}", "inSearch": True, "sessions": sessions(n), "pastSessions": []} for n in reviews]
    return {"cards": cards, "reviews": {"needs": needs, "approved": []}, "isOffline": False}


def test_dispatch_starts_sessions_only_on_arrivals(monkeypatch):
    calls = []
    monkeypatch.setattr(core, "run", lambda argv, timeout=60, cwd=None: calls.append(argv) or fake_run(argv))
    monkeypatch.setattr(core, "AUTO_REVIEW", True)
    monkeypatch.setattr(core, "AUTO_COORDINATE", True)
    monkeypatch.setattr(core, "REVIEW_AGENT", "tavla:pr-reviewer")
    monkeypatch.setattr(core, "COORDINATOR_AGENT", "tavla:issue-coordinator")
    assert core.dispatch(dispatch_board(issues=[1, 2], reviews=[50])) == [] and calls == []  # the first run only records what is there
    assert core.dispatch(dispatch_board(issues=[1, 2], reviews=[50])) == [] and calls == []
    assert core.dispatch(dispatch_board(issues=[1, 2, 3], reviews=[50, 51]), dry_run=True) == [
        {"kind": "review", "key": "acme/infra#51", "title": "PR 51"},
        {"kind": "coordinator", "key": "acme/infra#3", "title": "Issue 3"},
    ]
    assert calls == []
    started = core.dispatch(dispatch_board(issues=[1, 2, 3], reviews=[50, 51]))
    assert [(e["kind"], e["key"], e["id"]) for e in started] == [("review", "acme/infra#51", "dddd4444"), ("coordinator", "acme/infra#3", "dddd4444")]
    assert [c[:4] for c in calls] == [["claude", "--bg", "--agent", "tavla:pr-reviewer"], ["claude", "--bg", "--agent", "tavla:issue-coordinator"]]
    assert calls[0][-1] == "https://github.com/acme/infra/pull/51" and calls[1][-1] == "https://github.com/acme/infra/issues/3"
    assert "Started dddd4444: coordinator session on acme/infra#3 (Issue 3)" in core.dispatch_text(started)
    assert core.dispatch(dispatch_board(issues=[1, 2, 3], reviews=[50, 51])) == [] and len(calls) == 2  # never twice


def test_dispatch_leaves_arrivals_with_a_session_and_caps_a_run(monkeypatch):
    calls = []
    monkeypatch.setattr(core, "run", lambda argv, timeout=60, cwd=None: calls.append(argv) or fake_run(argv))
    monkeypatch.setattr(core, "AUTO_COORDINATE", True)
    monkeypatch.setattr(core, "COORDINATOR_AGENT", "tavla:issue-coordinator")
    monkeypatch.setattr(core, "DISPATCH_MAX", 2)
    core.dispatch(dispatch_board())
    board = lambda: dispatch_board(issues=[1, 2, 3, 4], reviews=[50], with_session=[1])
    assert [e["key"] for e in core.dispatch(board())] == ["acme/infra#2", "acme/infra#3"]  # #1 has a session; reviews are off
    assert [e["key"] for e in core.dispatch(board())] == ["acme/infra#4"]  # the rest of the cap, on the next run
    assert core.dispatch(board()) == [] and len(calls) == 3


def test_dispatch_leaves_a_sub_issue_to_the_coordinator_of_its_parent(monkeypatch):
    calls = []
    monkeypatch.setattr(core, "run", lambda argv, timeout=60, cwd=None: calls.append(argv) or fake_run(argv))
    monkeypatch.setattr(core, "AUTO_COORDINATE", True)
    monkeypatch.setattr(core, "COORDINATOR_AGENT", "tavla:issue-coordinator")
    (core.CONFIG / "roles").mkdir(parents=True)
    (core.CONFIG / "roles" / "full-past").write_text("coordinator\n")
    parent = lambda n: {"key": f"acme/infra#{n}", "title": f"Issue {n}"}

    def board(issues, with_coordinator=None, past_coordinator=None):
        b = dispatch_board(issues=issues)
        for c in b["cards"]:
            c["parent"] = parent(1) if c["key"] in ("acme/infra#2", "acme/infra#3") else parent(10) if c["key"] == "acme/infra#11" else None
            if c["key"] == with_coordinator:
                c["sessions"] = [{"id": "live", "role": "coordinator"}]
            if c["key"] == past_coordinator:
                c["pastSessions"] = [{"id": "past", "sessionId": "full-past"}]
        return b

    core.dispatch(board([1]))
    assert core.dispatch(board([1, 2], with_coordinator="acme/infra#1")) == []  # #1 has a live coordinator, so #2 is its to break down
    assert core.dispatch(board([1, 2])) == []  # and #2 stays left to it after that session is gone
    assert [e["key"] for e in core.dispatch(board([1, 2, 10, 11]))] == ["acme/infra#10"]  # #11 arrived with its parent, which comes first
    assert core.dispatch(board([1, 2, 3, 10, 11], past_coordinator="acme/infra#1")) == [] and len(calls) == 1  # a deleted coordinator counts too


def test_dispatch_starts_a_coordinator_on_a_sub_issue_whose_parent_has_none(monkeypatch):
    monkeypatch.setattr(core, "AUTO_COORDINATE", True)
    monkeypatch.setattr(core, "COORDINATOR_AGENT", "tavla:issue-coordinator")
    core.dispatch(dispatch_board(issues=[1]))
    b = dispatch_board(issues=[1, 2])
    b["cards"][0]["sessions"] = [{"id": "plain", "role": ""}]
    b["cards"][1]["parent"] = {"key": "acme/infra#1", "title": "Issue 1"}
    assert [e["key"] for e in core.dispatch(b, dry_run=True)] == ["acme/infra#2"]


def test_dispatch_skips_stale_lists_and_forgets_a_kind_that_is_switched_off(monkeypatch):
    calls = []
    monkeypatch.setattr(core, "run", lambda argv, timeout=60, cwd=None: calls.append(argv) or fake_run(argv))
    monkeypatch.setattr(core, "AUTO_COORDINATE", True)
    monkeypatch.setattr(core, "COORDINATOR_AGENT", "tavla:issue-coordinator")
    core.dispatch(dispatch_board(issues=[1]))
    stale = dispatch_board(issues=[1, 2])
    (core.CONFIG / "assigned-cache.json").write_text(json.dumps({"at": time.time() - 86_400, "items": [{"repository": {"nameWithOwner": "acme/infra"}, "number": n} for n in (1, 2)]}))
    assert core.dispatch(stale) == []  # GitHub has not answered lately
    assert core.dispatch({**dispatch_board(issues=[1, 2]), "isOffline": True}) == []
    monkeypatch.setattr(core, "AUTO_COORDINATE", False)
    assert core.dispatch(dispatch_board(issues=[1, 2])) == [] and core.load_dispatch_state()["issues"] is None
    monkeypatch.setattr(core, "AUTO_COORDINATE", True)
    assert core.dispatch(dispatch_board(issues=[1, 2])) == [] and calls == []  # switched on again: #2 arrived while it was off
    assert [e["key"] for e in core.dispatch(dispatch_board(issues=[1, 2, 3]))] == ["acme/infra#3"]


def test_dispatch_reports_a_failed_start_once(monkeypatch):
    monkeypatch.setattr(core, "AUTO_COORDINATE", True)
    monkeypatch.setattr(core, "COORDINATOR_AGENT", "tavla:issue-coordinator")
    core.dispatch(dispatch_board())

    def boom(*args, **kwargs):
        raise RuntimeError("no such agent")

    monkeypatch.setattr(core, "new_session", boom)
    started = core.dispatch(dispatch_board(issues=[1]))
    assert started == [{"kind": "coordinator", "key": "acme/infra#1", "title": "Issue 1", "error": "no such agent"}]
    assert core.dispatch_text(started) == "Could not start a coordinator session on acme/infra#1 (Issue 1): no such agent"
    assert core.dispatch(dispatch_board(issues=[1])) == []


def test_dispatch_command_needs_a_kind_switched_on(capsys):
    assert core.main(["dispatch"]) == 1 and "auto_review or auto_coordinate" in capsys.readouterr().err


def test_tui_refresh_dispatches_and_says_what_started(monkeypatch):
    from tavla import tui

    monkeypatch.setattr(core, "AUTO_COORDINATE", True)
    boards, said = [], []
    monkeypatch.setattr(
        core, "dispatch", lambda board, dry_run=False: boards.append(board) or ([{"kind": "coordinator", "key": "acme/infra#3", "title": "Issue 3", "id": "dddd4444"}] if len(boards) == 1 else [])
    )
    monkeypatch.setattr(tui.BoardApp, "desktop_alert", lambda self, text: said.append(text))

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            # Not wait_for_complete: the refresh the start asks for replaces the load worker, which can still be finishing, and waiting on it raises WorkerCancelled.
            for _ in range(100):
                if len(boards) >= 2:
                    break
                await pilot.pause(0.05)
            assert said == ["Started dddd4444: coordinator session on acme/infra#3 (Issue 3)"]
            assert len(boards) >= 2  # the start is followed by a refresh, which finds nothing more

    asyncio.run(scenario())


def test_load_config_reads_review_cleanup_keys():
    core.CONFIG.mkdir(parents=True, exist_ok=True)
    cfg = core.CONFIG / "config.toml"
    cfg.write_text("")
    core.load_config()
    assert (core.REVIEW_CLEANUP, core.REVIEW_CLEANUP_HOURS) == (True, 24)
    cfg.write_text("review_cleanup = false\nreview_cleanup_hours = 1.5\n")
    core.load_config()
    assert (core.REVIEW_CLEANUP, core.REVIEW_CLEANUP_HOURS) == (False, 1.5)
    for text, word in (
        ('review_cleanup = "no"\n', "review_cleanup must be true or false"),
        ("review_cleanup_hours = 0\n", "review_cleanup_hours"),
        ("review_cleanup_hours = true\n", "review_cleanup_hours"),
    ):
        cfg.write_text(text)
        with pytest.raises(ValueError, match=word):
            core.load_config()


def started_review(monkeypatch, job_state="idle", **job):
    """auto_review on and a review session dispatch started on PR 51 (dddd4444, with its job file); returns the ids `claude rm` was run on."""
    removed = []

    def run(argv, timeout=60, cwd=None):
        if argv[:2] == ["claude", "rm"]:
            removed.append(argv[2])
            return f"removed {argv[2]}\n"
        return fake_run(argv, timeout, cwd)

    monkeypatch.setattr(core, "run", run)
    monkeypatch.setattr(core, "AUTO_REVIEW", True)
    monkeypatch.setattr(core, "REVIEW_QUERY", "review-requested:@me")
    core.dispatch(dispatch_board(reviews=[50]))
    assert [e["id"] for e in core.dispatch(dispatch_board(reviews=[50, 51]))] == ["dddd4444"]
    if job_state is not None:
        write_job("dddd4444", state=job_state, **job)
    return removed


def write_job(sid, **fields):
    """A job file as Claude Code writes one for a review session dispatch started on PR 51; fields override it."""
    (core.JOBS / sid).mkdir(exist_ok=True)
    st = {"name": "review infra#51 PR 51", "intent": "/code-review https://github.com/acme/infra/pull/51", "state": "idle", "updatedAt": NOW, **fields}
    (core.JOBS / sid / "state.json").write_text(json.dumps(st))


def later(monkeypatch, hours):
    """Move dispatch's clock forward; the list caches stay as fresh as dispatch_board wrote them."""
    t = core.now_ms() + hours * 3_600_000
    monkeypatch.setattr(core, "now_ms", lambda: t)


def every_five_minutes(monkeypatch, runs, board=lambda: dispatch_board(reviews=[50])):
    """Dispatch runs 5 minutes apart, as the app or a timer makes them; returns what they did. 288 runs make a day."""
    done = []
    for _ in range(runs):
        later(monkeypatch, 1 / 12)
        done += core.dispatch(board())
    return done


def recorded():
    return json.loads((core.CONFIG / "dispatch.json").read_text())["sessions"]


def test_dispatch_deletes_a_review_session_it_started_after_a_day_of_runs_with_its_pr_out_of_the_search(monkeypatch):
    removed = started_review(monkeypatch)
    rec = recorded()["dddd4444"]
    assert rec == {"key": "acme/infra#51", "url": "https://github.com/acme/infra/pull/51", "query": "review-requested:@me", "startedAt": rec["startedAt"], "leftAt": None}
    assert core.dispatch(dispatch_board(reviews=[50])) == [] and recorded()["dddd4444"]["leftAt"]  # gone: the wait starts
    assert every_five_minutes(monkeypatch, 287) == []
    done = every_five_minutes(monkeypatch, 1)
    assert done == [{"kind": "delete", "key": "acme/infra#51", "title": "", "id": "dddd4444"}] and removed == ["dddd4444"]
    assert core.dispatch_text(done) == "Deleted dddd4444: review session on acme/infra#51"
    assert recorded() == {} and "dddd4444" not in core.load_links()


def test_dispatch_deletes_while_holding_the_dispatch_lock_without_waiting_on_itself(monkeypatch):
    import threading

    started_review(monkeypatch)
    core.dispatch(dispatch_board(reviews=[50]))
    every_five_minutes(monkeypatch, 287)
    later(monkeypatch, 1 / 12)
    done = []
    worker = threading.Thread(target=lambda: done.extend(core.dispatch(dispatch_board(reviews=[50]))), daemon=True)
    worker.start()
    worker.join(10)
    assert not worker.is_alive() and [e["id"] for e in done] == ["dddd4444"]


def test_dispatch_does_not_delete_a_review_session_before_the_grace_period(monkeypatch):
    removed = started_review(monkeypatch)
    monkeypatch.setattr(core, "REVIEW_CLEANUP_HOURS", 2)
    core.dispatch(dispatch_board(reviews=[50]))
    assert every_five_minutes(monkeypatch, 23) == [] and removed == []
    assert [e["id"] for e in every_five_minutes(monkeypatch, 1)] == ["dddd4444"] and removed == ["dddd4444"]


def test_dispatch_restarts_the_wait_after_a_gap_between_runs(monkeypatch):
    removed = started_review(monkeypatch)
    core.dispatch(dispatch_board(reviews=[50]))
    later(monkeypatch, 24)  # asleep or closed: the PR may have come back and gone again unseen
    assert core.dispatch(dispatch_board(reviews=[50])) == [] and removed == []
    assert recorded()["dddd4444"]["leftAt"] == recorded()["dddd4444"]["checkedAt"] == core.now_ms()
    assert every_five_minutes(monkeypatch, 287) == []
    assert [e["id"] for e in every_five_minutes(monkeypatch, 1)] == ["dddd4444"]


def test_dispatch_never_deletes_a_review_session_started_by_hand(monkeypatch):
    removed = started_review(monkeypatch)
    core.link_review("cccc3333", "acme/infra#60")  # a job and a review link, but no record
    core.dispatch(dispatch_board(reviews=[50]))
    assert [e["id"] for e in every_five_minutes(monkeypatch, 300)] == ["dddd4444"]
    assert removed == ["dddd4444"] and "cccc3333" in core.load_links()


def test_dispatch_does_not_delete_a_recorded_session_whose_prompt_lacks_the_pr_url(monkeypatch):
    removed = started_review(monkeypatch, intent="/code-review https://github.com/acme/infra/pull/5")
    core.dispatch(dispatch_board(reviews=[50]))
    assert every_five_minutes(monkeypatch, 300) == [] and removed == [] and "dddd4444" in recorded()
    write_job("dddd4444", intent=None)
    assert every_five_minutes(monkeypatch, 1) == [] and removed == []


def test_dispatch_does_not_delete_a_recorded_session_whose_name_is_not_a_review(monkeypatch):
    removed = started_review(monkeypatch, name="fix flaky deploy")
    core.dispatch(dispatch_board(reviews=[50]))
    assert every_five_minutes(monkeypatch, 300) == [] and removed == []
    write_job("dddd4444", name=None)
    assert every_five_minutes(monkeypatch, 1) == [] and removed == []


def test_dispatch_keeps_and_never_deletes_a_record_written_without_the_pr_url(monkeypatch):
    removed = started_review(monkeypatch)
    state = json.loads((core.CONFIG / "dispatch.json").read_text())
    del state["sessions"]["dddd4444"]["url"]
    (core.CONFIG / "dispatch.json").write_text(json.dumps(state))
    core.dispatch(dispatch_board(reviews=[50]))
    assert every_five_minutes(monkeypatch, 300) == [] and removed == [] and "url" not in recorded()["dddd4444"]


def test_dispatch_never_deletes_a_coordinator_session(monkeypatch):
    removed = started_review(monkeypatch, job_state=None)
    monkeypatch.setattr(core, "AUTO_COORDINATE", True)
    monkeypatch.setattr(core, "COORDINATOR_AGENT", "tavla:issue-coordinator")
    core.dispatch(dispatch_board(reviews=[50]))  # the review's job never showed: its record is dropped
    assert [e["kind"] for e in core.dispatch(dispatch_board(issues=[3], reviews=[50]))] == ["coordinator"]
    write_job("dddd4444", name="coordinator infra#3 Issue 3", intent="https://github.com/acme/infra/issues/3")
    assert every_five_minutes(monkeypatch, 300, lambda: dispatch_board(issues=[3], reviews=[50])) == []
    assert removed == [] and recorded() == {}


def test_dispatch_deletes_nothing_from_a_dispatch_json_without_session_records(monkeypatch):
    removed = []
    monkeypatch.setattr(core, "run", lambda argv, timeout=60, cwd=None: removed.append(argv) if argv[:2] == ["claude", "rm"] else fake_run(argv))
    monkeypatch.setattr(core, "AUTO_REVIEW", True)
    monkeypatch.setattr(core, "REVIEW_QUERY", "review-requested:@me")
    core.CONFIG.mkdir(parents=True, exist_ok=True)
    (core.CONFIG / "dispatch.json").write_text(json.dumps({"issues": None, "reviews": ["acme/infra#50", "acme/infra#60"]}))
    core.link_review("cccc3333", "acme/infra#60")
    assert every_five_minutes(monkeypatch, 300) == [] and removed == [] and recorded() == {}
    (core.CONFIG / "dispatch.json").write_text(json.dumps({"reviews": [], "sessions": {"cccc3333": "acme/infra#60", "../x": {"key": "a", "query": ""}}}))
    assert core.load_dispatch_state()["sessions"] == {}


def test_dispatch_neither_stamps_nor_deletes_on_a_stale_or_offline_review_search(monkeypatch):
    removed = started_review(monkeypatch)
    stale = dispatch_board(reviews=[50])
    (core.CONFIG / "reviews-cache.json").write_text(json.dumps({"at": time.time() - 86_400, "items": []}))
    assert core.dispatch(stale) == [] and recorded()["dddd4444"]["leftAt"] is None
    assert core.dispatch({**dispatch_board(reviews=[50]), "isOffline": True}) == []
    assert recorded()["dddd4444"]["leftAt"] is None
    core.dispatch(dispatch_board(reviews=[50]))
    every_five_minutes(monkeypatch, 287)
    later(monkeypatch, 1)
    (core.CONFIG / "reviews-cache.json").write_text(json.dumps({"at": time.time() - 86_400, "items": []}))
    assert core.dispatch(stale) == [] and core.dispatch({**stale, "isOffline": True}) == [] and removed == []
    assert core.dispatch(dispatch_board(reviews=[50])) == [] and removed == []  # an hour unwatched: the wait starts again


def test_dispatch_counts_a_pr_that_moved_to_approved_as_still_in_the_search(monkeypatch):
    removed = started_review(monkeypatch)

    def board():
        b = dispatch_board(reviews=[50, 51])
        b["reviews"]["approved"] = [b["reviews"]["needs"].pop()]
        return b

    assert every_five_minutes(monkeypatch, 300, board) == [] and removed == [] and recorded()["dddd4444"]["leftAt"] is None


def test_dispatch_starts_the_wait_again_when_the_pr_returns_to_the_search(monkeypatch):
    removed = started_review(monkeypatch)
    core.dispatch(dispatch_board(reviews=[50]))
    every_five_minutes(monkeypatch, 240)
    every_five_minutes(monkeypatch, 1, lambda: dispatch_board(reviews=[50, 51]))
    assert recorded()["dddd4444"]["leftAt"] is None
    assert every_five_minutes(monkeypatch, 288) == [] and removed == []
    assert [e["id"] for e in every_five_minutes(monkeypatch, 1)] == ["dddd4444"]


def test_dispatch_starts_the_wait_again_when_review_query_changes(monkeypatch):
    removed = started_review(monkeypatch)
    core.dispatch(dispatch_board(reviews=[50]))
    every_five_minutes(monkeypatch, 287)
    monkeypatch.setattr(core, "REVIEW_QUERY", "review-requested:@me -author:octocat")
    assert every_five_minutes(monkeypatch, 1) == [] and removed == []
    assert recorded()["dddd4444"]["query"] == "review-requested:@me -author:octocat" and recorded()["dddd4444"]["leftAt"] is None
    assert every_five_minutes(monkeypatch, 288) == []
    assert [e["id"] for e in every_five_minutes(monkeypatch, 1)] == ["dddd4444"]


def test_dispatch_skips_a_working_review_session_and_deletes_it_once_it_waits(monkeypatch):
    removed = started_review(monkeypatch, job_state="working")
    core.dispatch(dispatch_board(reviews=[50]))
    assert every_five_minutes(monkeypatch, 300) == [] and removed == []
    write_job("dddd4444", state="blocked")  # needs you
    assert [e["id"] for e in every_five_minutes(monkeypatch, 1)] == ["dddd4444"] and removed == ["dddd4444"]


def test_dispatch_drops_the_record_of_a_review_session_whose_job_is_gone(monkeypatch):
    removed = started_review(monkeypatch, job_state=None)
    assert "dddd4444" in recorded()  # recorded on the run that started it, before the job file shows
    assert core.dispatch(dispatch_board(reviews=[50])) == [] and recorded() == {} and removed == []


def test_dispatch_does_not_delete_a_review_session_no_longer_linked_to_its_pr(monkeypatch):
    removed = started_review(monkeypatch)
    core.unlink("dddd4444", None)
    core.link("dddd4444", "acme/infra#9")
    core.dispatch(dispatch_board(reviews=[50]))
    assert every_five_minutes(monkeypatch, 300) == [] and removed == [] and "dddd4444" in recorded()


def test_dispatch_reports_a_refused_delete_once(monkeypatch):
    started_review(monkeypatch)
    tries = []

    def refuse(argv, timeout=60, cwd=None):
        if argv[:2] == ["claude", "rm"]:
            tries.append(argv[2])
            raise RuntimeError("worktree has unpushed commits")
        return fake_run(argv)

    monkeypatch.setattr(core, "run", refuse)
    core.dispatch(dispatch_board(reviews=[50]))
    done = every_five_minutes(monkeypatch, 300)
    assert core.dispatch_text(done) == "Could not delete dddd4444: review session on acme/infra#51: worktree has unpushed commits"
    assert tries == ["dddd4444"] and recorded()["dddd4444"]["failed"] is True and core.load_links()["dddd4444"] == ["review:acme/infra#51"]


def test_dispatch_dry_run_says_what_it_would_delete_and_changes_nothing(monkeypatch):
    removed = started_review(monkeypatch)
    before = (core.CONFIG / "dispatch.json").read_text()
    assert core.dispatch(dispatch_board(reviews=[50]), dry_run=True) == [] and (core.CONFIG / "dispatch.json").read_text() == before  # not stamped
    core.dispatch(dispatch_board(reviews=[50]))
    every_five_minutes(monkeypatch, 287)
    later(monkeypatch, 1 / 12)
    before = (core.CONFIG / "dispatch.json").read_text()
    done = core.dispatch(dispatch_board(reviews=[50]), dry_run=True)
    assert core.dispatch_text(done, dry_run=True) == "Would delete dddd4444: review session on acme/infra#51"
    assert removed == [] and (core.CONFIG / "dispatch.json").read_text() == before


def test_dispatch_never_deletes_with_review_cleanup_off(monkeypatch):
    removed = started_review(monkeypatch)
    monkeypatch.setattr(core, "REVIEW_CLEANUP", False)
    core.dispatch(dispatch_board(reviews=[50]))
    assert every_five_minutes(monkeypatch, 300) == [] and removed == [] and "dddd4444" in recorded()


def test_dispatch_keeps_the_records_and_deletes_nothing_while_auto_review_is_off(monkeypatch):
    removed = started_review(monkeypatch)
    core.dispatch(dispatch_board(reviews=[50]))
    monkeypatch.setattr(core, "AUTO_REVIEW", False)
    assert every_five_minutes(monkeypatch, 300) == [] and removed == []
    assert core.load_dispatch_state()["reviews"] is None and "dddd4444" in recorded()
    monkeypatch.setattr(core, "AUTO_REVIEW", True)
    assert every_five_minutes(monkeypatch, 1) == [] and removed == []  # unwatched meanwhile: the wait starts again


def test_dispatch_counts_deletions_toward_dispatch_max(monkeypatch):
    removed = started_review(monkeypatch)
    monkeypatch.setattr(core, "DISPATCH_MAX", 1)
    monkeypatch.setattr(core, "new_review_session", lambda card, custom="": "ffff7777")  # fake claude --bg gives every session the same id
    core.dispatch(dispatch_board(reviews=[50]))
    every_five_minutes(monkeypatch, 287)
    board = lambda: dispatch_board(reviews=[50, 52])
    assert [e["kind"] for e in every_five_minutes(monkeypatch, 1, board)] == ["review"] and removed == []
    assert [e["kind"] for e in every_five_minutes(monkeypatch, 1, board)] == ["delete"] and removed == ["dddd4444"]


def test_rm_by_hand_drops_the_dispatch_record_of_that_session_only(monkeypatch, capsys):
    started_review(monkeypatch)
    state = json.loads((core.CONFIG / "dispatch.json").read_text())
    state["sessions"]["eeee6666"] = {"key": "acme/infra#52", "query": "review-requested:@me", "leftAt": None}
    (core.CONFIG / "dispatch.json").write_text(json.dumps(state))
    assert core.main(["rm", "dddd4444"]) == 0
    assert list(recorded()) == ["eeee6666"]
    (core.CONFIG / "dispatch.json").write_text("{not json")
    core.delete_session("cccc3333")  # a bad dispatch.json is left as it is
    assert (core.CONFIG / "dispatch.json").read_text() == "{not json"


def test_resume_drops_the_dispatch_record_so_cleanup_leaves_the_resumed_session(monkeypatch):
    removed = started_review(monkeypatch)
    history = {"dddd4444": {"id": "dddd4444", "sessionId": "dddd4444-0000", "name": "review infra#51 PR 51", "cwd": "", "issues": ["review:acme/infra#51"]}}
    core.save_history(history)
    for f in (core.JOBS / "dddd4444").iterdir():
        f.unlink()
    (core.JOBS / "dddd4444").rmdir()  # deleted with claude rm, outside Tavla
    assert core.resume_session("dddd4444")["id"] == "dddd4444"
    assert "dddd4444" not in recorded() and core.load_links()["dddd4444"] == ["review:acme/infra#51"]
    write_job("dddd4444")
    core.dispatch(dispatch_board(reviews=[50]))
    assert every_five_minutes(monkeypatch, 300) == [] and removed == []


def test_tui_shows_dispatch_deletions_as_a_toast_without_a_desktop_notification(monkeypatch):
    from tavla import tui

    monkeypatch.setattr(core, "AUTO_REVIEW", True)
    boards, alerted, toasts = [], [], []
    monkeypatch.setattr(
        core, "dispatch", lambda board, dry_run=False: boards.append(board) or ([{"kind": "delete", "key": "acme/infra#51", "title": "", "id": "dddd4444"}] if len(boards) == 1 else [])
    )
    monkeypatch.setattr(tui.BoardApp, "desktop_alert", lambda self, text: alerted.append(text))
    monkeypatch.setattr(tui.BoardApp, "notify", lambda self, text, **kw: toasts.append((text, kw.get("severity", "information"))))

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            await app.workers.wait_for_complete()
            assert alerted == [] and ("Deleted dddd4444: review session on acme/infra#51", "information") in toasts

    asyncio.run(scenario())


def test_tui_shows_a_dispatched_review_start_as_a_toast_without_a_desktop_notification(monkeypatch):
    from tavla import tui

    monkeypatch.setattr(core, "AUTO_REVIEW", True)
    boards, alerted, toasts = [], [], []
    monkeypatch.setattr(
        core, "dispatch", lambda board, dry_run=False: boards.append(board) or ([{"kind": "review", "key": "acme/infra#51", "title": "PR 51", "id": "dddd4444"}] if len(boards) == 1 else [])
    )
    monkeypatch.setattr(tui.BoardApp, "desktop_alert", lambda self, text: alerted.append(text))
    monkeypatch.setattr(tui.BoardApp, "notify", lambda self, text, **kw: toasts.append(text))

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            for _ in range(100):
                if len(boards) >= 2:
                    break
                await pilot.pause(0.05)
            assert alerted == [] and "Started dddd4444: review session on acme/infra#51 (PR 51)" in toasts

    asyncio.run(scenario())


def test_session_status_log_keeps_the_last_20_lines(monkeypatch):
    clock = iter(range(1000, 2000))
    monkeypatch.setattr(core, "now_ms", lambda: next(clock))
    for n in range(25):
        core.set_session_status("aaaa1111", f"step {n}")
    entry = core.load_statuses()["aaaa1111"]
    assert entry["text"] == "step 24"
    assert [e["text"] for e in entry["log"]] == [f"step {n}" for n in range(5, 25)]


def test_clearing_a_session_status_keeps_its_log():
    core.set_session_status("aaaa1111", "plan: drafting")
    core.set_session_status("aaaa1111", "")
    entry = core.load_statuses()["aaaa1111"]
    assert entry["text"] == "" and [e["text"] for e in entry["log"]] == ["plan: drafting"]
    assert core.build_board()["cards"] and all(s["status"] == "" for c in core.build_board()["cards"] for s in c["sessions"])
    core.set_session_status("bbbb2222", "")
    assert "bbbb2222" not in core.load_statuses()  # nothing to keep


def test_status_written_before_the_log_existed_counts_as_its_first_line():
    core.CONFIG.mkdir(parents=True, exist_ok=True)
    (core.CONFIG / "status.json").write_text(json.dumps({"aaaa1111": {"text": "old line", "at": 5}}))
    assert core.status_log(core.load_statuses()["aaaa1111"]) == [{"text": "old line", "at": 5}]
    core.set_session_status("aaaa1111", "new line")
    assert [e["text"] for e in core.load_statuses()["aaaa1111"]["log"]] == ["old line", "new line"]


def test_load_config_reads_the_detail_row():
    core.CONFIG.mkdir(parents=True, exist_ok=True)
    cfg = core.CONFIG / "config.toml"
    for text, want in (('detail_height = 10\ndetail_left = "status"\n', (10, "status")), ('detail_height = 7\ndetail_left = "off"\n', (7, "off")), ("detail_height = 60\n", (60, "off"))):
        cfg.write_text(text)
        core.load_config()
        assert (core.DETAIL_HEIGHT, core.DETAIL_LEFT) == want


@pytest.mark.parametrize(
    "text, key",
    [
        ('detail_height = "big"\n', "detail_height"),
        ("detail_height = 6\n", "detail_height"),
        ("detail_height = 61\n", "detail_height"),
        ("detail_height = 10.0\n", "detail_height"),
        ("detail_height = true\n", "detail_height"),
        ('detail_left = "left"\n', "detail_left"),
        ("detail_left = 3\n", "detail_left"),
    ],
)
def test_load_config_rejects_a_bad_detail_row(text, key):
    core.CONFIG.mkdir(parents=True, exist_ok=True)
    (core.CONFIG / "config.toml").write_text(text)
    with pytest.raises(ValueError, match=key):
        core.load_config()
    assert (core.DETAIL_HEIGHT, core.DETAIL_LEFT) == (14, "description")


def test_a_corrupt_status_file_is_not_replaced_by_one_entry():
    core.CONFIG.mkdir(parents=True, exist_ok=True)
    path = core.CONFIG / "status.json"
    for corrupt in ('{"aaaa1111": {"text": "half', "[1, 2]"):
        path.write_text(corrupt)
        with pytest.raises(ValueError, match="status.json"):
            core.set_session_status("bbbb2222", "plan: drafting")
        assert path.read_text() == corrupt
        assert core.load_statuses() == {}  # readers still see nothing rather than an error
    path.write_text("")
    core.set_session_status("bbbb2222", "plan: drafting")
    assert core.load_statuses()["bbbb2222"]["text"] == "plan: drafting"
    assert [f.name for f in core.CONFIG.iterdir() if f.name.startswith(".status.json.")] == []


def test_tui_status_history_shows_a_bad_time_blank():
    from tavla import tui

    statuses = {"aaaa1111": {"log": [{"text": "string time", "at": "soon"}, {"text": "far future", "at": 10**30}, {"text": "bool time", "at": True}]}}
    assert [e["at"] for e in core.status_log(statuses["aaaa1111"])] == [0, 10**30, 0]
    lines = tui.status_history([{"id": "aaaa1111", "name": "me"}], statuses).splitlines()
    assert lines[0] == "[$text-muted][/]  [b]me[/]  far future"
    assert {line.rsplit("  ", 1)[1] for line in lines[1:]} == {"string time", "bool time"}


def test_tui_detail_height_from_config(monkeypatch):
    from tavla import tui

    async def scenario(height):
        monkeypatch.setattr(core, "DETAIL_HEIGHT", height)
        app = tui.BoardApp()
        async with app.run_test(size=(180, 40)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            return app.query_one("#detail").region.height

    assert asyncio.run(scenario(14)) == 14
    assert asyncio.run(scenario(8)) == 8


def test_tui_detail_left_off_sessions_take_full_width(monkeypatch):
    from tavla import tui

    async def scenario(left):
        monkeypatch.setattr(core, "DETAIL_LEFT", left)
        app = tui.BoardApp()
        async with app.run_test(size=(180, 40)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.wait_for_scheduled_animations()
            await pilot.pause()
            return app.query_one("#detail-issue").display, app.query_one("#detail-sessions").region.width, app.query_one("#detail").region.width

    shown, sessions, row = asyncio.run(scenario("description"))
    assert shown and sessions < row
    shown, sessions, row = asyncio.run(scenario("off"))
    assert not shown and sessions == row


def test_tui_detail_left_status_shows_history(monkeypatch):
    from tavla import tui

    monkeypatch.setattr(core, "DETAIL_LEFT", "status")
    clock, real_now = iter([1_000_000, 2_000_000]), core.now_ms
    monkeypatch.setattr(core, "now_ms", lambda: next(clock))
    core.set_session_status("aaaa1111", "plan: drafting")
    core.set_session_status("aaaa1111", "implement: step [2] running")
    monkeypatch.setattr(core, "now_ms", real_now)

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(180, 40)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            blocked = app.query_one("#col-blocked")
            blocked.focus()
            blocked.index = 0
            await pilot.pause()
            assert not app.query_one("#detail-body").display
            return str(app.query_one("#detail-status", tui.Static).render())

    lines = asyncio.run(scenario()).splitlines()
    assert len(lines) == 2
    assert "fix flaky deploy" in lines[0] and lines[0].endswith("implement: step [2] running")  # newest first, text not read as markup
    assert lines[1].endswith("plan: drafting")
    assert tui.status_history([{"id": "bbbb2222", "name": "other"}], core.load_statuses()) == "[$text-muted]No status reported yet.[/]"
