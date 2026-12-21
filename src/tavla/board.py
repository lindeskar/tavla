"""Tavla core: GitHub issues with the Claude Code sessions working on each.

The terminal app (tui.py) imports it; `tavla json` prints the board for scripts.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path

JOBS = Path.home() / ".claude" / "jobs"
# Conversations, as <project>/<session id>.jsonl: `claude rm` keeps them, which is what makes a deleted session resumable.
TRANSCRIPTS = Path.home() / ".claude" / "projects"
# Local state and config.toml.
CONFIG = Path(os.environ.get("TAVLA_HOME", Path.home() / ".config" / "tavla"))
# The ones below are set from config.toml by load_config().
# Projects whose Status field places a card, in precedence order. Non-Done items of a
# backlog project become cards even when no session or assignment points at them.
PROJECTS: list[dict] = []
# Where `create` files issues, as (owner/repo, label): the first is the default.
ISSUE_REPOS: list[tuple[str, str]] = []
# Where `new` starts background sessions.
SESSION_CWD = Path.cwd()
THEME = "tavla"
# The terminal app `attach` opens tabs in.
TERMINALS = {"iterm2": "iTerm2", "ghostty": "Ghostty"}
TERMINAL = "ghostty" if os.environ.get("TERM_PROGRAM") == "ghostty" else "iterm2"
# How long a finished session on no card stays listed under Unlinked.
UNLINKED_DAYS: float = 10
# GitHub search for the PRs waiting on my review (is:pr is added when missing); empty turns the review view off.
REVIEW_QUERY = ""
# The slash command a review session starts with, followed by the PR URL.
REVIEW_SKILL = "/code-review"
# The agent a review session runs as (`claude --agent`), instead of the review skill; empty leaves the skill.
REVIEW_AGENT = ""
# The agent a coordinator session on an issue runs as; empty turns coordinator sessions off.
COORDINATOR_AGENT = ""
# Start a session by itself on each PR that newly needs my review / each issue newly assigned to me (`dispatch`).
AUTO_REVIEW = False
AUTO_COORDINATE = False
# The most sessions one dispatch run starts or deletes; the rest wait for the next run.
DISPATCH_MAX = 3
# Delete the review sessions dispatch started once their PR has been out of the review search for REVIEW_CLEANUP_HOURS.
REVIEW_CLEANUP = True
REVIEW_CLEANUP_HOURS: float = 24
# Rows of the detail row under the board, and what its left box shows (or "off": the sessions take the full width).
DETAIL_HEIGHT = 14
# The smallest detail row that still shows one session line: the sessions box's border, header and list head take 6.
DETAIL_HEIGHT_MIN, DETAIL_HEIGHT_MAX = 7, 60
DETAIL_LEFTS = ("description", "status", "off")
DETAIL_LEFT = "description"
# The status lines kept per session in status.json, newest last.
STATUS_LOG_MAX = 20
# The agents of this repository's plugin and the role `tavla gate` holds their sessions to.
GATED_AGENTS = {"pr-reviewer": "review", "pr-review-lens": "review", "issue-coordinator": "coordinator", "issue-worker": "coordinator"}
# A manual link to a PR under review, kept in links.json beside the issue keys.
REVIEW_PREFIX = "review:"
PROJECT_TTL_S = 300
ASSIGNED_TTL_S = 300  # open issues assigned to me
META_TTL_S = 600  # issue/PR metadata: labels, sub-issues, linked PRs, open state
REVIEWS_TTL_S = 120  # the review search
# Longer than this between two cleanup looks at a review session (asleep, app closed, cleanup off) and the PR may have come
# back unseen: its wait starts again. Twice cache_is_current's window, so a timer every 5 minutes still counts as watching.
CLEANUP_GAP_S = 2 * (2 * REVIEWS_TTL_S + 60)
CLOSED_TTL_S = 900  # recently closed issues, which only a search shows
CLOSED_DAYS = 30
REVIEW_SEARCH_QUERY = """
query($q: String!) {
  search(type: ISSUE, query: $q, first: 100) { nodes { ... on PullRequest {
    number title url body updatedAt reviewDecision author { login } repository { nameWithOwner }
    labels(first: 20) { nodes { name color } }
    commits(last: 1) { nodes { commit { statusCheckRollup { state } } } } } } }
}
"""
PROJECT_QUERY = """
query($owner: String!, $number: Int!, $cursor: String) {
  repositoryOwner(login: $owner) { ... on ProjectV2Owner { projectV2(number: $number) {
    items(first: 100, after: $cursor, query: "is:open is:issue") { pageInfo { hasNextPage endCursor }
      nodes { id status: fieldValueByName(name: "Status") { ... on ProjectV2ItemFieldSingleSelectValue { name } }
        content { __typename ... on Issue { number title url repository { nameWithOwner } } } } } } } }
}
"""
CLOSED_PROJECT_QUERY = """
query($owner: String!, $number: Int!, $filter: String!, $cursor: String) {
  repositoryOwner(login: $owner) { ... on ProjectV2Owner { projectV2(number: $number) {
    items(first: 100, after: $cursor, query: $filter) { pageInfo { hasNextPage endCursor }
      nodes { content { __typename ... on Issue { number title url closedAt repository { nameWithOwner } } } } } } } }
}
"""
STATUS_FIELD_QUERY = """
query($owner: String!, $number: Int!) {
  repositoryOwner(login: $owner) { ... on ProjectV2Owner { projectV2(number: $number) { id
    field(name: "Status") { ... on ProjectV2SingleSelectField { id options { id name } } } } } }
}
"""
SET_STATUS_MUTATION = """
mutation($project: ID!, $item: ID!, $field: ID!, $option: String!) {
  updateProjectV2ItemFieldValue(input: {projectId: $project, itemId: $item, fieldId: $field, value: {singleSelectOptionId: $option}}) { projectV2Item { id } }
}
"""
RECENT_S = 3 * 86_400

NEEDS = {"blocked", "needs_input", "needs-input", "waiting", "review"}
WORKING = {"working", "running", "starting", "busy"}
STATUS_COLUMNS = [("todo", "Todo"), ("progress", "In Progress"), ("blocked", "Blocked"), ("done", "Done")]
# Each project's Status field (project id, field id, options), read once per run: the options hardly ever change.
STATUS_FIELDS: dict[str, dict] = {}
# Not-started statuses share the Todo column; a card keeps its own status for display.
# Statuses a new session may move to In Progress.
NOT_STARTED = ("Todo", "Backlog")
# An issue's own status, used when no configured project gives one, is placed by its category.
ISSUE_STATUS_COLUMN = {"backlog": "backlog", "planned": "todo", "started": "progress"}
STATUS_BUCKET = {"none": "todo", "backlog": "todo", "todo": "todo", "progress": "progress", "blocked": "blocked", "done": "done"}
SESSION_COLUMNS = [("active", "Active"), ("idle", "Idle"), ("backlog", "No session")]
# Sessions that need you and working ones share Active; needs-you cards sort first and keep their chip.
SESSION_BUCKET = {"needs": "active", "working": "active", "idle": "idle", "backlog": "backlog"}

URL_RE = re.compile(r"github\.com/([\w.-]+)/([\w.-]+)/(?:issues|pull)/(\d+)")
SHORT_RE = re.compile(r"(?:^|[\s(\[])([\w.-]+)/([\w.-]+)#(\d+)\b")

Ref = tuple[str, str, int]


def load_config() -> None:
    """Set PROJECTS, ISSUE_REPOS, SESSION_CWD, THEME, TERMINAL, UNLINKED_DAYS, REVIEW_QUERY, REVIEW_SKILL, REVIEW_AGENT, COORDINATOR_AGENT, AUTO_REVIEW, AUTO_COORDINATE, DISPATCH_MAX, REVIEW_CLEANUP, REVIEW_CLEANUP_HOURS, DETAIL_HEIGHT and DETAIL_LEFT from CONFIG/config.toml; a missing file leaves the defaults.

    A value that is not valid raises ValueError naming the file and the key."""
    global PROJECTS, ISSUE_REPOS, SESSION_CWD, THEME, TERMINAL, UNLINKED_DAYS, REVIEW_QUERY, REVIEW_SKILL, REVIEW_AGENT, COORDINATOR_AGENT, AUTO_REVIEW, AUTO_COORDINATE, DISPATCH_MAX
    global REVIEW_CLEANUP, REVIEW_CLEANUP_HOURS, DETAIL_HEIGHT, DETAIL_LEFT
    path = CONFIG / "config.toml"
    try:
        cfg = tomllib.loads(path.read_text())
    except FileNotFoundError:
        return
    except tomllib.TOMLDecodeError as err:
        raise ValueError(f"{path}: {err}") from err
    try:
        projects = [{"owner": str(p["owner"]), "number": str(int(p["number"])), "is_backlog": bool(p.get("backlog", False))} for p in cfg.get("projects", [])]
        repos = [(str(r["repo"]), str(r.get("label") or r["repo"])) for r in cfg.get("issue_repos", [])]
    except (KeyError, TypeError, ValueError) as err:
        raise ValueError(f"{path}: a [[projects]] entry needs owner and number, an [[issue_repos]] entry needs repo ({err!r})") from err
    bad = [r for r, _ in repos if not re.fullmatch(r"[\w.-]+/[\w.-]+", r)]
    if bad:
        raise ValueError(f"{path}: issue_repos repo must be owner/repo, got {bad[0]!r}")
    terminal = str(cfg.get("terminal") or TERMINAL).lower()
    if terminal not in TERMINALS:
        raise ValueError(f"{path}: terminal must be one of {', '.join(TERMINALS)}, got {terminal!r}")
    days = cfg.get("unlinked_days", UNLINKED_DAYS)
    if isinstance(days, bool) or not isinstance(days, (int, float)) or days < 0:
        raise ValueError(f"{path}: unlinked_days must be a number of days, 0 or more, got {days!r}")
    review = {k: cfg.get(k, default) for k, default in (("review_query", REVIEW_QUERY), ("review_skill", REVIEW_SKILL), ("review_agent", REVIEW_AGENT), ("coordinator_agent", COORDINATOR_AGENT))}
    wrong = [k for k, v in review.items() if not isinstance(v, str)]
    if wrong:
        raise ValueError(f"{path}: {wrong[0]} must be a string, got {review[wrong[0]]!r}")
    auto = {k: cfg.get(k, default) for k, default in (("auto_review", False), ("auto_coordinate", False), ("review_cleanup", REVIEW_CLEANUP))}
    wrong = [k for k, v in auto.items() if not isinstance(v, bool)]
    if wrong:
        raise ValueError(f"{path}: {wrong[0]} must be true or false, got {auto[wrong[0]]!r}")
    if auto["auto_review"] and not review["review_query"].strip():
        raise ValueError(f"{path}: auto_review needs review_query")
    if auto["auto_coordinate"] and not review["coordinator_agent"].strip():
        raise ValueError(f"{path}: auto_coordinate needs coordinator_agent")
    most = cfg.get("dispatch_max", DISPATCH_MAX)
    if isinstance(most, bool) or not isinstance(most, int) or most < 1:
        raise ValueError(f"{path}: dispatch_max must be a whole number, 1 or more, got {most!r}")
    hours = cfg.get("review_cleanup_hours", REVIEW_CLEANUP_HOURS)
    if isinstance(hours, bool) or not isinstance(hours, (int, float)) or hours <= 0:
        raise ValueError(f"{path}: review_cleanup_hours must be a number of hours, more than 0, got {hours!r}")
    AUTO_REVIEW, AUTO_COORDINATE, DISPATCH_MAX = auto["auto_review"], auto["auto_coordinate"], most
    REVIEW_CLEANUP, REVIEW_CLEANUP_HOURS = auto["review_cleanup"], hours
    PROJECTS, ISSUE_REPOS, TERMINAL, UNLINKED_DAYS = projects, repos, terminal, days
    REVIEW_QUERY, REVIEW_SKILL = review["review_query"], review["review_skill"]
    REVIEW_AGENT, COORDINATOR_AGENT = review["review_agent"].strip(), review["coordinator_agent"].strip()
    if cfg.get("session_dir"):
        SESSION_CWD = Path(str(cfg["session_dir"])).expanduser()
    THEME = str(cfg.get("theme") or THEME)
    height = cfg.get("detail_height", DETAIL_HEIGHT)
    if isinstance(height, bool) or not isinstance(height, int) or not DETAIL_HEIGHT_MIN <= height <= DETAIL_HEIGHT_MAX:
        raise ValueError(f"{path}: detail_height must be a whole number from {DETAIL_HEIGHT_MIN} to {DETAIL_HEIGHT_MAX}, got {height!r}")
    left = cfg.get("detail_left", DETAIL_LEFT)
    if left not in DETAIL_LEFTS:
        raise ValueError(f"{path}: detail_left must be one of {', '.join(DETAIL_LEFTS)}, got {left!r}")
    DETAIL_HEIGHT, DETAIL_LEFT = height, left


class RateLimited(RuntimeError):
    """GitHub refused a call for rate limiting (primary budget or a secondary burst limit)."""


def run(argv: list[str], timeout: int = 60, cwd: Path | None = None) -> str:
    p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, cwd=cwd, check=False)
    if p.returncode != 0:
        msg = f"{' '.join(argv[:3])}: {(p.stderr or p.stdout).strip()[:200]}"
        raise RateLimited(msg) if "rate limit" in msg.lower() else RuntimeError(msg)
    return p.stdout


def graphql(query: str, variables: dict | None = None) -> dict:
    """The parsed response; partial data is kept, since gh exits non-zero when any one alias is missing."""
    argv = ["gh", "api", "graphql", "-f", f"query={query}"]
    for name, value in (variables or {}).items():
        argv += ["-F" if isinstance(value, int) else "-f", f"{name}={value}"]
    p = subprocess.run(argv, capture_output=True, text=True, timeout=60, check=False)
    body = json.loads(p.stdout or "{}")
    # Judge only gh's own message and GraphQL's error entries: data (an issue title) may say "rate limit" too.
    messages = [p.stderr, *(f"{e.get('type', '')} {e.get('message', '')}" for e in body.get("errors") or [])]
    if any("rate limit" in m.lower() or "RATE_LIMIT" in m for m in messages):
        raise RateLimited(f"graphql: {next(m for m in messages if 'rate' in m.lower()).strip()[:200]}")
    return body


def backoff_until() -> float:
    try:
        return float(json.loads((CONFIG / "backoff.json").read_text())["until"])
    except FileNotFoundError, json.JSONDecodeError, KeyError, ValueError:
        return 0.0


def start_backoff() -> float:
    """Pause GitHub calls until the exhausted budget resets, or 90s for a secondary (burst) limit.

    The GraphQL budget is read from GraphQL's own rateLimit: the REST /rate_limit graphql bucket can
    report plenty remaining while GraphQL itself refuses every query. `gh search` spends GraphQL too."""
    until = time.time() + 90
    with suppress(Exception):  # the 90s default stands
        rl = (graphql("{ rateLimit { remaining resetAt } }").get("data") or {}).get("rateLimit") or {}
        if rl.get("remaining") == 0:
            until = max(until, parse_time_ms(rl["resetAt"]) / 1000)
    with suppress(Exception):
        search = json.loads(run(["gh", "api", "rate_limit"], timeout=20))["resources"]["search"]
        if search["remaining"] == 0:
            until = max(until, float(search["reset"]))
    CONFIG.mkdir(parents=True, exist_ok=True)
    (CONFIG / "backoff.json").write_text(json.dumps({"until": until}))
    return until


def now_ms() -> int:
    return int(time.time() * 1000)


def key_of(r: Ref) -> str:
    return f"{r[0]}/{r[1]}#{r[2]}".lower()


def parse_refs(text: str) -> list[Ref]:
    out = [(m[1], m[2], int(m[3])) for m in URL_RE.finditer(text)]
    out += [(m[1], m[2], int(m[3])) for m in SHORT_RE.finditer(text)]
    return out


def ref_from_arg(arg: str) -> Ref | None:
    refs = parse_refs(f" {arg}")
    return refs[0] if refs else None


def kind_of(state: str) -> str:
    return "needs" if state in NEEDS else "working" if state in WORKING else "idle"


def status_column_of(status: str, is_open: bool) -> str:
    if not is_open:
        return "done"
    s = status.lower()
    if s == "backlog":
        return "backlog"
    if s in ("todo", "ready"):
        return "todo"
    if s in ("in progress", "in review"):
        return "progress"
    if s == "blocked":
        return "blocked"
    if s == "done":
        return "done"
    return "none"


def parse_time_ms(value: str | None) -> int:
    if not value:
        return 0
    try:
        from datetime import datetime

        return int(datetime.fromisoformat(value).timestamp() * 1000)
    except ValueError:
        return 0


# --- links -------------------------------------------------------------------


def load_links() -> dict[str, list[str]]:
    try:
        return json.loads((CONFIG / "links.json").read_text())
    except FileNotFoundError, json.JSONDecodeError:
        return {}


def save_links(links: dict[str, list[str]]) -> None:
    CONFIG.mkdir(parents=True, exist_ok=True)
    (CONFIG / "links.json").write_text(json.dumps(links, indent=2, sort_keys=True) + "\n")


def split_links(keys: list[str]) -> tuple[list[str], list[str]]:
    """A session's manual links as (issue keys, PR keys under review, prefix stripped)."""
    return [k for k in keys if not k.startswith(REVIEW_PREFIX)], [k.removeprefix(REVIEW_PREFIX) for k in keys if k.startswith(REVIEW_PREFIX)]


