#!/usr/bin/env python3
"""Connects the forecasting agents to Metaculus. Standard library only.

  bot.py pending          save the open questions we have not answered in work/ and list the agents to start
  bot.py check QID RUN    check the answer an agent wrote in work/QID.runRUN.json
  bot.py submit QID...    wait for the answers, combine them, post forecast and private comment, confirm on the server
  bot.py report [DAYS]    questions closed in the last DAYS days, answered or missed, and our scores

No command prints the forecast of an open question: the rules forbid a human in the loop.
"""
import bisect
import datetime as dt
import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from statistics import NormalDist, fmean

TOURNAMENTS = ["33232", "minibench", "33121"]  # Spring 2027, current MiniBench, Fall 2026 (closes 6 Jan 2027)
RUNS = 2  # independent agents per question
AGENT = 'subagent_type "general-purpose", model "opus", effort "high", run_in_background false'
BATCH = 8  # questions per hourly run, the ones that close first: two runs cover the 15 that MiniBench keeps open at once
MINUTES = 30  # then a question is posted with the answers there are; agents are told to take 25 at most
WIDE, STRETCH = 0.10, 2.5  # share of a 2.5 times wider curve: free if we are calibrated, +2 to +6 points if overconfident

URL = os.environ.get("METACULUS_URL", "https://www.metaculus.com")
WORK = Path(__file__).resolve().parent / "work"
NORMAL = NormalDist()
INVALID = (ValueError, TypeError, AttributeError, FileNotFoundError)  # what `load` raises for a bad or missing answer


class Failure(Exception):
    pass


# --- Metaculus API ---------------------------------------------------------------------------------------------


def token():
    """In the cloud nobody here sees the token: a network secret adds the header after the request leaves."""
    file = Path.home() / ".config/metaculus/token"
    return os.environ.get("METACULUS_TOKEN") or (file.read_text().strip() if file.exists() else None)


def api(path, data=None, tries=4):
    headers = {"Accept": "application/json", "Content-Type": "application/json", "User-Agent": "futureeval-bot/1.0"}
    if token():
        headers["Authorization"] = f"Token {token()}"
    body = None if data is None else json.dumps(data).encode()
    for attempt in range(1, tries + 1):
        try:
            with urllib.request.urlopen(urllib.request.Request(URL + path, body, headers), timeout=60) as reply:
                return json.loads(reply.read() or b"null")
        except urllib.error.HTTPError as error:
            problem = f"HTTP {error.code} on {path.split('?')[0]}: {error.read()[:300].decode(errors='replace')}"
            if error.code not in (429, 500, 502, 503, 504):
                raise Failure(problem)
        except (OSError, ValueError) as error:  # no connection, timeout, or a reply that is not JSON
            problem = f"{type(error).__name__} on {path.split('?')[0]}: {error}"
        if attempt < tries:
            time.sleep(float(os.environ.get("RETRY_SECONDS", 5)) * 3 ** (attempt - 1))
    raise Failure(problem)


def posts(tournament, statuses, order):
    offset = 0
    while True:
        query = {"tournaments": tournament, "statuses": statuses, "order_by": order, "limit": 100, "offset": offset}
        page = api("/api/posts/?" + urllib.parse.urlencode(query, doseq=True))
        yield from page["results"]
        if not page.get("next"):
            return
        offset += 100


def my_forecast(question):
    if "my_forecasts" not in question:
        raise Failure("Metaculus did not recognise our token (no my_forecasts in the reply)")
    return question["my_forecasts"]["latest"]


def moment(text):
    return dt.datetime.fromisoformat(text.replace("Z", "+00:00"))


def now():
    return dt.datetime.now(dt.timezone.utc)


# --- Questions and answers -------------------------------------------------------------------------------------


def trim(question, post_id):
    """What we need to combine and post the answers later."""
    scale = question.get("scaling") or {}
    return {
        "id": question["id"], "post": post_id, "type": question["type"], "options": question.get("options"),
        "lo": scale.get("range_min"), "hi": scale.get("range_max"), "zero": scale.get("zero_point"),
        "open_lo": question.get("open_lower_bound"), "open_hi": question.get("open_upper_bound"),
        "n": question.get("inbound_outcome_count") or 200, "unit": question.get("unit") or "",
    }


def values(q):
    """The possible values of a discrete question."""
    step = (q["hi"] - q["lo"]) / q["n"]
    return [float(f"{q['lo'] + (i + 0.5) * step:.10g}") for i in range(q["n"])]


