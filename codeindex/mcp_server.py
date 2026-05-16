#!/usr/bin/env python3
"""HTTP MCP server exposing the code index built by indexer.py.

Reads v<version>.db files from --db-dir. Opens connections lazily and
recreates them when a DB's mtime advances, so cron-triggered re-indexes
become visible to the agent without restarting the server.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from pathlib import Path

import aiosqlite
from fastmcp import FastMCP

STALE_AFTER_SECONDS = 7 * 24 * 3600  # 7 days

mcp = FastMCP("codeindex")
INDEX_DIR: Path = Path("/var/lib/codeindex")  # rebound in main()
_conn_cache: dict[str, tuple[aiosqlite.Connection, float]] = {}
_cache_lock = asyncio.Lock()


def _db_path(version: str) -> Path:
    return INDEX_DIR / f"v{version}.db"


async def _get_conn(version: str) -> aiosqlite.Connection:
    db_path = _db_path(version)
    if not db_path.exists():
        raise ValueError(f"no index for version '{version}' (expected {db_path})")
    mtime = db_path.stat().st_mtime
    async with _cache_lock:
        cached = _conn_cache.get(version)
        if cached and cached[1] == mtime:
            return cached[0]
        if cached:
            try:
                await cached[0].close()
            except Exception:
                pass
        conn = await aiosqlite.connect(str(db_path))
        await conn.executescript(
            "PRAGMA journal_mode=WAL;"
            "PRAGMA mmap_size=268435456;"
            "PRAGMA cache_size=-65536;"
            "PRAGMA query_only=ON;"
        )
        conn.row_factory = aiosqlite.Row
        _conn_cache[version] = (conn, mtime)
        return conn


def _list_versions_on_disk() -> list[str]:
    return sorted(db.stem[1:] for db in INDEX_DIR.glob("v*.db"))


@mcp.tool
async def find_symbol(
    name: str,
    version: str,
    repo: str | None = None,
    kind: str | None = None,
    include_vendored: bool = False,
) -> list[dict]:
    """Find C++ symbols by name within a given base library version.

    Returns one row per matching symbol entry (definition or declaration).
    Filter to a single repo (e.g. an adapter name) with `repo`, or to a
    specific kind ('class', 'function', 'typedef', ...) with `kind`.
    Vendored files are excluded by default — set include_vendored=True to
    see them.
    """
    conn = await _get_conn(version)
    sql = [
        "SELECT r.name AS repo, f.path AS file, f.vendored AS vendored,",
        "       s.line AS line, s.kind AS kind, s.signature AS signature,",
        "       s.is_definition AS is_definition",
        "FROM symbols s",
        "JOIN files f ON f.id = s.file_id",
        "JOIN repos r ON r.id = f.repo_id",
        "WHERE s.name = ?",
    ]
    params: list = [name]
    if repo:
        sql.append("AND r.name = ?")
        params.append(repo)
    if kind:
        sql.append("AND s.kind = ?")
        params.append(kind)
    if not include_vendored:
        sql.append("AND f.vendored = 0")
    sql.append("ORDER BY s.is_definition DESC, r.name, f.path, s.line LIMIT 200")
    cur = await conn.execute(" ".join(sql), params)
    rows = await cur.fetchall()
    await cur.close()
    return [dict(r) for r in rows]


@mcp.tool
async def symbol_references(
    name: str,
    version: str,
    repo: str | None = None,
) -> list[dict]:
    """List every indexed declaration or definition of a symbol.

    For full-text reference search (usages inside function bodies), use grep.
    The index records what ctags exposes, which is declarations and
    definitions plus macro/typedef sites — not call sites.
    """
    conn = await _get_conn(version)
    sql = [
        "SELECT r.name AS repo, f.path AS file, s.line AS line,",
        "       s.kind AS kind, s.signature AS signature, s.is_definition AS is_definition",
        "FROM symbols s",
        "JOIN files f ON f.id = s.file_id",
        "JOIN repos r ON r.id = f.repo_id",
        "WHERE s.name = ?",
    ]
    params: list = [name]
    if repo:
        sql.append("AND r.name = ?")
        params.append(repo)
    sql.append("ORDER BY r.name, f.path, s.line LIMIT 500")
    cur = await conn.execute(" ".join(sql), params)
    rows = await cur.fetchall()
    await cur.close()
    return [dict(r) for r in rows]


@mcp.tool
async def header_users(
    header_path: str,
    version: str,
    repo: str | None = None,
    transitive: bool = False,
) -> list[dict]:
    """Find files that #include a header.

    `header_path` matches against the literal include text. Pass a basename
    ('foo.h') or a partial path ('core_base/foo.h'); both work — the lookup
    matches by suffix. With `transitive=True`, results also include files
    that reach the header indirectly through other headers.
    """
    conn = await _get_conn(version)
    direct_sql = [
        "SELECT DISTINCT r.name AS repo, f.path AS file, i.direct AS direct",
        "FROM includes i",
        "JOIN files f ON f.id = i.includer_id",
        "JOIN repos r ON r.id = f.repo_id",
        "WHERE (i.included_path = ? OR i.included_path LIKE ?)",
    ]
    params: list = [header_path, "%/" + header_path]
    if repo:
        direct_sql.append("AND r.name = ?")
        params.append(repo)
    direct_sql.append("ORDER BY r.name, f.path LIMIT 500")
    cur = await conn.execute(" ".join(direct_sql), params)
    direct_rows = [dict(r) for r in await cur.fetchall()]
    await cur.close()

    if not transitive:
        return direct_rows

    cur = await conn.execute(
        "SELECT id FROM files WHERE path = ? OR path LIKE ?",
        [header_path, "%/" + header_path],
    )
    target_ids = [r[0] for r in await cur.fetchall()]
    await cur.close()

    extra: dict[tuple[str, str], dict] = {}
    seen_files: set[int] = set(target_ids)
    frontier = list(target_ids)
    while frontier:
        q = ",".join("?" * len(frontier))
        cur = await conn.execute(
            f"SELECT DISTINCT r.name AS repo, f.path AS file, f.id AS file_id "
            f"FROM includes i "
            f"JOIN files f ON f.id = i.includer_id "
            f"JOIN repos r ON r.id = f.repo_id "
            f"WHERE i.included_id IN ({q})",
            frontier,
        )
        next_frontier: list[int] = []
        for row in await cur.fetchall():
            d = dict(row)
            fid = d.pop("file_id")
            if fid in seen_files:
                continue
            seen_files.add(fid)
            next_frontier.append(fid)
            if repo and d["repo"] != repo:
                continue
            extra.setdefault((d["repo"], d["file"]), {**d, "direct": 0})
        await cur.close()
        frontier = next_frontier

    merged: dict[tuple[str, str], dict] = {}
    for r in direct_rows:
        merged[(r["repo"], r["file"])] = r
    for k, v in extra.items():
        merged.setdefault(k, v)
    out = sorted(merged.values(), key=lambda x: (x["repo"], x["file"]))
    return out[:500]


@mcp.tool
async def repo_of(
    version: str,
    path: str | None = None,
    symbol: str | None = None,
) -> dict | None:
    """Given a file path OR a symbol name, return which repo it belongs to.

    Useful when the agent finds a path in an error message and wants to know
    whether it's the adapter's own code, a base library file, or a vendored
    dep. Pass exactly one of `path` or `symbol`.
    """
    if not path and not symbol:
        return None
    conn = await _get_conn(version)
    if path:
        cur = await conn.execute(
            "SELECT r.name AS repo, r.kind AS kind, f.path AS file, f.vendored AS vendored "
            "FROM files f JOIN repos r ON r.id = f.repo_id "
            "WHERE f.path = ? OR f.path LIKE ? LIMIT 1",
            [path, "%/" + path],
        )
    else:
        cur = await conn.execute(
            "SELECT r.name AS repo, r.kind AS kind, f.path AS file, s.line AS line "
            "FROM symbols s "
            "JOIN files f ON f.id = s.file_id "
            "JOIN repos r ON r.id = f.repo_id "
            "WHERE s.name = ? AND s.is_definition = 1 "
            "ORDER BY (r.kind = 'base') DESC LIMIT 1",
            [symbol],
        )
    row = await cur.fetchone()
    await cur.close()
    return dict(row) if row else None


@mcp.tool
async def list_versions() -> list[dict]:
    """List every base library version with an indexed DB on disk."""
    out = []
    for version in _list_versions_on_disk():
        try:
            conn = await _get_conn(version)
        except Exception as e:
            out.append({"version": version, "error": str(e)})
            continue
        cur = await conn.execute("SELECT name, indexed_at FROM repos ORDER BY name")
        rows = await cur.fetchall()
        await cur.close()
        out.append({
            "version": version,
            "repos": [r["name"] for r in rows],
            "indexed_at": max((r["indexed_at"] for r in rows), default=None),
        })
    return out


@mcp.tool
async def list_repos(version: str | None = None) -> list[dict]:
    """List indexed repos, optionally filtered to one version."""
    out: list[dict] = []
    versions = [version] if version else _list_versions_on_disk()
    for v in versions:
        try:
            conn = await _get_conn(v)
        except Exception:
            continue
        cur = await conn.execute(
            "SELECT name, kind, indexed_at, source_commit_sha, src_dir, deps_dir "
            "FROM repos ORDER BY name"
        )
        for row in await cur.fetchall():
            d = dict(row)
            d["version"] = v
            out.append(d)
        await cur.close()
    return out


@mcp.tool
async def index_status(version: str | None = None) -> list[dict]:
    """Freshness per (version, repo). A repo is `stale` if indexed_at is more than 7 days old."""
    out: list[dict] = []
    threshold = time.time() - STALE_AFTER_SECONDS
    versions = [version] if version else _list_versions_on_disk()
    for v in versions:
        try:
            conn = await _get_conn(v)
        except Exception as e:
            out.append({"version": v, "error": str(e)})
            continue
        cur = await conn.execute(
            "SELECT name, kind, indexed_at, source_commit_sha FROM repos ORDER BY name"
        )
        for row in await cur.fetchall():
            d = dict(row)
            d["version"] = v
            d["stale"] = bool(d["indexed_at"] < threshold)
            out.append(d)
        await cur.close()
    return out


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--db-dir", required=True, type=Path, help="Directory containing v*.db files")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8765)
    args = p.parse_args()

    global INDEX_DIR
    INDEX_DIR = args.db_dir.resolve()
    if not INDEX_DIR.exists():
        sys.exit(f"error: --db-dir {INDEX_DIR} does not exist")
    print(f"codeindex MCP server: {INDEX_DIR} on {args.host}:{args.port}", flush=True)
    mcp.run(transport="streamable-http", host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
