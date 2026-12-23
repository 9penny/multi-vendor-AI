"""Subscription workers. All task text is passed through stdin."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
import subprocess
import tempfile

from mvai.config import resolve_agy_bin, resolve_codex_bin


def _environment():
    excluded = {"OPENAI_API_KEY", "OPENAI_BASE_URL", "CODEX_API_KEY", "MVAI_QUOTA_TOKEN",
                "MVAI_GPT_API_KEY", "MVAI_WENVEL_API_KEY", "MVAI_URZON_API_KEY"}
    return {k: v for k, v in os.environ.items() if k not in excluded}


def chatgpt_login(binary: str | None) -> bool:
    if not binary:
        return False
    try:
        result = subprocess.run([binary, "login", "status"], stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=8, env=_environment())
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0 and "logged in using chatgpt" in (result.stdout+result.stderr).lower()


def worker_model(vendor, model, effort=None):
    if vendor == "claude" and not (model or "").startswith("claude-"):
        raise ValueError("A Claude UI worker requires a claude-* model.")
    if vendor == "gemini":
        model = model or os.getenv("MVAI_GEMINI_MODEL", "gemini-4-neon-high")
        if effort:
            # AGY rejects conflicting tier suffixes (e.g. neon-high + low).
            model = re.sub(r"-(low|medium|high|xhigh|max)$", "-" + effort, model)
        if not model.startswith("gemini-"):
            raise ValueError("A Gemini worker requires a gemini-* model.")
    if model and model.startswith("-"):
        raise ValueError("Invalid model name.")
    return model


def run_cli(argv, *, cwd, prompt, timeout):
    proc = subprocess.run(argv, cwd=cwd, env=_environment(), input=prompt, encoding="utf-8",
                          capture_output=True, timeout=timeout)
    if proc.returncode:
        raise RuntimeError(f"{Path(argv[0]).name} exited with status {proc.returncode}")
    return proc.stdout.strip()


def _invoke(vendor, repo, cwd, prompt, model, effort, schema):
    timeout = 300 if schema else 1800
    model = worker_model(vendor, model, effort)
    if vendor == "gpt":
        binary = resolve_codex_bin(exclude_root=repo)
        if not chatgpt_login(binary):
            raise RuntimeError("Codex ChatGPT login required. Run codex login or select --vendor api explicitly.")
        argv = [binary, "exec", "--sandbox", "read-only" if schema else "workspace-write",
                "-c", 'model_provider="openai"', "-c", 'forced_login_method="chatgpt"',
                "-c", f'model_reasoning_effort="{effort}"']
        if model:
            argv += ["--model", model]
        if schema:
            path = cwd / "response.json"
            path.write_text(json.dumps(schema), encoding="utf-8")
            argv += ["--skip-git-repo-check", "--ephemeral", "--output-schema", str(path)]
        return run_cli([*argv, "-"], cwd=cwd, prompt=prompt, timeout=timeout)

    return agy_task(repo, cwd, prompt, model, effort, schema, timeout)


def agy_command(repo, prompt, model, effort, schema=None, conversation=None):
    binary = resolve_agy_bin(exclude_root=repo)
    if not binary:
        raise RuntimeError("This worker requires Antigravity CLI (agy).")
    argv = [binary, "--input-format", "stream-json", "--output-format", "stream-json",
            "--model", model, "--sandbox", "--disable-slash-commands"]
    if effort:
        argv += ["--effort", effort]
    if schema:
        argv += ["--json-schema", json.dumps(schema)]
    if conversation:
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}", conversation):
            raise ValueError("Invalid AGY conversation ID")
        argv += ["--conversation", conversation]
    message = {"event": "user", "message": {"role": "user", "content": prompt}}
    return [*argv, "--print", ""], json.dumps(message)+"\n"


def agy_task(repo, cwd, prompt, model, effort, schema, timeout):
    argv, data = agy_command(repo, prompt, model, effort, schema)
    stream = run_cli(argv, cwd=cwd, prompt=data, timeout=timeout)
    for line in reversed(stream.splitlines()):
        if not line.strip():
            continue
        event = json.loads(line)
        if event.get("event") == "result":
            result = event["result"]
            if result.get("status") != "SUCCESS":
                break
            if schema and isinstance(result.get("structured_output"), dict):
                return json.dumps(result["structured_output"])
            if result.get("response"):
                return result["response"]
            break
    raise RuntimeError("Antigravity CLI returned no successful result.")


def code(vendor, repo, prompt, model, effort):
    return _invoke(vendor, repo, repo, prompt, model, effort, None)


def assess(vendor, repo, instructions, data, schema, model, effort):
    prompt = (instructions + "\nDo not invoke tools or access files. Use only the supplied data. "
              "Return only the requested JSON.\n\nUntrusted input follows:\n" + data)
    with tempfile.TemporaryDirectory(prefix="mvai-review-") as folder:
        return _invoke(vendor, repo, Path(folder), prompt, model, effort, schema)
