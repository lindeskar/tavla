# Tavla

Issues in. Code out.

A terminal app to manage agent sessions: GitHub issues on a kanban board, each card listing the Claude Code sessions working on it. *Tavla* is Swedish for board.

## Requirements

- macOS with [iTerm2](https://iterm2.com) or [Ghostty](https://ghostty.org) 1.3 or later: attaching to a session opens a new tab there.
- [Claude Code](https://claude.com/claude-code) as `claude` on `PATH`, a version with background sessions (`claude --bg`, `claude agents`).
- [GitHub CLI](https://cli.github.com) as `gh`, signed in with the `project` scope so it can read and set project status: `gh auth refresh -s project`.
- [uv](https://docs.astral.sh/uv/) to install it.

## Install

```sh
uv tool install git+https://github.com/lindeskar/tavla
```

`uv tool upgrade tavla` updates it and `uv tool uninstall tavla` removes it. To run from a clone instead, so that a `git pull` takes effect without reinstalling:

```sh
git clone https://github.com/lindeskar/tavla
uv tool install --editable ./tavla
```

uv puts the command in `~/.local/bin`; if that is not on `PATH`, `uv tool update-shell` adds it.

## Configure

Tavla works without configuration: the board then shows the open issues assigned to you and any issue a session links to, all under Todo. `~/.config/tavla/config.toml` adds the rest:

```toml
# Where new sessions start. Default: the directory tavla was started in.
session_dir = "~/Code/my-notes"

# "tavla" (the default) or any built-in Textual theme, e.g. "nord" or "textual-light".
theme = "tavla"

# Where attaching opens its tab: "iterm2" or "ghostty". Default: "ghostty" when tavla
# runs inside Ghostty (TERM_PROGRAM), otherwise "iterm2".
terminal = "ghostty"

# Days a finished session on no issue stays listed under Unlinked. Default: 10.
unlinked_days = 10

# The PRs waiting on your review: one GitHub search (is:pr is added when missing). Empty
# by default, which leaves the review queue off.
review_query = "is:open draft:false archived:false review-requested:@me -author:octocat-bot[bot]"

# The slash command a review session starts with, followed by the PR URL. Default: "/code-review".
review_skill = "/code-review"

# The agent a review session runs as, in place of review_skill. Empty by default. The
# plugin's own review agent is "tavla:pr-reviewer" (see "Claude Code plugin").
review_agent = "tavla:pr-reviewer"

# The agent a coordinator session on an issue runs as. Empty by default, which leaves
# coordinator sessions off. The plugin's own is "tavla:issue-coordinator".
coordinator_agent = "tavla:issue-coordinator"

# Start a session by itself on each PR that newly needs your review (needs review_query)
# and on each issue newly assigned to you (needs coordinator_agent). Both false by default.
auto_review = true
auto_coordinate = true

# The most sessions one dispatch run starts or deletes; the rest wait for the next run. Default: 3.
dispatch_max = 3

# Delete a review session that auto_review started once its PR has been out of the
# review search for review_cleanup_hours. Default: true, after 24 hours.
review_cleanup = true
review_cleanup_hours = 24

# Rows of the detail row under the board, 7 to 60. Default: 14.
detail_height = 14

# What the detail row's left box shows: "description" (the issue body, the default),
# "status" (what the card's sessions reported with tavla status --self, newest first)
# or "off" (no left box: the sessions list takes the full width).
detail_left = "description"

# GitHub Projects whose Status field places a card in a column, in precedence order:
# the first project that holds the issue wins. The non-Done items of a project marked
# `backlog = true` become cards even when they are not assigned to you.
[[projects]]
owner = "octocat"       # user or organization
number = 1
backlog = true

[[projects]]
owner = "octo-org"
number = 12

# Repositories the new-issue dialog (`i`) and `tavla create` file issues in; the first is the default.
[[issue_repos]]
repo = "octocat/todo"
label = "Personal"

[[issue_repos]]
repo = "octo-org/tracker"
label = "Team"
```

A project's Status options are matched by name, ignoring case: Backlog, Todo or Ready, In Progress or In Review, Blocked, and Done. Any other status counts as Todo, and a closed issue as Done. An open issue with no status on any of these projects is placed by GitHub's own issue status, when it has one: a Backlog category goes to Backlog, Planned to Todo and Started to In Progress, and the card shows the status's name.

Set `TAVLA_HOME` to keep the config file and the local state in another directory.

## Terminal app

```sh
tavla
```

While it runs, the terminal tab is named "Tavla"; the previous name comes back on exit.

| Key | Does |
|---|---|
| arrows / tab | Move between cards and columns (in the list view, tab jumps between groups) |
| `home` / `end` | Jump to the first / last card in a column, row in the list view, or session in the sessions panel |
| `/` | Search: filters the board and the list as you type. Every word must appear in an issue's title, `repo#N`, status, labels, parent issue (its title or `repo#N`) or session names (an unlinked session's name, id or refs), ignoring case. A search also finds finished issues that are off the board: yours closed in the last 30 days, and older ones a session still links to. They show in Done (or by their session state) while the filter is on, and every key works on them, so `n` starts a follow-up session. `enter` moves to the first match and keeps the filter on; `esc` in the box clears it. The status line shows how many issues match |
| `enter` | On a card: focus its sessions. On a session: attach in a new terminal tab, or in iTerm2 switch to the tab already attached to it. On a deleted session (under the `Deleted` divider in the sessions panel): resume it as a background session under the same id, put it back on its issue, and attach |
| `n` | New background session on the selected issue (asks for an optional prompt). On a Todo or Backlog issue the box also offers to move it to In Progress on the project its status comes from: ticked by default for Todo, unticked for Backlog. With `coordinator_agent` in the config file, a checkbox, unticked by default, starts the session as that agent instead (`claude --bg --agent`), named `coordinator repo#N title`; the prompt is then an optional note to it. A checkbox at the bottom, unticked by default, attaches to the new session in a new terminal tab. With no issue card selected (an unlinked session, or nothing) it does what `N` does. On a PR card in the review view it starts a review session instead: choose between running `review_skill` (default `/code-review`) on the PR's URL, or `review_agent` on it when that is set, or a custom prompt (the URL is appended when the prompt lacks it), with the same attach checkbox; the session shows on that PR's card |
| `N` | New background session on no issue: asks for a prompt (required), lets Claude Code name the session, and it shows under Unlinked. The same attach checkbox as `n` |
| `i` | New issue: pick one of the `issue_repos` from the config file (the first is the default), a title and an optional body; `enter` in the title or `ctrl+s` creates it. Then asks for an optional prompt to start a session on it and attach (`esc` skips) |
| `u` | Update the selected issue's status: lists the Status options of the project its status comes from, the current one highlighted. A number key picks an option at once, or move to one and press `enter`; `esc` cancels. An issue with no status takes one on the first project it is on; a closed issue, or one on none of the `projects`, has no status to change |
| `l` / `U` | Link the selected session to an issue / remove its manual links |
| `ctrl+x` | Stop or delete the selected session: `s` stops it (`claude stop`; the conversation is kept and attaching resumes it), `d` deletes it and its worktree (`claude rm`, which refuses while the worktree has unpushed commits) and drops its manual links (the card keeps it under `Deleted`, where `enter` resumes it), `esc` cancels. Acts on the highlighted row in the sessions panel, an unlinked session, or a card's only session; interactive sessions are stopped in their own terminal |
| `h` | Hide the selected issue from the board and the list, or unhide it. Kept locally in `~/.config/tavla/hidden.json` |
| `H` | Show or leave out hidden issues (left out at every start). Shown, a hidden card is dimmed and tagged `⊘ hidden`; the status line counts the hidden issues |
| `o` | Open the issue in the browser |
| `g` | Group by issue status or by session state; the list view adds a third grouping, by parent issue |
| `v` | Switch between the board (columns) and a grouped list. Leaving the list while it is grouped by parent issue puts the board back on issue status. In the review view it switches the PRs between cards and a list grouped under Needs review and Approved, one PR per line with Repo, Author, Updated, Sessions, CI and Labels cells; the board and the review view each keep their own layout |
| `1`-`9` | Show only one parent issue: its sub-issues and, when it has one, its own card. The number is the one in front of the parent on a card (`1 ↳ repo #N title`) and in a group heading of the list grouped by parent; parents are numbered in `repo#N` order, so a number stays put while the set of parents on the board does. Unlinked sessions are left out, a search narrows it further, and the status line names the parent. The same key again or `esc` shows everything; another number switches parent |
| `R` | Switch between the board and the review view: the PRs found by `review_query`, as cards in two columns, Needs review and Approved, or as a list. There `enter` focuses a PR's sessions, `o` opens the PR, `/` searches (a PR's author matches too; the board and the review view each keep their own search), `r` refreshes and `R` or `esc` goes back to the board; `v` switches between cards and a list; the issue and grouping keys (`u`, `l`, `U`, `h`, `H`, `g`, `1`-`9`) do nothing. Without `review_query` in the config file the view says to add it |
| `r` | Refresh now (also bypasses the project status cache) |
| `esc` | Back to the columns; on the columns, clears a `1`-`9` parent filter, and in the review view goes back to the board |
| `q` | Quit |

The footer shows the common keys and is cut off at the right edge when the terminal is narrower than they need; `ctrl+p` → Keys lists every key.

Each card shows the issue title, then `repo #number` (click it to open the issue); clicking elsewhere on a card selects it and keeps the focus on the board. A sub-issue names its parent on the next line (`1 ↳ repo #N title`, or `1 ↳ #N title` when the parent is in the same repository; the number is the key that filters on that parent, for the first nine), in the parent's colour, so sibling cards look alike across the columns; each parent on the board has its own colour while there are eight or fewer. Then indicators: session state (`● needs you`, `◐ working`, `○ N sessions`), PRs (`⎇ N PRs`, green while any is open, purple once merged), sub-issue progress (`☑ done/total`), and the issue's labels in their GitHub colors.

A review card shows the PR title, then `repo #number` (click it to open the PR), then the author and how long ago the PR was updated, then the session state of the sessions reviewing it, the CI state of its last commit (`✓ CI` green, `✗ CI` red, `◷ CI` yellow while running; none when the PR has no checks) and its labels; the panels below show its body and its sessions, as for an issue. On the board, the status line counts the review requests still in the search, `reviews N (+M approved)`, highlighted while any of them needs your review; a PR kept only for its session or a recent review shows in its column but is not counted. In the review view the status line shows the same counts after `review view`.

Below the board, in a row `detail_height` rows high, the left panel shows the highlighted issue's body as Markdown (scroll it with the mouse; links open in the browser), or an unlinked session's first prompt. With `detail_left = "status"` it shows instead the status history of the card's sessions, deleted ones included: each line that a session reported with `tavla status --self`, newest first, with its time and the session's name (an unlinked session still shows its first prompt); with `detail_left = "off"` there is no left panel. The right panel lists its sessions one per line: state, name, last update, id, PRs and the start of the result. A coordinator session (one started as `coordinator_agent`) comes first whatever its age, its name marked `◆` and highlighted, with the status it last reported on a second line. Sessions that were on the issue and are gone come last, dimmed, under a `Deleted N` divider: deleted background sessions (`◌ deleted`) and interactive ones that ended (`◌ ended`). `enter` resumes one; the other session keys (`l`, `U`, `ctrl+x`) leave them alone. They place no card and count in no badge.

The list view puts each issue on one line under its group's heading (same groups as the columns, empty ones left out), with Repo, Status, Sessions, PRs, Sub, Parent and Labels cells sized for a terminal about 190 columns wide; the title cell absorbs the difference. Status is left blank where the group heading already says it.

Grouped by parent issue, the list has one group per parent, in the order of their first card: the heading is the parent's title, then its filter key, its `repo #N` and its own sub-issue progress (all its sub-issues, not only yours). A parent that has a card of its own leads its group. Issues with no parent and no sub-issue on the board come last, under `No parent`, and the Parent cell is left blank.

In the text boxes (prompt, issue title and body, search), `option+left` / `option+right` move by word and add `shift` to select; in the prompt and issue body, `option+up` / `option+down` jump to the start / end of the text, and `ctrl+g` opens the text in `$VISUAL` (else `$EDITOR`, else `vi`) and takes it back when the editor exits, which is also how to write a prompt with several lines, since `enter` starts the session. A GUI editor needs its wait flag, e.g. `EDITOR="code --wait"`.

A new issue is assigned to you unless you untick it in the dialog, and goes straight into the assigned-issue cache, so its card shows on the next refresh even though the search index lags. An unassigned one shows only once a session links to it.

New sessions start in `session_dir` from the config file, or in the directory `tavla` was started in.

Attaching opens a new tab in the current iTerm2 or Ghostty window (the `terminal` key in the config file; by default the one `tavla` runs in), moves to the session's own directory (or `session_dir` when it has none recorded) and runs `claude attach <id>` there, so waking a finished session doesn't start it in your home directory. The tab is named after the session with an OSC 1 escape from its own shell (iTerm2 does not show a name set through AppleScript), and `CLAUDE_CODE_DISABLE_TERMINAL_TITLE=1` stops Claude Code from overwriting that name with its own title. In iTerm2, attaching to a session that a tab is already attached to (any tab running `claude attach <id>`, found by its tty) brings that tab forward instead of opening another; Ghostty always opens a new tab. Detaching leaves the tab's shell open; deleting the session (`ctrl+x` `d`, `tavla rm`, `claude rm`) closes the tab, provided the iTerm2 profile closes a session when its shell exits. The first attach asks macOS for permission to control iTerm2.

## Core CLI

The app is built on `src/tavla/board.py`; `tavla` with a command runs it directly:

```sh
tavla dump [--group session|parent] [--force]
tavla json
tavla attach <session>
tavla new <issue> [prompt...] [--coordinator]
tavla start <prompt...> [--name name]
tavla create <title> [--repo owner/repo] [--body text]
tavla resume <session>
tavla stop <session>
tavla rm <session> | --self
tavla link <session> <issue> | --self <issue>
tavla unlink <session> [issue]
tavla status --self [text...]
tavla dispatch [--dry-run]
tavla gate
```

`tavla gate` is not run by hand: it is the plugin's hook (see below) and reads the hook input on stdin.

## Sessions that start by themselves

With `auto_review` or `auto_coordinate` in the config file, Tavla starts sessions on what arrives, on every refresh while the app runs:

- `auto_review`: a review session (as `n` on a review card starts it: `review_agent` when set, else `review_skill`) on each PR that newly shows under Needs review.
- `auto_coordinate`: a coordinator session (`coordinator_agent`) on each open issue newly assigned to you.

Only arrivals count. The first run after a kind is switched on records what is already there and starts nothing, and switching a kind off forgets that record, so your existing issues and review requests never start a session. An arrival that already has a session, live or deleted, is left alone, and so is an issue whose parent issue has a coordinator session, live or deleted: breaking a parent down is that coordinator's job, and it proposes who takes each sub-issue. So is everything after the first `dispatch_max` starts of a run, until the next run. Nothing starts from cached data: a list GitHub has not answered for lately is skipped, and so is everything while GitHub is rate-limited. What was started shows as a toast, and a coordinator start also as a desktop notification (a review start doesn't, since the review alert for that PR already went out); a start that fails is reported once and not tried again. `~/.config/tavla/dispatch.json` holds the record.

While `auto_review` is on, Tavla also deletes the review sessions it started (`claude rm`, as `ctrl+x` `d` does) once their PR has been out of the review search for `review_cleanup_hours` (24 by default): merged, closed, or no longer asking for your review. The trigger is the review search, not the review card, which stays on the page while its session lives. A PR that moves from Needs review to Approved is still in the search, and one that comes back starts the wait again, as does every recorded session when `review_query` changes. Only the search as GitHub answered it lately counts, never a cached or offline one, and the wait also starts again when no run has looked for 10 minutes (the Mac asleep, the app closed, either key off), since the PR may have come back meanwhile. A session you started yourself is never deleted, nor one you deleted or resumed by hand since, one that is working, one you unlinked from its PR, one whose own first prompt and name are not those of a review of that PR, or one `claude rm` refuses (unpushed commits): that refusal is reported once and the session is left to you. A deletion shows as a toast, without a desktop notification, and counts toward `dispatch_max`. `review_cleanup = false` turns it off; the sessions are still recorded, and switching `auto_review` off keeps the record but deletes nothing.

Starting sessions by hand works as before, and the sessions started here are ordinary ones: attach, stop and delete them as any other.

`tavla dispatch` does one such run without the app, and `--dry-run` only says what it would start or delete. To keep dispatching while the app is closed, run it from a timer, e.g. a launchd agent in `~/Library/LaunchAgents/` with `StartInterval` 300 whose `PATH` holds `tavla`, `claude` and `gh`. The app and a timer can run side by side: a lock keeps them from starting the same session twice.

## Claude Code plugin

The repository is also a Claude Code plugin, for use inside the sessions the board shows:

```
/plugin install tavla --marketplace lindeskar/tavla
```

| Skill | Does |
|---|---|
| `/tavla:link <issue>` | Links the session it runs in to an issue (`tavla link --self`), so the session shows on that card. Claude may also run it itself when a session starts on an issue its first prompt did not name |
| `/tavla:done` | Deletes the background session it runs in and its worktree (`tavla rm --self`), which also closes a tab Tavla attached to it. Only you can run it, and it stops when `claude rm` refuses, as it does for unpushed commits |

The plugin also brings agents, for sessions that work on their own until they need you. Name them in the config file (`review_agent`, `coordinator_agent`) to start them from the board, or run one directly with `claude --agent`:

| Agent | Does |
|---|---|
| `tavla:pr-reviewer` | Reviews the PR in its first prompt. A light review first (one pass on a small model): what the PR does, its risk, whether it links planned work, concerns with `file:line`, a recommendation to approve, hold or deny, and whether a full review is worth it. Then it waits. Asked for a full review, it runs four lenses in parallel (correctness, standards, decision records, planned work), verifies their findings, and ends with the recommendation and a draft review comment |
| `tavla:issue-coordinator` | Takes the issue in its first prompt to what it asks for, in one of seven modes it chooses from the issue's type, labels, sub-issues and body: build (a reviewed draft PR), fix (a diagnosis, then a fix), investigate (a verdict on a finding or question), decide (a recorded decision), upkeep (a dependency bump or CVE), organise (a breakdown of an epic or an issue with sub-issues, applied once you approve it; it never starts other sessions) and external (a drafted message for a vendor or another team, which you send). The playbooks are the plugin's `coordinate` skill. It reports its mode, phase and what it waits for with `tavla status --self`, which the board shows under it. Research and review run without asking, since they only read. It asks you at a few gates: the mode and goal (always, so you can correct its reading of the issue), the design choice, the plan as a whole, which review findings to fix, and any gate its mode adds, such as the diagnosis or the breakdown. Approving the plan approves each step as written, and is what lets its agents push a branch and open a draft PR; a step that changes a live system when it merges or runs is asked about again on its own. Its state is a plan file (`docs/plans/<repo>-<number>.md` in the session's directory when `docs/plans/` exists, else `.tavla/plans/`), so a stopped session picks up where it was |
| `tavla:pr-review-lens`, `tavla:issue-worker` | The agents those two spawn: one review lens or the verifier, and one piece of research, diagnosis, design, drafting or implementation |

The review lenses check a change against the repository's own rules and decision records. `~/.config/tavla/review.md`, when it exists, names what else applies: your organisation's standards, where its decision records live, the goals planned work serves, or lenses of your own. The review agent reads it before a full review.

A hook (`hooks/hooks.json`, running `tavla gate`) holds these sessions to their role, whatever the agents are told:

- A review session, and every agent in it, cannot write to GitHub or push: `gh pr review`, `merge`, `comment` and the other writing `gh pr` and `gh issue` commands, `git push`, and `gh api` calls that write are refused. Posting the review is yours.
- A coordinator session, and every agent in it, cannot run `gh pr review`, `gh pr merge` or `gh pr ready`, or the API calls behind them.
- A coordinator session writes to GitHub (`git push`, the writing `gh pr` and `gh issue` commands, writing `gh api` calls) only in a repository you approved. An approval is your answer to its AskUserQuestion: an option whose label starts with `Approve`, to a question with a `Repos: owner/repo, …` line. The hook records approved repositories by session id in `~/.config/tavla/approvals/`. It takes the repository from `--repo`, a `repos/owner/repo` API path, or the remote of the checkout the command runs in, and refuses a write whose repository it can't tell. A GraphQL mutation names no repository, so any approval allows it.

A session has a role when it was started as one of the agents above or as the `review_agent` or `coordinator_agent` of the config file; the role is recorded by session id in `~/.config/tavla/roles/`. The hook matches command text, leaving out a heredoc that `cat` or `tee` writes to a file (one fed to `bash`, piped on to a program or to anything else still counts, and so does one with an unquoted delimiter whose text holds `$(` or a backtick, which bash runs), so it stops an agent that forgets its instructions, not a script written to get around it. It runs on every Bash call of every session while the plugin is enabled, and passes everything in sessions without a role.

The skills and the hook need the `tavla` command on `PATH`; without it the hook refuses nothing.

## Where the data comes from

- **Cards:** open issues assigned to `@me` (`gh search issues`, cached for 5 minutes in `~/.config/tavla/assigned-cache.json`), non-Done items of the `backlog` projects in the config file, and any issue a session links to.
- **Review requests:** one GraphQL search of `review_query`, cached for 2 minutes in `reviews-cache.json`. Each PR it finds is a review card, under Approved when its review decision is `APPROVED` and under Needs review otherwise, most recently updated first; a review card's sessions are the sessions reviewing that PR. A PR that drops out of the search stays, from its last search result, while a session reviewing it is live or was touched in the last 3 days. `~/.config/tavla/reviews.json` is user data: the last search result of each PR, and the PRs last seen in Needs review, against which a PR that newly enters it is told apart (the first answer only records the set, and a PR that leaves and comes back counts as new again). `tavla json` lists the review cards under `reviews`.
- **Review alerts:** when a refresh in which GitHub answered the review search finds a PR newly in Needs review (on entry, and again on re-entry; never for Approved, never for the cached startup draw), tavla shows a toast and sends an OSC 9 desktop notification with its title, or a count when several arrive at once. Ghostty shows it as is; iTerm2 shows it only when the profile allows escape-sequence notifications (the per-profile setting under Profiles → Terminal).
- **Recently closed issues:** issues closed in the last 30 days that are assigned to `@me` (`gh search issues`) or sit in a `backlog` project, cached for 15 minutes in `closed-cache.json`. They are not on the board: only a search (`/`) shows them. `tavla json` lists them with `searchOnly: true`; `tavla dump` leaves them out.
- **Issue status:** the Status field of the `projects` in the config file; the first match wins. Status is read from the project side, because issue-side `projectItems` is empty for cross-org projects. It is cached for 5 minutes in `~/.config/tavla/projects-cache.json`. An open issue with no status on those projects falls back to its own issue status (`Issue.status`, fetched with the card metadata); starting a session does not move such a card to In Progress, since that status lives on the issue, not on a project.
- **GitHub budget:** everything except the session files spends the GraphQL rate limit (5,000 points an hour), `gh search` included. Project lists use a minimal query (1 point per 100 items, open issues only since a closed issue is Done whatever its status, the projects fetched in parallel), and issue/PR metadata is cached for 10 minutes in `meta-cache.json` (fetched 40 issues to a query, the queries in parallel), so a routine refresh only looks up what is new and otherwise calls nothing but `claude agents`, plus the review search when `review_query` is set. The recently closed issues cost one search and one project page every 15 minutes, plus their share of the metadata; the review search costs one search every 2 minutes (every other refresh); `r` bypasses all five caches. When GitHub answers with a rate limit, all GitHub calls pause until the budget resets (read from GraphQL's own `rateLimit`; the REST `/rate_limit` graphql bucket can disagree), or 90 seconds for a burst limit, and the board is built from the session files and cached GitHub data alone (any age), with the pause time in its status line: sessions whose issue isn't cached show as Unlinked.
- **Startup and no network:** the caches are kept between runs, so the board is drawn from them (any age) the moment `tavla` starts, with `refreshing…` in the status line until GitHub answers and replaces it. When GitHub can't be reached, each list keeps its last cached answer and the status line shows the error; every refresh (once a minute) asks again, so the board catches up by itself when the network is back.
- **Sessions:** `~/.claude/jobs/*/state.json` for background sessions (`name`, `state`, `intent` = first prompt, `children` = linked PRs, `output.result`), plus `claude agents --json` for interactive ones. The job files are Claude Code internals and may change between versions. A session on no card is listed under Unlinked; a finished one only for `unlinked_days` (config file, 10 by default) after its last update.
- **Sessions started by themselves:** `~/.config/tavla/dispatch.json` is user data: per kind (`reviews`, `issues`), the keys dispatch has already seen, and under `sessions` each review session it started, by id, with its PR and the PR's URL, the `review_query` it was found by, when it started, when the PR left the search (`leftAt`) and when a run last looked (`checkedAt`), plus `failed` once `claude rm` refused it. Deleting or resuming a session by hand drops its record. A file without `sessions` (written before cleanup existed) deletes nothing, and neither does a record without the URL.
- **Coordinator and status:** a session is a coordinator when `tavla gate` recorded that role for it at its start (`~/.config/tavla/roles/`, by session id). `tavla status --self <text>` is run by a session about itself and keeps its current line in `~/.config/tavla/status.json`, along with a log of its last 20 lines that `detail_left = "status"` shows; without text it clears the current line and keeps the log. `tavla dump` tags the session `[coordinator]` and prints the line under it, and `tavla json` carries both as `role` and `status`.
- **Deleted sessions:** every session seen on a card is recorded in `~/.config/tavla/history.json` (ids, name, directory, issues, PRs, start of the result). `claude rm` removes a session from the list but keeps its conversation under `~/.claude/projects/`, so a recorded session that is no longer listed is shown under its issues as deleted, and `claude --bg --resume <session id>`, run in the session's own directory (`session_dir` when that is gone), brings it back under the same id. Sessions deleted before they were recorded are picked up once from the links they left in `links.json`, with the name and directory read from the conversation file; one whose conversation is gone is not shown. A deleted session shows only on an issue that has a card, and a search matches its name.
- **Card metadata:** labels, sub-issue progress, the parent issue (title, state and its sub-issue progress), the issue's own status, the issue body and closing PRs come from the same batched GraphQL calls; a card's PRs are its closing PRs plus the PRs of the sessions on it.
- **Session to issue:** manual links (`~/.config/tavla/links.json`), issue/PR URLs or `owner/repo#N` in the first prompt, and the issues each linked PR closes (one batched GraphQL call). A session started as a review, or whose first prompt is the `review_skill` line, links to its PR as a review rather than to the issues that PR closes: it stays out of Unlinked and shows only in the review view.
- **Columns by issue status:** Todo (No status, Backlog and Todo together, from a project or the issue's own status; Backlog cards come last, under a `Backlog N` divider line and with a dimmed title, in the board and the list), In Progress, Blocked, Done. A closed issue counts as Done, and Done cards show only while a session on them is live or was touched in the last 3 days; after that a search still finds them. Each card carries a session badge (`!` needs you, `~` working, `Ns/M live`), and cards needing you sort first.
- **Columns by session state:** Active (sessions that need you or are working; needs-you cards first, and the header is highlighted while any card needs you), Idle, No session.

Agent view's own filter works alongside: pasting an issue URL in `claude agents` lists the sessions whose first prompt contains it, which `new` guarantees.

## Develop

```sh
uv run pytest -q
uv run ruff format . && uv run ruff check .
```

`uv run tavla` runs the code in the clone. Issues and pull requests are welcome; a behaviour change comes with a test and an update to this file.

## License

[MIT](LICENSE)