def answer_format(q):
    why = '"reasoning": "200 to 400 words: key facts with their source links, base rate, what could go wrong"'
    if q["type"] == "binary":
        return f'{{"probability": 0.37, {why}}}\n\n`probability` is the chance of YES, from 0 to 1.'
    if q["type"] == "multiple_choice":
        example = json.dumps({option: round(1 / len(q["options"]), 2) for option in q["options"]}, ensure_ascii=False)
        return f'{{"probabilities": {example}, {why}}}\n\nUse the option names exactly as written. They must add up to 1.'
    unit = f" {q['unit']}" if q["unit"] else ""
    sides = []
    for side, bound, is_open in (("below", q["lo"], q["open_lo"]), ("above", q["hi"], q["open_hi"])):
        sides.append(f"Values {side} {bound:.10g}{unit} are {'possible' if is_open else 'impossible'}.")
    percentiles = (
        f'{{"percentiles": {{"1": 0, "5": 0, "10": 0, "25": 0, "50": 0, "75": 0, "90": 0, "95": 0, "99": 0}}, {why}}}'
        f"\n\nReplace each 0 with the value{' in' + unit if unit else ''} that the result stays at or below with that chance (in %). "
        "Plain numbers. More percentiles are welcome, and they give a better curve if your code produces them."
    )
    if q["type"] == "numeric":
        return f"{percentiles}\n\n{' '.join(sides)}"
    possible = values(q)
    listed = ", ".join(f"{v:.10g}" for v in (possible if len(possible) <= 12 else possible[:3] + possible[-2:]))
    listed = listed if len(possible) <= 12 else listed.replace(f"{possible[2]:.10g}, ", f"{possible[2]:.10g}, ..., ", 1)
    text = f"Possible values: {listed} ({len(possible)} in total). {' '.join(sides)}\n\n"
    if len(possible) > 60:
        return text + percentiles
    extra = [f'"{side}": 0.01' for side, is_open in (("below", q["open_lo"]), ("above", q["open_hi"])) if is_open]
    example = ", ".join([f'"{possible[0]:.10g}": 0.05', f'"{possible[1]:.10g}": 0.20', "..."] + extra)
    return (
        f"{text}{{\"probabilities\": {{{example}}}, {why}}}\n\nOne probability per possible value"
        f"{', plus the chance of falling outside the range' if extra else ''}. Leave out values with no real chance. They must add up to 1."
    )


def save_question(question, post_id):
    WORK.mkdir(exist_ok=True)
    q = trim(question, post_id)
    closes = moment(question["scheduled_close_time"])
    minutes = int((closes - now()).total_seconds() / 60)
    section = lambda title, key: f"## {title}\n\n{(question.get(key) or 'Not given.').strip()}\n\n"
    (WORK / f"{q['id']}.json").write_text(json.dumps(q))
    (WORK / f"{q['id']}.md").write_text(
        f"# {question['title']}\n\n"
        f"- Type: {q['type'].replace('_', ' ')}\n"
        f"- Now: {now():%A %Y-%m-%d %H:%M} UTC. The question opened {moment(question['open_time']):%Y-%m-%d %H:%M} UTC.\n"
        f"- Forecasts close in {minutes} minutes ({closes:%Y-%m-%d %H:%M} UTC).\n"
        f"- The answer is expected by {moment(question['scheduled_resolve_time']):%Y-%m-%d %H:%M} UTC.\n\n"
        + section("Resolution criteria", "resolution_criteria") + section("Fine print", "fine_print")
        + section("Background", "description")
        + f"## Your answer\n\nWrite work/{q['id']}.runN.json, with N your run number:\n\n{answer_format(q)}\n"
    )
    return q


