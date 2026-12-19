"""Plant bugs in a released rules.py and record which ones the gate's checks catch.

    python scripts/plant_bugs.py <release dir> <package> <checks.json> <out name>

Each planted bug is one small change a person could plausibly make, found automatically in the
release's own rules.py:

  - a comparison flipped at its boundary: < and <=, > and >=, == and !=
  - a number moved by one (a threshold, a day count, an amount)
  - a True or False turned around

For each bug, the release is copied, the bug is written in, and the two halves of the gate run
exactly as pipeline._run_release_gate runs them: the builder's own tests, then the examiner's
checks through examiner_runner.py. The record says which half caught it. A bug neither caught
"survived": either the checks miss that behaviour, or the change makes no difference to it.

Results go to mutations/<out name>.json (one row per bug) and mutations/<out name>.md.
"""

import ast
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUNNER = ROOT / "harness" / "examiner_runner.py"
FLIP = {ast.Lt: ast.LtE, ast.LtE: ast.Lt, ast.Gt: ast.GtE, ast.GtE: ast.Gt, ast.Eq: ast.NotEq, ast.NotEq: ast.Eq}
SYMBOL = {ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">=", ast.Eq: "==", ast.NotEq: "!="}
FAILED_CHECK = re.compile(r"FAILED \S*\[([^\]]+)\]")


def sites(tree: ast.Module) -> list[tuple[ast.AST, int, str]]:
    """Every place a bug can be planted: (node, operator index or -1, description)."""
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare):
            for index, op in enumerate(node.ops):
                if type(op) in FLIP:
                    found.append((node, index, f"line {node.lineno}: {SYMBOL[type(op)]} became "
                                               f"{SYMBOL[FLIP[type(op)]]}"))
        elif isinstance(node, ast.Constant) and type(node.value) is bool:
            found.append((node, -1, f"line {node.lineno}: {node.value} became {not node.value}"))
        elif isinstance(node, ast.Constant) and type(node.value) in (int, float):
            found.append((node, -1, f"line {node.lineno}: {node.value} became {node.value + 1}"))
    return sorted(found, key=lambda site: (site[0].lineno, site[0].col_offset, site[1]))


def plant(source: str, number: int) -> tuple[str, str]:
    tree = ast.parse(source)
    node, index, description = sites(tree)[number]
    if isinstance(node, ast.Compare):
        node.ops[index] = FLIP[type(node.ops[index])]()
    elif type(node.value) is bool:
        node.value = not node.value
    else:
        node.value = node.value + 1
    return ast.unparse(tree), description


def gate(release: Path, package: str, checks: Path) -> dict:
    env = {**os.environ, "PYTHONPATH": str(release), "NB_PACKAGE": package, "EXAMINER_CHECKS": str(checks)}
    builder = subprocess.run([sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider",
                              str(release / "tests")], cwd=release, env=env, capture_output=True, text=True,
                             timeout=300)
    examiner = subprocess.run([sys.executable, "-m", "pytest", "-q", "--tb=no", "-rf", "-p", "no:cacheprovider",
                               str(RUNNER)], cwd=release, env=env, capture_output=True, text=True, timeout=300)
    return {"builder_tests_caught": builder.returncode != 0, "examiner_caught": examiner.returncode != 0,
            "examiner_failed_checks": FAILED_CHECK.findall(examiner.stdout)}


def main() -> None:
    release, package, checks, name = Path(sys.argv[1]).resolve(), sys.argv[2], Path(sys.argv[3]).resolve(), sys.argv[4]
    rules = release / package / "rules.py"
    source = rules.read_text(encoding="utf-8")
    baseline = gate(release, package, checks)
    if baseline["builder_tests_caught"] or baseline["examiner_caught"]:
        sys.exit(f"the release does not pass its own gate unchanged, so planted bugs would prove nothing: {baseline}")
    results = []
    count = len(sites(ast.parse(source)))
    with tempfile.TemporaryDirectory() as scratch:
        for number in range(count):
            copy = Path(scratch) / f"bug-{number}"
            shutil.copytree(release, copy, ignore=shutil.ignore_patterns("__pycache__"))
            mutated, description = plant(source, number)
            (copy / package / "rules.py").write_text(mutated, encoding="utf-8")
            outcome = gate(copy, package, checks)
            caught = outcome["builder_tests_caught"] or outcome["examiner_caught"]
            results.append({"bug": number, "change": description, "caught": caught, **outcome})
            print(f"{number + 1}/{count} {'caught' if caught else 'SURVIVED'}: {description}", flush=True)
    out = ROOT / "mutations"
    out.mkdir(exist_ok=True)
    (out / f"{name}.json").write_text(json.dumps({"release": str(release.relative_to(ROOT)).replace("\\", "/"),
                                                   "package": package, "bugs": results}, indent=2),
                                      encoding="utf-8")
    caught = sum(r["caught"] for r in results)
    by_examiner = sum(r["examiner_caught"] for r in results)
    by_builder = sum(r["builder_tests_caught"] for r in results)
    only_examiner = sum(r["examiner_caught"] and not r["builder_tests_caught"] for r in results)
    lines = [f"# Planted bugs: {name}", "",
             f"Release `{str(release.relative_to(ROOT)).replace(chr(92), '/')}`, package `{package}`. "
             f"Produced by `python scripts/plant_bugs.py`; one row per bug in `{name}.json`.", "",
             f"- Bugs planted: {len(results)}",
             f"- Caught by the gate: {caught} ({caught / len(results):.0%})",
             f"- Caught by the builder's own tests: {by_builder}",
             f"- Caught by the examiner's checks: {by_examiner}",
             f"- Caught only by the examiner, which never saw the code: {only_examiner}",
             f"- Survived: {len(results) - caught}", "", "## Survivors", ""]
    lines += [f"- {r['change']}" for r in results if not r["caught"]] or ["- none"]
    (out / f"{name}.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines[4:10]))


if __name__ == "__main__":
    main()
