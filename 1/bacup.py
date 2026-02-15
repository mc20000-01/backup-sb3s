#!/usr/bin/env python3
"""
scratch-backup  v4.1  —  GUI + CLI tool to back up ALL your Scratch projects
                          to a private GitHub repository.

Run:  python3 scratch_backup.py          # opens GUI
      python3 scratch_backup.py --cli    # terminal-only mode
"""

# ══════════════════════════════════════════════════════════════════════════════
# A. Python version gate
# ══════════════════════════════════════════════════════════════════════════════
import sys
if sys.version_info < (3, 8):
    print(f"✖  Python 3.8+ required (you have {sys.version}).")
    sys.exit(1)

# ══════════════════════════════════════════════════════════════════════════════
# B. Auto-install external dependencies
# ══════════════════════════════════════════════════════════════════════════════
import subprocess

_DEPS = [("scratchattach", "scratchattach"),
         ("PyGithub",      "github"),
         ("requests",      "requests")]

def _can_import(name: str) -> bool:
    try: __import__(name); return True
    except ImportError: return False

def _bootstrap() -> None:
    missing = [pkg for pkg, imp in _DEPS if not _can_import(imp)]
    if not missing:
        return
    print(f"\nAuto-installing: {', '.join(missing)} …")
    for flags in (["--break-system-packages", "-q"], ["-q"]):
        for base in ([sys.executable, "-m", "pip"], ["pip3"], ["pip"]):
            cmd = base + ["install"] + flags + missing
            try:
                if subprocess.run(cmd, capture_output=True).returncode == 0:
                    still = [p for p, i in _DEPS if p in missing and not _can_import(i)]
                    if not still:
                        print(f"  ✔  OK via {' '.join(cmd[:4])}")
                        return
            except FileNotFoundError:
                continue
    print("  ✖  Auto-install failed. Run manually:")
    print(f"     pip install --break-system-packages {' '.join(missing)}")
    sys.exit(1)

_bootstrap()

# ══════════════════════════════════════════════════════════════════════════════
# C. Imports
# ══════════════════════════════════════════════════════════════════════════════
import os, re, json, time, signal, hashlib, getpass, logging
import zipfile, shutil, traceback, threading, queue, argparse
from pathlib import Path
from datetime import datetime, timezone
from typing import Optional, Callable

import scratchattach as sa
from github import Github, GithubException, UnknownObjectException

try:
    import tkinter as tk
    from tkinter import ttk, scrolledtext, messagebox
    import tkinter.font as tkfont
    HAS_TK = True
except ImportError:
    HAS_TK = False

# ══════════════════════════════════════════════════════════════════════════════
# D. Workspace — ALL files live here
# ══════════════════════════════════════════════════════════════════════════════
_SCRIPT_DIR = Path(__file__).resolve().parent
WORKSPACE   = _SCRIPT_DIR / "scratch_backup_workspace"

def setup_workspace() -> None:
    WORKSPACE.mkdir(exist_ok=True)
    try:
        WORKSPACE.chmod(0o700)
    except Exception:
        pass

def safe_path(p: Path) -> Path:
    """Resolve p and assert it sits inside WORKSPACE (path-traversal guard)."""
    resolved = p.resolve()
    try:
        resolved.relative_to(WORKSPACE.resolve())
    except ValueError:
        raise ValueError(
            f"SECURITY: path escapes workspace!\n"
            f"  Requested : {resolved}\n"
            f"  Workspace : {WORKSPACE.resolve()}"
        )
    return resolved

# ══════════════════════════════════════════════════════════════════════════════
# E. Logging (file only — console output goes through callbacks)
# ══════════════════════════════════════════════════════════════════════════════
_log_file: Optional[Path] = None

def setup_logging() -> None:
    global _log_file
    _log_file = WORKSPACE / "backup.log"
    logging.basicConfig(
        level=logging.DEBUG,
        format="%(asctime)s  %(levelname)-7s  %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
        handlers=[logging.FileHandler(_log_file, encoding="utf-8")],
    )
    logging.info("─── session start ───")

def _flog(level: str, msg: str) -> None:
    getattr(logging, level.lower(), logging.info)(msg)

# ══════════════════════════════════════════════════════════════════════════════
# F. Output routing — callbacks so CLI and GUI share one code path
# ══════════════════════════════════════════════════════════════════════════════
# Set by run_backup_core(); callers use ok/warn/err/info/header
_emit_fn: Optional[Callable] = None

def _emit(level: str, msg: str) -> None:
    _flog(level, msg)
    if _emit_fn:
        _emit_fn(level, msg)
    else:
        sym = {"ok":"✔","warn":"⚠","err":"✖","info":"→","header":"━━"}.get(level,"?")
        print(f"{sym}  {msg}")

def ok(m):     _emit("ok",     m)
def warn(m):   _emit("warn",   m)
def err(m):    _emit("err",    m)
def info(m):   _emit("info",   m)
def header(m): _emit("header", m)

# ══════════════════════════════════════════════════════════════════════════════
# G. Lock file (Unix; gracefully skipped on Windows)
# ══════════════════════════════════════════════════════════════════════════════
_lock_path: Optional[Path] = None
_lock_fd = None

