# Build

A change someone asked for: a feature, a task, a fix whose cause is already known.

1. **Research.** Decide what needs finding out (where the code lives, how it behaves today, what constrains the change) and spawn `issue-worker` agents for independent questions, in parallel. Check their answers against each other before relying on them.
2. **Design.** Only when the change restructures something or chooses between real alternatives: have an `issue-worker` draft the decision record in the state file, in the form the target repository uses, and bring it to gate 2. Skip it for a small change and say so at the plan gate. A record that goes into the target repository is a plan step like any other.
3. **Plan.** Steps that can each be checked, the files each touches, how each is verified, and the repositories they write to. Bring it to gate 3.
4. **Implement.** One `issue-worker` per approved step, each in a git worktree of the target repository on its own branch, never in the main checkout. It follows that repository's own instructions and the user's conventions, runs the tests, pushes, and opens a draft PR that references the issue.
5. **Review**, then **hand over**, as in your agent definition.
