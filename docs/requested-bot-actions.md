# Requested bot actions

A real player can whisper a grouped playerbot and ask it to do something. The first slice covers two requests:

- **Heal the requester.** "can you top me off?" to a healer bot. The bot heals the speaker toward full health with Playerbots' own heal spells and stops when the speaker is full, the request expires, or the request stops being valid. If the speaker is already full, it casts nothing.
- **Mage supplies.** "got any water?", "can I get food?", "could I get food and water?" to a mage bot. The mage uses conjured stacks it already carries, or conjures them through Playerbots' `conjure food` / `conjure water` actions. It then opens a normal trade window holding exactly the requested items. The player accepts or cancels the trade.

The feature is off by default (`LLMChatter.Actions.Enable = 0`). With it off, whispers behave exactly as before.

## How it works

```
player whisper ─► LLMChatterWhisper.cpp (unchanged: rejects Playerbots commands, binds sender+bot)
                └► bot_player_whisper event ─► chatter_whisper.py
                       │  reserve_whisper_reply (one admission per whisper turn)
                       │  chatter_actions.classify:
                       │     lexical gate ─► quick model → JSON ─► reconcile with the words used
                       ├─ intent none  ─► ordinary conversational reply (unchanged path)
                       └─ intent set   ─► INSERT IGNORE llm_chatter_bot_actions (typed row only)
                                           no generated reply: the game outcome answers
worldserver (WorldScript::OnUpdate, world thread between map updates)
   LLMChatterAction.cpp: poll pending rows ─► Registry admission (once per row, one action per bot)
     every 200 ms: revalidate pair, group, ignore list, audience ─► IsOwnerContextFor(bot)
       heal:     DecideHeal ─► PlayerbotAI::CanCastSpell / CastSpell(name, requester), wait for the cast, reassess
       supplies: FindConjured ─► DoSpecificAction("conjure …") ─► HandleInitiateTradeOpcode
                 ─► HandleSetTradeItemOpcode ─► player accepts/cancels (Playerbots' TradeStatusAction accepts after the player)
                 ─► requester's bag counts decide delivered vs canceled
     outcome ─► llm_chatter_bot_actions.status/outcome + whisper to the requester
```

**Trust boundary.** The model returns only `{"intent": none|heal_requester|provide_supplies, "supplies": none|food|water|both}`. The row stores the source event id, the requester and bot guids taken from the bound whisper audience, and that typed intent. Spell names, item choice, target, stack and trade steps are all chosen in `LLMChatterAction.cpp` from live game state.

**Intent recognition** (`tools/chatter_actions.py`):

1. *Lexical gate.* The model is never called when the whisper has no heal/food/water words, when those words appear only inside a quotation, when it is a status statement ("I've got water, thanks", "I'm full"), or when it is neither a question nor a request ("lol imagine asking a priest to top you off").
2. *Classifier.* `quick_llm_analyze`, label `bot_action_intent` (a `system` surface), 40 tokens, strict JSON.
3. *Reconcile.* The model's answer only stands if the whisper's own words support it. "both" narrows to the item that was actually named, and a request with no item named is dropped. A heal aimed at someone else ("heal the tank") does not count, and neither does an intent that doesn't match the words used. If the output is malformed or unknown, or the provider fails, nothing happens.

**Execution-time checks.** These run on every 200 ms step, so conditions that changed while the model was answering are caught:

| Check | Outcome |
|---|---|
| Bot offline, dead, no longer a playerbot | silent fail `bot_unavailable` |
| Requester offline, relogged (audience epoch changed), ignoring the bot | silent fail `requester_gone` |
| Not in the same group | "Group up with me first and ask again." |
| Heal: not a healing class with a Playerbots heal strategy (`PlayerbotAI::IsHeal`) | "I'm not set up to heal right now." |
| Heal: requester dead / beyond 40 yd or another map / no line of sight | `target_dead` / `out_of_range` / `no_line_of_sight` reply |
| Heal: no heal could start for 2.5 s (OOM, silenced), cast budget or deadline reached | `cannot_cast` or `heal_stopped` reply |
| Supplies: not a mage | "I can't conjure food or water." |
| Supplies: random bot while `AiPlayerbot.EnableRandomBotTrading = 0` | "I'm not able to trade right now." (checked before conjuring) |
| Supplies: two conjure attempts per item failed (bags full, OOM, combat) or 20 s passed | `conjure_failed` reply |
| Supplies: requester already trading / bot trading someone else / beyond trade distance | reply before any trade is opened |
| Supplies: core trade handler refused (stunned, dead, combat, etc.) | `trade_refused` reply |
| Trade left open past `TradeTimeoutSeconds` | bot cancels it, "Canceled the trade since it sat open too long." |

