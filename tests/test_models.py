"""The model gateway: routing order, fail-closed prices, the budget stop and the kill switch."""

import json
import threading

import pytest

from harness import models
from harness.models import Gateway, ModelUnavailable

PRICE = {"input": 1.0, "output": 10.0}  # USD per million tokens


def routing(prices=None, stop_at=2.8, per_call=0.1, paid_max_tokens=1000):
    return {
        "budget": {"paid_cap_usd": 3.0, "stop_at_usd": stop_at, "per_call_max_usd": per_call},
        "providers": {
            "gemini": {"kind": "gemini", "key_env": "GEMINI_API_KEY", "paid": False},
            "team": {"kind": "openai", "key_env": "TEAM_KEY", "base_url_env": "TEAM_URL", "paid": True},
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


def openai_reply(text, prompt_tokens=1000, output_tokens=2000):
    return {"choices": [{"message": {"content": text}}],
            "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": output_tokens}}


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


def gateway(tmp_path, send, **routing_args):
    return Gateway(routing(**routing_args), dict(ENV), tmp_path / "calls.jsonl", tmp_path / "MODELS_OFF", send)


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
    assert gate.spent_usd() == pytest.approx(0.021)
    assert [entry["status"] for entry in logged(tmp_path)] == ["failed", "sent"]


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
