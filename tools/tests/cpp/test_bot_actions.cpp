// Standalone tests for src/LLMChatterActionPolicy.h: the world-side decision
// boundary for requested bot actions (heal the requester, mage supplies).
// Built and run by tools/tests/test_bot_actions.py.

#include "LLMChatterActionPolicy.h"

#include <cstdio>
#include <cstring>
#include <vector>

using namespace LLMChatterActionPolicy;

static int failures = 0;

#define CHECK(cond)                                                     \
    do                                                                  \
    {                                                                   \
        if (!(cond))                                                    \
        {                                                               \
            std::printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); \
            ++failures;                                                 \
        }                                                               \
    } while (0)

static void RowParsing()
{
    CHECK(ParseIntent("heal_requester") == Intent::HealRequester);
    CHECK(ParseIntent("provide_supplies") == Intent::ProvideSupplies);
    CHECK(ParseIntent("cast_pyroblast") == Intent::None);
    CHECK(ParseIntent("") == Intent::None);
    CHECK(ParseSupplies("both") == Supplies::Both);
    CHECK(ParseSupplies("mana gem") == Supplies::None);

    CHECK(IsWellFormed(Intent::HealRequester, Supplies::None));
    CHECK(!IsWellFormed(Intent::HealRequester, Supplies::Water));
    CHECK(IsWellFormed(Intent::ProvideSupplies, Supplies::Food));
    CHECK(!IsWellFormed(Intent::ProvideSupplies, Supplies::None));
    CHECK(!IsWellFormed(Intent::None, Supplies::None));

    CHECK(WantsFood(Supplies::Food) && !WantsWater(Supplies::Food));
    CHECK(WantsWater(Supplies::Water) && !WantsFood(Supplies::Water));
    CHECK(WantsFood(Supplies::Both) && WantsWater(Supplies::Both));
}

static void UnsupportedBot()
{
    // Healer: healing class AND a Playerbots heal strategy.
    CHECK(CanServe(Intent::HealRequester, CLASS_ID_PRIEST, true));
    CHECK(!CanServe(Intent::HealRequester, CLASS_ID_PRIEST, false)); // shadow priest
    CHECK(!CanServe(Intent::HealRequester, 1 /* warrior */, true));
    CHECK(!CanServe(Intent::HealRequester, CLASS_ID_MAGE, false));
    CHECK(CanServe(Intent::ProvideSupplies, CLASS_ID_MAGE, false));
    CHECK(!CanServe(Intent::ProvideSupplies, CLASS_ID_PRIEST, true));
    CHECK(!CanServe(Intent::None, CLASS_ID_MAGE, true));
    CHECK(std::strcmp(OutcomeReply(Outcome::NotHealer, Supplies::None), "I'm not set up to heal right now.") == 0);
}

static HealState Injured()
{
    HealState s;
    s.targetAlive = true;
    s.targetFull = false;
    return s;
}

static void HealLoop()
{
    // Injured requester: cast.
    HealState s = Injured();
    CHECK(DecideHeal(s).step == HealStep::TryCast);

    // Same request at full health: no cast at all.
    s.targetFull = true;
    HealDecision d = DecideHeal(s);
    CHECK(d.step == HealStep::Finish && d.outcome == Outcome::AlreadyFull);

    // A cast is in flight: wait and reassess after it lands.
    s = Injured();
    s.casts = 1;
    s.botCasting = true;
    CHECK(DecideHeal(s).step == HealStep::Wait);

    // Reassessed after the cast: full -> topped off; still hurt -> cast again.
    s.botCasting = false;
    CHECK(DecideHeal(s).step == HealStep::TryCast);
    s.targetFull = true;
    d = DecideHeal(s);
    CHECK(d.step == HealStep::Finish && d.outcome == Outcome::ToppedOff);

    // Invalid target at execution time.
    s = Injured();
    s.targetAlive = false;
    CHECK(DecideHeal(s).outcome == Outcome::TargetDead);
    s = Injured();
    s.inRange = false;
    CHECK(DecideHeal(s).outcome == Outcome::OutOfRange);
    s = Injured();
    s.inLineOfSight = false;
    CHECK(DecideHeal(s).outcome == Outcome::NoLineOfSight);

    // Bounded: cast budget and deadline.
    s = Injured();
    s.casts = 6;
    s.maxCasts = 6;
    d = DecideHeal(s);
    CHECK(d.step == HealStep::Finish && d.outcome == Outcome::HealStopped);
    s = Injured();
    s.pastDeadline = true;
    CHECK(DecideHeal(s).outcome == Outcome::CannotCast);

    // GCD / mana tick: keep trying briefly, then give up.
    s = Injured();
    s.msSinceProgress = 500;
    CHECK(OnCastUnavailable(s).step == HealStep::Wait);
    s.msSinceProgress = 3000;
    d = OnCastUnavailable(s);
    CHECK(d.step == HealStep::Finish && d.outcome == Outcome::CannotCast);
    s.casts = 2;
    CHECK(OnCastUnavailable(s).outcome == Outcome::HealStopped);

    CHECK(IsSuccess(Outcome::AlreadyFull) && IsSuccess(Outcome::ToppedOff));
    CHECK(!IsSuccess(Outcome::HealStopped));
}

