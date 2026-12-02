from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
from typing import Sequence

from mvai.config import resolve_codegraph_bin

_NON_QUERYABLE_EXTS = {
    ".md",
    ".txt",
    ".rst",
    ".json",
    ".yaml",
    ".yml",
    ".toml",
    ".ini",
    ".cfg",
    ".lock",
    ".css",
    ".scss",
    ".less",
    ".svg",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".ico",
    ".pdf",
}

_SECTION_RE = re.compile(r"^===(.+)===$")
# Preserve bracketed route segments like `pages/[slug].tsx` by matching `[tags]: F:` immediately before the FRAS body
_ENTRY_RE = re.compile(r"^(.+?)\[([^\[\]\r\n]+)\]:\s*(F:.*)$")
_IMPORTANCE_RE = re.compile(r"([1-9])")

MAX_AOCI_VOLUMES = 8
MAX_SNAPSHOT_BYTES = 4_000_000
_SQLITE_MAGIC = b"SQLite format 3\x00"
_UNSAFE_CLI_PATH_CHARS = frozenset('&|<>^()%!;"\'`\r\n\t')


@dataclass
class AociEntry:
    key: str
    kind: str  # "code" | "database"
    tags: str
    importance: int
    raw_body: str
    relations: tuple[str, ...] = ()
    constraint_s: str = ""

    def render_line(self) -> str:
        return f"{self.key}[{self.tags}]: {self.raw_body}"


@dataclass
class AociSnapshot:
    project: str = ""
    global_invariants: str = ""
    entries: dict[str, AociEntry] = field(default_factory=dict)

    @property
    def non_empty(self) -> bool:
        return bool(self.project or self.global_invariants or self.entries)


@dataclass
class RepoContextBundle:
    text: str = ""
    sources: list[str] = field(default_factory=list)


def _is_repo_context_disabled() -> bool:
    return os.getenv("MVAI_DISABLE_REPO_CONTEXT", "").strip().lower() in ("1", "true", "yes")


def _normalize_rel_posix(raw: str) -> str | None:
    if "\x00" in raw:
        return None
    cleaned = raw.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned or cleaned.startswith("/"):
        return None
    parts = [p for p in PurePosixPath(cleaned).parts if p not in ("", ".")]
    # Reject `..` traversal AND any colon/drive-qualified segment (`C:evil` anywhere in path)
    if not parts or any(p in (".", "..") or ":" in p for p in parts):
        return None
    return "/".join(parts)


def _normalize_scope_path(raw: str, root_dir: Path) -> str | None:
    """Normalize a relative or in-workspace absolute path to a safe workspace-relative POSIX path."""
    direct = _normalize_rel_posix(raw)
    if direct:
        return direct
    if "\x00" in raw:
        return None
    cand = Path(raw.strip())
    if not cand.is_absolute():
        return None
    try:
        rel = cand.resolve().relative_to(root_dir.resolve())
    except (OSError, ValueError):
        return None
    return _normalize_rel_posix(rel.as_posix())


def _is_win_reparse_or_link(st: os.stat_result) -> bool:
    if stat.S_ISLNK(st.st_mode):
        return True
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(getattr(st, "st_file_attributes", 0) & reparse_flag)


def _win_final_path_from_fd(fd: int) -> str | None:
    """Resolve the canonical path of an already-opened file descriptor on Windows via `GetFinalPathNameByHandleW`."""
    if os.name != "nt":
        return None
    try:
        import ctypes
        import msvcrt

        handle = msvcrt.get_osfhandle(fd)
        GetFinalPathNameByHandleW = ctypes.windll.kernel32.GetFinalPathNameByHandleW
        GetFinalPathNameByHandleW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32]
        GetFinalPathNameByHandleW.restype = ctypes.c_uint32
        needed = GetFinalPathNameByHandleW(handle, None, 0, 0)
        if not needed:
            return None
        buf = ctypes.create_unicode_buffer(needed + 1)
        written = GetFinalPathNameByHandleW(handle, buf, needed + 1, 0)
        if not written or written > needed:
            return None
        raw = buf.value
        if raw.startswith("\\\\?\\UNC\\"):
            raw = "\\\\" + raw[8:]
        elif raw.startswith("\\\\?\\"):
            raw = raw[4:]
        return os.path.normcase(os.path.normpath(raw))
    except Exception:
        return None