def load(qid, run):
    """An agent's answer, cleaned. Raises ValueError with what to fix."""
    q = json.loads((WORK / f"{qid}.json").read_text())
    answer = json.loads((WORK / f"{qid}.run{run}.json").read_text())
    if not isinstance(answer, dict) or not str(answer.get("reasoning", "")).strip():
        raise ValueError('expected one JSON object with "reasoning" and the forecast')
    if q["type"] == "binary":
        p = float(answer.get("probability", -1))
        if not 0 <= p <= 1:
            raise ValueError('"probability" must be between 0 and 1')
        return {"probability": p, "reasoning": answer["reasoning"]}

    if "percentiles" in answer and q["type"] != "multiple_choice":
        pairs = sorted((float(p), float(v)) for p, v in answer["percentiles"].items())
        levels, numbers = [p for p, _ in pairs], [v for _, v in pairs]
        if len(pairs) < 7 or not 0 < levels[0] <= 5 or not 95 <= levels[-1] < 100:
            raise ValueError("give at least 7 percentiles, from 5 or lower to 95 or higher, without 0 and 100")
        if numbers != sorted(numbers) or numbers[0] == numbers[-1]:
            raise ValueError("percentile values must go up, and cannot all be the same")
        if (numbers[0] < q["lo"] and not q["open_lo"]) or (numbers[-1] > q["hi"] and not q["open_hi"]):
            raise ValueError(f"values outside {q['lo']:.10g} to {q['hi']:.10g} are impossible on a closed side")
        if numbers[-1] < q["lo"] or numbers[0] > q["hi"]:
            raise ValueError(f"every percentile is outside {q['lo']:.10g} to {q['hi']:.10g}: check the unit")
        return {"percentiles": pairs, "reasoning": answer["reasoning"]}

    given = {str(k): float(v) for k, v in (answer.get("probabilities") or {}).items()}
    if not given or min(given.values()) < 0 or abs(sum(given.values()) - 1) > 0.02:
        raise ValueError(f'"probabilities" must be positive and add up to 1 (they add up to {sum(given.values()):.3f})')
    if q["type"] == "multiple_choice":
        if set(given) != set(q["options"]):
            raise ValueError(f"use exactly these options: {q['options']}")
        return {"probabilities": given, "reasoning": answer["reasoning"]}
    allowed = {side for side, is_open in (("below", q["open_lo"]), ("above", q["open_hi"])) if is_open}
    outside = {side: given.pop(side) for side in allowed if side in given}
    bins = [0.0] * q["n"]
    step = (q["hi"] - q["lo"]) / q["n"]
    for name, p in given.items():
        place = (float(name) - q["lo"]) / step - 0.5
        if abs(place - round(place)) > 0.02 or not 0 <= round(place) < q["n"]:
            raise ValueError(f"{name} is not one of the possible values")
        bins[round(place)] += p
    return {"bins": bins, "below": outside.get("below", 0), "above": outside.get("above", 0), "reasoning": answer["reasoning"]}


# --- Combining the runs into one forecast ----------------------------------------------------------------------


def position(q, value):
    """Real value -> place on the question's axis, 0 at the lower bound and 1 at the upper one (same as the server)."""
    if q["zero"] is None:
        return (value - q["lo"]) / (q["hi"] - q["lo"])
    ratio = (q["hi"] - q["zero"]) / (q["lo"] - q["zero"])
    return math.log(max((value - q["lo"]) * (ratio - 1) / (q["hi"] - q["lo"]) + 1, 1e-9)) / math.log(ratio)


def curve(q, answer):
    """The chance of ending at or below each place on the axis."""
    if "bins" in answer:
        edges = [answer["below"]]
        for p in answer["bins"]:
            edges.append(edges[-1] + p)
        total = edges[-1] + answer["above"]

        def stepped(at):
            at = min(max(at, 0), 1) * q["n"]
            i = min(int(at), q["n"] - 1)
            return (edges[i] + (at - i) * (edges[i + 1] - edges[i])) / total

        return stepped

    # Straight lines between percentiles on a normal scale: a normal distribution comes out exact, with smooth tails.
    z = [NORMAL.inv_cdf(level / 100) for level, _ in answer["percentiles"]]
    x = [position(q, value) for _, value in answer["percentiles"]]
    first = next(i for i in range(len(x)) if x[i] > x[0])
    last = next(i for i in reversed(range(len(x))) if x[i] < x[-1])
    left, right = (z[first] - z[0]) / (x[first] - x[0]), (z[-1] - z[last]) / (x[-1] - x[last])

    def smooth(at):
        if at < x[0]:
            return NORMAL.cdf(z[0] + (at - x[0]) * left)
        if at >= x[-1]:
            return NORMAL.cdf(z[-1] + (at - x[-1]) * right)
        i = bisect.bisect_right(x, at)
        return NORMAL.cdf(z[i - 1] + (at - x[i - 1]) * (z[i] - z[i - 1]) / (x[i] - x[i - 1]))

    return smooth


