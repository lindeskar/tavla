# Organise

A larger goal broken down into smaller issues: an epic, or any issue with sub-issues. This mode proposes the breakdown and applies it once approved; it does not implement the children itself unless the user hands one to it.

1. **Map.** Read every sub-issue (they can live in other repositories): its state, type, assignee, what it asks, what it blocks or waits for, and the mode it would need. Read the parent's definition of done.
2. **Compare.** Hold the children against the definition of done: parts with no sub-issue, sub-issues that overlap or no longer serve the goal, closed ones whose work is not actually done, an order that the dependencies force.
3. **Gate: breakdown.** One line per child (state, the mode it needs, what is next for it), then the changes you propose: sub-issues to create, rescope, re-parent or close, and the order to work in. For each open child, who takes it: the user starts a session of its own on it, or this session takes it next. Follow the team's own conventions for issue types, fields and sub-issues where the user's instructions or skills give them. The approving answer carries the `Repos:` line for every repository whose issues change.
4. **Apply.** Make exactly the approved changes, then read the issues again and confirm they match what was approved.
5. **Continue.** When the user handed a child to this session, work it in its own mode, one child at a time, and record in the state file which child and mode you are on. Otherwise hand over: the breakdown, what changed, and which child to start next and in which mode. You never start other sessions yourself.
