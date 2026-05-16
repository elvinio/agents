#!/usr/bin/env python3
"""Index a C++ repo into a per-version sqlite DB.

Run once per repo, typically from a shell driver that loops over all repos.
The DB lives at <db-dir>/v<version>.db and is shared by the base library
plus every adapter pegged to that version. Re-running the same command
refreshes that repo's rows only; other repos in the same DB are untouched.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS repos (
  id INTEGER PRIMARY KEY,
  name TEXT UNIQUE NOT NULL,
  kind TEXT NOT NULL DEFAULT 'repo',
  src_dir TEXT,
  deps_dir TEXT,
  source_commit_sha TEXT,
  indexed_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS files (
  id INTEGER PRIMARY KEY,
  repo_id INTEGER NOT NULL REFERENCES repos(id) ON DELETE CASCADE,
  path TEXT NOT NULL,
  vendored INTEGER NOT NULL DEFAULT 0,
  UNIQUE(repo_id, path)
);
CREATE INDEX IF NOT EXISTS idx_files_repo ON files(repo_id);
CREATE INDEX IF NOT EXISTS idx_files_path ON files(path);

CREATE TABLE IF NOT EXISTS symbols (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  kind TEXT NOT NULL,
  signature TEXT,
  file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
  line INTEGER NOT NULL,
  is_definition INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_symbols_name ON symbols(name);
CREATE INDEX IF NOT EXISTS idx_symbols_file ON symbols(file_id);

CREATE TABLE IF NOT EXISTS includes (
  includer_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
  included_id INTEGER REFERENCES files(id) ON DELETE SET NULL,
  included_path TEXT NOT NULL,
  direct INTEGER NOT NULL,
  PRIMARY KEY (includer_id, included_path)
);
CREATE INDEX IF NOT EXISTS idx_includes_path ON includes(included_path);
CREATE INDEX IF NOT EXISTS idx_includes_included ON includes(included_id);
"""

SOURCE_EXTS = {".h", ".hpp", ".hxx", ".hh", ".H", ".cpp", ".cc", ".cxx", ".c", ".C", ".ipp", ".tpp", ".inl"}
INCLUDE_RE = re.compile(rb'^[ \t]*#[ \t]*include[ \t]*[<"]([^>"]+)[>"]', re.MULTILINE)


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--name", required=True, help="Repo display name (unique within a version)")
    p.add_argument("--version", required=True, help="Base library version this repo targets")
    p.add_argument("--repo-path", required=True, type=Path, help="Path to the repo working tree")
    p.add_argument("--src-dir", required=True, help="Source dir, relative to --repo-path")
    p.add_argument("--deps-dir", help="Deps dir, relative to --repo-path (recorded as metadata; not scanned unless --include-deps)")
    p.add_argument("--db-dir", required=True, type=Path, help="Directory holding v<version>.db files")
    p.add_argument("--git-url", help="Clone from this URL if --repo-path does not exist")
    p.add_argument("--setup-script", default="setup.sh", help="Script in repo root that produces compile_commands.json (default: setup.sh)")
    p.add_argument("--kind", default="repo", help="Free-form label, e.g. 'base' or 'adapter' (default: 'repo')")
    p.add_argument("--skip-setup", action="store_true", help="Don't run the setup script (re-index after a previous build)")
    p.add_argument("--include-deps", action="store_true", help="Scan --deps-dir too (default: skip; the base library should be indexed via its own repo)")
    return p.parse_args()


def ensure_repo(repo_path: Path, git_url: str | None) -> None:
    if repo_path.exists():
        return
    if not git_url:
        sys.exit(f"error: {repo_path} does not exist and no --git-url provided")
    print(f"cloning {git_url} -> {repo_path}", flush=True)
    repo_path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "clone", git_url, str(repo_path)], check=True)


def run_setup(repo_path: Path, script_name: str) -> None:
    script_path = repo_path / script_name
    if not script_path.exists():
        sys.exit(f"error: setup script not found at {script_path}")
    print(f"running {script_path}", flush=True)
    subprocess.run(["bash", str(script_path)], cwd=str(repo_path), check=True)


def require_compile_commands(repo_path: Path) -> Path:
    for candidate in (repo_path / "build" / "Release" / "compile_commands.json",
                      repo_path / "compile_commands.json"):
        if candidate.exists():
            return candidate
    sys.exit(f"error: compile_commands.json not found under {repo_path}/build/Release/ or {repo_path}/")


def git_head_sha(repo_path: Path) -> str:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=str(repo_path), text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except subprocess.CalledProcessError:
        return ""


def open_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.executescript("PRAGMA foreign_keys = ON; PRAGMA journal_mode = WAL;")
    conn.executescript(SCHEMA)
    return conn


def upsert_repo(conn: sqlite3.Connection, name: str, kind: str,
                src_dir: str, deps_dir: str | None, sha: str) -> int:
    conn.execute("DELETE FROM repos WHERE name = ?", (name,))
    cur = conn.execute(
        "INSERT INTO repos (name, kind, src_dir, deps_dir, source_commit_sha, indexed_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (name, kind, src_dir, deps_dir, sha, time.time()),
    )
    return cur.lastrowid


def walk_sources(root: Path) -> Iterator[Path]:
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        for name in filenames:
            if Path(name).suffix in SOURCE_EXTS:
                yield Path(dirpath) / name


