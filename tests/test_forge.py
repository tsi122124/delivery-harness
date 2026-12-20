"""The product's home: repo and issues made by the bot, commits that name issue and run, the exact commit pushed."""

import asyncio
import json
import subprocess
from pathlib import Path

import pytest

from harness import examiner, forge, pipeline, supervised
from harness.forge import Forge
from harness.pipeline import Pipeline
from harness.store import Store
from tests.test_pipeline import FakeWorld
from tests.test_supervised import RULES, order_for, wait_file

TOKEN = "ghp_test_token_never_stored"


class FakeGitHub:
    """Answers the few GitHub API calls the forge makes. Each repo's clone URL is a local bare repo."""

    def __init__(self, remotes: Path):
        self.remotes, self.repos, self.issues, self.calls = remotes, {}, {}, []

    def __call__(self, method, path, body):
        self.calls.append((method, path, body))
        if (method, path) == ("GET", "/user"):
            return 200, {"login": "bot", "id": 42}
        if (method, path) == ("POST", "/user/repos"):
            name = body["name"]
            if name in self.repos:
                return 422, {"message": "name already exists on this account"}
            bare = self.remotes / f"{name}.git"
            subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
            self.repos[name] = {"full_name": f"bot/{name}", "html_url": f"https://github.com/bot/{name}",
                                "clone_url": str(bare)}
            return 201, self.repos[name]
        if method == "GET" and path.startswith("/repos/bot/"):
            return 200, self.repos[path.rsplit("/", 1)[1]]
        if method == "POST" and path.endswith("/issues"):
            number = len(self.issues) + 1
            self.issues[number] = {"title": body["title"], "state": "open", "comments": []}
            return 201, {"number": number}
        if method == "POST" and path.endswith("/comments"):
            self.issues[int(path.split("/")[-2])]["comments"].append(body["body"])
            return 201, {}
        if method == "PATCH":
            self.issues[int(path.rsplit("/", 1)[1])]["state"] = body["state"]
            return 200, {}
        return 404, {"message": "not faked"}


@pytest.fixture
def github(tmp_path):
    (tmp_path / "remotes").mkdir()
    return FakeGitHub(tmp_path / "remotes")


@pytest.fixture
def bot(github, monkeypatch):
    monkeypatch.setattr(forge, "PUSH_RETRY_S", 0.0)
    return Forge(TOKEN, "bot", request=github)


def commit(repo: Path, message: str, files: dict[str, str]) -> str:
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", message], check=True)
    return forge.git(repo, "rev-parse", "HEAD")


def remote_main(github: FakeGitHub, name: str) -> str:
    return forge.git(Path(github.repos[name]["clone_url"]), "rev-parse", "main")


def test_home_is_created_once_by_the_bot(tmp_path, github, bot):
    home = bot.open_home(tmp_path / "p", "larkspur-pantry", "run-0001abcd", "Larkspur")
    assert home["repo"] == "bot/larkspur-pantry-0001abcd"
    repo = Path(home["repo_dir"])
    assert forge.git(repo, "config", "user.name") == "bot"
    assert forge.git(repo, "config", "user.email") == "42+bot@users.noreply.github.com"
    assert bot.open_home(tmp_path / "p", "larkspur-pantry", "run-0001abcd", "Larkspur") == home
    assert [call[1] for call in github.calls].count("/user/repos") == 1


def test_a_restart_reuses_the_repo_it_already_made(tmp_path, github, bot):
    first = bot.open_home(tmp_path / "p", "shop", "run-1", "Shop")
    forge.home_file(tmp_path / "p").unlink()  # the harness stopped before saving home.json
    again = bot.open_home(tmp_path / "p", "shop", "run-1", "Shop")
    assert again["repo"] == first["repo"]


