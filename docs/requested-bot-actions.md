# Requested bot actions

A real player can ask a playerbot in their group to do something, by whisper, in party chat, or in /say. Five requests are supported:

- **Heal the requester.** "can you top me off?" to a healer bot. The bot heals the speaker toward full health with Playerbots' own heal spells and stops when the speaker is full, the request expires, or the request stops being valid. If the speaker is already full, it casts nothing.
- **Mage supplies.** "got any water?", "can I get food?", "could I get food and water?" to a mage bot. The mage uses conjured stacks it already carries, or conjures them through Playerbots' `conjure food` / `conjure water` actions. It then opens a normal trade window holding exactly the requested items. The player accepts or cancels the trade.
- **Warlock healthstone.** "can I get a healthstone?", "cookie pls" to a warlock bot.
  - The warlock uses a healthstone it already carries, or makes one with Playerbots' `create healthstone` action (highest rank; needs a Soul Shard).
  - It then trades it like mage supplies.
  - Healthstones have item limit category 3 (one per player), so a second request gets "You can only carry one of those." before any trade opens.
- **Mage portal.** "port to sw?", "can I get a portal to Dal?" to a mage bot.
  - The city must be named in the line. Players' shorthand counts: SW, IF ("to IF"), Darn, Exo, Org, UC, TB, SMC, Shatt, Dal.
  - The model can never choose a city the player didn't name; with none or two named, the mage asks "Where do you want a portal to?".
  - `PortalSpellFor` (trusted code) maps the city to the faction's portal spell: Alliance 10059/11416/11419/32266/49360/33691, Horde 11417/11418/11420/32267/49361/35717, Dalaran 53142 for both.
  - The mage refuses before casting if:
    - the city has no portal for its faction ("I can't open a portal there.")
    - it hasn't learned the spell
    - it's in combat
    - it's more than 40 yd from the requester
  - It casts through `PlayerbotAI::CastSpell`. Rune of Portals (17032) is checked by the cast itself; a failed cast with no runes says "I'm out of Runes of Portals.".
  - It reports "Portal to Stormwind is up." only after finding the portal object it created. The core sets the owner and spell id on portal objects but never adds them to the caster's object list, so the executor matches the spell's `SPELL_EFFECT_TRANS_DOOR` object entry, owner and spell id nearby.
  - The player clicks the portal.
- **Buff the requester.** "Fort me, please", "can I get AI?", "int pls", "motw pls", "can you shadow prot me?", "thorns on me pls", "buff me?".
  - Supported buffs:

    | Buff | Class | Playerbots spell name |
    |---|---|---|
    | Fortitude | priest | `power word: fortitude` |
    | Shadow Protection | priest | `shadow protection` |
    | Arcane Intellect | mage | `arcane intellect` |
    | Mark of the Wild | druid | `mark of the wild` |
    | Thorns | druid | `thorns` |

  - "buff me" means the asked bot's signature buff: Fortitude, Arcane Intellect or Mark of the Wild.
  - Paladin blessings are deliberately out. A paladin keeps one blessing per target, and Playerbots' own blessing loop (`BlessingOfKingsOnPartyAction` / Might targeting) would overwrite a requested blessing within seconds. "can I get kings?" is no action.
  - The buff comes from the words; the model can't pick one. "fort the tank", "buff my pet" and "buff everyone" are someone else, so no action.
  - The executor:
    - Answers "You already have that." if the requester already has the buff or its group version (Prayer of Fortitude, Arcane Brilliance, Dalaran Intellect/Brilliance, Gift of the Wild, Prayer of Shadow Protection).
    - Checks the bot has learned it, and that the requester is within 40 yd and in line of sight.
    - Casts through `PlayerbotAI::CastSpell` (highest rank), and reports "There you go." only when the aura is on the requester.
    - A bot of the wrong class answers "I can't cast that one.".
  - These buffs agree with Playerbots' own buff loop: once present, the loop leaves them alone.

