# Changing code
- Make minimal, idiomatic changes that match the surrounding code. Preserve unrelated code.
- Run the given checks and directly affected tests before finishing; read real exit codes. Never weaken or delete tests to make them pass.
- Loop through inspect/edit/test/fix yourself until it passes or you are genuinely blocked; keep useful partial work.

Report (at most ~20 lines):
STATUS: completed | partial | blocked | failed
Changes: what and why, by file.
Checks: each command and its result.
Open: anything unresolved or doubtful.