def acquire_lock() -> None:
    global _lock_path, _lock_fd
    _lock_path = WORKSPACE / ".lock"
    try:
        import fcntl
        _lock_fd = open(_lock_path, "w")
        fcntl.flock(_lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _lock_fd.write(str(os.getpid()))
        _lock_fd.flush()
    except ImportError:
        pass  # Windows — no fcntl
    except (IOError, OSError):
        print("✖  Another instance is already running.")
        print(f"   If you're sure it isn't, delete: {_lock_path}")
        sys.exit(1)

def release_lock() -> None:
    global _lock_fd
    if _lock_fd:
        try:
            import fcntl
            fcntl.flock(_lock_fd, fcntl.LOCK_UN)
            _lock_fd.close()
        except Exception:
            pass
        _lock_fd = None
    if _lock_path and _lock_path.exists():
        try: _lock_path.unlink()
        except Exception: pass

# ══════════════════════════════════════════════════════════════════════════════
# H. Signal handling
# ══════════════════════════════════════════════════════════════════════════════
_progress_ref: dict = {}

def _on_signal(sig, frame):
    warn(f"Signal {sig} — saving progress and exiting …")
    if _progress_ref:
        save_progress(_progress_ref)
    release_lock()
    sys.exit(0)

signal.signal(signal.SIGINT,  _on_signal)
signal.signal(signal.SIGTERM, _on_signal)

# ══════════════════════════════════════════════════════════════════════════════
# I. Atomic writes
# ══════════════════════════════════════════════════════════════════════════════
def atomic_write_bytes(path: Path, data: bytes) -> None:
    path = safe_path(path)
    tmp  = path.with_suffix(path.suffix + ".tmp")
    try:
        tmp.write_bytes(data)
        tmp.replace(path)
    except Exception:
        try: tmp.unlink(missing_ok=True)
        except Exception: pass
        raise

def atomic_write_text(path: Path, text: str) -> None:
    atomic_write_bytes(path, text.encode("utf-8"))

# ══════════════════════════════════════════════════════════════════════════════
# J. Progress file (with .bak)
# ══════════════════════════════════════════════════════════════════════════════
PROGRESS_FILE = WORKSPACE / "progress.json"
PROGRESS_BAK  = WORKSPACE / "progress.json.bak"

def load_progress() -> dict:
    for f in (PROGRESS_FILE, PROGRESS_BAK):
        if f.exists():
            try:
                d = json.loads(f.read_text(encoding="utf-8"))
                if isinstance(d.get("uploaded"), list):
                    return d
            except Exception:
                pass
    return {"uploaded": [], "failed": []}

def save_progress(p: dict) -> None:
    if PROGRESS_FILE.exists():
        try: shutil.copy2(PROGRESS_FILE, PROGRESS_BAK)
        except Exception: pass
    atomic_write_text(PROGRESS_FILE, json.dumps(p, indent=2, ensure_ascii=False))

# ══════════════════════════════════════════════════════════════════════════════
# K. Disk space & file validation
# ══════════════════════════════════════════════════════════════════════════════
MIN_FREE_MB = 200
DIE_FREE_MB = 50
MIN_SB3     = 22
MAX_SB3     = 512 * 1024 * 1024
GH_MAX      = 100 * 1024 * 1024

def check_disk() -> None:
    try:
        free = shutil.disk_usage(WORKSPACE).free // (1024 * 1024)
        if free < DIE_FREE_MB:
            err(f"Only {free} MB free — aborting."); sys.exit(1)
        if free < MIN_FREE_MB:
            warn(f"Low disk space: {free} MB free.")
        else:
            info(f"Disk space OK: {free} MB free.")
    except Exception as e:
        warn(f"Disk check failed: {e}")

def validate_sb3(path: Path) -> tuple:
    """Return (ok: bool, reason: str)."""
    if not path.exists():         return False, "file missing"
    size = path.stat().st_size
    if size < MIN_SB3:            return False, f"too small ({size} B)"
    if size > MAX_SB3:            return False, f"too large ({size//1024//1024} MB)"
    if size > GH_MAX:             return False, f"exceeds GitHub 100 MB limit"
    if not zipfile.is_zipfile(path): return False, "not a valid ZIP/SB3"
    return True, "ok"

def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()

# ══════════════════════════════════════════════════════════════════════════════
# L. Filename helpers
# ══════════════════════════════════════════════════════════════════════════════
def _safe_name(title: str, pid: int) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', title)
    name = re.sub(r'_+', '_', name).strip("_. ")[:100]
    return name or f"project_{pid}"

def _project_folder(title: str, pid: int, used: set) -> str:
    base = _safe_name(title, pid)
    candidate = base
    suffix = 2
    while candidate in used:
        candidate = f"{base}__{pid}" if suffix == 2 else f"{base}__{pid}_{suffix}"
        suffix += 1
    return candidate

# ══════════════════════════════════════════════════════════════════════════════
# M. Metadata builder
# ══════════════════════════════════════════════════════════════════════════════
def _g(obj, *attrs, default=None):
    for a in attrs:
        try:
            v = getattr(obj, a, None)
            if v is not None: return v
        except Exception: pass
    return default

def build_metadata(project, was_shared: bool, ts: str, checksum: str,
                   temporarily_shared: bool = False) -> dict:
    pid   = project.id
    title = _g(project, "title") or f"project_{pid}"

    # creator
    au = _g(project, "author")
    if au is not None and not isinstance(au, str):
        un = _g(au, "username", "login") or "unknown"
        creator = {"username": un, "id": _g(au, "id"),
                   "scratchteam": _g(au, "scratchteam"),
                   "profile_url": f"https://scratch.mit.edu/users/{un}/"}
    else:
        un = au if isinstance(au, str) else (_g(project, "author_username") or "unknown")
        creator = {"username": un, "profile_url": f"https://scratch.mit.edu/users/{un}/"}
    creator = {k: v for k, v in creator.items() if v is not None}

    # stats
    so = _g(project, "stats")
    if so and not isinstance(so, (dict, int, str, float, bool)):
        stats = {k: _g(so, k, default=0) for k in ("views","loves","favorites","remixes","comments")}
        stats.setdefault("favorites", _g(so, "favourites", default=0))
    else:
        stats = {k: _g(project, k, default=0) for k in ("views","loves","favorites","remixes","comments")}
        stats["favorites"] = stats["favorites"] or _g(project, "favourites", default=0)

    hist  = _g(project, "history") or {}
    cr    = _g(project, "created")  or (isinstance(hist,dict) and hist.get("created"))
    mod   = _g(project, "last_modified","modified") or (isinstance(hist,dict) and hist.get("modified"))
    ro    = _g(project, "remix")
    remix = ({"parent": _g(ro,"parent"), "root": _g(ro,"root")}
             if ro and not isinstance(ro,(str,int))
             else {"parent": _g(project,"remix_parent","parent"),
                   "root":   _g(project,"remix_root","root")})
    remix = {k: v for k, v in remix.items() if v is not None} or None

    meta = {
        "project_id":    pid,
        "title":         title,
        "url":           f"https://scratch.mit.edu/projects/{pid}/",
        "thumbnail_url": (_g(project,"thumbnail_url","image")
                         or f"https://cdn2.scratch.mit.edu/get_image/project/{pid}_480x360.png"),
        "creator":             creator,
        "instructions":        _g(project,"instructions",        default=""),
        "notes_and_credits":   _g(project,"notes_and_credits","description", default=""),
        "created":             str(cr)  if cr  else None,
        "last_modified":       str(mod) if mod else None,
        "stats":               stats,
        "was_shared_before_backup": was_shared,
        "is_shared_now":            bool(_g(project,"shared",default=False)),
        "tags":                _g(project,"tags",default=[]),
        "remix":               remix,
        "sb3_sha256":          checksum,
        "backed_up_at":        ts,
        "tool":                "scratch-backup v4",
        "download_method":     "share_fallback" if temporarily_shared else "direct",
    }
    return {k: v for k, v in meta.items() if v is not None}

# ══════════════════════════════════════════════════════════════════════════════
# N. GitHub helpers (retry + back-off + ROBUST CREATION)
# ══════════════════════════════════════════════════════════════════════════════
MAX_RETRY  = 3
RETRY_BASE = 5

def get_or_create_repo(gh: Github, name: str):
    """
    Robustly gets or creates a repository.
    Handles 'already exists' errors gracefully.
    """
    # Sanitize name: if user enters "myuser/myrepo", we just want "myrepo"
    # because create_repo expects just the name.
    clean_name = name.split("/")[-1].strip()
    user = gh.get_user()

    # 1. Try to fetch existing
    try:
        repo = user.get_repo(clean_name)
        info(f"Found existing repo: {repo.full_name}")
        if not repo.private:
            warn("Repo is PUBLIC — consider making it private.")
        return repo
    except UnknownObjectException:
        pass # Not found, proceed to create

    # 2. Try to create
    info(f"Repo '{clean_name}' not found. Creating private repo …")
    try:
        repo = user.create_repo(
            clean_name,
            private=True,
            description="Scratch project backups",
            auto_init=True  # Important: creates initial commit so it's not empty
        )
        ok(f"Created: {repo.full_name}")
        return repo

    except GithubException as e:
        # 3. Handle race condition: "Name already exists" (422)
        # This happens if get_repo failed (e.g. casing issue) but create fails because it exists.
        if e.status == 422:
            warn(f"GitHub says '{clean_name}' already exists. Re-fetching...")
            try:
                return user.get_repo(clean_name)
            except Exception:
                pass # fall through to raise

        if e.status == 403:
            err(f"Permission denied creating repo '{clean_name}'.")
            err("Check your GitHub Token! It must have the 'repo' scope checked.")
        
        raise e

def gh_upload(repo, local: Path, remote: str, msg: str) -> bool:
    try:
        data = local.read_bytes()
    except Exception as e:
        err(f"    Cannot read {local.name}: {e}"); return False

    for attempt in range(1, MAX_RETRY + 1):
        try:
            try:
                ex = repo.get_contents(remote)
                repo.update_file(remote, msg, data, ex.sha)
            except UnknownObjectException:
                repo.create_file(remote, msg, data)
            return True
        except GithubException as e:
            if e.status == 429:
                wait = RETRY_BASE * (2 ** attempt)
                warn(f"    Rate-limited — waiting {wait}s …")
                time.sleep(wait)
                continue
            err(f"    GitHub {e.status}: {e.data}")
        except Exception as e:
            err(f"    Upload error: {e}")
        if attempt < MAX_RETRY:
            time.sleep(RETRY_BASE * attempt)
    err(f"    Gave up after {MAX_RETRY} attempts."); return False

def gh_file_exists(repo, remote: str) -> bool:
    try:
        repo.get_contents(remote); return True
    except Exception:
        return False

# ══════════════════════════════════════════════════════════════════════════════
# O-2. Inject .mjson metadata INTO the .sb3 ZIP
# ══════════════════════════════════════════════════════════════════════════════

MJSON_NAME = "scratch_backup_meta.mjson"
# .mjson is not a filename extension Scratch recognises as code,
# so the editor ignores it but the metadata travels with the file forever.

def inject_mjson_into_sb3(sb3_path: Path, meta: dict) -> bool:
    """
    Add scratch_backup_meta.mjson to the .sb3 ZIP archive in-place.
    Uses an atomic write: copy→add→validate→rename.
    If anything goes wrong the original .sb3 is left untouched.
    Returns True on success, False on any failure (non-fatal).
    """
    sb3_path = safe_path(sb3_path)
    tmp      = sb3_path.with_suffix(".injecting.tmp")
    try:
        mjson_bytes = json.dumps(meta, indent=2, ensure_ascii=False).encode("utf-8")

        with zipfile.ZipFile(sb3_path, "r") as zin:
            with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED,
                                 allowZip64=True) as zout:
                # Copy every existing entry, skipping any stale backup meta
                for item in zin.infolist():
                    if item.filename == MJSON_NAME:
                        continue          # replace with fresh copy
                    zout.writestr(item, zin.read(item.filename))
                # Inject metadata
                zi = zipfile.ZipInfo(MJSON_NAME)
                zi.compress_type = zipfile.ZIP_DEFLATED
                zout.writestr(zi, mjson_bytes)

        # Validate the new archive
        if not zipfile.is_zipfile(tmp):
            raise ValueError("Resulting archive failed ZIP validation")

        tmp.replace(sb3_path)
        _flog("info", f"  Injected {MJSON_NAME} into {sb3_path.name}")
        return True

    except Exception as e:
        warn(f"    Could not inject .mjson — {e}  (original .sb3 untouched)")
        try: tmp.unlink(missing_ok=True)
        except Exception: pass
        return False