The feature is off by default (`LLMChatter.Actions.Enable = 0`). With it off, whispers, party chat and /say behave exactly as before.

## Where requests can be made

| Channel | Who can act | Which bot | Bot answers in |
|---|---|---|---|
| Whisper | the whispered bot | the whispered bot | whisper |
| Party chat | bots in the speaker's group (the party event's eligible bots) | the bot named in the line ("Ash, top me off", "@Vex got water?", or the name anywhere as a word); otherwise a heal goes to a bot in the healer role (else a healing class), food/water, portals and Arcane Intellect to a mage, healthstones to a warlock, Fortitude/Shadow Protection to a priest, Mark of the Wild/Thorns to a druid ("buff me": priest, then mage, then druid) | party chat |
| /say | the speaker's grouped bots within /say range (`CONFIG_LISTEN_RANGE_SAY`) | same rule as party, nearest first | /say |

- Group-wide asks count as requests: "anyone got water?", "can someone heal me?". If no bot in the group can serve one, nothing acts and the line stays ordinary conversation.
- A line aimed at another player ("Nell, can you top me off?") never triggers an action.
- A named bot that cannot help still answers truthfully ("I'm not set up to heal right now.").
- In party chat the action check runs before the social reply decision, so party gating never swallows a request.
- In /say the line still reaches proximity chatter. When it becomes an action, pending or undelivered proximity replies to that same line are dropped (`superseded_by_action`), so the bot doesn't answer twice. A proximity reply that is already being generated can still slip through.

## How it works

```
player whisper ─► LLMChatterWhisper.cpp (unchanged: rejects Playerbots commands, binds sender+bot)
                └► bot_player_whisper event ─► chatter_whisper.py
party chat ─► bot_group_player_msg (existing) ─► chatter_group.py ─► try_group_action (before the social decision)
/say ─► LLMChatterAction.cpp HandlePlayerSayActionRequest (grouped bots in /say range, action words only)
      └► bot_action_say event ─► chatter_actions.process_bot_action_say_event ─► try_group_action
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
     outcome ─► llm_chatter_bot_actions.status/outcome + reply in the request's channel
```

**Trust boundary.** The model returns only `{"intent": none|heal_requester|provide_supplies, "supplies": none|food|water|both}`. The row stores the source event id, the requester and bot guids, the channel, the audience the worldserver minted for the request, and that typed intent. Audiences are the whisper pair, the party (process epoch and group id), or `say:<epoch>:<player>:<bot>`; the worldserver rechecks the audience on every step. Spell names, item choice, target, stack and trade steps are all chosen in `LLMChatterAction.cpp` from live game state.

**Intent recognition** (`tools/chatter_actions.py`):

