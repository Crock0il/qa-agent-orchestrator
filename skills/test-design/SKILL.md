---
name: test-design
description: Design positive, negative and boundary scenarios with concrete outcomes.
---
1. Work only with a PASS review without blockers and supplied tasks. Otherwise return no cases so the caller rejects the invalid handoff.
2. Link every case to real requirement_ids and relevant local task_ids from the input. Preserve local task IDs even if a separate jira mapping is present. Cover all requirements and all tasks at least once. Never insert remote issue keys into task_ids.
3. Use unique local case IDs such as TC-01 and include at least one of EACH kind positive, negative, boundary. Give each a concise Russian title, explicit initial conditions, actions and a specific observable expected result for each step. Use synthetic data. Preserve specified UI messages and button states.
4. Cover normal workflows and invalid states such as an empty cart, missing choices, unknown codes and attempts to stack discounts. Exercise the full purchase example, if supplied, including repeat actions and transitions. Verify monetary outcomes explicitly, including adverse interactions identified in the review. Show the actual numeric values, not just a formula.
5. For each distinct threshold check one minor unit below, exactly at, and one minor unit above. When a discount shifts the delivery threshold, test the three corresponding ORIGINAL prices too. State original amount, discount, discounted amount, delivery cost and final total for each boundary step. Compute using integer minor units. Use concise parameterized cases with one step per distinct input when useful. Verify all examples before returning.
6. Check each case separately. Every one of its requirement_ids must occur in the union of requirement_ids of the tasks listed in that case's task_ids. Add all relevant local task links for cross-feature checks. Do not copy all requirement IDs into an unrelated case.
