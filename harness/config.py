"""Paths and settings shared by the harness and its scripts."""

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT / ".env"
# One folder per Sim Hours run (its database and product files). Runs reuse order ids,
# request ids and product ids, so sharing one database would mix two runs' state.
RUNS_DIR = ROOT / "workdir" / "runs"
LOG_DIR = ROOT / "logs"


def load_env(path: Path = ENV_FILE) -> dict[str, str]:
    """Parse KEY=value lines from a .env file, skipping comments and blanks."""
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip()
    return values
