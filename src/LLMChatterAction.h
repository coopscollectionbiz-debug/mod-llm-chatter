/*
 * mod-llm-chatter - requested bot actions (heal the requester, mage supplies).
 *
 * The bridge only classifies a real player's whisper into a typed request row
 * (llm_chatter_bot_actions). This executor owns everything with game effects:
 * it resolves the bound requester/bot pair, revalidates eligibility on every
 * step, drives existing Playerbots casting and the core trade flow on the
 * world thread between map updates, and whispers replies from the actual
 * outcome. Disabled unless LLMChatter.Actions.Enable = 1.
 */
#ifndef MOD_LLM_CHATTER_ACTION_H
#define MOD_LLM_CHATTER_ACTION_H

#include "Define.h"

// World thread only (WorldScript::OnUpdate). Polls new requests and advances
// running ones.
void UpdateChatterActions();

// Abandons running actions (cancels any trade this executor opened).
void AbortChatterActions(char const* reason);

#endif
