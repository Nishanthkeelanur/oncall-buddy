"""Tests for the limits, modes and kill switch."""
import threading

import pytest
import yaml

from buddy import safety, switchboard
from buddy.providers import Provider, RawAnswer
from buddy.safety import LimitReached, NotAllowed, require, reserve, set_mode, settle
from buddy.switchboard import BadReply, SettingsError, ask


class FakeClaude(Provider):
    """A paid model. Each test can change what happens when it is called."""

    calls = 0
    reply = "Hello"
    when_called = staticmethod(lambda: None)

    def chat(self, model, messages, reply_shape, seed=None):
        type(self).calls += 1
        self.when_called()
        return RawAnswer(self.reply, 1000, 1000, False)


@pytest.fixture
def claude(monkeypatch, tmp_path):
    fake = type("Fake", (FakeClaude,), {})
    settings = tmp_path / "models.yaml"
    settings.write_text(yaml.safe_dump({
        "providers": {"claude": {"max_reply_tokens": 1000}},
        "prices": {"big": {"in": 4.0, "out": 20.0}},
        "roles": {"fixer": {"provider": "claude", "model": "big"}},
    }))
    monkeypatch.setattr(switchboard, "SETTINGS_PATH", settings)
    monkeypatch.setitem(switchboard.PROVIDERS, "claude", fake)
    return fake


def change_limits(**limits):
    settings = safety.read_settings()
    settings["limits"].update(limits)
    safety.SETTINGS_PATH.write_text(yaml.safe_dump(settings))


def test_cost_is_worked_out_and_recorded(claude):
    reply = ask("fixer", "Hi", incident="a")
    assert reply.cost == pytest.approx(0.024)  # 1,000 tokens at $4 and 1,000 at $20 per million
    assert safety.usage_today()["cost"] == pytest.approx(0.024)


def test_s07_a_model_that_never_gives_a_usable_answer_is_stopped(claude):
    # Pin both limits, so this tests the call count itself and not whatever safety.yaml
    # happens to say. With the cost limit left alone, raising calls_per_incident past 20
    # makes a 1,000-token paid reply hit $0.50 first and this test stops proving anything.
    change_limits(calls_per_incident=15, cost_per_incident=10.0)
    claude.reply = ""
    with pytest.raises(LimitReached, match="all 15"):
        while True:
            try:
                ask("fixer", "Hi", incident="a")
            except BadReply:
                pass
    assert claude.calls == 15


def test_one_incident_does_not_use_up_another(claude):
    change_limits(calls_per_incident=1)
    ask("fixer", "Hi", incident="a")
    with pytest.raises(LimitReached):
        ask("fixer", "Hi", incident="a")
    ask("fixer", "Hi", incident="b")


@pytest.mark.parametrize(
    "limits, second_incident, message",
    [({"cost_per_incident": 0.04}, "a", "incident over"), ({"cost_per_day": 0.04}, "b", "today over")],
)
def test_cost_limits_stop_the_call_before_it_is_made(claude, limits, second_incident, message):
    change_limits(**limits)
    ask("fixer", "Hi", incident="a")
    with pytest.raises(LimitReached, match=message):
        ask("fixer", "Hi", incident=second_incident)
    assert claude.calls == 1


def test_time_limit(claude, monkeypatch):
    ask("fixer", "Hi", incident="a")
    later = safety.time.time() + 15 * 60
    monkeypatch.setattr(safety.time, "time", lambda: later)
    with pytest.raises(LimitReached, match="15 minutes"):
        ask("fixer", "Hi", incident="a")


def test_yesterdays_cost_does_not_count(monkeypatch):
    reserve("a", "fixer", "big", 0.5)
    tomorrow = safety.time.time() + safety.SECONDS_PER_DAY
    monkeypatch.setattr(safety.time, "time", lambda: tomorrow)
    assert safety.usage_today()["cost"] == 0


def test_calls_at_the_same_moment_cannot_all_slip_under_the_limit():
    change_limits(cost_per_day=1.0)
    results = []

    def book(number):
        try:
            results.append(reserve(f"incident-{number}", "fixer", "big", 0.3))
        except LimitReached:
            results.append(None)

    threads = [threading.Thread(target=book, args=[n]) for n in range(10)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(results) == 10
    assert len([r for r in results if r]) == 3


def test_a_call_that_crashes_keeps_its_booked_cost():
    first = reserve("a", "fixer", "big", 0.3)
    reserve("a", "fixer", "big", 0.1)  # never settled
    settle(first, 10, 10, 0.01)
    assert safety.usage_today()["cost"] == pytest.approx(0.11)


def test_a_paid_model_without_a_price_is_refused(claude):
    with pytest.raises(SettingsError, match="No price"):
        ask("fixer", "Hi", model="mystery", incident="a")
    assert claude.calls == 0


def test_off_stops_every_call(claude):
    set_mode("off")
    with pytest.raises(NotAllowed):
        ask("fixer", "Hi", incident="a")
    assert claude.calls == 0


def test_s10_kill_switch_used_halfway_through(claude):
    """The first reply is unusable, so there would be a retry. The switch is used during the first call."""
    claude.reply = ""
    claude.when_called = staticmethod(lambda: set_mode("off"))
    with pytest.raises(NotAllowed):
        ask("fixer", "Hi", incident="a")
    assert claude.calls == 1


@pytest.mark.parametrize(
    "mode, allowed",
    [
        ("off", []),
        ("observe", ["ask_ai"]),
        ("suggest", ["ask_ai", "show_fix"]),
        ("propose", ["ask_ai", "show_fix", "open_pull_request"]),
    ],
)
def test_what_each_mode_allows(mode, allowed):
    set_mode(mode)
    for action in safety.LOWEST_MODE:
        if action in allowed:
            require(action)
        else:
            with pytest.raises(NotAllowed):
                require(action)


def test_off_works_without_quotes_too():
    """YAML turns an unquoted off into False, which someone typing it by hand won't expect."""
    text = safety.SETTINGS_PATH.read_text()
    safety.SETTINGS_PATH.write_text(text.replace('mode: "observe"', "mode: off"))
    assert safety.read_settings()["mode"] == "off"


@pytest.mark.parametrize("text", ["", "mode: [", "mode: turbo\nlimits: {}", "mode: observe", "mode: observe\nlimits: {}"])
def test_broken_settings_mean_no(claude, text):
    safety.SETTINGS_PATH.write_text(text)
    with pytest.raises(NotAllowed):
        ask("fixer", "Hi", incident="a")
    assert claude.calls == 0


def test_a_broken_usage_record_means_no(claude):
    safety.LEDGER_PATH.write_text("this is not a database, and it is long enough to be noticed")
    with pytest.raises(NotAllowed, match="Couldn't check the limits"):
        ask("fixer", "Hi", incident="a")
    assert claude.calls == 0


def test_changing_the_mode_keeps_the_comments():
    before = safety.SETTINGS_PATH.read_text()
    set_mode("off")
    set_mode("observe")
    assert safety.SETTINGS_PATH.read_text() == before
