from __future__ import annotations

import glob
import os
import re
import shutil
import subprocess
from pathlib import Path

_WSL_PROBE_CACHE: dict[str, str | None] = {}
_WIN_DRIVE_RE = re.compile(r"^([A-Za-z]):(?:/(.*))?$")
_WSL_UNC_RE = re.compile(r"^//(?:wsl\.localhost|wsl\$)/([^/]+)(?:/(.*))?$", re.IGNORECASE)


def get_config_dir() -> Path:
    return Path(os.getenv("MVAI_CONFIG_DIR", str(Path.home() / ".config/mvai")))


def get_cache_dir() -> Path:
    return Path(os.getenv("MVAI_CACHE_DIR", str(Path.home() / ".cache/mvai")))


def get_quota_url() -> str:
    return os.getenv("MVAI_QUOTA_URL", "https://api.ur-zon.com/cpa-quota/api/summary")


def get_urzon_api_base() -> str:
    return os.getenv("MVAI_URZON_API_BASE", "https://api.ur-zon.com/v1").rstrip("/")


def get_urzon_model() -> str:
    return os.getenv("MVAI_URZON_MODEL", "gpt-6.2-astra")


def get_codex_model() -> str:
    return os.getenv("MVAI_CODEX_MODEL", "gpt-6.2-astra").strip()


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


def extract_wsl_unc_distro(path: Path | str) -> str | None:
    norm = str(path).strip().replace("\\", "/")
    m = _WSL_UNC_RE.match(norm)
    return m.group(1) if m else None


def windows_path_to_wsl(path: Path | str, target_distro: str | None = None) -> str:
    """Convert a Windows drive or WSL UNC path to its `/mnt/<drive>/...` or `/` path inside WSL."""
    raw = str(path).strip()
    if raw.startswith("/"):
        return raw
    norm = raw.replace("\\", "/")
    unc_m = _WSL_UNC_RE.match(norm)
    if unc_m:
        unc_distro = unc_m.group(1)
        if target_distro and unc_distro.lower() != target_distro.lower():
            raise ValueError(
                f"WSL UNC path targets distro {unc_distro!r}, which differs from execution distro {target_distro!r}."
            )
        rest = unc_m.group(2) or ""
        return f"/{rest}" if rest else "/"
    drive_m = _WIN_DRIVE_RE.match(norm)
    if drive_m:
        drv = drive_m.group(1).lower()
        rest = drive_m.group(2) or ""
        return f"/mnt/{drv}/{rest}" if rest else f"/mnt/{drv}"
    resolved = str(Path(path).resolve()).replace("\\", "/")
    unc_m2 = _WSL_UNC_RE.match(resolved)
    if unc_m2:
        unc_distro = unc_m2.group(1)
        if target_distro and unc_distro.lower() != target_distro.lower():
            raise ValueError(
                f"WSL UNC path targets distro {unc_distro!r}, which differs from execution distro {target_distro!r}."
            )
        rest = unc_m2.group(2) or ""
        return f"/{rest}" if rest else "/"
    drive_m2 = _WIN_DRIVE_RE.match(resolved)
    if drive_m2:
        drv = drive_m2.group(1).lower()
        rest = drive_m2.group(2) or ""
        return f"/mnt/{drv}/{rest}" if rest else f"/mnt/{drv}"
    return norm


