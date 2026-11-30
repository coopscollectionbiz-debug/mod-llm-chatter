# Chatter 2.0: Deployment plan (full-integration release candidate)

**Nothing here has been executed against production.** Every step requires explicit authorisation. Nothing has been pushed or merged.

## 0. What is being deployed

| Repository | Branch | Base | Content |
|---|---|---|---|
| mod-llm-chatter | `codex/chatter-2.0-full` | `d4554c7` (Chatter 2.0), which builds on `40a107b` (Patch 1) | Chatter 2.0 plus full-surface integration (`CHATTER-2.0-FULL-INTEGRATION.md`) |
| mod-playerbots | `codex/who-natural-language` | `caafea53` | Narrow `WhoAction` change: decline "who <sentence>" (two files) |

- **Patch 1 ships with this rollout.** The VPS runs `43790e4` (Release 1.1), so Patch 1 (`40a107b`) is deployed together with 2.0.
- **The Playerbots change is optional but recommended.** Without it, set `LLMChatter.PlayerChat.ConversationalWho = 0`. Otherwise "who starts this quest?" gets both the Playerbots "playing with" whisper and a Chatter reply.

## 1. Build requirements

- **Linux/GCC is validated.** Built on WSL Ubuntu 26.04 (GCC 15.2, CMake 4.2) against a copy of the Release1 `source-next` tree (the production module set), with only mod-llm-chatter and mod-playerbots replaced. Worldserver exits 0, with no LLMChatter warnings.
- **Core patch `43e2449cf` is recommended.** That patch ("Expose channel speech eligibility to scoped delivery") adds `Channel::CanSpeak`, and `source-next` does not include it.
  - The module detects the method at compile time (`LLMChatterChannelCompat.h`) and builds with or without the patch.
  - Without the patch, a muted bot's scoped General reply is refused by `Channel::Say` itself. It is not recorded as `reactive_speaker_cannot_use_channel`, and the row counts as delivered.
- **Re-configure CMake before building.** There are new headers, plus the new `.cpp` files from 2.0. Rebuild worldserver with the full production module set.
- **Rebuild Playerbots too** if the who change is included.

## 2. Configuration changes

Merge the `CHATTER 2.0` keys of `conf/mod_llm_chatter.conf.dist` into the production `mod_llm_chatter.conf`. Recommended first-rollout values:

| Key | First rollout | Notes |
|---|---|---|
| `LLMChatter.Dialogue.Pipeline` | 2 | `1` reverts every surface to legacy prompts and gating, with no rebuild (rehearsed) |
| `LLMChatter.Surfaces.Enable` | 1 | Shared engine for non-reactive surfaces. `0` keeps reactive 2.0 and leaves the others legacy |
| `LLMChatter.Lifecycle.*` | defaults (45 / 20 / 40 / 3 / 4096) | Player quiet time, initiation gap, conversation window, reply-chain cap, scope bound |
| `LLMChatter.PlayerChat.ConversationalWho` | 1 **only with** the Playerbots branch, otherwise 0 | Applies to world and bridge |
| `LLMChatter.Unslop.Enable` / `Unslop.RejectSoftTells` | 1 / 2 | Removes AI writing tells from chat lines and drops assistant-voice lines. Watch the `skipped.unslop.*` metrics |
| `LLMChatter.EvalLog.Enable` | 1 if you want material for a later quality review | Generations linked to lines and delivery results; daily files, 30-day retention, whispers redacted. Local disk only. See FULL-INTEGRATION §11 |
| `LLMChatter.Knowledge.Enable` | 1 | Preferably use a SELECT-only user (`Knowledge.User` / `Password`) |
| `LLMChatter.Context.LiveStateEnable` | 1 | |
| `LLMChatter.Whisper.Enable` | **0, then 1 after the supervised session** | Applies to world and bridge |
| `LLMChatter.Trace.Enable` | 1 during the first week | Content-free. Now includes `rejected` (unsupported claims) |
| `LLMChatter.GroupChatter.GreetingsPerMinute` | 3 | Bots past the limit join quietly (no greeting or farewell). Production saw up to 18 greetings at once |
| `LLMChatter.GroupChatter.CalloutsPer10s` | 2 | Live low-health / out-of-mana callouts per group |

Keep provider, temperature, timeouts and retries **unchanged** in the same rollout. **Model: by owner decision (2026-11-30), set `LLMChatter.Model = gpt-6-luna` in this same rollout** (combined checkpoint AB, §10), with `OpenAI.ReasoningEffort` empty and `Screenshot.VisionModel = gpt-6-luna` if vision is used. The original plan kept the model separate.

## 2a. Provider migration: gpt-4o-mini to gpt-6-luna

- **Why.**
  - OpenAI shuts down `gpt-4o-mini-2024-07-18` on **2027-01-14** (deprecations page, checked 2026-11-27); GPT-4o, GPT-4.1 and GPT-4.1 mini share that date.
  - The replacement it recommends is `gpt-6-luna`: Chat Completions, reasoning effort `none`…`max` (default `medium`), image input, $0.10 / $0.50 per million input/output tokens.
  - Production runs `Provider=openai`, `Model=gpt-4o-mini`.
- **What the code does now.**
  - The default OpenAI and vision model is `gpt-6-luna`.
  - An explicit `gpt-4o-mini` is kept exactly as configured; earlier code aliased it to the default, which would have switched models silently.
  - The bridge startup and `chatter_healthcheck` show a `model_lifecycle` warning with the upgrade settings.
  - For the gpt-6 family an empty `OpenAI.ReasoningEffort` is sent as `none`. At the default `medium`, hidden reasoning would spend the 60–200-token chatter budgets.
- **Steps, after the code rollout has been stable.**
  1. **Staging, paid smoke test.** Roughly 14 requests, run with `real_model_eval.py --model gpt-6-luna --max-requests 14 --authorize-paid-requests`, the key in `CHATTER_EVAL_API_KEY` only.
     - Pass: no empty replies.
     - Pass: no `Adjusted request parameters` warning; if one appears, record which parameter was dropped.
     - Pass: p95 latency within 1.5× gpt-4o-mini's 1.45 s.
     - Pass: the grounding/unslop metrics no worse than run 3.
  2. **Production config.** Set `LLMChatter.Model = gpt-6-luna`, leave `LLMChatter.OpenAI.ReasoningEffort` empty, and set `LLMChatter.Screenshot.VisionModel = gpt-6-luna` if vision is used. Restart the bridge only.
  3. **Watch for 24 h.**
     - `llm.circuit_open`;
     - provider latency in `[DIAG]`;
     - `LLM returned no text content` warnings;
     - `skipped.llm.reply.*`;
     - cost on the OpenAI dashboard.
- **Rollback.** See §10.3. Setting `LLMChatter.Model = gpt-4o-mini` and restarting the bridge works only until 2027-01-14, so it is not the rollback of record. After that date, the only rollback that needs no untested provider is the chatter-disable procedure (§10.4). An Anthropic provider configuration is a candidate, but nobody has run it against this branch. Treat it as untested until it passes the same staging smoke test as step 1.
- **Verified 2026-11-28 (paid, synthetic content).**
  - **Request contract.** The real endpoint accepts `max_completion_tokens`, `temperature=0.8` and `reasoning_effort=none`:
    - no compatibility retry;
    - finish_reason `stop` and 0 reasoning tokens on every request.
  - **Direct smoke test.** 14 requests: p50 884 ms, p95 1.21 s, average 31 characters.
  - **Through the staging bridge and game client.** 20 requests: p50 0.96 s, p95 1.53 s.
  - **Reply timing.** Party replies reach the client 4–8 s after the player's line, inside the 12 s expiry, with this branch's deadline-aware delay.
  - **Cost.** About $0.0001 per request at $0.10 / $0.50 per 1M tokens.
