"""The one door every model call goes through: routing, prices, a budget and a kill switch.

routing.json names, per stage, the models to try in order and the reason for each. A call to a
paid model is checked before it is sent: its worst-case cost (the prompt's estimated tokens plus
max_output_tokens, at the listed price) must fit under the per-call limit and, added to what has
been spent and what other calls in flight have reserved, stay under stop_at_usd for the budget
week and under per_run_max_usd for the run. If the provider can report what is left on the key
(key_url), that is checked too, so spending outside this gateway is also seen. A paid model with
no listed price is never called. The file workdir/MODELS_OFF stops every model call.

Every attempt, sent, refused or failed, is appended to workdir/model_calls.jsonl with its stage,
run, model, tokens and cost, never its prompt, because prompts can carry customer text. Spend is
read back from that file, so a restart does not reset the budget. When the provider reports what
a call was charged, that figure is booked; otherwise tokens are priced from routing.json.
"""

import json
import logging
import math
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from harness.config import ROOT, load_env

log = logging.getLogger("models")

ROUTING_FILE = Path(__file__).with_name("routing.json")
SPEND_LOG = ROOT / "workdir" / "model_calls.jsonl"
KILL_SWITCH = ROOT / "workdir" / "MODELS_OFF"
# A whole app in one reply can take minutes to stream. A call cut off here is still charged, and
# is booked at its worst case.
TIMEOUT_S = 600
# Rough token estimate for the budget check. Real tokenizers average about 4 characters a token
# for English; 3 overestimates, which is the safe side for a check made before the call.
CHARS_PER_TOKEN = 3
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

Send = Callable[[str, dict[str, str], dict[str, Any]], dict[str, Any]]
Fetch = Callable[[str, dict[str, str]], dict[str, Any]]
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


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
    extra: tuple[tuple[str, Any], ...] = ()  # request fields for this route only, such as reasoning effort


@dataclass(frozen=True)
class Reply:
    text: str
    provider: str
    model: str
    input_tokens: int
    output_tokens: int
    cost_usd: float
    cost_source: str
    response: dict[str, Any]


def post_json(url: str, headers: dict[str, str], body: dict[str, Any]) -> dict[str, Any]:
    request = urllib.request.Request(url, data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json", **headers})
    with urllib.request.urlopen(request, timeout=TIMEOUT_S) as response:
        return json.load(response)


def get_json(url: str, headers: dict[str, str]) -> dict[str, Any]:
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30) as response:
        return json.load(response)


def estimate_tokens(text: str) -> int:
    return math.ceil(len(text) / CHARS_PER_TOKEN)


def week_start(now: datetime, reset: str) -> datetime:
    """The most recent weekly reset at or before `now`. `reset` reads like "Mon 00:00" (UTC)."""
    day, clock = reset.split()
    hour, minute = (int(part) for part in clock.split(":"))
    start = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    start -= timedelta(days=(now.weekday() - WEEKDAYS.index(day)) % 7)
    return start if start <= now else start - timedelta(days=7)


