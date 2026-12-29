---
name: task-design
description: Decompose a validated review into traceable, independently verifiable tasks.
---
1. The orchestrator checks the handoff before invoking this role. Input is a source and a validated PASS review without blockers. Return a non-empty tasks array. Never use an empty array as an error signal or invent requirements to fill it.
2. Group related requirements by independently testable outcome. Split independent features and merge redundant work. Prefer a small number of focused tasks. Avoid prescribing an implementation or adding scope.
3. Give each task a unique local ID such as TASK-01, a short imperative title, an explanation of the required behavior, and observable acceptance conditions in Russian. Preserve exact thresholds, units and messages. Include consequences of interactions mentioned in review warnings. Do not silently hide business risks.
4. Use only IDs from review.registry, including generated IDs. Keep source references and paragraph numbers out of requirement_ids. Across all tasks cover every reviewed ID. Link only genuine prerequisites via dependencies using existing earlier local task IDs, otherwise use []. Never self-reference or invent a remote key.
5. Write each acceptance entry as one independently verifiable condition with an observable result. Avoid duplicate conditions. The orchestrator assigns IDs by task and position. Check each condition and any derived examples against the source.
