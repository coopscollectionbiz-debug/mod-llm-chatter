/*
 * mod-llm-chatter - requested bot actions (heal the requester, mage supplies).
 *
 * Trust boundary: the row written by the bridge carries only the event id, the
 * bound requester/bot guids, the whisper audience and a typed intent. Spell
 * choice, item choice, target selection and every trade step are decided here
 * from live game state, through existing Playerbots actions and core opcode
 * handlers. All work runs from WorldScript::OnUpdate, i.e. the world thread
 * between map updates, which PlayerbotThreadOwnership treats as owning every
 * bot; each step still checks IsOwnerContextFor before touching a bot.
 */

#include "LLMChatterAction.h"

#include "LLMChatterActionPolicy.h"
#include "LLMChatterConfig.h"
#include "LLMChatterGroupInternal.h"
#include "LLMChatterShared.h"
#include "LLMChatterWhisper.h"

#include "Bag.h"
#include "DatabaseEnv.h"
#include "Event.h"
#include "GameObject.h"
#include "Group.h"
#include "GroupReference.h"
#include "Item.h"
#include "ObjectAccessor.h"
#include "Player.h"
#include "PlayerbotAI.h"
#include "PlayerbotAIConfig.h"
#include "PlayerbotThreadOwnership.h"
#include "Playerbots.h"
#include "QueryResult.h"
#include "RandomPlayerbotMgr.h"
#include "SocialMgr.h"
#include "SpellInfo.h"
#include "SpellMgr.h"
#include "StringFormat.h"
#include "Timer.h"
#include "TradeData.h"
#include "WorldPacket.h"
#include "WorldSession.h"
#include "World.h"

#include <algorithm>
#include <array>
#include <cctype>
#include <optional>
#include <string>
#include <unordered_map>
#include <vector>

using namespace LLMChatterActionPolicy;

namespace
{
constexpr uint32 ACTION_TICK_MS = 200;
constexpr uint32 ACTION_FETCH_LIMIT = 16;
constexpr uint32 CONJURE_ATTEMPTS_PER_ITEM = 2;
constexpr uint32 TRADE_PLACE_DELAY_MS = 750;
constexpr float HEAL_RANGE = 40.0f;
// Spell categories Playerbots' FindFoodVisitor uses for food and drink.
constexpr uint32 FOOD_SPELL_CATEGORY = 11;
constexpr uint32 DRINK_SPELL_CATEGORY = 59;

enum class Phase : uint8
{
    Heal,
    Gather,
    OpenTrade,
    PlaceItems,
    AwaitTrade,
    Portal,
    Buff
};

enum class SupplyKind : uint8
{
    Food,
    Water,
    Healthstone
};

struct SupplyLine
{
    SupplyKind kind = SupplyKind::Water;
    ObjectGuid itemGuid;
    uint32 entry = 0;
    uint32 conjureAttempts = 0;
    TradedLine trade;
};

struct RunningAction
{
    uint32 id = 0;
    uint32 botGuid = 0;
    uint32 requesterGuid = 0;
    std::string audience;
    ActionChannel channel = ActionChannel::Whisper;
    Intent intent = Intent::None;
    Supplies supplies = Supplies::None;
    Destination destination = Destination::None;
    LLMChatterActionPolicy::Buff buff = LLMChatterActionPolicy::Buff::None;
    Phase phase = Phase::Heal;

