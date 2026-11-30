#ifndef MOD_LLM_CHATTER_SAY_TURN_POLICY_H
#define MOD_LLM_CHATTER_SAY_TURN_POLICY_H

// /say turn routing: one responder per player question (pass 4).
//
// A player question in local /say gets one reply opportunity across the
// Playerbot and city-NPC paths:
//   - a question naming an eligible bot or NPC goes to that speaker alone
//     (no extra reactors, no multi-speaker conversation);
//   - a question that clearly names a Playerbot that cannot answer here
//     (in the player's party, out of range, or otherwise ineligible) gets no
//     /say event at all, so nearby NPCs leave it alone;
//   - an unaddressed question gets at most one speaker (no conversation).
// While a question turn is open, ambient proximity chatter anchored on the
// asker is held, both at scan time and at delivery, for the turn's lifetime.
// Lines that are not questions (greetings, casual talk) keep the existing
// reactor and conversation rules. Header-only so tools/tests/cpp can run it.

#include "LLMChatterDeliveryPolicy.h"

#include <cstddef>
#include <cstdint>
#include <string_view>

namespace LLMChatterSayTurnPolicy
{
enum class SayTarget : uint8_t
{
    None,            // no name and no selected target resolved
    EligibleBot,     // a named or selected Playerbot that may answer in /say
    EligibleNPC,     // a named or selected NPC
    UnavailableBot,  // a named Playerbot that may not answer in /say
};

enum class SayTurnRoute : uint8_t
{
    Existing,        // not a question: unchanged reactor and conversation rules
    SingleSpeaker,   // question: exactly one speaker, no conversation
    Suppress,        // question to an unavailable bot: no /say event
};

struct SayTurnPlan
{
    SayTurnRoute route = SayTurnRoute::Existing;
    bool holdAmbient = false;  // hold ambient chatter anchored on the asker
};

inline SayTurnPlan PlanSayTurn(bool question, SayTarget target)
{
    SayTurnPlan plan;
    if (!question)
        return plan;
    plan.holdAmbient = true;
    plan.route = target == SayTarget::UnavailableBot ? SayTurnRoute::Suppress : SayTurnRoute::SingleSpeaker;
    return plan;
}

// The first word of a line, lower-cased ASCII letters only, when it reads as
// a vocative ("xiang how high...", "xiang, how high...", "@xiang ...").
// Empty when the first token holds anything but letters (and a trailing
// comma or colon) or is shorter than 3 letters. Used to look up a named
// Playerbot that is not among the nearby candidates.
inline std::string_view LeadingNameToken(std::string_view text, char* buffer, size_t capacity)
{
    size_t i = 0;
    while (i < text.size() && (text[i] == ' ' || text[i] == '@'))
        ++i;
    size_t n = 0;
    for (; i < text.size(); ++i)
    {
        char c = text[i];
        if (c >= 'A' && c <= 'Z')
            c = char(c - 'A' + 'a');
        if (c >= 'a' && c <= 'z')
        {
            if (n + 1 >= capacity)
                return {};
            buffer[n++] = c;
            continue;
        }
        if (c == ' ' || c == ',' || c == ':')
            break;
        return {};
    }
    if (n < 3)
        return {};
    std::string_view const token(buffer, n);
    // Question and greeting openers are never read as a name.
    static constexpr std::string_view openers[] = {
        "how", "what", "whats", "where", "wheres", "who", "whos", "when", "why", "which", "hows", "does",
        "did", "are", "can", "could", "would", "should", "will", "any", "anyone", "anybody", "someone",
        "is", "isnt", "was", "has", "have", "hey", "hello", "hiya", "yo", "sup", "lol", "okay", "yes",
        "yeah", "nope", "thanks", "thx", "the", "you", "your", "this", "that", "there", "whatever"};
    for (std::string_view opener : openers)
        if (token == opener)
            return {};
    return token;
}

// A yes/no question typed without '?': an auxiliary lead and a subject
// ("can you summon me", "is it far", "anyone know where"). "will do",
// "do it now" and "is good" are not questions.
inline bool IsPolarLead(std::string_view message)
{
    std::string_view words[2];
    size_t count = 0;
    size_t i = 0;
    while (count < 2 && i < message.size())
    {
        while (i < message.size() && !LLMChatterDeliveryPolicy::PartyIsWordChar(message[i]))
            ++i;
        size_t const begin = i;
        while (i < message.size() && LLMChatterDeliveryPolicy::PartyIsWordChar(message[i]))
            ++i;
        if (i > begin)
            words[count++] = message.substr(begin, i - begin);
    }
    if (!count)
        return false;
    auto is = [](std::string_view word, std::string_view expected)
    {
        if (word.size() != expected.size())
            return false;
        for (size_t k = 0; k < word.size(); ++k)
        {
            char c = word[k];
            if (c >= 'A' && c <= 'Z')
                c = char(c - 'A' + 'a');
            if (c != expected[k])
                return false;
        }
        return true;
    };
    static constexpr std::string_view askers[] = {"anyone", "anybody", "someone"};
    for (std::string_view asker : askers)
        if (is(words[0], asker))
            return true;
    if (count < 2)
        return false;
    static constexpr std::string_view aux[] = {
        "can", "could", "would", "will", "should", "do", "does", "did", "is", "are", "was", "were", "have", "has"};
    static constexpr std::string_view subjects[] = {"you", "u", "ya", "anyone", "anybody", "someone", "we", "they"};
    static constexpr std::string_view things[] = {"it", "there", "this", "that"};
    static constexpr std::string_view beings[] = {"is", "are", "was", "were", "will"};
    bool lead = false;
    for (std::string_view word : aux)
        lead = lead || is(words[0], word);
    if (!lead)
        return false;
    for (std::string_view word : subjects)
        if (is(words[1], word))
            return true;
    bool being = false;
    for (std::string_view word : beings)
        being = being || is(words[0], word);
    if (being)
        for (std::string_view word : things)
            if (is(words[1], word))
                return true;
    return false;
}

// A question for routing: '?' or a wh-word lead (ShapePartyLine), a polar
// lead (IsPolarLead), also after a leading name ("xiang how high for dm").
inline bool IsSayQuestion(std::string_view message)
{
    if (LLMChatterDeliveryPolicy::ShapePartyLine(message).question || IsPolarLead(message))
        return true;
    char buffer[32];
    if (LeadingNameToken(message, buffer, sizeof(buffer)).empty())
        return false;
    size_t const start = message.find_first_not_of(" @");
    size_t const cut = start == std::string_view::npos ? start : message.find_first_of(" ,:", start);
    if (cut == std::string_view::npos)
        return false;
    std::string_view const rest = message.substr(cut + 1);
    return LLMChatterDeliveryPolicy::ShapePartyLine(rest).question || IsPolarLead(rest);
}
}

#endif
