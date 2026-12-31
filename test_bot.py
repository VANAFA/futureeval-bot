#!/usr/bin/env python3
"""python3 test_bot.py            the whole flow against a fake Metaculus, plus the server's own rules on random answers
python3 test_bot.py rehearse [N]   a fake Metaculus with N real-world questions (1 to 8), to try the agents without touching the account
"""
import contextlib
import datetime as dt
import http.server
import io
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import threading
import urllib.parse
from pathlib import Path

import bot

HERE = Path(__file__).resolve().parent
bot.WORK = Path(tempfile.mkdtemp())


def server_rules(cdf, q):
    """Same checks as continuous_validation in Metaculus/metaculus, questions/serializers/common.py."""
    n = q["n"]
    steps = [round(b - a, 9) for a, b in zip(cdf, cdf[1:])]
    assert len(cdf) == n + 1, len(cdf)
    assert min(steps) >= round(0.01 / n, 9), f"step too small: {min(steps)}"
    assert max(steps) <= 0.2 * 200 / n, f"step too big: {max(steps)}"
    assert cdf[0] >= 0.001 if q["open_lo"] else cdf[0] == 0, cdf[0]
    assert cdf[-1] <= 0.999 if q["open_hi"] else cdf[-1] == 1, cdf[-1]


def question(qid, kind, **more):
    opened = bot.now() - dt.timedelta(minutes=10)
    text = lambda t: t.isoformat().replace("+00:00", "Z")
    scale = dict(range_min=None, range_max=None, zero_point=None)
    scale.update({k: more.pop(k) for k in list(more) if k in scale})
    return {"id": qid, "title": f"Question {qid}?", "type": kind, "status": "open", "options": None, "unit": "",
            "open_lower_bound": False, "open_upper_bound": False, "inbound_outcome_count": None, "scaling": scale,
            "open_time": text(opened), "scheduled_close_time": text(opened + dt.timedelta(hours=3)),
            "scheduled_resolve_time": text(opened + dt.timedelta(days=9)), "resolution_criteria": "By the source.",
            "fine_print": "", "description": "Context.", "my_forecasts": {"latest": None, "score_data": {}}, **more}


def test_random_answers():
    rng = random.Random(1)
    for case in range(1500):
        lo = rng.choice([0, -5, 50, 1e6, 0.95])
        width = rng.choice([0.26, 9, 70, 4500, 6e8])
        kind = rng.choice(["numeric", "discrete"])
        zero = lo - width * rng.choice([0.01, 0.3]) if kind == "numeric" and rng.random() < 0.3 else None
        n = 200
        if kind == "discrete":  # like the real ones: 0, 1, 2... or 4.05, 4.06...
            n, step = rng.choice([10, 13, 46, 161, 301]), rng.choice([1, 0.1, 0.01, 0.005])
            lo, width = rng.choice([0, 4.05, 139, -2]) - step / 2, n * step
        q = {"id": 1, "type": kind, "lo": lo, "hi": lo + width, "zero": zero, "unit": "",
             "open_lo": rng.random() < 0.5, "open_hi": rng.random() < 0.5, "n": n}
        answers = []
        for run in range(rng.choice([1, 2, 3])):
            answer = {"reasoning": "why"}
            if kind == "discrete" and q["n"] <= 60:
                some = rng.sample(bot.values(q), rng.choice([1, 4, 9]))
                answer["probabilities"] = {str(v): 1 / len(some) for v in some}
            else:
                center, spread = lo + width * rng.uniform(-0.2, 1.2), width * 10 ** rng.uniform(-5, 0)
                numbers = [center + spread * bot.NORMAL.inv_cdf(p / 100) for p in (1, 5, 10, 25, 50, 75, 90, 95, 99)]
                if rng.random() < 0.2:
                    numbers[2:7] = [numbers[4]] * 5  # most of the chance on one single value
                numbers = [min(max(v, lo if not q["open_lo"] else -1e99), lo + width if not q["open_hi"] else 1e99) for v in numbers]
                answer["percentiles"] = dict(zip(("1", "5", "10", "25", "50", "75", "90", "95", "99"), numbers))
            bot.WORK.joinpath("1.json").write_text(json.dumps(q))
            bot.WORK.joinpath("1.run1.json").write_text(json.dumps(answer))
            try:
                answers.append(bot.load(1, 1))
            except ValueError as error:
                assert "outside" in str(error) or "cannot all be the same" in str(error), error
        if answers:
            server_rules(bot.combine(q, answers)["continuous_cdf"], q)


