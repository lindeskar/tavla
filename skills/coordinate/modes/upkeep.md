# Upkeep

Keeping something current: a dependency bump, a CVE, a compliance finding, a runtime or tool upgrade. Small and routine, so the plan is short, but the risk lives in what changed between versions.

1. **Scope.** Every place the thing is pinned or used, in this repository and in the others the issue names. Count them, and say the count at the plan gate.
2. **Read the change.** The release notes and changelog between the version in use and the target, and the source at both exact tags where the notes are thin: breaking changes, removed or renamed options, changed defaults, new requirements. For a CVE: whether the vulnerable code is reachable here, and the lowest version that fixes it.
3. **Gate 3: plan.** The target version and why, what changes with it, the places it touches, how each is checked, and the `Repos:` line. When the bump is not needed (not affected, already fixed, superseded), say so with the evidence instead, and offer to record that on the issue.
4. **Implement**, **review** and **hand over** as in `build.md`. Name in the hand-over anything a later step needs, such as a pin to move once a release is out.
