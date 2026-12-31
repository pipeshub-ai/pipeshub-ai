"""Query, index and classify share one bucket: who gives way to whom, on simulated time, and never for good."""

import random

import pytest

from app.services.llm_gateway import rate_bucket_ops as ops

S = 1_000_000
T0 = 1_700_000_000 * S
SHARE = {"index": 700_000, "classify": 400_000}


class Bucket:
    """The rules as one key of the store runs them."""

    def __init__(self, *, rpm: int = 0, tpm: int = 0) -> None:
        self.state, self.now, self.limits = ops.BucketState(), T0, {"rpm": rpm, "tpm": tpm}

    def run(self, op: str, **kw: object) -> list[object]:
        self.state, reply = ops.step(self.state, ops.args_of(op, member="p", **self.limits, **kw), None, self.now)
        assert reply != [ops.INVALID]
        return reply

    def ask(self, kind: str, tokens: int = 0) -> bool:
        return self.run("ADMIT", kind=kind, cost_r=1, cost_t=tokens, share=SHARE[kind])[0] == ops.OK

    def chat(self, tokens: int = 0) -> None:
        self.run("DEBIT", kind="query", cost_r=1, cost_t=tokens, m=50_000)

    def drive(self, seconds: float, *, chat_every: float = 0, lanes: tuple[str, ...] = ("index", "classify"), step: float = 0.1) -> dict[str, int]:
        """Every lane asks at every step, as a queue that never empties does; chat arrives at its own pace."""
        got = dict.fromkeys(("query", *lanes), 0)
        next_chat = self.now
        for _ in range(int(seconds / step)):
            if chat_every and self.now >= next_chat:
                self.chat()
                got["query"] += 1
                next_chat += int(chat_every * S)
            for lane in lanes:
                got[lane] += self.ask(lane)
            self.now += int(step * S)
        return got


def test_with_no_question_asked_indexing_uses_nearly_the_whole_limit() -> None:
    got = Bucket(rpm=600).drive(120, lanes=("index",))
    assert 2 * 600 * 0.82 <= got["index"] <= 2 * 600 * 0.9


def test_with_no_question_asked_classify_takes_all_that_indexing_leaves() -> None:
    got = Bucket(rpm=600).drive(120, lanes=("classify",))
    assert 2 * 600 * 0.82 <= got["classify"] <= 2 * 600 * 0.9


def test_while_people_ask_indexing_stays_at_its_share() -> None:
    got = Bucket(rpm=600).drive(120, chat_every=2, lanes=("index",))
    assert 2 * 600 * 0.62 <= got["index"] <= 2 * 600 * 0.74


def test_classify_stands_back_when_the_others_use_more_than_its_line() -> None:
    bucket = Bucket(rpm=600)
    bucket.drive(30, chat_every=0.2, lanes=("classify",))
    got = bucket.drive(120, chat_every=0.2, lanes=("classify",))  # chat alone is at 50 %
    assert got["classify"] <= 120 / 10 + 1  # only the trickle
    assert got["classify"] >= 120 / 10 - 2


def test_classify_fills_up_to_its_line_when_chat_is_light() -> None:
    got = Bucket(rpm=600).drive(120, chat_every=2, lanes=("classify",))
    assert 2 * 600 * 0.33 <= got["classify"] + got["query"] <= 2 * 600 * 0.45


def test_classify_waits_while_an_indexing_call_waits() -> None:
    bucket = Bucket(rpm=600)
    bucket.drive(10)
    got = bucket.drive(120)
    assert got["index"] >= 2 * 600 * 0.75
    assert 10 <= got["classify"] <= 13


@pytest.mark.parametrize("rpm", [0, 30, 600])
def test_classify_never_stops_for_good(rpm: int) -> None:
    """An hour of chat and indexing at full load: classify goes on, one call at a time, at no more than a twentieth of the limit."""
    bucket, longest, last = Bucket(rpm=rpm), 0, T0
    for i in range(3600 * 4):
        if i % 2 == 0:
            bucket.chat()
        if rpm == 0 and i % 40 == 0:
            bucket.run("THROTTLE", epoch=-1)  # the provider refuses now and then, and serves in between
        elif i % 40 == 39:
            bucket.run("SETTLE", kind="index", ok=1, epoch=bucket.state.fields.get("pe", 0), share=700_000)
        bucket.ask("index")
        if bucket.ask("classify"):
            longest, last = max(longest, bucket.now - last), bucket.now
        bucket.now += S // 4
    assert last > T0
    assert max(longest, bucket.now - last) <= (60 if rpm == 30 else 30) * S


def test_the_lower_classes_step_back_within_seconds_of_a_question() -> None:
    bucket = Bucket(rpm=600)
    bucket.drive(60, lanes=("index", "classify"))
    late = []
    for i in range(100):
        bucket.chat()
        late.append((i, bucket.ask("classify"), bucket.ask("index")))
        bucket.now += S // 10
    assert sum(c for _, c, _ in late) <= 1
    assert sum(x for i, _, x in late if i >= 50) <= 5 * 10 * 0.75


