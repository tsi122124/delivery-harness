"""The model gateway: routing order, fail-closed prices, the budget stops, the provider's own
limit, booked costs and the kill switch."""

import json
import threading
import urllib.error
from datetime import datetime, timezone

import pytest

from harness import models
from harness.models import Gateway, ModelUnavailable, week_start

PRICE = {"input": 1.0, "output": 10.0}  # USD per million tokens
SATURDAY = datetime(2026, 12, 19, 10, 0, tzinfo=timezone.utc)


def routing(prices=None, stop_at=2.8, per_call=0.1, paid_max_tokens=1000, per_run=None, key_url=None):
    team = {"kind": "openai", "key_env": "TEAM_KEY", "base_url_env": "TEAM_URL", "paid": True}
    if key_url:
        team["key_url"] = key_url
    budget = {"paid_cap_usd": 3.0, "weekly_reset_utc": "Mon 00:00", "stop_at_usd": stop_at,
              "per_call_max_usd": per_call}
    if per_run is not None:
        budget["per_run_max_usd"] = per_run
    return {
        "budget": budget,
        "providers": {
            "gemini": {"kind": "gemini", "key_env": "GEMINI_API_KEY", "paid": False},
            "team": team,
        },
        "prices_usd_per_million_tokens": {"paid-model": PRICE} if prices is None else prices,
        "stages": {"examine": [
            {"provider": "gemini", "model": "free-model", "max_output_tokens": 500, "reason": "free first"},
            {"provider": "team", "model": "paid-model", "max_output_tokens": paid_max_tokens, "reason": "fallback"},
        ]},
    }


ENV = {"GEMINI_API_KEY": "g", "TEAM_KEY": "t", "TEAM_URL": "https://team.example/v1"}


def gemini_reply(text, prompt_tokens=10, output_tokens=5):
    return {"candidates": [{"content": {"parts": [{"text": text}]}}],
            "usageMetadata": {"promptTokenCount": prompt_tokens, "candidatesTokenCount": output_tokens}}


def openai_reply(text, prompt_tokens=1000, output_tokens=2000, charged=None):
    usage = {"prompt_tokens": prompt_tokens, "completion_tokens": output_tokens}
    if charged is not None:
        usage["cost"] = charged
    return {"choices": [{"message": {"content": text}}], "usage": usage}


def key_reports(limit_remaining):
    """A stand-in for the provider's GET /key that records each request."""
    def fetch(url, headers):
        fetch.calls.append(url)
        if isinstance(limit_remaining, Exception):
            raise limit_remaining
        return {"data": {"limit": 3, "limit_remaining": limit_remaining}}
    fetch.calls = []
    return fetch


class FakeProviders:
    """Answers like Gemini or an OpenAI-compatible server, or fails the way a provider can."""

    def __init__(self, gemini=None, team=None):
        self.gemini, self.team, self.calls = gemini, team, []

    def __call__(self, url, headers, body):
        self.calls.append(url)
        answer = self.gemini if "googleapis" in url else self.team
        if isinstance(answer, Exception):
            raise answer
        if answer is None:
            raise AssertionError(f"unexpected call to {url}")
        return answer


def gateway(tmp_path, send, fetch=None, now=SATURDAY, **routing_args):
    return Gateway(routing(**routing_args), dict(ENV), tmp_path / "calls.jsonl", tmp_path / "MODELS_OFF", send,
                   fetch or key_reports(None), lambda: now)


def spend_before(tmp_path, *entries):
    with (tmp_path / "calls.jsonl").open("a") as out:
        for entry in entries:
            out.write(json.dumps(entry) + "\n")


def logged(tmp_path):
    return [json.loads(line) for line in (tmp_path / "calls.jsonl").read_text().splitlines()]


def test_free_route_answers_first_and_costs_nothing(tmp_path):
    send = FakeProviders(gemini=gemini_reply("ok"))
    reply, text = gateway(tmp_path, send).ask("examine", "prompt")
    assert (reply.model, text, reply.cost_usd) == ("free-model", "ok", 0.0)
    assert len(send.calls) == 1
    assert logged(tmp_path)[0]["status"] == "sent"