def combine_curves(q, answers):
    """Average the runs, widen a little, and return the points the server asks for."""
    n, curves = q["n"], [curve(q, answer) for answer in answers]
    average = lambda at: fmean(c(at) for c in curves)
    a, b = -5.0, 6.0
    for _ in range(50):
        a, b = ((a + b) / 2, b) if average((a + b) / 2) < 0.5 else (a, (a + b) / 2)
    wider = lambda at: average(a + (at - a) / STRETCH)

    below = above = 0.0
    bins = [0.0] * n
    for weight, chance in ((1 - WIDE, average), (WIDE, wider)):
        edges = [chance(i / n) for i in range(n + 1)]
        part = [high - low for low, high in zip(edges, edges[1:])]
        under, over = edges[0], 1 - edges[-1]
        if chance is average:  # on a closed side, "at the bound" belongs to the first or last bin
            part[0], under = (part[0], under) if q["open_lo"] else (part[0] + under, 0)
            part[-1], over = (part[-1], over) if q["open_hi"] else (part[-1] + over, 0)
        else:
            under, over = under * bool(q["open_lo"]), over * bool(q["open_hi"])
        total = sum(part) + under + over
        bins = [old + weight * new / total for old, new in zip(bins, part)]
        below, above = below + weight * under / total, above + weight * over / total

    # Server minimums: 0.01/n in every bin and 0.001 beyond every open side.
    out = 0.0011
    keep = 1 - 0.0102 - out * (bool(q["open_lo"]) + bool(q["open_hi"]))
    bins = [keep * p + 0.0102 / n for p in bins]
    below = keep * below + out if q["open_lo"] else 0.0

    # Server maximum per bin: what does not fit goes to the nearest bins.
    cap = 0.99 * 0.2 * 200 / n
    for i in sorted(range(n), key=lambda i: -bins[i]):
        for j in sorted(range(n), key=lambda j: abs(j - i)) if bins[i] > cap else ():
            moved = min(bins[i] - cap, cap - bins[j])
            if j != i and moved > 0:
                bins[i], bins[j] = bins[i] - moved, bins[j] + moved

    points = [below]
    for p in bins:
        points.append(points[-1] + p)
    return [round(p, 10) for p in points[:-1]] + [round(points[-1], 10) if q["open_hi"] else 1.0]


def combine(q, answers):
    """One forecast from all the runs, as the body of the forecast request."""
    if q["type"] == "binary":
        odds = fmean(math.log(p / (1 - p)) for p in (min(max(a["probability"], 0.005), 0.995) for a in answers))
        return {"probability_yes": min(max(1 / (1 + math.exp(-odds)), 0.02), 0.98)}
    if q["type"] == "multiple_choice":
        mean = {o: max(fmean(a["probabilities"][o] for a in answers), 0.01) for o in q["options"]}
        return {"probability_yes_per_category": {o: p / sum(mean.values()) for o, p in mean.items()}}
    return {"continuous_cdf": combine_curves(q, answers)}


# --- Commands --------------------------------------------------------------------------------------------------


def pending():
    found = {}
    for tournament in TOURNAMENTS:
        for post in posts(tournament, "open", "scheduled_close_time"):
            question = post.get("question") or {}
            if question.get("status") != "open" or "[PRACTICE]" in question["title"] or my_forecast(question):
                continue
            if question["type"] not in ("binary", "multiple_choice", "numeric", "discrete"):
                print(f"Skipped {question['id']}: type {question['type']} is not supported")
                continue
            found[question["id"]] = (post["id"], question)
    if not found:
        print("Nothing to do: every open question has our forecast.")
        return
    batch = sorted(found.values(), key=lambda item: item[1]["scheduled_close_time"])[:BATCH]
    print(f"{len(found)} open questions without our forecast. Now: {len(batch)}.\n")
    print(f"Start these agents, all in one message, each with {AGENT} and exactly this prompt:")
    for post_id, question in batch:
        save_question(question, post_id)
        for run in range(1, RUNS + 1):
            print(f"  Read FORECAST.md and follow it. Question {question['id']}, run {run}.")
    print("\nThen run:\n  python3 bot.py submit", *(question["id"] for _, question in batch))


def check(qid, run):
    try:
        answer = load(qid, run)
    except INVALID as error:
        raise Failure(f"fix work/{qid}.run{run}.json: {error}")
    q = json.loads((WORK / f"{qid}.json").read_text())
    if q["type"] in ("numeric", "discrete"):
        chance = curve(q, answer)
        if q["open_lo"]:
            print(f"This gives a {chance(0):.1%} chance of ending below {q['lo']:.10g}.")
        if q["open_hi"]:
            print(f"This gives a {1 - chance(1):.1%} chance of ending above {q['hi']:.10g}.")
    print("OK, saved.")


def ready(qid):
    """Every agent saved a valid answer, or their time is up."""
    file = WORK / f"{qid}.json"
    if not file.exists() or time.time() - file.stat().st_mtime > MINUTES * 60:
        return True  # `submit` says what is missing
    try:
        return all(load(qid, run) for run in range(1, RUNS + 1))
    except INVALID:
        return False