# ══════════════════════════════════════════════════════════════════════════════
# O-3. Set real file-system timestamps from Scratch project dates
# ══════════════════════════════════════════════════════════════════════════════

_TS_FORMATS = (
    "%Y-%m-%dT%H:%M:%S.%fZ",
    "%Y-%m-%dT%H:%M:%SZ",
    "%Y-%m-%dT%H:%M:%S.%f",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%d",
)

def _parse_scratch_ts(s: Optional[str]) -> Optional[float]:
    """Parse a Scratch ISO-ish timestamp string into a POSIX float, or None."""
    if not s:
        return None
    # Strip trailing timezone info the simple parsers can't handle
    clean = re.sub(r'[+\-]\d{2}:\d{2}$', '', str(s)).rstrip("Z")
    for fmt in _TS_FORMATS:
        try:
            return datetime.strptime(clean, fmt).timestamp()
        except ValueError:
            continue
    return None

def set_file_timestamps(path: Path, created_str: Optional[str],
                        modified_str: Optional[str]) -> None:
    """
    Set the .sb3 file's atime and mtime to the project's last_modified date
    (falling back to created if modified is absent).
    This makes the file look like it was last saved when Scratch last touched it.
    """
    ts = _parse_scratch_ts(modified_str) or _parse_scratch_ts(created_str)
    if ts is None:
        return
    try:
        os.utime(path, (ts, ts))
        _flog("info", f"  Set file timestamp: {modified_str or created_str}")
    except Exception as e:
        _flog("warning", f"  Could not set timestamp: {e}")


# ══════════════════════════════════════════════════════════════════════════════
# O-4. Download with automatic share→download→unshare fallback
# ══════════════════════════════════════════════════════════════════════════════

SHARE_SETTLE_DELAY = 4.0   # seconds to wait after sharing before downloading

def download_with_share_fallback(session, project, sb3_path: Path) -> tuple:
    """
    Try to download a project.
    If the direct download fails AND the project is not currently shared,
    automatically:
      1. Share the project
      2. Wait for Scratch to propagate the share
      3. Download (with retries)
      4. Unshare again — ALWAYS, even on failure, via a finally block
         with 3 unshare attempts and back-off so we never leave
         a project accidentally public.

    Returns (success: bool, was_temporarily_shared: bool).
    """
    # ── Direct attempt ────────────────────────────────────────────────────────
    if download_project(session, project, sb3_path):
        return True, False

    # ── Check if already shared — if so, nothing more we can do ──────────────
    try:
        is_shared = bool(getattr(project, "shared", False))
    except Exception:
        is_shared = False

    if is_shared:
        err("    Download failed (project is shared but still unreachable).")
        return False, False

    # ── Share → download → unshare fallback ──────────────────────────────────
    info("    Direct download failed — trying share→download→unshare fallback …")
    temp_shared = False
    success     = False

    try:
        # Share
        try:
            project.share()
            temp_shared = True
            info(f"    Temporarily shared. Waiting {SHARE_SETTLE_DELAY}s for Scratch …")
            time.sleep(SHARE_SETTLE_DELAY)
        except Exception as share_err:
            warn(f"    Could not share project for fallback: {share_err}")
            return False, False

        # Download again (download_project already retries internally)
        success = download_project(session, project, sb3_path)
        if success:
            ok("    ✔ Downloaded via share fallback")
        else:
            err("    Download still failed after sharing.")
        return success, temp_shared

    finally:
        # Unshare — always, regardless of download outcome
        if temp_shared:
            unshared = False
            for attempt in range(1, 4):
                try:
                    project.unshare()
                    ok(f"    Re-unshared ✓ (fallback cleanup, attempt {attempt})")
                    unshared = True
                    time.sleep(SCRATCH_DELAY)
                    break
                except Exception as ue:
                    if attempt < 3:
                        wait = SCRATCH_DELAY * attempt
                        warn(f"    Unshare attempt {attempt} failed: {ue} — retrying in {wait}s …")
                        time.sleep(wait)
                    else:
                        err(f"    ⚠  COULD NOT RE-UNSHARE after 3 attempts: {ue}")
                        err("    ⚠  PROJECT MAY STILL BE PUBLIC — check Scratch manually!")
                        _flog("error", f"FAILED TO UNSHARE project id={project.id} — check immediately!")
            if unshared:
                _flog("info", f"  Share-fallback cleanup complete for id={project.id}")
# ══════════════════════════════════════════════════════════════════════════════
# O. Download helper (retry + validation)  — used by O-4 above
# ══════════════════════════════════════════════════════════════════════════════
SCRATCH_DELAY = 2.0
GITHUB_DELAY  = 1.5

def download_project(session_obj, project, sb3_path: Path) -> bool:
    """
    Authenticated SB3 download using the original scratchattach login session.
    """
    sb3_path = safe_path(sb3_path)
    tmp_path = sb3_path.with_suffix(".sb3.tmp")
    project_id = project.id

    try:
        req_session = session_obj._session  # this is requests.Session
    except Exception as e:
        err(f"    Could not access scratch session: {e}")
        return False

    url = f"https://projects.scratch.mit.edu/{project_id}"

    for attempt in range(1, MAX_RETRY + 1):
        try:
            r = req_session.get(url, timeout=30)

            if r.status_code != 200:
                raise ValueError(f"HTTP {r.status_code}")

            if not r.content or len(r.content) < MIN_SB3:
                raise ValueError("Response too small / invalid SB3")

            tmp_path.write_bytes(r.content)

            valid, reason = validate_sb3(tmp_path)
            if not valid:
                tmp_path.unlink(missing_ok=True)
                raise ValueError(f"Invalid SB3: {reason}")

            tmp_path.replace(sb3_path)
            return True

        except Exception as e:
            err(f"    Download attempt {attempt}/{MAX_RETRY}: {e}")
            tmp_path.unlink(missing_ok=True)
            if attempt < MAX_RETRY:
                time.sleep(RETRY_BASE * attempt)

    return False
def safe_delete(path: Path, repo, remote: str) -> bool:
    """Delete local file only after confirming GitHub has it."""
    if gh_file_exists(repo, remote):
        try:
            safe_path(path)
            path.unlink(missing_ok=True)
            _flog("info", f"Deleted confirmed local: {path.name}")
            return True
        except Exception as e:
            warn(f"    Could not delete {path.name}: {e}")
    else:
        warn(f"    Keeping {path.name} locally — GitHub not confirmed.")
    return False

# ══════════════════════════════════════════════════════════════════════════════
# P. Config persistence (username + repo only — never passwords)
# ══════════════════════════════════════════════════════════════════════════════
CONFIG_FILE = WORKSPACE / "config.json"

def load_config() -> dict:
    if CONFIG_FILE.exists():
        try:
            return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}

def save_config(d: dict) -> None:
    # Explicitly exclude anything that looks like a secret
    safe = {k: v for k, v in d.items()
            if k not in ("scratch_pass", "gh_token", "password", "token")}
    try:
        atomic_write_text(CONFIG_FILE, json.dumps(safe, indent=2))
    except Exception:
        pass

# ══════════════════════════════════════════════════════════════════════════════
# Q. Paginated project fetch
# ══════════════════════════════════════════════════════════════════════════════
def fetch_all_projects(me) -> list:
    all_p, offset, ps = [], 0, 40
    info("Fetching your project list …")
    while True:
        try:
            page = me.projects(limit=ps, offset=offset)
        except Exception as e:
            warn(f"  Pagination error at offset {offset}: {e}"); break
        if not page: break
        all_p.extend(page)
        info(f"  … {len(all_p)} found so far")
        if len(page) < ps: break
        offset += ps
        time.sleep(1)
    return all_p