def test_falls_back_to_paid_and_books_the_real_cost(tmp_path):
    send = FakeProviders(gemini=TimeoutError("quota"), team=openai_reply("ok", 1000, 2000))
    gate = gateway(tmp_path, send)
    reply, _ = gate.ask("examine", "prompt")
    assert reply.model == "paid-model"
    assert reply.cost_usd == pytest.approx((1000 * 1.0 + 2000 * 10.0) / 1e6)
    assert reply.cost_source == "price_list"
    assert gate.spent_usd() == pytest.approx(0.021)
    assert [entry["status"] for entry in logged(tmp_path)] == ["failed", "sent"]


def test_the_providers_own_charge_is_booked_over_the_price_list(tmp_path):
    send = FakeProviders(gemini=TimeoutError("down"), team=openai_reply("ok", 1000, 2000, charged=0.0137))
    gate = gateway(tmp_path, send)
    reply, _ = gate.ask("examine", "prompt", run="run-1")
    assert (reply.cost_usd, reply.cost_source) == (0.0137, "provider")
    sent = logged(tmp_path)[-1]
    assert (sent["cost_usd"], sent["cost_source"], sent["run"]) == (0.0137, "provider", "run-1")
    assert "prompt" not in json.dumps(sent)


def test_the_providers_remaining_limit_can_refuse_a_call(tmp_path):
    fetch = key_reports(0.005)  # less than the 0.0101 USD worst case
    send = FakeProviders(gemini=TimeoutError("down"), team=openai_reply("ok"))
    with pytest.raises(ModelUnavailable, match="0.0050 USD left on the key"):
        gateway(tmp_path, send, fetch, key_url="https://team.example/v1/key").ask("examine", "prompt")
    assert fetch.calls == ["https://team.example/v1/key"]
    assert not any("team.example/v1/chat" in url for url in send.calls)


def test_a_limit_nobody_can_read_is_treated_as_spent(tmp_path):
    fetch = key_reports(urllib.error.URLError("no route"))
    send = FakeProviders(gemini=TimeoutError("down"), team=openai_reply("ok"))
    with pytest.raises(ModelUnavailable, match="could not read the key's remaining limit"):
        gateway(tmp_path, send, fetch, key_url="https://team.example/v1/key").ask("examine", "prompt")
    assert not any("chat/completions" in url for url in send.calls)


def test_enough_left_on_the_key_lets_the_call_through_and_logs_it(tmp_path):
    send = FakeProviders(gemini=TimeoutError("down"), team=openai_reply("ok", charged=0.002))
    gate = gateway(tmp_path, send, key_reports(2.5), key_url="https://team.example/v1/key")
    assert gate.ask("examine", "prompt")[0].model == "paid-model"
    assert logged(tmp_path)[-1]["provider_left_usd"] == 2.5


def test_the_per_run_limit_stops_one_run_and_not_another(tmp_path):
    spend_before(tmp_path, {"time": "2026-12-19T09:00:00Z", "run": "run-1", "cost_usd": 0.245})
    send = FakeProviders(gemini=TimeoutError("down"), team=openai_reply("ok", 1, 1))
    gate = gateway(tmp_path, send, per_run=0.25)
    with pytest.raises(ModelUnavailable, match="per-run limit"):
        gate.ask("examine", "prompt", run="run-1")
    assert gate.ask("examine", "prompt", run="run-2")[0].model == "paid-model"


def test_spend_from_before_the_weekly_reset_does_not_count(tmp_path):
    spend_before(tmp_path,
                 {"time": "2026-12-13T23:59:59Z", "cost_usd": 2.7},   # Sunday, last week
                 {"time": "2026-12-14T00:00:00Z", "cost_usd": 0.1})   # Monday, this week
    gate = gateway(tmp_path, FakeProviders())
    assert gate.spent_usd() == pytest.approx(0.1)


@pytest.mark.parametrize("now, expected", [
    (datetime(2026, 12, 19, 10, 0, tzinfo=timezone.utc), datetime(2026, 12, 14, 0, 0, tzinfo=timezone.utc)),
    (datetime(2026, 12, 21, 0, 0, tzinfo=timezone.utc), datetime(2026, 12, 21, 0, 0, tzinfo=timezone.utc)),
    (datetime(2026, 12, 20, 23, 59, tzinfo=timezone.utc), datetime(2026, 12, 14, 0, 0, tzinfo=timezone.utc)),
])
def test_the_budget_week_starts_monday_midnight_utc(now, expected):
    assert week_start(now, "Mon 00:00") == expected