def test_curves_say_what_the_agent_said():
    levels = (1, 5, 10, 25, 50, 75, 90, 95, 99)
    q = {"type": "numeric", "lo": 0, "hi": 100, "zero": None, "open_lo": True, "open_hi": True, "n": 200}
    cdf = bot.combine(q, [{"percentiles": [(p, 40 + 10 * bot.NORMAL.inv_cdf(p / 100)) for p in levels]}])["continuous_cdf"]
    assert abs(cdf[80] - 0.5) < 0.01 and 0.80 < cdf[100] < 0.86, (cdf[80], cdf[100])  # median 40; P(x<50) is 84 %
    # A count whose lower bound is closed: the 30 % on "0" must land in the first bin.
    q = {"type": "discrete", "lo": -0.5, "hi": 10.5, "zero": None, "open_lo": False, "open_hi": True, "n": 11}
    cdf = bot.combine(q, [{"bins": [0.3, 0.4, 0.2, 0.05] + [0] * 7, "below": 0, "above": 0.05}])["continuous_cdf"]
    assert 0.27 < cdf[1] < 0.32 and 0.03 < 1 - cdf[-1] < 0.07, cdf
    # Same with percentiles sitting on a closed bound.
    q = {"type": "numeric", "lo": 0, "hi": 1200, "zero": None, "open_lo": False, "open_hi": True, "n": 200}
    pairs = [(1, 0), (5, 0), (10, 0), (25, 0), (50, 90), (75, 200), (90, 400), (95, 600), (99, 1000)]
    cdf = bot.combine(q, [{"percentiles": pairs}])["continuous_cdf"]
    assert cdf[1] > 0.19, cdf[1]  # 25 % at zero, limited by the 0.2 maximum per bin
    # Log axis: 5 % and 95 % stay where the agent put them.
    q = {"type": "numeric", "lo": 1, "hi": 1000, "zero": 0, "open_lo": True, "open_hi": True, "n": 200}
    assert abs(bot.position(q, 1000) - 1) < 1e-9 and abs(bot.position(q, 1)) < 1e-9 and abs(bot.position(q, 10) - 1 / 3) < 1e-9
    assert bot.combine({"type": "binary"}, [{"probability": 0.2}, {"probability": 0.8}])["probability_yes"] == 0.5
    assert bot.combine({"type": "binary"}, [{"probability": 0.0}])["probability_yes"] == 0.02
    mix = bot.combine({"type": "multiple_choice", "options": ["A", "B"]}, [{"probabilities": {"A": 1, "B": 0}}])
    assert abs(sum(mix["probability_yes_per_category"].values()) - 1) < 1e-9 and mix["probability_yes_per_category"]["B"] > 0.009


