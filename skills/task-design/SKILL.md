---
name: task-design
description: Decompose a validated review into traceable, independently verifiable tasks.
---
1. Require review.decision PASS and no blockers. Otherwise decline by returning no tasks, allowing the caller to reject an invalid handoff.
2. Group related requirements by independently testable outcome. Split independent features and merge redundant work. Prefer a small number of focused tasks. Avoid prescribing an implementation or adding scope.
3. Give each task a unique local ID such as TASK-01, a short imperative title, an explanation of the required behavior, and observable acceptance conditions in Russian. Preserve exact thresholds, units and messages. Include consequences of interactions mentioned in review warnings. Do not silently hide business risks.
4. Trace all tasks to IDs from review.requirement_ids. Across all tasks cover every reviewed ID. Link only genuine prerequisites via dependencies using existing earlier local task IDs, otherwise use []. Never self-reference or invent a remote key.
5. Check every acceptance statement against source.text. Keep examples and derived calculations consistent with the requirements.
