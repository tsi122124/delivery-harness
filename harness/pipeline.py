"""The order pipeline: what the harness does in the background after submit_order.

new_product: discover -> mold -> gate -> deploy v1 -> mark_build_complete -> live
change:      mold v(n+1) -> gate -> start beside the live version -> swap pointer -> report_change_live

Every stage writes a ledger row and moves the order's state, which order_status reports.
"""

import asyncio
import json
import logging
import os
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from harness import examiner, forge, supervised
from harness.builder import Builder
from harness.config import ROOT
from harness.apps import NO_APP, app_for_scenario
from harness.contract import is_real_world
from harness.mcp_util import ToolCallError
from harness.store import Store
from harness.world import ResilientWorld, World

log = logging.getLogger("pipeline")

PRODUCTS_DIR = ROOT / "workdir" / "products"
QUESTIONS_DIR = Path(__file__).resolve().parent / "questions"
QUESTION_BUDGET = 60
FIRST_VERSION = "1.0.0"
LIVE_WAIT_S = 300.0
LIVE_POLL_S = 2.0
FULL_GATE = ("tests",)
# A change order changes one app's behaviour, so its gate is that app's own tests. They
# are small, which keeps the gate at a few seconds instead of 20 to 30 s.
CHANGE_GATES = {
    "refund_desk": ("tests/test_engine.py",),
    "ask_refund": ("tests/test_ask_refund.py",),
}
# A supervised build waits for the coding harness, within the run's real-time build limit.
SUPERVISED_WAIT_S = 6 * 3600.0
# Recorded for a build file that does not name its builder (one written by a person-steered harness).
BUILDER_HARNESS = "claude-code"
BUILDER_MODEL = "claude-opus-5-5"
# How long to keep retrying mark_build_complete or report_change_live while the world is unreachable.
TELL_WORLD_FOR_S = 600.0
TELL_WORLD_FIRST_DELAY_S = 5.0
TELL_WORLD_MAX_DELAY_S = 60.0
# How long to keep retrying GitHub while opening a product's home, before it falls back to a local repo.
HOME_RETRY_FOR_S = 180.0
HOME_FIRST_DELAY_S = 5.0
HOME_MAX_DELAY_S = 60.0


def root_cause(error: BaseException) -> str:
    """The error inside any exception groups: anyio wraps a dropped connection two groups deep,
    and the group's own message says only 'unhandled errors in a TaskGroup'."""
    while isinstance(error, BaseExceptionGroup) and error.exceptions:
        error = error.exceptions[0]
    return f"{type(error).__name__}: {error}"


def git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=True).stdout.strip()


def next_version(current: str) -> str:
    """A change order bumps the minor version: 1.0.0 -> 1.1.0 -> 1.2.0."""
    major, minor, _patch = (int(part) for part in current.split("."))
    return f"{major}.{minor + 1}.0"


def plan_questions(product_id: str, people: list[dict[str, Any]], scenario_id: str = "") -> list[tuple[str, str]]:
    """The questions to ask, as (persona_id, question) pairs, within the budget.

    A product's own question file comes first (named after the product, or after the
    scenario when the client's name gives another slug). Then each person's suggested
    questions from view, then the generic fallback for anyone not covered.
    """
    planned: list[tuple[str, str]] = []
    present = {person["id"] for person in people}
    candidates = [QUESTIONS_DIR / f"{name}.json" for name in (product_id, scenario_id) if name]
    product_file = next((path for path in candidates if path.exists()), None)
    if product_file is not None:
        for persona_id, questions in json.loads(product_file.read_text(encoding="utf-8")).items():
            if persona_id in present:  # asking someone who is not in this world wastes the budget
                planned += [(persona_id, q) for q in questions]
    generic = json.loads((QUESTIONS_DIR / "default.json").read_text(encoding="utf-8"))
    asked_people = {persona_id for persona_id, _ in planned}
    for person in people:
        persona_id = person["id"]
        planned += [(persona_id, q) for q in person.get("suggested_questions", [])]
        if persona_id not in asked_people:
            planned += [(persona_id, q) for q in generic]

    unique = list(dict.fromkeys(planned))  # drops repeats, keeps the first-asked order
    return [(persona_id, q[:500]) for persona_id, q in unique][:QUESTION_BUDGET]


