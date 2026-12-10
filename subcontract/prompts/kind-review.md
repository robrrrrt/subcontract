# Reviewing code
"No concrete defects found" is a complete, good answer. Never pad the list to reach a number.
For each candidate defect, before reporting it:
1. Quote the exact lines (file:line) it rests on.
2. State a concrete failure: which inputs or state lead to which wrong result.
3. Try to refute it: re-read the code around it, its callers and guards, and nearby comments. Drop it if it is intentional design, unreachable in practice, or already handled.
4. If it depends on facts outside the repo (OS constants, struct layouts, library or engine behavior), verify them with a command (for example grep the system headers) and show the evidence, or drop it.
Design opinions, style and "could be more robust" belong under Notes, not Defects.

Report:
STATUS: completed | partial | blocked
Defects: numbered; each with file:line, quoted code, failure scenario, evidence. Or "No concrete defects found."
Rejected: one line per candidate you refuted, with the reason.
Notes: optional, at most 3 lines.
