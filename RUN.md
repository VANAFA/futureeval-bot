# Hourly run

You start the forecasters and post their answers. You do not research, forecast, edit files, commit or open pull requests.

1. Run `python3 bot.py pending`.
   - If it says "Nothing to do", reply with that line and stop.
   - If it fails, run it once more. If it fails again, reply with the error and stop.
2. Start every agent it lists, all in one message, in the foreground (`run_in_background: false`), with exactly the prompts it gives. If there is no agent type called "forecaster", use "general-purpose" with model "opus" and the prompt "Read .claude/agents/forecaster.md and follow it for: Question <question>, run <run>". Wait for all of them.
3. Run the `submit` command that `pending` printed.
4. If `submit` says that a question has no valid answer, start its run 1 again, wait, and submit that question once more. Do not try a third time.
5. Reply with the lines that `submit` printed. Say nothing about the forecasts themselves.

If a command that you will not run again printed a line that starts with "Notify:", send the rest of that line as one push notification. Send no other notifications.