def test_a_reply_the_caller_rejects_moves_to_the_next_route(tmp_path):
    send = FakeProviders(gemini=gemini_reply("not json"), team=openai_reply("[1]"))

    def parse(text):
        return json.loads(text)

    reply, value = gateway(tmp_path, send).ask("examine", "prompt", parse)
    assert (reply.model, value) == ("paid-model", [1])


def test_a_paid_model_without_a_price_is_never_called(tmp_path):
    send = FakeProviders(gemini=TimeoutError("down"), team=openai_reply("ok"))
    with pytest.raises(ModelUnavailable, match="no listed price"):
        gateway(tmp_path, send, prices={}).ask("examine", "prompt")
    assert all("googleapis" in url for url in send.calls)


def test_the_budget_stop_refuses_before_sending(tmp_path):
    send = FakeProviders(gemini=TimeoutError("down"), team=openai_reply("ok"))
    (tmp_path / "calls.jsonl").write_text(json.dumps({"cost_usd": 2.795}) + "\n")
    with pytest.raises(ModelUnavailable, match="2.8 USD stop"):
        gateway(tmp_path, send).ask("examine", "prompt")
    assert not any("team.example" in url for url in send.calls)


def test_one_call_over_the_per_call_limit_is_refused(tmp_path):
    send = FakeProviders(gemini=TimeoutError("down"), team=openai_reply("ok"))
    with pytest.raises(ModelUnavailable, match="per-call limit"):
        gateway(tmp_path, send, paid_max_tokens=20_000).ask("examine", "prompt")  # 0.2 USD worst case


def test_the_kill_switch_stops_every_call(tmp_path):
    send = FakeProviders(gemini=gemini_reply("ok"), team=openai_reply("ok"))
    (tmp_path / "MODELS_OFF").touch()
    with pytest.raises(ModelUnavailable, match="kill switch"):
        gateway(tmp_path, send).ask("examine", "prompt")
    assert send.calls == []


def test_a_missing_key_is_a_refusal_not_a_call(tmp_path):
    send = FakeProviders(gemini=gemini_reply("ok"))
    gate = gateway(tmp_path, send)
    del gate.env["GEMINI_API_KEY"], gate.env["TEAM_URL"]
    with pytest.raises(ModelUnavailable, match="is not set"):
        gate.ask("examine", "prompt")
    assert send.calls == []


def test_a_failed_paid_call_is_booked_at_its_worst_case(tmp_path):
    send = FakeProviders(gemini=TimeoutError("down"), team=TimeoutError("lost on the way back"))
    gate = gateway(tmp_path, send)
    with pytest.raises(ModelUnavailable):
        gate.ask("examine", "x" * 300)
    worst = (100 * 1.0 + 1000 * 10.0) / 1e6
    assert gate.spent_usd() == pytest.approx(worst)


def test_calls_in_flight_cannot_overspend_together(tmp_path):
    # Each call's worst case is about 0.0101 USD and the stop leaves room for two.
    release = threading.Event()

    def slow_team(url, headers, body):
        if "googleapis" in url:
            raise TimeoutError("down")
        release.wait(5)
        return openai_reply("ok", 1, 1)

    gate = gateway(tmp_path, slow_team, stop_at=0.025)
    outcomes = []

    def worker():
        try:
            outcomes.append(gate.ask("examine", "prompt")[0].model)
        except ModelUnavailable:
            outcomes.append("refused")

    threads = [threading.Thread(target=worker) for _ in range(3)]
    for thread in threads:
        thread.start()
    for _ in range(100):
        if outcomes:
            break
        threading.Event().wait(0.02)
    release.set()
    for thread in threads:
        thread.join()
    assert sorted(outcomes) == ["paid-model", "paid-model", "refused"]


def test_the_shipped_routing_file_is_fail_closed():
    shipped = json.loads(models.ROUTING_FILE.read_text(encoding="utf-8"))
    assert shipped["budget"]["stop_at_usd"] < shipped["budget"]["paid_cap_usd"]
    for stage in shipped["stages"].values():
        for route in stage:
            assert route["reason"]
            if shipped["providers"][route["provider"]]["paid"] and route["model"]:
                assert route["model"] in shipped["prices_usd_per_million_tokens"]
    for provider in shipped["providers"].values():
        if provider["paid"]:
            assert provider.get("key_url"), "a paid provider must be asked what is left on the key"
    for change in shipped["changes"]:
        assert change["reason"] and change["measured_effect"]