**Duplicates.** A whisper event that gets processed twice is stopped three times over. The whisper turn admission in `llm_reactive_reply_turn` admits a turn only once. `UNIQUE(event_id)` on `llm_chatter_bot_actions` blocks a second row for the same event. The world-side `Registry` admits each row id once, so an overlapping poll is ignored, and runs one action per bot. A second request for the same thing while it is running is recorded as `duplicate` and gets no reply, and a different request gets "Give me a moment, I'm still busy." The heal loop starts at most one cast at a time. The trade is opened once, and items are placed once.

**Replies** come from the outcome, not from the model. A heal reports `already_full` or `topped_off`, or the failure. Supplies first report "Opening a trade with water." once the items are actually in the window. They then report "Enjoy!" only if the requester's own bag count of every offered item rose by the offered stack after the window closed; otherwise "No problem, the trade's canceled." The text goes through `bot->Whisper` after the same pair/ignore checks that whisper delivery uses, and is stored in the pair's reactive history so the conversation transcript stays truthful.

The existing spell-cast chatter suppression (`HandleGroupPlayerSpellCastImpl` returns immediately) and Playerbots' unsolicited drive-by buff (`DriveByBuffAction`) are untouched.

## Files

| File | Change |
|---|---|
| `src/LLMChatterActionPolicy.h` | new: game-free policy (intent/supplies parsing, class eligibility, heal step decision, trade-end classification, admission registry, outcome ids and reply lines) |
| `src/LLMChatterAction.h`, `src/LLMChatterAction.cpp` | new: world-thread executor |
| `src/LLMChatterWorld.cpp` | calls `UpdateChatterActions()` every world update (aborts running actions when disabled) |
| `src/LLMChatterConfig.h/.cpp` | `LLMChatter.Actions.*` options |
| `tools/chatter_actions.py` | new: lexical gate, classifier prompt, strict parsing, reconcile, `queue_action` |
| `tools/chatter_whisper.py` | classifies admitted whispers when the flag is on; action requests skip the generated reply |
| `tools/chatter_surfaces.py`, `tools/chatter_evallog.py` | register the `bot_action_intent` label as a `system` surface; record the flag in eval sessions |
| `data/sql/characters/updates/20261201_bot_action_requests.sql` | new `llm_chatter_bot_actions` table (idempotent) |
| `conf/mod_llm_chatter.conf.dist` | documented keys, default off |
| `tools/tests/test_bot_actions.py`, `tools/tests/cpp/test_bot_actions.cpp` | new tests |

## Enabling

1. Apply `data/sql/characters/updates/20261201_bot_action_requests.sql` to the characters database.
2. Rebuild and restart the worldserver (new `.cpp` files: re-run CMake), and restart the bridge.
3. In `mod_llm_chatter.conf`:
   ```
   LLMChatter.Whisper.Enable = 1
   LLMChatter.Actions.Enable = 1
   ```
   Optional: `RequestExpirySeconds` (15), `PollMs` (500), `HealMaxCasts` (6), `HealMaxSeconds` (25), `SupplyMaxSeconds` (20), `TradeTimeoutSeconds` (60).
4. Random bots only trade when Playerbots' `AiPlayerbot.EnableRandomBotTrading` is not 0. Altbots/addclass bots follow the same rule.

## In-game verification

Setup: a real character grouped with a healer bot (priest/paladin/druid/shaman with a heal strategy) and a mage bot, all in the same zone and within a few yards. Keep one SQL console open:

```sql
SELECT id, event_id, intent, supplies, status, outcome, created_at, finished_at
FROM llm_chatter_bot_actions ORDER BY id DESC LIMIT 10;
```

