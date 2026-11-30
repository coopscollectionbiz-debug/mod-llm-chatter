// Reads "pending<TAB>later<TAB>same_speaker(0|1)" lines on stdin and prints
// 1 or 0 per line: does LLMChatterDeliveryPolicy::PartyLineResolves drop the
// pending reply? Built and run by tools/tests/test_party_resolution.py.
#include "LLMChatterDeliveryPolicy.h"

#include <iostream>
#include <string>

int main()
{
    using namespace LLMChatterDeliveryPolicy;
    std::string line;
    while (std::getline(std::cin, line))
    {
        if (!line.empty() && line.back() == '\r')
            line.pop_back();
        size_t const a = line.find('\t');
        size_t const b = a == std::string::npos ? a : line.find('\t', a + 1);
        if (b == std::string::npos)
        {
            std::cout << "E\n";
            continue;
        }
        PartyLineShape const pending = ShapePartyLine(line.substr(0, a));
        PartyLineShape const later = ShapePartyLine(line.substr(a + 1, b - a - 1));
        bool const same = line.substr(b + 1) == "1";
        std::cout << (PartyLineResolves(pending, 7, later, same ? 7 : 8) ? "1" : "0") << "\n";
    }
    return 0;
}