def test_one_issue_per_version(tmp_path, bot):
    home = bot.open_home(tmp_path / "p", "shop", "run-1", "Shop")
    assert bot.open_issue(tmp_path / "p", home, "1.0.0", "Build version 1.0.0", "") == 1
    assert bot.open_issue(tmp_path / "p", home, "1.0.0", "Build version 1.0.0", "") == 1
    assert bot.open_issue(tmp_path / "p", home, "1.1.0", "Change to version 1.1.0", "") == 2


def test_every_unpushed_commit_must_name_its_issue_and_run(tmp_path, bot):
    home = bot.open_home(tmp_path / "p", "shop", "run-1", "Shop")
    repo = Path(home["repo_dir"])
    good = commit(repo, "feat: rules\n\nRefs #1, run run-1", {"a.txt": "a"})
    assert forge.traceability_problems(repo, good, 1, "run-1") == []
    bad = commit(repo, "fix: quick tweak", {"a.txt": "b"})
    problems = forge.traceability_problems(repo, bad, 1, "run-1")
    assert len(problems) == 1 and bad[:12] in problems[0]
    assert "#1" in problems[0] and "run-1" in problems[0]


def test_push_sends_the_exact_commit_and_keeps_the_token_out_of_git(tmp_path, github, bot):
    home = bot.open_home(tmp_path / "p", "shop", "run-1", "Shop")
    repo = Path(home["repo_dir"])
    sha = commit(repo, "feat: v1\n\nRefs #1, run run-1", {"a.txt": "a"})
    commit(repo, "wip, not released\n\nRefs #1, run run-1", {"a.txt": "b"})
    bot.push(home, sha)
    assert remote_main(github, "shop-run-1") == sha
    assert TOKEN not in (repo / ".git" / "config").read_text(encoding="utf-8")
    assert forge.traceability_problems(repo, sha, 1, "run-1") == []  # pushed commits are not checked again


def test_a_push_that_keeps_failing_raises(tmp_path, bot):
    home = bot.open_home(tmp_path / "p", "shop", "run-1", "Shop")
    sha = commit(Path(home["repo_dir"]), "x\n\nRefs #1, run run-1", {"a.txt": "a"})
    home["repo_dir"] = str(tmp_path / "missing")
    with pytest.raises(RuntimeError, match="failed 3 times"):
        bot.push(home, sha)


@pytest.fixture
def supervised_fast(tmp_path, monkeypatch):
    monkeypatch.setattr(pipeline, "PRODUCTS_DIR", tmp_path / "products")
    monkeypatch.setattr(supervised, "WAIT_POLL_S", 0.02)

    async def no_examiner(_release, _build, _checks_dir, row):
        row["harness"] = "examiner-skipped"
        return None

    monkeypatch.setattr(examiner, "write_checks", no_examiner)


PRODUCT = {
    "pkg/__init__.py": "",
    "pkg/rules.py": RULES,
    "pkg/app.py": "async def serve(world, store, kind, payload, virtual_now, give_up_at):\n"
                  "    return {'status': 'handled', 'summary': ''}\n",
    "tests/test_rules.py": "from pkg.rules import decide\n\ndef test_double():\n    assert decide({'n': 2}) == {'double': 4}\n",
}