| # | Do | Expect |
|---|---|---|
| 1 | Take damage (fall, or `.damage 2000` as GM on yourself), note HP. `/w <healer> can you top me off?` | Healer casts heals on you until full HP. Whisper "There, you're topped off." Row `completed / topped_off`. |
| 2 | At full HP: `/w <healer> can you top me off?` | No cast. "You're already at full health." Row `completed / already_full`. |
| 3 | Take damage, whisper the request, then run beyond 40 yd (or behind a wall) during the first cast | Heals stop. "You're out of my healing range…" (or the line-of-sight line). Row `failed / out_of_range`. |
| 4 | `/w <mage> got any water?` | Mage conjures if needed. A trade window opens holding only water, and you get "Opening a trade with water." Accept: the water appears in your bags, then "Enjoy!" Row `completed / delivered`. |
| 5 | `/w <mage> can I get food?` then cancel the trade window | Only food is offered. After cancel, your bag count is unchanged and you get "No problem, the trade's canceled." Row `failed / trade_canceled`. |
| 6 | `/w <mage> could I get food and water?` and accept | Two slots, food and water. Both arrive. `delivered`. |
| 7 | `/w <mage> I've got water, thanks` | Ordinary conversational reply (or none). No row. |
| 8 | `/w <healer> he keeps saying "can you top me off?" lol` | No row, no cast. |
| 9 | `/w <warrior bot> can you top me off?` while injured | If classified: "I'm not set up to heal right now.", row `failed / not_healer`, no cast. |
| 10 | Whisper the mage while you have a trade open with someone else | "You're already in a trade…". No second window. |
| 11 | Whisper `got any water?` twice within 4 s | Only one row/trade (whisper cooldown). If a second row lands while the first runs, it is recorded as `duplicate` with no reply. |
| 12 | Leave the trade window open for 60 s | The bot cancels it, nothing transfers, and you get the timeout line. |
| 13 | Set `LLMChatter.Actions.Enable = 0`, `.reload config` (or restart), repeat #1 | Normal chatter reply only. No row, no cast. |

## Verified so far

- `python -m pytest tools/tests` (excluding `integration/`): 804 passed, 4 skipped. That includes the 36 new tests in `test_bot_actions.py`, and `tools/tests/cpp/test_bot_actions.cpp` was compiled with MSVC (`/W4 /WX`) and run.
- `LLMChatterAction.cpp`, `LLMChatterWorld.cpp`, `LLMChatterConfig.cpp`: `-fsyntax-only -Wall -Wextra` with the production `release1.2.3` GCC 15 flags (WSL `Release1-Build`). The checkout's mod-llm-chatter and mod-playerbots headers were substituted in. The new code produced no warnings.
- `apps/codestyle/codestyle-cpp.py`: no findings in the new files.

**Not yet verified.** Nothing above was run against a live realm, so all 13 in-game steps are still open. That includes a link of the full worldserver, actual HP gain, items landing in bags after an accepted trade, and no transfer after a cancel. Three behaviors in particular are unconfirmed:

- Whether the 3.3.5 client opens the trade window before the bot places items 750 ms after initiating. Step 4 confirms it.
- Whether Playerbots' own whisper handling also responds to these phrases, which would show up as a second reply.
- What the requester gets when the mage's highest conjure rank is above their level. Conjuring uses the mage's rank, but existing stacks the requester can use are preferred.

## Follow-on backlog

Each entry was traced in the local `mod-playerbots`. "Bind" means whether the effect can target the authenticated requester from the whisper audience rather than whatever the AI would pick.

### 1. Requested buffs: "Fort me, please", "Can I get Fort?", "mind buffing me?"

- **Action/state source.** Class buff actions, for example `CastPowerWordFortitudeAction` (`GroupBuffSpellAction`, "power word: fortitude"), `BuffOnPartyAction`, Paladin `PaladinBlessingAction`, Mage/Druid buff strategies. The rebuff window is `ForceRebuffState` (`Bot/ForceRebuff.h`, opened by the `rebuff` chat command or a ready check). `party member without aura` already carries the drive-by override (`drive by party target` / `… until` in `PartyMemberWithoutAuraValue.cpp`).
- **Bind.** Yes. Cast the class's buff spell by Playerbots name with `PlayerbotAI::CanCastSpell(name, requester)` / `CastSpell(name, requester)`, mapped in trusted code from a typed `buff` enum (fortitude, kings, might, wisdom, motw, intellect, shadow protection…), after checking `requester->HasAura` for the spell or its group variant. Do not reuse the drive-by values. They exist for unsolicited buffs, and writing them would change that behavior's cooldown.
- **Authorization.** Same group as today, or a non-grouped requester within range? Start with same group. Playerbots' `buff` chat command is unrelated: it lists consumables (`BuffAction`), so it is not reusable here.
- **Observable result.** Requester gains the aura (spell id family). The reply reports "cast" / "you already have it" / "I don't have that buff" from `HasAura` and `CanCastSpell`. Routine buff chatter stays suppressed, because the action replies itself.
- **No-action phrasings.** "I already have Fort", "Fort fell off lol", "who has Fort?", "do priests get Fort at 12?"

### 2. Dispels: "can you cleanse me?", "dispel me pls", "I'm poisoned, help"