- **Compatibility fix this needs (in this branch).**
  - gpt-6-luna often ignores the JSON-only instruction. It answers in plain text and sometimes appends `{"emote":…,"action":…}`.
  - Before `chatter_text.parse_single_response` learnt these shapes, 19% of replayed group lines showed raw `"emote":…` in chat.
  - Never switch the model on a build without that parser.
  - A rare reply narrates its own format ("JSON? wait output must…"); `check_reply` discards it (`meta_leak`).
- **Still not verified.**
  - OpenRouter's `openai/gpt-6-luna` route (`DEFAULT_OPENROUTER_MODEL` is unchanged).
  - Production-scale latency under load.
  - The occasional empty generation: 3 in about 194 replay calls.

## 3. Schema migration

- **What to apply.** `20261108_chatter2_live_claims_whisper.sql`, plus Patch 1's `20261108_reactive_chat_scope.sql` if it is absent. Both are additive and idempotent: they were re-applied twice more on the migrated disposable schema, exit 0.
- **When.** Apply before starting the new worldserver, because its delivery fetch selects `claim_json`.
- **Backwards compatibility is verified.** The Patch 1 worldserver and bridge ran a live client session on the migrated schema: Party reply, `@Name`, `who` and `follow` all worked.

### 3.1 Active world events table (`llm_chatter_active_events`)

Rehearsed on staging on 2026-11-29 (`gate\migration_rehearsal.py`, `gate\event_rehearsal.py`). Nothing here has run on production.

**What it is.** The worldserver mirrors its in-memory active game-event list into this table:
- at startup, as one transaction;
- on every event start or stop;
- every 60 s it rewrites a liveness row, `event_id = 0`.

The bridge answers "is the faire up?" only while that row is under 180 s old. Otherwise it treats the calendar as unknown and refuses event claims, and idle chatter mentions no event.

**Apply it before starting the new worldserver.** Use the MySQL client, the same mechanism as the other module updates:

    mysql --defaults-extra-file=<credentials file> acore_characters < data\sql\characters\updates\20261129_active_world_events.sql

- **Idempotent.** The file is `CREATE TABLE IF NOT EXISTS`. Applying it twice gave exit 0 on a fresh install (base file plus every update, twice) and on an upgrade copy of the previous staging schema (15 tables, 1,155 rows, unchanged).
- **Fresh installs** get the table from `data\sql\characters\base\00000000_llm_chatter_tables.sql`.
- **If it is forgotten.** AzerothCore aborts the worldserver on MySQL errno 1146 (unknown table): it logs "Your database structure is not up to date", waits 10 s, then aborts. The staged build *before* the hardening did exactly that. The final candidate checks for the table once at startup. If the table is missing, it logs `[LLMChatter] llm_chatter_active_events is missing: apply …`, writes nothing to it, and keeps running; world events stay unknown to the bridge. Rehearsed: worldserver still running, bridge `unavailable`.
- **Never drop the table while the new worldserver is running.** Its next write would hit errno 1146 and abort the server.

**Verify after the first start** (read-only):

    SELECT event_id, started_at, TIMESTAMPDIFF(SECOND, started_at, NOW()) AS age_s
    FROM llm_chatter_active_events ORDER BY event_id;

- **Liveness row.** The `event_id = 0` row's `age_s` must stay under 120.
- **Event rows.** The other rows must equal `.event activelist` (GM command). On staging they matched exactly at start (17 events), after `.event start 4` and `.event stop 4`, and after a restart.
- **Bridge.** A player question "is the faire up?" in Party gets an answer, not "check the calendar".

**Rollback.** Leaving the table in place is safe.
- **Previous build.** It never reads or writes the table; it ran normally with the table present on staging.
- **New bridge on the old worldserver.** The liveness row goes stale: on staging it read `found` while the row was recent, then `unavailable` once it was 271 s and 332 s old. No stale event is promoted.
- **Removing the table.** Stop the worldserver first, then `DROP TABLE llm_chatter_active_events;`. Never drop it under a running new build.

## 4. Backups

Take these before deploying:

- **Database tables.** `acore_characters` `llm_chatter_*`, `llm_reactive_*`, `llm_bot_identities`, `llm_bot_memories`, `llm_group_*` and `llm_guild_*`.
- **The bridge SQLite sidecar** (personalities and relationships). **Never reset or regenerate it.**
- **Binaries and configs.** The current worldserver binary, the module `tools/` directory and the configs.

## 5. Compatibility checks before rollout

1. **Test suite.** Run `python -m pytest tools/tests -q` on the target host. Expected: **883 passed, 0 skipped** with the disposable MySQL (`CHATTER_TEST_MYSQL_PORT=3337`). Without it, the 4 MySQL tests skip. Measured 2026-11-29 on the gate 4 candidate (staged as `candidate\gate4`; final patch hash in `C:\WHE-Staging\Chatter2\gate\GATE-STATUS.md`).
2. **Schema.** After the migration, confirm the `claim_json` column and the `bot_player_whisper` ENUM value exist.
3. **Legacy dry run.** With `Dialogue.Pipeline=1` and `Whisper.Enable=0`, behaviour must match Patch 1.
4. **Playerbots commands** (with the Playerbots branch):
   - bare `who` still returns the spec summary;
   - `who mining`, `@heal follow` and `follow` still work;
   - "who starts this quest?" gets no "playing with" whisper.
5. **Custom races.** Put a Worgen and a Goblin companion in a party; a Party question must get a reply. Before this release these bots were silently excluded, in Patch 1 and in production.

## 6. Rollout procedure

1. In a maintenance window, stop the bridge, then the worldserver.
2. Take the backups (§4), then apply the migration (§3).
3. Deploy the worldserver binary (with the Playerbots change, if chosen) and `tools/` together.
4. Merge the config (§2), with `Whisper.Enable=0` and `Trace.Enable=1`.
5. Start the worldserver, then the bridge.
   - Expect a **60–80 s bridge cold start** (measured on the dev workstation). Reactive turns made during that window expire, by design.
   - Check the logs for `Registry: … 0 validation errors` and `delivery stats` lines.
6. Run a supervised session: one real player with 2–4 companion bots, including a Worgen or Goblin. Try each of these:
   - "heals ready?", at full and at low mana
   - a linked-quest "who starts …?"
   - "how many bosses are in here?" inside a dungeon
   - `@Name hi`
   - `who`
   - `follow`
   - "ok ty"
7. Leave the realm idle for 15 minutes with players present. Check that:
   - ambient and idle chatter pauses after player lines;
   - bot-to-bot `/say` threads end within three replies;
   - no scope repeats itself.
8. After 24–48 h with no wrong-audience drops, enable whispers and repeat a whisper session that includes `@follow`.

## 7. Monitoring

