/*
 * mod-llm-chatter - requested bot actions: game-free decision policy.
 *
 * The bridge classifies a real player's whisper into a small typed intent and
 * stores it in llm_chatter_bot_actions. Everything here is trusted world-side
 * policy: parsing the stored row, the per-tick heal decision, trade outcome
 * classification, duplicate admission and the outcome reply text. It has no
 * game includes so tools/tests/cpp can compile and run it standalone.
 */
#ifndef MOD_LLM_CHATTER_ACTION_POLICY_H
#define MOD_LLM_CHATTER_ACTION_POLICY_H

#include <cstdint>
#include <string_view>
#include <unordered_map>
#include <unordered_set>

namespace LLMChatterActionPolicy
{
enum class Intent : uint8_t
{
    None,
    HealRequester,
    ProvideSupplies
};

enum class Supplies : uint8_t
{
    None,
    Food,
    Water,
    Both
};

// Where the request was made, and so where the bot answers.
enum class ActionChannel : uint8_t
{
    Whisper,
    Party,
    Say
};

inline ActionChannel ParseChannel(std::string_view text)
{
    if (text == "party")
        return ActionChannel::Party;
    if (text == "say")
        return ActionChannel::Say;
    return ActionChannel::Whisper;
}

// Class ids as in SharedDefines.h (kept numeric so this header stays game-free).
constexpr uint8_t CLASS_ID_PALADIN = 2;
constexpr uint8_t CLASS_ID_PRIEST = 5;
constexpr uint8_t CLASS_ID_SHAMAN = 7;
constexpr uint8_t CLASS_ID_MAGE = 8;
constexpr uint8_t CLASS_ID_DRUID = 11;

inline Intent ParseIntent(std::string_view text)
{
    if (text == "heal_requester")
        return Intent::HealRequester;
    if (text == "provide_supplies")
        return Intent::ProvideSupplies;
    return Intent::None;
}

inline Supplies ParseSupplies(std::string_view text)
{
    if (text == "food")
        return Supplies::Food;
    if (text == "water")
        return Supplies::Water;
    if (text == "both")
        return Supplies::Both;
    return Supplies::None;
}

inline bool WantsFood(Supplies s) { return s == Supplies::Food || s == Supplies::Both; }
inline bool WantsWater(Supplies s) { return s == Supplies::Water || s == Supplies::Both; }

// A stored row is executable only as one of the two supported shapes.
inline bool IsWellFormed(Intent intent, Supplies supplies)
{
    if (intent == Intent::HealRequester)
        return supplies == Supplies::None;
    if (intent == Intent::ProvideSupplies)
        return supplies != Supplies::None;
    return false;
}

inline bool IsHealingClass(uint8_t classId)
{
    return classId == CLASS_ID_PRIEST || classId == CLASS_ID_PALADIN || classId == CLASS_ID_DRUID
        || classId == CLASS_ID_SHAMAN;
}

inline bool IsSupplyClass(uint8_t classId) { return classId == CLASS_ID_MAGE; }

// Healer eligibility: a healing class whose Playerbots AI runs a heal strategy.
inline bool CanServe(Intent intent, uint8_t classId, bool hasHealStrategy)
{
    if (intent == Intent::HealRequester)
        return IsHealingClass(classId) && hasHealStrategy;
    if (intent == Intent::ProvideSupplies)
        return IsSupplyClass(classId);
    return false;
}

// ---------------------------------------------------------------------------
// Outcomes. The id is written to llm_chatter_bot_actions.outcome; the reply is
// whispered only when the outcome is known from game state.
// ---------------------------------------------------------------------------
enum class Outcome : uint8_t
{
    AlreadyFull,
    ToppedOff,
    HealStopped,
    TargetDead,
    OutOfRange,
    NoLineOfSight,
    CannotCast,
    NotHealer,
    NotMage,
    NotGrouped,
    RequesterGone,
    BotUnavailable,
    BotBusy,
    Duplicate,
    Expired,
    InvalidRequest,
    TradingDisabled,
    ConjureFailed,
    TooFarToTrade,
    RequesterTrading,
    RequesterBagsFull,
    TradeRefused,
    TradeOpened,      // progress notice, not terminal
    Delivered,
    TradeCanceled,
    TradeTimedOut
};

inline char const* OutcomeId(Outcome o)
{
    switch (o)
    {
        case Outcome::AlreadyFull: return "already_full";
        case Outcome::ToppedOff: return "topped_off";
        case Outcome::HealStopped: return "heal_stopped";
        case Outcome::TargetDead: return "target_dead";
        case Outcome::OutOfRange: return "out_of_range";
        case Outcome::NoLineOfSight: return "no_line_of_sight";
        case Outcome::CannotCast: return "cannot_cast";
        case Outcome::NotHealer: return "not_healer";
        case Outcome::NotMage: return "not_mage";
        case Outcome::NotGrouped: return "not_grouped";
        case Outcome::RequesterGone: return "requester_gone";
        case Outcome::BotUnavailable: return "bot_unavailable";
        case Outcome::BotBusy: return "bot_busy";
        case Outcome::Duplicate: return "duplicate";
        case Outcome::Expired: return "expired";
        case Outcome::InvalidRequest: return "invalid_request";
        case Outcome::TradingDisabled: return "trading_disabled";
        case Outcome::ConjureFailed: return "conjure_failed";
        case Outcome::TooFarToTrade: return "too_far_to_trade";
        case Outcome::RequesterTrading: return "requester_trading";
        case Outcome::RequesterBagsFull: return "requester_bags_full";
        case Outcome::TradeRefused: return "trade_refused";
        case Outcome::TradeOpened: return "trade_opened";
        case Outcome::Delivered: return "delivered";
        case Outcome::TradeCanceled: return "trade_canceled";
        case Outcome::TradeTimedOut: return "trade_timed_out";
    }
    return "unknown";
}

inline bool IsSuccess(Outcome o)
{
    return o == Outcome::AlreadyFull || o == Outcome::ToppedOff || o == Outcome::Delivered;
}

// Player-facing line for an outcome, or nullptr for outcomes that stay silent
// (duplicates and requester-gone have nobody to tell). Lines state only what
// the game reported.
inline char const* OutcomeReply(Outcome o, Supplies supplies)
{
    switch (o)
    {
        case Outcome::AlreadyFull: return "You're already at full health.";
        case Outcome::ToppedOff: return "There, you're topped off.";
        case Outcome::HealStopped: return "That's as much as I can heal you right now.";
        case Outcome::TargetDead: return "Can't heal you while you're dead.";
        case Outcome::OutOfRange: return "You're out of my healing range, come closer and ask again.";
        case Outcome::NoLineOfSight: return "I can't see you from here, step into view and ask again.";
        case Outcome::CannotCast: return "I can't cast a heal right now.";
        case Outcome::NotHealer: return "I'm not set up to heal right now.";
        case Outcome::NotMage: return "I can't conjure food or water.";
        case Outcome::NotGrouped: return "Group up with me first and ask again.";
        case Outcome::BotBusy: return "Give me a moment, I'm still busy.";
        case Outcome::TradingDisabled: return "I'm not able to trade right now.";
        case Outcome::ConjureFailed: return "I couldn't conjure that right now.";
        case Outcome::TooFarToTrade: return "Come closer so I can trade with you, then ask again.";
        case Outcome::RequesterTrading: return "You're already in a trade, ask again when it's done.";
        case Outcome::RequesterBagsFull: return "Your bags are full, make some room and ask again.";
        case Outcome::TradeRefused: return "I couldn't open a trade with you.";
        case Outcome::TradeOpened:
            if (supplies == Supplies::Both)
                return "Opening a trade with food and water.";
            return supplies == Supplies::Food ? "Opening a trade with food." : "Opening a trade with water.";
        case Outcome::Delivered: return "Enjoy!";
        case Outcome::TradeCanceled: return "No problem, the trade's canceled.";
        case Outcome::TradeTimedOut: return "Canceled the trade since it sat open too long.";
        case Outcome::Duplicate:
        case Outcome::RequesterGone:
        case Outcome::BotUnavailable:
        case Outcome::Expired:
        case Outcome::InvalidRequest:
            return nullptr;
    }
    return nullptr;
}

// ---------------------------------------------------------------------------
// Heal loop: one decision per tick, reassessed after every cast.
// ---------------------------------------------------------------------------
struct HealState
{
    bool targetAlive = true;
    bool targetFull = false;
    bool botCasting = false;
    bool inRange = true;
    bool inLineOfSight = true;
    uint32_t casts = 0;
    uint32_t maxCasts = 6;
    bool pastDeadline = false;
    // Milliseconds since the heal loop last started a cast (or began).
    uint32_t msSinceProgress = 0;
    uint32_t castGraceMs = 2500;
};

enum class HealStep : uint8_t
{
    Wait,       // a cast is in flight: reassess when it lands
    TryCast,    // attempt one heal through Playerbots; on failure call OnCastUnavailable
    Finish      // see HealFinish()
};

struct HealDecision
{
    HealStep step = HealStep::Wait;
    Outcome outcome = Outcome::ToppedOff;
};

inline HealDecision DecideHeal(HealState const& s)
{
    if (!s.targetAlive)
        return { HealStep::Finish, Outcome::TargetDead };
    if (s.targetFull)
        return { HealStep::Finish, s.casts == 0 ? Outcome::AlreadyFull : Outcome::ToppedOff };
    if (s.botCasting)
        return { HealStep::Wait, Outcome::ToppedOff };
    if (s.casts >= s.maxCasts || s.pastDeadline)
        return { HealStep::Finish, s.casts == 0 ? Outcome::CannotCast : Outcome::HealStopped };
    if (!s.inRange)
        return { HealStep::Finish, Outcome::OutOfRange };
    if (!s.inLineOfSight)
        return { HealStep::Finish, Outcome::NoLineOfSight };
    return { HealStep::TryCast, Outcome::ToppedOff };
}

// No heal could start this tick (global cooldown, a movement step, mana tick).
// Keep trying briefly before giving up, so a GCD never ends the request.
inline HealDecision OnCastUnavailable(HealState const& s)
{
    if (s.msSinceProgress < s.castGraceMs)
        return { HealStep::Wait, Outcome::ToppedOff };
    return { HealStep::Finish, s.casts == 0 ? Outcome::CannotCast : Outcome::HealStopped };
}

// ---------------------------------------------------------------------------
// Trade end: the requester's own bag counts decide what happened.
// ---------------------------------------------------------------------------
struct TradedLine
{
    uint32_t itemEntry = 0;
    uint32_t countBefore = 0;   // requester's count of this entry when the trade opened
    uint32_t countAfter = 0;    // after the trade window closed
    uint32_t offered = 0;       // stack size the bot placed
};

template <typename Range>
inline Outcome ClassifyTradeEnd(Range const& lines, bool timedOut)
{
    bool any = false;
    for (TradedLine const& line : lines)
    {
        any = true;
        if (line.offered == 0 || line.countAfter < line.countBefore + line.offered)
            return timedOut ? Outcome::TradeTimedOut : Outcome::TradeCanceled;
    }
    if (!any)
        return timedOut ? Outcome::TradeTimedOut : Outcome::TradeCanceled;
    return Outcome::Delivered;
}

// ---------------------------------------------------------------------------
// Bot-side accept. Playerbots' TradeStatusAction normally accepts after the
// requester does, but it can miss the accept when trade updates arrive in a
// burst. Only then, and only for a pure gift of exactly what was offered,
// does the executor accept the bot's side. The requester always accepts first.
// ---------------------------------------------------------------------------
struct AcceptState
{
    bool requesterAccepted = false;
    bool botAccepted = false;
    bool offerExact = false;           // bot side holds exactly the stacks this action placed
    bool requesterSideEmpty = false;   // requester offers no items and no money
    uint32_t msSinceRequesterAccepted = 0;
    uint32_t graceMs = 1500;
};

inline bool ShouldAcceptForBot(AcceptState const& s)
{
    return s.requesterAccepted && !s.botAccepted && s.offerExact && s.requesterSideEmpty
        && s.msSinceRequesterAccepted >= s.graceMs;
}

// ---------------------------------------------------------------------------
// Admission: every row id runs at most once, and each bot runs one action.
// ---------------------------------------------------------------------------
enum class Admission : uint8_t
{
    Start,
    AlreadySeen,      // same row fetched again (overlapping poll): ignore
    DuplicateActive,  // same requester already has this intent running on this bot
    BotBusy           // the bot is serving another request
};

class Registry
{
public:
    struct Active
    {
        uint32_t requesterGuid = 0;
        Intent intent = Intent::None;
        uint32_t actionId = 0;
    };