- **Action/state source.** `CurePartyMemberAction(spell, dispelType)` and class actions: Priest "dispel magic on party", "cure disease"/"abolish disease"; Paladin "cleanse magic/poison/disease on party", "purify …"; Druid "remove curse on party", "cure poison on party"; Mage "remove curse on party"; Shaman cure actions.
- **Bind.** Yes. Pick the requester's dispellable aura types in trusted code (`Unit::GetDispellableAuraList` / aura `GetDispelMask`), choose the class spell that covers one, then `CanCastSpell` / `CastSpell(name, requester)`.
- **Authorization.** Same group. Never dispel on a hostile target from this path.
- **Observable result.** Matching aura removed, from the requester's aura list before and after. Reply "nothing I can remove" when the class cannot dispel any present type.
- **No-action phrasings.** "lol I got poisoned again", "cleanse is so expensive", "does Cleanse remove curses?"

### 3. Out-of-combat resurrection: "Can you rez me?", "rez pls"

- **Action/state source.** `ResurrectPartyMemberAction` subclasses: Priest `CastResurrectionAction` ("resurrection"), Paladin `CastRedemptionAction`, Shaman `CastAncestralSpiritAction`, Druid `CastReviveAction` ("revive"; "rebirth" is the in-combat battle rez and stays out of scope). The target value is `party member to resurrect`. Acceptance is the player's client prompt.
- **Bind.** Yes. Target the requester's corpse/ghost directly with `CastSpell(name, requester)` after `!requester->IsAlive()`, and check bot and requester `!IsInCombat()`, distance to the corpse, and the bot alive.
- **Authorization.** Same group, out of combat only. The player keeps control through the core resurrect prompt.
- **Observable result.** Cast completes, then the requester receives `SMSG_RESURRECT_REQUEST`. On acceptance `requester->IsAlive()`. Reply "rez is up" when the cast lands and "welcome back" when alive. `HandleGroupPlayerResurrectImpl` only reacts to bots being resurrected, so a player rez adds no duplicate chatter. Confirm this.
- **No-action phrasings.** "I died lol", "who rezzed me?", "rez sickness sucks", and "can you rez me?" while the requester is alive. That last one is an outcome rather than a classifier case: reply "you're not dead".

### 4. Follow / stay / resume: "wait here", "follow me", "come on, let's go"

- **Action/state source.** Chat commands `follow` / `stay` (`ChatTriggerContext`, `FollowChatShortcutAction`, `StayAction`) toggle the `follow` / `stay` movement strategies. `FollowChatShortcutAction` follows `GetMaster()`.
- **Bind.** Partly. Follow always targets the bot's master, not an arbitrary requester. Bind only when `botAI->GetMaster() == requester`, and otherwise reply that the bot follows its leader.
- **Authorization.** Playerbots already enforces it. Route the typed intent through `PlayerbotAI::HandleCommand(CHAT_MSG_WHISPER, "follow"|"stay", requester)`, which applies `PlayerbotSecurity::CheckLevelFor` (`PLAYERBOT_SECURITY_ALLOW_ALL` for non-allowed commands) and queues to the bot's owner thread. Never flip strategies directly.
- **Observable result.** Strategy present in `botAI->HasStrategy("follow"|"stay", BOT_STATE_NON_COMBAT)` and the bot's position stops changing or tracks the master. The literal words `follow` / `stay` are already Playerbots commands, filtered before chatter (`PLAYERBOT_COMMANDS`), and stay that way.
- **No-action phrasings.** "stay safe!", "follow the road north", "you can't follow me into the instance".

### 5. Readiness questions: "Ready to pull?", "you good on mana?", "need a drink?"

- **Action/state source.** `ReadyCheckAction::ReportReadinessToMaster` checkers: `HealthChecker` (`almostFullHealth`), `ManaChecker`, `DistanceChecker`, `HunterChecker`, food/water/potion `ItemCountChecker`/`ManaPotionChecker`. Also `ForceRebuffState::IsPending()` for "still buffing".
- **Bind.** It is an answer, not an effect, and the subject is the bot itself. Bind the question to the whisper pair and answer only to the requester.
- **Authorization.** None beyond the existing whisper pair. It is read-only.
- **Observable result.** Reply reflects live values at answer time: "ready", "need mana (34%)", "out of water", "rebuffing". It must not start a ready check or rebuff. The existing claim revalidation (`claim_json`, `power_low`) can carry the mana claim to delivery.
- **No-action phrasings.** "ready check was a mess last night", "are you ready for Wrath?" (a social question, so a normal reply).

**Suggested order.** Readiness first (read-only, no new effect path), then buffs (same cast path as healing), resurrection, dispels, and follow/stay last because it routes through Playerbots security.
