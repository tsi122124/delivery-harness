"""The product's home on GitHub, owned by the harness's own bot account.

Each product gets its own public repo, created by the harness through the GitHub API as
GITHUB_BOT_USER, never with a person's account. The harness opens one issue per version, the
builder commits in the local clone, where the commit identity is the bot, and every commit must
name its issue and the run id. Before a version goes live the harness checks that rule, pushes
the exact commit and closes the issue with the release details.

The token never goes into a URL, the git config or a log. Git receives it through environment
variables for one push at a time.

home.json in the product folder records the repo, its URL, the run and the issue per version,
so a restarted harness, and the builder, find the same home.
"""

import base64
import json
import logging
import os
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

from harness.config import load_env

log = logging.getLogger("forge")

API = "https://api.github.com"
PUSH_ATTEMPTS = 3
PUSH_RETRY_S = 5.0

Request = Callable[[str, str, dict[str, Any] | None], tuple[int, Any]]


def home_file(product_dir: Path) -> Path:
    return product_dir / "home.json"


def read_home(product_dir: Path) -> dict[str, Any] | None:
    path = home_file(product_dir)
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def write_home(product_dir: Path, home: dict[str, Any]) -> None:
    home_file(product_dir).write_text(json.dumps(home, indent=2), encoding="utf-8")


def repo_name(product_id: str, run_id: str) -> str:
    """One repo per run, so a second attempt never collides with the first one's history."""
    return f"{product_id}-{run_id[-8:]}" if run_id else product_id


def git(repo_dir: Path, *args: str, env: dict[str, str] | None = None) -> str:
    return subprocess.run(["git", "-C", str(repo_dir), *args], capture_output=True, text=True, check=True,
                          env=env).stdout.strip()


def traceability_problems(repo_dir: Path, sha: str, issue: int | None, run_id: str) -> list[str]:
    """Each commit up to sha that is not pushed yet must name its issue (#n) and the run id."""
    pushed = git(repo_dir, "for-each-ref", "--format=%(refname)", "refs/remotes/origin")
    commits = git(repo_dir, "rev-list", sha, *(["--not", "--remotes=origin"] if pushed else []))
    problems = []
    for commit in commits.splitlines():
        message = git(repo_dir, "log", "-1", "--format=%B", commit)
        missing = [label for label, needed in ((f"#{issue}", issue is not None), (run_id, bool(run_id)))
                   if needed and label not in message]
        if missing:
            problems.append(f"commit {commit[:12]} does not name {' or '.join(missing)}")
    return problems


class Forge:
    """GitHub calls made as the harness's bot account."""

    def __init__(self, token: str, user: str, request: Request | None = None):
        self.user = user
        self._token = token
        self._request = request or self._http

    @classmethod
    def from_env(cls) -> "Forge | None":
        env = load_env()
        token, user = env.get("GITHUB_BOT_TOKEN", ""), env.get("GITHUB_BOT_USER", "")
        return cls(token, user) if token and user else None

    def _http(self, method: str, path: str, body: dict[str, Any] | None) -> tuple[int, Any]:
        request = urllib.request.Request(
            API + path, method=method, data=json.dumps(body).encode() if body is not None else None,
            headers={"Authorization": f"Bearer {self._token}", "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "delivery-harness"})
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read() or b"{}")

    def _call(self, method: str, path: str, body: dict[str, Any] | None = None, ok: tuple[int, ...] = (200, 201)) -> Any:
        status, data = self._request(method, path, body)
        if status not in ok:
            raise RuntimeError(f"GitHub {method} {path} answered {status}: {str(data)[:200]}")
        return data

    def open_home(self, product_dir: Path, product_id: str, run_id: str, description: str) -> dict[str, Any]:
        """Create (or find again) the product's repo and its local clone. Safe to call twice."""
        home = read_home(product_dir)
        if home is not None:
            return home
        name = repo_name(product_id, run_id)
        status, repo = self._request("POST", "/user/repos", {
            "name": name, "description": description[:300], "private": False,
            "has_issues": True, "has_wiki": False, "has_projects": False, "auto_init": False})
        if status == 422:  # already created by this run before a restart
            repo = self._call("GET", f"/repos/{self.user}/{name}")
        elif status != 201:
            raise RuntimeError(f"GitHub could not create {name}: {status} {str(repo)[:200]}")
        me = self._call("GET", "/user")
        repo_dir = product_dir / "repo"
        repo_dir.mkdir(parents=True, exist_ok=True)
        git(repo_dir, "init", "-q", "-b", "main")
        git(repo_dir, "config", "user.name", me["login"])
        git(repo_dir, "config", "user.email", f"{me['id']}+{me['login']}@users.noreply.github.com")
        if "origin" not in git(repo_dir, "remote").split():  # a restart may find the clone half made
            git(repo_dir, "remote", "add", "origin", repo["clone_url"])
        home = {"repo": repo["full_name"], "repo_url": repo["html_url"], "clone_url": repo["clone_url"],
                "repo_dir": str(repo_dir), "run_id": run_id, "issues": {}}
        write_home(product_dir, home)
        return home

    def open_issue(self, product_dir: Path, home: dict[str, Any], version: str, title: str, body: str) -> int:
        if version in home["issues"]:
            return home["issues"][version]
        issue = self._call("POST", f"/repos/{home['repo']}/issues", {"title": title, "body": body})
        home["issues"][version] = issue["number"]
        write_home(product_dir, home)
        return issue["number"]

    def close_issue(self, home: dict[str, Any], version: str, comment: str) -> None:
        number = home["issues"].get(version)
        if number is None:
            return
        self._call("POST", f"/repos/{home['repo']}/issues/{number}/comments", {"body": comment})
        self._call("PATCH", f"/repos/{home['repo']}/issues/{number}", {"state": "closed"})

    def push(self, home: dict[str, Any], sha: str) -> None:
        """Push the released commit to main. The token reaches git only through this one process's environment."""
        secret = base64.b64encode(f"{self.user}:{self._token}".encode()).decode()
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_COUNT": "1",
               "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
               "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {secret}"}
        repo_dir = Path(home["repo_dir"])
        for attempt in range(1, PUSH_ATTEMPTS + 1):
            try:
                git(repo_dir, "push", "-q", "origin", f"{sha}:refs/heads/main", env=env)
                git(repo_dir, "fetch", "-q", "origin", env=env)  # records what is pushed, for the next check
                return
            except subprocess.CalledProcessError as error:
                # stderr from git can echo the remote URL but never the header, so it is safe to log.
                log.warning("push attempt %d of %s failed: %s", attempt, sha[:12], (error.stderr or "").strip()[:300])
                if attempt == PUSH_ATTEMPTS:
                    raise RuntimeError(f"push of {sha[:12]} failed {PUSH_ATTEMPTS} times") from error
                time.sleep(PUSH_RETRY_S)


def open_local_home(product_dir: Path, run_id: str) -> dict[str, Any]:
    """Without a bot token the product still gets a git repo, only not on GitHub."""
    home = read_home(product_dir)
    if home is not None:
        return home
    repo_dir = product_dir / "repo"
    repo_dir.mkdir(parents=True, exist_ok=True)
    git(repo_dir, "init", "-q", "-b", "main")
    git(repo_dir, "config", "user.name", "delivery-harness")
    git(repo_dir, "config", "user.email", "delivery-harness@localhost")
    home = {"repo": "", "repo_url": "", "clone_url": "", "repo_dir": str(repo_dir), "run_id": run_id, "issues": {}}
    write_home(product_dir, home)
    return home
