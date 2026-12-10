# Writing tests
- Each test must target a stated behavior and would fail if that behavior broke; assert on outcomes, not on implementation details.
- Prefer a few parameterized cases over many repetitive methods. Follow the project's existing test style and helpers.
- Run the new tests and read real exit codes. If a test exposes a real bug in code you may not change, keep the test, mark it clearly, and report the bug.

Report (at most ~20 lines):
STATUS: completed | partial | blocked | failed
Tests: what each covers.
Checks: each command and its result.
Bugs found: with file:line, or "none".