static void TradeEnd()
{
    // Accepted: the requester's own bag counts grew by the offered stacks.
    std::vector<TradedLine> delivered = { { 8079, 0, 20, 20 }, { 8078, 3, 23, 20 } };
    CHECK(ClassifyTradeEnd(delivered, false) == Outcome::Delivered);

    // Declined or canceled: nothing arrived.
    std::vector<TradedLine> canceled = { { 8079, 5, 5, 20 } };
    CHECK(ClassifyTradeEnd(canceled, false) == Outcome::TradeCanceled);
    CHECK(ClassifyTradeEnd(canceled, true) == Outcome::TradeTimedOut);

    // Partial arrival is not a delivery.
    std::vector<TradedLine> partial = { { 8079, 0, 20, 20 }, { 8078, 0, 0, 20 } };
    CHECK(ClassifyTradeEnd(partial, false) == Outcome::TradeCanceled);

    // Nothing offered never counts as delivered.
    std::vector<TradedLine> empty;
    CHECK(ClassifyTradeEnd(empty, false) == Outcome::TradeCanceled);
    std::vector<TradedLine> unoffered = { { 8079, 0, 0, 0 } };
    CHECK(ClassifyTradeEnd(unoffered, false) == Outcome::TradeCanceled);

    CHECK(std::strcmp(OutcomeReply(Outcome::TradeOpened, Supplies::Water), "Opening a trade with water.") == 0);
    CHECK(std::strcmp(OutcomeReply(Outcome::TradeOpened, Supplies::Food), "Opening a trade with food.") == 0);
    CHECK(std::strcmp(OutcomeReply(Outcome::TradeOpened, Supplies::Both),
        "Opening a trade with food and water.") == 0);
    CHECK(OutcomeReply(Outcome::TradeCanceled, Supplies::Water) != nullptr);
    // Inventory failure is reported before any window opens.
    CHECK(std::strcmp(OutcomeId(Outcome::RequesterBagsFull), "requester_bags_full") == 0);
    CHECK(OutcomeReply(Outcome::RequesterBagsFull, Supplies::Both) != nullptr);
    CHECK(!IsSuccess(Outcome::RequesterBagsFull));
    CHECK(IsSuccess(Outcome::Delivered) && !IsSuccess(Outcome::TradeCanceled));
}

static void BotSideAccept()
{
    AcceptState s;
    s.requesterAccepted = true;
    s.offerExact = true;
    s.requesterSideEmpty = true;
    s.msSinceRequesterAccepted = 2000;
    CHECK(ShouldAcceptForBot(s));
    // Never before the requester accepts, never twice, never inside the grace window.
    AcceptState t = s;
    t.requesterAccepted = false;
    CHECK(!ShouldAcceptForBot(t));
    t = s;
    t.botAccepted = true;
    CHECK(!ShouldAcceptForBot(t));
    t = s;
    t.msSinceRequesterAccepted = 500;
    CHECK(!ShouldAcceptForBot(t));
    // Only a pure gift of exactly the offered stacks.
    t = s;
    t.offerExact = false;
    CHECK(!ShouldAcceptForBot(t));
    t = s;
    t.requesterSideEmpty = false;
    CHECK(!ShouldAcceptForBot(t));
}

static void StonesAndPortals()
{
    CHECK(ParseIntent("provide_healthstone") == Intent::ProvideHealthstone);
    CHECK(ParseIntent("open_portal") == Intent::OpenPortal);
    CHECK(IsWellFormed(Intent::OpenPortal, Supplies::None));
    CHECK(!IsWellFormed(Intent::ProvideHealthstone, Supplies::Water));
    CHECK(CanServe(Intent::ProvideHealthstone, CLASS_ID_WARLOCK, false));
    CHECK(!CanServe(Intent::ProvideHealthstone, CLASS_ID_MAGE, false));
    CHECK(CanServe(Intent::OpenPortal, CLASS_ID_MAGE, false));
    CHECK(!CanServe(Intent::OpenPortal, CLASS_ID_WARLOCK, false));

    CHECK(IsHealthstoneEntry(36892) && IsHealthstoneEntry(5512));
    CHECK(!IsHealthstoneEntry(6948) && !IsHealthstoneEntry(42462)); // hearthstone, glyph

    CHECK(ParseDestination("stormwind") == Destination::Stormwind);
    CHECK(ParseDestination("thunder_bluff") == Destination::ThunderBluff);
    CHECK(ParseDestination("") == Destination::None);
    CHECK(ParseDestination("narnia") == Destination::None);
    // Faction-correct spells; none across factions; shared Dalaran.
    CHECK(PortalSpellFor(Destination::Stormwind, true) == 10059);
    CHECK(PortalSpellFor(Destination::Stormwind, false) == 0);
    CHECK(PortalSpellFor(Destination::Orgrimmar, false) == 11417);
    CHECK(PortalSpellFor(Destination::Orgrimmar, true) == 0);
    CHECK(PortalSpellFor(Destination::Shattrath, true) == 33691 && PortalSpellFor(Destination::Shattrath, false) == 35717);
    CHECK(PortalSpellFor(Destination::Dalaran, true) == 53142 && PortalSpellFor(Destination::Dalaran, false) == 53142);
    CHECK(PortalSpellFor(Destination::None, true) == 0);

    CHECK(IsSuccess(Outcome::PortalOpened) && !IsSuccess(Outcome::PortalNoRunes));
    CHECK(OutcomeReply(Outcome::PortalWhere, Supplies::None) != nullptr);
    CHECK(OutcomeReply(Outcome::RequesterHasOne, Supplies::None) != nullptr);
    CHECK(std::strcmp(OutcomeReply(Outcome::TradeOpened, Supplies::None), "Opening a trade with a healthstone.") == 0);
}