def is_review_prompt(intent: str) -> bool:
    return intent.startswith(REVIEW_SKILL + " ")


# --- hidden issues -------------------------------------------------------------


def load_hidden() -> set[str]:
    try:
        return set(json.loads((CONFIG / "hidden.json").read_text()))
    except FileNotFoundError, json.JSONDecodeError:
        return set()


def toggle_hidden(issue_key: str) -> set[str]:
    """Hide the issue on the board, or show it again; returns the hidden keys."""
    hidden = load_hidden() ^ {issue_key}
    CONFIG.mkdir(parents=True, exist_ok=True)
    (CONFIG / "hidden.json").write_text(json.dumps(sorted(hidden), indent=2) + "\n")
    return hidden


# --- session history -----------------------------------------------------------


def load_history() -> dict[str, dict]:
    try:
        return json.loads((CONFIG / "history.json").read_text())
    except FileNotFoundError, json.JSONDecodeError:
        return {}


def save_history(history: dict[str, dict]) -> None:
    CONFIG.mkdir(parents=True, exist_ok=True)
    (CONFIG / "history.json").write_text(json.dumps(history, indent=2, sort_keys=True) + "\n")


def history_record(sess: dict) -> dict:
    """What is kept of a session so that it can be listed and resumed once it is gone."""
    return {
        "id": sess["id"],
        "sessionId": sess.get("sessionId") or "",
        "name": sess.get("name") or sess["id"],
        "cwd": sess.get("cwd") or "",
        "issues": list(sess.get("issues") or []),
        "prs": list(sess.get("prs") or []),
        "result": " ".join((sess.get("result") or sess.get("detail") or "").split())[:200],
        "updatedAt": sess.get("updatedAt") or 0,
        "isInteractive": bool(sess.get("isInteractive")),
    }


def from_transcript(short_id: str, issues: list[str]) -> dict:
    """A record for a session known only by its id (a link left behind by a session deleted elsewhere):
    its session id, name and directory are read from its conversation file. Without one
    the record has no sessionId, which keeps it off the cards."""
    sess = {"id": short_id, "issues": issues}
    path = next(iter(sorted(TRANSCRIPTS.glob(f"*/{short_id}-*.jsonl"))), None) if TRANSCRIPTS.is_dir() else None
    if path is None:
        return history_record(sess)
    sess |= {"sessionId": path.stem, "updatedAt": int(path.stat().st_mtime * 1000)}
    names: dict[str, str] = {}
    with path.open(errors="replace") as f:
        for line in f:
            # Titles are rewritten throughout the file, between request lines of a megabyte: parse only the lines that can matter.
            if not any(f'"{field}"' in line for field in ("agentName", "customTitle", "aiTitle", *(() if sess.get("cwd") else ("cwd",)))):
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(row, dict):
                continue
            names |= {field: str(row[field]) for field in ("agentName", "customTitle", "aiTitle") if row.get(field)}
            if not sess.get("cwd") and isinstance(row.get("cwd"), str):
                sess["cwd"] = row["cwd"]
    sess["name"] = names.get("agentName") or names.get("customTitle") or names.get("aiTitle")
    return history_record(sess)


def update_history(sessions: list[dict], links: dict[str, list[str]], errors: list[str]) -> list[dict]:
    """Record the sessions that sit on a card, and return the recorded ones that are gone, as session rows.

    A session is gone when it is no longer listed: a background one was deleted, an interactive one
    ended. Its conversation is still on disk, so resume_session brings it back. Sessions deleted
    before they were recorded are picked up once from the manual links they left behind."""
    history = load_history()
    before = json.dumps(history, sort_keys=True)
    live = {s["id"] for s in sessions}
    for s in sessions:
        if s["issues"]:
            history[s["id"]] = history_record(s)
    for sid, keys in links.items():
        if sid not in live and sid not in history:
            try:
                history[sid] = from_transcript(sid, list(keys))
            except OSError as err:
                errors.append(f"history: {err}")
    if json.dumps(history, sort_keys=True) != before:
        try:
            save_history(history)
        except OSError as err:  # a history that can't be saved must not cost the board
            errors.append(f"history.json: {err}")
    # Without `claude agents` no interactive session is listed: that is not them having ended.
    agents_failed = any(e.startswith("claude agents:") for e in errors)
    return [
        {**r, "state": "ended" if r["isInteractive"] else "deleted", "kind": "idle", "detail": "", "intent": "", "refs": r["issues"], "isPast": True}
        for r in history.values()
        if r["id"] not in live and r.get("sessionId") and not (agents_failed and r["isInteractive"])
    ]


# --- sessions ----------------------------------------------------------------


def session_roles() -> dict[str, str]:
    """The role `tavla gate` recorded for each session started as a gated agent, by full session id."""
    try:
        return {f.name: f.read_text().strip() for f in (CONFIG / "roles").iterdir() if f.is_file()}
    except FileNotFoundError, NotADirectoryError:
        return {}


def load_statuses() -> dict[str, dict]:
    """What each session reported with `tavla status --self`, by session id: {"text", "at", "log"}, the log a list of
    {"text", "at"}, newest last. Files written before the log existed have no "log"; a cleared status has an empty text."""
    try:
        data = json.loads((CONFIG / "status.json").read_text())
    except FileNotFoundError, json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def status_log(status: object) -> list[dict]:
    """A status.json entry's log, newest last; an entry from before the log existed counts its one line."""
    if not isinstance(status, dict):
        return []
    log = status.get("log")
    if isinstance(log, list):
        return [{"text": str(e.get("text") or ""), "at": at_ms(e.get("at"))} for e in log if isinstance(e, dict) and e.get("text")]
    return [{"text": str(status["text"]), "at": at_ms(status.get("at"))}] if status.get("text") else []


def at_ms(at: object) -> int:
    """A status.json time in epoch ms; anything but a whole number reads as 0."""
    return at if isinstance(at, int) and not isinstance(at, bool) else 0


def set_session_status(session_id: str, text: str) -> None:
    """Record a session's own one-line status and add it to the session's log (the last STATUS_LOG_MAX kept);
    an empty text clears the line and keeps the log.

    status.json is written to a temp file and renamed over, so a reader never sees half a file. A status.json that is
    not empty and not a JSON object raises ValueError and is left as it is, rather than replaced by this one entry."""
    path = CONFIG / "status.json"
    with suppress(FileNotFoundError):
        raw = path.read_text()
        if raw.strip():
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError as err:
                raise ValueError(f"{path} does not parse ({err}); fix or remove it to record a status") from err
            if not isinstance(parsed, dict):
                raise ValueError(f"{path} is not a JSON object; fix or remove it to record a status")
    statuses = load_statuses()
    text = " ".join(text.split())[:200]
    log = status_log(statuses.get(session_id))
    if text:
        at = now_ms()
        statuses[session_id] = {"text": text, "at": at, "log": [*log, {"text": text, "at": at}][-STATUS_LOG_MAX:]}
    elif log:
        statuses[session_id] = {"text": "", "at": now_ms(), "log": log}
    else:
        statuses.pop(session_id, None)
    CONFIG.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=CONFIG, prefix=".status.json.")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(statuses, indent=2, sort_keys=True) + "\n")
        os.replace(tmp, path)
    except BaseException:
        with suppress(OSError):
            os.unlink(tmp)
        raise