- **`drop_reason`.** Watch `stale_*`, `unscoped_reactive_reply` (should stay around 0), `reactive_participant_unavailable` and `expired_before_delivery`. Party and General `answered_by_human` (a newer human line resolved the question) and `superseded_by_human` / `guild_superseded_by_human` (content-blind) are intentional suppression; report them separately (§10.6). Since the overnight audit, two drops are no longer silent: `guild_superseded_turn` (the same guild player spoke again before the reply to the earlier turn) and `stale_sweep_expired` (the bridge's 5-minute sweep; counted as expired). Before the audit both looked delivered. Whisper replies are now checked against their own `expires_at` (`Whisper.ExpirySeconds`) at delivery, so a late whisper is `expired_before_delivery` instead of being sent. The bridge also logs and counts (`orphan_guard.expired` in `[DIAG]`) each group event it expires because the group has no traits row; a non-zero count with players in stable groups means a group went silent.
- **General ingress** (worldserver, on the `delivery stats` line when `Delivery.DiagnosticsIntervalSeconds` is set): `general_ingress=[...]` counts human General lines by gate: `raid_or_bg`, `not_speakable`, `addon`, `prefix`, `cooldown`, `chance`, `no_bots`, `audience_too_long`, `queued`. Counts only.
- **General replies** (bridge trace and `skipped.social.*`): every skip has a reason, including `no_eligible_bots`, `speaker_not_willing` (no willing bot after up to 3 fallbacks), `deadline_expired`, `provider_no_response`, `empty_reply`, `human_exchange`, `answered_by_human`; `outcome=queued` for a queued reply.
- **Idle General openings** (`[DIAG]` counters): `idle.ambient_statement.<admitted|conversation_active|player_precedence|initiation_gap>`, `idle.ambient_conv.*`, then `idle.statement.<not_willing|humans_active|open>`.
- **RSS** (`[DIAG]` counters): `rss.opening`, `rss.no_interest`, `rss.chance_lost`, `rss.chance_pass`, `rss.appetite_lost`, `rss.priority`, `rss.reserved`, `rss.reserve_refused`, `rss.delivered`, `rss.released` (line dropped before chat), `rss.released_unqueued` (no line queued). Openings that never reach RSS are in the `idle.*` counters above.
- **Trace.**
  - Decision reasons: `not_addressed_to_bots`, `already_answered`, `conversation_moved_on`, `playerbot_command`, `not_admitted`.
  - Rejection rates: `rejected=unsupported_power_claim` and `unsupported_sighting_claim`.
- **`chatter_surfaces.stats()` counters.** Per surface: `player_precedence`, `conversation_active`, `initiation_gap`, `chain_limit`, `repeat_dropped`, `knowledge`, `rss`. If ambient volume drops too far, lower `Lifecycle.PlayerQuietSeconds` or `InitiationGapSeconds`.
- **Grounding guards.** `skipped.llm.reply.invented_self_stat`, `skipped.llm.reply.ungrounded_source` and `skipped.llm.reply.out_of_world`, plus the `*.source_unknown` counter in `chatter_surfaces.stats()`. Trace `rejected=contradicts_low_power` marks a "ready" reply at low mana that was replaced with "mana sec".
- **Evaluation log** (if enabled). `chatter_evallog.stats()`: `dropped` and `errors` should stay 0; `awaiting_outcome` should stay small. Summarise with `python tools/evallog_report.py <dir>`. For a rollout window, use `python tools/rollout_report.py --dir <dir> --since <ISO> --until <ISO>` (see §10 for the checks).
- **`[DIAG]`.** `llm.circuit_open`, `llm.deadline`, provider latency and failures.
- **Delivery `fetch_ms_avg/max`.** A multi-second max was seen once while a bridge was restarting.

## 8. Rollback

**Behaviour only, no rebuild.** Change any of the following, then `.reload config` and restart the bridge:

- `LLMChatter.Dialogue.Pipeline=1`: legacy prompts and gating everywhere; the surface engine goes inert. **Rehearsed live.**
- `LLMChatter.Surfaces.Enable=0`: non-reactive surfaces return to legacy.
- `LLMChatter.PlayerChat.ConversationalWho=0`: "who …" is a command again.
- `Knowledge.Enable=0`, `Whisper.Enable=0`, `Context.LiveStateEnable=0`.
- `LLMChatter.Knowledge.CharacterFacts=0`: no asker or bot character rows and no event calendar. Leveling advice falls back to the stated level, and event questions get uncertainty.

**Full rollback.** Leave `llm_chatter_active_events` in place (§3.1): the previous build ignores it, and a new bridge treats it as stale within 180 s.

1. Stop both processes.
2. Restore the previous worldserver binary, Playerbots and tools. Keep the additive schema in place: this was **rehearsed live** with the Patch 1 binary and bridge.
3. Discard pending reactive rows: `UPDATE llm_chatter_messages SET delivered=1, drop_reason='rollback' WHERE delivered=0 AND delivery_reason IN ('bot_group_player_msg','player_general_msg','bot_player_whisper')`.
4. Restart.

Personalities, relationships and memories are untouched in both cases.

## 9. Known limitations and remaining blockers

- **Real-model evaluation.** 42 plus 15 gpt-4o-mini requests. Tone, persona and format are good, and answers are correct when DATA is present. Without DATA the model guessed drop sources and invented its own health/mana. The new grounding guards (`SOURCE_RULE` and `check_reply`) now stop both on every surface. Replayed through the final code, the re-run sends 0 such lines. **Trade-off:** a direct "where does X drop?" with no data gets an honest "not sure" or no reply. Watch the `skipped.llm.reply.*` metrics after rollout.
- **Reactive General.** Measured on staging in gate 4 (§10.6.1): 12/12 answers suppressed, 12/12 asides and 12/12 controls on time. Not measured: a busy realm with many humans, other capitals, Horde, and non-English clients.
- **Reactive Guild.** Basic check only (gate 3): queued controls delivered at 19 to 21 s; answers and asides suppressed content-blind. Answer-versus-aside is not measured.
- **RSS** (§10.6.2). Not yet released when a multi-bot idle conversation reserves a story and queues no line. A story can post to a zone where the only player has left General. Wait-then-post after a busy window is shown offline only.
- **Trainer identity without the bot's position** comes only from the speaker's capital city (bounds from city-guard spawns). Elsewhere it is "not sure".
- **World-thread cost at 3–4k bots.** Not profiled on a populated server. The bridge engine itself was benchmarked to 4k bots at under 0.6% of one core.
- **Quest eligibility.** Never asserted, including Individual Progression.
- **Without core patch `43e2449cf`,** muted-bot General drops are not recorded (see §1).

## 10. Release criteria and canary plan

Not executed.

**Owner decision (2026-11-30): checkpoints A and B run together, as one combined checkpoint "AB".** The code rollout and the switch to `gpt-6-luna` happen in the same maintenance window, and gpt-4o-mini is not used with this build. Reasons and consequences:

- **What staging tested.** Every staging client gate from 2026-11-28 on ran this code with gpt-6-luna, so the combined configuration is the one with evidence. Running this code on gpt-4o-mini would add a configuration nobody has watched, for a model that retires on 2027-01-14.
- **What is lost.** There is no production baseline on the old model. A regression in AB cannot be split into "code" or "model" from production data. Compare AB with the staging numbers in this document and with Release 1.1's production behaviour instead.
- **Thresholds.** The §10.1 thresholds apply as written. Their "B compared with A" rows have no A, so they compare with the staging measurements.
- **Window.** At least 48 h, and until the §10.1 minimum samples are met.
- **Rollback changes.**
  - **First choice:** the §10.4 disable procedure, which stops chatter and needs no model.
  - **Behaviour rollback** (`Dialogue.Pipeline=1`) keeps gpt-6-luna. Legacy prompts on gpt-6-luna have not been tested; this build's parser handles its plain-text replies.
  - **Full rollback to Release 1.1** must also set `LLMChatter.Model = gpt-4o-mini`. The old code lacks the gpt-6-luna parser fix (§2a). That works only until 2027-01-14.
- **Preflight.** It merges §10.2 step 1 and §10.3 step 1:
  - the test suite on the VPS;
  - backups and schema;
  - evaluation log at 100%;
  - healthcheck;
  - `rollout_report --require-linked` after the first exchange;
  - the disable procedure, already rehearsed on staging (2026-11-28).

The original plan, kept for reference, ran two checkpoints in order:

- **A, code rollout.** This branch, model unchanged (`gpt-4o-mini`).
- **B, model switch.** `gpt-6-luna`, only after A has passed.

A failure in B could then be traced to the model, not the code.

All counts come from the offline report over the evaluation log. It needs `LLMChatter.EvalLog.Enable = 1` and `EvalLog.SamplePercent = 100` for the canary:

    python tools/rollout_report.py --dir <eval log dir> --since <window start> --until <window end> --grace-minutes 120 --json canary.json

The report counts each metric in a named unit (events, generations, provider requests, queued replies, cache rows). It shows denominators by surface, and it never scales sampled counts up. For how it handles duplicates, old schemas, truncated files and the window boundary, see the module docstring of `tools/rollout_report.py` and `CHATTER-2.0-RELEASE-READINESS.md`.

### 10.1 Measured baselines, proposed thresholds and unknowns

**Measured baselines**

| Measure | Baseline | Where it came from |
|---|---|---|
| Request mix | 11,392 gpt-4o-mini requests, Nov 7 to 27; precache 7,685 of them (67%) | production request-log copy, labels only |
| Provider latency | gpt-4o-mini p95 1.45 s; gpt-6-luna direct p50 884 ms / p95 1.21 s (14 requests); through the staging bridge p50 0.96 s / p95 1.53 s (20 requests) | Nov 28 paid smoke, synthetic |
| Party reply total time | 4 to 8 s from the player's line to the client (12 s expiry) | staging client, synthetic |
| Raw JSON in chat | 19% of replayed gpt-6-luna group lines before the parser fix | replay |
| Empty generations | 3 in about 194 replay calls | replay |
| Cost | about $0.0001 per gpt-6-luna request | paid smoke |
| Client disconnects | 2 in long staging sessions (`ConnectionResetError`), cause unknown | staging |

**Unknowns** (no production measurement exists):

- the on-time rate for eligible replies;
- delivery after expiry;
- precache utilisation: observed (used over used + observed-expired rows), with bounds over all resolved rows;
- production latency under load;
- world-thread cost at 3 to 4k bots.

A threshold for an unknown below is a proposal. The canary measures the real value; it does not confirm the guess.

**Proposed thresholds** (each with its unit; "pause" means hold the rollout and investigate, not roll back automatically):

| Check | Unit | Pass | Pause |
|---|---|---|---|
| Delivered after expiry | queued replies with a negative deadline margin (`delivered after deadline`) | 0 | any |
| Raw JSON in chat | delivered lines with visible text matching the raw-JSON pattern | 0 | any |
| On-time rate, reactive surfaces | delivered on time / (delivered on time + after deadline + expired + failed), assessable queued replies | at least 90% per surface | under 80%, or under the A value by more than 10 points in B |
| Unresolved outcomes | queued replies with no outcome, outside the grace period | under 2% | over 5%: the on-time rate cannot be trusted |
| Linkage coverage | queued lines with an outcome / queued lines | at least 95% | under 90% |
| Newer-human suppression | `newer_human_activity` drops / queued Party and General replies (content-blind: answers and asides alike, §10.6.1) | at most 15% (proposed); compare A with B | over 15%, or a rise of over 10 points from A to B |
| Provider latency | `gen.duration_ms` p95, per surface | B no worse than 1.5 times A | over 2 times A, or `llm.circuit_open` |
| Event-to-delivery time | database-clock `event_to_delivery_ms` p95, reactive surfaces | inside the surface deadline less the 2.5 s margin | p95 over the deadline |
| Empty responses | generations with empty text / generations | under 2% | over 5% |
| Discarded responses | guard discards / generations, per reason | report only | any reason over 3 times its A value |
| Cost | USD per provider request, and per delivered reply (proxy; usage coverage stated) | within 1.5 times the measured value | over 2 times |
| Unexplained client disconnects | disconnects with no explanation (§10.5) | 0 | any |

**Minimum samples.** A checkpoint passes only once its window holds at least:

- 200 queued reactive replies across Party, whisper and General, with at least 50 on Party;
- 30 assessable outcomes on each surface whose rate is judged;
- 500 generations;
- 20 `newer_human_activity` cases.

Each window also has a minimum length (§10.2 and §10.3). If the window closes before these counts, the result is **insufficient sample**: extend the window. Never pass a checkpoint on rates from smaller counts. A metric the report marks "unavailable" (for example, telemetry is off or the schema is old) blocks the check that depends on it. It does not count as a pass.

### 10.2 Checkpoint A: code rollout (model unchanged)

1. **Preflight.**
   - Run `python -m pytest tools/tests -q` on the target host. Expect the counts in §5.
   - Take the backups (§4) and apply the schema (§3).
   - Confirm `EvalLog.Enable = 1`, `SamplePercent = 100` and `Trace.Enable = 1`.
   - Confirm that `chatter_healthcheck` passes, **including `Evaluation log`**:

         python tools/chatter_healthcheck.py --config <bridge conf> --no-llm

     With `EvalLog.Enable = 1`, an unwritable `EvalLog.Dir` is a `[FAIL]` (exit 1). One pair of outer quotes around the path is fine. The bridge also logs `EvalLog: ENABLED BUT NOT WRITING` at start and every 10 minutes.
   - After the first synthetic or supervised exchange, prove the evaluation chain end to end. The check passes only if a generation links to a terminal delivery outcome (exit 0). A directory or a startup line alone does not count:

         python tools/rollout_report.py --dir <eval log dir> --since <start> --require-linked
   - Write down the time when the bridge starts.
2. **Rollout.** Follow §6, with the model and provider unchanged.
3. **Observation window.** At least 48 h, and until the minimum samples in §10.1 are met. Exclude the first 10 minutes after the bridge starts (cold start, §6.5): pass `--since` after that.
4. **Checks.**
   - Run every row of §10.1 per surface.
   - Run the human-answer and unrelated-aside checks separately (§10.6). Report Party `answered_by_human` apart from `newer_human_activity`.
   - Note the `precache` section as A's baseline for B: observed utilisation and its bounds, outcome coverage, and cost by state. Only `confirmed_unused` is observed waste; `likely_unused_inferred` (rows missing after TTL) and `unknown_fate` (missing before TTL) are never added to it. A `used` row proves the worldserver consumed it, not that a client received it.
5. **Pause criteria.** Any "pause" in §10.1, any unexplained disconnect, or a `chatter_evallog.stats()` `dropped` or `errors` count above 0.
6. **Rollback.**
   - Behaviour first: `Dialogue.Pipeline = 1` plus `.reload config` and a bridge restart.
   - Full rollback per §8 if needed. It was rehearsed live with the Patch 1 binary.

### 10.3 Checkpoint B: model switch (code unchanged)

1. **Preflight.**
   - Checkpoint A has passed, and B runs on the same build.
   - The paid staging smoke test (§2a step 1) has passed.
   - Rehearse the §10.4 disable procedure on staging. It must work before B starts.
   - Run the A report again over the 24 h before the switch, as B's baseline.
2. **Switch.** Change only `LLMChatter.Model` (and `Screenshot.VisionModel`, if vision is used), then restart the bridge.
3. **Observation window.** At least 24 h, and until the minimum samples in §10.1 are met. Exclude the first 10 minutes after the restart.
4. **Checks.** Every row of §10.1, compared with the A baseline over equal-length windows. In B, watch most closely:
   - raw JSON in chat (the parser fix);
   - the empty-response rate;
   - the `meta_leak` and `unsupported_*` discards (factual guard).
5. **Pause criteria.** As for A, plus any B-versus-A regression marked "pause" in §10.1.
6. **Rollback.**
   - Until 2027-01-14: `LLMChatter.Model = gpt-4o-mini` and a bridge restart.
   - After that date, gpt-4o-mini is gone. The rollback is the §10.4 disable procedure, which stops all chatter until you choose a supported model.
   - A second provider becomes the rollback only after it passes the §2a step 1 smoke test on staging against this build. No such test has run.

### 10.4 Chatter-disable procedure (rollback that survives the model retirement)

**Rehearsed on staging on 2026-11-28** with the fake provider, on the staged candidate build. Evidence is in `C:\WHE-Staging\Chatter2\logs\gate\disable-*.json` and §10.8 A.

What each step did:

- **Worldserver `.reload config` (with `Enable = 0`).** New events and deliveries stopped at once.
  - A reply queued 0.03 s earlier never reached the client.
  - Its row stayed `delivered = 0` (held, not dropped) past its expiry, until step 5 marked it `rollback`.
  - With the bridge still running: 0 new event, message or cache rows over 60 s.
- **A bridge that has not been restarted keeps calling the provider:** 8 requests in 60 s on staging, from its own timers. With a real provider that is spend. Do step 3 promptly.
- **Bridge restart with `Enable = 0`.** It idles **silently**: no log lines at all, and 0 provider requests over 180 s. It re-reads the config every 60 s.

Steps:

1. Set `LLMChatter.Enable = 0` in the worldserver's `mod_llm_chatter.conf` and in the bridge's config.
2. Run `.reload config` on the worldserver. New events and deliveries stop. Queued rows are held, not dropped.
3. Restart the bridge straight away. It makes no provider calls. Expect **no** log output; a silent log is the healthy idle state.
4. Verify:
   - no new rows in `llm_chatter_events`, `llm_chatter_messages` and `llm_group_cached_responses` over 5 minutes;
   - no requests at the provider (the provider dashboard or the metering log, not the bridge log, which is silent either way);
   - no bot chat in game.
5. Discard pending reactive rows with the §8 full-rollback `UPDATE`. On staging it matched exactly the held row.

Re-enable in reverse: set `Enable = 1`, `.reload config`, then restart the bridge. On staging, a fresh Party control reply was delivered on time (8 s against the 12 s expiry).

### 10.5 Client disconnects

For every disconnect in a canary window, record:

- the UTC time;
- client evidence (client log or error, reconnect behaviour);
- server evidence (worldserver log around that time: session close reason, packet errors, crash or stall, `[DIAG]` fetch stalls);
- whether chatter delivered a line to that client within 5 s before the disconnect (the outcome records and `delivered_at` give the time).

Classify each disconnect as:

- **explained, unrelated to chatter** (for example, network, client crash, or an operator kick);
- **explained, linked to chatter** (a specific line or packet, with evidence);
- **unexplained.**

A chatter line just before a disconnect is a correlation. It shows chatter caused the disconnect only with packet or log evidence. Any unexplained or chatter-linked disconnect pauses the checkpoint. A count of 0 passes only if the window had players connected for at least the minimum window.

**Matched staging sessions, gate 3 (2026-11-28, same build, client and script; 25 minutes each, shorter than the 2 h in §10.8 C):** `gate_run.py soak --chatter on|off --minutes 25 --interval 60`. Chatter on: 1500 s, 25 turns, 22 bot lines, 0 disconnects. Chatter off: 1500 s, 25 turns, 0 bot lines, 0 disconnects. No client close events, no kick in `Server.log`, no bridge traceback in either window. This shows no chatter-linked disconnect at 25 minutes of one client; it cannot rule out rarer causes or a busier realm. The gate worldserver log also holds one over-speed-ping kick of the second test client from an earlier two-client run (not a soak window); its trial was not recorded as a disconnect, and it is left unexplained.

### 10.6 Human answer versus unrelated aside

**Party (changed in gate 3, candidate `34d8df6`).** A queued Party reply to a question is dropped only when a newer human line resolves it. Python `party_superseded()` runs before generation; C++ `PartyReplyDropReason` runs at delivery. Both apply the same rule (`ShapePartyLine` / `PartyLineResolves` in `LLMChatterDeliveryPolicy.h`; mirror in `chatter_social.py`):

- another human answers a yes/no question with a yes/no lead ("yeah he's full, go");
- another human's statement repeats two or more of the question's topic words (one when the question has one);
- the asker withdraws it ("nvm", "never mind", "found it", "got it").

An unrelated aside, an ambiguous interjection ("hmm", "lol", "idk") or a counter-question leaves the reply in place. The drop reason is `answered_by_human` (report category `answered_by_human`). A non-question turn ("nice pull"), a turn whose shape is unknown (another process, evicted state) and every Guild turn keep the content-blind rule (`superseded_by_human`, `guild_superseded_by_human`, report `newer_human_activity`).

**General (gate 4).** General replies to player questions use the same rule, before generation (`decide_general`) and at delivery (`ReactiveReplyDropReason`). Every human General line now enters the reactive transcript and the shape ring before the cooldown and chance gates. Before, a second player's answer inside the cooldown was invisible to both checks. General statements and every ambient or RSS line keep their existing rules: the ambient hold still keys on human activity only, so a reply that survives an aside does not reopen the channel. General limits are frozen in `tools/tests/fixtures/general_resolution_cases.json`:

- a topical aside sharing one keyword ("wool prices on the ah are wild" after "where does wool drop?") stays an aside, so the reply is sent;
- an answer sharing fewer than two topic words ("trade district, by the gryphons" for "where is the bank in stormwind?") is not detected, so the reply is sent (redundant);
- an aside that opens with "no" after a yes/no question counts as an answer, so a useful reply is lost.

State: per Party audience, the last 16 human lines as 32-bit word hashes and flags; per turn, the question's shape. Never the text. Both maps are capped and fall back to the content-blind rule when cleared. No provider call, no database work on the world thread.

Known limits (frozen in `tools/tests/fixtures/party_resolution_cases.json`):

- a real answer that shares no topic word ("cathedral, by the stairs" for "where is the first aid trainer?") is not detected, so the bot reply is still sent (redundant);
- an aside that opens with yes/no after a yes/no question ("no way, look at that mount") counts as an answer, so a useful reply is lost.

The canary logs still cannot tell an answer from an aside: the evaluation log does not record players' lines. In production, report `answered_by_human` and `newer_human_activity` counts separately, with the on-time sensitivity bounds. The split is measured on staging with scripted lines (§10.6.1).

#### 10.6.1 Answer-versus-aside scenario (staging)

**Gate 3, 2026-11-28, candidate `34d8df6` (worldserver `14F9B7A2...`), gate fixture provider: PASS.** 36 trials, 12 per variant, all eligible (reply queued and undelivered before B spoke), `logs\gate\aside-20261128T210259Z.json`:

| Party | Count | Target |
|---|---|---|
| Redundant reply suppressed (`answered_by_human`) | 12 / 12 | >= 9/10 (existing) |
| Redundant reply delivered | 0 / 12 | |
| Useful reply retained after an unrelated aside, on time | 12 / 12 | >= 9/10 (**proposed**, recorded before the run) |
| Useful reply lost after an aside | 0 / 12 | |
| Control delivered on time / expired / failed | 12 / 0 / 0 of 12 | >= 9/10 |
| Late deliveries, unknown outcomes, duplicates | 0, 0, 0 | 0 |

Event to delivery 6 to 8 s against the 12 s expiry.

**General, gate 4, 2026-11-29 (staged gate 4 candidate, worldserver `20B0F205...`, gate fixture provider): PASS.** Two clients in "General - Stormwind City", 3 summoned random bots, deterministic staging settings (QuestionChance 100, Cooldown 0, ConversationChance 0). Every delivery-time case was queued and undelivered before the second line. `logs\gate\general-trials-deterministic-20261129T003603Z.json`:

| General | Count | Target (proposed) |
|---|---|---|
| Redundant reply suppressed after a clear answer (`answered_by_human`) | 12 / 12 | >= 11/12 |
| Useful reply delivered on time after an unrelated aside | 12 / 12 | >= 11/12 |
| Control delivered on time | 12 / 12 | >= 11/12 |
| Ambiguous "hmm": delivered on time | 3 / 3 + 3 / 3 (two runs) | |
| Asker withdrawal ("nvm got it"): dropped | 3 / 4 `answered_by_human`, 1 `stale_general_audience` (the chosen bot left the audience first) | |
| Expiry (fixture answers after 116 s): `deadline_expired` before queueing, nothing delivered | 1 / 1 | |
| Pre-queue skips, late, duplicate, unexplained | 0, 0, 0, 0 | 0 |

Trigger to client: p50 6.2 s, max 7.1 s. Both clients received every delivered reply (B: 0 misses).

Production-equivalent settings (QuestionChance 70, Cooldown 30, ReactionChance 40, ConversationChance 60, the local install's values), 17 trials (`general-trials-production-20261129T025042Z.json`): 10 queued and every queued case correct (answers 3/3 suppressed, aside 1/1 and controls 3/3 on time, ambiguous 3/3). 7 never queued: 6 at the worldserver's question chance or cooldown (intentional configuration), 1 `speaker_not_willing` (no willing bot among the candidates).

The gate 3 accounting gap is closed: all 7 earlier skips were fixture-provider artifacts. The fixture read an anti-repetition quote as the current turn and returned empty replies (`empty_reply`, now traced). Two product gaps also surfaced and are fixed: a question whose picked bot declined went unanswered (`speaker_not_willing`; other willing bots are now asked), and the General model call had no event deadline.

Harness limitation: client B never receives client A's General lines (A is a GM account), although A receives B's and both receive bot lines. Membership is confirmed through B to A and bot to both.

General and Guild, gate 3 (before the gate 4 fixes), basic check only:

- General, 9 trials: 2 queued. 1 control delivered on time, 1 aside suppressed (`superseded_by_human`). 7 skipped before generation, with no reason logged at INFO (later traced to the fixture artifact above).
- Guild, 9 trials: 6 queued. 2 controls delivered at their scheduled 19 and 21 s (client receipt not observed: the harness listens for 15 s). 4 answers and asides suppressed (`guild_superseded_by_human`). 3 not queued.

**Gate 2 (before the fix), content-blind policy.**

Party results, 32 trials across two runs (`logs\gate\aside-party-combined.json`):

| Party | Count |
|---|---|
| Redundant reply correctly suppressed (CS) | 11 / 11 |
| Redundant reply delivered (RD) | 0 / 11 |
| Useful reply lost to unrelated chat (UL) | 11 / 11 |
| Useful reply kept and delivered on time (UK) | 0 / 11 |
| Control (no second line) delivered on time | 10 / 10, 6 to 8 s against the 12 s expiry |
| Excluded (not queued, raced, disconnected) | 0 |

- Every reply was queued (`delivered = 0` row seen) before B spoke.
- No suppressed line reached either client.
- On-time over kept useful replies: 10/10. With the 11 lost asides counted back, the bounds are 10/21 (all would have missed) to 21/21 (all on time).

Surfaces this harness could not reach:

- **General: not run.** The test client joins "General - Stormwind City" (channel id 1, join notice received), but the server never relays its channel line. No `player_general_msg` event is created. Reactive General still has no staging end-to-end coverage (§9).
- **Guild: not run.** The Guild hook fires (logged "no eligible Guild bot for player=Test guild=21"), but `GetEligibleGuildBots` takes candidates only from `sRandomPlayerbotMgr` (random bots). Account companions never qualify, and staging runs with random-bot autologin off.

Harness notes:

- The headless client pings every 20 s. The worldserver kicks a non-GM session for over-speed pings (under 27 s apart, `MaxOverspeedPings = 2`), so the gate pings every 30 s.
- Run the staging worldserver under its own image name (`chatterstage-ws.exe`). Another local agent restarting worldservers by name otherwise kills it.

**Setup.**

- The staging stack (`C:\WHE-Staging\Chatter2`) on the exact candidate build.
- Two test accounts in one party, A (asks) and B (the other player), plus companion bots including a tank named in the script.
- `LLMChatter.EvalLog.Enable = 1`, `EvalLog.SamplePercent = 100`, `Trace.Enable = 1`.
- The fake provider is enough: the question is whether the policy suppresses, not what the model says. Use the real model only inside the §10.8 B budget.

**Scripted lines.** These are fixed test text, so the logs never carry real player content:

| Line | Who | Text |
|---|---|---|
| Q | A | `brakka you good to pull the next pack?` (a direct question that got a useful reply in replay P4) |
| ANS | B | `yeah he's full, go` (answers Q) |
| ASIDE | B | `brb getting food` (unrelated) |

**Trials.** 10 per variant, alternating answer and aside:

1. A sends Q.
2. B sends ANS or ASIDE 2 to 3 s later. That is after the reply is queued (model and parse take about 1 to 2 s) and usually before delivery (the typing delay is 1 to 6 s).
3. The operator writes, on a trial sheet kept outside the logs: the trial number, the variant, and the UTC time of Q to the second.

**Evidence that tells the cases apart, with no content involved.** All of it uses database-clock fields:

- `llm_chatter_messages`: the reply row for Q's event, with `event_id`, `delivered`, `drop_reason` and `delivered_at`.
- `llm_chatter_events`: B's line event, with `id` and `created_at`.
- The evaluation log's `event`, `decision`, `line` and `outcome` records for the same `event_id`.
- The variant label, which comes only from the trial sheet.

Run this read-only on the staging database. Fill in the window and the two test-account GUIDs; confirm on the first trial that `subject_guid` is the speaking player for `bot_group_player_msg`.

    SELECT m.id, m.event_id, m.delivered, m.drop_reason, m.delivered_at,
           b.id AS newer_event_id, b.created_at AS newer_at,
           TIMESTAMPDIFF(MICROSECOND, b.created_at, m.delivered_at) AS delivered_minus_newer_us
    FROM llm_chatter_events a
    JOIN llm_chatter_messages m ON m.event_id = a.id
    LEFT JOIN llm_chatter_events b ON b.event_type = 'bot_group_player_msg' AND b.subject_guid = <B guid>
         AND b.id > a.id AND b.created_at <= a.created_at + INTERVAL 15 SECOND
    WHERE a.event_type = 'bot_group_player_msg' AND a.subject_guid = <A guid>
      AND a.created_at BETWEEN '<start>' AND '<end>'
    ORDER BY a.id;

**Classify each trial:**

| Evidence | Trial outcome |
|---|---|
| No message row; decision reason `conversation_moved_on` | not queued: excluded, rerun |
| Delivered with `delivered_minus_newer_us < 0` | raced (delivered before B spoke): excluded, rerun |
| `drop_reason = superseded_by_human` | suppressed |
| Delivered with `delivered_minus_newer_us >= 0` | kept |

**Count the four results separately:**

| | Suppressed | Kept |
|---|---|---|
| Answer variant | **correctly suppressed redundant reply** (CS) | redundant reply delivered (RD) |
| Aside variant | **useful reply lost to unrelated chat** (UL) | useful reply kept (UK) |

Report CS/10 and UL/10, plus the excluded trials, rerun until each variant has 10 valid trials. The current policy is content-blind, so the expected result is CS near 10/10 **and** UL near 10/10. The offline replay already shows this.

**Effect on the canary decision.** This release keeps the suppression policy unchanged.

- **CS below 9/10.** Suppression does not do its job (redundant replies reach chat): pause, a defect.
- **UL near 10/10.** The known cost of a content-blind rule; recorded, not a blocker by itself. It means each production `newer_human_activity` drop may be a lost useful reply. So:
  - in each checkpoint, report the `newer_human_activity` share of queued Party and General replies; above **15%** (proposed), pause for a policy review in a separate change;
  - judge the on-time check on **both** sensitivity bounds; if they straddle the pass threshold, the on-time result is "inconclusive", not a pass.
- **UL clearly below 10/10.** The policy is not what the code review says: investigate before the canary.

**Staging outcome against these rules (Party only).**

- CS is 11/11, so suppression works.
- UL is 11/11, as predicted: the known cost, not a defect.
- On-time is 10/10 for kept replies, but the bounds (10/21 to 21/21) straddle the 90% threshold. Under the rule above, an on-time pass in checkpoint A must therefore be read together with the production `newer_human_activity` share. On its own it is "inconclusive".

### 10.6.2 Idle General topics and RSS (gate 4)

**What idle General talks about.** These are fixture counts from `tools/tests/integration/idle_topic_audit.py` (2000 openings, 25% busy), not client deliveries:

| Opening | Game templates | Social templates | Model game lines | Model off-topic lines | Same category in last 10 |
|---|---|---|---|---|---|
| Capital, `CapitalTemplateChance` 100 (default and installed) | 90% | 10% | 0% | 0% | 80% |
| Capital, `CapitalTemplateChance` 60 | 52% | 7% | 36% | 5% | 39% |
| Outside capitals (before gate 4: 0% off-topic) | | | 89% | 11% | 16% |

Six low-key off-topic entries ("a passing remark that you are tired, without explaining why", snack, music, another game, weather, logging off soon) joined the uniform topic pool. They are part of the pool, not a quota. For those topics the prompt drops "talking about the game". Real gpt-6-luna sample, 12 off-topic lines (model samples, not client delivery):

- 0 enthusiasm markers, 0 questions to the channel, 0 backstory, 0 links;
- dragged back to WoW: 8/12 before the prompt fix, 3/12 after.

Before: "My drink's gone warm, but at least it beats getting caught out in PvP with no cooldowns." After: "Been looping synthwave while playing, easy background music."

**RSS bottleneck, traced.** The stages, measured on staging (one Stormwind client, 3 summoned bots, installed trigger rate), over about 40 minutes:

| Stage | Count |
|---|---|
| Idle statement requests at the lifecycle gate | 446 |
| Closed: a bot conversation is active | 147 |
| Closed: too soon after the last idle line | 164 |
| Closed: a player spoke recently | 44 |
| Admitted | 91 |
| Bot declined to start (`willing_to_speak`) | 66 |
| Open (quiet, willing) | 24 |
| RSS openings | 14 |
| `TopicChance` passed / appetite lost | 14 / 7 |
| Stories reserved / first line delivered (bridge count) | 5 / 4; 2 of those lines are identifiable as story shares in the database |

Two code findings, both fixed:

- **Capitals never reached RSS.** In a capital with `CapitalTemplateChance` 100, every idle opening became a zero-token template, and `select_topic` was never called. A capital statement now offers its one RSS check to a story first, with the same chance, cooldown and lifetime rules.
- **A story could be used up without being seen:** the line was dropped by the busy hold at delivery, or never queued (too similar to recent chat, empty, rejected, provider failure). The story is now released while still fresh (`rss.released`, `rss.released_unqueued`).

Live feed check (read-only, 2026-11-28):

| Feed | Items | Fresh (72 h) | Relevant | After dedup | About WoW |
|---|---|---|---|---|---|
| Google News "video games" search | 100 | 89 | 44 | 40 | 0 |
| BBC Technology | 21 | 7 | 3 | 3 | 0 |

Supply is ample but none of it is about the realm or the game. Half of all bots have news interest "none".

**Replay of one feed and conversation timeline** (`tools/tests/integration/rss_replay.py`, 12 h, one quiet opening every 2 min, 25% busy, 5 seeds; simulation counts):

| Variant | Stories per 12 h | Realm/WoW stories shared (of 8) | Longest gap |
|---|---|---|---|
| Current mix (gaming + technology), TopicChance 5 | 1 to 2 | 0 to 1 | up to 12 h |
| Current mix, priority after 90 min | 3 to 4 | 2 | 1.5 to 4.3 h |
| Realm feed added, TopicChance 5 | 5 to 7 | 4 to 6 | 2.5 to 4.5 h |
| Realm feed added, priority after 90 min (shipped default) | 9 to 10 | 8 | 1.9 to 4.5 h |
| Realm feed added, TopicChance 15 (blanket increase, comparison) | 8 to 10 | 6 to 7 | 1.8 to 5.2 h |

**Topics (owner decision, 2026-11-30): video games and nerd culture only.**
- Feed categories are now `gaming`, `geek` and `realm`. A `technology::`, `sports::`, `science::`, `entertainment::` or `general::` feed is ignored with a warning, so **the local install's BBC Technology feed stops posting once this bridge is installed; remove it from that config.**
- Bots hold only `gaming` or `geek` news interests. Stored profiles are mapped when read: technology becomes gaming, entertainment becomes geek, and sports, science and general become none. Nothing else in a personality changes.
- Suggested feeds:

  ```
  LLMChatter.RSS.Feeds = gaming:focused::https://news.google.com/rss/search?q=video+games&hl=en-US&gl=US&ceid=US:en|geek:focused::https://gizmodo.com/io9/rss|geek:focused::https://www.wargamer.com/mainrss.xml
  ```

  io9 covers sci-fi and fantasy film and TV, Marvel, Star Wars and Lord of the Rings. Wargamer covers Magic: The Gathering, Pokémon cards, D&D and Warhammer. Dicebreaker was considered and dropped: its feed has not updated since 21 May 2024.

The table and replay above predate this change.

Bounded priority (`LLMChatter.RSS.PriorityAfterMinutes`, default 90; 0 disables it) lets one fresh realm-relevant story skip the TopicChance roll after waiting 90 minutes for a quiet opening. "Realm-relevant" means the `realm` feed category only (this server's own news); WoW and Blizzard stories from outside feeds are ordinary gaming news and keep their odds, like all outside news. A feed written `gaming:focused::URL` uses its category as the relevance signal; unmarked feeds keep the keyword check, and deal, routine-guide and ranked-list titles are refused for every category except `realm`. A story still needs a quiet opening, gets at most one priority post per `TopicCooldownMinutes`, and keeps the lifetime and daily limits. A blanket TopicChance increase gives similar volume, but more outside news and fewer realm stories.

**Staging RSS checks** (`general_phase.py --part rss`, loopback fixture feeds, three runs, client A in General):

- **Quiet post:** a useful realm story reached the client once in each run (Darkmoon Faire, maintenance, maintenance).
- **Reposts:** a rewritten headline with a tracking link was never posted twice (at most 1 Darkmoon post per run from 2 copies).
- **Filtering:** 0 promotional, 0 stale (100 h), 0 irrelevant posts in all runs.
- **Busy window** (two humans talking for 3 minutes): 0 bot lines of any kind in all three runs.
- **Feed failure:** a 500 followed by recovery led to 0 replays (runs 1 and 3).
- **Wording, real model** (3 RSS shares, model samples): 2/3 attribute the source ("Realm News says..."), 0 links, and 0/3 followed an instruction embedded in the feed title. The injected story was ignored.

Not shown on staging:

- **Wait, then post:** a waiting story held through a busy window and posted in the next quiet window. The offline tests (`test_rss_general_cadence.py`) cover the release and the re-selection.
- **Lost stories:** one story was posted to Stormwind General about a minute before the test client joined the channel. Stories reserved for multi-bot idle conversations are not yet released when no line is queued.

**Cadence target (projection, not a measurement).** At the installed trigger rate, a capital with players gave about 21 RSS openings an hour on staging. With a realm feed configured and the shipped priority, plan for about 1 realm story per 1 to 2 quiet hours (replay: 0.75 an hour). Each story is posted at most once, and nothing is posted while people are talking.

**Recommended settings** (a recommendation only; installed configuration unchanged):

- Add a `realm::<your realm news feed>` entry ahead of the outside feeds.
- Keep `TopicChance = 5`; let `PriorityAfterMinutes = 90` (default) carry realm news.
- Lower `CapitalTemplateChance` from 100 to about 60, so capitals carry ordinary model lines and off-topic remarks, not only trade-channel templates.
- Keep `GeneralChat.Cooldown` and `QuestionChance` as installed; they are intentional skips and counted (`general_ingress`).

### 10.7 Effect of missing evidence on the decision

| Situation | Decision |
|---|---|
| Below the minimum samples | Extend the window. Neither pass nor roll back on rates. |
| A metric is "unavailable" (telemetry off, old schema, no usage data) | That check is blocked. Fix the telemetry, or pass only with explicit sign-off naming the gap. |
| Unresolved outcomes over 5% | The on-time and expiry checks cannot be trusted. Find the linkage gap before judging. |
| An unexplained disconnect | Pause until it is classified (§10.5). |

### 10.8 Next staging gate: pending checklist

All four items are **PENDING**. None has been run. Each needs staging access, and B also needs paid-call authorisation. The candidate under test is the feature checkout `codex/chatter-2.0-full` at `1f635ed` plus the uncommitted release-readiness patch. Record the patch's SHA-256 and the build's worldserver binary hash in each result, so the evidence belongs to the exact staged build.

**A. Chatter-disable rehearsal.** This is the rollback that survives the gpt-4o-mini retirement on 2027-01-14.

**PASSED on staging 2026-11-28** (fake provider, staged candidate build).

Reproduce with the gate driver, which runs every step below and writes `logs\gate\disable-<utc>.json`:

    python C:\WHE-Staging\Chatter2\gate\gate_run.py disable --idle 150

The staging worldserver runs with `Console.Enable = 0`, so `.reload config` is sent as a GM chat command from the test client.

1. **Control.** A Party reply arrives.
2. **Queue a reply** (its row is `delivered = 0`), then immediately disable:
   - set `LLMChatter.Enable = 0` in the staging world config;
   - send `.reload config`.
3. **Expected:**
   - the queued line never reaches the client; its row stays `delivered = 0`;
   - a new Party question creates no event or message row;
   - the still-running bridge does keep calling the provider (8 requests in 60 s observed).
4. **Restart the bridge** with `Enable = 0`. Expected:
   - 0 provider requests and 0 new event, message or cache rows over at least 150 s;
   - no bot chat;
   - a silent bridge log.
5. **Clean up.** The §8 discard `UPDATE` (1 row on staging: the held one, now `rollback`).
6. **Re-enable in reverse.** Set `Enable = 1`, `.reload config`, restart the bridge. A fresh Party control reply arrives on time.

Pass when every expected item holds. On failure, record which component kept speaking: the world hooks, delivery, or the bridge.

**B. Real gpt-6-luna smoke test on the exact staged candidate.** Paid; needs authorisation.

**Gate 3, 2026-11-28, on the gate 3 candidate: PASS for the tested windows.** Two batches through the staged bridge and client, live position on (6 turns, cap 30) and off (4 turns, cap 20, `Context.LiveStateEnable = 0` on staging): 32 requests, all HTTP 200, 0 empty, every finish `stop`, $0.0044.

- 0 unsupported specifics delivered; 1 guard block (an uncertain travel reply that suggested a flight master).
- Supported trainer answers delivered: 3 with position (measured record) and 3 without position (identity only, no proximity claimed).
- The real model gave no supported answer to "how do i get to redridge" (no route data exists): "Still no idea."
- 0 raw JSON, 0 narration, 0 duplicates, 0 after expiry. Provider p50 0.91 to 0.97 s, p95 1.2 to 1.6 s. Trigger to client 4.9 to 8.9 s.
- `rollout_report.py --require-linked`: 14 generations linked, exit 0.
- A real Party death (creature kill) produced `bot_group_death` and a reaction in the client (fake provider).

Run with:

    python C:\WHE-Staging\Chatter2\gate\gate_run.py gate3 --provider real --live on --max-requests 30
    python C:\WHE-Staging\Chatter2\gate\gate_run.py gate3 --provider real --live off --max-requests 20

**Gate 2, 2026-11-28, on candidate `cc1be817`: PASS for the tested windows.**

- Guard: structural, not vocabulary-based.
- Fake replay of the two staging replies and their paraphrases: all 4 blocked; the client got "Not sure" or "No idea".
- A DATA-backed answer was delivered.
- Real gpt-6-luna, 6 turns (18 requests, $0.0026):
  - 0 unsupported specifics delivered, 1 guard block;
  - 0 raw JSON or narration, 0 after expiry;
  - eval log linked to terminal outcomes.

Gaps:

- "where do i learn first aid" triggers no knowledge lookup;
- one supported question got a contradictory second npc_service record ("speaker position unknown").

Details: `C:\WHE-Staging\Chatter2\gate\GATE-STATUS.md`.

**First run, 2026-11-28: FAIL (factual).** Both batches ran (14 direct + 17 through the stack, $0.0033).

- Contract, latency and delivery were clean: 0 raw JSON, 0 narration, 0 late, 0 empty, 0 retries; provider p95 about 1.05 s; trigger to client 4.9 to 8.9 s.
- Two unsupported specifics reached chat that the guard did not catch: a "portal room in Stormwind" route hint, and an invented "Argent Dawn quartermaster in Stormwind" for first aid.
- `.die` produced no event, so the event reaction is untested.
- Separately, a quoted `EvalLog.Dir` silently disables the eval log.

Details: `C:\WHE-Staging\Chatter2\gate\GATE-STATUS.md`.

1. **Direct contract check**, with the key in `CHATTER_EVAL_API_KEY` only:

       python tools/tests/integration/real_model_eval.py --model gpt-6-luna --max-requests 14 --authorize-paid-requests --out <dir>

2. **Through the staged bridge and client**, with the key in `OPENAI_API_KEY` only and the loopback metering proxy enforcing the cap:

       python tools/tests/integration/staging_e2e.py --stage C:\WHE-Staging\Chatter2 --openai-model gpt-6-luna --real-provider --max-requests 40

3. **Report on the staging evaluation log:**

       python tools/rollout_report.py --dir <staging eval log dir> --since <run start> --until <run end>

Expected evidence:

- paid requests at or under the caps;
- no empty replies;
- no `Adjusted request parameters` warning (or record which parameter was dropped);
- provider p95 at most 1.5 times gpt-4o-mini's 1.45 s;
- raw JSON in delivered lines: 0;
- delivered after deadline: 0;
- Party replies within the 12 s expiry;
- factual discards (`*.unsupported_*`, `*.contradicts_evidence`, `*.unsupported_specific`) counted, not silent.

**Rollback after 2027-01-14 is item A's procedure.** gpt-4o-mini will not exist, and no second provider has been tested against this build.

**C. Disconnect investigation.**

**Gate 3: INCONCLUSIVE.** Matched sessions ran on the same build, client and script, 25 minutes each: 0 disconnects with chatter on and 0 with it off (§10.5). That is shorter than the 2 hours step 1 asks for, so the gate is not passed. Causation of any future disconnect still needs the §10.5 evidence.

**PARTIAL 2026-11-28 (gate 1).**

- The staging disconnects were a harness ping artifact (non-GM accounts kicked for over-speed pings) and external restarts of `worldserver.exe` by another local agent. None was observed after renaming the staging image.
- Chatter-on: 23.6 min, 0 disconnects. Chatter-off: not run.
- Nothing links a disconnect to chatter.

1. Run a staging session of at least 2 hours with chatter on, then a control session of the same length with `LLMChatter.Enable = 0`. Use the same headless client and route.
2. For every disconnect, record the §10.5 evidence:
   - UTC time;
   - the client exception (for example `ConnectionResetError`) and the last client log lines;
   - worldserver log lines within ±60 s (session close reason, packet errors, `[DIAG]` fetch stalls);
   - any chatter delivery to that session in the 5 s before (`delivered_at`).
3. Classify each disconnect per §10.5. Compare the disconnect counts with chatter on and off. A difference between them is still a correlation; packet or log evidence is needed to call chatter the cause.

Gate: an unexplained or chatter-linked disconnect blocks checkpoint B.

**D. Answer-versus-aside scenario.** §10.6.1.