# ══════════════════════════════════════════════════════════════════════════════
# R. Core backup runner  (callback-based, runs inside a thread or directly)
# ══════════════════════════════════════════════════════════════════════════════
def run_backup_core(
    creds: dict,
    progress_fn: Optional[Callable] = None,   # (current, total)
    project_fn:  Optional[Callable] = None,   # (pid, name, status, size_kb)
    stats_fn:    Optional[Callable] = None,   # (done, failed, total)
    stop_event:  Optional[threading.Event] = None,
    confirm_unshare_fn: Optional[Callable] = None,  # (count) -> bool
    result_queue: Optional[queue.Queue] = None,      # GUI queue for "finished"/"error"
) -> tuple:
    """
    Run the full backup.  Returns (done, failed).
    All user-visible output goes through ok/warn/err/info/header which call _emit_fn.
    """
    scratch_user = creds["scratch_user"]
    scratch_pass = creds["scratch_pass"]
    gh_token     = creds["gh_token"]
    gh_repo_name = creds["gh_repo_name"]
    do_unshare   = creds.get("do_unshare", False)

    def _cancelled():
        return stop_event is not None and stop_event.is_set()

    # ── Login ─────────────────────────────────────────────────────────────────
    header("Step 1 / 4 — Logging in")
    info("Scratch …")
    try:
        session = sa.login(scratch_user, scratch_pass)
        ok(f"Logged in to Scratch as  {scratch_user}")
    except Exception as e:
        err(f"Scratch login failed: {e}")
        if result_queue: result_queue.put(("error", f"Scratch login failed: {e}", ""))
        return 0, 0

    info("GitHub …")
    try:
        gh       = Github(gh_token)
        gh_user  = gh.get_user()
        gh_login = gh_user.login
        ok(f"Logged in to GitHub as   {gh_login}")
    except Exception as e:
        err(f"GitHub login failed: {e}")
        if result_queue: result_queue.put(("error", f"GitHub login failed: {e}", ""))
        return 0, 0

    # ── Repo setup ────────────────────────────────────────────────────────────
    header("Step 2 / 4 — Setting up GitHub repo")
    try:
        repo = get_or_create_repo(gh, gh_repo_name)
    except Exception as e:
        err(f"Repo setup failed: {e}")
        if result_queue: result_queue.put(("error", f"Repo setup failed: {e}", ""))
        return 0, 0

    # ── Fetch projects ────────────────────────────────────────────────────────
    header("Step 3 / 4 — Fetching projects from Scratch")
    try:
    # ── Fetch ALL projects from My Stuff ───────────────────────────────
        header("Step 3 / 4 — Fetching projects from Scratch (My Stuff)")

        projects = []
        page = 1

        while True:
            try:
                batch = session.mystuff_projects(
                    "all",
                    page=page,
                    sort_by="",
                    descending=True
                )
            except Exception as e:
                err(f"Failed fetching My Stuff page {page}: {e}")
                break

            if not batch:
                break

            projects.extend(batch)
            info(f"  … {len(projects)} found so far")
            page += 1
            time.sleep(1)

        if not projects:
            warn("No projects found — nothing to back up.")
            if result_queue:
                result_queue.put(("finished", 0, 0))
            return 0, 0

        ok(f"Found {len(projects)} project(s)")
    except Exception as e:
            err(f"Failed to fetch projects: {e}")
            if result_queue: result_queue.put(("error", f"Fetch failed: {e}", ""))
            return 0, 0

        if not projects:
            warn("No projects found — nothing to back up.")
            if result_queue: result_queue.put(("finished", 0, 0))
            return 0, 0
        ok(f"Found {len(projects)} project(s)")
        # ── Force-share ALL projects before backup ─────────────────────────
    header("Sharing all projects before backup")

    shared_count = 0
    share_failed = 0

    for project in projects:
        try:
            if not getattr(project, "shared", False):
                project.share()
                shared_count += 1
                info(f"  Shared: {project.title} (id {project.id})")
                time.sleep(SCRATCH_DELAY)
        except Exception as e:
            share_failed += 1
            warn(f"  Could not share {project.title} (id {project.id}): {e}")

    ok(f"Shared {shared_count} project(s)")
    if share_failed:
        warn(f"{share_failed} project(s) failed to share")

    # ── Confirm unshare ───────────────────────────────────────────────────────
    if do_unshare:
        shared_count = sum(1 for p in projects if getattr(p,"shared",False))
        if shared_count:
            if confirm_unshare_fn:
                do_unshare = confirm_unshare_fn(shared_count)
            else:
                warn(f"{shared_count} project(s) are shared publicly.")
                do_unshare = input("Type YES to confirm unsharing: ").strip() == "YES"
            if do_unshare:
                info(f"Will unshare {shared_count} project(s).")
            else:
                info("Unsharing cancelled.")
        else:
            info("No shared projects found.")
            do_unshare = False

    # ── Progress / skip already done ──────────────────────────────────────────
    progress  = load_progress()
    _progress_ref.update(progress)
    done_ids  = set(progress["uploaded"])
    remaining = [p for p in projects if str(p.id) not in done_ids]
    if done_ids:
        info(f"{len(done_ids)} already backed up — skipping.")
    if not remaining:
        ok("All projects already backed up!")
        if result_queue: result_queue.put(("finished", len(done_ids), 0))
        return len(done_ids), 0
    info(f"{len(remaining)} to back up now.")

    # Notify GUI of full project list so it can build the table
    if project_fn:
        for p in remaining:
            project_fn(p.id, getattr(p,"title",None) or f"project_{p.id}",
                       "Pending", None)

    check_disk()

    tmp = WORKSPACE / "tmp"
    tmp.mkdir(exist_ok=True)
    try: tmp.chmod(0o700)
    except Exception: pass

    # ── Main loop ─────────────────────────────────────────────────────────────
    header("Step 4 / 4 — Downloading, validating, uploading")

    on_disk: list = []   # [(local_path, remote_path)]
    used:    set  = set()
    total = len(remaining)
    done = failed = 0

    for i, project in enumerate(remaining, 1):
        if _cancelled():
            warn("Backup cancelled by user."); break

        pid   = project.id
        title = getattr(project,"title",None) or f"project_{pid}"

        folder    = _project_folder(title, pid, used)
        used.add(folder)
        sb3_name  = f"{folder}.sb3"
        json_name = f"{folder}.json"
        sb3_local  = tmp / sb3_name
        json_local = tmp / json_name

        header(f"[{i}/{total}] {title}  (id: {pid})")
        if project_fn: project_fn(pid, title, "Downloading…", None)
        if progress_fn: progress_fn(i - 1, total)
        if stats_fn: stats_fn(done, failed, total)

        # snapshot shared status
        was_shared = False
        try: was_shared = bool(getattr(project,"shared",False))
        except Exception: pass

        # unshare
        if do_unshare and was_shared:
            try:
                project.unshare(); ok("    Unshared ✓")
                time.sleep(SCRATCH_DELAY)
            except Exception as e:
                warn(f"    Could not unshare: {e}")

        # ── Download (with automatic share→dl→unshare fallback) ──────────────
        info("    Downloading .sb3 …")
        dl_ok = download_project(session, project, sb3_local)
        temp_shared = False
        if not dl_ok:
            err(f"    All download strategies failed — skipping.")
            progress["failed"].append({"id":str(pid),"title":title,"error":"download failed"})
            save_progress(progress); _progress_ref.update(progress)
            if project_fn: project_fn(pid, title, "✖ Failed", None)
            failed += 1; continue

        size_kb  = sb3_local.stat().st_size // 1024
        checksum = sha256_of(sb3_local)
        ok(f"    OK  {size_kb} KB  sha256:{checksum[:10]}…")
        on_disk.append((sb3_local, f"projects/{folder}/{sb3_name}"))
        if project_fn: project_fn(pid, title, "Uploading…", size_kb)
        time.sleep(SCRATCH_DELAY)

        # ── Build metadata ────────────────────────────────────────────────────
        ts  = datetime.now(timezone.utc).isoformat()
        cr  = _g(project, "created")
        mod = _g(project, "last_modified", "modified")
        try:
            meta = build_metadata(project, was_shared, ts, checksum,
                                  temporarily_shared=temp_shared)
        except Exception as e:
            warn(f"    Metadata build error: {e} — using minimal fallback")
            meta = {"project_id": pid, "title": title, "sb3_sha256": checksum,
                    "backed_up_at": ts, "download_method":
                    "share_fallback" if temp_shared else "direct",
                    "metadata_error": str(e)}

        # ── Inject .mjson directly into the .sb3 ZIP ─────────────────────────
        info("    Injecting metadata into .sb3 …")
        injected = inject_mjson_into_sb3(sb3_local, meta)
        if injected:
            # Recompute checksum now that file has changed
            meta["sb3_sha256_with_meta"] = sha256_of(sb3_local)
            ok(f"    {MJSON_NAME} injected ✓")
        else:
            warn("    Could not inject .mjson — continuing without it")

        # ── Set real file-system timestamps ───────────────────────────────────
        set_file_timestamps(sb3_local,
                            str(cr)  if cr  else None,
                            str(mod) if mod else None)

        # ── Write sidecar .json for easy reading on GitHub ────────────────────
        try:
            atomic_write_text(json_local,
                              json.dumps(meta, indent=2, ensure_ascii=False))
            ok(f"    Metadata sidecar written ({len(meta)} fields)")
        except Exception as e:
            warn(f"    Sidecar write error: {e}")
            try:
                atomic_write_text(json_local,
                                  json.dumps({"project_id": pid, "title": title,
                                              "sb3_sha256": checksum,
                                              "backed_up_at": ts,
                                              "error": str(e)}, indent=2))
            except Exception: pass

        # upload
        remote_sb3  = f"projects/{folder}/{sb3_name}"
        remote_json = f"projects/{folder}/{json_name}"
        msg         = f"Backup: {title} (id {pid})"

        sb3_ok  = gh_upload(repo, sb3_local,  remote_sb3,  msg)
        time.sleep(GITHUB_DELAY)
        json_ok = gh_upload(repo, json_local, remote_json, msg + " [meta]")
        time.sleep(GITHUB_DELAY)

        try: safe_path(json_local); json_local.unlink(missing_ok=True)
        except Exception: pass

        if sb3_ok:
            ok(f"    Uploaded → projects/{folder}/")
            progress["uploaded"].append(str(pid))
            save_progress(progress); _progress_ref.update(progress)
            done += 1
            if project_fn: project_fn(pid, title, "✔ Done", size_kb)
        else:
            err("    Upload failed — will retry on next run.")
            progress["failed"].append({"id":str(pid),"title":title,"error":"upload failed"})
            save_progress(progress); _progress_ref.update(progress)
            failed += 1
            if project_fn: project_fn(pid, title, "✖ Failed", size_kb)

        if not json_ok:
            warn("    Metadata upload failed (sb3 saved)")

        # disk cap
        while len(on_disk) >= 10:
            old_local, old_remote = on_disk.pop(0)
            if old_local.exists():
                safe_delete(old_local, repo, old_remote)

    # cleanup
    info("Cleaning up …")
    for lp, rp in on_disk:
        if lp.exists(): safe_delete(lp, repo, rp)
    for f in tmp.glob("*.tmp"):
        try: safe_path(f); f.unlink()
        except Exception: pass
    try: tmp.rmdir()
    except Exception: pass

    if progress_fn: progress_fn(total, total)
    if stats_fn:    stats_fn(done, failed, total)

    # summary
    header("━━ Done!")
    ok(f"Total:      {len(projects)}")
    ok(f"This run:   {done} backed up")
    if failed: warn(f"Failed:     {failed}")
    if progress["failed"]:
        for f in progress["failed"]:
            warn(f"  • {f.get('title','?')} (id {f.get('id','?')}) — {f.get('error','?')}")
    info(f"Workspace:  {WORKSPACE}")
    if _log_file: info(f"Log:        {_log_file}")

    if result_queue: result_queue.put(("finished", done, failed))
    return done, failed

