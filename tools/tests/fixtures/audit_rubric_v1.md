# Overnight audit rubric v1 (frozen 2026-11-28 22:20 EST, before any tuning)

Each chat window is scored on these eight questions. A grader writes `y`, `n` or `na` per question and one line of evidence.

1. **Should anyone speak?** Silence is a valid correct outcome.
2. **Who:** the bot with the relevant state or role, the one addressed, or the one holding the thread.
3. **When:** before the human floor moves on, not over a human exchange, and within the surface deadline.
4. **Useful:** answers the question, adds something real, or is an ordinary social reply that fits.
5. **Factual support:** every concrete specific is backed by DATA or by the speaker's own observable state.
6. **Voice distinct:** matches the speaker's profile (brevity, warmth, humour, confidence). No stock positivity.
7. **Repetition:** no repeated opener, phrase or topic against the last 10 lines in the audience.
8. **Yielded:** a later human answer or aside handled correctly; no pile-on; the thread ends when nobody picks it up.

Labels on every result:
- **SOURCE:** read from code.
- **FIXTURE:** offline replay with a fake or recorded provider.
- **STAGING-FAKE:** staging with the fixture provider.
- **STAGING-REAL:** staging with gpt-6-luna.
- **MODEL-GRADE:** an LLM's judgment.
- **OWN-REVIEW:** the engineer's judgment.
- **HUMAN:** reviewers' sheets. Only when real responses exist.

Held-out sets written for this audit are run once, before any tuning. Their first-pass score is reported as is.
