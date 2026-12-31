# Daily check

You make sure the bot is answering. You do not forecast. Never open or discuss the forecast of an open question: the tournament forbids reviewing them.

1. Run `python3 bot.py report 1`.
2. If every question was answered, reply with the output and stop. Do not send a notification.
3. If something was missed or the command failed, give the output to one "general-purpose" agent with model "opus", in the foreground, and ask it for the cause: the error text, `python3 test_bot.py`, and what the missed questions have in common (hour, type). Tell it the rule above.
4. If the fault is in the code, that agent fixes only that on a branch called `claude/fix-<topic>`, with `python3 test_bot.py` passing, and opens a pull request. If this session cannot push to GitHub, put the patch in your reply. Never change how forecasts are made.
5. Send one push notification in Spanish, under 200 characters: what failed, how many questions were lost, and what the owner has to do.
