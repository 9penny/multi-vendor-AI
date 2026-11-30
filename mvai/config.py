from __future__ import annotations

import glob
import os
import shutil
from pathlib import Path


def get_config_dir() -> Path:
    return Path(os.getenv("MVAI_CONFIG_DIR", str(Path.home() / ".config/mvai")))


def get_cache_dir() -> Path:
    return Path(os.getenv("MVAI_CACHE_DIR", str(Path.home() / ".cache/mvai")))


def get_quota_url() -> str:
    return os.getenv("MVAI_QUOTA_URL", "https://api.ur-zon.com/cpa-quota/api/summary")


def get_urzon_api_base() -> str:
    return os.getenv("MVAI_URZON_API_BASE", "https://api.ur-zon.com/v1").rstrip("/")


def get_urzon_model() -> str:
    return os.getenv("MVAI_URZON_MODEL", "gpt-6-astra")


def get_claude_model() -> str:
    return os.getenv("MVAI_CLAUDE_MODEL", "claude-opus-5-5-medium")


def get_low_quota_threshold_pct() -> float:
    try:
        return float(os.getenv("MVAI_LOW_QUOTA_PCT", "10.0"))
    except ValueError:
        return 10.0


def read_secret_file(path: Path) -> str | None:
    if not path.is_file():
        return None
    try:
        val = path.read_text(encoding="utf-8").strip()
        return val or None
    except OSError:
        return None


def load_quota_token() -> str | None:
    env_tok = os.getenv("MVAI_QUOTA_TOKEN", "").strip()
    if env_tok:
        return env_tok
    return read_secret_file(get_config_dir() / "cpa_quota.token")


def load_urzon_api_key() -> str | None:
    env_key = os.getenv("MVAI_URZON_API_KEY", "").strip()
    if env_key:
        return env_key
    return read_secret_file(get_config_dir() / "urzon_api.key")


def _version_sort_key(path_str: str) -> tuple[int, ...]:
    nums: list[int] = []
    cur = ""
    for ch in path_str:
        if ch.isdigit():
            cur += ch
        elif cur:
            nums.append(int(cur))
            cur = ""
    if cur:
        nums.append(int(cur))
    return tuple(nums)


def resolve_codex_bin() -> str | None:
    """Locate a native Linux codex CLI binary, avoiding /mnt/c Windows shims."""
    explicit = os.getenv("MVAI_CODEX_BIN", "").strip()
    if explicit and os.access(explicit, os.X_OK):
        return explicit

    for candidate_name in ("codex-linux", "codex"):
        found = shutil.which(candidate_name)
        if found and not found.startswith("/mnt/") and os.access(found, os.X_OK):
            return found

    home = str(Path.home())
    patterns = [
        f"{home}/.vscode-server/extensions/openai.chatgpt-*/bin/linux-*/codex",
        f"{home}/.antigravity-server/extensions/openai.chatgpt-*/bin/linux-*/codex",
    ]
    matches: list[str] = []
    for pat in patterns:
        matches.extend(p for p in glob.glob(pat) if os.access(p, os.X_OK))
    if not matches:
        return None
    matches.sort(key=_version_sort_key)
    return matches[-1]