def session_extras(session_id: str, full_id: str, roles: dict[str, str], statuses: dict[str, dict]) -> dict:
    status = statuses.get(session_id)
    return {"role": roles.get(full_id, ""), "status": str(status.get("text") or "") if isinstance(status, dict) else ""}


def coordinator_first(sessions: list[dict]) -> list[dict]:
    """A card's sessions, most recently updated first, with its coordinator sessions ahead of the rest."""
    return sorted(sessions, key=lambda s: (s.get("role") != "coordinator", -s["updatedAt"]))


def read_sessions(links: dict[str, list[str]], errors: list[str]) -> list[tuple[dict, list[Ref]]]:
    raw: list[tuple[dict, list[Ref]]] = []
    roles, statuses = session_roles(), load_statuses()
    for d in sorted(JOBS.iterdir()) if JOBS.is_dir() else []:
        try:
            st = json.loads((d / "state.json").read_text())
        except FileNotFoundError, NotADirectoryError, json.JSONDecodeError:
            continue
        pr_hrefs = [c["href"] for c in st.get("children") or [] if c.get("kind") == "pr" and c.get("href")]
        intent_refs, child_refs = parse_refs(st.get("intent") or ""), parse_refs(" ".join(pr_hrefs))
        explicit, reviews = split_links(links.get(d.name, []))
        # A review session's prompt names the PR it reviews, not work toward that PR's issues; it can also show up as a child.
        if is_review_prompt(st.get("intent") or ""):
            reviews, intent_refs = sorted({*reviews, *map(key_of, intent_refs)}), []
        if reviews:
            intent_refs = [r for r in intent_refs if key_of(r) not in reviews]
            child_refs = [r for r in child_refs if key_of(r) not in reviews]
        refs = intent_refs + child_refs
        result = (st.get("output") or {}).get("result")
        raw.append(
            (
                {
                    "id": d.name,
                    "sessionId": st.get("sessionId") or "",
                    "name": st.get("name") or d.name,
                    "state": st.get("state") or "unknown",
                    "kind": kind_of(st.get("state") or ""),
                    "detail": st.get("detail") or "",
                    "intent": st.get("intent") or "",
                    "result": result if isinstance(result, str) else "",
                    "updatedAt": parse_time_ms(st.get("updatedAt") or st.get("createdAt")),
                    "refs": sorted({*map(key_of, refs), *explicit}),
                    "issues": list(explicit),
                    "reviews": reviews,
                    "cwd": st.get("cwd") or "",
                    "isInteractive": False,
                    **session_extras(d.name, st.get("sessionId") or "", roles, statuses),
                },
                refs,
            )
        )
    # Interactive sessions have no job dir and no `id`; they are keyed by their short session id.
    try:
        for a in json.loads(run(["claude", "agents", "--json"], timeout=30)):
            if a.get("kind") != "interactive" or not a.get("sessionId"):
                continue
            sid = a["sessionId"][:8]
            explicit, reviews = split_links(links.get(sid, []))
            state = a.get("status") or "unknown"
            raw.append(
                (
                    {
                        "id": sid,
                        "sessionId": a["sessionId"],
                        "name": a.get("name") or sid,
                        "state": state,
                        "kind": kind_of(state),
                        "detail": f"interactive in {a.get('cwd') or '?'}",
                        "intent": "",
                        "result": "",
                        "updatedAt": a.get("startedAt") or 0,
                        "refs": list(explicit),
                        "issues": list(explicit),
                        "reviews": reviews,
                        "cwd": a.get("cwd") or "",
                        "isInteractive": True,
                        **session_extras(sid, a["sessionId"], roles, statuses),
                    },
                    [],
                )
            )
    except Exception as err:  # noqa: BLE001 - a missing CLI only costs the interactive rows
        errors.append(f"claude agents: {err}")
    return raw


def find_sessions(sessions: list[dict], needle: str) -> list[dict]:
    n = needle.lower()
    exact = [s for s in sessions if n in (s["id"], s["sessionId"], s["name"].lower())]
    return exact or [s for s in sessions if s["id"].startswith(n) or n in s["name"].lower()]


def search_text(row: dict) -> str:
    """What a filter matches on: a card's title, repo#N, status, labels, parent issue (title and repo#N), session names and, on a review card, the PR's author; a session's name, id and refs."""
    if "sessions" in row:
        names = [s["name"] for s in [*row["sessions"], *row.get("pastSessions", [])]]
        parent = row.get("parent") or {}
        up = [parent["title"], parent["key"], parent["key"].split("/", 1)[1]] if parent else []
        parts = [row["title"], row["key"], row["key"].split("/", 1)[1], row["status"], row.get("author"), *(lb["name"] for lb in row.get("labels") or []), *up, *names]
    else:
        parts = [row["name"], row["id"], *row.get("refs", [])]
    return " ".join(p for p in parts if p).lower()


def matches(row: dict, query: str) -> bool:
    """Every whitespace-separated word of the query appears somewhere in the row, ignoring case."""
    text = search_text(row)
    return all(word in text for word in query.lower().split())


# --- GitHub ------------------------------------------------------------------


def read_cache(name: str, ttl: float, force: bool, offline: bool) -> tuple[list | None, bool]:
    """(cached items, fresh enough to use): offline any age counts, force none does."""
    try:
        cached = json.loads((CONFIG / name).read_text())
        items, age = cached["items"], time.time() - cached["at"]
    except FileNotFoundError, json.JSONDecodeError, KeyError, TypeError:
        return None, False
    return items, offline or (not force and age < ttl)


def write_cache(name: str, items: list, errors: list[str]) -> None:
    try:
        CONFIG.mkdir(parents=True, exist_ok=True)
        (CONFIG / name).write_text(json.dumps({"at": time.time(), "items": items}))
    except OSError as err:  # a cache that can't be saved must not cost the fresh answer
        errors.append(f"{name}: {err}")


def load_assigned(force: bool, errors: list[str], offline: bool = False) -> list[dict]:
    """Open issues assigned to me, cached for ASSIGNED_TTL_S: `gh search` spends the GraphQL budget
    and takes over a second. Offline, or when GitHub errs, the last answer is used whatever its age."""
    cached, fresh = read_cache("assigned-cache.json", ASSIGNED_TTL_S, force, offline)
    if fresh or offline:
        return cached or []
    try:
        items = json.loads(run(["gh", "search", "issues", "--assignee", "@me", "--state", "open", "--limit", "100", "--json", "repository,number,title,url,updatedAt"]))
    except RateLimited:
        raise
    except Exception as err:  # noqa: BLE001
        errors.append(str(err))
        return cached or []
    write_cache("assigned-cache.json", items, errors)
    return items


def review_search(query: str) -> str:
    return query if "is:pr" in query.split() else f"is:pr {query}"


def load_reviews(force: bool, errors: list[str], offline: bool = False) -> tuple[list[dict], bool]:
    """The PRs matching REVIEW_QUERY, cached for REVIEWS_TTL_S, and whether GitHub answered in this call.
    Offline, or when GitHub errs, the last answer is used whatever its age."""
    if not REVIEW_QUERY:
        return [], False
    cached, fresh = read_cache("reviews-cache.json", REVIEWS_TTL_S, force, offline)
    if fresh or offline:
        return cached or [], False
    try:
        body = graphql(REVIEW_SEARCH_QUERY, {"q": review_search(REVIEW_QUERY)})
        search = (body.get("data") or {}).get("search")
        if search is None:
            first = (body.get("errors") or [{}])[0].get("message") or "no answer"
            raise RuntimeError(f"review search: {first}"[:200])
    except RateLimited:
        raise
    except Exception as err:  # noqa: BLE001
        errors.append(str(err))
        return cached or [], False
    nodes = search.get("nodes") or []
    rows = []
    for n in nodes:
        if not n or "number" not in n:
            continue
        rollup = ((((n.get("commits") or {}).get("nodes") or [{}])[0].get("commit") or {}).get("statusCheckRollup")) or {}
        rows.append(
            {
                "key": key_of((*n["repository"]["nameWithOwner"].split("/", 1), n["number"])),
                "url": n.get("url") or "",
                "title": n.get("title") or "",
                "body": n.get("body") or "",
                "author": (n.get("author") or {}).get("login") or "",
                "reviewDecision": n.get("reviewDecision") or "",
                "updatedAt": parse_time_ms(n.get("updatedAt")),
                "labels": [{"name": label["name"], "color": label.get("color") or ""} for label in (n.get("labels") or {}).get("nodes") or []],
                "ci": rollup.get("state") or "",
            }
        )
    write_cache("reviews-cache.json", rows, errors)
    return rows, True


def load_closed(force: bool, errors: list[str], offline: bool = False) -> list[dict]:
    """Issues closed in the last CLOSED_DAYS days that are assigned to me or sit in a backlog project,
    cached for CLOSED_TTL_S: one search and one page per backlog project, fetched in parallel.
    Offline, or when GitHub errs, the last answer is used whatever its age."""
    cached, fresh = read_cache("closed-cache.json", CLOSED_TTL_S, force, offline)
    if fresh or offline:
        return cached or []
    since = time.strftime("%Y-%m-%d", time.gmtime(time.time() - CLOSED_DAYS * 86_400))

    def assigned() -> list[dict]:
        fields = "repository,number,title,url,closedAt"
        rows = json.loads(run(["gh", "search", "issues", "--assignee", "@me", "--state", "closed", "--closed", f">={since}", "--sort", "updated", "--limit", "100", "--json", fields]))
        return [{"key": f"{r['repository']['nameWithOwner']}#{r['number']}".lower(), "title": r["title"], "url": r["url"], "closedAt": parse_time_ms(r.get("closedAt"))} for r in rows]

    def project(p: dict) -> list[dict]:
        # The items filter knows no closed date: closing an issue updates it, so `updated` bounds the pages.
        items, cursor = [], None
        while True:
            variables = {"owner": p["owner"], "number": int(p["number"]), "filter": f"is:closed is:issue updated:>={since}", **({"cursor": cursor} if cursor else {})}
            page = ((((graphql(CLOSED_PROJECT_QUERY, variables).get("data") or {}).get("repositoryOwner") or {}).get("projectV2") or {}).get("items")) or None
            if page is None:
                raise RuntimeError(f"project {p['owner']}/{p['number']}: closed issues not readable")
            for it in page["nodes"]:
                c = it.get("content") or {}
                if c.get("__typename") == "Issue" and (c.get("closedAt") or "")[:10] >= since:
                    items.append(
                        {"key": f"{c['repository']['nameWithOwner']}#{c['number']}".lower(), "title": c.get("title") or "", "url": c.get("url") or "", "closedAt": parse_time_ms(c["closedAt"])}
                    )
            if not page["pageInfo"]["hasNextPage"]:
                return items
            cursor = page["pageInfo"]["endCursor"]

    jobs = [assigned, *(lambda p=p: project(p) for p in PROJECTS if p["is_backlog"])]
    try:
        with ThreadPoolExecutor(len(jobs)) as pool:
            lists = list(pool.map(lambda job: job(), jobs))
    except RateLimited:
        raise
    except Exception as err:  # noqa: BLE001
        errors.append(str(err))
        return cached or []
    items = list({i["key"]: i for lst in lists for i in lst}.values())
    write_cache("closed-cache.json", items, errors)
    return items


