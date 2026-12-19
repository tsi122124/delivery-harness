"""The one door every model call goes through: routing, prices, a budget and a kill switch.

routing.json names, per stage, the models to try in order and the reason for each. A call to a
paid model is checked before it is sent: its worst-case cost (the prompt's estimated tokens plus
max_output_tokens, at the listed price) must fit under the per-call limit and, added to what has
been spent and what other calls in flight have reserved, stay under stop_at_usd. A paid model
with no listed price is never called. The file workdir/MODELS_OFF stops every model call.

Every attempt, sent, refused or failed, is appended to workdir/model_calls.jsonl with its stage,
model, tokens and cost, never its prompt, because prompts can carry customer text. Spend is
read back from that file, so a restart does not reset the budget.
"""

import json
import logging
import math
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from harness.config import ROOT, load_env

log = logging.getLogger("models")

ROUTING_FILE = Path(__file__).with_name("routing.json")
SPEND_LOG = ROOT / "workdir" / "model_calls.jsonl"
KILL_SWITCH = ROOT / "workdir" / "MODELS_OFF"
TIMEOUT_S = 240
# Rough token estimate for the budget check. Real tokenizers average about 4 characters a token
# for English; 3 overestimates, which is the safe side for a check made before the call.
CHARS_PER_TOKEN = 3
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

Send = Callable[[str, dict[str, str], dict[str, Any]], dict[str, Any]]


class ModelRefused(Exception):
    """The gateway would not send this call: budget, kill switch, no price, no key or no model."""


class ModelUnavailable(Exception):
    """Every route for a stage was refused or failed."""


@dataclass(frozen=True)
class Route:
    provider: str
    model: str
    max_output_tokens: int
    reason: str


@dataclass(frozen=True)
class Reply:
    text: str
    provider: str
    model: str
    input_tokens: int
    output_tokens: int
    cost_usd: float
    response: dict[str, Any]