def submit_all(waiting):
    """Posts each question as soon as it is ready, so one slow agent does not hold back the rest."""
    pause, failures = float(os.environ.get("RETRY_SECONDS", 5)), []
    until = time.time() + 12 * pause  # 60 s: leaves another minute to post before the cloud's limit for one command
    while waiting:
        for qid in filter(ready, list(waiting)):
            waiting.remove(qid)
            try:
                submit(qid)
            except Failure as error:  # one bad question must not stop the others
                failures.append(str(error))
        if waiting and time.time() >= until:
            print("Still working. Run this now: python3 bot.py submit", *waiting)
            break
        time.sleep(pause if waiting else 0)
    if failures:
        raise Failure("; ".join(failures))


def submit(qid):
    if not (WORK / f"{qid}.json").exists():
        raise Failure(f"{qid}: not one of the questions that pending listed")
    q = json.loads((WORK / f"{qid}.json").read_text())
    answers = []
    for run in range(1, RUNS + 1):
        try:
            answers.append(load(qid, run))
        except INVALID as error:
            print(f"{qid}: run {run} has no valid answer ({error})")
    if not answers:
        raise Failure(f"{qid}: no valid answer, nothing posted")

    # One forecast per question: always ask the server before sending, also after an error.
    problem = "The server accepted it but does not show it."
    for wait in (0, 10, 30, 60):
        time.sleep(wait * float(os.environ.get("RETRY_SECONDS", 5)) / 5)
        mine = my_forecast(api(f"/api/posts/{q['post']}/")["question"])
        if mine:
            break
        try:
            api("/api/questions/forecast/", [{"question": q["id"], "source": "api", **combine(q, answers)}], tries=1)
        except Failure as error:
            problem = error
            if "HTTP 4" in str(error) and "HTTP 429" not in str(error):
                raise
    else:
        mine = my_forecast(api(f"/api/posts/{q['post']}/")["question"])
        if not mine:
            raise Failure(f"{qid}: not posted. {problem}")

    query = urllib.parse.urlencode({"post": q["post"], "author": mine["author_id"], "is_private": "true", "limit": 1})
    if not api(f"/api/comments/?{query}")["results"]:
        runs = "\n\n".join(f"## Run {i}\n\n{a.pop('reasoning')}\n\n`{json.dumps(a)}`" for i, a in enumerate(answers, 1))
        text = f"Automatic forecast, average of {len(answers)} independent research runs.\n\n{runs}"
        api("/api/comments/create/", {"on_post": q["post"], "text": text[:140000], "parent": None,
                                      "included_forecast": True, "is_private": True})
    print(f"{qid}: forecast and comment are on Metaculus ({len(answers)} of {RUNS} runs)")


def report(days):
    since, scores = now() - dt.timedelta(days=days), {}
    for tournament in TOURNAMENTS:
        closed, missed = 0, []
        for post in posts(tournament, ["closed", "resolved"], "-scheduled_close_time"):
            question = post.get("question") or {}
            if "[PRACTICE]" in question.get("title", "[PRACTICE]"):
                continue
            mine = my_forecast(question)
            score = (question["my_forecasts"].get("score_data") or {}).get("spot_peer_score")
            if score is not None:
                scores.setdefault(question["type"], []).append(score)
            if moment(question["scheduled_close_time"]) >= since:
                closed += 1
                if not mine:
                    missed.append(f"  missed {question['id']} (open {question['open_time'][:16]}): {question['title'][:90]}")
        print(f"{tournament}: {closed - len(missed)} of {closed} questions that closed in the last {days:g} days have our forecast")
        print("\n".join(missed), end="\n" if missed else "")
    everything = [s for group in scores.values() for s in group]
    if everything:
        detail = ", ".join(f"{kind} {fmean(group):+.1f} ({len(group)})" for kind, group in sorted(scores.items()))
        print(f"Resolved so far: {len(everything)}, average {fmean(everything):+.1f} points per question. By type: {detail}")


def main(args):
    try:
        if args[:1] == ["pending"] and len(args) == 1:
            pending()
        elif args[:1] == ["check"] and len(args) == 3:
            check(int(args[1]), int(args[2]))
        elif args[:1] == ["submit"] and len(args) > 1:
            submit_all([int(qid) for qid in args[1:]])
        elif args[:1] == ["report"] and len(args) <= 2:
            report(float(args[1]) if len(args) == 2 else 1)
        else:
            sys.exit(__doc__)
    except Failure as error:
        # 9, 13, 17 and 21 h in Buenos Aires: never at night, four a day at most. Agents fix what `check` says by themselves
        if args[0] != "check" and now().hour in (0, 12, 16, 20):
            print(f"Notify: Metaculus: el bot falló. {str(error)[:140]}")
        sys.exit(f"ERROR: {error}")


if __name__ == "__main__":
    main(sys.argv[1:])