class FakeMetaculus(http.server.BaseHTTPRequestHandler):
    questions, forecasts, comments, stumble = {}, [], [], {"lose_reply": 1, "refuse": 1}

    def reply(self, code, data):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass

    def do_GET(self):
        path, _, query = self.path.partition("?")
        query = urllib.parse.parse_qs(query)
        if self.headers.get("Authorization") != "Token secret":
            return self.reply(403, {"detail": "no token"})
        if path == "/api/posts/":
            wanted = query["tournaments"][0] == "33232"
            found = [q for q in self.questions.values() if wanted and q["status"] in query["statuses"]]
            return self.reply(200, {"next": None, "results": [{"id": q["id"] + 1000, "question": q} for q in found]
                                    + ([{"id": 5, "notebook": {}}] if wanted else [])})
        if path == "/api/comments/":
            return self.reply(200, {"results": [c for c in self.comments if str(c["on_post"]) == query["post"][0]]})
        post = int(re.fullmatch(r"/api/posts/(\d+)/", path)[1])
        self.reply(200, {"id": post, "question": self.questions[post - 1000]})

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/api/comments/create/":
            assert data["is_private"] and data["included_forecast"], data
            self.comments.append(data)
            return self.reply(201, {})
        if self.stumble["refuse"]:  # the server is down once, before saving
            self.stumble["refuse"] -= 1
            return self.reply(503, {})
        [data] = data
        q = self.questions[data["question"]]
        if q["type"] == "binary":
            assert 0.001 <= data["probability_yes"] <= 0.999
        elif q["type"] == "multiple_choice":
            assert set(data["probability_yes_per_category"]) == set(q["options"])
            assert abs(sum(data["probability_yes_per_category"].values()) - 1) < 1e-8
        else:
            server_rules(data["continuous_cdf"], bot.trim(q, 0))
        self.forecasts.append(data)
        q["my_forecasts"]["latest"] = {"author_id": 77}
        if self.stumble["lose_reply"]:  # saved, but the reply never arrives: the bot must not send it twice
            self.stumble["lose_reply"] -= 1
            return self.reply(502, {})
        self.reply(201, {})


def test_whole_flow():
    with tempfile.TemporaryDirectory() as folder:
        Path(folder, "bot.py").write_text((HERE / "bot.py").read_text())
        fake = FakeMetaculus.questions
        fake[1] = question(1, "binary")
        fake[2] = question(2, "multiple_choice", options=["Yes, by 3+", "No"])
        fake[3] = question(3, "numeric", range_min=50, range_max=120, open_lower_bound=True, open_upper_bound=True, unit="$")
        fake[4] = question(4, "discrete", range_min=-0.5, range_max=10.5, inbound_outcome_count=11, open_upper_bound=True)
        fake[5] = question(5, "date", range_min=0, range_max=1)
        fake[6] = {**question(6, "binary"), "title": "[PRACTICE] ignore me"}
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeMetaculus)
        threading.Thread(target=server.serve_forever, daemon=True).start()

        def run(*args, ok=True, key="secret"):
            env = {**os.environ, "METACULUS_URL": f"http://127.0.0.1:{server.server_port}", "METACULUS_TOKEN": key, "RETRY_SECONDS": "0"}
            done = subprocess.run([sys.executable, "bot.py", *map(str, args)], cwd=folder, env=env, capture_output=True, text=True)
            assert (done.returncode == 0) == ok, (args, done.stdout, done.stderr)
            return done.stdout + done.stderr

        assert "403" in run("pending", ok=False, key="wrong")
        out = run("pending")
        assert out.count("Question ") == 4 * bot.RUNS and "general-purpose" in out and "submit" in out and "date is not supported" in out, out
        assert "Forecasts close in 169 minutes" in Path(folder, "work/1.md").read_text() or "170" in Path(folder, "work/1.md").read_text()
        assert "0, 1, 2, ..." in Path(folder, "work/4.md").read_text() or "0, 1, 2, 3" in Path(folder, "work/4.md").read_text()

        good = {1: {"probability": 0.3}, 2: {"probabilities": {"Yes, by 3+": 0.4, "No": 0.6}},
                3: {"percentiles": {"1": 45, "5": 55, "10": 60, "25": 65, "50": 70, "75": 76, "90": 84, "95": 90, "99": 110}},
                4: {"probabilities": {"0": 0.5, "1": 0.3, "2": 0.15, "above": 0.05}}}
        write = lambda qid, n, answer: Path(folder, f"work/{qid}.run{n}.json").write_text(json.dumps({"reasoning": "Because.", **answer}))
        write(1, 1, {"probability": 30})
        assert "between 0 and 1" in run("check", 1, 1, ok=False)
        write(2, 1, {"probabilities": {"Yes": 0.4, "No": 0.6}})
        assert "exactly these options" in run("check", 2, 1, ok=False)
        write(3, 1, {"percentiles": {str(p): p / 1000 for p in (1, 5, 10, 50, 90, 95, 99)}})
        assert "check the unit" in run("check", 3, 1, ok=False)
        write(4, 1, {"probabilities": {"0.5": 1}})
        assert "not one of the possible values" in run("check", 4, 1, ok=False)
        age = lambda qid, when=(0, 0): os.utime(Path(folder, f"work/{qid}.json"), when)  # as if pending had run long ago
        assert "Still working" in run("submit", 1)  # its agent may be about to fix it
        age(1)
        assert "nothing posted" in run("submit", 1, ok=False)
        age(1, None)
        for qid, answer in good.items():
            write(qid, 1, answer)
            assert "OK" in run("check", qid, 1)
            if qid != 4:
                write(qid, 2, answer)

        out = run("submit", 999, 1, 2, 3, 4, ok=False)  # a mistyped number must not stop the others
        assert out.count("are on Metaculus (2 of") == 3 and "999: not one of" in out and "submit 4\n" in out, out
        age(4)
        assert "are on Metaculus (1 of" in run("submit", 4)
        run("submit", 1, 2, 3, 4)
        assert [f["question"] for f in FakeMetaculus.forecasts] == [1, 2, 3, 4], FakeMetaculus.forecasts  # once each, in spite of the lost reply
        assert [c["on_post"] for c in FakeMetaculus.comments] == [1001, 1002, 1003, 1004]
        assert "0.3" not in re.sub(r"\S+/\S+", "", out)  # nobody reads forecasts of open questions here
        assert "Nothing to do" in run("pending")

        for qid in fake:
            fake[qid]["status"], fake[qid]["scheduled_close_time"] = "closed", bot.now().isoformat()
        fake[1]["my_forecasts"]["score_data"], fake[4]["my_forecasts"]["latest"] = {"spot_peer_score": 12.0}, None
        out = run("report")
        assert "33232: 3 of 5" in out and "missed 4" in out and "average +12.0" in out, out
        server.shutdown()


