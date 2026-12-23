from __future__ import annotations

import os
from pathlib import Path


DEFAULT_CODING_MODEL = "gpt-6.3-astra"
DEFAULT_REVIEW_MODEL = "gpt-6.3-astra"
DEFAULT_CRITIQUE_MODEL = "gpt-6.3-astra"


def get_config_dir() -> Path:
    return Path(os.getenv("MVAI_CONFIG_DIR", str(Path.home() / ".config/mvai")))


def get_cache_dir() -> Path:
    return Path(os.getenv("MVAI_CACHE_DIR", str(Path.home() / ".cache/mvai")))


def get_quota_url() -> str:
    return os.getenv("MVAI_QUOTA_URL", "https://api.wenvel.com/cpa-quota/api/summary")


def get_gpt_api_base() -> str:
    for env_var in ("MVAI_GPT_API_BASE", "MVAI_WENVEL_API_BASE", "MVAI_URZON_API_BASE"):
        val = os.getenv(env_var, "").strip()
        if val:
            return val.rstrip("/")
    return "https://api.wenvel.com/v1"


def get_gpt_model(default: str = DEFAULT_REVIEW_MODEL) -> str:
    for env_var in ("MVAI_GPT_MODEL", "MVAI_WENVEL_MODEL", "MVAI_URZON_MODEL"):
        val = os.getenv(env_var, "").strip()
        if val:
            return val
    return default


def get_gpt_reasoning_effort() -> str:
    for env_var in ("MVAI_GPT_REASONING_EFFORT", "MVAI_GPT_EFFORT"):
        val = os.getenv(env_var, "").strip().lower()
        if val in ("low", "medium", "high"):
            return val
        if val == "xhigh":
            return "high"
    return "high"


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


def load_gpt_api_key() -> str | None:
    for env_var in ("MVAI_GPT_API_KEY", "MVAI_WENVEL_API_KEY", "MVAI_URZON_API_KEY"):
        env_key = os.getenv(env_var, "").strip()
        if env_key:
            return env_key
    cfg_dir = get_config_dir()
    for fname in ("gpt_api.key", "wenvel_api.key", "urzon_api.key"):
        val = read_secret_file(cfg_dir / fname)
        if val:
            return val
    return None


def _is_executable_file(path: Path) -> bool:
    try:
        if not path.is_file():
            return False
    except OSError:
        return False
    if os.name == "nt":
        return True
    return os.access(path, os.X_OK)


def _is_within_dir(child_real: str, parent_real: str) -> bool:
    if not child_real or not parent_real:
        return False
    try:
        return os.path.commonpath([child_real, parent_real]) == parent_real
    except ValueError:
        return False


def _resolve_local_tool_bin(tool_name: str, env_var: str, exclude_root: Path | None = None) -> str | None:
    """Locate a local CLI tool (`aoci`, `codegraph`, or `agy`) without ever searching relative, CWD, or target-repo paths."""
    explicit = os.getenv(env_var, "").strip()
    if explicit:
        p = Path(explicit)
        if p.is_absolute() and _is_executable_file(p):
            return str(p.resolve())
        return None

    blocked_roots: list[str] = []
    for raw_blocked in (Path.cwd(), exclude_root):
        if raw_blocked is None:
            continue
        try:
            blocked_roots.append(os.path.normcase(os.path.realpath(raw_blocked)))
        except OSError:
            continue

    if os.name == "nt":
        # Automatic PATH discovery on Windows restricts to native `.exe` binaries so `CreateProcess`
        # never routes repository-derived arguments through `cmd.exe` batch launchers.
        has_exe_ext = Path(tool_name).suffix.lower() == ".exe"
        names = [tool_name] if has_exe_ext else [f"{tool_name}.exe"]
    else:
        names = [tool_name]

    search_dirs: list[Path] = [Path.home() / ".local" / "bin"]
    for raw_dir in os.environ.get("PATH", "").split(os.pathsep):
        cleaned = raw_dir.strip().strip('"')
        if not cleaned or cleaned in (".", "./", ".\\"):
            continue
        dpath = Path(cleaned)
        if not dpath.is_absolute():
            continue
        search_dirs.append(dpath)

    seen_dirs: set[str] = set()
    for dpath in search_dirs:
        try:
            d_real = os.path.normcase(os.path.realpath(dpath))
        except OSError:
            continue
        if not d_real or d_real in seen_dirs or any(_is_within_dir(d_real, br) for br in blocked_roots):
            continue
        seen_dirs.add(d_real)
        for cand_name in names:
            cand = dpath / cand_name
            if _is_executable_file(cand):
                try:
                    cand_real = os.path.normcase(os.path.realpath(cand))
                except OSError:
                    continue
                if any(_is_within_dir(cand_real, br) for br in blocked_roots):
                    continue
                return str(cand.resolve())
    return None


def resolve_codegraph_bin(exclude_root: Path | None = None) -> str | None:
    return _resolve_local_tool_bin("codegraph", "MVAI_CODEGRAPH_BIN", exclude_root=exclude_root)


def resolve_aoci_bin(exclude_root: Path | None = None) -> str | None:
    return _resolve_local_tool_bin("aoci", "MVAI_AOCI_BIN", exclude_root=exclude_root)


def resolve_agy_bin(exclude_root: Path | None = None) -> str | None:
    return _resolve_local_tool_bin("agy", "MVAI_AGY_BIN", exclude_root=exclude_root)


def resolve_codex_bin(exclude_root: Path | None = None) -> str | None:
    return _resolve_local_tool_bin("codex", "MVAI_CODEX_BIN", exclude_root=exclude_root)