def test_they_have_the_limit_back_a_minute_after_the_last_question() -> None:
    bucket = Bucket(rpm=600)
    bucket.drive(30, chat_every=0.5, lanes=("classify",))
    bucket.now += 61 * S
    assert bucket.drive(60, lanes=("classify",))["classify"] >= 600 * 0.8


def test_after_a_refusal_everybody_pauses_and_classify_comes_back_last() -> None:
    bucket = Bucket()
    bucket.drive(5, step=1)
    bucket.run("THROTTLE", hint_us=5 * S, epoch=-1)
    went: dict[str, list[float]] = {"index": [], "classify": []}
    for i in range(300):
        for lane in went:
            if (lane == "classify" or i % 40 == 0) and bucket.ask(lane):
                went[lane].append((bucket.now - T0) / S - 5)
        bucket.now += S // 10
    assert 5 <= went["index"][0] <= 9
    assert went["classify"][0] >= 5
    assert sum(at < 15 for at in went["classify"]) <= 1  # the one call that always goes
    assert went["classify"][1] <= 15.2


class Provider:
    """140 requests in any 60 s, and nobody was told."""

    def __init__(self) -> None:
        self.sent: list[int] = []
        self.refused = {"query": 0, "index": 0, "classify": 0}

    def serve(self, bucket: Bucket, who: str) -> None:
        self.sent = [t for t in self.sent if t > bucket.now - 60 * S]
        if len(self.sent) < 140:
            self.sent.append(bucket.now)
        else:
            self.refused[who] += 1
            bucket.run("THROTTLE", kind="query" if who == "query" else "index", epoch=-1)


def _sync_with_chat_bursts(*, minutes: int = 20) -> tuple[Provider, dict[str, int]]:
    """Both lower classes always have work; a minute of chat, three questions every two seconds, begins every third minute."""
    bucket, provider, served = Bucket(), Provider(), {"index": 0, "classify": 0}
    for i in range(minutes * 600):
        second = i / 10 % 180
        if i > 1800 and second < 60 and i % 7 == 0:
            bucket.chat()
            provider.serve(bucket, "query")
        for who, every in (("index", 13), ("classify", 4)):
            if i % every == 0 and bucket.ask(who):
                served[who] += 1
                provider.serve(bucket, who)
        bucket.now += S // 10
    return provider, served


def test_an_unknown_limit_is_learned_from_the_first_refusal_and_chat_bursts_find_room() -> None:
    provider, served = _sync_with_chat_bursts()
    assert provider.refused["query"] <= 2  # of about 510
    assert sum(provider.refused.values()) <= 12
    assert sum(served.values()) >= 20 * 140 * 0.6 - 510


def test_a_learned_limit_that_is_too_low_is_outgrown_and_never_stops_indexing() -> None:
    bucket = Bucket()
    bucket.run("THROTTLE", hint_us=S, epoch=-1)  # a refusal with nothing in flight: as little as can be learned
    bucket.now += 2 * S
    first = bucket.drive(60, lanes=("index",))["index"]
    assert first >= 25
    bucket.now += 900 * S
    assert bucket.drive(10, lanes=("index",))["index"] == 100


def test_a_configured_limit_is_not_replaced_by_a_learned_one() -> None:
    bucket = Bucket(rpm=600)
    bucket.drive(5)
    bucket.run("THROTTLE", hint_us=S, epoch=-1)
    assert "ll" not in bucket.state.fields
    assert "n0" not in bucket.state.fields


def test_a_refused_question_stops_indexing_until_ten_seconds_after_the_last_refusal() -> None:
    bucket = Bucket()
    for _ in range(5):
        bucket.run("THROTTLE", kind="query", epoch=-1)
        bucket.now += 2 * S
        assert not bucket.ask("index")
    bucket.now += 7 * S
    assert not bucket.ask("index")
    bucket.now += S
    assert bucket.ask("index")


def test_a_caller_without_a_share_is_served_as_before() -> None:
    """A process of the release before sends no share: no class rule applies and its replies are the old ones."""
    bucket = Bucket(rpm=600)
    bucket.chat()
    reply = bucket.run("ADMIT", kind="index", cost_r=1)
    assert len(reply) == 8
    assert "ua" not in bucket.state.fields
    ruled = bucket.run("ADMIT", kind="index", cost_r=1, share=700_000)
    assert ruled[-1] == 1


def test_one_large_call_after_another_uses_the_share_and_no_more() -> None:
    """Calls that each cost a tenth of a minute's tokens: the average is what the share says, not the threshold plus a call."""
    bucket, sent = Bucket(tpm=600_000), 0
    for i in range(6000):
        if i % 10 == 0:
            bucket.chat()
        sent += bucket.ask("index", 60_000) * 60_000
        bucket.now += S // 10
    assert 0.6 <= sent / (10 * 600_000) <= 0.78


def test_corrupted_class_fields_heal() -> None:
    bucket = Bucket(rpm=600)
    rng = random.Random(3)
    for _ in range(50):
        for name in ("ql", "iw", "cg", "ig", "ua", "n0", "n1", "nw", "ll", "la", "ur", "vr"):
            bucket.state.fields[name] = rng.choice(["nan", "-1", "1e400", "x", ""])
        bucket.ask("classify")
        bucket.now += S
    assert bucket.ask("index")
