// Standalone tests for src/LLMChatterLootPolicy.h.
// Built and run by tools/tests/test_live_review_fixes_20261226.py.
#include "LLMChatterLootPolicy.h"

#include <cstdio>

using namespace LLMChatterLootPolicy;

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

int main()
{
    Limits const limits;
    time_t const t0 = 1000000;

    {
        // 2026-12-24 10:15: about fifty epic gems of ten kinds in one minute.
        LootReactionGate gate;
        int lines = 0;
        for (int i = 0; i < 50; ++i)
            lines += gate.TryAcquire(59, 100 + i % 10, 4, t0 + i, limits);
        CHECK(lines == 3);
    }
    {
        LootReactionGate gate;
        CHECK(gate.TryAcquire(1, 10, 4, t0, limits));
        CHECK(!gate.TryAcquire(1, 11, 4, t0 + 19, limits));
        CHECK(gate.TryAcquire(1, 11, 4, t0 + 20, limits));
        // Same item again: only after the repeat window.
        CHECK(!gate.TryAcquire(1, 10, 4, t0 + 599, limits));
        CHECK(gate.TryAcquire(1, 10, 4, t0 + 600, limits));
        // Another group is independent.
        CHECK(gate.TryAcquire(2, 10, 4, t0 + 600, limits));
        // Blue items keep the longer cooldown.
        CHECK(!gate.TryAcquire(2, 12, 3, t0 + 659, limits));
        CHECK(gate.TryAcquire(2, 12, 3, t0 + 660, limits));
        // A legendary is never held back by spacing, but is not repeated.
        CHECK(gate.TryAcquire(2, 13, 5, t0 + 661, limits));
        CHECK(!gate.TryAcquire(2, 13, 5, t0 + 662, limits));
        gate.Forget(2);
        CHECK(gate.TryAcquire(2, 13, 5, t0 + 663, limits));
    }
    {
        // Zero switches a limit off.
        Limits off;
        off.cooldown = off.epicCooldown = off.repeatWindow = 0;
        LootReactionGate gate;
        CHECK(gate.TryAcquire(1, 10, 4, t0, off));
        CHECK(gate.TryAcquire(1, 10, 4, t0, off));
    }

    if (!failures)
        std::printf("loot policy ok\n");
    return failures ? 1 : 0;
}