def _safe_open_repo_bytes(
    repo_dir: Path,
    rel_path: str,
    max_bytes: int = MAX_SNAPSHOT_BYTES,
    prefix_only: bool = False,
) -> bytes | None:
    """Read a repository-local regular file using race-free `openat` (`dir_fd`) on POSIX or reparse checks on Windows."""
    norm = _normalize_rel_posix(rel_path)
    if not norm or max_bytes <= 0:
        return None
    parts = norm.split("/")

    use_dir_fd = (
        os.name != "nt"
        and hasattr(os, "O_DIRECTORY")
        and hasattr(os, "O_NOFOLLOW")
        and (os.open in getattr(os, "supports_dir_fd", set()))
    )

    if use_dir_fd:
        cur_fd: int | None = None
        file_fd: int | None = None
        try:
            st_root = os.lstat(repo_dir)
            if not stat.S_ISDIR(st_root.st_mode):
                return None
            cur_fd = os.open(
                str(repo_dir),
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
            )
            for seg in parts[:-1]:
                next_fd = os.open(
                    seg,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
                    dir_fd=cur_fd,
                )
                os.close(cur_fd)
                cur_fd = next_fd
            file_fd = os.open(
                parts[-1],
                os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0),
                dir_fd=cur_fd,
            )
            os.close(cur_fd)
            cur_fd = None

            st_file = os.fstat(file_fd)
            if not stat.S_ISREG(st_file.st_mode):
                return None
            if not prefix_only and st_file.st_size > max_bytes:
                return None

            chunks: list[bytes] = []
            remaining = max_bytes
            while remaining > 0:
                buf = os.read(file_fd, min(65536, remaining if prefix_only else remaining + 1))
                if not buf:
                    break
                chunks.append(buf)
                remaining -= len(buf)
                if not prefix_only and remaining < 0:
                    return None
            if not prefix_only:
                extra = os.read(file_fd, 1)
                if extra:
                    return None
            return b"".join(chunks)
        except OSError:
            return None
        finally:
            if file_fd is not None:
                try:
                    os.close(file_fd)
                except OSError:
                    pass
            if cur_fd is not None:
                try:
                    os.close(cur_fd)
                except OSError:
                    pass

    # Windows fallback: verify every component lacks symlink/reparse attributes before & after open
    try:
        st_root = os.lstat(repo_dir)
        if not stat.S_ISDIR(st_root.st_mode) or _is_win_reparse_or_link(st_root):
            return None
        real_root = os.path.normcase(os.path.realpath(repo_dir))
        cur = repo_dir
        for seg in parts[:-1]:
            cur = cur / seg
            st_dir = os.lstat(cur)
            if not stat.S_ISDIR(st_dir.st_mode) or _is_win_reparse_or_link(st_dir):
                return None
        target = cur / parts[-1]
        st_target = os.lstat(target)
        if not stat.S_ISREG(st_target.st_mode) or _is_win_reparse_or_link(st_target):
            return None
        if not prefix_only and st_target.st_size > max_bytes:
            return None

        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(target), flags)
        try:
            st_fd = os.fstat(fd)
            if not stat.S_ISREG(st_fd.st_mode) or _is_win_reparse_or_link(st_fd):
                return None
            handle_path = _win_final_path_from_fd(fd)
            if not handle_path:
                return None
            if os.path.commonpath([real_root, handle_path]) != real_root or handle_path == real_root:
                return None

            chunks = []
            remaining = max_bytes
            while remaining > 0:
                buf = os.read(fd, min(65536, remaining if prefix_only else remaining + 1))
                if not buf:
                    break
                chunks.append(buf)
                remaining -= len(buf)
                if not prefix_only and remaining < 0:
                    return None
            if not prefix_only and os.read(fd, 1):
                return None
            return b"".join(chunks)
        finally:
            os.close(fd)
    except (OSError, ValueError):
        return None


def _safe_read_repo_text(repo_dir: Path, rel_path: str, max_bytes: int = MAX_SNAPSHOT_BYTES) -> str | None:
    raw = _safe_open_repo_bytes(repo_dir, rel_path, max_bytes=max_bytes, prefix_only=False)
    if raw is None or b"\x00" in raw:
        return None
    return raw.decode("utf-8", errors="replace")