    uint32 startedMs = 0;
    uint32 progressMs = 0;
    uint32 phaseMs = 0;
    uint32 casts = 0;
    bool timedOut = false;
    uint32 requesterAcceptedMs = 0;
    std::vector<SupplyLine> lines;
};

QueryCallbackProcessor& Processor() { return GetLLMChatterQueryProcessor(); }

LLMChatterActionPolicy::Registry _registry;
std::unordered_map<uint32, RunningAction> _running; // keyed by action id
bool _fetchInFlight = false;
bool _startupSwept = false;
uint32 _lastPollMs = 0;
uint32 _lastPruneMs = 0;
// Finished request rows are kept one day for diagnostics, then pruned.
constexpr uint32 ACTION_PRUNE_INTERVAL_MS = 60 * 60 * IN_MILLISECONDS;
uint32 _lastTickMs = 0;

Player* FindByLow(uint32 low)
{
    return ObjectAccessor::FindPlayer(ObjectGuid::Create<HighGuid::Player>(low));
}

void PersistStatus(uint32 id, char const* status, char const* outcome)
{
    CharacterDatabase.Execute(
        "UPDATE llm_chatter_bot_actions SET status='{}', outcome='{}', finished_at=NOW(6) WHERE id={}",
        status, outcome, id);
}

// The request stays bound to where it was made: the exact whisper pair, the
// party (same process epoch and group) or the /say pair, all minted by C++.
bool AudienceHolds(RunningAction const& action, Player* requester, Player* bot)
{
    switch (action.channel)
    {
        case ActionChannel::Whisper:
            return WhisperReactiveAudience(requester, bot) == action.audience;
        case ActionChannel::Party:
        {
            Group* group = bot->GetGroup();
            return group && action.audience.rfind(Acore::StringFormat("party:{}:{}:", ReactiveProcessEpochId(),
                group->GetGUID().GetCounter()), 0) == 0;
        }
        case ActionChannel::Say:
            return action.audience == Acore::StringFormat("say:{}:{}:{}", ReactiveProcessEpochId(),
                requester->GetGUID().GetCounter(), bot->GetGUID().GetCounter());
    }
    return false;
}

void Reply(RunningAction const& action, Outcome outcome)
{
    std::string text;
    if (outcome == Outcome::PortalOpened)
        text = Acore::StringFormat("Portal to {} is up.", DestinationName(action.destination));
    else if (char const* line = OutcomeReply(outcome, action.supplies))
        text = line;
    if (text.empty())
        return;
    Player* bot = FindByLow(action.botGuid);
    Player* requester = FindByLow(action.requesterGuid);
    if (!bot || !requester || !bot->IsInWorld() || !requester->IsInWorld())
        return;
    // Same binding and ignore check as reactive delivery.
    if (!AudienceHolds(action, requester, bot))
        return;
    if (PlayerSocial* social = requester->GetSocial(); social && social->HasIgnore(bot->GetGUID()))
        return;
    switch (action.channel)
    {
        case ActionChannel::Whisper:
            bot->Whisper(text, LANG_UNIVERSAL, requester);
            StoreReactiveChat(action.audience, bot, true, text);
            break;
        case ActionChannel::Party:
            if (Group* group = bot->GetGroup())
            {
                SendPartyMessageInstant(bot, group, text, "");
                StoreReactiveChat(action.audience, bot, true, text);
            }
            break;
        case ActionChannel::Say:
            bot->Say(text, LANG_UNIVERSAL);
            break;
    }
}

void CancelOpenTrade(RunningAction const& action)
{
    Player* bot = FindByLow(action.botGuid);
    if (!bot || !bot->GetSession())
        return;
    Player* trader = bot->GetTrader();
    if (!trader || trader->GetGUID().GetCounter() != action.requesterGuid)
        return;
    WorldPacket packet;
    bot->GetSession()->HandleCancelTradeOpcode(packet);
}

// Terminal: persist, reply, release. Returns true so callers can `return Finish(...)`.
bool Finish(RunningAction& action, Outcome outcome)
{
    // Only a still-open window with this requester is canceled; a closed one is a no-op.
    if (action.phase == Phase::PlaceItems || action.phase == Phase::AwaitTrade)
        CancelOpenTrade(action);
    PersistStatus(action.id, IsSuccess(outcome) ? "completed" : "failed", OutcomeId(outcome));
    Reply(action, outcome);
    LOG_INFO("module", "[LLMChatter] bot action {} {} {} bot={} requester={} -> {}", action.id,
        action.channel == ActionChannel::Party ? "party" : action.channel == ActionChannel::Say ? "say" : "whisper",
        action.intent == Intent::HealRequester ? "heal_requester"
            : action.intent == Intent::ProvideHealthstone ? "provide_healthstone"
            : action.intent == Intent::OpenPortal ? "open_portal"
            : action.intent == Intent::BuffRequester ? "buff_requester" : "provide_supplies", action.botGuid,
        action.requesterGuid, OutcomeId(outcome));
    _registry.Release(action.botGuid, action.id);
    return true;
}

// Checks shared by every step. std::nullopt = proceed.
std::optional<Outcome> ValidatePair(RunningAction const& action, Player*& bot, Player*& requester)
{
    bot = FindByLow(action.botGuid);
    requester = FindByLow(action.requesterGuid);
    if (!bot || !bot->IsInWorld() || !IsPlayerBot(bot) || !bot->IsAlive() || !bot->GetSession())
        return Outcome::BotUnavailable;
    if (!requester || !requester->IsInWorld() || IsPlayerBot(requester))
        return Outcome::RequesterGone;
    if (!AudienceHolds(action, requester, bot))
        return Outcome::RequesterGone;
    if (PlayerSocial* social = requester->GetSocial(); social && social->HasIgnore(bot->GetGUID()))
        return Outcome::RequesterGone;
    if (requester->GetTeamId() != bot->GetTeamId())
        return Outcome::InvalidRequest;
    Group* group = bot->GetGroup();
    if (!group || !group->IsMember(requester->GetGUID()))
        return Outcome::NotGrouped;
    if (!GET_PLAYERBOT_AI(bot))
        return Outcome::BotUnavailable;
    return std::nullopt;
}

// ---------------------------------------------------------------------------
// Heal the requester.
// ---------------------------------------------------------------------------
std::vector<char const*> HealSpells(uint8 cls, bool bigDeficit)
{
    // Playerbots spell names; "spell id" resolves the highest known rank.
    switch (cls)
    {
        case CLASS_PRIEST:
            return bigDeficit ? std::vector<char const*>{ "greater heal", "heal", "flash heal", "lesser heal" }
                              : std::vector<char const*>{ "flash heal", "heal", "lesser heal", "greater heal" };
        case CLASS_PALADIN:
            return bigDeficit ? std::vector<char const*>{ "holy light", "flash of light" }
                              : std::vector<char const*>{ "flash of light", "holy light" };
        case CLASS_DRUID:
            return bigDeficit ? std::vector<char const*>{ "healing touch", "regrowth", "rejuvenation" }
                              : std::vector<char const*>{ "regrowth", "rejuvenation", "healing touch" };
        case CLASS_SHAMAN:
            return bigDeficit ? std::vector<char const*>{ "healing wave", "lesser healing wave" }
                              : std::vector<char const*>{ "lesser healing wave", "healing wave" };
        default:
            return {};
    }
}

bool StepHeal(RunningAction& action, Player* bot, Player* requester)
{
    PlayerbotAI* ai = GET_PLAYERBOT_AI(bot);
    uint32 const now = getMSTime();
    HealState state;
    state.targetAlive = requester->IsAlive();
    state.targetFull = requester->IsFullHealth();
    state.botCasting = bot->IsNonMeleeSpellCast(false);
    state.inRange = bot->GetMapId() == requester->GetMapId() && bot->IsWithinDistInMap(requester, HEAL_RANGE);
    state.inLineOfSight = state.inRange && bot->IsWithinLOSInMap(requester);
    state.casts = action.casts;
    state.maxCasts = sLLMChatterConfig->_actionsHealMaxCasts;
    state.pastDeadline = getMSTimeDiff(action.startedMs, now) > sLLMChatterConfig->_actionsHealMaxSeconds * 1000;
    state.msSinceProgress = getMSTimeDiff(action.progressMs, now);

    HealDecision decision = DecideHeal(state);
    if (decision.step == HealStep::Finish)
        return Finish(action, decision.outcome);
    if (decision.step == HealStep::Wait)
    {
        if (state.botCasting)
            action.progressMs = now;
        return false;
    }

    bool const bigDeficit = requester->GetHealthPct() < 50.0f;
    for (char const* spell : HealSpells(bot->getClass(), bigDeficit))
    {
        if (!ai->CanCastSpell(spell, requester))
            continue;
        if (ai->CastSpell(spell, requester))
        {
            ++action.casts;
            action.progressMs = now;
            return false;
        }
    }

    decision = OnCastUnavailable(state);
    if (decision.step == HealStep::Finish)
        return Finish(action, decision.outcome);
    return false;
}

// ---------------------------------------------------------------------------
// Mage supplies: conjured stacks, then the normal trade window.
// ---------------------------------------------------------------------------
bool IsConjuredSupply(ItemTemplate const* proto, SupplyKind kind)
{
    if (!proto)
        return false;
    if (kind == SupplyKind::Healthstone)
        return IsHealthstoneEntry(proto->ItemId);
    // Mirrors Playerbots FindFoodVisitor(conjured = true).
    return proto->IsConjuredConsumable()
        && (proto->SubClass == ITEM_SUBCLASS_CONSUMABLE || proto->SubClass == ITEM_SUBCLASS_FOOD)
        && proto->Spells[0].SpellCategory == (kind == SupplyKind::Food ? FOOD_SPELL_CATEGORY : DRINK_SPELL_CATEGORY);
}

char const* CreateActionFor(SupplyKind kind)
{
    switch (kind)
    {
        case SupplyKind::Food: return "conjure food";
        case SupplyKind::Water: return "conjure water";
        case SupplyKind::Healthstone: return "create healthstone";
    }
    return "";
}

Item* FindConjured(Player* bot, Player* requester, SupplyKind kind)
{
    Item* best = nullptr;
    bool bestUsable = false;
    auto consider = [&](Item* item)
    {
        if (!item || item->IsInTrade() || !item->CanBeTraded())
            return;
        ItemTemplate const* proto = item->GetTemplate();
        if (!IsConjuredSupply(proto, kind))
            return;
        bool const usable = requester->CanUseItem(proto) == EQUIP_ERR_OK;
        if (!best || (usable && !bestUsable)
            || (usable == bestUsable && proto->RequiredLevel > best->GetTemplate()->RequiredLevel))
        {
            best = item;
            bestUsable = usable;
        }
    };
    for (uint8 slot = INVENTORY_SLOT_ITEM_START; slot < INVENTORY_SLOT_ITEM_END; ++slot)
        consider(bot->GetItemByPos(INVENTORY_SLOT_BAG_0, slot));
    for (uint8 bagSlot = INVENTORY_SLOT_BAG_START; bagSlot < INVENTORY_SLOT_BAG_END; ++bagSlot)
        if (Bag* bag = bot->GetBagByPos(bagSlot))
            for (uint32 slot = 0; slot < bag->GetBagSize(); ++slot)
                consider(bag->GetItemByPos(slot));
    return best;
}

bool StepGather(RunningAction& action, Player* bot, Player* requester)
{
    uint32 const now = getMSTime();
    if (bot->IsNonMeleeSpellCast(false))
        return false; // a conjure is in flight: rescan when it lands
    Outcome const createFailed =
        action.intent == Intent::ProvideHealthstone ? Outcome::HealthstoneFailed : Outcome::ConjureFailed;
    if (getMSTimeDiff(action.startedMs, now) > sLLMChatterConfig->_actionsSupplyMaxSeconds * 1000)
        return Finish(action, createFailed);

    for (SupplyLine& line : action.lines)
    {
        if (!line.itemGuid.IsEmpty())
            continue;
        if (Item* item = FindConjured(bot, requester, line.kind))
        {
            line.itemGuid = item->GetGUID();
            line.entry = item->GetEntry();
            continue;
        }
        if (line.conjureAttempts >= CONJURE_ATTEMPTS_PER_ITEM)
            return Finish(action, createFailed);
        ++line.conjureAttempts;
        // Existing Playerbots actions: the highest usable rank (healthstones need a soul shard).
        if (!GET_PLAYERBOT_AI(bot)->DoSpecificAction(CreateActionFor(line.kind), Event(), true))
            LOG_DEBUG("module", "[LLMChatter] action {} conjure attempt {} not started", action.id,
                line.conjureAttempts);
        return false; // one cast per step
    }

    action.phase = Phase::OpenTrade;
    action.phaseMs = now;
    return false;
}

bool StepOpenTrade(RunningAction& action, Player* bot, Player* requester)
{
    if (Player* theirs = requester->GetTrader(); theirs && theirs != bot)
        return Finish(action, Outcome::RequesterTrading);
    if (Player* mine = bot->GetTrader(); mine && mine != requester)
        return Finish(action, Outcome::BotBusy);
    if (bot->GetMapId() != requester->GetMapId() || !bot->IsWithinDistInMap(requester, TRADE_DISTANCE))
        return Finish(action, Outcome::TooFarToTrade);

    // The same storage check the core trade runs on accept: refuse up front
    // instead of opening a window the requester can never complete.
    std::array<Item*, TRADE_SLOT_TRADED_COUNT> offer{};
    int offered = 0;
    for (SupplyLine const& line : action.lines)
    {
        Item* item = bot->GetItemByGuid(line.itemGuid);
        if (!item || item->IsInTrade())
            return Finish(action, Outcome::ConjureFailed);
        offer[offered++] = item;
    }
    uint32 limitedEntry = 0;
    InventoryResult const storable = requester->CanStoreItems(offer.data(), offered, &limitedEntry);
    if (storable == EQUIP_ERR_CANT_CARRY_MORE_OF_THIS || storable == EQUIP_ERR_ITEM_MAX_LIMIT_CATEGORY_COUNT_EXCEEDED)
        return Finish(action, Outcome::RequesterHasOne); // e.g. one healthstone at a time
    if (storable != EQUIP_ERR_OK)
        return Finish(action, Outcome::RequesterBagsFull);

    for (SupplyLine& line : action.lines)
        line.trade.countBefore = requester->GetItemCount(line.entry);

    if (bot->GetTrader() != requester)
    {
        // Core trade initiation: every refusal (combat, stun, dead, distance,
        // ignore) is enforced by the handler itself.
        WorldPacket packet(CMSG_INITIATE_TRADE, 8);
        packet << requester->GetGUID();
        bot->GetSession()->HandleInitiateTradeOpcode(packet);
    }
    if (bot->GetTrader() != requester || !bot->GetTradeData())
        return Finish(action, Outcome::TradeRefused);

    action.phase = Phase::PlaceItems;
    action.phaseMs = getMSTime();
    return false;
}

bool StepPlaceItems(RunningAction& action, Player* bot, Player* requester)
{
    if (bot->GetTrader() != requester || !bot->GetTradeData())
        return Finish(action, Outcome::TradeCanceled); // closed before anything was offered
    if (getMSTimeDiff(action.phaseMs, getMSTime()) < TRADE_PLACE_DELAY_MS)
        return false; // let the requester's client open the window first

    uint8 tradeSlot = 0;
    for (SupplyLine& line : action.lines)
    {
        Item* item = bot->GetItemByGuid(line.itemGuid);
        if (!item || item->IsInTrade())
            return Finish(action, Outcome::ConjureFailed);
        WorldPacket packet(CMSG_SET_TRADE_ITEM, 3);
        packet << uint8(tradeSlot) << uint8(item->GetBagSlot()) << uint8(item->GetSlot());
        bot->GetSession()->HandleSetTradeItemOpcode(packet);
        if (!bot->GetTradeData() || bot->GetTradeData()->GetItem(TradeSlots(tradeSlot)) != item)
            return Finish(action, Outcome::TradeRefused);
        line.trade.itemEntry = line.entry;
        line.trade.offered = item->GetCount();
        ++tradeSlot;
    }

    Reply(action, Outcome::TradeOpened);
    action.phase = Phase::AwaitTrade;
    action.phaseMs = getMSTime();
    return false;
}

bool StepAwaitTrade(RunningAction& action, Player* bot, Player* requester)
{
    if (bot->GetTrader() == requester)
    {
        // The requester accepts or cancels; Playerbots' TradeStatusAction
        // accepts on the bot's side after the requester does.
        uint32 const now = getMSTime();
        if (getMSTimeDiff(action.phaseMs, now) > sLLMChatterConfig->_actionsTradeTimeoutSeconds * 1000)
        {
            action.timedOut = true;
            CancelOpenTrade(action);
            return false;
        }
        TradeData* mine = bot->GetTradeData();
        TradeData* theirs = requester->GetTradeData();
        if (!mine || !theirs)
            return false;
        if (!theirs->IsAccepted())
        {
            action.requesterAcceptedMs = 0;
            return false;
        }
        if (!action.requesterAcceptedMs)
            action.requesterAcceptedMs = now;

        AcceptState accept;
        accept.requesterAccepted = true;
        accept.botAccepted = mine->IsAccepted();
        accept.msSinceRequesterAccepted = getMSTimeDiff(action.requesterAcceptedMs, now);
        accept.requesterSideEmpty = theirs->GetMoney() == 0;
        accept.offerExact = mine->GetMoney() == 0;
        for (uint8 slot = 0; slot < TRADE_SLOT_TRADED_COUNT; ++slot)
        {
            if (theirs->GetItem(TradeSlots(slot)))
                accept.requesterSideEmpty = false;
            Item* offered = mine->GetItem(TradeSlots(slot));
            SupplyLine const* line = slot < action.lines.size() ? &action.lines[slot] : nullptr;
            if (line ? (!offered || offered->GetGUID() != line->itemGuid || offered->GetCount() != line->trade.offered)
                     : offered != nullptr)
                accept.offerExact = false;
        }
        if (ShouldAcceptForBot(accept))
        {
            LOG_INFO("module", "[LLMChatter] bot action {}: requester accepted, accepting the bot side", action.id);
            WorldPacket packet(CMSG_ACCEPT_TRADE, 4);
            packet << uint32(0);
            bot->GetSession()->HandleAcceptTradeOpcode(packet);
        }
        return false;
    }

    std::vector<TradedLine> lines;
    for (SupplyLine& line : action.lines)
    {
        line.trade.countAfter = requester->GetItemCount(line.entry);
        lines.push_back(line.trade);
    }
    return Finish(action, ClassifyTradeEnd(lines, action.timedOut));
}

// ---------------------------------------------------------------------------
// Mage portal: the mage casts it next to the requester; the requester clicks it.
// ---------------------------------------------------------------------------
// The portal object this mage's cast created. The core sets the owner and spell id on
// portal objects but, unlike fishing nodes or rituals, never adds them to the caster's
// object list, so Unit::GetGameObject(spell) cannot see them.
GameObject* FindOwnPortal(Player* bot, uint32 spell)
{
    SpellInfo const* info = sSpellMgr->GetSpellInfo(spell);
    if (!info)
        return nullptr;
    for (SpellEffectInfo const& effect : info->Effects)
    {
        if (effect.Effect != SPELL_EFFECT_TRANS_DOOR || !effect.MiscValue)
            continue;
        GameObject* portal = bot->FindNearestGameObject(uint32(effect.MiscValue), 15.0f, true);
        if (portal && portal->GetOwnerGUID() == bot->GetGUID() && portal->GetSpellId() == spell)
            return portal;
    }
    return nullptr;
}

bool StepPortal(RunningAction& action, Player* bot, Player* requester)
{
    uint32 const now = getMSTime();
    uint32 const spell = PortalSpellFor(action.destination, bot->GetTeamId() == TEAM_ALLIANCE);
    if (action.casts)
    {
        if (bot->IsNonMeleeSpellCast(false))
            return false; // ten-second cast in flight
        // Done or interrupted: only a portal object that actually exists counts.
        return Finish(action, FindOwnPortal(bot, spell) ? Outcome::PortalOpened : Outcome::PortalFailed);
    }
    if (action.destination == Destination::None)
        return Finish(action, Outcome::PortalWhere);
    if (!spell)
        return Finish(action, Outcome::PortalWrongFaction);
    if (!bot->HasSpell(spell))
        return Finish(action, Outcome::PortalNotLearned);
    if (bot->IsInCombat())
        return Finish(action, Outcome::PortalInCombat);
    if (bot->GetMapId() != requester->GetMapId() || !bot->IsWithinDistInMap(requester, HEAL_RANGE))
        return Finish(action, Outcome::PortalTooFar);
    if (bot->IsNonMeleeSpellCast(false))
        return false; // finishing something else first

    PlayerbotAI* ai = GET_PLAYERBOT_AI(bot);
    if (ai->CanCastSpell(spell, bot) && ai->CastSpell(spell, bot))
    {
        action.casts = 1;
        action.progressMs = now;
        return false;
    }
    if (getMSTimeDiff(action.progressMs, now) < 2500)
        return false; // global cooldown or a movement step
    return Finish(action, bot->HasItemCount(ITEM_RUNE_OF_PORTALS, 1) ? Outcome::PortalFailed : Outcome::PortalNoRunes);
}

// ---------------------------------------------------------------------------
// Requested buff on the requester (single-type buffs only; see the policy).
// ---------------------------------------------------------------------------
bool HasBuff(PlayerbotAI* ai, Unit* target, LLMChatterActionPolicy::Buff buff)
{
    for (char const* const* name = BuffAuraNames(buff); *name; ++name)
        if (ai->HasAura(*name, target))
            return true;
    return false;
}

bool StepBuff(RunningAction& action, Player* bot, Player* requester)
{
    PlayerbotAI* ai = GET_PLAYERBOT_AI(bot);
    uint32 const now = getMSTime();
    char const* const spell = BuffSpellName(action.buff);
    if (action.casts)
    {
        if (bot->IsNonMeleeSpellCast(false))
            return false;
        // Reported only when the aura is actually on the requester.
        return Finish(action, HasBuff(ai, requester, action.buff) ? Outcome::Buffed : Outcome::BuffFailed);
    }
    if (HasBuff(ai, requester, action.buff))
        return Finish(action, Outcome::AlreadyBuffed);
    if (!ai->GetAiObjectContext()->GetValue<uint32>("spell id", spell)->Get())
        return Finish(action, Outcome::BuffNotLearned);
    if (bot->GetMapId() != requester->GetMapId() || !bot->IsWithinDistInMap(requester, HEAL_RANGE)
        || !bot->IsWithinLOSInMap(requester))
        return Finish(action, Outcome::BuffTooFar);
    if (bot->IsNonMeleeSpellCast(false))
        return false;
    if (ai->CanCastSpell(spell, requester) && ai->CastSpell(spell, requester))
    {
        action.casts = 1;
        action.progressMs = now;
        return false;
    }
    if (getMSTimeDiff(action.progressMs, now) < 2500)
        return false; // global cooldown, a movement step, a mana tick
    return Finish(action, Outcome::BuffFailed);
}

// Returns true once the action reached a terminal outcome.
bool Step(RunningAction& action)
{
    Player* bot = nullptr;
    Player* requester = nullptr;
    if (std::optional<Outcome> invalid = ValidatePair(action, bot, requester))
        return Finish(action, *invalid); // also cancels a trade this action opened
    if (!PlayerbotThreadOwnership::IsOwnerContextFor(bot))
        return false; // not ours to touch this tick; try again next tick

    switch (action.phase)
    {
        case Phase::Heal: return StepHeal(action, bot, requester);
        case Phase::Gather: return StepGather(action, bot, requester);
        case Phase::OpenTrade: return StepOpenTrade(action, bot, requester);
        case Phase::PlaceItems: return StepPlaceItems(action, bot, requester);
        case Phase::AwaitTrade: return StepAwaitTrade(action, bot, requester);
        case Phase::Portal: return StepPortal(action, bot, requester);
        case Phase::Buff: return StepBuff(action, bot, requester);
    }
    return true;
}

void Start(uint32 id, uint32 botGuid, uint32 requesterGuid, std::string audience, ActionChannel channel, Intent intent,
    Supplies supplies, Destination destination, LLMChatterActionPolicy::Buff buff)
{
    RunningAction action;
    action.id = id;
    action.botGuid = botGuid;
    action.requesterGuid = requesterGuid;
    action.audience = std::move(audience);
    action.channel = channel;
    action.destination = destination;
    action.buff = buff;
    action.intent = intent;
    action.supplies = supplies;
    action.startedMs = action.progressMs = action.phaseMs = getMSTime();

    if (!IsWellFormed(intent, supplies))
    {
        PersistStatus(id, "failed", OutcomeId(Outcome::InvalidRequest));
        return;
    }

    switch (_registry.Admit(id, botGuid, requesterGuid, intent))
    {
        case Admission::AlreadySeen:
            return; // overlapping poll returned a row we already own
        case Admission::DuplicateActive:
            PersistStatus(id, "failed", OutcomeId(Outcome::Duplicate));
            return; // the running action answers; never cast or trade twice
        case Admission::BotBusy:
            PersistStatus(id, "failed", OutcomeId(Outcome::BotBusy));
            Reply(action, Outcome::BotBusy);
            return;
        case Admission::Start:
            break;
    }

    CharacterDatabase.Execute(
        "UPDATE llm_chatter_bot_actions SET status='running' WHERE id={} AND status='pending'", id);

    Player* bot = FindByLow(botGuid);
    Player* requester = FindByLow(requesterGuid);
    if (std::optional<Outcome> invalid = ValidatePair(action, bot, requester))
    {
        Finish(action, *invalid);
        return;
    }
    if (!CanServe(intent, bot->getClass(), PlayerbotAI::IsHeal(bot)))
    {
        Finish(action, intent == Intent::HealRequester ? Outcome::NotHealer
            : intent == Intent::ProvideHealthstone ? Outcome::NotWarlock
            : intent == Intent::BuffRequester ? Outcome::NotMyBuff : Outcome::NotMage);
        return;
    }
    if (intent == Intent::BuffRequester)
    {
        // "buff me" means this bot's own buff; a named buff must be this class's.
        if (action.buff == LLMChatterActionPolicy::Buff::ClassDefault)
            action.buff = DefaultBuffFor(bot->getClass());
        if (action.buff == LLMChatterActionPolicy::Buff::None || BuffClass(action.buff) != bot->getClass())
        {
            Finish(action, Outcome::NotMyBuff);
            return;
        }
        action.phase = Phase::Buff;
    }
    else if (intent == Intent::OpenPortal)
        action.phase = Phase::Portal;
    else if (intent == Intent::ProvideSupplies || intent == Intent::ProvideHealthstone)
    {
        // Playerbots' TradeStatusAction cancels every trade from a random bot
        // when random-bot trading is off; refuse before conjuring anything.
        if (sPlayerbotAIConfig.EnableRandomBotTrading == 0
            && (sRandomPlayerbotMgr.IsRandomBot(bot) || sRandomPlayerbotMgr.IsAddclassBot(bot)))
        {
            Finish(action, Outcome::TradingDisabled);
            return;
        }
        action.phase = Phase::Gather;
        if (intent == Intent::ProvideHealthstone)
        {
            SupplyLine line;
            line.kind = SupplyKind::Healthstone;
            action.lines.push_back(line);
        }
        for (SupplyKind const kind : { SupplyKind::Food, SupplyKind::Water })
        {
            if (intent != Intent::ProvideSupplies
                || (kind == SupplyKind::Food ? !WantsFood(supplies) : !WantsWater(supplies)))
                continue;
            SupplyLine line;
            line.kind = kind;
            action.lines.push_back(line);
        }
    }
    else
        action.phase = Phase::Heal;

    _running.emplace(id, std::move(action));
}

void PollRequests()
{
    if (_fetchInFlight)
        return;
    if (!_startupSwept)
    {
        // Running rows from a previous process lost their game-side state.
        _startupSwept = true;
        LOG_INFO("module", "[LLMChatter] bot actions on: polling every {} ms", sLLMChatterConfig->_actionsPollMs);
        CharacterDatabase.Execute(
            "UPDATE llm_chatter_bot_actions SET status='failed', outcome='server_restart', finished_at=NOW(6) "
            "WHERE status='running'");
    }
    CharacterDatabase.Execute(
        "UPDATE llm_chatter_bot_actions SET status='expired', outcome='expired', finished_at=NOW(6) "
        "WHERE status='pending' AND expires_at <= NOW(6) LIMIT 100");
    uint32 const nowMs = getMSTime();
    if (!_lastPruneMs || getMSTimeDiff(_lastPruneMs, nowMs) >= ACTION_PRUNE_INTERVAL_MS)
    {
        _lastPruneMs = nowMs ? nowMs : 1;
        CharacterDatabase.Execute(
            "DELETE FROM llm_chatter_bot_actions "
            "WHERE status IN ('completed','failed','expired') "
            "AND created_at < NOW(6) - INTERVAL 1 DAY LIMIT 5000");
    }

    _fetchInFlight = true;
    std::string const sql = Acore::StringFormat(
        "SELECT id, bot_guid, requester_guid, audience, intent, supplies, channel, destination, buff "
        "FROM llm_chatter_bot_actions "
        "WHERE status='pending' AND expires_at > NOW(6) ORDER BY id LIMIT {}", ACTION_FETCH_LIMIT);
    Processor().AddCallback(CharacterDatabase.AsyncQuery(sql).WithCallback([](QueryResult result)
    {
        _fetchInFlight = false;
        if (!result || IsLLMChatterAsyncShutdown() || !sLLMChatterConfig || !sLLMChatterConfig->IsEnabled()
            || !sLLMChatterConfig->_actionsEnable)
            return;
        LOG_INFO("module", "[LLMChatter] bot actions fetched {} pending request(s)", result->GetRowCount());
        do
        {
            Field* f = result->Fetch();
            Start(f[0].Get<uint32>(), f[1].Get<uint32>(), f[2].Get<uint32>(), f[3].Get<std::string>(),
                ParseChannel(f[6].Get<std::string>()), ParseIntent(f[4].Get<std::string>()),
                ParseSupplies(f[5].Get<std::string>()), ParseDestination(f[7].Get<std::string>()),
                ParseBuff(f[8].Get<std::string>()));
        } while (result->NextRow());
        _registry.TrimSeen(4096);
    }));
}
} // namespace