def load_projects(force: bool, errors: list[str], offline: bool = False) -> list[dict]:
    """Status is read from the project side: issue-side projectItems is empty for cross-org projects.
    Offline, the cached lists are used whatever their age, and so is the cached list of a project GitHub won't answer for."""
    cached, fresh = read_cache("projects-cache.json", PROJECT_TTL_S, force, offline)
    if fresh or offline:
        return cached or []

    def fetch(p: dict) -> list[dict] | None:
        # Status and issue identity only: 1 point per 100 items, where `gh project item-list` reads every field.
        # Open issues only: a closed issue is Done whatever its status, and pages are fetched one after another.
        items, cursor = [], None
        while True:
            variables = {"owner": p["owner"], "number": int(p["number"]), **({"cursor": cursor} if cursor else {})}
            try:
                page = ((((graphql(PROJECT_QUERY, variables).get("data") or {}).get("repositoryOwner") or {}).get("projectV2") or {}).get("items")) or None
            except RateLimited:
                raise
            except Exception:  # noqa: BLE001 - no network, a timeout, an answer that isn't JSON
                page = None
            if page is None:
                errors.append(f"project {p['owner']}/{p['number']}: not readable")
                return None
            for it in page["nodes"]:
                c = it.get("content") or {}
                if c.get("__typename") != "Issue":
                    continue
                items.append(
                    {
                        "key": f"{c['repository']['nameWithOwner']}#{c['number']}".lower(),
                        "title": c.get("title") or "",
                        "url": c.get("url") or "",
                        "status": (it.get("status") or {}).get("name") or "",
                        "isBacklog": p["is_backlog"],
                        "project": f"{p['owner']}/{p['number']}",
                        "itemId": it.get("id") or "",
                    }
                )
            if not page["pageInfo"]["hasNextPage"]:
                return items
            cursor = page["pageInfo"]["endCursor"]

    if not PROJECTS:
        return []
    # Projects in parallel, pages within one in order: the wall time is the longest project's pages.
    with ThreadPoolExecutor(len(PROJECTS)) as pool:
        lists = list(pool.map(fetch, PROJECTS))
    if all(lst is not None for lst in lists):
        items = [i for lst in lists for i in lst]
        write_cache("projects-cache.json", items, errors)
        return items
    # A project that can't be read (no network, a GitHub error) keeps its last cached list, in the projects' order.
    last = cached or []
    return [i for p, lst in zip(PROJECTS, lists) for i in (lst if lst is not None else [c for c in last if c.get("project") == f"{p['owner']}/{p['number']}"])]


def resolve_refs(refs: list[Ref], errors: list[str], force: bool = False, offline: bool = False) -> dict[str, dict]:
    """One GraphQL call per 40 refs: an issue resolves to itself with its card metadata, a PR to its
    own state and the issues it closes. Answers are cached for META_TTL_S, so a routine refresh only
    asks about refs it has not seen lately; offline, only cached answers are used, whatever their age."""
    cache_file = CONFIG / "meta-cache.json"
    try:
        cache: dict[str, dict] = json.loads(cache_file.read_text())
    except FileNotFoundError, json.JSONDecodeError:
        cache = {}
    now = time.time()
    uniq = list({key_of(r): r for r in refs}.values())

    def outdated(entry: dict) -> bool:
        """Cached before the parent issue or the issue's own status was fetched: asked again at once, whatever its age."""
        info = entry.get("info") or {}
        return any("parent" not in i or "issueStatus" not in i for i in ([info] if info.get("kind") == "Issue" else info.get("closes") or []))

    stale = [] if offline else [r for r in uniq if force or now - cache.get(key_of(r), {}).get("at", 0) >= META_TTL_S or outdated(cache[key_of(r)])]
    fetched = _fetch_refs(stale, errors)
    for r in stale:
        if key_of(r) in fetched or key_of(r) not in cache:
            cache[key_of(r)] = {"at": now, "info": fetched.get(key_of(r))}
    if stale:
        CONFIG.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps(cache))
    return {key_of(r): cache[key_of(r)]["info"] for r in uniq if (cache.get(key_of(r)) or {}).get("info")}


def _fetch_refs(uniq: list[Ref], errors: list[str]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    pr_fields = "number state url repository { nameWithOwner }"
    parent_fields = "number title url state repository { nameWithOwner } subIssuesSummary { total completed }"
    fields = (
        "number title body url state updatedAt repository { nameWithOwner }"
        " labels(first: 6) { nodes { name color } } subIssuesSummary { total completed }"
        " assignees(first: 3) { nodes { login } } status { name category { key } }"
        f" parent {{ {parent_fields} }}"
        f" closedByPullRequestsReferences(first: 10, includeClosedPrs: true) {{ nodes {{ {pr_fields} }} }}"
    )

    def to_pr(n: dict) -> dict:
        return {"key": f"{n['repository']['nameWithOwner']}#{n['number']}".lower(), "url": n["url"], "state": n["state"]}

    def sub_issues(n: dict) -> dict:
        sub = n.get("subIssuesSummary") or {}
        return {"total": sub.get("total") or 0, "completed": sub.get("completed") or 0}

    def to_parent(n: dict | None) -> dict | None:
        if not n:
            return None
        key = f"{n['repository']['nameWithOwner']}#{n['number']}".lower()
        return {"key": key, "title": n["title"], "url": n["url"], "isOpen": n["state"] == "OPEN", "subIssues": sub_issues(n)}

    def to_status(n: dict | None) -> dict | None:
        if not n or not n.get("name"):
            return None
        return {"name": n["name"], "category": (n.get("category") or {}).get("key") or ""}

    def to_issue(n: dict) -> dict:
        return {
            "kind": "Issue",
            "key": f"{n['repository']['nameWithOwner']}#{n['number']}".lower(),
            "title": n["title"],
            "body": n.get("body") or "",
            "url": n["url"],
            "isOpen": n["state"] == "OPEN",
            "updatedAt": parse_time_ms(n.get("updatedAt")),
            "labels": [{"name": lb["name"], "color": lb["color"]} for lb in (n.get("labels") or {}).get("nodes") or []],
            "subIssues": sub_issues(n),
            "parent": to_parent(n.get("parent")),
            "issueStatus": to_status(n.get("status")),
            "assignees": [a["login"] for a in (n.get("assignees") or {}).get("nodes") or []],
            "prs": [to_pr(p) for p in (n.get("closedByPullRequestsReferences") or {}).get("nodes") or []],
        }

    def fetch(chunk: list[Ref]) -> None:
        body = "\n".join(
            f'r{j}: repository(owner: "{o}", name: "{r}") {{ issueOrPullRequest(number: {n}) {{'
            f" __typename ... on Issue {{ {fields} }}"
            f" ... on PullRequest {{ {pr_fields} closingIssuesReferences(first: 5) {{ nodes {{ {fields} }} }} }} }} }}"
            for j, (o, r, n) in enumerate(chunk)
        )
        try:
            answer = graphql(f"query {{ {body} }}")
            data = answer.get("data") or {}
            if answer.get("errors") and not data:  # a query GitHub rejects whole; a missing alias still leaves data
                raise RuntimeError(answer["errors"][0].get("message") or "no answer")
        except RateLimited:
            raise
        except Exception as err:  # noqa: BLE001
            errors.append(f"graphql: {err}")
            return
        for j, r in enumerate(chunk):
            node = (data.get(f"r{j}") or {}).get("issueOrPullRequest")
            if not node:
                continue
            if node["__typename"] == "Issue":
                out[key_of(r)] = to_issue(node)
            else:
                out[key_of(r)] = {"kind": "PullRequest", **to_pr(node), "closes": [to_issue(n) for n in node["closingIssuesReferences"]["nodes"]]}

    # Chunks in parallel: each takes over a second, and the recently closed issues add a couple.
    chunks = [uniq[i : i + 40] for i in range(0, len(uniq), 40)]
    if chunks:
        with ThreadPoolExecutor(min(len(chunks), 4)) as pool:
            list(pool.map(fetch, chunks))
    return out


# --- review requests -----------------------------------------------------------


def load_review_state() -> dict:
    """reviews.json: inNeeds, the keys last seen in Needs review (None before the first answer), and
    known, the last search row of each PR, kept so a PR that leaves the search can stay while reviewed."""
    empty = {"inNeeds": None, "known": {}}
    try:
        state = json.loads((CONFIG / "reviews.json").read_text())
    except FileNotFoundError, json.JSONDecodeError:
        return empty
    if not isinstance(state, dict):
        return empty
    in_needs, known = state.get("inNeeds"), state.get("known", {})
    if not (in_needs is None or (isinstance(in_needs, list) and all(isinstance(k, str) for k in in_needs))):
        return empty
    if not (isinstance(known, dict) and all(isinstance(r, dict) and r.get("key") == k for k, r in known.items())):
        return empty
    return {"inNeeds": in_needs, "known": known}


def save_review_state(state: dict) -> None:
    """Written atomically: half a file reads as empty and reseeds inNeeds."""
    write_state("reviews.json", state)


def write_state(name: str, state: dict) -> None:
    """Write CONFIG/name to a temp file and rename it over, so a reader never sees half a file."""
    CONFIG.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=CONFIG, prefix=f".{name}.")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(state, indent=2, sort_keys=True) + "\n")
        os.replace(tmp, CONFIG / name)
    except BaseException:
        with suppress(OSError):
            os.unlink(tmp)
        raise


def build_reviews(rows: list[dict], sessions: list[dict], fresh: bool, errors: list[str] | None = None) -> dict:
    """Review cards in Needs review and Approved. A PR that left the search stays, from its last known
    row, while a session on it is live or was touched within RECENT_S, as a finished issue does.
    A reviews.json that can't be saved is reported in errors, when given, rather than raised."""
    state = load_review_state()
    recent = now_ms() - RECENT_S * 1000
    in_search = {r["key"] for r in rows}

    def sessions_on(key: str) -> list[dict]:
        return sorted((s for s in sessions if key in s.get("reviews", [])), key=lambda s: -s["updatedAt"])

    kept = {k: r for k, r in state["known"].items() if k not in in_search and any(s["kind"] != "idle" or s["updatedAt"] >= recent for s in sessions_on(k))}
    if fresh:
        try:
            save_review_state({**state, "known": {**kept, **{r["key"]: r for r in rows}}})
        except OSError as err:  # review state that can't be saved must not cost the board
            if errors is None:
                raise
            errors.append(f"reviews.json: {err}")
    groups: dict[str, list[dict]] = {"needs": [], "approved": []}
    for row in [*rows, *kept.values()]:
        ss = sessions_on(row["key"])
        kinds = {s["kind"] for s in ss}
        approved = row.get("reviewDecision") == "APPROVED"
        groups["approved" if approved else "needs"].append(
            {
                **row,
                "isReview": True,
                "inSearch": row["key"] in in_search,
                "status": "Approved" if approved else "Needs review",
                "sessions": ss,
                "pastSessions": [],
                "parent": None,
                "prs": [],
                "subIssues": {"total": 0, "completed": 0},
                "isOpen": True,
                "sessionColumn": "needs" if "needs" in kinds else "working" if "working" in kinds else "idle" if ss else "backlog",
            }
        )
    for cards in groups.values():
        cards.sort(key=lambda c: -c["updatedAt"])
    return groups


def take_review_alerts(needs: list[dict]) -> list[dict]:
    """The Needs review cards from the search that were not there last time; the first answer only seeds
    the set. A PR that leaves Needs review and comes back alerts again."""
    state = load_review_state()
    current = [c for c in needs if c.get("inSearch")]
    seen = state["inNeeds"]
    save_review_state({**state, "inNeeds": [c["key"] for c in current]})
    return [] if seen is None else [c for c in current if c["key"] not in seen]


# --- board -------------------------------------------------------------------


def build_board(force: bool = False) -> dict:
    """The board. While GitHub is rate-limited (or a backoff from an earlier limit runs) it is built
    from the session files and cached GitHub data alone, without calling GitHub; sessions whose issue
    isn't cached land in Unlinked, and errors[0] says so.

    Cards marked searchOnly are finished issues that are off the board: only a search shows them.
    A card's pastSessions are the deleted or ended sessions that were on it; they place no card."""
    until = backoff_until()
    if until <= time.time():
        try:
            return _build_board(force, offline=False)
        except RateLimited:
            until = start_backoff()
    board = _build_board(False, offline=True)
    board["errors"].insert(0, f"GitHub rate limit: paused until {time.strftime('%H:%M:%S', time.localtime(until))}; showing cached GitHub data")
    board["isOffline"] = True
    return board


def cached_board() -> dict:
    """The board from the session files and cached GitHub data of any age, without calling GitHub:
    what the app draws at startup, before its first refresh answers."""
    return _build_board(False, offline=True)


