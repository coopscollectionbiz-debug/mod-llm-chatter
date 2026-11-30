/*
 * mod-llm-chatter - delivery deadlines and indexed conversation dependencies.
 * Shared by world-thread delivery and the standalone offline fixtures.
 */
#ifndef MOD_LLM_CHATTER_DELIVERY_POLICY_H
#define MOD_LLM_CHATTER_DELIVERY_POLICY_H

#include <cstdint>
#include <cstddef>
#include <string>
#include <string_view>
#include <vector>

namespace LLMChatterDeliveryPolicy
{
enum class ReactiveRoute
{
    Legacy,
    Party,
    General,
    Whisper,
    DropRelay,
    DropUnscoped
};

inline ReactiveRoute ClassifyReactiveRoute(std::string_view event, std::string_view reason,
    std::string_view channel, bool hasScope)
{
    if (event == "bot_group_general_reaction" || reason == "bot_group_general_reaction")
        return ReactiveRoute::DropRelay;
    bool const party = event == "bot_group_player_msg" || reason == "bot_group_player_msg";
    bool const general = event == "player_general_msg" || reason == "player_general_msg";
    bool const whisper = event == "bot_player_whisper" || reason == "bot_player_whisper";
    // A whisper row must never fall into the legacy General catch-all.
    if (!party && !general && !whisper)
        return channel == "whisper" ? ReactiveRoute::DropUnscoped : ReactiveRoute::Legacy;
    if (!hasScope || int(party) + int(general) + int(whisper) != 1)
        return ReactiveRoute::DropUnscoped;
    if (party)
        return channel == "party" ? ReactiveRoute::Party : ReactiveRoute::DropUnscoped;
    if (general)
        return channel == "general" ? ReactiveRoute::General : ReactiveRoute::DropUnscoped;
    return channel == "whisper" ? ReactiveRoute::Whisper : ReactiveRoute::DropUnscoped;
}

inline bool MatchesReactiveAudience(std::string_view captured, std::string_view source, std::string_view speaker)
{
    return !captured.empty() && captured == source && captured == speaker;
}

// A reactive turn ("<process epoch>:<sequence>") is superseded when a human
// spoke in the same audience after the turn was created: the moment passed or
// someone already answered, so the queued bot reply would be redundant.
// Turns from another worldserver process are never treated as superseded.
inline bool TurnSupersededBy(std::string_view turn, std::string_view epoch, uint64_t latestHumanSeq)
{
    size_t const colon = turn.rfind(':');
    if (colon == std::string_view::npos || colon == 0 || colon + 1 >= turn.size() || turn.substr(0, colon) != epoch)
        return false;
    uint64_t seq = 0;
    for (char c : turn.substr(colon + 1))
    {
        if (c < '0' || c > '9' || seq > (UINT64_MAX - 9) / 10)
            return false;
        seq = seq * 10 + uint64_t(c - '0');
    }
    return latestHumanSeq > seq;
}

// -- Party: does a newer human line resolve the pending question? ------------
// Content-blind supersession dropped every useful Party reply when a human
// made an unrelated aside (staging: 11/11). A Party reply to a QUESTION is now
// dropped only on a conservative sign that the newer line answers it:
//   - another human answers a yes/no question with a yes/no lead
//     ("yeah he's full, go"), or
//   - another human's statement repeats two or more of the question's topic
//     words (one when the question has a single topic word), or
//   - the asker withdraws it ("nvm", "found it", "got it").
// Anything else (an aside, "hmm", "lol", "idk", a counter-question) leaves the
// reply in place. Non-question turns keep content-blind supersession.
// Only 32-bit word hashes and flags are kept, never the line itself.
struct PartyLineShape
{
    bool question = false;     // '?' anywhere, or starts with a wh-word
    bool polar = false;        // a question with no wh-word (yes/no)
    bool answerLead = false;   // first word is a yes/no answer
    bool withdrawal = false;   // "nvm", "never mind", "found it", "got it", ...
    std::vector<uint32_t> topic;  // hashes of content words (3+ letters, not stopwords)
};

inline uint32_t PartyWordHash(std::string_view word)
{
    uint32_t h = 2166136261u;
    for (char c : word)
    {
        h ^= uint8_t(c);
        h *= 16777619u;
    }
    return h;
}

inline bool PartyIsWordChar(char c)
{
    unsigned char const u = static_cast<unsigned char>(c);
    return (u >= 'a' && u <= 'z') || (u >= 'A' && u <= 'Z') || u == '\'' || u >= 0x80;
}

template <size_t N>
inline bool PartyIn(std::string_view word, std::string_view const (&set)[N])
{
    for (std::string_view candidate : set)
        if (word == candidate)
            return true;
    return false;
}

inline PartyLineShape ShapePartyLine(std::string_view text)
{
    static constexpr std::string_view wh[] = {
        "what", "where", "who", "whom", "whose", "which", "when", "why", "how", "wheres", "whats", "hows"};
    static constexpr std::string_view answers[] = {
        "yes", "yeah", "yep", "yup", "yea", "ya", "yah", "ye", "no", "nope", "nah", "naw", "sure", "ofc",
        "correct", "affirmative", "negative"};
    static constexpr std::string_view stop[] = {
        "the", "and", "you", "your", "are", "for", "can", "any", "anyone", "does", "did", "was", "were",
        "will", "would", "should", "could", "have", "has", "had", "that", "this", "with", "what", "where",
        "who", "whom", "whose", "which", "when", "why", "how", "wheres", "whats", "hows", "all", "not",
        "but", "get", "got", "just", "now", "too", "out", "off", "its", "it's", "i'm", "im", "yeah", "yes",
        "nah", "nope", "yep", "yup", "sure", "lol", "lmao", "omg", "idk", "hmm", "hmmm", "brb", "tbh",
        "there", "here", "then", "them", "they", "him", "her", "his", "she", "our", "we're", "you're",
        "don't", "dont", "isn't", "go", "one", "some", "also", "really", "still", "about", "from", "into",
        "like", "know", "need", "want", "going", "gonna", "let", "lets", "let's", "ok", "okay", "good"};
    PartyLineShape shape;
    std::vector<std::string> words;
    std::string word;
    for (size_t i = 0; i <= text.size(); ++i)
    {
        char const c = i < text.size() ? text[i] : ' ';
        if (c == '?')
            shape.question = true;
        if (PartyIsWordChar(c))
        {
            word += (c >= 'A' && c <= 'Z') ? char(c - 'A' + 'a') : c;
            continue;
        }
        while (!word.empty() && word.front() == '\'')
            word.erase(word.begin());
        while (!word.empty() && word.back() == '\'')
            word.pop_back();
        if (!word.empty() && words.size() < 64)
            words.push_back(word);
        word.clear();
    }
    bool hasWh = false;
    for (std::string const& w : words)
        if (PartyIn(w, wh))
            hasWh = true;
    if (!words.empty() && PartyIn(words.front(), wh))
        shape.question = true;
    shape.polar = shape.question && !hasWh;
    shape.answerLead = !words.empty() && PartyIn(words.front(), answers);
    // "no idea", "no clue", "not sure", "nope no idea": an uncertainty lead is
    // not an answer (overnight audit held-out case h13).
    if (shape.answerLead)
    {
        static constexpr std::string_view unsure[] = {"idea", "clue", "idk", "dunno", "clueless"};
        for (size_t i = 1; i < words.size() && i <= 3; ++i)
            if (PartyIn(words[i], unsure) ||
                (words[i] == "not" && i + 1 < words.size() && i + 1 <= 3 && words[i + 1] == "sure"))
                shape.answerLead = false;
    }
    for (size_t i = 0; i < words.size(); ++i)
    {
        std::string_view const w = words[i];
        std::string_view const next = i + 1 < words.size() ? std::string_view(words[i + 1]) : std::string_view();
        if (w == "nvm" || w == "nevermind" || w == "nm" || (w == "never" && next == "mind") ||
            ((w == "found" || w == "got" || w == "figured") && next == "it") ||
            (w == "forget" && next == "it") || (w == "all" && next == "good"))
            shape.withdrawal = true;
        if (w.size() >= 3 && !PartyIn(w, stop))
        {
            uint32_t const h = PartyWordHash(w);
            bool seen = false;
            for (uint32_t t : shape.topic)
                seen = seen || t == h;
            if (!seen && shape.topic.size() < 16)
                shape.topic.push_back(h);
        }
    }
    return shape;
}

// True when `later` (spoken after the pending turn) resolves `pending`.
inline bool PartyLineResolves(PartyLineShape const& pending, uint32_t askerGuid,
    PartyLineShape const& later, uint32_t laterSpeakerGuid)
{
    if (laterSpeakerGuid == askerGuid)
        return later.withdrawal;
    if (pending.polar && later.answerLead)
        return true;
    if (later.question)
        return false;
    size_t shared = 0;
    for (uint32_t a : pending.topic)
        for (uint32_t b : later.topic)
            shared += a == b ? 1 : 0;
    return shared >= (pending.topic.size() == 1 ? 1u : 2u);
}

// Parsed sequence of a turn from this process ("<epoch>:<seq>"), or 0.
inline uint64_t TurnSequence(std::string_view turn, std::string_view epoch)
{
    size_t const colon = turn.rfind(':');
    if (colon == std::string_view::npos || colon == 0 || colon + 1 >= turn.size() || turn.substr(0, colon) != epoch)
        return 0;
    uint64_t seq = 0;
    for (char c : turn.substr(colon + 1))
    {
        if (c < '0' || c > '9' || seq > (UINT64_MAX - 9) / 10)
            return 0;
        seq = seq * 10 + uint64_t(c - '0');
    }
    return seq;
}

enum class DispatchDecision
{
    Send,
    Expire,
    Stop
};

// The database returns a signed lifetime at statement start, not an absolute
// timestamp. Charge ALL monotonic time since submission against it, including
// time waiting for a DB worker, executing SQL and waiting for the world tick.
// This is conservative under DB backlog and independent of wall-clock skew.
// The boundary itself remains valid, matching the existing strict '<' sweep.
inline DispatchDecision CheckDispatch(
    int64_t remainingUs, int64_t elapsedUs, bool running)
{
    if (!running)
        return DispatchDecision::Stop;
    if (remainingUs < 0 || elapsedUs < 0 || elapsedUs > remainingUs)
        return DispatchDecision::Expire;
    return DispatchDecision::Send;
}

inline std::string BuildFetchSql(bool priorityOrder, uint32_t limit, uint32_t expirySeconds = 60)
{
    std::string const expiry = std::to_string(expirySeconds);
    return
        "SELECT m.id, m.bot_guid, m.bot_name, m.message, "
        "m.channel, m.emote, m.npc_spawn_id, m.player_guid, "
        "m.sequence, m.event_id, e.zone_id, m.group_id, m.delivery_policy, "
        "m.delivery_reason, m.owner_subsystem, m.addressee_player_guid, "
        "m.addressee_bot_guid, m.addressee_npc_spawn_id, "
        "e.map_id, e.extra_data, e.event_type, e.subject_guid, "
        "m.queue_id, e.target_entry, e.target_guid, "
        "(SELECT pv.bot_guid FROM llm_chatter_messages pv "
        "WHERE m.event_id IS NOT NULL AND m.sequence > 0 "
        "AND pv.event_id = m.event_id AND pv.sequence = m.sequence - 1 LIMIT 1) AS prev_bot_guid, "
        "(SELECT pv.npc_spawn_id FROM llm_chatter_messages pv "
        "WHERE m.event_id IS NOT NULL AND m.sequence > 0 "
        "AND pv.event_id = m.event_id AND pv.sequence = m.sequence - 1 LIMIT 1) AS prev_npc_spawn_id, "
        "(m.event_id IS NOT NULL AND EXISTS (SELECT 1 FROM llm_chatter_messages lt "
        "WHERE lt.event_id = m.event_id AND lt.sequence > m.sequence "
        "AND lt.delivered = 0)) AS has_later_line, "
        "TIMESTAMPDIFF(MICROSECOND, NOW(6), CASE "
        // Whispers too: they carry the same expires_at (Whisper.ExpirySeconds);
        // with deliver_at + 60 s a reply could arrive after its 20 s window.
        "WHEN e.event_type IN ('player_general_msg','bot_group_player_msg','bot_player_whisper') "
        "THEN DATE_SUB(e.expires_at, INTERVAL 1 MICROSECOND) "
        "ELSE DATE_ADD(m.deliver_at, INTERVAL " + expiry + " SECOND) END) AS remaining_us, "
        "JSON_UNQUOTE(JSON_EXTRACT(IF(JSON_VALID(e.extra_data),e.extra_data,'{}'),"
        "'$.reactive_audience')) AS reactive_audience, "
        "JSON_UNQUOTE(JSON_EXTRACT(IF(JSON_VALID(e.extra_data),e.extra_data,'{}'),"
        "'$.reactive_turn')) AS reactive_turn, "
        // Volatile claims a reply relied on, revalidated before send.
        "m.claim_json "
        "FROM llm_chatter_messages m LEFT JOIN llm_chatter_events e ON m.event_id = e.id "
        "WHERE m.delivered = 0 AND m.deliver_at <= NOW(6) "
        "AND m.deliver_at >= DATE_SUB(NOW(6), INTERVAL " + expiry + " SECOND) "
        // idx_event restricts this check to the current conversation. All lower
        // pending sequences block, even if rescheduled or awaiting the sweep.
        // Terminal predecessors release ordinary conversations; directed drops
        // retain the existing cancellation cascade in FinalizeDroppedMessage.
        "AND (m.event_id IS NULL OR NOT EXISTS ("
        "SELECT 1 FROM llm_chatter_messages p WHERE p.event_id = m.event_id "
        "AND p.sequence < m.sequence AND (p.delivered = 0 "
        // Keep the additional actual-delivery spacing for local conversations.
        "OR (m.channel IN ('say', 'msay') AND p.sequence = m.sequence - 1 "
        "AND (p.delivered_at IS NULL OR TIMESTAMPDIFF(MICROSECOND, p.delivered_at, NOW(6)) < "
        "TIMESTAMPDIFF(MICROSECOND, p.deliver_at, m.deliver_at)))))) "
        // Rows with an event id use that identity even if queue_id is also set.
        // idx_queue gives the same bounded check to legacy ambient scripts.
        "AND (m.event_id IS NOT NULL OR m.queue_id IS NULL OR NOT EXISTS ("
        "SELECT 1 FROM llm_chatter_messages qp WHERE qp.queue_id = m.queue_id "
        "AND qp.event_id IS NULL AND qp.sequence < m.sequence AND (qp.delivered = 0 "
        "OR (m.channel IN ('say', 'msay') AND qp.sequence = m.sequence - 1 "
        "AND (qp.delivered_at IS NULL OR TIMESTAMPDIFF(MICROSECOND, qp.delivered_at, NOW(6)) < "
        "TIMESTAMPDIFF(MICROSECOND, qp.deliver_at, m.deliver_at)))))) "
        "ORDER BY " + (priorityOrder ? "COALESCE(e.priority, 0) DESC, " : "") +
        "m.deliver_at ASC, m.id ASC LIMIT " + std::to_string(limit);
}
} // namespace LLMChatterDeliveryPolicy
#endif