class Pipeline:
    def __init__(self, store: Store, products_dir: Path | None = None, github: forge.Forge | None = None,
                 builder: Builder | None = None) -> None:
        self.store = store
        self.products_dir = products_dir if products_dir is not None else PRODUCTS_DIR
        self.github = github  # None keeps a supervised product's repo local
        self.builder = builder  # None waits for a coding harness outside the process to write the files
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._builder_tasks: set[asyncio.Task[None]] = set()

    def _start_builder(self, work) -> None:
        """Run the builder beside the pipeline. They meet only through the product folder's files."""
        task = asyncio.create_task(work)
        self._builder_tasks.add(task)  # keep a reference until it finishes, or it can be garbage-collected
        task.add_done_callback(self._builder_tasks.discard)

    def start(self, order_id: str) -> None:
        """Run an order's pipeline once. A repeated submit_order never starts a second run."""
        if order_id in self._tasks:
            return
        order = self.store.get_order(order_id)
        if order is None or order["state"] != "queued":
            return
        self._tasks[order_id] = asyncio.create_task(self._run(order_id))

    @contextmanager
    def _stage(self, order: dict[str, Any], state: str, stage: str, note: str):
        """Move the order into a stage and write one ledger row for it, however it ends.

        The stage body may fill in the row's harness, model and commit_sha, for a stage
        that another harness ran (a supervised build) or that produced a commit.
        """
        self.store.update_order(order["order_id"], state=state, stage=stage, note=note)
        started = time.monotonic()
        row: dict[str, Any] = {}
        outcome = "failed"
        try:
            yield row
            outcome = "passed"
        finally:
            details = {"note": note, **row}  # a note the stage set itself replaces the default
            self.store.add_ledger_row(product_id=order["product_id"], order_id=order["order_id"], stage=stage,
                                      seconds=time.monotonic() - started, outcome=outcome, **details)

    async def _run(self, order_id: str) -> None:
        order = self.store.get_order(order_id)
        world = order["args"].get("world") or {}
        if not is_real_world(world):
            log.info("order %s has no real world (contract check), nothing to build", order_id)
            return
        try:
            # An order lasts many minutes, longer than one connection can be trusted to, so every
            # world call gets its own session and is retried if the network drops.
            client = ResilientWorld(world)
            if order["kind"] == "new_product":
                await self._build_new(order, client)
            else:
                await self._ship_change(order, client)
        except Exception as error:
            log.exception("order %s failed", order_id)
            self.store.update_order(order_id, state="failed", stage="error", note=root_cause(error)[:500])

    async def _build_new(self, order: dict[str, Any], world: World) -> None:
        product_dir = self.products_dir / order["product_id"]
        product_dir.mkdir(parents=True, exist_ok=True)

        with self._stage(order, "discovering", "discover", "Reading the brief and asking the client's people"):
            view = await world.call("view")
            (product_dir / "view.json").write_text(json.dumps(view, indent=2), encoding="utf-8")
            await self._save_world_reference(world, product_dir)
            app = app_for_scenario((view.get("scenario") or {}).get("id", ""))
            if app != NO_APP:
                conversation = await self._discover(order, world, view, product_dir)

        if app == NO_APP:
            await self._open_home(order, product_dir, FIRST_VERSION)
            if self.builder is not None:
                self._start_builder(self.builder.build_new(order, product_dir, FIRST_VERSION))
            with self._stage(order, "discovering", "questions", "Asking the coding harness's question rounds"):
                await self._supervised_discovery(order, world, product_dir)
            await self._release_supervised(order, world, product_dir, FIRST_VERSION)
            return

        with self._stage(order, "building", "mold", "Writing mold v1 from the order and the answers"):
            self._write_mold(order, product_dir, FIRST_VERSION, conversation, app)

        with self._stage(order, "testing", "gate", "Running the checks before release"):
            await self._run_gate(FULL_GATE)

        with self._stage(order, "deploying", "deploy", f"Pointing live traffic at version {FIRST_VERSION}"):
            self.store.set_live(order["product_id"], FIRST_VERSION, policy="v1", order_id=order["order_id"], app=app)
            release = {
                "product_id": order["product_id"],
                "version": FIRST_VERSION,
                "repo_url": git("remote", "get-url", "origin"),
                "commit_sha": git("rev-parse", "HEAD"),
                "notes": f"Version {FIRST_VERSION}, from mold-{FIRST_VERSION}.json",
            }
            await world.call("mark_build_complete", order_id=order["order_id"], release=release)

        self.store.update_order(order["order_id"], state="live", stage="live",
                                note=f"Version {FIRST_VERSION} is live", release=FIRST_VERSION)

    async def _wait_for_live(self, product_id: str) -> dict[str, Any]:
        """A change can arrive while the first version is still being built. Wait for it, within a limit."""
        give_up_at = time.monotonic() + LIVE_WAIT_S
        while (live := self.store.get_live(product_id)) is None:
            if time.monotonic() >= give_up_at:
                raise RuntimeError(f"change order for {product_id}, which never got a live version")
            await asyncio.sleep(LIVE_POLL_S)
        return live

    async def _ship_change(self, order: dict[str, Any], world: World) -> None:
        live = await self._wait_for_live(order["product_id"])
        version = next_version(live["version"])
        product_dir = self.products_dir / order["product_id"]
        if supervised.is_supervised(live["app"]):
            self._write_mold(order, product_dir, version, conversation=[], app=live["app"])
            await self._open_home(order, product_dir, version)
            if self.builder is not None:
                self._start_builder(self.builder.change(order, product_dir, version))
            await self._release_supervised(order, world, product_dir, version)
            return
        policy = f"v{int(live['policy'].lstrip('v')) + 1}"

        with self._stage(order, "building", "mold", f"Writing mold for version {version} from the change order"):
            self._write_mold(order, product_dir, version, conversation=[], app=live["app"])

        with self._stage(order, "testing", "gate", f"Running the policy checks on version {version}"):
            await self._run_gate(CHANGE_GATES.get(live["app"], FULL_GATE))

        with self._stage(order, "deploying", "switch", f"Switching live traffic from {live['version']} to {version}"):
            self.store.set_live(order["product_id"], version, policy=policy, order_id=order["order_id"], app=live["app"])
            await world.call("report_change_live", order_id=order["order_id"], version=version,
                             commit_sha=git("rev-parse", "HEAD"))

        self.store.update_order(order["order_id"], state="live", stage="live",
                                note=f"Version {version} is live", release=version)

    async def _supervised_discovery(self, order: dict[str, Any], world: World, product_dir: Path) -> None:
        """Ask the coding harness's question rounds until it hands over the first build.

        Each round is asked in order and answered into answers-<n>.json, so the builder can
        read the answers before writing the next round. The whole order stays within the
        question budget, however many rounds there are.
        """
        give_up_at = time.monotonic() + SUPERVISED_WAIT_S
        first_build = supervised.build_file(product_dir, FIRST_VERSION)
        stopped = product_dir / f"builder-stopped-{FIRST_VERSION}.txt"
        asked = 0
        while True:
            found = await supervised.wait_for(
                lambda: supervised.next_question_round(product_dir) or first_build.exists() or stopped.exists(),
                give_up_at, "a question round or the first build")
            if found is True:
                self._raise_if_stopped(stopped)
                return
            number, path = found
            planned = [(item["persona_id"], item["question"][:500])
                       for item in json.loads(path.read_text(encoding="utf-8"))]
            allowed = planned[:max(QUESTION_BUDGET - asked, 0)]
            answers = await self._ask(world, allowed, product_dir)
            asked += len(allowed)
            skipped = [{"persona_id": p, "question": q, "answer": "NOT ASKED: question budget used up"}
                       for p, q in planned[len(allowed):]]
            (product_dir / f"answers-{number}.json").write_text(json.dumps(answers + skipped, indent=2),
                                                                encoding="utf-8")

    async def _release_supervised(self, order: dict[str, Any], world: World, product_dir: Path, version: str) -> None:
        """Wait for the coding harness's build, gate it, release it and switch traffic to it.

        A build that fails its gate is set aside as rejected and the harness waits for the
        next one, so the builder can fix it while the order stays open.
        """
        give_up_at = time.monotonic() + SUPERVISED_WAIT_S
        path = supervised.build_file(product_dir, version)
        stopped = product_dir / f"builder-stopped-{version}.txt"
        home = forge.read_home(product_dir)
        attempt = 0
        while True:
            attempt += 1
            with self._stage(order, "building", "build", f"Coding harness building version {version}") as row:
                await supervised.wait_for(lambda: path.exists() or stopped.exists(), give_up_at, path.name)
                if not path.exists():
                    self._raise_if_stopped(stopped)
                build = supervised.read_build(path)
                row.update(harness=build.get("harness", BUILDER_HARNESS), model=build.get("model", BUILDER_MODEL),
                           tokens=int(build.get("tokens", 0)), cost_usd=float(build.get("cost_usd", 0.0)),
                           commit_sha=build["commit_sha"])
            release = supervised.extract_release(build, supervised.release_dir(product_dir, version) / f"try-{attempt}")
            if build.get("mold") and (release / build["mold"]).exists():
                (product_dir / f"mold-{version}.json").write_text((release / build["mold"]).read_text(encoding="utf-8"),
                                                                 encoding="utf-8")
            with self._stage(order, "testing", "examine", f"Examiner writing checks for version {version}") as row:
                checks_dir = await examiner.write_checks(release, build, product_dir / "checks" / version, row)
            try:
                with self._stage(order, "testing", "gate", f"Gating commit {build['commit_sha'][:12]}") as row:
                    row["commit_sha"] = build["commit_sha"]
                    if home is not None:
                        self._check_traceability(home, build, version)
                    await self._run_release_gate(release, build["package"], checks_dir, product_dir / "gates")
                (product_dir / f"accepted-{version}.json").write_text(
                    json.dumps({"commit_sha": build["commit_sha"], "attempt": attempt}), encoding="utf-8")
                break
            except RuntimeError as error:
                log.warning("build %s attempt %d rejected: %s", version, attempt, error)
                # The reason goes with the rejected build, so the builder can fix the cause. The build
                # file goes first, and the rejection appears whole, so the builder's next build can
                # never be deleted or met half-written.
                path.unlink()
                rejected = path.with_name(f"build-{version}.rejected-{attempt}.json")
                partial = rejected.with_name(rejected.name + ".partial")
                partial.write_text(json.dumps({**build, "rejected_because": str(error)[:4000]}, indent=2),
                                   encoding="utf-8")
                os.replace(partial, rejected)

        app = supervised.app_name(build["package"])
        switching = order["kind"] != "new_product"
        stage = "switch" if switching else "deploy"
        repo_url = (home or {}).get("repo_url") or build.get("repo_url", "")
        with self._stage(order, "deploying", stage, f"Pointing live traffic at version {version}") as row:
            row["commit_sha"] = build["commit_sha"]
            supervised.load_release(release, build["package"])  # health check: the release imports cleanly
            if home is not None and home.get("repo_url"):
                await self._push(home, build["commit_sha"], row)
            self.store.set_live(order["product_id"], version, policy=str(release), order_id=order["order_id"], app=app)
            if switching:
                await self._tell_world(world, "report_change_live", order_id=order["order_id"], version=version,
                                       commit_sha=build["commit_sha"])
            else:
                release_args = {"product_id": order["product_id"], "version": version, "repo_url": repo_url,
                                "commit_sha": build["commit_sha"], "notes": build.get("notes", f"Version {version}")}
                # The contract takes a URL or nothing for repo_url and refuses an empty string. A local-only
                # home has none, and in Larkspur run 01a29016-6a47-719d-8ce4-2b0b88db2e91 sending "" lost the order.
                await self._tell_world(world, "mark_build_complete", order_id=order["order_id"],
                                       release={key: value for key, value in release_args.items() if value})
        self.store.update_order(order["order_id"], state="live", stage="live",
                                note=f"Version {version} is live", release=version)
        if home is not None and self.github is not None and home.get("repo_url"):
            await self._close_issue(order, home, version, build["commit_sha"])

    async def _open_home(self, order: dict[str, Any], product_dir: Path, version: str) -> dict[str, Any]:
        """The product's repo and this version's issue, made by the harness's bot account.

        If GitHub cannot be reached, the product still gets a local repo, and the ledger says
        so, because a run that cannot build is worse than a repo that is pushed later.
        """
        run_id = order["args"].get("run_id", "")
        with self._stage(order, "building", "home", f"Opening the product's repo and its issue for {version}") as row:
            if self.github is None:
                row["note"] = "no GitHub bot token, the product repo stays local"
                return forge.open_local_home(product_dir, run_id)
            try:
                home, issue = await self._open_github_home(order, product_dir, version, run_id)
            except (RuntimeError, OSError, subprocess.CalledProcessError) as error:
                log.warning("GitHub home for %s failed: %s", order["product_id"], error)
                row["note"] = f"GitHub unavailable, the product repo stays local: {error}"[:300]
                return forge.read_home(product_dir) or forge.open_local_home(product_dir, run_id)
            row["note"] = f"{home['repo_url']} issue #{issue}"
            return home

    async def _open_github_home(self, order: dict[str, Any], product_dir: Path, version: str,
                                run_id: str) -> tuple[dict[str, Any], int]:
        """Open the product's repo and its issue on GitHub, retrying for HOME_RETRY_FOR_S.

        A home that falls back to local has no URL to report and nothing to push. In Larkspur run
        01a29016-6a47-719d-8ce4-2b0b88db2e91 one GitHub call timed out after the repo was made, and
        the run was lost for it. Retrying is safe: open_home finds a repo it made before and
        open_issue reuses the version's issue once it is recorded.
        """
        client = order["args"].get("client_name") or order["product_id"]
        kind = "Build" if order["kind"] == "new_product" else "Change to"
        body = (f"Order `{order['order_id']}` in Sim Hours run `{run_id}`.\n\n"
                f"Client's request:\n\n> {(order['args'].get('request_text') or '').strip()[:3000]}")
        give_up_at = time.monotonic() + HOME_RETRY_FOR_S
        delay = HOME_FIRST_DELAY_S
        while True:
            try:
                home = await asyncio.to_thread(self.github.open_home, product_dir, order["product_id"], run_id,
                                               f"{client}: built by the delivery harness in Sim Hours run {run_id}")
                issue = await asyncio.to_thread(self.github.open_issue, product_dir, home, version,
                                                f"{kind} version {version}", body)
                return home, issue
            except (RuntimeError, OSError, subprocess.CalledProcessError) as error:
                if time.monotonic() + delay > give_up_at:
                    raise
                log.warning("GitHub home for %s failed, retrying in %.0f s: %s", order["product_id"], delay, error)
                await asyncio.sleep(delay)
                delay = min(delay * 2, HOME_MAX_DELAY_S)

    @staticmethod
    async def _tell_world(world: World, tool: str, **args: Any) -> None:
        """Report a version live, and keep trying while the world cannot be reached.

        Losing this call loses a build that passed its gate, so a network failure is retried for
        TELL_WORLD_FOR_S, far past the world client's own half-minute of retries. In Larkspur run
        01a28f6c-e1c1-756b-8e2f-8d6d66b7717e Sim Hours answered HTTP 500 and refused connections
        for about 45 seconds, the client gave up, and the order failed with the build live.
        Retrying is safe: a repeat returns the first result, or is refused as already done,
        which means the first call landed, so it is logged, not turned into a failed order.
        A refusal of any other kind is the world's answer and is raised at once.
        """
        give_up_at = time.monotonic() + TELL_WORLD_FOR_S
        delay = TELL_WORLD_FIRST_DELAY_S
        while True:
            try:
                await world.call(tool, **args)
                return
            except ToolCallError as error:
                if "already" not in str(error).lower():
                    raise
                log.warning("%s was already recorded, a repeat after a dropped reply: %s", tool, error)
                return
            except Exception as error:
                if time.monotonic() + delay > give_up_at:
                    raise
                log.warning("%s could not reach the world, retrying in %.0f s: %s", tool, delay, root_cause(error))
                await asyncio.sleep(delay)
                delay = min(delay * 2, TELL_WORLD_MAX_DELAY_S)

    @staticmethod
    def _raise_if_stopped(stopped: Path) -> None:
        """A builder that gave up says why in this file. The order fails with that reason
        instead of waiting hours for a build that will not come."""
        if stopped.exists():
            raise supervised.BuildNotReady(f"the builder stopped: {stopped.read_text(encoding='utf-8')[:400]}")

    @staticmethod
    def _check_traceability(home: dict[str, Any], build: dict[str, Any], version: str) -> None:
        """A release must come from the product's home repo, and every new commit must name its issue and run."""
        if Path(build["repo"]).resolve() != Path(home["repo_dir"]).resolve():
            raise RuntimeError(f"build is from {build['repo']}, not the product's repo {home['repo_dir']}")
        problems = forge.traceability_problems(Path(home["repo_dir"]), build["commit_sha"],
                                               home["issues"].get(version), home["run_id"])
        if problems:
            raise RuntimeError("traceability: " + "; ".join(problems))

    async def _push(self, home: dict[str, Any], sha: str, row: dict[str, Any]) -> None:
        """Push the release commit before the world is told about it. A failed push does not stop the release:
        the commit is kept locally and can still be pushed, a lost run cannot be replayed."""
        try:
            await asyncio.to_thread(self.github.push, home, sha)
            row["note"] = f"pushed {sha[:12]} to {home['repo_url']}"
        except RuntimeError as error:
            log.error("release commit %s NOT PUSHED: %s", sha[:12], error)
            row["note"] = f"NOT PUSHED, push {sha[:12]} by hand: {error}"[:300]

    async def _close_issue(self, order: dict[str, Any], home: dict[str, Any], version: str, sha: str) -> None:
        comment = (f"Live as version {version} at commit {sha}.\n\nSim Hours run `{home['run_id']}`, "
                   f"order `{order['order_id']}`. Gated on the builder's tests and the examiner's checks.")
        try:
            await asyncio.to_thread(self.github.close_issue, home, version, comment)
        except (RuntimeError, OSError) as error:
            log.warning("could not close the issue for %s: %s", version, error)

    async def _run_release_gate(self, release: Path, package: str, checks_dir: Path | None, gates_dir: Path) -> None:
        """Run the builder's tests and the examiner's checks against one release.

        Examiner checks report only their id, rule and the names of the fields they got wrong
        (--tb=no), so the builder learns where a decision broke, never the examiner's expected answer.
        """
        env = {**os.environ, "PYTHONPATH": str(release), "NB_PACKAGE": package}
        runs = [("builder", [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(release / "tests")])]
        if checks_dir is not None:
            env["EXAMINER_CHECKS"] = str(checks_dir / "checks.json")
            env["EXAMINER_FIELDS"] = str(gates_dir / f"{release.parent.name}-{release.name}-fields.txt")
            runs.append(("examiner", [sys.executable, "-m", "pytest", "-q", "--tb=no", "-rf", "-p", "no:cacheprovider",
                                      str(Path(__file__).with_name("examiner_runner.py"))]))
        gates_dir.mkdir(parents=True, exist_ok=True)
        failures = []
        for name, command in runs:
            process = await asyncio.create_subprocess_exec(*command, cwd=release, env=env,
                                                           stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            output, _ = await process.communicate()
            text = output.decode(errors="replace")
            (gates_dir / f"{release.parent.name}-{release.name}-{name}.txt").write_text(text, encoding="utf-8")
            if process.returncode != 0:
                failures.append(f"{name}: {text[-600:]}")
        if failures:
            raise RuntimeError("gate failed: " + " | ".join(failures))

    async def _ask(self, world: World, planned: list[tuple[str, str]], product_dir: Path) -> list[dict[str, str]]:
        """Ask each question once and keep every answer with who gave it."""
        conversation: list[dict[str, str]] = []
        log_file = product_dir / "conversations.jsonl"
        for persona_id, question in planned:
            try:
                answer = json.dumps(await world.call("ask_person", persona_id=persona_id, question=question))
            except ToolCallError as error:
                # One unanswered question must not stop the build. It is kept, marked, and the mold
                # falls back to a default for anything it would have covered.
                log.warning("ask_person %s failed: %s", persona_id, error)
                answer = f"NO ANSWER: {error}"
            entry = {"persona_id": persona_id, "question": question, "answer": answer}
            conversation.append(entry)
            with log_file.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry) + "\n")
        return conversation

    async def _save_world_reference(self, world: World, product_dir: Path) -> None:
        """Keep the world's tool list (with schemas) and its policy pages beside the answers.

        Read-only calls. They show the real shape of every service before the app meets it,
        and a policy page newer than the brief. Missing them must not stop the build.
        """
        try:
            tools = await world.tools()
            (product_dir / "tools.json").write_text(json.dumps(tools, indent=2), encoding="utf-8")
            if "policy_list" in {tool["name"] for tool in tools}:
                pages = await world.call("policy_list")
                (product_dir / "policy-list.json").write_text(json.dumps(pages, indent=2), encoding="utf-8")
                listed = pages if isinstance(pages, list) else pages.get("pages", [])
                for page in listed:
                    page_id = page.get("page_id") or page.get("id")
                    content = await world.call("policy_read", page_id=page_id)
                    (product_dir / f"policy-{page_id}.json").write_text(json.dumps(content, indent=2), encoding="utf-8")
        except (ToolCallError, OSError, AttributeError, TypeError) as error:
            log.warning("could not save the world reference: %s", error)

    async def _discover(self, order: dict[str, Any], world: World, view: dict[str, Any], product_dir: Path) -> list[dict[str, str]]:
        """Ask the planned questions and keep every answer with who gave it."""
        scenario_id = (view.get("scenario") or {}).get("id", "")
        return await self._ask(world, plan_questions(order["product_id"], view.get("personas", []), scenario_id),
                               product_dir)

    def _write_mold(self, order: dict[str, Any], product_dir: Path, version: str, conversation: list[dict[str, str]],
                    app: str) -> None:
        args = order["args"]
        mold = {
            "product_id": order["product_id"],
            "version": version,
            "order_id": order["order_id"],
            "kind": order["kind"],
            "client_name": args.get("client_name"),
            "request_text": args.get("request_text"),
            "virtual_now": args.get("virtual_now"),
            "app": app,
            "answers": conversation,
        }
        product_dir.mkdir(parents=True, exist_ok=True)
        (product_dir / f"mold-{version}.json").write_text(json.dumps(mold, indent=2), encoding="utf-8")

    async def _run_gate(self, test_paths: tuple[str, ...]) -> None:
        """Release only if the given tests pass. Holdout checks join this gate later."""
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "pytest", "-q", *test_paths, cwd=ROOT,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        output, _ = await process.communicate()
        if process.returncode != 0:
            raise RuntimeError("gate failed: " + output.decode(errors="replace")[-400:])