static void Buffs()
{
    CHECK(ParseIntent("buff_requester") == Intent::BuffRequester);
    CHECK(ParseBuff("fortitude") == Buff::Fortitude && ParseBuff("any") == Buff::ClassDefault);
    CHECK(ParseBuff("blessing_of_kings") == Buff::None);
    CHECK(BuffClass(Buff::Fortitude) == CLASS_ID_PRIEST && BuffClass(Buff::ArcaneIntellect) == CLASS_ID_MAGE);
    CHECK(BuffClass(Buff::MarkOfTheWild) == CLASS_ID_DRUID && BuffClass(Buff::Thorns) == CLASS_ID_DRUID);
    CHECK(DefaultBuffFor(CLASS_ID_PRIEST) == Buff::Fortitude && DefaultBuffFor(CLASS_ID_DRUID) == Buff::MarkOfTheWild);
    CHECK(DefaultBuffFor(CLASS_ID_PALADIN) == Buff::None); // no blessings
    CHECK(std::strcmp(BuffSpellName(Buff::ArcaneIntellect), "arcane intellect") == 0);
    // Group versions count as already buffed.
    bool prayer = false;
    for (char const* const* n = BuffAuraNames(Buff::Fortitude); *n; ++n)
        prayer |= std::strcmp(*n, "prayer of fortitude") == 0;
    CHECK(prayer);
    CHECK(CanServe(Intent::BuffRequester, CLASS_ID_DRUID, false));
    CHECK(!CanServe(Intent::BuffRequester, CLASS_ID_PALADIN, true));
    CHECK(IsSuccess(Outcome::AlreadyBuffed) && IsSuccess(Outcome::Buffed) && !IsSuccess(Outcome::BuffFailed));
}

static void DuplicateDelivery()
{
    Registry r;
    CHECK(r.Admit(1, 21, 11, Intent::HealRequester) == Admission::Start);
    // Same row fetched by an overlapping poll.
    CHECK(r.Admit(1, 21, 11, Intent::HealRequester) == Admission::AlreadySeen);
    // A second row for the same request while the first runs: no second cast.
    CHECK(r.Admit(2, 21, 11, Intent::HealRequester) == Admission::DuplicateActive);
    // Someone else asks the same bot: busy, not queued behind.
    CHECK(r.Admit(3, 21, 12, Intent::HealRequester) == Admission::BotBusy);
    CHECK(r.Admit(4, 21, 11, Intent::ProvideSupplies) == Admission::BotBusy);
    // Other bots are independent.
    CHECK(r.Admit(5, 22, 11, Intent::ProvideSupplies) == Admission::Start);
    CHECK(r.ActiveCount() == 2);

    // Release only by the owning action id.
    r.Release(21, 2);
    CHECK(r.IsActive(21));
    r.Release(21, 1);
    CHECK(!r.IsActive(21));
    CHECK(r.Admit(6, 21, 11, Intent::HealRequester) == Admission::Start);
    // Released ids stay seen: a stale re-fetch never restarts finished work.
    CHECK(r.Admit(1, 21, 11, Intent::HealRequester) == Admission::AlreadySeen);

    // Silent outcomes have no reply.
    CHECK(OutcomeReply(Outcome::Duplicate, Supplies::None) == nullptr);
    CHECK(OutcomeReply(Outcome::RequesterGone, Supplies::None) == nullptr);
    CHECK(std::strcmp(OutcomeId(Outcome::Duplicate), "duplicate") == 0);
}

int main()
{
    RowParsing();
    UnsupportedBot();
    HealLoop();
    TradeEnd();
    BotSideAccept();
    StonesAndPortals();
    Buffs();
    DuplicateDelivery();
    if (failures)
    {
        std::printf("%d check(s) failed\n", failures);
        return 1;
    }
    std::printf("all checks passed\n");
    return 0;
}
