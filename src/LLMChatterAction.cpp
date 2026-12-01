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
#include "LLMChatterShared.h"
#include "LLMChatterWhisper.h"

#include "Bag.h"
#include "DatabaseEnv.h"
#include "Event.h"
#include "Group.h"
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
#include "StringFormat.h"
#include "Timer.h"
#include "WorldPacket.h"
#include "WorldSession.h"

#include <array>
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
    AwaitTrade
};

struct SupplyLine
{
    bool food = false;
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
    Intent intent = Intent::None;
    Supplies supplies = Supplies::None;
    Phase phase = Phase::Heal;

    uint32 startedMs = 0;
    uint32 progressMs = 0;
    uint32 phaseMs = 0;
    uint32 casts = 0;
    bool timedOut = false;
    std::vector<SupplyLine> lines;
};

QueryCallbackProcessor& Processor() { return GetLLMChatterQueryProcessor(); }

LLMChatterActionPolicy::Registry _registry;
std::unordered_map<uint32, RunningAction> _running; // keyed by action id
bool _fetchInFlight = false;
bool _startupSwept = false;
uint32 _lastPollMs = 0;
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

void Reply(RunningAction const& action, Outcome outcome)
{
    char const* text = OutcomeReply(outcome, action.supplies);
    if (!text)
        return;
    Player* bot = FindByLow(action.botGuid);
    Player* requester = FindByLow(action.requesterGuid);
    if (!bot || !requester || !bot->IsInWorld() || !requester->IsInWorld())
        return;
    // Same pair binding and ignore check as whisper delivery.
    if (WhisperReactiveAudience(requester, bot) != action.audience)
        return;
    if (PlayerSocial* social = requester->GetSocial(); social && social->HasIgnore(bot->GetGUID()))
        return;
    bot->Whisper(text, LANG_UNIVERSAL, requester);
    StoreReactiveChat(action.audience, bot, true, text);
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
    LOG_DEBUG("module", "[LLMChatter] action {} bot={} requester={} -> {}", action.id, action.botGuid,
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
    if (WhisperReactiveAudience(requester, bot) != action.audience)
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
bool IsConjuredSupply(ItemTemplate const* proto, bool food)
{
    // Mirrors Playerbots FindFoodVisitor(conjured = true).
    return proto && proto->IsConjuredConsumable()
        && (proto->SubClass == ITEM_SUBCLASS_CONSUMABLE || proto->SubClass == ITEM_SUBCLASS_FOOD)
        && proto->Spells[0].SpellCategory == (food ? FOOD_SPELL_CATEGORY : DRINK_SPELL_CATEGORY);
}

Item* FindConjured(Player* bot, Player* requester, bool food)
{
    Item* best = nullptr;
    bool bestUsable = false;
    auto consider = [&](Item* item)
    {
        if (!item || item->IsInTrade() || !item->CanBeTraded())
            return;
        ItemTemplate const* proto = item->GetTemplate();
        if (!IsConjuredSupply(proto, food))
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
    if (getMSTimeDiff(action.startedMs, now) > sLLMChatterConfig->_actionsSupplyMaxSeconds * 1000)
        return Finish(action, Outcome::ConjureFailed);

    for (SupplyLine& line : action.lines)
    {
        if (!line.itemGuid.IsEmpty())
            continue;
        if (Item* item = FindConjured(bot, requester, line.food))
        {
            line.itemGuid = item->GetGUID();
            line.entry = item->GetEntry();
            continue;
        }
        if (line.conjureAttempts >= CONJURE_ATTEMPTS_PER_ITEM)
            return Finish(action, Outcome::ConjureFailed);
        ++line.conjureAttempts;
        // Existing Playerbots action: picks the highest usable conjure rank.
        if (!GET_PLAYERBOT_AI(bot)->DoSpecificAction(line.food ? "conjure food" : "conjure water", Event(), true))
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
    if (requester->CanStoreItems(offer.data(), offered, &limitedEntry) != EQUIP_ERR_OK)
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
        if (getMSTimeDiff(action.phaseMs, getMSTime()) > sLLMChatterConfig->_actionsTradeTimeoutSeconds * 1000)
        {
            action.timedOut = true;
            CancelOpenTrade(action);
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
    }
    return true;
}

void Start(uint32 id, uint32 botGuid, uint32 requesterGuid, std::string audience, Intent intent, Supplies supplies)
{
    RunningAction action;
    action.id = id;
    action.botGuid = botGuid;
    action.requesterGuid = requesterGuid;
    action.audience = std::move(audience);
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
        Finish(action, intent == Intent::HealRequester ? Outcome::NotHealer : Outcome::NotMage);
        return;
    }
    if (intent == Intent::ProvideSupplies)
    {
        // Playerbots' TradeStatusAction cancels every trade from a random bot
        // when random-bot trading is off; refuse before conjuring anything.
        if (sPlayerbotAIConfig.enableRandomBotTrading == 0
            && (sRandomPlayerbotMgr.IsRandomBot(bot) || sRandomPlayerbotMgr.IsAddclassBot(bot)))
        {
            Finish(action, Outcome::TradingDisabled);
            return;
        }
        action.phase = Phase::Gather;
        for (bool const food : { true, false })
        {
            if (food ? !WantsFood(supplies) : !WantsWater(supplies))
                continue;
            SupplyLine line;
            line.food = food;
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
        CharacterDatabase.Execute(
            "UPDATE llm_chatter_bot_actions SET status='failed', outcome='server_restart', finished_at=NOW(6) "
            "WHERE status='running'");
    }
    CharacterDatabase.Execute(
        "UPDATE llm_chatter_bot_actions SET status='expired', outcome='expired', finished_at=NOW(6) "
        "WHERE status='pending' AND expires_at <= NOW(6) LIMIT 100");

    _fetchInFlight = true;
    std::string const sql = Acore::StringFormat(
        "SELECT id, bot_guid, requester_guid, audience, intent, supplies FROM llm_chatter_bot_actions "
        "WHERE status='pending' AND expires_at > NOW(6) ORDER BY id LIMIT {}", ACTION_FETCH_LIMIT);
    Processor().AddCallback(CharacterDatabase.AsyncQuery(sql).WithCallback([](QueryResult result)
    {
        _fetchInFlight = false;
        if (!result || IsLLMChatterAsyncShutdown() || !sLLMChatterConfig || !sLLMChatterConfig->IsEnabled()
            || !sLLMChatterConfig->_actionsEnable)
            return;
        do
        {
            Field* f = result->Fetch();
            Start(f[0].Get<uint32>(), f[1].Get<uint32>(), f[2].Get<uint32>(), f[3].Get<std::string>(),
                ParseIntent(f[4].Get<std::string>()), ParseSupplies(f[5].Get<std::string>()));
        } while (result->NextRow());
        _registry.TrimSeen(4096);
    }));
}
} // namespace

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
