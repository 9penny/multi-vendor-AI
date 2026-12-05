from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, wait
import glob
import os
import re
import shutil
import subprocess
import time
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


_SEMVER_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?")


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


def _parse_semver_key(ver_text: str) -> tuple[int, int, int, int, tuple[tuple[int, int | str], ...]] | None:
    m = _SEMVER_RE.search(ver_text or "")
    if not m:
        return None
    major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3))
    pre = m.group(4)
    if not pre:
        return (major, minor, patch, 1, ())
    parts: list[tuple[int, int | str]] = []
    for tok in pre.split("."):
        if tok.isdigit():
            parts.append((0, int(tok)))
        else:
            parts.append((1, tok))
    return (major, minor, patch, 0, tuple(parts))


def _probe_binary_semver_ex(
    bin_path: str, timeout_sec: float = 1.5
) -> tuple[tuple[int, int, int, int, tuple[tuple[int, int | str], ...]] | None, bool]:
    """Return `(semver_key_or_none, timed_out)`."""
    try:
        proc = subprocess.run(
            [bin_path, "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=max(0.05, timeout_sec),
            check=False,
        )
    except subprocess.TimeoutExpired:
        return None, True
    except OSError:
        return None, False
    if proc.returncode != 0:
        return None, False
    return _parse_semver_key((proc.stdout or "") + " " + (proc.stderr or "")), False


def _rank_codex_candidates(candidates: list[str], budget_sec: float = 2.6) -> str | None:
    exec_files = list(dict.fromkeys(p for p in candidates if Path(p).is_file() and os.access(p, os.X_OK)))
    if not exec_files:
        return None
    per_timeout = min(1.5, max(0.1, budget_sec))
    scored: list[tuple[str, tuple[int, int, int, int, tuple[tuple[int, int | str], ...]], tuple[int, ...]]] = []
    pool = ThreadPoolExecutor(max_workers=min(8, len(exec_files)))
    try:
        fut_map = {pool.submit(_probe_binary_semver_ex, p, per_timeout): p for p in exec_files}
        done, _ = wait(fut_map.keys(), timeout=budget_sec)
        for fut in done:
            p = fut_map[fut]
            try:
                ver, _ = fut.result()
            except Exception:
                continue
            if ver is None:
                continue
            scored.append((p, ver, _version_sort_key(p)))
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    if not scored:
        return None
    scored.sort(key=lambda item: (item[1], item[2]))
    return scored[-1][0]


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


def _detect_wsl_distro_ex() -> tuple[str | None, bool]:
    """Return `(distro_name_or_none, timed_out)`."""
    explicit = os.getenv("MVAI_WSL_DISTRO", "").strip()
    if explicit:
        return explicit, False
    if shutil.which("wsl.exe") is None:
        return None, False
    try:
        proc = subprocess.run(
            ["wsl.exe", "-l", "-q"],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return None, True
    except OSError:
        return None, False
    if proc.returncode != 0 or not proc.stdout:
        return None, False
    raw = proc.stdout
    text = raw.decode("utf-16-le", errors="ignore") if b"\x00" in raw else raw.decode("utf-8", errors="ignore")
    for line in text.lstrip("\ufeff").splitlines():
        name = line.strip().strip("\x00").strip()
        if not name:
            continue
        if name.lower().startswith("docker-desktop"):
            continue
        return name, False
    return None, False


def _detect_wsl_distro() -> str | None:
    distro, _ = _detect_wsl_distro_ex()
    return distro


_WSL_FIND_CODEX_SCRIPT = r"""for p in "$HOME/.local/bin/codex" "$HOME/.codex/packages/standalone/current/bin/codex"; do
  if [ -f "$p" ] && [ -x "$p" ]; then printf '%s\n' "$p"; exit 0; fi
done
p="$(command -v codex 2>/dev/null || true)"
case "$p" in
  /mnt/*|"") ;;
  *) if [ -f "$p" ] && [ -x "$p" ]; then printf '%s\n' "$p"; exit 0; fi ;;
esac
probe_rc=0
if command -v python3 >/dev/null 2>&1; then
  found="$(python3 -I - "$HOME" <<'PY'
from concurrent.futures import ThreadPoolExecutor, wait
import glob
import os
import re
import subprocess
import sys

home = sys.argv[1] if len(sys.argv) > 1 and sys.argv[1] else os.path.expanduser("~")
eh = glob.escape(home)
patterns = [
    f"{eh}/.nvm/versions/node/*/lib/node_modules/@openai/codex/node_modules/@openai/codex-linux-*/vendor/*/bin/codex",
    f"{eh}/.nvm/versions/node/*/lib/node_modules/@openai/codex/node_modules/@openai/codex-linux-*/vendor/*/codex/codex",
    f"{eh}/.nvm/versions/node/*/lib/node_modules/@openai/codex/vendor/*/bin/codex",
    f"{eh}/.nvm/versions/node/*/lib/node_modules/@openai/codex/vendor/*/codex/codex",
    f"{eh}/.vscode-server/extensions/openai.chatgpt-*/bin/linux-*/codex",
    f"{eh}/.antigravity-server/extensions/openai.chatgpt-*/bin/linux-*/codex",
]
rx = re.compile(r"(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?")
num_rx = re.compile(r"\d+")


def semver_key(text: str):
    m = rx.search(text or "")
    if not m:
        return None
    pre = m.group(4)
    if not pre:
        return (int(m.group(1)), int(m.group(2)), int(m.group(3)), 1, ())
    toks = tuple((0, int(t)) if t.isdigit() else (1, t) for t in pre.split("."))
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)), 0, toks)


def path_num_key(path_str: str):
    return tuple(int(x) for x in num_rx.findall(path_str))


def probe_one(cand: str):
    try:
        r = subprocess.run(
            [cand, "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=1.5,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return None, True
    except OSError:
        return None, False
    if r.returncode != 0:
        return None, False
    return semver_key((r.stdout or "") + " " + (r.stderr or "")), False


cands = list(
    dict.fromkeys(
        c for pat in patterns for c in glob.glob(pat) if os.path.isfile(c) and os.access(c, os.X_OK)
    )
)
best = None
saw_timeout = False
if cands:
    pool = ThreadPoolExecutor(max_workers=min(8, len(cands)))
    try:
        fut_map = {pool.submit(probe_one, c): c for c in cands}
        done, not_done = wait(fut_map.keys(), timeout=2.6)
        if not_done:
            saw_timeout = True
        for fut in done:
            cand = fut_map[fut]
            try:
                ver, timed_out = fut.result()
            except Exception:
                continue
            if timed_out:
                saw_timeout = True
                continue
            if ver is None:
                continue
            score = (ver, path_num_key(cand), cand)
            if best is None or score > best[0]:
                best = (score, cand)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

if best is not None:
    print(best[1])
    raise SystemExit(0)
if saw_timeout:
    raise SystemExit(75)
PY
)" || probe_rc=$?
  if [ -n "${found:-}" ] && [ -f "$found" ] && [ -x "$found" ]; then
    printf '%s\n' "$found"
    exit 0
  fi
else
  shopt -s nullglob
  shell_cands=(
    "$HOME"/.nvm/versions/node/*/lib/node_modules/@openai/codex/node_modules/@openai/codex-linux-*/vendor/*/bin/codex
    "$HOME"/.nvm/versions/node/*/lib/node_modules/@openai/codex/node_modules/@openai/codex-linux-*/vendor/*/codex/codex
    "$HOME"/.nvm/versions/node/*/lib/node_modules/@openai/codex/vendor/*/bin/codex
    "$HOME"/.nvm/versions/node/*/lib/node_modules/@openai/codex/vendor/*/codex/codex
    "$HOME"/.vscode-server/extensions/openai.chatgpt-*/bin/linux-*/codex
    "$HOME"/.antigravity-server/extensions/openai.chatgpt-*/bin/linux-*/codex
  )
  shopt -u nullglob
  exec_list=()
  for c in "${shell_cands[@]}"; do
    if [ -f "$c" ] && [ -x "$c" ]; then
      exec_list+=("$c")
    fi
  done
  if [ "${#exec_list[@]}" -gt 0 ]; then
    best_sh="$(printf '%s\n' "${exec_list[@]}" | sort -V | tail -n 1 || true)"
    if [ -n "$best_sh" ] && [ -f "$best_sh" ] && [ -x "$best_sh" ]; then
      printf '%s\n' "$best_sh"
      exit 0
    fi
  fi
fi
for p in "$(command -v codex-linux 2>/dev/null || true)" "$HOME/.local/bin/codex-linux"; do
  case "$p" in
    /mnt/*|"") ;;
    *) if [ -f "$p" ] && [ -x "$p" ]; then printf '%s\n' "$p"; exit 0; fi ;;
  esac
done
if [ "$probe_rc" -eq 75 ]; then
  exit 75
fi
exit 1
"""


def _probe_wsl_codex(distro_override: str | None = None) -> str | None:
    if os.getenv("MVAI_DISABLE_WSL_CODEX", "").strip() == "1":
        return None
    cache_key = f"{distro_override or ''}|{os.getenv('MVAI_WSL_DISTRO', '')}|{os.getenv('MVAI_DISABLE_WSL_CODEX', '')}"
    if cache_key in _WSL_PROBE_CACHE:
        return _WSL_PROBE_CACHE[cache_key]

    override = (distro_override or "").strip()
    if override:
        distro, distro_timed_out = override, False
    else:
        distro, distro_timed_out = _detect_wsl_distro_ex()
    if distro_timed_out:
        return None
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
    except subprocess.TimeoutExpired:
        return None
    except OSError:
        _WSL_PROBE_CACHE[cache_key] = None
        return None

    if proc.returncode == 75:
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
        if Path(explicit).is_file() and os.access(explicit, os.X_OK):
            return explicit

    if os.name == "nt":
        wsl_target = _probe_wsl_codex()
        if wsl_target:
            return wsl_target
        found_win = shutil.which("codex")
        if found_win and Path(found_win).is_file():
            return found_win
        eh = glob.escape(str(Path.home()))
        win_patterns = [
            f"{eh}/.vscode/extensions/openai.chatgpt-*/bin/windows-*/codex.exe",
            f"{eh}/.antigravity/extensions/openai.chatgpt-*/bin/windows-*/codex.exe",
        ]
        win_matches: list[str] = []
        for pat in win_patterns:
            win_matches.extend(p for p in glob.glob(pat) if Path(p).is_file())
        if not win_matches:
            return None
        win_matches.sort(key=_version_sort_key)
        return win_matches[-1]

    found = shutil.which("codex")
    if found and not found.startswith("/mnt/") and Path(found).is_file() and os.access(found, os.X_OK):
        return found

    home = str(Path.home())
    for direct in (
        f"{home}/.local/bin/codex",
        f"{home}/.codex/packages/standalone/current/bin/codex",
    ):
        if Path(direct).is_file() and os.access(direct, os.X_OK):
            return direct

    eh = glob.escape(home)
    patterns = [
        f"{eh}/.nvm/versions/node/*/lib/node_modules/@openai/codex/node_modules/@openai/codex-linux-*/vendor/*/bin/codex",
        f"{eh}/.nvm/versions/node/*/lib/node_modules/@openai/codex/node_modules/@openai/codex-linux-*/vendor/*/codex/codex",
        f"{eh}/.nvm/versions/node/*/lib/node_modules/@openai/codex/vendor/*/bin/codex",
        f"{eh}/.nvm/versions/node/*/lib/node_modules/@openai/codex/vendor/*/codex/codex",
        f"{eh}/.vscode-server/extensions/openai.chatgpt-*/bin/linux-*/codex",
        f"{eh}/.antigravity-server/extensions/openai.chatgpt-*/bin/linux-*/codex",
    ]
    matches: list[str] = []
    for pat in patterns:
        matches.extend(glob.glob(pat))
    ranked = _rank_codex_candidates(matches)
    if ranked:
        return ranked

    which_wrapper = shutil.which("codex-linux")
    if (
        which_wrapper
        and not which_wrapper.startswith("/mnt/")
        and Path(which_wrapper).is_file()
        and os.access(which_wrapper, os.X_OK)
    ):
        return which_wrapper

    wrapper = f"{home}/.local/bin/codex-linux"
    if Path(wrapper).is_file() and os.access(wrapper, os.X_OK):
        return wrapper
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
    """Locate a local CLI tool (`aoci` or `codegraph`) without ever searching relative, CWD, or target-repo paths."""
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