# ══════════════════════════════════════════════════════════════════════════════
# S. Backup thread
# ══════════════════════════════════════════════════════════════════════════════
class BackupThread(threading.Thread):
    def __init__(self, creds: dict, gui_queue: queue.Queue,
                 stop_event: threading.Event):
        super().__init__(daemon=True)
        self.creds      = creds
        self.q          = gui_queue
        self.stop_event = stop_event
        self._unshare_event  = threading.Event()
        self._unshare_result = [False]

    def _emit_fn(self, level: str, msg: str) -> None:
        self.q.put(("log", level, msg))

    def _progress(self, cur: int, total: int) -> None:
        self.q.put(("progress", cur, total))

    def _project(self, pid, name, status, size_kb) -> None:
        self.q.put(("project_status", pid, name, status, size_kb))

    def _stats(self, done, failed, total) -> None:
        self.q.put(("stats", done, failed, total))

    def _confirm_unshare(self, count: int) -> bool:
        self._unshare_event.clear()
        self._unshare_result[0] = False
        self.q.put(("confirm_unshare", count,
                    self._unshare_event, self._unshare_result))
        self._unshare_event.wait(timeout=120)
        return self._unshare_result[0]

    def run(self) -> None:
        global _emit_fn
        _emit_fn = self._emit_fn
        try:
            run_backup_core(
                self.creds,
                progress_fn=self._progress,
                project_fn=self._project,
                stats_fn=self._stats,
                stop_event=self.stop_event,
                confirm_unshare_fn=self._confirm_unshare,
                result_queue=self.q,
            )
        except Exception as e:
            self.q.put(("error", str(e), traceback.format_exc()))
        finally:
            _emit_fn = None

