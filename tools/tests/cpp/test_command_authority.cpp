// Executes LLMChatterCommandPolicy::CommandKeepsChatterOut against cases on stdin.
// Each line: <authority><TAB><0|1 keeps_out><TAB><0|1 command word><TAB><text>.
// The command-word column is the Python filter's verdict (the C++ word filter
// lives in LLMChatterGroup.cpp and needs the server); the policy only runs on
// lines that are command words, as at the call site.
#include "LLMChatterCommandPolicy.h"

#include <algorithm>
#include <cctype>
#include <iostream>
#include <string>

int main()
{
    std::string line;
    int failures = 0;
    int count = 0;
    while (std::getline(std::cin, line))
    {
        if (!line.empty() && line.back() == '\r')
            line.pop_back();
        if (line.size() < 7 || line[1] != '\t' || line[3] != '\t' || line[5] != '\t')
            continue;
        int const authority = line[0] - '0';
        bool const expected = line[2] == '1';
        bool const commandWord = line[4] == '1';
        std::string lower = line.substr(6);
        std::transform(lower.begin(), lower.end(), lower.begin(),
                       [](unsigned char c) { return static_cast<char>(std::tolower(c)); });
        ++count;
        bool const got = commandWord && LLMChatterCommandPolicy::CommandKeepsChatterOut(authority, lower);
        if (got != expected)
        {
            std::cout << "mismatch: " << authority << " " << lower << "\n";
            ++failures;
        }
    }
    if (failures || !count)
    {
        std::cout << failures << " failures in " << count << " cases\n";
        return 1;
    }
    std::cout << "all " << count << " authority cases passed\n";
    return 0;
}
