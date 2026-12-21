# Investigate

A finding to triage or a question to answer: a security alert, a scanner result, "are we affected by X", "why does Y happen". The deliverable is a verdict the user can act on, not a change.

1. **Frame.** Write the question in one sentence and what would answer it either way. For an alert or finding: what it claims, about which asset, and what would make it a false positive.
2. **Gather.** Spawn `issue-worker` agents for independent lines of evidence, in parallel: where the affected thing is used, which versions run where, whether the vulnerable path is reachable, what the logs show. Read version-specific behaviour from source at the exact version that runs, not from memory. An empty search proves nothing until the same search finds a known positive.
3. **Gate: verdict.** The answer (for a finding: real or false positive, exposure, how urgent), the evidence for each claim, what you could not establish, and the action you recommend. The user chooses what happens next:
   - a change: switch to `fix.md` or `upkeep.md` and say so;
   - a record: the verdict as a comment on the issue, which needs the `Repos:` line and an `Approve` answer;
   - nothing more: hand over.
4. **Hand over:** the verdict, where it is recorded, and what is left open.
