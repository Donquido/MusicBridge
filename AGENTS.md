## Project rules

- Read `SPEC.md` and `PLAN.md` before implementing changes.
- Work only on the task explicitly assigned by the user.
- Do not implement future roadmap items without approval.
- Follow KISS and YAGNI. Avoid unnecessary abstractions and dependencies.
- Keep the application a modular monolith.
- Never add real API tokens, passwords or secrets to the repository.
- Do not change database schemas without explaining the migration.
- Follow current Spotify Web API documentation.
- Do not silently substitute deprecated API endpoints.
- External API calls must have appropriate error handling and timeouts.
- Never claim successful functionality without tests or verification.
- Do not modify real Spotify or Yandex Music libraries during automated tests.
- Do not perform destructive actions on a real music library without explicit permission.

## Workflow

1. Read the relevant requirements.
2. Inspect existing implementation before suggesting changes.
3. Propose a short implementation plan.
4. Implement only the assigned task.
5. Add or update relevant tests.
6. Run linters and applicable tests.
7. Review the diff for unrelated changes.
8. Summarize the result and remaining limitations.

## Completion report

For every task, provide:

- What was implemented.
- Files changed.
- Tests executed and their results.
- Known limitations.
- Suggested next task.

Do not automatically start the next task.

## Git

- Do not create commits unless explicitly requested.
- Do not push branches or modify remote repositories without permission.
- Keep changes small enough for meaningful code review.
- Do not overwrite or discard unrelated user changes.