def _build_board(force: bool, offline: bool) -> dict:
    errors: list[str] = []
    links = load_links()
    with ThreadPoolExecutor(5) as pool:
        f_sessions = pool.submit(read_sessions, links, errors)
        f_assigned = pool.submit(load_assigned, force, errors, offline)
        f_projects = pool.submit(load_projects, force, errors, offline)
        f_closed = pool.submit(load_closed, force, errors, offline)
        f_reviews = pool.submit(load_reviews, force, errors, offline)
        raw = f_sessions.result()
        assigned = f_assigned.result()
        project_items = f_projects.result()
        closed = f_closed.result()
        review_rows, reviews_fresh = f_reviews.result()

    issues: dict[str, dict] = {}

    def add_issue(key: str, title: str, url: str, is_open: bool, updated_at: int, is_mine: bool = False) -> None:
        prev = issues.get(key, {})
        issues[key] = {
            "title": title or prev.get("title", ""),
            "url": url or prev.get("url", ""),
            "isOpen": is_open,
            "updatedAt": max(updated_at, prev.get("updatedAt", 0)),
            "isMine": is_mine or prev.get("isMine", False),
        }

    # Closed first: an issue reopened since the closed list was cached is open in the lists below.
    for i in closed:
        add_issue(i["key"], i["title"], i["url"], False, i["closedAt"], True)
    for i in assigned:
        add_issue(f"{i['repository']['nameWithOwner']}#{i['number']}".lower(), i["title"], i["url"], True, parse_time_ms(i.get("updatedAt")), True)
    status_of: dict[str, str] = {}
    status_item: dict[str, dict] = {}  # the project item that status came from, for set_status
    unset_item: dict[str, dict] = {}  # with no status on any project, the first project the issue is on
    for it in project_items:
        if it["status"] and it["key"] not in status_of:
            status_of[it["key"]] = it["status"]
            if it.get("itemId"):
                status_item[it["key"]] = {"project": it["project"], "itemId": it["itemId"]}
        elif not it["status"] and it.get("itemId"):
            unset_item.setdefault(it["key"], {"project": it["project"], "itemId": it["itemId"]})
        if it["isBacklog"] and it["status"] != "Done":
            add_issue(it["key"], it["title"], it["url"], True, 0, True)

    session_refs = [r for _, refs in raw for r in refs] + [r for keys in links.values() for k in split_links(keys)[0] if (r := ref_from_arg(k))]
    # Issues known only from search or a project need their metadata too; one pass resolves everything.
    known_refs = [r for k in issues if (r := ref_from_arg(k))]
    infos = resolve_refs(session_refs + known_refs, errors, force, offline)
    from_sessions = {key_of(r) for r in session_refs}
    meta: dict[str, dict] = {}  # full GraphQL view of each issue, for the card metadata
    for key, info in infos.items():
        for i in [info] if info["kind"] == "Issue" else info["closes"]:
            meta[i["key"]] = i
            if key in from_sessions:
                add_issue(i["key"], i["title"], i["url"], i["isOpen"], i["updatedAt"])
            elif i["key"] in issues:
                issues[i["key"]]["isOpen"] = i["isOpen"]

    sessions = []
    for sess, refs in raw:
        found = set(sess["issues"])
        prs: dict[str, dict] = {}
        for r in refs:
            info = infos.get(key_of(r))
            if not info:
                continue
            if info["kind"] == "Issue":
                found.add(info["key"])
            else:
                found.update(c["key"] for c in info["closes"])
                prs[info["key"]] = {"key": info["key"], "url": info["url"], "state": info["state"]}
        sessions.append({**sess, "issues": sorted(found), "prs": list(prs.values())})

    past = sorted(update_history(sessions, links, errors), key=lambda s: -s["updatedAt"])
    recent = now_ms() - RECENT_S * 1000
    cards = []
    for key, iss in issues.items():
        ss = coordinator_first([s for s in sessions if key in s["issues"]])
        kinds = {s["kind"] for s in ss}
        session_column = "needs" if "needs" in kinds else "working" if "working" in kinds else "idle" if ss else "backlog"
        m = meta.get(key, {})
        status = status_of.get(key, "")
        status_column = status_column_of(status, iss["isOpen"])
        # On no configured project with a status, the issue's own status places it.
        native = None if status or not iss["isOpen"] else m.get("issueStatus")
        if native:
            status = native["name"]
            status_column = ISSUE_STATUS_COLUMN.get(native["category"]) or status_column_of(status, True)
        last_touch = max((s["updatedAt"] for s in ss), default=0)
        if session_column == "backlog" and not iss["isMine"]:
            continue
        # A finished issue stays on the board only while a session on it is live or recent; after that a search still finds it.
        search_only = status_column == "done" and session_column in ("idle", "backlog") and last_touch < recent
        prs = {p["key"]: p for p in [*m.get("prs", []), *(p for s in ss for p in s["prs"])]}
        cards.append(
            {
                "key": key,
                "url": iss["url"],
                "title": iss["title"],
                "isOpen": iss["isOpen"],
                "status": status if iss["isOpen"] else "Closed",
                "statusColumn": status_column,
                "statusItem": status_item.get(key) or unset_item.get(key),
                "statusFromIssue": bool(native),
                "sessionColumn": session_column,
                "searchOnly": search_only,
                "updatedAt": max(iss["updatedAt"], last_touch),
                "sessions": ss,
                "pastSessions": [s for s in past if key in s["issues"]],
                "prs": list(prs.values()),
                "labels": m.get("labels", []),
                "subIssues": m.get("subIssues", {"total": 0, "completed": 0}),
                "parent": m.get("parent"),
                "assignees": m.get("assignees", []),
                "body": m.get("body", ""),
            }
        )
    liveness = {"needs": 0, "working": 1}
    cards.sort(key=lambda c: (liveness.get(c["sessionColumn"], 2), -c["updatedAt"]))
    # Unlinked means on no card: no issue found, or its issue has no card (e.g. GitHub couldn't be asked). A review session is in neither.
    on_card = {c["key"] for c in cards}
    unlinked_since = now_ms() - UNLINKED_DAYS * 86_400_000
    unlinked = sorted(
        (s for s in sessions if not on_card.intersection(s["issues"]) and not s["reviews"] and (s["kind"] != "idle" or s["updatedAt"] >= unlinked_since)),
        key=lambda s: -s["updatedAt"],
    )
    return {
        "cards": cards,
        "unlinked": unlinked,
        "reviews": build_reviews(review_rows, sessions, reviews_fresh, errors),
        "reviewsFresh": reviews_fresh,
        "reviewsConfigured": bool(REVIEW_QUERY),
        "fetchedAt": now_ms(),
        "errors": errors,
        "isOffline": False,
    }


def columns(grouping: str) -> list[tuple[str, str]]:
    return STATUS_COLUMNS if grouping == "status" else SESSION_COLUMNS


def column_of(card: dict, grouping: str) -> str:
    return STATUS_BUCKET[card["statusColumn"]] if grouping == "status" else SESSION_BUCKET[card["sessionColumn"]]


def column_cards(cards: list[dict], col_id: str, grouping: str) -> list[dict]:
    """A column's cards in board order; by status, Backlog cards come after the other not-started ones."""
    members = [c for c in cards if column_of(c, grouping) == col_id]
    if grouping == "status":
        members.sort(key=lambda c: c["statusColumn"] == "backlog")
    return members


NO_PARENT = ("none", "No parent")


def parent_groups(cards: list[dict]) -> list[dict]:
    """The cards under their parent issue, in board order: {"id", "title", "parent", "cards"} per parent.

    A card that is itself the parent of another card leads that group; cards with neither come last, under No parent."""
    by_key = {c["key"]: c for c in cards}
    heads = {c["parent"]["key"]: c["parent"] for c in cards if c.get("parent")}
    groups: dict[str, dict] = {}
    loose = []
    for c in cards:
        gid = c["parent"]["key"] if c.get("parent") else c["key"] if c["key"] in heads else None
        if gid is None:
            loose.append(c)
            continue
        group = groups.setdefault(gid, {"id": gid, "title": heads[gid]["title"], "parent": heads[gid], "cards": []})
        group["cards"].append(c)
    for gid, group in groups.items():
        if gid in by_key:
            group["cards"].sort(key=lambda c: c["key"] != gid)
    return [*groups.values(), {"id": NO_PARENT[0], "title": NO_PARENT[1], "parent": None, "cards": loose}]


def groups(cards: list[dict], grouping: str) -> list[dict]:
    """Every group of a grouping with its cards: the fixed columns by status or session, one group per parent issue by parent."""
    if grouping == "parent":
        return parent_groups(cards)
    return [{"id": col_id, "title": title, "parent": None, "cards": column_cards(cards, col_id, grouping)} for col_id, title in columns(grouping)]


def parent_note(parent: dict) -> str:
    sub = parent.get("subIssues") or {}
    return parent["key"] + (f" {sub['completed']}/{sub['total']} done" if sub.get("total") else "")


def badge(card: dict) -> str:
    ss = card["sessions"]
    if not ss:
        return ""
    live = sum(1 for s in ss if s["kind"] != "idle")
    mark = {"needs": "! ", "working": "~ "}.get(card["sessionColumn"], "")
    return f"{mark}{len(ss)}s" + (f"/{live} live" if live else "")


def ago(ms: int) -> str:
    m = max(0, round((now_ms() - ms) / 60_000))
    return f"{m}m" if m < 60 else f"{round(m / 60)}h" if m < 2880 else f"{round(m / 1440)}d"


def summary(board: dict, grouping: str) -> str:
    lines = []
    on_board = [c for c in board["cards"] if not c.get("searchOnly")]
    for group in groups(on_board, grouping):
        cs = group["cards"]
        if grouping == "parent" and not cs:
            continue
        note = f" [{parent_note(group['parent'])}]" if group["parent"] else ""
        lines.append(f"## {group['title']} ({len(cs)}){note}")
        for c in cs:
            tag = badge(c) if grouping == "status" else c["status"]
            lines.append(f"- {c['key']} {c['title']}" + (f" [{tag}]" if tag else ""))
            for s in c["sessions"]:
                lines.append(f'  - {s["id"]} {s["state"]} "{s["name"]}" {ago(s["updatedAt"])}{" [coordinator]" if s.get("role") == "coordinator" else ""}')
                if s.get("status"):
                    lines.append(f"      {s['status']}")
    lines.append(f"## Unlinked sessions ({len(board['unlinked'])})")
    lines += [f'- {s["id"]} {s["state"]} "{s["name"]}" {ago(s["updatedAt"])}' for s in board["unlinked"]]
    if board["errors"]:
        lines += ["## Errors", *[f"- {e}" for e in board["errors"]]]
    return "\n".join(lines)


# --- actions -----------------------------------------------------------------

# Given the tty of a tab already attached to the session, brings that tab forward instead of opening one.
ITERM_SCRIPT = """
on run argv
  set cmd to item 1 of argv
  set ttyPath to item 2 of argv
  tell application "iTerm2"
    activate
    if ttyPath is not "" then
      repeat with w in windows
        repeat with t in tabs of w
          repeat with s in sessions of t
            if tty of s is ttyPath then
              select w
              tell t to select
              tell s to select
              return "focused"
            end if
          end repeat
        end repeat
      end repeat
    end if
    if (count of windows) = 0 then
      set s to current session of (create window with default profile)
    else
      tell current window to set t to (create tab with default profile)
      set s to current session of t
    end if
    tell s to write text cmd
    return "opened"
  end tell
end run
"""
# Ghostty (1.3 or later) takes the command as the new shell's first input and the tab name as an override.
GHOSTTY_SCRIPT = """
on run argv
  set cmd to item 1 of argv
  set tabName to item 2 of argv
  tell application "Ghostty"
    activate
    set cfg to new surface configuration
    set initial input of cfg to cmd & linefeed
    if (count of windows) = 0 then
      set t to selected tab of (new window with configuration cfg)
    else
      set t to new tab in front window with configuration cfg
    end if
    set name override of t to tabName
  end tell
end run
"""


def attached_tty(session_id: str) -> str:
    """The tty of a terminal running `claude attach <session_id>`, or "" when none does."""
    try:
        out = run(["ps", "-ax", "-o", "tty=,command="])
    except RuntimeError:
        return ""
    for line in out.splitlines():
        tty, _, command = line.strip().partition(" ")
        argv = command.split()
        if len(argv) == 3 and Path(argv[0]).name == "claude" and argv[1:] == ["attach", session_id] and tty.startswith("tty"):
            return f"/dev/{tty}"
    return ""


