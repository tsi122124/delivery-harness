"""Supervised build: for a client the harness has no app for, a coding harness builds it.

The harness keeps everything around the build. It asks the client's people the questions
and logs every answer, gates the build on checks the builder did not write, releases the
exact commit the builder names, runs it and reports it to Sim Hours. The coding harness
(Claude Code, steered by a person) supplies two kinds of file in the product's folder:

  questions-<n>.json   [{"persona_id": ..., "question": ...}, ...]
                       The harness asks them, in order, within the question budget, and
                       writes the answers to answers-<n>.json and conversations.jsonl.

  build-<version>.json {"repo": "<product repo path>", "commit_sha": "...",
                        "repo_url": "...", "package": "<python package in the repo>",
                        "mold": "<mold file in the repo>", "notes": "..."}
                       The harness gates that commit, releases it and switches traffic.

A released version is a copy of the repo at that commit, loaded under its own module
name, so two versions can run side by side during a switch.
"""

import asyncio
import importlib.util
import io
import json
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from types import ModuleType
from typing import Any

SUPERVISED = "supervised"
WAIT_POLL_S = 2.0
BUILD_FIELDS = ("repo", "commit_sha", "package")

_loaded: dict[Path, ModuleType] = {}


class BuildNotReady(Exception):
    """The coding harness did not supply what the harness waited for in time."""


def app_name(package: str) -> str:
    """The live-version app field for a supervised build: supervised:<package>."""
    return f"{SUPERVISED}:{package}"


def is_supervised(app: str) -> bool:
    return app.startswith(f"{SUPERVISED}:")


def package_of(app: str) -> str:
    return app.split(":", 1)[1]


def release_dir(product_dir: Path, version: str) -> Path:
    return product_dir / "releases" / version


def build_file(product_dir: Path, version: str) -> Path:
    return product_dir / f"build-{version}.json"


def read_build(path: Path) -> dict[str, Any]:
    build = json.loads(path.read_text(encoding="utf-8"))
    missing = [field for field in BUILD_FIELDS if not build.get(field)]
    if missing:
        raise ValueError(f"{path.name} is missing {missing}")
    return build


def next_question_round(product_dir: Path) -> tuple[int, Path] | None:
    """The lowest-numbered questions-<n>.json that has no answers-<n>.json yet."""
    pending = []
    for path in product_dir.glob("questions-*.json"):
        number = path.stem.split("-", 1)[1]
        if number.isdigit() and not (product_dir / f"answers-{number}.json").exists():
            pending.append((int(number), path))
    return min(pending) if pending else None


async def wait_for(predicate, give_up_at: float, what: str):
    """Poll until predicate() returns something truthy, or give up at the deadline."""
    while True:
        found = predicate()
        if found:
            return found
        if time.monotonic() >= give_up_at:
            raise BuildNotReady(f"gave up waiting for {what}")
        await asyncio.sleep(WAIT_POLL_S)


def extract_release(build: dict[str, Any], target: Path) -> Path:
    """Copy the repo exactly as it was at the named commit. Uncommitted edits never ship."""
    archive = subprocess.run(["git", "-C", build["repo"], "archive", "--format=zip", build["commit_sha"]],
                             capture_output=True, check=True).stdout
    target.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
        bundle.extractall(target)
    return target


def load_release(release: Path, package: str) -> ModuleType:
    """Import a release's package under a name unique to that release, once.

    Each version gets its own module name, so version 1.0.0 and 1.1.0 of the same package
    can both be loaded while traffic switches between them.
    """
    if release in _loaded:
        return _loaded[release]
    unique = f"release_{abs(hash(str(release)))}_{package}"
    init = release / package / "__init__.py"
    spec = importlib.util.spec_from_file_location(unique, init, submodule_search_locations=[str(init.parent)])
    if spec is None or spec.loader is None:
        raise ImportError(f"no package {package} in {release}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[unique] = module
    spec.loader.exec_module(module)
    app = importlib.import_module(f"{unique}.app")
    _loaded[release] = app
    return app