# ══════════════════════════════════════════════════════════════════════════════
# T. GUI
# ══════════════════════════════════════════════════════════════════════════════
if HAS_TK:

    # ── colour palette ────────────────────────────────────────────────────────
    PAL = {
        "bg":      "#f0f4f8",
        "surface": "#ffffff",
        "border":  "#cbd5e1",
        "accent":  "#6d28d9",
        "accent2": "#7c3aed",
        "ok":      "#16a34a",
        "warn":    "#d97706",
        "err":     "#dc2626",
        "info":    "#2563eb",
        "header":  "#7c3aed",
        "text":    "#1e293b",
        "muted":   "#64748b",
        "log_bg":  "#0f172a",
        "log_fg":  "#e2e8f0",
    }

    # ── show/hide password toggle ─────────────────────────────────────────────
    def _make_secret_row(parent, label: str, var: tk.StringVar,
                         row: int, hint: str = "") -> None:
        ttk.Label(parent, text=label).grid(row=row, column=0,
                                           sticky="e", padx=(0,8), pady=5)
        entry = ttk.Entry(parent, textvariable=var, show="•", width=38)
        entry.grid(row=row, column=1, sticky="ew", pady=5)

        def toggle():
            entry.config(show="" if entry.cget("show") == "•" else "•")
        ttk.Button(parent, text="👁", width=3, command=toggle).grid(
            row=row, column=2, padx=(4,0), pady=5)

        if hint:
            ttk.Label(parent, text=hint, foreground=PAL["muted"],
                      font=("TkDefaultFont", 8)).grid(
                row=row+1, column=1, sticky="w", padx=2)

    class ScratchBackupApp:
        def __init__(self, root: tk.Tk):
            self.root       = root
            self.q          = queue.Queue()
            self.stop_event = threading.Event()
            self.thread: Optional[BackupThread] = None
            self.cfg        = load_config()
            self._rows: dict = {}   # pid -> treeview iid

            self._build_window()
            self._build_styles()
            self._build_menu()
            self._build_ui()
            self._load_cfg()
            self._poll()

        # ── window ────────────────────────────────────────────────────────────
        def _build_window(self) -> None:
            self.root.title("scratch-backup")
            self.root.geometry("1000x760")
            self.root.minsize(820, 620)
            self.root.configure(bg=PAL["bg"])
            # center
            self.root.update_idletasks()
            sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
            x = (sw - 1000) // 2
            y = (sh - 760)  // 2
            self.root.geometry(f"1000x760+{x}+{y}")
            self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        def _build_styles(self) -> None:
            st = ttk.Style()
            st.theme_use("clam")
            st.configure("TFrame",        background=PAL["bg"])
            st.configure("Card.TFrame",   background=PAL["surface"],
                         relief="flat")
            st.configure("TLabelframe",   background=PAL["surface"],
                         foreground=PAL["text"])
            st.configure("TLabelframe.Label", background=PAL["surface"],
                         foreground=PAL["accent"], font=("TkDefaultFont",9,"bold"))
            st.configure("TLabel",        background=PAL["surface"],
                         foreground=PAL["text"])
            st.configure("Bg.TLabel",     background=PAL["bg"])
            st.configure("TEntry",        fieldbackground="white")
            st.configure("TCheckbutton",  background=PAL["surface"])
            st.configure("Accent.TButton",
                         background=PAL["accent"], foreground="white",
                         font=("TkDefaultFont",10,"bold"))
            st.map("Accent.TButton",
                   background=[("active", PAL["accent2"]),
                                ("disabled", PAL["border"])])
            st.configure("Danger.TButton",
                         background="#dc2626", foreground="white",
                         font=("TkDefaultFont",9,"bold"))
            st.map("Danger.TButton",
                   background=[("active","#b91c1c"),("disabled",PAL["border"])])
            st.configure("OK.Horizontal.TProgressbar",
                         troughcolor=PAL["border"],
                         background=PAL["ok"])

        # ── menu ──────────────────────────────────────────────────────────────
        def _build_menu(self) -> None:
            mb = tk.Menu(self.root, bg=PAL["surface"])
            fm = tk.Menu(mb, tearoff=0)
            fm.add_command(label="Open workspace folder",
                           command=self._open_workspace)
            fm.add_command(label="View log file",
                           command=self._view_log)
            fm.add_separator()
            fm.add_command(label="Clear progress (re-backup all)",
                           command=self._clear_progress)
            fm.add_separator()
            fm.add_command(label="Exit", command=self._on_close)
            mb.add_cascade(label="File", menu=fm)
            hm = tk.Menu(mb, tearoff=0)
            hm.add_command(label="About", command=self._about)
            mb.add_cascade(label="Help", menu=hm)
            self.root.config(menu=mb)

        # ── outer UI ──────────────────────────────────────────────────────────
        def _build_ui(self) -> None:
            # title banner
            banner = tk.Frame(self.root, bg=PAL["accent"], height=54)
            banner.pack(fill="x")
            banner.pack_propagate(False)
            tk.Label(banner, text="  🐱  scratch-backup",
                     bg=PAL["accent"], fg="white",
                     font=("TkDefaultFont", 15, "bold")).pack(side="left",
                                                               padx=16, pady=10)
            tk.Label(banner, text="v3  —  private GitHub backup",
                     bg=PAL["accent"], fg="#c4b5fd",
                     font=("TkDefaultFont", 9)).pack(side="left")

            # notebook
            self.nb = ttk.Notebook(self.root)
            self.nb.pack(fill="both", expand=True, padx=12, pady=10)

            self._tab_setup  = ttk.Frame(self.nb)
            self._tab_backup = ttk.Frame(self.nb)
            self.nb.add(self._tab_setup,  text="  ⚙  Setup  ")
            self.nb.add(self._tab_backup, text="  ▶  Backup  ")

            self._build_setup_tab()
            self._build_backup_tab()

            # status bar
            sb = tk.Frame(self.root, bg=PAL["border"], height=1)
            sb.pack(fill="x")
            self._status_var = tk.StringVar(value="Ready.")
            tk.Label(self.root, textvariable=self._status_var,
                     bg=PAL["bg"], fg=PAL["muted"],
                     font=("TkDefaultFont", 8),
                     anchor="w").pack(fill="x", padx=14, pady=(2,4))

        # ── Setup tab ─────────────────────────────────────────────────────────
        def _build_setup_tab(self) -> None:
            outer = ttk.Frame(self._tab_setup, padding=20)
            outer.pack(fill="both", expand=True)

            # ─ Scratch ──────────────────────────────────────────────────────
            sf = ttk.LabelFrame(outer, text="Scratch account", padding=14)
            sf.pack(fill="x", pady=(0,10))
            sf.columnconfigure(1, weight=1)

            ttk.Label(sf, text="Username").grid(
                row=0, column=0, sticky="e", padx=(0,8), pady=5)
            self._s_user = tk.StringVar()
            ttk.Entry(sf, textvariable=self._s_user, width=38).grid(
                row=0, column=1, columnspan=2, sticky="ew", pady=5)

            self._s_pass = tk.StringVar()
            _make_secret_row(sf, "Password", self._s_pass, row=1)

            # ─ GitHub ───────────────────────────────────────────────────────
            gf = ttk.LabelFrame(outer, text="GitHub", padding=14)
            gf.pack(fill="x", pady=(0,10))
            gf.columnconfigure(1, weight=1)

            self._gh_token = tk.StringVar()
            _make_secret_row(gf, "Personal token", self._gh_token, row=0,
                             hint="github.com/settings/tokens/new  →  check 'repo'")

            ttk.Label(gf, text="Repo name").grid(
                row=2, column=0, sticky="e", padx=(0,8), pady=5)
            self._gh_repo = tk.StringVar()
            ttk.Entry(gf, textvariable=self._gh_repo, width=38).grid(
                row=2, column=1, columnspan=2, sticky="ew", pady=5)
            ttk.Label(gf, text="Will be created as private if it doesn't exist.",
                      foreground=PAL["muted"],
                      font=("TkDefaultFont",8)).grid(
                row=3, column=1, sticky="w", padx=2)

            # ─ Options ──────────────────────────────────────────────────────
            of = ttk.LabelFrame(outer, text="Options", padding=14)
            of.pack(fill="x", pady=(0,16))
            self._do_unshare = tk.BooleanVar(value=False)
            ttk.Checkbutton(of,
                text="Unshare all currently-shared projects  "
                     "(you will be asked to confirm)",
                variable=self._do_unshare).pack(anchor="w")

            # ─ Workspace info ────────────────────────────────────────────────
            wf = ttk.LabelFrame(outer, text="Workspace (all files go here)", padding=10)
            wf.pack(fill="x", pady=(0,16))
            ttk.Label(wf, text=str(WORKSPACE),
                      foreground=PAL["muted"],
                      font=("Courier",8)).pack(anchor="w")

            # ─ Buttons ──────────────────────────────────────────────────────
            bf = ttk.Frame(outer)
            bf.pack(fill="x")
            self._test_btn = ttk.Button(bf, text="🔍  Test credentials",
                                        command=self._test_credentials)
            self._test_btn.pack(side="left", padx=(0,8))

            self._start_btn = ttk.Button(bf, text="▶  Start backup",
                                         style="Accent.TButton",
                                         command=self._start_backup)
            self._start_btn.pack(side="right")

        # ── Backup tab ────────────────────────────────────────────────────────
        def _build_backup_tab(self) -> None:
            outer = ttk.Frame(self._tab_backup, padding=12)
            outer.pack(fill="both", expand=True)

            # ─ Stats row ────────────────────────────────────────────────────
            sf = ttk.LabelFrame(outer, text="Progress", padding=10)
            sf.pack(fill="x", pady=(0,8))

            statrow = ttk.Frame(sf)
            statrow.pack(fill="x")
            self._lbl_total     = self._stat_label(statrow, "Total",     "—")
            self._lbl_done      = self._stat_label(statrow, "Done",      "—", PAL["ok"])
            self._lbl_failed    = self._stat_label(statrow, "Failed",    "—", PAL["err"])
            self._lbl_remaining = self._stat_label(statrow, "Remaining", "—")

            self._pbar_var = tk.DoubleVar(value=0)
            self._pbar = ttk.Progressbar(sf, variable=self._pbar_var,
                                         maximum=100,
                                         style="OK.Horizontal.TProgressbar",
                                         length=400)
            self._pbar.pack(fill="x", pady=(8,4))

            self._cur_var = tk.StringVar(value="")
            ttk.Label(sf, textvariable=self._cur_var,
                      foreground=PAL["muted"],
                      font=("TkDefaultFont",8)).pack(anchor="w")

            # ─ PanedWindow (tree + log) ─────────────────────────────────────
            pw = ttk.PanedWindow(outer, orient="vertical")
            pw.pack(fill="both", expand=True, pady=(0,8))

            # treeview
            tf = ttk.LabelFrame(pw, text="Projects", padding=4)
            pw.add(tf, weight=2)

            cols = ("name","pid","status","size")
            self._tree = ttk.Treeview(tf, columns=cols,
                                      show="headings", height=8)
            self._tree.heading("name",   text="Project name")
            self._tree.heading("pid",    text="ID")
            self._tree.heading("status", text="Status")
            self._tree.heading("size",   text="Size")
            self._tree.column("name",   width=360, stretch=True)
            self._tree.column("pid",    width=110, anchor="center")
            self._tree.column("status", width=130, anchor="center")
            self._tree.column("size",   width=80,  anchor="e")

            vsb = ttk.Scrollbar(tf, orient="vertical",
                                command=self._tree.yview)
            self._tree.configure(yscrollcommand=vsb.set)
            self._tree.pack(side="left", fill="both", expand=True)
            vsb.pack(side="right", fill="y")

            # colour tags for tree rows
            self._tree.tag_configure("done",    background="#dcfce7")
            self._tree.tag_configure("failed",  background="#fee2e2")
            self._tree.tag_configure("working", background="#fef9c3")
            self._tree.tag_configure("pending", background=PAL["surface"])

            # log
            lf = ttk.LabelFrame(pw, text="Log", padding=4)
            pw.add(lf, weight=1)

            self._log = scrolledtext.ScrolledText(
                lf, state="disabled", wrap="word",
                bg=PAL["log_bg"], fg=PAL["log_fg"],
                font=("Courier", 9),
                insertbackground=PAL["log_fg"],
                relief="flat", padx=8, pady=6)
            self._log.pack(fill="both", expand=True)

            # colour tags for log
            for tag, colour in (
                ("ok",     PAL["ok"]),
                ("warn",   PAL["warn"]),
                ("err",    PAL["err"]),
                ("info",   PAL["info"]),
                ("header", PAL["header"]),
            ):
                self._log.tag_configure(tag, foreground=colour)
            self._log.tag_configure("header",
                                    font=("Courier",9,"bold"),
                                    foreground=PAL["header"])

            # ─ Buttons ──────────────────────────────────────────────────────
            bf = ttk.Frame(outer)
            bf.pack(fill="x")

            self._stop_btn = ttk.Button(bf, text="⏹  Stop backup",
                                        style="Danger.TButton",
                                        state="disabled",
                                        command=self._stop_backup)
            self._stop_btn.pack(side="left", padx=(0,8))

            ttk.Button(bf, text="📁  Open workspace",
                       command=self._open_workspace).pack(side="left")

            ttk.Button(bf, text="🔄  Reset progress",
                       command=self._clear_progress).pack(side="right")

        # ── stat-label helper ─────────────────────────────────────────────────
        def _stat_label(self, parent, title: str, val: str,
                        colour: str = "") -> tk.StringVar:
            f = ttk.Frame(parent, padding=(0,0,24,0))
            f.pack(side="left")
            ttk.Label(f, text=title,
                      foreground=PAL["muted"],
                      font=("TkDefaultFont",8)).pack()
            var = tk.StringVar(value=val)
            kw = {"textvariable": var,
                  "font": ("TkDefaultFont",18,"bold")}
            if colour:
                kw["foreground"] = colour
            ttk.Label(f, **kw).pack()
            return var

        # ── config load/save ──────────────────────────────────────────────────
        def _load_cfg(self) -> None:
            self._s_user.set(self.cfg.get("scratch_username", ""))
            self._gh_repo.set(self.cfg.get("gh_repo_name", ""))
            self._do_unshare.set(self.cfg.get("do_unshare", False))

        def _save_cfg(self) -> None:
            save_config({
                "scratch_username": self._s_user.get().strip(),
                "gh_repo_name":     self._gh_repo.get().strip(),
                "do_unshare":       self._do_unshare.get(),
            })

        # ── validation ────────────────────────────────────────────────────────
        def _gather_creds(self) -> Optional[dict]:
            u = self._s_user.get().strip()
            p = self._s_pass.get()
            t = self._gh_token.get().strip()
            r = self._gh_repo.get().strip()
            errors = []
            if not u: errors.append("Scratch username is required.")
            if not p: errors.append("Scratch password is required.")
            if not t: errors.append("GitHub token is required.")
            if not r: errors.append("GitHub repo name is required.")
            if errors:
                messagebox.showerror("Missing fields", "\n".join(errors))
                return None
            return {"scratch_user": u, "scratch_pass": p,
                    "gh_token": t, "gh_repo_name": r,
                    "do_unshare": self._do_unshare.get()}

        # ── test credentials ──────────────────────────────────────────────────
        def _test_credentials(self) -> None:
            creds = self._gather_creds()
            if not creds: return
            self._test_btn.config(state="disabled", text="Testing …")
            self._set_status("Testing credentials …")

            def _run():
                results = []
                # Scratch
                try:
                    s = sa.login(creds["scratch_user"], creds["scratch_pass"])
                    results.append(("✔ Scratch", f"Logged in as  {creds['scratch_user']}", True))
                except Exception as e:
                    results.append(("✖ Scratch", str(e), False))
                # GitHub
                try:
                    g = Github(creds["gh_token"])
                    u = g.get_user().login
                    results.append(("✔ GitHub", f"Logged in as  {u}", True))
                except Exception as e:
                    results.append(("✖ GitHub", str(e), False))
                self.q.put(("test_done", results))

            threading.Thread(target=_run, daemon=True).start()

        # ── start backup ──────────────────────────────────────────────────────
        def _start_backup(self) -> None:
            if self.thread and self.thread.is_alive():
                messagebox.showinfo("Already running", "Backup is already in progress.")
                return
            creds = self._gather_creds()
            if not creds: return
            self._save_cfg()

            # reset table + log
            for item in self._tree.get_children():
                self._tree.delete(item)
            self._rows.clear()
            self._log.config(state="normal")
            self._log.delete("1.0", "end")
            self._log.config(state="disabled")
            self._lbl_total.set("—"); self._lbl_done.set("—")
            self._lbl_failed.set("—"); self._lbl_remaining.set("—")
            self._pbar_var.set(0)
            self._cur_var.set("")

            self.nb.select(1)  # switch to backup tab
            self._start_btn.config(state="disabled")
            self._stop_btn.config(state="normal")
            self._set_status("Backup running …")

            self.stop_event.clear()
            self.thread = BackupThread(creds, self.q, self.stop_event)
            self.thread.start()

        def _stop_backup(self) -> None:
            if self.thread and self.thread.is_alive():
                if messagebox.askyesno("Stop backup",
                                       "Stop after the current project finishes?"):
                    self.stop_event.set()
                    self._stop_btn.config(state="disabled")
                    self._log_line("warn", "Stop requested — finishing current project …")

        # ── queue poll (runs in main thread every 100 ms) ─────────────────────
        def _poll(self) -> None:
            try:
                while True:
                    msg = self.q.get_nowait()
                    self._handle(msg)
            except queue.Empty:
                pass
            self.root.after(100, self._poll)

        def _handle(self, msg: tuple) -> None:
            kind = msg[0]

            if kind == "log":
                _, level, text = msg
                self._log_line(level, text)

            elif kind == "progress":
                _, cur, total = msg
                pct = (cur / total * 100) if total else 0
                self._pbar_var.set(pct)

            elif kind == "project_status":
                _, pid, name, status, size_kb = msg
                self._update_row(pid, name, status, size_kb)

            elif kind == "stats":
                _, done, failed, total = msg
                self._lbl_total.set(str(total))
                self._lbl_done.set(str(done))
                self._lbl_failed.set(str(failed))
                remaining = total - done - failed
                self._lbl_remaining.set(str(max(remaining, 0)))

            elif kind == "finished":
                _, done, failed = msg
                self._pbar_var.set(100)
                self._start_btn.config(state="normal")
                self._stop_btn.config(state="disabled")
                self._lbl_done.set(str(done))
                self._lbl_failed.set(str(failed))
                self._lbl_remaining.set("0")
                self._cur_var.set("Backup complete.")
                title = "Backup complete" if not failed else "Backup complete (with errors)"
                msg_txt = (f"{done} project(s) backed up successfully." +
                           (f"\n{failed} failed — re-run to retry." if failed else ""))
                messagebox.showinfo(title, msg_txt)
                self._set_status(f"Done — {done} backed up, {failed} failed.")

            elif kind == "error":
                _, msg_text, tb = msg
                self._log_line("err", f"FATAL: {msg_text}")
                if tb: self._log_line("err", tb)
                self._start_btn.config(state="normal")
                self._stop_btn.config(state="disabled")
                self._set_status(f"Error: {msg_text}")
                messagebox.showerror("Backup error", msg_text)

            elif kind == "confirm_unshare":
                _, count, event, result = msg
                confirmed = messagebox.askyesno(
                    "⚠  Confirm unshare",
                    f"This will make {count} currently-shared project(s) "
                    f"private on Scratch.\n\n"
                    "They will no longer be visible to anyone else.\n\n"
                    "Are you sure?",
                    icon="warning",
                )
                result[0] = confirmed
                event.set()

            elif kind == "test_done":
                _, results = msg
                self._test_btn.config(state="normal", text="🔍  Test credentials")
                lines = "\n".join(f"{icon}: {detail}"
                                  for icon, detail, _ in results)
                all_ok = all(ok for _, _, ok in results)
                if all_ok:
                    messagebox.showinfo("Credentials OK", lines)
                    self._set_status("Credentials verified.")
                else:
                    messagebox.showerror("Credential error", lines)
                    self._set_status("Credential check failed.")

        # ── log writer ────────────────────────────────────────────────────────
        def _log_line(self, level: str, text: str) -> None:
            sym = {"ok":"✔","warn":"⚠","err":"✖","info":"→","header":"━━"}.get(level,"  ")
            ts  = datetime.now().strftime("%H:%M:%S")
            line = f"[{ts}] {sym}  {text}\n"

            self._log.config(state="normal")
            self._log.insert("end", line, level)
            self._log.see("end")
            self._log.config(state="disabled")

            if level == "header":
                self._cur_var.set(text)

        # ── treeview row update ───────────────────────────────────────────────
        def _update_row(self, pid, name: str, status: str,
                        size_kb: Optional[int]) -> None:
            iid = self._rows.get(str(pid))
            size_str = f"{size_kb} KB" if size_kb else ""

            tag = "pending"
            if "Done" in status:  tag = "done"
            elif "Fail" in status: tag = "failed"
            elif status in ("Downloading…","Uploading…"): tag = "working"

            if iid:
                self._tree.item(iid, tags=(tag,))
                self._tree.set(iid, "status", status)
                if size_str: self._tree.set(iid, "size", size_str)
                self._tree.see(iid)
            else:
                iid = self._tree.insert(
                    "", "end",
                    values=(name, pid, status, size_str),
                    tags=(tag,))
                self._rows[str(pid)] = iid
                self._tree.see(iid)

        # ── helpers ───────────────────────────────────────────────────────────
        def _set_status(self, msg: str) -> None:
            self._status_var.set(msg)

        def _open_workspace(self) -> None:
            path = str(WORKSPACE)
            if sys.platform == "win32":
                os.startfile(path)
            elif sys.platform == "darwin":
                subprocess.run(["open", path])
            else:
                subprocess.run(["xdg-open", path])

        def _view_log(self) -> None:
            if _log_file and _log_file.exists():
                if sys.platform == "win32":
                    os.startfile(str(_log_file))
                elif sys.platform == "darwin":
                    subprocess.run(["open", str(_log_file)])
                else:
                    subprocess.run(["xdg-open", str(_log_file)])
            else:
                messagebox.showinfo("No log", "Log file not found yet.")

        def _clear_progress(self) -> None:
            if self.thread and self.thread.is_alive():
                messagebox.showwarning("Running", "Stop the backup first.")
                return
            if messagebox.askyesno("Reset progress",
                                   "This will forget all backed-up projects.\n"
                                   "Re-running will re-upload everything.\n\n"
                                   "Continue?"):
                try:
                    PROGRESS_FILE.unlink(missing_ok=True)
                    PROGRESS_BAK.unlink(missing_ok=True)
                    messagebox.showinfo("Done", "Progress reset.")
                except Exception as e:
                    messagebox.showerror("Error", str(e))

        def _about(self) -> None:
            messagebox.showinfo(
                "About scratch-backup",
                "scratch-backup  v4.1\n\n"
                "Backs up all your Scratch projects (.sb3 + metadata)\n"
                "to a private GitHub repository.\n\n"
                "Metadata (.mjson) is injected directly into each .sb3 file.\n"
                "Private projects are temporarily shared for download,\n"
                "then immediately re-unshared.\n\n"
                "Uses scratchattach by TimMcCool.\n\n"
                f"Workspace:\n{WORKSPACE}"
            )

        def _on_close(self) -> None:
            if self.thread and self.thread.is_alive():
                if not messagebox.askyesno(
                    "Backup running",
                    "A backup is running. Stop it and exit?\n"
                    "(Progress is saved — you can resume.)"
                ):
                    return
                self.stop_event.set()
                self.thread.join(timeout=5)
            if _progress_ref:
                save_progress(_progress_ref)
            release_lock()
            self.root.destroy()