def _capture_git_blob_map(repo_dir: Path, source_mode: str) -> dict[str, str]:
    """Capture a single atomic map of `rel_path -> blob_sha` for regular files in Git `index` or `HEAD`."""
    try:
        if source_mode == "index":
            proc = subprocess.run(
                ["git", "ls-files", "-s", "-z"],
                cwd=repo_dir,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                stdin=subprocess.DEVNULL,
                timeout=4.0,
                check=False,
            )
            if proc.returncode != 0 or not proc.stdout:
                return {}
            out: dict[str, str] = {}
            for rec in proc.stdout.split("\0"):
                if not rec or "\t" not in rec:
                    continue
                left, path_part = rec.split("\t", 1)
                toks = left.split()
                if len(toks) >= 3 and toks[0] in ("100644", "100755") and toks[2] == "0":
                    norm = _normalize_rel_posix(path_part)
                    if norm:
                        out[norm] = toks[1]
            return out
        if source_mode == "head":
            proc = subprocess.run(
                ["git", "ls-tree", "-r", "-z", "HEAD"],
                cwd=repo_dir,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                stdin=subprocess.DEVNULL,
                timeout=4.0,
                check=False,
            )
            if proc.returncode != 0 or not proc.stdout:
                return {}
            out = {}
            for rec in proc.stdout.split("\0"):
                if not rec or "\t" not in rec:
                    continue
                left, path_part = rec.split("\t", 1)
                toks = left.split()
                if len(toks) >= 3 and toks[0] in ("100644", "100755") and toks[1] == "blob":
                    norm = _normalize_rel_posix(path_part)
                    if norm:
                        out[norm] = toks[2]
            return out
    except (OSError, subprocess.SubprocessError):
        return {}
    return {}


def _git_read_blob_by_sha(repo_dir: Path, blob_sha: str, max_bytes: int = MAX_SNAPSHOT_BYTES) -> str | None:
    if not blob_sha or max_bytes <= 0:
        return None
    try:
        size_proc = subprocess.run(
            ["git", "cat-file", "-s", blob_sha],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=4.0,
            check=False,
        )
        if size_proc.returncode != 0:
            return None
        blob_size = int((size_proc.stdout or "").strip())
        if blob_size < 0 or blob_size > max_bytes:
            return None
        blob_proc = subprocess.run(
            ["git", "cat-file", "blob", blob_sha],
            cwd=repo_dir,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=5.0,
            check=False,
        )
        if blob_proc.returncode != 0 or b"\x00" in blob_proc.stdout or len(blob_proc.stdout) > max_bytes:
            return None
        return blob_proc.stdout.decode("utf-8", errors="replace")
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _read_snapshot_text(
    repo_dir: Path,
    rel_path: str,
    source_mode: str,
    max_bytes: int,
    blob_map: dict[str, str] | None = None,
) -> str | None:
    if source_mode in ("index", "head"):
        norm = _normalize_rel_posix(rel_path)
        if not norm or blob_map is None:
            return None
        sha = blob_map.get(norm)
        return _git_read_blob_by_sha(repo_dir, sha, max_bytes=max_bytes) if sha else None
    return _safe_read_repo_text(repo_dir, rel_path, max_bytes=max_bytes)


def _has_local_codegraph_db(repo_dir: Path) -> bool:
    """Verify `.codegraph/codegraph.db` and `.codegraph/.gitignore` exist as repo-local regular files."""
    hdr = _safe_open_repo_bytes(repo_dir, ".codegraph/codegraph.db", max_bytes=16, prefix_only=True)
    if hdr != _SQLITE_MAGIC:
        return False
    # Require existing `.codegraph/.gitignore` so `codegraph status` never writes into the checkout
    gi = _safe_open_repo_bytes(repo_dir, ".codegraph/.gitignore", max_bytes=16, prefix_only=True)
    return gi is not None


