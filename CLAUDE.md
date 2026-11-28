# CLAUDE.md

Follow all instructions, guardrails, wave ordering, and verification gates defined in **`AGENTS.md`** and **`EXECUTION_PLAN.md`**.

Quick reminders:
- Read the corresponding spec in `specs/` and JSON Schema in `schemas/` before implementing any module.
- Never bypass `BudgetLedger` (`$8.50` hard cap, pre-flight `<= 195,000` input tokens, explicit `reasoning.effort`).
- Complete and verify each wave in `EXECUTION_PLAN.md` before advancing to the next wave.
