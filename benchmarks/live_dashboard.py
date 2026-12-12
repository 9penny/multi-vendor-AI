"""Serve the live SWE-bench scorecard from the two local experiment directories."""

import argparse
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

TASKS = {
    "django__django-10924": "FilePathField 动态路径",
    "django__django-11019": "多组媒体资源合并顺序",
    "pytest-dev__pytest-7220": "切换目录后的报错路径",
    "sympy__sympy-21847": "单项式的最低次数",
}
GROUPS = {
    "JSON": list(TASKS),
    "tools": ["django__django-10924", "pytest-dev__pytest-7220"],
}
TASKS.update(
    {
        "django__django-13660": "CLI 内联函数作用域",
        "sympy__sympy-16988": "集合交集重复项",
    }
)
GROUPS["finals"] = ["django__django-13660", "sympy__sympy-16988"]
MODELS = [
    "gpt-5.6-luna",
    "gpt-5.6-terra",
    "gpt-5.6-sol",
    "gpt-6-luna",
    "gpt-6-sol",
    "gpt-6-astra",
    "gpt-6.1-terra",
    "gpt-6.1-sol",
    "gpt-6.2-sol",
    "gpt-6.2-astra",
]


def read_records(directory):
    rows = {}
    for p in directory.glob("*_r*.json"):
        try:
            rows[p.stem] = (json.loads(p.read_bytes()), p.stat().st_mtime)
        except (FileNotFoundError, ValueError):
            continue
    return rows


def snapshot(root):
    # Later entrants run the same eight cases as the original finalists.
    challengers = [
        model for model in ("thor-language", "gpt-6.3-astra")
        if (root / "work" / model).is_dir()
    ]
    contests = []
    for group, tasks in GROUPS.items():
        folder = (
            root / {"JSON": ".", "tools": "function-tools", "finals": "finals"}[group]
        )
        runs = read_records(folder / "results")
        local = read_records(folder / "local-final")
        official = read_records(folder / "scores")
        participants = ["gpt-6-astra", "gpt-6.1-sol"] if group == "finals" else MODELS
        for model in participants + challengers:
            for task in tasks:
                prefix = f"{model}_{task}_r"
                reference = official.get(f"gold_{task}_r0", ({},))[0]
                baseline = official.get(f"baseline_{task}_r0", ({},))[0]
                calibrated = (
                    reference.get("resolved") is True
                    and baseline.get("resolved") is False
                )
                entry = {
                    "model": model,
                    "task": task,
                    "group": group,
                    "attempts": [],
                    "started": (folder / "work" / model / task / ".git").is_dir(),
                }
                for n in [1, 2]:
                    key = prefix + str(n)
                    if key not in runs:
                        continue
                    run, finished = runs[key]
                    use_image = calibrated and key in official
                    verdict, graded = (official if use_image else local).get(
                        key, ({}, 0)
                    )
                    tokens = run["usage"]
                    entry["attempts"].append(
                        {
                            "round": n,
                            "passed": verdict.get("resolved"),
                            "time": finished,
                            "graded": bool(graded),
                            "image": use_image,
                            "seconds": run["seconds"],
                            "tokens": tokens["prompt_tokens"]
                            + tokens["completion_tokens"],
                            "calls": run["calls"],
                            "errors": len(run["errors"]),
                            "patch": run["patch_bytes"],
                        }
                    )
                contests.append(entry)
    return {
        "tasks": TASKS,
        "models": MODELS + challengers,
        "contests": contests,
        "verified": all(
            a["image"] for c in contests for a in c["attempts"] if a["patch"]
        ),
        "complete": all(
            c["attempts"]
            and (
                c["attempts"][-1]["passed"] is True
                or (len(c["attempts"]) == 2 and c["attempts"][-1]["graded"])
            )
            for c in contests
        ),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--snapshot", type=Path, required=True)
    parser.add_argument("--bind", required=True)
    parser.add_argument("--port", type=int, default=8786)
    args = parser.parse_args()
    page = Path(__file__).with_name("dashboard.html").read_bytes()
    args.snapshot.parent.mkdir(parents=True, exist_ok=True)
    lock = threading.Lock()
    cache = b""
    refreshed = 0.0

    def payload():
        nonlocal cache, refreshed
        with lock:
            if not cache or time.monotonic() - refreshed > 2:
                if (args.run_dir / "results").is_dir():
                    results = snapshot(args.run_dir)
                    decision = args.snapshot.with_name("decision.txt")
                    if decision.is_file():
                        results["decision"] = decision.read_text(encoding="utf-8")
                    data = json.dumps(results, ensure_ascii=False).encode()
                    if data != cache:
                        temp = args.snapshot.with_suffix(".tmp")
                        temp.write_bytes(data)
                        os.replace(temp, args.snapshot)
                    cache = data
                else:
                    cache = args.snapshot.read_bytes()
                refreshed = time.monotonic()
            return cache

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            route = self.path.split("?", 1)[0]
            if route == "/":
                data, mime = page, "text/html"
            elif route in ("/report.md", "/trials.csv"):
                try:
                    data = args.snapshot.with_name(route[1:]).read_bytes()
                except FileNotFoundError:
                    self.send_error(404)
                    return
                mime = "text/plain" if route == "/report.md" else "text/csv"
            elif route == "/api/scoreboard":
                try:
                    data = payload()
                except OSError:
                    self.send_error(503)
                    return
                mime = "application/json"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", mime + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_):
            pass

    ThreadingHTTPServer((args.bind, args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
