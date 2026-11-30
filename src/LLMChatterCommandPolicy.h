/*
 * mod-llm-chatter - narrow Playerbots "who" command disambiguation.
 *
 * Playerbots' ExternalEventHelper::ParseChatCommand matches the longest
 * leading trigger name, so "who starts this quest?" reaches its "who"
 * trigger. The companion Playerbots change (Ai/Base/Actions/
 * WhoConversation.h) makes WhoAction decline such sentences. This mirror
 * lets Chatter treat exactly those sentences as conversation. Both
 * implementations are tested against tools/tests/data/who_routing_cases.json.
 *
 * Only a "who" parameter whose first word continues a sentence is
 * conversational. Bare "who", "who <skill>" and any item/quest link stay
 * commands. Header-only so it is unit tested standalone.
 */
#ifndef MOD_LLM_CHATTER_COMMAND_POLICY_H
#define MOD_LLM_CHATTER_COMMAND_POLICY_H

#include <array>
#include <cctype>
#include <string>
#include <string_view>

namespace LLMChatterCommandPolicy
{
inline bool IsConversationalWhoParam(std::string_view param)
{
    static constexpr std::array<std::string_view, 34> kSentenceWords = {
        "starts", "start", "drops", "drop", "dropped", "is", "are", "was", "were", "knows", "know",
        "has", "have", "had", "can", "could", "wants", "want", "needs", "need", "got", "gets",
        "did", "does", "do", "will", "would", "should", "else", "pulled", "pulls", "killed",
        "gives", "sells"};

    size_t const begin = param.find_first_not_of(" \t");
    if (begin == std::string_view::npos)
        return false;
    std::string lower(param.substr(begin));
    for (char& c : lower)
        c = static_cast<char>(std::tolower(static_cast<unsigned char>(c)));
    if (lower.find("|hitem:") != std::string::npos || lower.find("|hquest:") != std::string::npos)
        return false;
    size_t end = 0;
    while (end < lower.size() && std::isalpha(static_cast<unsigned char>(lower[end])))
        ++end;
    std::string_view const first(lower.data(), end);
    for (std::string_view word : kSentenceWords)
        if (first == word)
            return true;
    return false;
}

// `lowerMessage` is the trimmed, lower-cased chat line.
inline bool IsConversationalWhoQuestion(std::string_view lowerMessage)
{
    if (lowerMessage.size() < 5 || lowerMessage.substr(0, 4) != "who ")
        return false;
    return IsConversationalWhoParam(lowerMessage.substr(4));
}

// Sender authority over the bots that hear a Party line, from Playerbots'
// own PlayerbotSecurity::LevelFor (highest level across the group's bots):
//   2  ALLOW_ALL (the bot's master, or a GM): every command executes
//   1  INVITE (another player, non-random bot): only PlayerbotAI::IsAllowedCommand
//   0  TALK or less (another player, random bots in the group): nothing executes
enum CommandAuthority : int
{
    COMMAND_AUTHORITY_NONE = 0,
    COMMAND_AUTHORITY_ALLOWED_LIST = 1,
    COMMAND_AUTHORITY_ALL = 2
};

// PlayerbotAI::IsAllowedCommand: a prefix match against this list.
inline bool IsNonMasterCommand(std::string_view lowerMessage)
{
    static constexpr std::array<std::string_view, 8> kAllowed = {
        "who", "wts", "sendmail", "invite", "leave", "lfg", "pvp stats", "rpg status"};
    for (std::string_view command : kAllowed)
        if (lowerMessage.substr(0, command.size()) == command)
            return true;
    return false;
}

// A sentence, not a bare command: a question mark, or three or more words.
inline bool LooksLikeProse(std::string_view lowerMessage)
{
    if (lowerMessage.find('?') != std::string_view::npos)
        return true;
    int words = 0;
    bool inWord = false;
    for (char c : lowerMessage)
    {
        bool const space = c == ' ' || c == '\t';
        if (!space && !inWord)
            ++words;
        inWord = !space;
    }
    return words >= 3;
}

// Whether a line Chatter recognises as a Playerbots command should keep Chatter
// out. With full authority, always. Otherwise only when Playerbots would still
// run it (the allowed list) or when it is not prose ("follow" from a non-master
// gets no Chatter reply either); prose like "help me with this quest" from
// someone the bots ignore is conversation.
inline bool CommandKeepsChatterOut(int authority, std::string_view lowerMessage)
{
    if (authority >= COMMAND_AUTHORITY_ALL)
        return true;
    if (authority == COMMAND_AUTHORITY_ALLOWED_LIST && IsNonMasterCommand(lowerMessage))
        return true;
    return !LooksLikeProse(lowerMessage);
}
} // namespace LLMChatterCommandPolicy

#endif