def post_json(url: str, headers: dict[str, str], body: dict[str, Any]) -> dict[str, Any]:
    request = urllib.request.Request(url, data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json", **headers})
    with urllib.request.urlopen(request, timeout=TIMEOUT_S) as response:
        return json.load(response)


def estimate_tokens(text: str) -> int:
    return math.ceil(len(text) / CHARS_PER_TOKEN)


class Gateway:
    def __init__(self, routing: dict[str, Any] | None = None, env: dict[str, str] | None = None,
                 spend_log: Path = SPEND_LOG, kill_switch: Path = KILL_SWITCH, send: Send = post_json):
        self.routing = routing if routing is not None else json.loads(ROUTING_FILE.read_text(encoding="utf-8"))
        self.env = env if env is not None else load_env()
        self.spend_log = spend_log
        self.kill_switch = kill_switch
        self.send = send
        self._lock = threading.Lock()
        self._reserved = 0.0

    def routes(self, stage: str) -> list[Route]:
        return [Route(r["provider"], r["model"], int(r["max_output_tokens"]), r["reason"])
                for r in self.routing["stages"].get(stage, [])]

    def spent_usd(self) -> float:
        if not self.spend_log.exists():
            return 0.0
        with self.spend_log.open(encoding="utf-8") as lines:
            return sum(json.loads(line).get("cost_usd", 0.0) for line in lines if line.strip())

    def worst_case_usd(self, route: Route, prompt: str) -> float:
        price = self.routing["prices_usd_per_million_tokens"][route.model]
        return (estimate_tokens(prompt) * price["input"] + route.max_output_tokens * price["output"]) / 1_000_000

    def cost_usd(self, route: Route, input_tokens: int, output_tokens: int) -> float:
        if not self._paid(route):
            return 0.0
        price = self.routing["prices_usd_per_million_tokens"][route.model]
        return (input_tokens * price["input"] + output_tokens * price["output"]) / 1_000_000

    def ask(self, stage: str, prompt: str, accept: Callable[[str], Any] = lambda text: text,
            json_mode: bool = False) -> tuple[Reply, Any]:
        """Try the stage's routes in order. Return the first reply that `accept` takes without a ValueError."""
        problems = []
        for route in self.routes(stage):
            try:
                reply = self._call(stage, route, prompt, json_mode)
                return reply, accept(reply.text)
            except ModelRefused as refusal:
                problems.append(f"{route.model or route.provider}: refused, {refusal}")
            except (urllib.error.URLError, TimeoutError, OSError, ValueError, KeyError, IndexError) as error:
                problems.append(f"{route.model}: failed, {error}")
            log.warning("model route skipped: %s", problems[-1])
        raise ModelUnavailable("; ".join(problems) or f"no routes for stage {stage}")

    def _paid(self, route: Route) -> bool:
        return bool(self.routing["providers"][route.provider]["paid"])

    def _check(self, route: Route, prompt: str) -> float:
        """Refuse the call or reserve its worst-case cost. Returns the amount reserved."""
        if self.kill_switch.exists():
            raise ModelRefused(f"kill switch {self.kill_switch.name} is on")
        if not route.model:
            raise ModelRefused("no model configured")
        provider = self.routing["providers"][route.provider]
        if not self.env.get(provider["key_env"]):
            raise ModelRefused(f"{provider['key_env']} is not set")
        if "base_url_env" in provider and not self.env.get(provider["base_url_env"]):
            raise ModelRefused(f"{provider['base_url_env']} is not set")
        if not self._paid(route):
            return 0.0
        if route.model not in self.routing["prices_usd_per_million_tokens"]:
            raise ModelRefused("paid model with no listed price")
        budget = self.routing["budget"]
        worst = self.worst_case_usd(route, prompt)
        if worst > budget["per_call_max_usd"]:
            raise ModelRefused(f"worst case {worst:.4f} USD is over the per-call limit")
        with self._lock:
            committed = self.spent_usd() + self._reserved
            if committed + worst > budget["stop_at_usd"]:
                raise ModelRefused(f"{committed:.4f} USD committed, {worst:.4f} more would pass "
                                   f"the {budget['stop_at_usd']} USD stop")
            self._reserved += worst
        return worst

    def _call(self, stage: str, route: Route, prompt: str, json_mode: bool) -> Reply:
        started = time.monotonic()
        try:
            reserved = self._check(route, prompt)
        except ModelRefused as refusal:
            self._record(stage, route, "refused", str(refusal), 0, 0, 0.0, started)
            raise
        try:
            response = self._send(route, prompt, json_mode)
            text, input_tokens, output_tokens = self._read(route, response)
        except Exception as error:
            # The provider may have charged for a call that failed on the way back, so a failed
            # paid call is booked at its worst case. Overcounting is safe, undercounting is not.
            self._record(stage, route, "failed", str(error)[:200], 0, 0, reserved, started)
            raise
        finally:
            with self._lock:
                self._reserved -= reserved
        cost = self.cost_usd(route, input_tokens, output_tokens)
        self._record(stage, route, "sent", "", input_tokens, output_tokens, cost, started)
        return Reply(text, route.provider, route.model, input_tokens, output_tokens, cost, response)

    def _send(self, route: Route, prompt: str, json_mode: bool) -> dict[str, Any]:
        provider = self.routing["providers"][route.provider]
        key = self.env[provider["key_env"]]
        if provider["kind"] == "gemini":
            config: dict[str, Any] = {"maxOutputTokens": route.max_output_tokens}
            if json_mode:
                config["responseMimeType"] = "application/json"
            return self.send(GEMINI_URL.format(model=route.model), {"x-goog-api-key": key},
                             {"contents": [{"role": "user", "parts": [{"text": prompt}]}],
                              "generationConfig": config})
        base_url = self.env[provider["base_url_env"]].rstrip("/")
        return self.send(f"{base_url}/chat/completions", {"Authorization": f"Bearer {key}"},
                         {"model": route.model, "max_tokens": route.max_output_tokens,
                          "messages": [{"role": "user", "content": prompt}]})

    def _read(self, route: Route, response: dict[str, Any]) -> tuple[str, int, int]:
        if self.routing["providers"][route.provider]["kind"] == "gemini":
            parts = response["candidates"][0]["content"]["parts"]
            text = "".join(part.get("text", "") for part in parts if not part.get("thought"))
            usage = response.get("usageMetadata", {})
            # Thinking tokens are billed as output.
            return (text, int(usage.get("promptTokenCount", 0)),
                    int(usage.get("candidatesTokenCount", 0)) + int(usage.get("thoughtsTokenCount", 0)))
        usage = response.get("usage", {})
        return (response["choices"][0]["message"]["content"] or "",
                int(usage.get("prompt_tokens", 0)), int(usage.get("completion_tokens", 0)))

    def _record(self, stage: str, route: Route, status: str, reason: str, input_tokens: int,
                output_tokens: int, cost: float, started: float) -> None:
        entry = {"time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "stage": stage,
                 "provider": route.provider, "model": route.model, "paid": self._paid(route),
                 "status": status, "reason": reason, "input_tokens": input_tokens,
                 "output_tokens": output_tokens, "cost_usd": round(cost, 6),
                 "seconds": round(time.monotonic() - started, 3)}
        self.spend_log.parent.mkdir(parents=True, exist_ok=True)
        with self._lock, self.spend_log.open("a", encoding="utf-8") as out:
            out.write(json.dumps(entry) + "\n")