def _worktree_matches_snapshot(repo_dir: Path, source_mode: str) -> bool:
    """Ensure working-tree CodeGraph DB is only used when working-tree code matches the reviewed snapshot."""
    if source_mode == "worktree":
        return True
    try:
        if source_mode == "index":
            diff_wt = subprocess.run(
                ["git", "diff", "--quiet", "--"],
                cwd=repo_dir,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=4.0,
                check=False,
            )
            if diff_wt.returncode != 0:
                return False
        elif source_mode == "head":
            diff_wt = subprocess.run(
                ["git", "diff", "--quiet", "HEAD", "--"],
                cwd=repo_dir,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=4.0,
                check=False,
            )
            diff_idx = subprocess.run(
                ["git", "diff", "--cached", "--quiet", "--"],
                cwd=repo_dir,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=4.0,
                check=False,
            )
            if diff_wt.returncode != 0 or diff_idx.returncode != 0:
                return False

        untracked = subprocess.run(
            ["git", "ls-files", "-z", "--others", "--exclude-standard"],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=4.0,
            check=False,
        )
        if untracked.returncode != 0:
            return False
        for rel in (untracked.stdout or "").split("\0"):
            if rel and _is_queryable_code_file(rel):
                return False
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def _parse_fras_relations_and_s(body: str, cur_dir: str, kind: str) -> tuple[tuple[str, ...], str]:
    rels: list[str] = []
    s_val = ""
    for part in body.split("|"):
        seg = part.strip()
        if seg.startswith("R:"):
            raw_r = seg[2:].strip()
            if raw_r and raw_r != "-":
                for tok in raw_r.split(","):
                    t = tok.strip()
                    if not t or t == "-":
                        continue
                    if t.startswith("code:"):
                        norm = _normalize_rel_posix(t[5:])
                        if norm:
                            rels.append(norm)
                    elif t.startswith("database://"):
                        rels.append(t)
                    elif kind == "code":
                        cand = f"{cur_dir}/{t}" if ("/" not in t and cur_dir) else t
                        norm = _normalize_rel_posix(cand)
                        if norm:
                            rels.append(norm)
        elif seg.startswith("S:"):
            raw_s = seg[2:].strip()
            if raw_s and raw_s != "-":
                s_val = raw_s
    return tuple(dict.fromkeys(rels)), s_val


def _parse_aoci_volume_entries(text: str, default_kind: str, out: dict[str, AociEntry]) -> None:
    cur_prefix = ""
    cur_kind = default_kind
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        m_sec = _SECTION_RE.match(line)
        if m_sec:
            inner = m_sec.group(1).strip()
            if inner.startswith("database://"):
                cur_kind = "database"
                cur_prefix = inner.rstrip("/")
            else:
                cur_kind = "code"
                stripped = inner.strip("/")
                parts = [p for p in stripped.split("/") if p]
                rel_parts = parts[1:] if parts else []
                norm_dir = _normalize_rel_posix("/".join(rel_parts)) if rel_parts else ""
                cur_prefix = norm_dir or ""
            continue

        m_ent = _ENTRY_RE.match(line)
        if not m_ent:
            continue
        name, tags, body = m_ent.group(1).strip(), m_ent.group(2).strip(), m_ent.group(3).strip()
        if name.startswith("database://") or cur_kind == "database":
            key = name if name.startswith("database://") else (f"{cur_prefix}/{name}" if cur_prefix else f"database://{name}")
            entry_kind = "database"
        else:
            cand = f"{cur_prefix}/{name}" if cur_prefix else name
            norm_key = _normalize_rel_posix(cand)
            if not norm_key:
                continue
            key = norm_key
            entry_kind = "code"

        m_imp = _IMPORTANCE_RE.search(tags)
        imp = int(m_imp.group(1)) if m_imp else 5
        rels, s_val = _parse_fras_relations_and_s(body, cur_prefix if entry_kind == "code" else "", entry_kind)
        out[key] = AociEntry(
            key=key,
            kind=entry_kind,
            tags=tags,
            importance=imp,
            raw_body=body,
            relations=rels,
            constraint_s=s_val,
        )


