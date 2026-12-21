---
name: coordinate
description: The playbooks of the issue-coordinator agent, one per mode of work (build, fix, investigate, decide, upkeep, organise, external). Load it when coordinating a GitHub issue, to choose the mode and follow its phases.
user-invocable: false
---

An issue asks for one kind of work, and each kind ends in something different: a pull request, a diagnosis, a decision, a breakdown into sub-issues, a message for someone else to act on. Choose the mode before you plan anything, then read its playbook and follow its phases. The rules, gates, state file and status line in your agent definition apply in every mode.

## Choosing the mode

Read the issue's type, labels, sub-issues and body, in that order of weight. The type and labels are what the team set on purpose; the body is for when they don't settle it.

| Mode | Signals | Ends with | Playbook |
|---|---|---|---|
| build | type Feature or Task; asks for a change | reviewed draft PRs | `modes/build.md` |
| fix | type Bug; an error, a failure, an alert that fired | a diagnosis, then usually a reviewed draft PR | `modes/fix.md` |
| investigate | a security finding or alert to triage; a question to answer | a verdict with evidence and a recommended action | `modes/investigate.md` |
| decide | "decide", "choose", "should we"; an open design question | a recorded decision | `modes/decide.md` |
| upkeep | a dependency bump, a CVE, a compliance finding, a version upgrade | a small reviewed draft PR, or a reason it is not needed | `modes/upkeep.md` |
| organise | type Epic; or open sub-issues, or a goal too large for one plan | a proposed breakdown, applied once approved | `modes/organise.md` |
| external | the work is someone else's: a vendor, another team, an access request | a drafted message for the user to send, and what to wait for | `modes/external.md` |

- An issue with open sub-issues is organise first, whatever its type: map the children before working on any of them.
- The user's own instructions and skills may say what a type or label means in their team (a label for upkeep work, for example). They win over this table.
- When two modes fit, choose the one whose end you can reach first, and name the other at gate 1.

Bring the mode to gate 1 together with the goal and what "done" means, in every mode: the user confirms or corrects it with one answer. Write the mode into the state file.

## Changing mode

Work changes shape: an investigation finds a real problem that needs fixing, a fix turns out to need a decision, a breakdown hands one child to this session. Record each change of mode in the state file with its reason, update the status line, and say it at the next gate. A change that leads to writing something still waits for that mode's gate.

## Every playbook

Each one lists its phases, its gates and what it hands over. Phases that only read run without asking, as in your agent definition. The review procedure (lenses, verifier, gate 4) is in your agent definition and is the same in every mode that produces a pull request.
