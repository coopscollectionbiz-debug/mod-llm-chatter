/*
 * mod-llm-chatter - which party loot events may cause a chat reaction.
 * Header-only: shared by the loot hook and the standalone offline tests.
 */
#ifndef MOD_LLM_CHATTER_LOOT_POLICY_H
#define MOD_LLM_CHATTER_LOOT_POLICY_H

#include <cstdint>
#include <ctime>
#include <map>
#include <mutex>
#include <unordered_map>

namespace LLMChatterLootPolicy
{
struct Limits
{
    uint32_t cooldown = 60;      // seconds, uncommon and rare items
    uint32_t epicCooldown = 20;  // seconds, epic items
    uint32_t repeatWindow = 600; // seconds before the same item is news again
};

// Per-group spacing of loot reactions. A raid boss or a bag of gems can hand
// out dozens of epics in one minute; only the first is worth a line.
// Legendary and better skip the spacing, never the repeat window.
class LootReactionGate
{
public:
    bool TryAcquire(uint32_t groupId, uint32_t itemEntry, uint32_t quality, time_t now, Limits const& limits)
    {
        std::lock_guard<std::mutex> guard(_mutex);
        State& state = _groups[groupId];

        for (auto it = state.items.begin(); it != state.items.end();)
        {
            if (now - it->second >= static_cast<time_t>(limits.repeatWindow))
                it = state.items.erase(it);
            else
                ++it;
        }
        if (state.items.count(itemEntry))
            return false;

        uint32_t const spacing = quality < 4 ? limits.cooldown : quality == 4 ? limits.epicCooldown : 0;
        if (state.last && now - state.last < static_cast<time_t>(spacing))
            return false;

        state.last = now;
        if (limits.repeatWindow)
            state.items[itemEntry] = now;
        return true;
    }

    void Forget(uint32_t groupId)
    {
        std::lock_guard<std::mutex> guard(_mutex);
        _groups.erase(groupId);
    }

private:
    struct State
    {
        time_t last = 0;
        std::unordered_map<uint32_t, time_t> items;
    };

    std::mutex _mutex;
    std::map<uint32_t, State> _groups;
};
}

#endif