def insert_files(conn: sqlite3.Connection, repo_id: int, repo_root: Path,
                 scan_targets: list[tuple[Path, bool]]) -> int:
    rows = []
    for scan_dir, vendored in scan_targets:
        if not scan_dir.exists():
            print(f"warning: scan target {scan_dir} does not exist, skipping", flush=True)
            continue
        for src in walk_sources(scan_dir):
            try:
                rel = str(src.resolve().relative_to(repo_root))
            except ValueError:
                rel = str(src)
            rows.append((repo_id, rel, 1 if vendored else 0))
    conn.executemany(
        "INSERT OR IGNORE INTO files (repo_id, path, vendored) VALUES (?, ?, ?)",
        rows,
    )
    return len(rows)


def index_symbols(conn: sqlite3.Connection, repo_id: int, repo_root: Path,
                  scan_dirs: list[Path]) -> int:
    existing = {p: fid for fid, p in conn.execute(
        "SELECT id, path FROM files WHERE repo_id = ?", (repo_id,))}
    dirs = [str(d) for d in scan_dirs if d.exists()]
    if not dirs:
        return 0
    cmd = ["ctags", "--output-format=json", "--fields=+nKszS", "-R", *dirs]
    print(f"running ctags on {len(dirs)} target(s)", flush=True)
    result = subprocess.run(cmd, capture_output=True, text=True, cwd=str(repo_root))
    if result.returncode != 0:
        print(f"warning: ctags exited {result.returncode}: {result.stderr[:300]}", flush=True)

    rows: list[tuple] = []
    for line in result.stdout.splitlines():
        if not line:
            continue
        try:
            tag = json.loads(line)
        except json.JSONDecodeError:
            continue
        if tag.get("_type") != "tag":
            continue
        raw_path = tag.get("path", "")
        try:
            rel = str((repo_root / raw_path).resolve().relative_to(repo_root))
        except (ValueError, OSError):
            rel = raw_path
        fid = existing.get(rel)
        if fid is None:
            continue
        kind = tag.get("kind", "?")
        is_def = 0 if kind == "prototype" else 1
        rows.append((tag.get("name", ""), kind, tag.get("signature"), fid, int(tag.get("line", 0)), is_def))

    conn.executemany(
        "INSERT INTO symbols (name, kind, signature, file_id, line, is_definition) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        rows,
    )
    return len(rows)


def build_path_resolver(conn: sqlite3.Connection) -> Callable[[str], int | None]:
    """Map an include literal (e.g. 'core_base/types.h') to a file_id across all repos in the DB."""
    by_path: dict[str, int] = {}
    by_two: dict[str, int] = {}
    by_base: dict[str, int] = {}
    for fid, path in conn.execute("SELECT id, path FROM files"):
        by_path.setdefault(path, fid)
        parts = path.split("/")
        if len(parts) >= 2:
            by_two.setdefault("/".join(parts[-2:]), fid)
        by_base.setdefault(parts[-1], fid)

    def resolve(inc: str) -> int | None:
        if inc in by_path:
            return by_path[inc]
        if "/" in inc:
            two = "/".join(inc.split("/")[-2:])
            if two in by_two:
                return by_two[two]
        return by_base.get(inc.rsplit("/", 1)[-1])

    return resolve


def index_includes(conn: sqlite3.Connection, repo_id: int, repo_root: Path) -> int:
    files = list(conn.execute("SELECT id, path FROM files WHERE repo_id = ?", (repo_id,)))
    resolve = build_path_resolver(conn)
    rows: list[tuple] = []
    for fid, rel_path in files:
        full = repo_root / rel_path
        try:
            data = full.read_bytes()
        except OSError:
            continue
        seen: set[str] = set()
        for m in INCLUDE_RE.finditer(data):
            inc = m.group(1).decode("utf-8", errors="replace")
            if inc in seen:
                continue
            seen.add(inc)
            rows.append((fid, resolve(inc), inc, 1))
    conn.executemany(
        "INSERT OR IGNORE INTO includes (includer_id, included_id, included_path, direct) "
        "VALUES (?, ?, ?, ?)",
        rows,
    )
    return len(rows)


def reresolve_all_includes(conn: sqlite3.Connection) -> int:
    """Re-resolve included_id for every includes row using the current files table.

    Cross-repo includes lose their included_id when another repo is re-indexed
    (FK is ON DELETE SET NULL). Running this at the end of every indexer pass
    keeps the include graph fully linked for transitive queries.
    """
    resolve = build_path_resolver(conn)
    rows = list(conn.execute("SELECT rowid, included_path FROM includes"))
    updates = [(resolve(p), rid) for rid, p in rows]
    conn.executemany("UPDATE includes SET included_id = ? WHERE rowid = ?", updates)
    return len(updates)


def main() -> int:
    args = parse_args()
    t0 = time.time()

    repo_path = args.repo_path
    ensure_repo(repo_path, args.git_url)
    repo_root = repo_path.resolve()

    if not args.skip_setup:
        run_setup(repo_root, args.setup_script)

    require_compile_commands(repo_root)

    db_path = args.db_dir / f"v{args.version}.db"
    conn = open_db(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        sha = git_head_sha(repo_root)
        repo_id = upsert_repo(conn, args.name, args.kind, args.src_dir, args.deps_dir, sha)

        scan_targets: list[tuple[Path, bool]] = [(repo_root / args.src_dir, False)]
        if args.include_deps and args.deps_dir:
            scan_targets.append((repo_root / args.deps_dir, True))

        n_files = insert_files(conn, repo_id, repo_root, scan_targets)
        n_syms = index_symbols(conn, repo_id, repo_root, [d for d, _ in scan_targets])
        n_incs = index_includes(conn, repo_id, repo_root)
        reresolve_all_includes(conn)

        conn.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('schema_version', '1')")
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('db_version', ?)", (args.version,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    elapsed = time.time() - t0
    print(f"indexed {args.name}@{args.version}: {n_files} files, {n_syms} symbols, "
          f"{n_incs} include edges in {elapsed:.1f}s -> {db_path}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
