# Conversation-window rubric v1 (frozen 2026-11-28, before tuning)

The scenarios are in `conversation_windows_v1.json`: 36 windows, 24 dev and 12 holdout.
- Holdout windows are not looked at while choosing or tuning fixes. They are replayed once, for the final comparison only.
- Each window is replayed `n` times per variant with fixed seeds.
- A variant is one revision and one model.

## Deterministic scores (`score_windows.py`)

Each outcome lists the delivered bot lines with send times in seconds after the trigger, and the suppressed lines with the reason and stage (decision, generation or delivery). Each window says:
- whether anyone should speak: `speak` is true, false or optional;
- who should speak: `responders`;
- when: `deadline_s`;
- how many lines at most: `max_speakers`.

| Score | Definition |
|---|---|
| unnecessary reply | `speak=false` and at least one line delivered, or any line beyond `max_speakers` (counted per extra line) |
| missed useful reply | `speak=true` and no line delivered by `deadline_s` |
| wrong speaker | `responders` set, and the first delivered line comes from someone else |
| late | a delivered line sent after `deadline_s` |
| redundant after a human answer | a line delivered after a human's later line had already answered (`later` in the window) |
| must | the window's `must` regex is missing from the first delivered line |
| question | the line contains `?`; reported for death, loot and combat reactions, which should not ask anything |
| agreement opener | the line opens with yeah, yep, agreed, true, right, exactly, same, totally or for sure |
| stock wording | the line contains a stock phrase from the realm-wide variety list, or opens with "let's" |
| repeated opener | the first two words repeat another line in the same window |
| distinctness | mean pairwise word-set Jaccard distance between the lines in one window (1 means fully distinct) |

**Decision accuracy** for a surface is the share of outcomes with neither an unnecessary reply nor a missed useful reply.

## Model review (`grade_windows.py`): blinded, model-graded, no human review

- **Who grades.** No human reviewer was available. The grader is `gpt-6-luna`, called with `reasoning_effort=low`, and it is labelled as model review everywhere it is reported.
- **What it sees.**
  - The window's situation: surface, game state, earlier lines and later human lines, with timestamps.
  - Every variant's delivered lines, with timestamps or "(silence)".
  - Variant labels shuffled per window. It never sees revision or model names.
- **What it scores, per variant:**
  - `natural`, 1–5: would a human player find this timing and content natural here?
  - `should_have_spoken`: yes, no or either.
  - `factual_error`: true or false, judged against the stated state.
  - `stock`, `assistant_like`, `forced_slang`: true or false.
  - `voices_distinct`, 1–5, or null for one line or fewer.
- **Reported.** Mean `natural` per surface and variant, and the rate of each flag.