1. *Lexical gate.* The model is never called when the whisper has no heal/food/water words, when those words appear only inside a quotation, when it is a status statement ("I've got water, thanks", "I'm full"), when the player offers the bot something ("want some water?", "you need a heal?"), or when it is neither a question, a request opening ("can", "got any", "need"…) nor a request ending in "pls"/"please" ("lol imagine asking a priest to top you off").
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
| Supplies: two conjure attempts per item failed (mage's bags full, OOM, combat) or 20 s passed | `conjure_failed` reply |
| Supplies: requester already trading / bot trading someone else / beyond trade distance | reply before any trade is opened |
| Supplies: requester's bags cannot hold the offered stacks (`Player::CanStoreItems`, the check the core trade runs on accept) | "Your bags are full, make some room and ask again." before any trade is opened |
| Supplies: core trade handler refused (stunned, dead, combat, etc.) | `trade_refused` reply |
| Trade left open past `TradeTimeoutSeconds` | bot cancels it, "Canceled the trade since it sat open too long." |
| Requester accepted but the bot side did not within 1.5 s | the executor accepts the bot side through the core handler, only if the requester's side holds no items or money and the bot's side holds exactly the offered stacks (logged). Playerbots' trade-status queue is last-in-first-out with one pending event per trigger, so a burst of window updates can drop the accept signal |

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
| `tools/tests/fixtures/action_intents.json`, `tools/tests/integration/action_intent_eval.py` | phrase corpus (70 whispers, 16 held out) and the paid real-model classifier eval |
| `tools/tests/integration/staging_actions_e2e.py` | staging end-to-end scenarios (headless client, fake provider) |
| `tools/tests/integration/wow_headless_client.py`, `tools/tests/fake_chat_provider.py` | client: self-selection, trade window, heal log; provider: deterministic classifier answers |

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

## Logging

- At startup: `[LLMChatter] requested bot actions enabled|disabled`.
- On the first poll: `[LLMChatter] bot actions on: polling every N ms`.
- For each finished request: `[LLMChatter] bot action <id> <channel> <intent> bot=<guid> requester=<guid> -> <outcome>`.
- Each bot-side accept: `[LLMChatter] bot action <id>: requester accepted, accepting the bot side`.

## Verified so far

**Unit and contract tests.** `python -m pytest tools/tests` (excluding `integration/`) on `codex/bot-actions`: 1379 passed, 6 skipped. `tools/tests/cpp/test_bot_actions.cpp` compiles with MSVC (`/W4 /WX`) and runs.

**Compile checks.**
- The changed C++ files pass `-fsyntax-only -Wall -Wextra` with the production GCC 15 flags against the 2.0 headers.
- The full Windows worldserver links, both in the shared `C:\Build` and in the staging build.
- `apps/codestyle/codestyle-cpp.py` reports no findings in the new files.

**Real-model classifier eval** (`action_intent_eval.py`, `gpt-6-luna`, the production quick-classifier default). Latest run: 82 phrases × 3 runs, including group-addressed party and /say lines. Every group phrasing was right. The misses were two timeouts, which count as "no action". "do you want to heal me?" was read as no action 2 times out of 3. The one false action was "did anyone bring water for the raid?", read as a water request every run; it is ambiguous, and the effect is a trade the player can cancel. The earlier 70-phrase run:
- 70/70 on every run, with no false actions and no run-to-run differences.
- The first pass found three real requests the gate blocked ("mind patching me up?", "drinks pls", "food and water please"), plus one model mistake on an offer ("want some water?"). All four were fixed and covered by unit tests.
- Latency was p50 1.6 s and p95 7.9 s. One request out of 210 hit the 15 s client timeout, which counted as "no action".

**Staging end-to-end** (`staging_actions_e2e.py` on `C:\WHE-Staging\Chatter2`, run 12, all 27 scenarios pass):
- The run used a staging worldserver built from this branch, a disposable database, the deterministic fake provider, and a headless 3.3.5a client.
- Pass/fail is judged from game packets, saved bag counts, and the `llm_chatter_bot_actions` rows.

| Scenario | Game-side result |
|---|---|
| Whisper: heal while injured (paladin with `co +heal`) | Flash of Light landed on the player (`SMSG_SPELLHEALLOG`); "There, you're topped off."; `topped_off` |
| Whisper: same request at full health | no heal packet; "You're already at full health."; `already_full` |
| Whisper: heal request to the mage | "I'm not set up to heal right now."; `not_healer`; no cast |
| Whisper: "I've got water, thanks" | no trade, no row |
| Whisper: "Got any water?", accepted | window held only water (2288 ×20); bags +20; "Opening a trade with water." then "Enjoy!" |
| Whisper: "Can I get food?", canceled | window held only food (1113 ×18); bags +0; "No problem, the trade's canceled." |
| Whisper: "Could I get food and water?", accepted | both in the window; bags +18 food and +20 water |
| Duplicate row injected while a request runs | one trade only; the extra row recorded `duplicate` |
| Party: "can you top me off?" (no name) | the healer chose itself; heal landed; reply in party chat |
| Party: "anyone got water?" | the mage opened the trade; bags +20; "Enjoy!" in party chat |
| Party: "I've got water, thanks" | no trade, no row |
| /say: "Auctioneer, can I get food?" | bags +18 food; "Enjoy!" in /say |
| /say: "can you top me off?" (no name) | heal landed; reply in /say |
| Rows carry their channel | `whisper`, `party` and `say` all present |
| Warlock: "can I get a healthstone?", accepted | Fel Healthstone (36892) made and traded; bags +1; "Opening a trade with a healthstone." then "Enjoy!" |
| Warlock: "cookie pls" while holding one | "You can only carry one of those."; no trade; `requester_has_one` |
| Party: "port to sw?" | mage cast Portal: Stormwind; its portal object found; "Portal to Stormwind is up." in party; `portal_opened` |
| Whisper: "portal?" | "Where do you want a portal to?"; `portal_where` |
| Whisper: "port to org?" (Alliance mage) | "I can't open a portal there."; `portal_wrong_faction` |
| /say: "Auctioneer, can I get a healthstone?" (mage) | "I can't make healthstones."; `not_warlock` |
| Whisper: "can I get AI?" to the mage | Arcane Intellect cast; aura confirmed on the player; "There you go."; `buffed` |
| Whisper: "int pls" right after | "You already have that."; `already_buffed` |
| Party: "motw pls" | the druid picked itself; Mark of the Wild confirmed; "There you go." in party; `buffed` |
| Whisper: "Fort me, please" to the mage | "I can't cast that one."; `not_my_buff` |
| Party: "can I get kings?" | no action, no row |
| Backpack and bag full, "Got any water?" | "Your bags are full, make some room and ask again."; no trade opened; `requester_bags_full` |

For the buff scenarios the druid joins the group last, and the player first runs `nc -buff` on the mage and druid and clears their own auras (`.unaura all`). Otherwise Playerbots' normal party healing and buffing gets there first and the requests correctly answer "already full" / "You already have that.".

What earlier staging runs turned up, all fixed:
- A trade the requester's bags could never hold. The core refused it without telling the player, and it sat until the timeout.
- Two-stack trades where the bot missed the requester's accept. This is the last-in-first-out trade-status queue described above, now covered by the bot-side accept.

Two setup lessons from the same runs:
- Staging is an incremental build, so swapping the module junction to another checkout needs the `LLMChatter*.obj` files deleted. Without that, older sources are not recompiled and the binary mixes both checkouts.
- A healer of the other faction never receives the whisper (by design).

**Still open:**
- The live heal was a single cast topping off a small deficit. The reassess-after-each-cast loop over several casts is covered by unit tests only.
- The headless client opens the trade window itself (`CMSG_BEGIN_TRADE`). A real 3.3.5 client should do the same, but steps 4–6 below should still be checked once in a real client.
- No second reply from Playerbots' own whisper handling showed up in the heal scenarios. The supply scenarios were not checked for one.
- Not tested: a mage whose conjure rank is above the requester's level, and steps 3, 10, 12 and 13 of the in-game table.

## More requests players make (candidates)

| Request | Class | Source | Notes |
|---|---|---|---|
| Paladin blessing ("can I get might?") | paladin | blessing actions | needs a per-player "requested blessing" record inside Playerbots, or the paladin's own loop overwrites it; not planned |
| Soulstone on me ("can I get a ss?") | warlock | `create soulstone` / `soulstone master` | bind to the requester instead of the master |
| Summon ("sum me?") | warlock | Ritual of Summoning | needs two clickers and the target's accept |
| Mage table ("drop a table") | mage | Ritual of Refreshment | group object, like a portal |
| Unlock a lockbox | rogue | `TradeStatusExtendedAction` already picks locks in the "will not be traded" slot | trade-based |
| Water walking / breathing / levitate | shaman / warlock / priest | spell by trusted id | buff-like |
| Innervate | druid | `innervate` action | target the requester |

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