def _load_aoci_snapshot(repo_dir: Path, source_mode: str = "worktree") -> AociSnapshot | None:
    remaining_budget = MAX_SNAPSHOT_BYTES
    blob_map: dict[str, str] | None = None
    if source_mode in ("index", "head"):
        blob_map = _capture_git_blob_map(repo_dir, source_mode=source_mode)
        if not blob_map:
            return None

    root_text = _read_snapshot_text(
        repo_dir,
        "aoci.txt",
        source_mode=source_mode,
        max_bytes=remaining_budget,
        blob_map=blob_map,
    )
    if root_text is not None:
        remaining_budget -= len(root_text.encode("utf-8"))

    code_default: str | None = None
    if root_text is None or "#AOCI-ROOT-MANIFEST:" not in root_text:
        if remaining_budget > 0:
            code_default = _read_snapshot_text(
                repo_dir,
                "aoci.code.txt",
                source_mode=source_mode,
                max_bytes=remaining_budget,
                blob_map=blob_map,
            )
            if code_default is not None:
                remaining_budget -= len(code_default.encode("utf-8"))

    if root_text is None and code_default is None:
        return None

    snap = AociSnapshot()
    declared_volumes: list[tuple[str, str]] = []
    seen_volume_paths: set[str] = set()

    if root_text is not None:
        for raw_ln in root_text.splitlines():
            ln = raw_ln.strip()
            if ln.startswith("#Project:"):
                val = ln[len("#Project:") :].strip()
                if val and val != "-":
                    snap.project = val
            elif ln.startswith("#Global-Invariants:"):
                val = ln[len("#Global-Invariants:") :].strip()
                if val and val != "-":
                    snap.global_invariants = val
            elif ln.startswith("#Volume:"):
                kv: dict[str, str] = {}
                for tok in ln[len("#Volume:") :].strip().split():
                    if "=" in tok:
                        k, v = tok.split("=", 1)
                        kv[k.strip()] = v.strip()
                kind = kv.get("kind", "")
                vpath = kv.get("path", "")
                state = kv.get("state", "enabled")
                if state == "enabled" and kind in ("code", "database") and vpath:
                    norm_vp = _normalize_rel_posix(vpath)
                    if norm_vp and norm_vp != "aoci.txt" and norm_vp not in seen_volume_paths:
                        seen_volume_paths.add(norm_vp)
                        declared_volumes.append((kind, norm_vp))

    is_volumes_manifest = bool(root_text and "#AOCI-ROOT-MANIFEST:" in root_text)
    if is_volumes_manifest:
        for vkind, vpath in declared_volumes[:MAX_AOCI_VOLUMES]:
            if remaining_budget <= 0:
                break
            vtext = _read_snapshot_text(
                repo_dir,
                vpath,
                source_mode=source_mode,
                max_bytes=remaining_budget,
                blob_map=blob_map,
            )
            if vtext:
                remaining_budget -= len(vtext.encode("utf-8"))
                _parse_aoci_volume_entries(vtext, vkind, snap.entries)
    else:
        if root_text:
            _parse_aoci_volume_entries(root_text, "code", snap.entries)
        if code_default:
            _parse_aoci_volume_entries(code_default, "code", snap.entries)
        if remaining_budget > 0:
            db_default = _read_snapshot_text(
                repo_dir,
                "aoci.database.txt",
                source_mode=source_mode,
                max_bytes=remaining_budget,
                blob_map=blob_map,
            )
            if db_default:
                _parse_aoci_volume_entries(db_default, "database", snap.entries)

    return snap if snap.non_empty else None


def _is_queryable_code_file(rel_path: str) -> bool:
    norm = _normalize_rel_posix(rel_path)
    if not norm or norm.startswith("-") or any(ch in _UNSAFE_CLI_PATH_CHARS for ch in norm):
        return False
    base = Path(norm).name
    if base.startswith("-"):
        return False
    return Path(norm).suffix.lower() not in _NON_QUERYABLE_EXTS