class Gateway:
    def __init__(self, routing: dict[str, Any] | None = None, env: dict[str, str] | None = None,
                 spend_log: Path = SPEND_LOG, kill_switch: Path = KILL_SWITCH, send: Send = post_json,
                 fetch: Fetch = get_json, now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        self.routing = routing if routing is not None else json.loads(ROUTING_FILE.read_text(encoding="utf-8"))
        self.env = env if env is not None else load_env()
        self.spend_log = spend_log
        self.kill_switch = kill_switch
        self.send = send
        self.fetch = fetch
        self.now = now
        self._lock = threading.Lock()
        self._reserved = 0.0

    def routes(self, stage: str) -> list[Route]:
        return [Route(r["provider"], r["model"], int(r["max_output_tokens"]), r["reason"],
                      tuple(r.get("request", {}).items()))
                for r in self.routing["stages"].get(stage, [])]

    def spent_usd(self, run: str | None = None) -> float:
        """Spend booked in the current budget week, for one run if `run` is given.

        A line with no time is counted whatever its week: when in doubt, count it.
        """
        if not self.spend_log.exists():
            return 0.0
        reset = self.routing["budget"].get("weekly_reset_utc")
        since = week_start(self.now(), reset).strftime("%Y-%m-%dT%H:%M:%SZ") if reset else ""
        total = 0.0
        with self.spend_log.open(encoding="utf-8") as lines:
            for line in lines:
                if not line.strip():
                    continue
                entry = json.loads(line)
                if entry.get("time", since) < since or (run is not None and entry.get("run") != run):
                    continue
                total += entry.get("cost_usd", 0.0)
        return total

    def worst_case_usd(self, route: Route, prompt: str) -> float:
        price = self.routing["prices_usd_per_million_tokens"][route.model]
        return (estimate_tokens(prompt) * price["input"] + route.max_output_tokens * price["output"]) / 1_000_000

    def cost_usd(self, route: Route, input_tokens: int, output_tokens: int) -> float:
        if not self._paid(route):
            return 0.0
        price = self.routing["prices_usd_per_million_tokens"][route.model]
        return (input_tokens * price["input"] + output_tokens * price["output"]) / 1_000_000

    def ask(self, stage: str, prompt: str, accept: Callable[[str], Any] = lambda text: text,
            json_mode: bool = False, run: str | None = None) -> tuple[Reply, Any]:
        """Try the stage's routes in order. Return the first reply that `accept` takes without a ValueError.

        `run` tags the call so its spend counts against per_run_max_usd for that run.
        """
        problems = []
        for route in self.routes(stage):
            try:
                reply = self._call(stage, route, prompt, json_mode, run)
                return reply, accept(reply.text)
            except ModelRefused as refusal:
                problems.append(f"{route.model or route.provider}: refused, {refusal}")
            except (urllib.error.URLError, TimeoutError, OSError, ValueError, KeyError, IndexError) as error:
                problems.append(f"{route.model}: failed, {error}")
            log.warning("model route skipped: %s", problems[-1])
        raise ModelUnavailable("; ".join(problems) or f"no routes for stage {stage}")

    def _paid(self, route: Route) -> bool:
        return bool(self.routing["providers"][route.provider]["paid"])

    def _base_url(self, provider: dict[str, Any]) -> str:
        return (provider.get("base_url") or self.env.get(provider.get("base_url_env", ""), "")).rstrip("/")

    def _key_remaining_usd(self, provider: dict[str, Any]) -> float | None:
        """What the provider says is left on the key, or None if the key has no limit.

        Refuses when the provider cannot be asked: a limit nobody can read is treated as spent.
        """
        try:
            data = self.fetch(provider["key_url"], {"Authorization": f"Bearer {self.env[provider['key_env']]}"})
            remaining = data["data"]["limit_remaining"]
        except (urllib.error.URLError, TimeoutError, OSError, ValueError, KeyError, TypeError) as error:
            raise ModelRefused(f"could not read the key's remaining limit: {error}") from error
        return None if remaining is None else float(remaining)

    def _check(self, route: Route, prompt: str, run: str | None) -> tuple[float, float | None]:
        """Refuse the call or reserve its worst-case cost.

        Returns the amount reserved and, when the provider reports it, what was left on the key.
        """
        if self.kill_switch.exists():
            raise ModelRefused(f"kill switch {self.kill_switch.name} is on")
        if not route.model:
            raise ModelRefused("no model configured")
        provider = self.routing["providers"][route.provider]
        if not self.env.get(provider["key_env"]):
            raise ModelRefused(f"{provider['key_env']} is not set")
        if provider["kind"] == "openai" and not self._base_url(provider):
            raise ModelRefused(f"{provider.get('base_url_env', 'base_url')} is not set")
        if not self._paid(route):
            return 0.0, None
        if route.model not in self.routing["prices_usd_per_million_tokens"]:
            raise ModelRefused("paid model with no listed price")
        budget = self.routing["budget"]
        worst = self.worst_case_usd(route, prompt)
        if worst > budget["per_call_max_usd"]:
            raise ModelRefused(f"worst case {worst:.4f} USD is over the per-call limit")
        key_left = self._key_remaining_usd(provider) if provider.get("key_url") else None
        with self._lock:
            committed = self.spent_usd() + self._reserved
            if committed + worst > budget["stop_at_usd"]:
                raise ModelRefused(f"{committed:.4f} USD committed, {worst:.4f} more would pass "
                                   f"the {budget['stop_at_usd']} USD stop")
            # Reservations from every run count here, which can only overstate this run's spend.
            run_limit = budget.get("per_run_max_usd")
            if run is not None and run_limit is not None:
                run_committed = self.spent_usd(run) + self._reserved
                if run_committed + worst > run_limit:
                    raise ModelRefused(f"run {run} has {run_committed:.4f} USD committed, {worst:.4f} "
                                       f"more would pass the {run_limit} USD per-run limit")
            if key_left is not None and key_left - self._reserved < worst:
                raise ModelRefused(f"the provider reports {key_left:.4f} USD left on the key, "
                                   f"{worst:.4f} needed")
            self._reserved += worst
        return worst, key_left

    def _call(self, stage: str, route: Route, prompt: str, json_mode: bool, run: str | None) -> Reply:
        started = time.monotonic()
        try:
            reserved, key_left = self._check(route, prompt, run)
        except ModelRefused as refusal:
            self._record(stage, run, route, "refused", str(refusal), 0, 0, 0.0, "none", None, started)
            raise
        try:
            response = self._send(route, prompt, json_mode)
            text, input_tokens, output_tokens, charged = self._read(route, response)
        except Exception as error:
            # The provider may have charged for a call that failed on the way back, so a failed
            # paid call is booked at its worst case. Overcounting is safe, undercounting is not.
            self._record(stage, run, route, "failed", str(error)[:200], 0, 0, reserved,
                         "worst_case" if reserved else "none", key_left, started)
            raise
        finally:
            with self._lock:
                self._reserved -= reserved
        if charged is not None:
            cost, source = charged, "provider"
        else:
            cost, source = self.cost_usd(route, input_tokens, output_tokens), "price_list"
        self._record(stage, run, route, "sent", "", input_tokens, output_tokens, cost, source, key_left, started)
        return Reply(text, route.provider, route.model, input_tokens, output_tokens, cost, source, response)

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
        return self.send(f"{self._base_url(provider)}/chat/completions", {"Authorization": f"Bearer {key}"},
                         {**dict(route.extra), "model": route.model, "max_tokens": route.max_output_tokens,
                          "messages": [{"role": "user", "content": prompt}]})

    def _read(self, route: Route, response: dict[str, Any]) -> tuple[str, int, int, float | None]:
        """Text, input tokens, output tokens, and what the provider says it charged, if it says."""
        if self.routing["providers"][route.provider]["kind"] == "gemini":
            parts = response["candidates"][0]["content"]["parts"]
            text = "".join(part.get("text", "") for part in parts if not part.get("thought"))
            usage = response.get("usageMetadata", {})
            # Thinking tokens are billed as output.
            return (text, int(usage.get("promptTokenCount", 0)),
                    int(usage.get("candidatesTokenCount", 0)) + int(usage.get("thoughtsTokenCount", 0)), None)
        usage = response.get("usage", {})
        # OpenRouter reports the amount charged in usage.cost (USD). Other servers may not.
        charged = usage.get("cost")
        return (response["choices"][0]["message"]["content"] or "",
                int(usage.get("prompt_tokens", 0)), int(usage.get("completion_tokens", 0)),
                None if charged is None else float(charged))

    def _record(self, stage: str, run: str | None, route: Route, status: str, reason: str,
                input_tokens: int, output_tokens: int, cost: float, cost_source: str,
                key_left: float | None, started: float) -> None:
        entry = {"time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "stage": stage, "run": run,
                 "provider": route.provider, "model": route.model, "paid": self._paid(route),
                 "status": status, "reason": reason, "input_tokens": input_tokens,
                 "output_tokens": output_tokens, "cost_usd": round(cost, 9), "cost_source": cost_source,
                 "provider_left_usd": key_left, "seconds": round(time.monotonic() - started, 3)}
        self.spend_log.parent.mkdir(parents=True, exist_ok=True)
        with self._lock, self.spend_log.open("a", encoding="utf-8") as out:
            out.write(json.dumps(entry) + "\n")