    Admission Admit(uint32_t actionId, uint32_t botGuid, uint32_t requesterGuid, Intent intent)
    {
        if (!_seen.insert(actionId).second)
            return Admission::AlreadySeen;
        auto it = _active.find(botGuid);
        if (it != _active.end())
        {
            if (it->second.requesterGuid == requesterGuid && it->second.intent == intent)
                return Admission::DuplicateActive;
            return Admission::BotBusy;
        }
        _active.emplace(botGuid, Active{ requesterGuid, intent, actionId });
        return Admission::Start;
    }

    void Release(uint32_t botGuid, uint32_t actionId)
    {
        auto it = _active.find(botGuid);
        if (it != _active.end() && it->second.actionId == actionId)
            _active.erase(it);
    }

    bool IsActive(uint32_t botGuid) const { return _active.count(botGuid) != 0; }
    std::size_t ActiveCount() const { return _active.size(); }

    // Seen ids only need to outlive the poll window; bound the set.
    void TrimSeen(std::size_t limit)
    {
        if (_seen.size() > limit)
            _seen.clear();
    }

    void Clear()
    {
        _seen.clear();
        _active.clear();
    }

private:
    std::unordered_set<uint32_t> _seen;
    std::unordered_map<uint32_t, Active> _active;
};
} // namespace LLMChatterActionPolicy

#endif