def _build_sanitized_child_env(repo_dir: Path, bin_path: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["NO_COLOR"] = "1"
    env.pop("CODEGRAPH_DIR", None)

    blocked: list[str] = []
    for cand_root in (Path.cwd(), repo_dir):
        try:
            blocked.append(os.path.normcase(os.path.realpath(cand_root)))
        except OSError:
            continue

    safe_dirs: list[str] = []
    seen: set[str] = set()
    for raw_d in [str(bin_path.parent), *os.environ.get("PATH", "").split(os.pathsep)]:
        cleaned = raw_d.strip().strip('"')
        if not cleaned or cleaned in (".", "./", ".\\"):
            continue
        dp = Path(cleaned)
        if not dp.is_absolute():
            continue
        try:
            d_real = os.path.normcase(os.path.realpath(dp))
        except OSError:
            continue
        if not d_real or d_real in seen:
            continue
        if any(os.path.commonpath([d_real, br]) == br for br in blocked if _same_drive(d_real, br)):
            continue
        seen.add(d_real)
        safe_dirs.append(str(dp))
    env["PATH"] = os.pathsep.join(safe_dirs)
    return env


def _same_drive(a: str, b: str) -> bool:
    return os.path.splitdrive(a)[0].lower() == os.path.splitdrive(b)[0].lower()


def _run_codegraph(args: list[str], repo_dir: Path, timeout_sec: float = 4.0) -> str:
    cg_bin = resolve_codegraph_bin(exclude_root=repo_dir)
    if not cg_bin:
        return ""
    bin_path = Path(cg_bin)
    env = _build_sanitized_child_env(repo_dir, bin_path)
    try:
        proc = subprocess.run(
            [cg_bin, "--no-color", *args],
            cwd=str(bin_path.parent),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            env=env,
            timeout=timeout_sec,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if proc.returncode != 0:
        return ""
    cleaned_lines = [
        ln
        for ln in (proc.stdout or "").splitlines()
        if not ln.strip().startswith("> Drop `symbolsOnly`")
    ]
    return "\n".join(cleaned_lines).strip()


def _verify_codegraph_repo_bound(repo_dir: Path, require_clean_sync: bool = False) -> str | None:
    """Confirm `.codegraph/codegraph.db` is repo-local AND `codegraph status` resolves to `repo_dir` (not an ancestor)."""
    if not _has_local_codegraph_db(repo_dir):
        return None
    try:
        abs_repo = str(repo_dir.resolve())
        expected_real = os.path.normcase(os.path.realpath(abs_repo))
    except OSError:
        return None

    status_out = _run_codegraph(["status", abs_repo], repo_dir=repo_dir, timeout_sec=3.5)
    if not status_out:
        return None
    if require_clean_sync and "Pending Changes:" in status_out:
        return None
    for ln in status_out.splitlines():
        s = ln.strip()
        if s.startswith("Project:"):
            reported = s[len("Project:") :].strip()
            try:
                reported_real = os.path.normcase(os.path.realpath(reported))
            except OSError:
                return None
            if reported_real == expected_real:
                return abs_repo
            return None
    return None


def _list_tracked_code_files(repo_dir: Path) -> list[str]:
    try:
        proc = subprocess.run(
            ["git", "ls-files", "-z"],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=4.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    out: list[str] = []
    for raw in (proc.stdout or "").split("\0"):
        if raw and _is_queryable_code_file(raw):
            norm = _normalize_rel_posix(raw)
            if norm:
                out.append(norm)
    return out


def _clip_block(text: str, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    if max_chars <= 52:
        return text[:max_chars]
    return text[: max_chars - 48].rstrip() + "\n... [context clipped for budget] ..."


def _assemble_budgeted_bundle(
    header: str,
    named_sections: list[tuple[str, str]],
    max_chars: int,
) -> RepoContextBundle:
    """Budget each source independently so an oversized primary index never starves secondary sources."""
    non_empty = [(src, body.strip()) for src, body in named_sections if body and body.strip()]
    if not non_empty or max_chars <= len(header) + 16:
        return RepoContextBundle()

    avail = max_chars - len(header) - (2 * max(0, len(non_empty) - 1))
    if len(non_empty) == 1:
        src, body = non_empty[0]
        clipped = _clip_block(body, avail)
        if not clipped:
            return RepoContextBundle()
        return RepoContextBundle(text=header + clipped, sources=[src])

    # Split 60/40 by default while redistributing slack if either section is compact
    shares = [int(avail * 0.6), avail - int(avail * 0.6)]
    if len(non_empty[0][1]) < shares[0]:
        shares[1] += shares[0] - len(non_empty[0][1])
    elif len(non_empty[1][1]) < shares[1]:
        shares[0] += shares[1] - len(non_empty[1][1])

    kept_texts: list[str] = []
    kept_sources: list[str] = []
    for idx, (src, body) in enumerate(non_empty[:2]):
        budget = shares[idx] if idx < len(shares) else max(200, avail // len(non_empty))
        clipped = _clip_block(body, budget)
        if clipped:
            kept_texts.append(clipped)
            kept_sources.append(src)

    if not kept_texts:
        return RepoContextBundle()
    return RepoContextBundle(text=header + "\n\n".join(kept_texts), sources=kept_sources)


def inspect_repo_indexes(repo_dir: Path) -> dict[str, bool]:
    return {
        "aoci": _load_aoci_snapshot(repo_dir, source_mode="worktree") is not None,
        "codegraph": _has_local_codegraph_db(repo_dir),
    }


def collect_review_context(
    repo_dir: Path,
    changed_files: Sequence[str],
    max_chars: int = 8_000,
    source_mode: str = "worktree",
) -> RepoContextBundle:
    if _is_repo_context_disabled():
        return RepoContextBundle()

    norm_files = [n for f in changed_files if (n := _normalize_rel_posix(f))]
    named_sections: list[tuple[str, str]] = []

    snap = _load_aoci_snapshot(repo_dir, source_mode=source_mode)
    if snap is not None:
        aoci_lines: list[str] = []
        if snap.project:
            aoci_lines.append(f"- Project: {snap.project}")
        if snap.global_invariants:
            aoci_lines.append(f"- Global Invariants: {snap.global_invariants}")

        direct_keys = [f for f in norm_files if f in snap.entries]
        hop_keys: list[str] = []
        seen = set(direct_keys)
        for k in direct_keys:
            for rel in snap.entries[k].relations:
                if rel in snap.entries and rel not in seen:
                    seen.add(rel)
                    hop_keys.append(rel)

        if direct_keys:
            aoci_lines.append("Changed object contracts (FRAS):")
            for k in direct_keys[:20]:
                aoci_lines.append(f"  {snap.entries[k].render_line()}")
        if hop_keys:
            aoci_lines.append("1-hop strongly coupled objects (`R` relations — verify caller/callee & table contracts):")
            for k in hop_keys[:20]:
                aoci_lines.append(f"  {snap.entries[k].render_line()}")

        if aoci_lines:
            named_sections.append(("aoci", "### AOCI Governed Contracts & Invariants\n" + "\n".join(aoci_lines)))

    # Short-circuit BEFORE running any working-tree Git checks when `.codegraph/codegraph.db` is absent!
    code_targets = [f for f in norm_files if _is_queryable_code_file(f)][:6]
    if code_targets and _has_local_codegraph_db(repo_dir) and _worktree_matches_snapshot(repo_dir, source_mode):
        verified_repo = _verify_codegraph_repo_bound(
            repo_dir,
            require_clean_sync=(source_mode in ("index", "head")),
        )
        if verified_repo:
            cg_parts: list[str] = []
            for rel_f in code_targets:
                node_out = _run_codegraph(
                    ["node", "-p", verified_repo, "--symbols-only", "-f", rel_f],
                    repo_dir=repo_dir,
                    timeout_sec=4.0,
                )
                if node_out:
                    cg_parts.append(node_out)
            aff_out = _run_codegraph(
                ["affected", "-p", verified_repo, "-q", *code_targets],
                repo_dir=repo_dir,
                timeout_sec=4.0,
            )
            if aff_out:
                aff_files = ", ".join(ln.strip() for ln in aff_out.splitlines() if ln.strip())[:600]
                if aff_files:
                    cg_parts.append(f"Impacted test files: {aff_files}")
            if cg_parts:
                named_sections.append(("codegraph", "### CodeGraph Symbol Dependents & Impact\n" + "\n\n".join(cg_parts)))

    header = "## Repository Intelligence Context (Auto-Extracted)\n"
    return _assemble_budgeted_bundle(header, named_sections, max_chars)


def collect_critique_context(
    repo_dir: Path,
    plan_text: str,
    max_chars: int = 10_000,
) -> RepoContextBundle:
    if _is_repo_context_disabled():
        return RepoContextBundle()

    named_sections: list[tuple[str, str]] = []
    lower_plan = plan_text.lower()

    snap = _load_aoci_snapshot(repo_dir, source_mode="worktree")
    if snap is not None:
        aoci_lines: list[str] = []
        if snap.project:
            aoci_lines.append(f"- Project: {snap.project}")
        if snap.global_invariants:
            aoci_lines.append(f"- Global Invariants: {snap.global_invariants}")

        picked: list[str] = []
        seen: set[str] = set()
        base_counts = Counter(k.rsplit("/", 1)[-1].lower() for k in snap.entries)
        for key, ent in snap.entries.items():
            base = key.rsplit("/", 1)[-1].lower()
            unique_base_hit = base_counts[base] == 1 and len(base) >= 5 and base in lower_plan
            if key.lower() in lower_plan or unique_base_hit:
                if key not in seen:
                    seen.add(key)
                    picked.append(key)
                for rel in ent.relations:
                    if rel in snap.entries and rel not in seen:
                        seen.add(rel)
                        picked.append(rel)

        backbone = sorted(
            (e for k, e in snap.entries.items() if k not in seen and e.importance >= 7),
            key=lambda item: (-item.importance, item.key),
        )
        for ent in backbone[:25]:
            seen.add(ent.key)
            picked.append(ent.key)

        if picked:
            aoci_lines.append("Key repository & database contracts (FRAS):")
            for k in picked[:35]:
                aoci_lines.append(f"  {snap.entries[k].render_line()}")

        if aoci_lines:
            named_sections.append(("aoci", "### AOCI Architecture Map & Invariants\n" + "\n".join(aoci_lines)))

    # Never pass free-form private `plan_text` in CodeGraph `argv`: match tracked repo paths in-memory instead!
    verified_repo = _verify_codegraph_repo_bound(repo_dir)
    if verified_repo:
        cg_parts: list[str] = []
        tree_out = _run_codegraph(
            ["files", "-p", verified_repo, "--no-tests", "--max-depth", "3"],
            repo_dir=repo_dir,
            timeout_sec=4.0,
        )
        if tree_out:
            cg_parts.append(tree_out)

        tracked_files = _list_tracked_code_files(repo_dir)
        t_base_counts = Counter(f.rsplit("/", 1)[-1].lower() for f in tracked_files)
        matched_files: list[str] = []
        for rel_f in tracked_files:
            base = rel_f.rsplit("/", 1)[-1].lower()
            stem = Path(base).stem.lower()
            if (
                rel_f.lower() in lower_plan
                or (t_base_counts[base] == 1 and len(base) >= 5 and base in lower_plan)
                or (t_base_counts[base] == 1 and len(stem) >= 5 and stem in lower_plan)
            ):
                matched_files.append(rel_f)
                if len(matched_files) >= 4:
                    break

        for rel_f in matched_files:
            node_out = _run_codegraph(
                ["node", "-p", verified_repo, "--symbols-only", "-f", rel_f],
                repo_dir=repo_dir,
                timeout_sec=4.0,
            )
            if node_out:
                cg_parts.append(node_out)

        if cg_parts:
            named_sections.append(("codegraph", "### CodeGraph Structural Context\n" + "\n\n".join(cg_parts)))

    header = "## Repository Architecture Context (Auto-Extracted)\n"
    return _assemble_budgeted_bundle(header, named_sections, max_chars)


def collect_claude_ui_context(
    workspace_dir: Path,
    context_files: Sequence[str],
    max_chars: int = 4_500,
) -> RepoContextBundle:
    if _is_repo_context_disabled():
        return RepoContextBundle()

    norm_files = [n for f in context_files if (n := _normalize_scope_path(f, workspace_dir))]
    named_sections: list[tuple[str, str]] = []

    snap = _load_aoci_snapshot(workspace_dir, source_mode="worktree")
    if snap is not None:
        aoci_lines: list[str] = []
        if snap.global_invariants:
            aoci_lines.append(f"- Global Invariants: {snap.global_invariants}")
        direct = [f for f in norm_files if f in snap.entries]
        coupled: list[str] = []
        norm_set = set(norm_files)
        for k in direct:
            aoci_lines.append(f"- `{k}`: {snap.entries[k].raw_body}")
            for rel in snap.entries[k].relations:
                if rel in snap.entries and rel not in norm_set and rel not in coupled:
                    coupled.append(rel)
        if coupled:
            aoci_lines.append("Coupled neighbor contracts (`R` links — keep props/types compatible):")
            for rel in coupled[:10]:
                aoci_lines.append(f"- `{rel}`: {snap.entries[rel].raw_body}")
        if aoci_lines:
            named_sections.append(("aoci", "### AOCI Scoped Contracts\n" + "\n".join(aoci_lines)))

    verified_ws = _verify_codegraph_repo_bound(workspace_dir)
    if verified_ws:
        cg_parts: list[str] = []
        for rel_f in [f for f in norm_files if _is_queryable_code_file(f)][:4]:
            node_out = _run_codegraph(
                ["node", "-p", verified_ws, "--symbols-only", "-f", rel_f],
                repo_dir=workspace_dir,
                timeout_sec=3.5,
            )
            if node_out:
                cg_parts.append(node_out)
        if cg_parts:
            named_sections.append(("codegraph", "### CodeGraph Scoped Dependents\n" + "\n\n".join(cg_parts)))

    return _assemble_budgeted_bundle("", named_sections, max_chars)
