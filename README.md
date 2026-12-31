# FutureEval bot

An automatic forecaster for the [Metaculus FutureEval](https://www.metaculus.com/futureeval/) bot tournaments. It runs by itself as a Claude Code cloud scheduled task.

## How it works

1. Every hour a scheduled task clones this repository and follows [RUN.md](RUN.md).
2. `bot.py pending` asks Metaculus for open questions without our forecast and saves them in `work/`.
3. For each question, independent agents ([forecaster.md](.claude/agents/forecaster.md), Claude Opus 5.6) read the source that will settle it, look for markets and consensus, and do the sums in Python.
4. `bot.py submit` averages the runs, checks the result against the server's rules, and posts one forecast and one private comment with the reasoning. It asks the server first, so a question is never answered twice.
5. Once a day another task follows [WATCH.md](WATCH.md) and notifies the owner only if a question was missed.

| Question type | How the runs are combined |
|---|---|
| Yes or no | Average of the log odds, kept between 2 % and 98 % |
| Multiple choice | Average, at least 1 % per option |
| Numeric and discrete | Average of the curves, plus 10 % of a curve 2.5 times wider |

## Rules it follows

- No human in the loop: no command prints the forecast of an open question, and a forecast is never redone because someone disliked it.
- The agents cannot open metaculus.com, so they do not see other forecasts.
- One forecast per question, always with its comment.

## Run it

Python 3.11 or later, no packages.

```
python3 test_bot.py        # whole flow against a fake Metaculus
python3 bot.py report 7    # coverage and scores of the last 7 days
```

`bot.py` reads the bot token from `METACULUS_TOKEN` or `~/.config/metaculus/token`. In the cloud it needs neither: a network secret adds the header `Authorization: Token ...` to requests for `www.metaculus.com`.

MIT licence.