# ══════════════════════════════════════════════════════════════════════════════
# U. CLI runner
# ══════════════════════════════════════════════════════════════════════════════
def run_cli() -> None:
    global _emit_fn
    BOLD_   = "\033[1m"; GREEN_ = "\033[92m"; YELLOW_ = "\033[93m"
    RED_    = "\033[91m"; CYAN_  = "\033[96m"; PURPLE_ = "\033[95m"
    RST     = "\033[0m"

    SYM = {"ok": f"{GREEN_}✔{RST}", "warn": f"{YELLOW_}⚠{RST}",
           "err": f"{RED_}✖{RST}",  "info": f"{CYAN_}→{RST}",
           "header": f"{PURPLE_}━━{RST}"}

    def _cli_emit(level: str, msg: str) -> None:
        sym = SYM.get(level, "  ")
        if level == "header":
            print(f"\n{BOLD_}{sym}  {msg}{RST}")
        else:
            print(f"{sym}  {msg}")

    _emit_fn = _cli_emit

    print(f"\n{BOLD_}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━{RST}")
    print(f"{BOLD_}    scratch-backup  —  CLI mode        {RST}")
    print(f"{BOLD_}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━{RST}")
    print(f"\n  Files will be saved to:\n  {BOLD_}{WORKSPACE}{RST}\n")

    cfg = load_config()

    def _prompt(label, default=""):
        d = f" [{default}]" if default else ""
        val = input(f"  {label}{d}: ").strip()
        return val or default

    scratch_user = _prompt("Scratch username", cfg.get("scratch_username",""))
    while not scratch_user:
        scratch_user = _prompt("Scratch username (required)")
    scratch_pass = ""
    while not scratch_pass:
        scratch_pass = getpass.getpass("  Scratch password: ")

    print()
    print("  GitHub Personal Access Token (needs 'repo' scope)")
    print("  Create: https://github.com/settings/tokens/new")
    gh_token = ""
    while not gh_token:
        gh_token = getpass.getpass("  GitHub token: ").strip()

    default_repo = cfg.get("gh_repo_name", f"{scratch_user}-scratch-backup")
    gh_repo = _prompt("GitHub repo name", default_repo)

    yn = input("  Unshare all shared projects? [y/N]: ").strip().lower()
    do_unshare = yn in ("y","yes")

    save_config({"scratch_username": scratch_user,
                 "gh_repo_name": gh_repo,
                 "do_unshare": do_unshare})

    creds = {"scratch_user": scratch_user, "scratch_pass": scratch_pass,
             "gh_token": gh_token, "gh_repo_name": gh_repo,
             "do_unshare": do_unshare}

    done, failed = run_backup_core(creds)
    sys.exit(0 if not failed else 1)

# ══════════════════════════════════════════════════════════════════════════════
# V. Entry point
# ══════════════════════════════════════════════════════════════════════════════
def main() -> None:
    setup_workspace()
    setup_logging()
    acquire_lock()

    parser = argparse.ArgumentParser(
        description="Back up Scratch projects to a private GitHub repo.")
    parser.add_argument("--cli", action="store_true",
                        help="Run in terminal mode instead of opening the GUI.")
    args = parser.parse_args()

    if args.cli or not HAS_TK:
        if not HAS_TK and not args.cli:
            print("⚠  tkinter not available — falling back to CLI mode.")
            print("   Install with:  sudo apt install python3-tk")
        try:
            run_cli()
        except KeyboardInterrupt:
            print(f"\n⚠  Interrupted. Progress saved — re-run to continue.")
            release_lock()
            sys.exit(0)
        except Exception:
            print("✖  Unexpected error:")
            traceback.print_exc()
            release_lock()
            sys.exit(1)
    else:
        root = tk.Tk()
        app  = ScratchBackupApp(root)
        try:
            root.mainloop()
        except Exception:
            traceback.print_exc()
        finally:
            release_lock()

if __name__ == "__main__":
    main()