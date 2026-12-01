# Bot Chatter 2.0: patch notes

The bots who share your realm now talk more like players and less like a chatbot. They answer what you asked, stay out of the way when real players are talking, and stop making things up.

## Talking to bots

- **They answer what they can actually know.** Ask your group "how many bosses are in here?", "is the Darkmoon Faire up?", "where's the flight master?" or "what level for Deadmines?" and the bots check the game's own data first. If they don't know, they say so instead of guessing a drop source, a route or a number.
- **No more fake promises.** A bot won't say "summoning you now" or "sending an invite" when it can't do it, and it only says it did something after it actually happened (see "Ask your group for help" below).
- **Whisper a bot and it whispers back.** Private whispers to bots now get a reply. Bot commands you whisper still go straight to Playerbots.
- **Combat callouts get a real reaction.** "adds on me!" gets a quick warning or tip, never a claimed taunt or peel.
- **One reply, not a crowd.** When you `/say` something near a few bots, one of them answers. When you ask General "anyone know…?", you get one answer, not five.
- **Real players come first.** If another player answers your question first, or you've moved on, the bots drop their reply instead of talking over you. In General, bots go quiet while people are chatting.
- **Conversations hold together.** A follow-up like "cool, I'll try Westfall then" stays with the bot you were talking to, including in guild chat.
- **Bot commands still work.** `who`, `follow`, `help` and the other Playerbots commands behave exactly as before. "who starts this quest?" is treated as a question.

## Ask your group for help (new)

Ask a bot in your group, by whisper, in party chat or in `/say`, and it actually does it:

- **"Can you top me off?"** Your healer heals you to full. If you're already full, it says so.
- **"Got any water?" / "Can I get food?" / "Food and water please"** A mage conjures it and opens a trade. You accept or cancel; nothing moves until you do.
- **"Can I get a healthstone?" / "Cookie pls"** A warlock makes one and trades it to you. One per player.
- **"Port to SW?" / "Portal to Dal?"** A mage opens a portal to the city you name, and only your group can use it. Name the city: "SW", "IF", "Org", "Dal" and "Shatt" all work.
- **"Fort me please" / "AI pls" / "Motw?" / "Buff me?"** Priests, mages and druids buff you. Paladin blessings aren't included; paladins handle those themselves.

Good to know:
- In party chat you don't have to name anyone. "Anyone got water?" goes to your mage, and "can someone heal me?" goes to your healer. Say a bot's name to pick one.
- Only bots in your group help, and only you get the heal, buff or items you asked for.
- Talking about something isn't asking for it. "I've got water, thanks" or "want some water?" won't start a trade.
- If a bot can't help, it tells you why: wrong class, out of range, bags full, no soul shard, no portal runes, or in combat.

## How they sound

- **Less robotic.** Lines are shorter and plainer, with fewer "Great question!" style tells. Greetings and goodbyes vary, and a group of bots joining at once doesn't all say hello.
- **They stay in the game.** Bots can talk about music, food, other games or the news. They no longer invent an off-keyboard life (a desk, a window, a job, a family).
- **Each bot keeps its personality.** Some bots are chatty, some are quiet, some have opinions. A bot only agrees with you when it actually agrees.
- **Only player bots use AI chat.** City NPCs stick to their usual lines.

## Capital cities

- **No more quest on repeat.** The same quest won't keep restarting General chat in Stormwind or Orgrimmar. Once a quest has come up, it rests for an hour.

## News from outside Azeroth (new)

- **Bots now bring up real news now and then:** video games, and nerd culture like Marvel and Star Wars, Lord of the Rings, Magic: The Gathering, Pokémon cards, D&D and Warhammer. Expect something like "anyone else think Gambit would make a fun WoW class?"
- **It's rare and polite.** Only bots who care about that topic mention it. It happens only in quiet moments, never while real players are talking, and each story comes up once.
- **They talk like players.** No headlines read out, no "according to…", no links, and rumours or sales numbers aren't treated as fact.
- **No ads, deals or junk.** Shopping deals, "best of" lists, guides and general tech news are filtered out.

## Behind the scenes

- **New AI model.** The bots now run on a newer model. The old one is being retired in January.
- **Better tracking.** Every bot reply is now logged with whether it reached chat, so problems can be found and fixed faster. Whispers are redacted in those logs.

## Known issues

- In busy capitals, one or two bots can still carry most of the idle chatter.
- Starting a party line with "help" (as in "help adds on me!") runs the Playerbots help command, like before.
- If a bot says something odd, tell us in Discord with the time and channel.