def test_release_from_the_home_is_gated_pushed_reported_and_closed(tmp_path, github, bot, supervised_fast):
    store = Store(tmp_path / "test.db")
    product_dir = pipeline.PRODUCTS_DIR / "larkspur-pantry"
    world = FakeWorld([], scenario_id="larkspur-pantry")

    async def builder():
        await wait_file(product_dir / "home.json")
        home = forge.read_home(product_dir)
        repo = Path(home["repo_dir"])
        untraced = commit(repo, "feat: first try", PRODUCT)
        supervised.build_file(product_dir, "1.0.0").write_text(json.dumps(
            {"repo": str(repo), "commit_sha": untraced, "package": "pkg"}), encoding="utf-8")
        await wait_file(product_dir / "build-1.0.0.rejected-1.json")
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "--amend", "-m",
                        "feat: first version\n\nRefs #1, run run-1"], check=True)
        supervised.build_file(product_dir, "1.0.0").write_text(json.dumps(
            {"repo": str(repo), "commit_sha": forge.git(repo, "rev-parse", "HEAD"), "package": "pkg"}),
            encoding="utf-8")

    async def run():
        await asyncio.gather(Pipeline(store, github=bot)._build_new(order_for(store), world), builder())

    asyncio.run(run())
    name, args = world.calls[-1]
    assert name == "mark_build_complete"
    assert args["release"]["repo_url"] == "https://github.com/bot/larkspur-pantry-run-1"
    assert remote_main(github, "larkspur-pantry-run-1") == args["release"]["commit_sha"]
    assert github.issues[1]["state"] == "closed" and args["release"]["commit_sha"] in github.issues[1]["comments"][0]
    gates = [(row["outcome"], row["note"]) for row in store.ledger_rows("larkspur-pantry") if row["stage"] == "gate"]
    assert gates[0][0] == "failed" and gates[1][0] == "passed"
    stages = [row["stage"] for row in store.ledger_rows("larkspur-pantry")]
    assert stages.index("home") < stages.index("questions") < stages.index("deploy")


def build_once(product_dir: Path, message: str):
    """A builder that commits one traceable version and hands it over."""
    async def builder():
        await wait_file(product_dir / "home.json")
        repo = Path(forge.read_home(product_dir)["repo_dir"])
        sha = commit(repo, message, PRODUCT)
        supervised.build_file(product_dir, "1.0.0").write_text(json.dumps(
            {"repo": str(repo), "commit_sha": sha, "package": "pkg"}), encoding="utf-8")
    return builder


def test_a_github_timeout_while_opening_the_home_is_retried(tmp_path, github, supervised_fast, monkeypatch):
    # Larkspur run 01a29016: the repo was made, the next GitHub call timed out, and the home fell back to local.
    monkeypatch.setattr(pipeline, "HOME_FIRST_DELAY_S", 0.0)
    failed = []

    def times_out_once(method, path, body):
        if (method, path) == ("GET", "/user") and not failed:
            failed.append(path)
            raise TimeoutError("timed out")
        return github(method, path, body)

    store = Store(tmp_path / "test.db")
    product_dir = pipeline.PRODUCTS_DIR / "larkspur-pantry"
    world = FakeWorld([], scenario_id="larkspur-pantry")
    bot = Forge(TOKEN, "bot", request=times_out_once)

    async def run():
        await asyncio.gather(Pipeline(store, github=bot)._build_new(order_for(store), world),
                             build_once(product_dir, "feat: first version\n\nRefs #1, run run-1")())

    asyncio.run(run())
    name, args = world.calls[-1]
    assert name == "mark_build_complete"
    assert args["release"]["repo_url"] == "https://github.com/bot/larkspur-pantry-run-1"
    assert remote_main(github, "larkspur-pantry-run-1") == args["release"]["commit_sha"]
    assert [call[1] for call in github.calls].count("/user/repos") == 2 and len(github.issues) == 1


def test_a_local_only_build_is_reported_without_a_repo_url(tmp_path, supervised_fast, monkeypatch):
    # The contract takes a URL or nothing for repo_url. An empty string lost run 01a29016's order.
    monkeypatch.setattr(pipeline, "HOME_RETRY_FOR_S", 0.0)

    def github_down(method, path, body):
        raise OSError("connection refused")

    store = Store(tmp_path / "test.db")
    product_dir = pipeline.PRODUCTS_DIR / "larkspur-pantry"
    world = FakeWorld([], scenario_id="larkspur-pantry")

    async def run():
        await asyncio.gather(Pipeline(store, github=Forge(TOKEN, "bot", request=github_down))._build_new(
            order_for(store), world), build_once(product_dir, "feat: first version\n\nrun run-1")())

    asyncio.run(run())
    name, args = world.calls[-1]
    assert name == "mark_build_complete"
    assert "repo_url" not in args["release"]
    assert args["release"]["version"] == "1.0.0" and args["release"]["commit_sha"]
