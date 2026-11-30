// Executes LLMChatterSayTurnPolicy against cases on stdin, then checks the plan table.
// Each line: <0|1 question><TAB><lead token or empty><TAB><text>.
#include "LLMChatterSayTurnPolicy.h"

#include <iostream>
#include <string>

using namespace LLMChatterSayTurnPolicy;

int main()
{
    std::string line;
    int failures = 0;
    int count = 0;
    while (std::getline(std::cin, line))
    {
        if (!line.empty() && line.back() == '\r')
            line.pop_back();
        size_t const tab1 = line.find('\t');
        size_t const tab2 = tab1 == std::string::npos ? tab1 : line.find('\t', tab1 + 1);
        if (tab1 != 1 || tab2 == std::string::npos)
            continue;
        bool const question = line[0] == '1';
        std::string const lead = line.substr(tab1 + 1, tab2 - tab1 - 1);
        std::string const text = line.substr(tab2 + 1);
        ++count;
        char buffer[32];
        std::string const gotLead(LeadingNameToken(text, buffer, sizeof(buffer)));
        bool const gotQuestion = IsSayQuestion(text);
        if (gotQuestion != question || gotLead != lead)
        {
            std::cout << "mismatch: " << text << " question=" << gotQuestion << " lead=" << gotLead << "\n";
            ++failures;
        }
    }
    struct PlanCase
    {
        bool question;
        SayTarget target;
        SayTurnRoute route;
        bool hold;
    };
    PlanCase const plans[] = {
        {true, SayTarget::EligibleBot, SayTurnRoute::SingleSpeaker, true},
        {true, SayTarget::EligibleNPC, SayTurnRoute::SingleSpeaker, true},
        {true, SayTarget::None, SayTurnRoute::SingleSpeaker, true},
        {true, SayTarget::UnavailableBot, SayTurnRoute::Suppress, true},
        {false, SayTarget::EligibleBot, SayTurnRoute::Existing, false},
        {false, SayTarget::EligibleNPC, SayTurnRoute::Existing, false},
        {false, SayTarget::None, SayTurnRoute::Existing, false},
        {false, SayTarget::UnavailableBot, SayTurnRoute::Existing, false},
    };
    for (PlanCase const& plan : plans)
    {
        ++count;
        SayTurnPlan const got = PlanSayTurn(plan.question, plan.target);
        if (got.route != plan.route || got.holdAmbient != plan.hold)
        {
            std::cout << "plan mismatch: question=" << plan.question << " target=" << int(plan.target) << "\n";
            ++failures;
        }
    }
    if (failures || !count)
    {
        std::cout << failures << " failures in " << count << " cases\n";
        return 1;
    }
    std::cout << "all " << count << " say turn cases passed\n";
    return 0;
}