def _detect_wsl_distro() -> str | None:
    explicit = os.getenv("MVAI_WSL_DISTRO", "").strip()
    if explicit:
        return explicit
    if shutil.which("wsl.exe") is None:
        return None
    try:
        proc = subprocess.run(
            ["wsl.exe", "-l", "-q"],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0 or not proc.stdout:
        return None
    raw = proc.stdout
    text = raw.decode("utf-16-le", errors="ignore") if b"\x00" in raw else raw.decode("utf-8", errors="ignore")
    for line in text.lstrip("\ufeff").splitlines():
        name = line.strip().strip("\x00").strip()
        if not name:
            continue
        if name.lower().startswith("docker-desktop"):
            continue
        return name
    return None


_WSL_FIND_CODEX_SCRIPT = (
    'for p in "$HOME/.local/bin/codex" "$HOME/.codex/packages/standalone/current/bin/codex"; do '
    'if [ -x "$p" ]; then printf "%s\\n" "$p"; exit 0; fi; done; '
    'for c in codex-linux codex; do p="$(command -v "$c" 2>/dev/null || true)"; '
    'case "$p" in /mnt/*|"") ;; *) if [ -x "$p" ]; then printf "%s\\n" "$p"; exit 0; fi ;; esac; done; '
    'best="$(ls -1d "$HOME"/.vscode-server/extensions/openai.chatgpt-*/bin/linux-*/codex '
    '"$HOME"/.antigravity-server/extensions/openai.chatgpt-*/bin/linux-*/codex 2>/dev/null | sort -V | tail -n 1 || true)"; '
    'if [ -n "$best" ] && [ -x "$best" ]; then printf "%s\\n" "$best"; exit 0; fi; exit 1'
)


def _probe_wsl_codex(distro_override: str | None = None) -> str | None:
    if os.getenv("MVAI_DISABLE_WSL_CODEX", "").strip() == "1":
        return None
    cache_key = f"{distro_override or ''}|{os.getenv('MVAI_WSL_DISTRO', '')}|{os.getenv('MVAI_DISABLE_WSL_CODEX', '')}"
    if cache_key in _WSL_PROBE_CACHE:
        return _WSL_PROBE_CACHE[cache_key]

    distro = (distro_override or "").strip() or _detect_wsl_distro()
    if not distro:
        _WSL_PROBE_CACHE[cache_key] = None
        return None
    try:
        proc = subprocess.run(
            ["wsl.exe", "-d", distro, "-e", "bash", "-c", _WSL_FIND_CODEX_SCRIPT],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=6,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        _WSL_PROBE_CACHE[cache_key] = None
        return None

    found = (proc.stdout or "").strip().splitlines()
    linux_bin = found[0].strip() if (proc.returncode == 0 and found) else ""
    result = f"wsl:{distro}:{linux_bin}" if linux_bin.startswith("/") else None
    _WSL_PROBE_CACHE[cache_key] = result
    return result


def resolve_codex_bin() -> str | None:
    """Locate a native Linux codex CLI binary (directly on Linux/WSL, or bridged via WSL on Windows)."""
    explicit = os.getenv("MVAI_CODEX_BIN", "").strip()
    if explicit:
        if explicit.startswith("wsl:"):
            return explicit
        if os.name == "nt" and Path(explicit).is_file():
            return explicit
        if os.access(explicit, os.X_OK):
            return explicit

    if os.name == "nt":
        wsl_target = _probe_wsl_codex()
        if wsl_target:
            return wsl_target
        found_win = shutil.which("codex")
        if found_win and Path(found_win).is_file():
            return found_win
        home = str(Path.home())
        win_patterns = [
            f"{home}/.vscode/extensions/openai.chatgpt-*/bin/windows-*/codex.exe",
            f"{home}/.antigravity/extensions/openai.chatgpt-*/bin/windows-*/codex.exe",
        ]
        win_matches: list[str] = []
        for pat in win_patterns:
            win_matches.extend(p for p in glob.glob(pat) if Path(p).is_file())
        if not win_matches:
            return None
        win_matches.sort(key=_version_sort_key)
        return win_matches[-1]

    for candidate_name in ("codex-linux", "codex"):
        found = shutil.which(candidate_name)
        if found and not found.startswith("/mnt/") and os.access(found, os.X_OK):
            return found

    home = str(Path.home())
    for direct in (
        f"{home}/.local/bin/codex",
        f"{home}/.codex/packages/standalone/current/bin/codex",
    ):
        if os.access(direct, os.X_OK):
            return direct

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