namespace
{
std::unordered_map<uint32, uint32> _sayCooldownMs; // requester low guid -> last queued /say candidate

// Cheap pre-filter only: the bridge's lexical gate and classifier decide.
bool HasActionWords(std::string const& lower)
{
    static char const* const words[] = { "heal", "top", "patch", "hp", "health", "food", "water", "drink",
        "eat", "bread", "conjure", "refresh", "muffin", "biscuit", "stone", "cookie", "port", "tp", "teleport", "buff", "fort", "motw", "gotw", "wild", "thorns", "intellect",
        "ai", "int", "shadow" };
    return std::any_of(std::begin(words), std::end(words),
        [&lower](char const* word) { return lower.find(word) != std::string::npos; });
}
} // namespace

void HandlePlayerSayActionRequest(Player* player, uint32 type, uint32 language, std::string const& message)
{
    if (!sLLMChatterConfig || !sLLMChatterConfig->IsEnabled() || !sLLMChatterConfig->_actionsEnable)
        return;
    if (type != CHAT_MSG_SAY || language == LANG_ADDON || !player || IsPlayerBot(player) || !player->IsInWorld())
        return;
    Group* group = player->GetGroup();
    if (!group)
        return;

    size_t const first = message.find_first_not_of(" \t\r\n");
    if (first == std::string::npos)
        return;
    std::string text = message.substr(first, message.find_last_not_of(" \t\r\n") - first + 1);
    // Playerbots owns every command and selector, exactly as on the whisper path.
    if (text[0] == '@' || text[0] == '.' || text[0] == '#' || IsLikelyPlayerbotControlCommand(text)
        || sLLMChatterConfig->IsPlayerChatPrefixIgnored(text))
        return;
    std::string lower = text;
    std::transform(lower.begin(), lower.end(), lower.begin(),
        [](unsigned char c) { return static_cast<char>(std::tolower(c)); });
    if (!HasActionWords(lower))
        return;
    text = NormalizeChatTextForDb(text, sLLMChatterConfig->_maxMessageLength);
    if (text.empty())
        return;

    float const range = sWorld->getFloatConfig(CONFIG_LISTEN_RANGE_SAY);
    std::vector<std::pair<float, Player*>> bots;
    for (GroupReference* ref = group->GetFirstMember(); ref; ref = ref->next())
    {
        Player* member = ref->GetSource();
        if (!member || member == player || !IsPlayerBot(member) || !member->IsInWorld() || !member->IsAlive()
            || member->GetMapId() != player->GetMapId() || member->GetTeamId() != player->GetTeamId()
            || !member->IsWithinDistInMap(player, range))
            continue;
        bots.emplace_back(member->GetDistance(player), member);
    }
    if (bots.empty())
        return;
    std::sort(bots.begin(), bots.end(), [](auto const& a, auto const& b) { return a.first < b.first; });

    uint32 const now = getMSTime();
    uint32 const requesterLow = player->GetGUID().GetCounter();
    if (auto it = _sayCooldownMs.find(requesterLow);
        it != _sayCooldownMs.end() && getMSTimeDiff(it->second, now) < sLLMChatterConfig->_whisperCooldownSeconds * 1000)
        return;
    _sayCooldownMs[requesterLow] = now;
    if (_sayCooldownMs.size() > 4096)
        _sayCooldownMs.clear();

    std::string list;
    for (auto const& [distance, bot] : bots)
    {
        if (!list.empty())
            list += ",";
        list += Acore::StringFormat("{{\"bot_guid\":{},\"bot_name\":\"{}\",\"class\":{},\"healer\":{}}}",
            bot->GetGUID().GetCounter(), ChatterJsonEscape(bot->GetName()), uint32(bot->getClass()),
            PlayerbotAI::IsHeal(bot) ? "true" : "false");
    }
    std::string const extra = Acore::StringFormat(
        "{{\"reactive_audience\":\"say:{}:{}\",\"reactive_turn\":\"{}\",\"player_name\":\"{}\","
        "\"player_message\":\"{}\",\"bots\":[{}]}}",
        ReactiveProcessEpochId(), requesterLow, NewReactiveTurn(), ChatterJsonEscape(player->GetName()),
        ChatterJsonEscape(text), list);
    QueueChatterEvent("bot_action_say", "player", player->GetZoneId(), player->GetMapId(),
        GetChatterEventPriority("bot_action_say"), "", requesterLow, player->GetName(), 0, "", 0,
        EscapeString(extra), 0, sLLMChatterConfig->_whisperExpirySeconds, false);
}

void AbortChatterActions(char const* reason)
{
    for (auto& [id, action] : _running)
    {
        if (action.phase == Phase::PlaceItems || action.phase == Phase::AwaitTrade)
            CancelOpenTrade(action);
        PersistStatus(id, "failed", reason);
    }
    _running.clear();
    _registry.Clear();
}

void UpdateChatterActions()
{
    if (!sLLMChatterConfig->IsEnabled() || !sLLMChatterConfig->_actionsEnable)
    {
        if (!_running.empty())
            AbortChatterActions("disabled");
        return;
    }

    uint32 const now = getMSTime();
    if (getMSTimeDiff(_lastPollMs, now) >= sLLMChatterConfig->_actionsPollMs)
    {
        _lastPollMs = now;
        PollRequests();
    }

    if (_running.empty() || getMSTimeDiff(_lastTickMs, now) < ACTION_TICK_MS)
        return;
    _lastTickMs = now;
    for (auto it = _running.begin(); it != _running.end();)
        it = Step(it->second) ? _running.erase(it) : std::next(it);
}
