# Fix

Something is broken and the cause is not known yet. The first deliverable is the diagnosis; the change comes after it.

1. **Reproduce.** Find the failure in its own evidence: the error, the log line, the failing test or command, the metric. Note when it started and what changed around then (deploys, merges, dependency bumps, config). Reading live systems is fine; changing them to test a theory is not, without asking.
2. **Diagnose.** Spawn `issue-worker` agents on competing hypotheses in parallel when there are several. A cause counts when evidence shows it, not when it fits: it explains the symptom, its timing, and why it hits where it hits and not elsewhere. Say what you ruled out and how.
3. **Gate: diagnosis.** Bring the cause with its evidence, and the ways to fix it with your recommendation. Prefer fixing the defect where it originates over a workaround downstream, and say when a workaround is the right call for now. When the user only wanted the diagnosis, hand over here.
4. **Build.** Continue with `build.md` from its plan phase, with the diagnosis as the research. The plan includes a test that fails before the fix and passes after it.
5. **Review**, then **hand over**: what was wrong, the evidence, what the fix changes and how it was shown to work.