def attach(session_id: str, title: str = "", dry_run: bool = False, cwd: str = "") -> str:
    """Open a new tab in TERMINAL attached to the session; detaching leaves the tab's shell open.

    Returns the command the new tab runs, or "" when an iTerm2 tab already attached to the session
    was brought forward instead: that tab is found by the tty its `claude attach` runs on.

    The tab closes itself once the session is deleted: `claude attach` returns when its session is
    removed, and the shell then exits because the job directory is gone.

    The tab first moves to the session's own directory: waking a finished session starts Claude in
    the shell's directory, which in a new tab is the home directory. The tab is named with an OSC 1
    escape from its own shell, as iTerm2 does not show a name set through AppleScript, and Claude
    Code's own terminal title is switched off so the tab keeps that name. Ghostty ignores the escape
    and gets the name as a tab name override instead."""
    name = shlex.quote(title or session_id)
    cmd = f"printf '\\033]1;%s\\007' {name} && cd {shlex.quote(cwd or str(SESSION_CWD))} && CLAUDE_CODE_DISABLE_TERMINAL_TITLE=1 claude attach {session_id}; [ -d {shlex.quote(str(JOBS / session_id))} ] || exit"
    if dry_run:
        return cmd
    if TERMINAL == "ghostty":
        run(["osascript", "-e", GHOSTTY_SCRIPT, cmd, title or session_id], timeout=20)
        return cmd
    return "" if run(["osascript", "-e", ITERM_SCRIPT, cmd, attached_tty(session_id)], timeout=20).strip() == "focused" else cmd


def new_session(target: str, prompt: str = "", title: str = "", coordinator: bool = False) -> str:
    """A background session on an issue; as coordinator it runs as `coordinator_agent`, which takes the issue from research to a reviewed implementation."""
    ref = ref_from_arg(target)
    if not ref:
        raise ValueError("expected an issue URL or owner/repo#N")
    if coordinator and not COORDINATOR_AGENT:
        raise ValueError("a coordinator session needs coordinator_agent in config.toml")
    url = target if target.startswith("https://") else f"https://github.com/{ref[0]}/{ref[1]}/issues/{ref[2]}"
    if coordinator:
        sid = start_background(f"{url}\n\n{prompt}".strip(), f"coordinator {ref[1]}#{ref[2]} {title}", COORDINATOR_AGENT)
        link(sid, key_of(ref))
        return sid
    ask = prompt or "Pick up this issue: read it and its comments, then tell me where it stands and the next step."
    # Only the default prompt is shared by every session on an issue; a custom one lets Claude name the session after it.
    sid = start_background(f"{url}\n\n{ask}", "" if prompt else f"{ref[1]}#{ref[2]} {title}")
    link(sid, key_of(ref))
    return sid


def new_unlinked_session(prompt: str, name: str = "") -> str:
    """A background session on no issue; without a name Claude Code names it from the prompt."""
    if not prompt.strip():
        raise ValueError("a session on no issue needs a prompt")
    return start_background(prompt.strip(), name)


def review_prompt(url: str, custom: str = "") -> str:
    if not custom.strip():
        return f"{REVIEW_SKILL} {url}"
    return custom.strip() if url in custom else f"{custom.strip()}\n\n{url}"


def new_review_session(pr: dict, custom: str = "") -> str:
    """A background session reviewing a PR: the review agent or the review skill on its URL, or a custom prompt that gets the URL appended."""
    name = f"review {pr['key'].split('/', 1)[-1]} {pr['title']}"
    if REVIEW_AGENT and not custom.strip():
        sid = start_background(pr["url"], name, REVIEW_AGENT)
    else:
        # Only the skill line is shared by every review; a custom prompt lets Claude name the session after it.
        sid = start_background(review_prompt(pr["url"], custom), "" if custom.strip() else name)
    link_review(sid, pr["key"])
    return sid


def start_background(prompt: str, name: str = "", agent: str = "") -> str:
    argv = ["claude", "--bg", *(["--agent", agent] if agent else []), *(["--name", name.strip()[:60]] if name.strip() else []), prompt]
    out = run(argv, cwd=SESSION_CWD)
    m = re.search(r"\b[0-9a-f]{8}\b", out)
    if not m:
        raise RuntimeError(f"no session id in: {out.strip()}")
    return m[0]


