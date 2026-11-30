"""Compares a file of DeepEval docs pages with the app's metrics. Read-only.

    .venv\\Scripts\\python .claude\\skills\\deepeval-doc-gap-check\\scripts\\compare_docs.py Deepevaldoc.md [--formulas]

The file holds pages that start with "# Title (/docs/slug)". Run from the repo
root. Imports backend.metrics_catalog only: importing backend.dashboard.app
would open the user's judge.db and reset the security probes.
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

PAGE = re.compile(r"(?m)^(?=# .*\(/(?:docs|guides|tutorials|integrations)[^)]*\)\s*$)")
BULLET = re.compile(r"^\s*[-*] +`(\w+)`", re.M)
OPTIONAL = re.compile(r"^\s*[-*] .{0,14}Optional.{0,8}`(\w+)`(.*)", re.M)
DEFAULT = re.compile(r"[Dd]efault(?:s|ed)?(?: to)? ?(?:a threshold of )?`?([\w.\[\]]+)")
ALIASES = {"ragas metrics": "ragas"}
# Offered as the user's own metrics, or by another tool: compare these by hand.
ELSEWHERE = {
    "g-eval": "own metrics (custom_metrics.py, metrics_catalog._geval)",
    "dag (deep acyclic graph)": "own metrics (custom_metrics.py)",
    "conversational dag": "own metrics (custom_metrics.py)",
    "arena g-eval": "A/B test (dashboard/pairwise.py), not DeepEval's class",
}
# Left at their default for every metric: said once, not per metric.
NEVER_SET = {"eval_mode", "system_one_model", "verbose_mode", "flaky", "evaluation_template"}
CAMEL = re.compile(r"[a-z][A-Z]")  # the pages list TypeScript names too


def pages(text: str) -> list[tuple[str, str, str]]:
    """[(title, slug, body)], each page once."""
    found, seen = [], set()
    for body in PAGE.split(text):
        head = re.match(r"# (.+?) \((/[^)]+)\)", body)
        if head and head[2] not in seen:
            seen.add(head[2])
            found.append((head[1], head[2], body))
    return found


def required_args(body: str) -> list[str]:
    section = re.search(r"## Required Arguments.*?\n(.*?)(?=\n## )", body, re.S)
    return list(dict.fromkeys(BULLET.findall(section[1]))) if section else []


def optional_params(body: str) -> dict[str, str]:
    params: dict[str, str] = {}
    for name, rest in OPTIONAL.findall(body):
        if not CAMEL.search(name):
            default = DEFAULT.search(rest)
            params.setdefault(name, default[1].rstrip(".") if default else "?")
    return params


def specs_by_title() -> dict:
    """Title -> spec. "Role Violation (DeepEval)" wins over the app's own "Role Violation" G-Eval."""
    from backend import metrics_catalog as mc

    by_title: dict = {}
    for spec in mc.ALL_SPECS:
        title = spec.title.lower()
        plain = re.sub(r" \((deepeval|g-eval)\)$", "", title)
        if plain not in by_title or title.endswith("(deepeval)"):
            by_title[plain] = spec
    return by_title


def installed_class(body: str) -> str:
    """The metric class a page documents and whether the installed DeepEval can import it."""
    import importlib

    imported = re.search(r"from (deepeval\.metrics[\w.]*) import (\w+)", body)
    if not imported:
        return ""
    module, name = imported.groups()
    try:
        there = hasattr(importlib.import_module(module), name)
    except ImportError as e:  # e.g. RAGAS without its optional packages
        return f"{name} (cannot import here: {e})"
    return f"{name} ({'installed' if there else 'NOT in installed DeepEval'})"


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("docs", type=Path)
    parser.add_argument("--formulas", action="store_true", help="also print each page's equations")
    args = parser.parse_args()
    sys.path.insert(0, str(Path.cwd()))

    import deepeval
    from backend import metric_params

    found = pages(args.docs.read_text(encoding="utf-8"))
    if not found:
        print('No pages found: each must start with "# Title (/docs/slug)".')
        return 1
    specs = specs_by_title()
    print(f"{len(found)} unique pages; installed DeepEval {deepeval.__version__}\n")
    other = []
    for title, slug, body in found:
        if "/metrics-" not in slug:
            other.append(f"{title} ({slug})")
            continue
        required, optional = required_args(body), optional_params(body)
        cls = installed_class(body)
        spec = specs.get(ALIASES.get(title.lower(), title.lower()))
        if spec is None:
            where = ELSEWHERE.get(title.lower())
            print(f"{'ELSEWHERE' if where else 'NO METRIC':12} {title}: {cls}; {where or f'required {required}'}")
        else:
            listed = {p["name"]: p["state"] for p in metric_params.parameters(spec)}
            extra, missing = (set(), set()) if not required else ( set(spec.scores_on) - set(required),
                                                              set(required) - set(spec.scores_on))
            notes = []
            if missing:
                notes.append(f"documented but not read: {sorted(missing)}")
            if extra:
                notes.append(f"app also reads: {sorted(extra)}")
            unknown = sorted(n for n in optional if n not in listed and n not in NEVER_SET)
            fixed = sorted(n for n in optional if listed.get(n) == "fixed" and n not in NEVER_SET)
            if unknown:
                notes.append(f"not on the hover card: {unknown}")
            if fixed:
                notes.append(f"left at DeepEval's default: {fixed}")
            if "threshold" in optional and optional["threshold"] not in ("?", f"{spec.threshold:g}", str(spec.threshold)):
                notes.append(f"threshold {spec.threshold:g}, docs {optional['threshold']}")
            print(f"{'CHECK' if missing or unknown else 'ok':12} {title} [{spec.key}] {cls}")
            for note in notes:
                print(f"               {note}")
        if args.formulas:
            for formula in re.findall(r'formula="([^"]+)"', body):
                print(f"               = {' '.join(formula.split())}")
    print("\nLeft at DeepEval's default for every metric:", ", ".join(sorted(NEVER_SET)))
    if other:
        print("\nNot metric pages, read by hand:")
        for line in other:
            print(f"  {line}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