def test_who_alerts_the_owner():
    real = bot.now
    for hour, args, alert in [(12, ["submit", "999"], True), (12, ["check", "999", "1"], False), (7, ["submit", "999"], False)]:
        bot.now = lambda: dt.datetime(2027, 1, 12, hour, tzinfo=dt.timezone.utc)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.suppress(SystemExit):
            bot.main(args)
        assert ("Notify:" in out.getvalue()) == alert, (hour, args, out.getvalue())
    bot.now = real


AIRPORTS = [("London Heathrow", "EGLL"), ("Madrid Barajas", "LEMD"), ("Paris Charles de Gaulle", "LFPG"), ("Rome Fiumicino", "LIRF"),
            ("New York JFK", "KJFK"), ("Tokyo Haneda", "RJTT"), ("Buenos Aires Ezeiza", "SAEZ"), ("Sydney", "YSSY")]


def rehearse(count=1):
    day = bot.now() + dt.timedelta(days=5)
    FakeMetaculus.stumble = {"lose_reply": 0, "refuse": 0}
    for qid, (place, station) in enumerate(AIRPORTS[:count], 1):
        FakeMetaculus.questions[qid] = question(
            qid, "numeric", title=f"What will the maximum air temperature at {place} be on {day:%d %B %Y}?", unit="°C",
            range_min=-10, range_max=40, open_lower_bound=True, open_upper_bound=True,
            resolution_criteria=f"The highest temperature of that calendar day (UTC) in the METAR reports of station {station}.")
    FakeMetaculus.questions[9] = {**question(9, "binary", title="A closed question that nobody answered"), "status": "closed"}
    print("export METACULUS_URL=http://127.0.0.1:8765 METACULUS_TOKEN=secret", flush=True)
    http.server.ThreadingHTTPServer(("127.0.0.1", 8765), FakeMetaculus).serve_forever()


if __name__ == "__main__":
    if sys.argv[1:2] == ["rehearse"]:
        rehearse(*map(int, sys.argv[2:]))
    for name, test in list(globals().items()):
        if name.startswith("test_"):
            test()
            print("ok", name)