def create_issue(repo: str, title: str, body: str = "", assign: bool = True) -> dict:
    """File an issue and return its card fields.

    An assigned issue is added to the assigned-issue cache, so the next refresh shows its card without
    waiting out the cache or the search index, which lags behind a new issue."""
    if not title.strip():
        raise ValueError("an issue needs a title")
    argv = ["gh", "issue", "create", "--repo", repo, "--title", title.strip(), "--body", body]
    if assign:
        argv += ["--assignee", "@me"]
    out = run(argv)
    m = URL_RE.search(out)
    if not m:
        raise RuntimeError(f"no issue URL in: {out.strip()[:200]}")
    url = m[0] if m[0].startswith("https://") else f"https://{m[0]}"
    issue = {"repository": {"nameWithOwner": f"{m[1]}/{m[2]}"}, "number": int(m[3]), "title": title.strip(), "url": url, "updatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    if assign:
        try:
            cached = json.loads((CONFIG / "assigned-cache.json").read_text())
            cached["items"] = [issue, *cached["items"]]
            (CONFIG / "assigned-cache.json").write_text(json.dumps(cached))
        except OSError, json.JSONDecodeError, KeyError, TypeError:
            pass  # no cache yet: the next refresh searches anyway
    return {"key": key_of((m[1], m[2], int(m[3]))), "url": url, "title": issue["title"]}


def status_field(project: str) -> dict:
    """The Status field of a project (owner/number): the project's id, the field's id and its options."""
    if project not in STATUS_FIELDS:
        owner, number = project.split("/")
        proj = ((graphql(STATUS_FIELD_QUERY, {"owner": owner, "number": int(number)}).get("data") or {}).get("repositoryOwner") or {}).get("projectV2") or {}
        field = proj.get("field") or {}
        if not proj.get("id") or not field.get("id") or not field.get("options"):
            raise RuntimeError(f"project {project} has no Status field")
        STATUS_FIELDS[project] = {"project": proj["id"], "field": field["id"], "options": field["options"]}
    return STATUS_FIELDS[project]


def set_status(card: dict, name: str) -> str:
    """Set a card's status, on the project its status came from, to the option of that name (case ignored).

    Returns the option's own name. The cached project list is patched, so the next refresh shows
    the change without refetching."""
    item = card.get("statusItem")
    if not item:
        raise RuntimeError(f"{card['key']} is on none of the configured projects")
    field = status_field(item["project"])
    option = next((o for o in field["options"] if o["name"].lower() == name.lower()), None)
    if not option:
        raise RuntimeError(f"project {item['project']} has no Status option {name}")
    body = graphql(SET_STATUS_MUTATION, {"project": field["project"], "item": item["itemId"], "field": field["field"], "option": option["id"]})
    if not ((body.get("data") or {}).get("updateProjectV2ItemFieldValue") or {}).get("projectV2Item"):
        STATUS_FIELDS.pop(item["project"], None)  # the options may have changed since they were read
        raise RuntimeError(f"status not changed: {(body.get('errors') or [{}])[0].get('message', 'no answer')}")
    try:
        cached = json.loads((CONFIG / "projects-cache.json").read_text())
        for it in cached["items"]:
            if it.get("itemId") == item["itemId"]:
                it["status"] = option["name"]
        (CONFIG / "projects-cache.json").write_text(json.dumps(cached))
    except OSError, json.JSONDecodeError, KeyError, TypeError:
        pass  # no cache: the next refresh fetches the projects anyway
    return option["name"]


def startable(card: dict) -> bool:
    """A card whose project status is Todo or Backlog, on a project item a session start can move to In Progress."""
    return card.get("status") in NOT_STARTED and bool(card.get("statusItem")) and not card.get("statusFromIssue")


def start_progress(card: dict) -> bool:
    """Move a card whose status is Todo or Backlog to In Progress, on the project its status came from.

    False when there is nothing to move: another status, a status from the issue itself, or no project item recorded for it."""
    if not startable(card):
        return False
    set_status(card, "In Progress")
    return True


def resume_session(needle: str) -> dict:
    """Bring a deleted or ended session back as a background session, and return its history record.

    `claude --bg --resume` continues the conversation under the same id; it runs in the session's own
    directory, where Claude Code keeps the conversation. The issues the session was on are linked
    again, since deleting it dropped its manual links. A session that is still listed is left alone."""
    history = load_history()
    n = needle.lower()
    found = [r for r in history.values() if r.get("sessionId") and (n in (r["id"], r["sessionId"]) or n == r["name"].lower())]
    found = found or [r for r in history.values() if r.get("sessionId") and (r["id"].startswith(n) or n in r["name"].lower())]
    if len(found) != 1:
        raise ValueError(f'"{needle}" matches {", ".join(r["id"] for r in found) or "no recorded session"}; use an exact id')
    rec = found[0]
    if (JOBS / rec["id"]).is_dir():
        return rec
    cwd = Path(rec["cwd"]) if rec["cwd"] and Path(rec["cwd"]).is_dir() else SESSION_CWD
    named = ["--name", rec["name"][:60]] if rec["name"] != rec["id"] else []
    out = run(["claude", "--bg", *named, "--resume", rec["sessionId"]], cwd=cwd)
    m = re.search(r"\b[0-9a-f]{8}\b", out)
    if not m:
        raise RuntimeError(f"no session id in: {out.strip()}")
    for key in rec["issues"]:
        link(m[0], key)
    forget_dispatched(m[0])  # a resumed session is yours: dispatch's cleanup must not delete it under the same id
    return {**rec, "id": m[0], "cwd": str(cwd)}


def stop_session(session_id: str) -> str:
    """Stop a background session; its conversation is kept and attaching resumes it."""
    return run(["claude", "stop", session_id], timeout=30).strip()


def delete_session(session_id: str, forget: bool = True) -> str:
    """Delete a background session and its worktree, and drop its manual links and, unless forget is False (dispatch's own
    cleanup, which holds the dispatch lock), its dispatch record.

    A session no board build has recorded yet (one deleting itself) is recorded first from its job
    file and manual links, so its card still lists it for resuming.

    claude rm refuses a worktree with unpushed commits; its message, raised here, names the flag that discards them."""
    links = load_links()
    history = load_history()
    if session_id not in history and links.get(session_id):
        with suppress(OSError, json.JSONDecodeError):
            st = json.loads((JOBS / session_id / "state.json").read_text())
            when = parse_time_ms(st.get("updatedAt") or st.get("createdAt"))
            history[session_id] = history_record({"id": session_id, "sessionId": st.get("sessionId"), "name": st.get("name"), "cwd": st.get("cwd"), "issues": links[session_id], "updatedAt": when})
            save_history(history)
    unlink(session_id, None)  # before the delete: a session deleting itself does not outlive `claude rm`
    if forget:
        forget_dispatched(session_id)
    try:
        return run(["claude", "rm", session_id], timeout=60).strip()
    except Exception:
        save_links(links)
        raise


def link(session_id: str, issue_key: str) -> None:
    links = load_links()
    links[session_id] = sorted({*links.get(session_id, []), issue_key})
    save_links(links)


def link_review(session_id: str, pr_key: str) -> None:
    link(session_id, REVIEW_PREFIX + pr_key)


def unlink(session_id: str, issue_key: str | None) -> None:
    links = load_links()
    kept = [k for k in links.get(session_id, []) if issue_key and k != issue_key]
    if kept:
        links[session_id] = kept
    else:
        links.pop(session_id, None)
    save_links(links)


def resolve_session(needle: str) -> dict:
    matches = find_sessions([s for s, _ in read_sessions(load_links(), [])], needle)
    if len(matches) != 1:
        ids = ", ".join(s["id"] for s in matches) or "none"
        raise ValueError(f'"{needle}" matches {ids}; use an exact id')
    return matches[0]


# --- dispatch: sessions started by themselves -------------------------------------


def cache_is_current(name: str, ttl: float) -> bool:
    """Whether GitHub answered for this list recently enough that what is missing from it is really gone or not yet there."""
    try:
        return time.time() - json.loads((CONFIG / name).read_text())["at"] < 2 * ttl + 60
    except FileNotFoundError, json.JSONDecodeError, KeyError, TypeError:
        return False


def load_dispatch_state() -> dict:
    """dispatch.json: per kind, the keys dispatch has already seen; None until the kind's first run, which only records what is there.
    sessions: the review sessions dispatch started, by id, as {"key", "url", "query", "startedAt", "leftAt", "checkedAt"} (and "failed"
    once claude rm refused); a record that does not read as one is left out, so cleanup never deletes a session it did not start."""
    try:
        state = json.loads((CONFIG / "dispatch.json").read_text())
    except FileNotFoundError, json.JSONDecodeError:
        state = {}
    state = state if isinstance(state, dict) else {}
    out = {kind: state.get(kind) if isinstance(state.get(kind), list) else None for kind in ("reviews", "issues")}
    sessions = state.get("sessions") if isinstance(state.get("sessions"), dict) else {}
    out["sessions"] = {
        sid: r
        for sid, r in sessions.items()
        if re.fullmatch(r"[0-9a-f]{8}", sid)
        and isinstance(r, dict)
        and isinstance(r.get("key"), str)
        and isinstance(r.get("query"), str)
        and all(r.get(k) is None or (isinstance(r[k], (int, float)) and not isinstance(r[k], bool)) for k in ("leftAt", "checkedAt"))
    }
    return out


def forget_dispatched(session_id: str) -> None:
    """Drop dispatch's record of a session deleted or resumed by hand, leaving the other records as they are; nothing to read is nothing to do."""
    if not (CONFIG / "dispatch.json").exists():
        return
    with (CONFIG / "dispatch.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            state = json.loads((CONFIG / "dispatch.json").read_text())
        except FileNotFoundError, json.JSONDecodeError:
            return
        if isinstance(state, dict) and isinstance(state.get("sessions"), dict) and session_id in state["sessions"]:
            del state["sessions"][session_id]
            write_state("dispatch.json", state)


def clean_up_reviews(state: dict, board: dict, room: int, dry_run: bool = False) -> list[dict]:
    """Delete the review sessions dispatch started once their PR has been out of the review search (Needs review and Approved)
    for REVIEW_CLEANUP_HOURS, at most room of them; returns them as {"kind": "delete", "key", "title", "id" or "error"}.

    A record whose job is gone is dropped. The wait starts again when the record was found under another review_query, or when
    no run looked at it for CLEANUP_GAP_S, since the PR may have come back meanwhile. A session that is working, no longer linked
    to its PR, whose own prompt or name is not that of a review of the PR, or that claude rm refused once is left alone; so is a
    record without the PR's url. A dry run changes nothing."""
    records = state["sessions"]
    cards = [*board["reviews"]["needs"], *board["reviews"]["approved"]]
    in_search = {c["key"] for c in cards if c.get("inSearch")}
    titles = {c["key"]: c.get("title", "") for c in cards}
    links = load_links()
    now = now_ms()
    done: list[dict] = []
    for sid, rec in sorted(records.items()):
        try:
            job = json.loads((JOBS / sid / "state.json").read_text())
        except FileNotFoundError:
            if not dry_run:
                records.pop(sid)
            continue
        except OSError, json.JSONDecodeError:
            continue
        checked = rec.get("checkedAt")
        if not dry_run:
            rec["checkedAt"] = now
        if rec["query"] != REVIEW_QUERY or rec["key"] in in_search:
            if not dry_run:
                rec.update(query=REVIEW_QUERY, leftAt=None)
            continue
        if rec.get("leftAt") is None or checked is None or now - checked > CLEANUP_GAP_S * 1000:
            if not dry_run:
                rec["leftAt"] = now
            continue
        job = job if isinstance(job, dict) else {}
        job_state, intent, name, url = job.get("state"), job.get("intent"), job.get("name"), rec.get("url")
        if now - rec["leftAt"] < REVIEW_CLEANUP_HOURS * 3_600_000 or rec.get("failed") or not isinstance(job_state, str) or kind_of(job_state) == "working":
            continue
        if not (isinstance(url, str) and url and isinstance(intent, str) and url in intent and isinstance(name, str) and name.startswith("review ")):
            continue
        if REVIEW_PREFIX + rec["key"] not in (links.get(sid) or []) or len(done) >= room:
            continue
        entry = {"kind": "delete", "key": rec["key"], "title": titles.get(rec["key"], ""), "id": sid}
        if not dry_run:
            try:
                delete_session(sid, forget=False)
                records.pop(sid)
            except Exception as err:  # noqa: BLE001 - a refusal (unpushed commits) is the user's to resolve; never retried
                rec["failed"] = True
                entry["error"] = str(err)
        done.append(entry)
    return done


def dispatch(board: dict, dry_run: bool = False) -> list[dict]:
    """Start a review session on each PR that newly needs my review (auto_review) and a coordinator session on each
    issue newly assigned to me (auto_coordinate); returns what was started as {"kind", "key", "title", "id" or "error"}, followed by
    the review sessions it deleted (clean_up_reviews, while auto_review and review_cleanup are on).

    Only arrivals count: a kind's first run records what is there and starts nothing, and a kind that is switched off
    forgets its record, so switching it on again starts from the then current lists. An arrival that already has a
    session, live or deleted, is left alone, and so is an issue whose parent has a coordinator session. At most DISPATCH_MAX sessions start or are deleted per run; the rest wait for the next.
    A list GitHub has not answered for lately is skipped. A lock keeps two runs (the app and a timer) from starting twice."""
    if board.get("isOffline") or not (AUTO_REVIEW or AUTO_COORDINATE or (CONFIG / "dispatch.json").exists()):
        return []
    CONFIG.mkdir(parents=True, exist_ok=True)
    with (CONFIG / "dispatch.lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return []
        state = load_dispatch_state()
        assigned = set()
        with suppress(FileNotFoundError, json.JSONDecodeError, KeyError, TypeError):
            assigned = {f"{i['repository']['nameWithOwner']}#{i['number']}".lower() for i in json.loads((CONFIG / "assigned-cache.json").read_text())["items"]}
        reviews_current = cache_is_current("reviews-cache.json", REVIEWS_TTL_S)
        # A sub-issue of an issue that has a coordinator, live or deleted, is that coordinator's to break down: it gets none of its own.
        roles = session_roles()
        coordinated = {
            c["key"] for c in board["cards"] if any(s.get("role") == "coordinator" or roles.get(s.get("sessionId") or "") == "coordinator" for s in [*c["sessions"], *(c.get("pastSessions") or [])])
        }
        issues = sorted(
            (c for c in board["cards"] if c["key"] in assigned and c["isOpen"]), key=lambda c: bool(c.get("parent"))
        )  # parents first, so a child that arrives with its parent is left to it
        kinds = [
            ("reviews", AUTO_REVIEW, reviews_current, [c for c in board["reviews"]["needs"] if c.get("inSearch")]),
            ("issues", AUTO_COORDINATE, cache_is_current("assigned-cache.json", ASSIGNED_TTL_S), issues),
        ]
        started: list[dict] = []
        new_records: dict[str, dict] = {}  # recorded after the cleanup, which must not take a job that is still being written for gone
        for kind, enabled, current, cards in kinds:
            if not enabled:
                state[kind] = None
                continue
            if not current:
                continue
            if state[kind] is None:
                state[kind] = sorted(c["key"] for c in cards)
                continue
            seen = set(state[kind])
            for card in cards:
                if card["key"] in seen:
                    continue
                if card["sessions"] or card.get("pastSessions") or (kind == "issues" and (card.get("parent") or {}).get("key") in coordinated):
                    seen.add(card["key"])
                    continue
                if len(started) >= DISPATCH_MAX:
                    break
                entry = {"kind": "review" if kind == "reviews" else "coordinator", "key": card["key"], "title": card["title"]}
                if not dry_run:
                    try:
                        entry["id"] = new_review_session(card) if kind == "reviews" else new_session(card["url"], "", card["title"], coordinator=True)
                    except Exception as err:  # noqa: BLE001 - one failed start must not cost the others, nor repeat every run
                        entry["error"] = str(err)
                    else:
                        if kind == "reviews":
                            new_records[entry["id"]] = {"key": card["key"], "url": card["url"], "query": REVIEW_QUERY, "startedAt": now_ms(), "leftAt": None}
                    seen.add(card["key"])
                if kind == "issues" and "error" not in entry:
                    coordinated.add(card["key"])
                started.append(entry)
            state[kind] = sorted(seen)
        if AUTO_REVIEW and REVIEW_CLEANUP and reviews_current:
            started += clean_up_reviews(state, board, DISPATCH_MAX - len(started), dry_run)
        state["sessions"].update(new_records)
        if not dry_run:
            write_state("dispatch.json", state)
        return started


def dispatch_text(started: list[dict], dry_run: bool = False) -> str:
    lines = []
    for e in started:
        if e["kind"] == "delete":
            what = f"{e['id']}: review session on {e['key']}"
            lines.append(f"Could not delete {what}: {e['error']}" if "error" in e else f"Would delete {what}" if dry_run else f"Deleted {what}")
            continue
        what = f"{e['kind']} session on {e['key']} ({e['title']})"
        lines.append(f"Could not start a {what}: {e['error']}" if "error" in e else f"Would start a {what}" if dry_run else f"Started {e['id']}: {what}")
    return "\n".join(lines)


# --- gate: what a review or coordinator session may not run ----------------------

GH_WRITE = r"\bgh\s+(?:pr|issue)\s+(?:review|merge|comment|ready|close|reopen|edit|create|delete|lock|unlock|transfer|pin|unpin|develop|update-branch|revert)\b"
GIT_PUSH = r"\bgit((?:\s+-[cC]\s+\S+|\s+--?[\w-]+(?:=\S+)?)*)\s+push\b(.*)"
GH_API_WRITE = [
    r"\bgh\s+api\b(?=.*\bmutation\b)",
    r"\bgh\s+api\b(?!\s+graphql\b)(?=.*\s(?:-X|--method)[\s=]*(?!GET\b)\w)",
    r"\bgh\s+api\b(?!\s+graphql\b)(?!.*\s(?:-X|--method)[\s=]*GET\b)(?=.*\s(?:-f|-F|--field|--raw-field|--input)\b)",
]
GATE_DENY = {
    # A review ends as a recommendation in the session: nothing is written to GitHub or pushed.
    "review": [
        (GH_WRITE, "a review session writes nothing to GitHub"),
        (GIT_PUSH, "a review session pushes nothing"),
        *((pattern, "a review session writes nothing to GitHub") for pattern in GH_API_WRITE),
    ],
    # A coordinator's implementers push and open draft PRs; approving, merging and un-drafting stay with the user.
    "coordinator": [
        (r"\bgh\s+pr\s+(?:review|merge|ready)\b", "reviewing, merging and marking a PR ready are the user's"),
        (
            r"\bgh\s+api\b.*(?:pulls/\d+/(?:merge|reviews)\b|\b(?:mergePullRequest|markPullRequestReadyForReview|addPullRequestReview|submitPullRequestReview)\b)",
            "reviewing, merging and marking a PR ready are the user's",
        ),
    ],
}
# The gate drops the body of a heredoc that `cat` or `tee` writes to a file, unless its delimiter is unquoted and the body
# holds `$(` or a backtick, which bash runs; one fed to a program (`bash <<EOF`, `| sh`) keeps it.
HEREDOC_FILE = re.compile(r"(\b(cat|tee)\b([^\n|;&<]*)<<-?[ \t]*(['\"]?)(\w+)\4([^\n|]*)\n)((?:.*?\n)?)[ \t]*\5[ \t]*(?=\n|$)", re.DOTALL)


def drop_heredoc_file(m: re.Match) -> str:
    """A HEREDOC_FILE match without the body bash only writes to a file, or the whole match when bash may run part of it."""
    if not (m[2] == "tee" or ">" in m[3] + m[6]) or not m[4] and ("$(" in m[7] or "`" in m[7]):
        return m[0]
    return m[1]


def gate_role(agent_type: str) -> str:
    """The role of an agent, by its name with the plugin scope dropped; config.toml's review_agent and coordinator_agent count beside the plugin's own."""
    name = agent_type.rsplit(":", 1)[-1]
    named = {REVIEW_AGENT.rsplit(":", 1)[-1]: "review", COORDINATOR_AGENT.rsplit(":", 1)[-1]: "coordinator"}
    return GATED_AGENTS.get(name) or named.get(name, "") if name else ""


def gate(event: dict) -> dict | None:
    """Answer a Claude Code hook: record the role of a session started as a gated agent, and deny the commands its role rules out.

    Subagents report their own agent type, not the session's, so the session's role is kept by session id in
    CONFIG/roles and applies to every agent in it; a subagent with a role of its own is held to both."""
    sid = re.sub(r"[^\w-]", "", str(event.get("session_id") or ""))
    own = gate_role(str(event.get("agent_type") or ""))
    marker = CONFIG / "roles" / sid if sid else None
    session_role = ""
    if marker:
        try:
            session_role = marker.read_text().strip()
        except FileNotFoundError:
            if own and not event.get("agent_id"):
                marker.parent.mkdir(parents=True, exist_ok=True)
                marker.write_text(own + "\n")
                session_role = own
    roles = [r for r in dict.fromkeys((own, session_role)) if r]
    if event.get("hook_event_name") == "PostToolUse" and event.get("tool_name") == "AskUserQuestion" and "coordinator" in roles and sid:
        record_approval(sid, event)
        return None
    if event.get("hook_event_name") != "PreToolUse" or event.get("tool_name") != "Bash":
        return None
    command = str((event.get("tool_input") or {}).get("command") or "")
    command = HEREDOC_FILE.sub(drop_heredoc_file, command)
    for role in (r for r in roles if r in GATE_DENY):
        for pattern, why in GATE_DENY[role]:
            if re.search(pattern, command, re.DOTALL):
                return gate_deny(f"{why}. Give the user the command to run instead")
    if "coordinator" in roles:
        approved = load_approvals(sid)
        for need in write_targets(command, str(event.get("cwd") or "")):
            if not need:
                return gate_deny("cannot tell which repository this command writes to; name it with --repo or run it in the repository's checkout")
            if need not in approved and not (need == "*" and approved):
                scope = "any repository" if need == "*" else need
                return gate_deny(
                    f"no approved step covers {scope}. Ask the user with AskUserQuestion: put 'Repos: {'owner/repo' if need == '*' else need}' in the question "
                    "and an option whose label starts with 'Approve'; or give the user the command to run instead"
                )
    return None


def gate_deny(reason: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": f"tavla gate: {reason}."}}


# A coordinator session writes to GitHub only in a repository the user approved: an AskUserQuestion answer whose label
# starts with "Approve", to a question naming the repositories on a "Repos:" line. Only the answer the tool returns counts.
APPROVE_ANSWER = re.compile(r"\s*approve\b", re.IGNORECASE)
APPROVE_SCOPE = re.compile(r"\brepos?:\s*([\w.-]+/[\w.-]+(?:\s*,\s*[\w.-]+/[\w.-]+)*)", re.IGNORECASE)


def load_approvals(sid: str) -> set[str]:
    try:
        return set(json.loads((CONFIG / "approvals" / f"{sid}.json").read_text()).get("repos") or [])
    except FileNotFoundError, ValueError, AttributeError:
        return set()


def record_approval(sid: str, event: dict) -> None:
    response = event.get("tool_response")
    answers = response.get("answers") if isinstance(response, dict) else None
    if not isinstance(answers, dict):
        return
    repos = set()
    for q in (event.get("tool_input") or {}).get("questions") or []:
        text = str(q.get("question") or "") if isinstance(q, dict) else ""
        if APPROVE_ANSWER.match(str(answers.get(text) or "")):
            for m in APPROVE_SCOPE.finditer(text):
                repos |= {r.strip().lower() for r in m.group(1).split(",")}
    if repos - (approved := load_approvals(sid)):
        path = CONFIG / "approvals" / f"{sid}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"repos": sorted(approved | repos)}, indent=2) + "\n")


def repo_of(where: str, remote: str = "origin") -> str:
    """owner/repo of a GitHub remote, given as a URL or by name in the checkout at `where`; "" when it can't be told."""
    url = remote
    if not re.search(r"github\.com[:/]", remote):
        try:
            url = run(["git", "-C", where, "remote", "get-url", remote], timeout=5).strip()
        except RuntimeError, OSError, subprocess.TimeoutExpired:
            return ""
    m = re.search(r"github\.com[:/]([\w.-]+)/([\w.-]+?)(?:\.git)?/?$", url)
    return f"{m[1]}/{m[2]}".lower() if m else ""


def write_targets(command: str, cwd: str) -> list[str]:
    """The repositories each GitHub write in a shell command goes to: owner/repo, "*" for a write no repository scopes
    (a GraphQL mutation), "" when it can't be told. A `cd` earlier in the command moves where the next part runs."""
    targets = []
    for part in re.split(r"&&|\|\||;|\n", command):
        if m := re.match(r"\s*cd\s+(['\"]?)([^'\"\s]+)\1\s*$", part):
            cwd = str(Path(cwd or ".", os.path.expanduser(m[2])))
        elif m := re.search(GIT_PUSH, part):
            where = re.search(r"-C\s+(['\"]?)([^'\"\s]+)\1", m[1])
            remote = next((t for t in m[2].split() if not t.startswith("-")), "origin")
            targets.append(repo_of(str(Path(cwd or ".", os.path.expanduser(where[2]))) if where else cwd or ".", remote))
        elif re.search(GH_WRITE, part) or any(re.search(p, part, re.DOTALL) for p in GH_API_WRITE):
            flag = re.search(r"(?:-R|--repo)[\s=]+['\"]?([\w.-]+/[\w.-]+)", part)
            path = re.search(r"\brepos/([\w.-]+/[\w.-]+?)(?=[/\s'\"?]|$)", part)
            if named := flag or path:
                targets.append(named[1].lower())
            elif re.search(r"\bgh\s+api\b", part):
                targets.append("*")
            else:
                targets.append(repo_of(cwd or "."))
    return targets


def own_session() -> dict:
    """The session this process runs inside, from the environment Claude Code gives its tools."""
    job, sid = os.environ.get("CLAUDE_JOB_DIR", ""), os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    if not job and not sid:
        raise ValueError("--self works only inside a Claude Code session")
    return {"id": Path(job).name if job else sid[:8], "sessionId": sid, "name": "this session", "isInteractive": not job}


def main(argv: list[str] | None = None) -> int:
    try:
        load_config()
    except ValueError as err:
        print(f"error: {err}", file=sys.stderr)
        return 1
    ap = argparse.ArgumentParser(prog="tavla", description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("json", help="print the board as JSON")
    p.add_argument("--force", action="store_true", help="bypass the project status cache")
    p = sub.add_parser("dump", help="print the board as text")
    p.add_argument("--group", choices=["status", "session", "parent"], default="status")
    p.add_argument("--force", action="store_true")
    p = sub.add_parser("attach", help="attach to a session in a new terminal tab")
    p.add_argument("session")
    p.add_argument("--dry-run", action="store_true")
    p = sub.add_parser("new", help="start a background session on an issue")
    p.add_argument("issue")
    p.add_argument("prompt", nargs="*")
    p.add_argument("--coordinator", action="store_true", help="run it as coordinator_agent from config.toml")
    p = sub.add_parser("dispatch", help="start sessions on new review requests and newly assigned issues, as auto_review and auto_coordinate in config.toml say")
    p.add_argument("--dry-run", action="store_true", help="say what would start; start and record nothing")
    sub.add_parser("gate", help="Claude Code hook: hold review and coordinator sessions to their role (reads the hook input on stdin)")
    p = sub.add_parser("start", help="start a background session on no issue")
    p.add_argument("prompt", nargs="+")
    p.add_argument("--name", default="")
    p = sub.add_parser("create", help="create an issue assigned to me")
    p.add_argument("title")
    p.add_argument("--repo", default=ISSUE_REPOS[0][0] if ISSUE_REPOS else None, help="owner/repo; defaults to the first issue_repos entry in config.toml")
    p.add_argument("--body", default="")
    p = sub.add_parser("resume", help="bring a deleted session back as a background session, under the same id")
    p.add_argument("session")
    p = sub.add_parser("stop", help="stop a background session, keeping its conversation")
    p.add_argument("session")
    p = sub.add_parser("rm", help="delete a background session and its worktree")
    p.add_argument("session", nargs="?")
    p.add_argument("--self", dest="own", action="store_true", help="the session this command runs inside")
    p = sub.add_parser("link", help="link a session to an issue")
    p.add_argument("target", nargs="*", metavar="session|issue", help="<session> <issue>, or with --self only <issue>")
    p.add_argument("--self", dest="own", action="store_true", help="the session this command runs inside")
    p = sub.add_parser("status", help="set the one-line status a session shows on the board")
    p.add_argument("text", nargs="*", help="the status; none clears it")
    p.add_argument("--self", dest="own", action="store_true", help="the session this command runs inside")
    p = sub.add_parser("unlink", help="remove manual links")
    p.add_argument("session")
    p.add_argument("issue", nargs="?")
    a = ap.parse_args(argv)

    try:
        if a.cmd == "json":
            print(json.dumps(build_board(a.force)))
        elif a.cmd == "dump":
            print(summary(build_board(a.force), a.group))
        elif a.cmd == "attach":
            s = resolve_session(a.session)
            if s["isInteractive"]:
                raise ValueError(f"{s['id']} is an interactive session running in its own terminal; only background sessions attach")
            print(attach(s["id"], s["name"], a.dry_run, s["cwd"]) or f"switched to the tab already attached to {s['id']}")
        elif a.cmd == "new":
            print(new_session(a.issue, " ".join(a.prompt), coordinator=a.coordinator))
        elif a.cmd == "status":
            if not a.own:
                raise ValueError("expected --self [text]: a session reports its own status")
            s = own_session()
            set_session_status(s["id"], " ".join(a.text))
            print(f"Status of {s['id']} {'set' if a.text else 'cleared'}.")
        elif a.cmd == "dispatch":
            if not (AUTO_REVIEW or AUTO_COORDINATE):
                raise ValueError("nothing to dispatch: set auto_review or auto_coordinate in config.toml")
            text = dispatch_text(dispatch(build_board(), a.dry_run), a.dry_run)
            if text:
                print(text)
        elif a.cmd == "gate":
            answer = gate(json.loads(sys.stdin.read() or "{}"))
            if answer:
                print(json.dumps(answer))
        elif a.cmd == "start":
            print(new_unlinked_session(" ".join(a.prompt), a.name))
        elif a.cmd == "create":
            if not a.repo:
                raise ValueError("no --repo given and no issue_repos in config.toml")
            print(create_issue(a.repo, a.title, a.body)["url"])
        elif a.cmd == "resume":
            rec = resume_session(a.session)
            print(f'Resumed {rec["id"]} ("{rec["name"]}"); tavla attach {rec["id"]} opens it.')
        elif a.cmd in ("stop", "rm"):
            own = getattr(a, "own", False)
            if own == bool(a.session):
                raise ValueError("give a session or --self")
            s = own_session() if own else resolve_session(a.session)
            if s["isInteractive"]:
                raise ValueError(f"{s['id']} is an interactive session running in its own terminal; only background sessions stop or delete")
            print(stop_session(s["id"]) if a.cmd == "stop" else delete_session(s["id"]))
        elif a.cmd == "link":
            if len(a.target) != (1 if a.own else 2):
                raise ValueError("expected --self <issue>" if a.own else "expected <session> <issue>")
            s, ref = own_session() if a.own else resolve_session(a.target[0]), ref_from_arg(a.target[-1])
            if not ref:
                raise ValueError("expected an issue URL or owner/repo#N")
            link(s["id"], key_of(ref))
            print(f'Linked {s["id"]} ("{s["name"]}") to {key_of(ref)}.')
        elif a.cmd == "unlink":
            s, ref = resolve_session(a.session), ref_from_arg(a.issue or "")
            unlink(s["id"], key_of(ref) if ref else None)
            print(f"Removed manual links from {s['id']}. Links from its first prompt or PRs stay.")
    except (ValueError, RuntimeError) as err:
        print(f"error: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
