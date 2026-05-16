# codeindex — operator manual

A code-knowledge index over C++ repos, queried by an AI agent over HTTP MCP. One sqlite DB per base library version; the base library and every adapter pegged to that version share that DB. Without this, an AI agent against a real C++ codebase spends roughly half its time grepping for files. With it, the agent gets typed lookups in one call.

Two Python files do the work:

- `indexer.py` — called once per repo (from a shell script you maintain). Clones the repo if needed, runs your `setup.sh` to produce `compile_commands.json`, scans symbols and `#include` edges, writes rows to `<db-dir>/v<version>.db`.
- `mcp_server.py` — long-running HTTP MCP server. Reads those DBs and exposes `find_symbol`, `header_users`, `repo_of`, etc.

## 1. Prerequisites

| | |
|---|---|
| Python | 3.11 or newer |
| universal-ctags | recent build (NOT the legacy Exuberant Ctags — JSON output required) |
| git | any |
| clang | only needed by your `setup.sh` for CMake builds; the indexer itself does not call clang |

Install:

```bash
# macOS
brew install python universal-ctags git
# Debian/Ubuntu
sudo apt install python3 python3-pip universal-ctags git
```

Python packages:

```bash
pip install fastmcp aiosqlite
```

## 2. Install

Drop `indexer.py` and `mcp_server.py` somewhere reachable. A typical layout:

```
/opt/codeindex/
  indexer.py
  mcp_server.py
/var/lib/codeindex/          # DB files land here
```

Make sure the user running cron and the user running the MCP server can both read and write `/var/lib/codeindex/`.

## 3. Indexing a repo

The indexer is one command per repo. Flags:

| Flag | Required | Meaning |
|---|---|---|
| `--name` | yes | Repo display name. Unique within a version's DB. |
| `--version` | yes | Base library version this repo belongs to. Determines which `v<X>.db` it lands in. |
| `--repo-path` | yes | Absolute path to the repo working tree. |
| `--src-dir` | yes | Source directory, relative to `--repo-path`. The only directory scanned for symbols by default. |
| `--db-dir` | yes | Directory holding `v<version>.db` files. |
| `--deps-dir` | no | Vendored deps location, relative to `--repo-path`. Recorded as metadata only — **not scanned** unless `--include-deps` is given. |
| `--git-url` | no | Clone target if `--repo-path` does not exist. |
| `--setup-script` | no | Defaults to `setup.sh`. Must produce `compile_commands.json` under `build/Release/` or the repo root. |
| `--kind` | no | Free-form label, e.g. `base` or `adapter`. Defaults to `repo`. |
| `--skip-setup` | no | Skip the setup script (use for fast re-index after a manual build). |
| `--include-deps` | no | Scan `--deps-dir` too. Don't use this when the base library is separately indexed. |

### The ordering rule

For each base library version, **index the base library first, then the adapters on that version.** When the adapter indexer encounters an `#include` resolving to a file that lives in the base, it can only set the include edge's `included_id` if the base's files are already in the DB. If you flip the order, transitive header lookups degrade until the adapter is re-indexed.

### Examples

Base library v7.1.0:

```bash
python3 /opt/codeindex/indexer.py \
    --name tradinglib --version 7.1.0 --kind base \
    --repo-path /repos/tradinglib-7.1.0 \
    --src-dir include \
    --deps-dir build/Release/_deps \
    --db-dir /var/lib/codeindex
```

Adapter on v7.1.0:

```bash
python3 /opt/codeindex/indexer.py \
    --name binance --version 7.1.0 --kind adapter \
    --repo-path /repos/binance \
    --src-dir src_root \
    --deps-dir build/Release/_deps \
    --db-dir /var/lib/codeindex
```

`compile_commands.json` lookup order: `build/Release/compile_commands.json`, then `compile_commands.json` at the repo root. The indexer exits non-zero if neither exists.

### What `setup.sh` must do

Each indexed repo needs a `setup.sh` at its root (or pass a different path with `--setup-script`). It can do anything — install deps, run cmake — but it must produce a `compile_commands.json`. A typical script:

```bash
#!/usr/bin/env bash
set -euo pipefail
cmake -S . -B build/Release -DCMAKE_EXPORT_COMPILE_COMMANDS=ON -DCMAKE_BUILD_TYPE=Release
cmake --build build/Release -j
```

If you want to re-index without rebuilding (e.g. you already built today), pass `--skip-setup`.

## 4. Driving with a shell script + cron

The user's shell script orchestrates calls per repo. One line per repo. Adding a new adapter means adding one line.

```bash
#!/usr/bin/env bash
set -euo pipefail
DB=/var/lib/codeindex
IDX="python3 /opt/codeindex/indexer.py --db-dir $DB"

# Base libraries first — they must be in the DB before adapters on the same version land
$IDX --name tradinglib --version 6.3.3 --kind base \
     --repo-path /repos/tradinglib-6.3.3 --src-dir include --deps-dir build/Release/_deps
$IDX --name tradinglib --version 7.1.0 --kind base \
     --repo-path /repos/tradinglib-7.1.0 --src-dir include --deps-dir build/Release/_deps
$IDX --name tradinglib --version 7.2.0 --kind base \
     --repo-path /repos/tradinglib-7.2.0 --src-dir include --deps-dir build/Release/_deps

# Adapters — each writes into the DB matching its --version
$IDX --name binance --version 7.1.0 --kind adapter \
     --repo-path /repos/binance --src-dir src_root --deps-dir build/Release/_deps
$IDX --name okx     --version 7.1.0 --kind adapter \
     --repo-path /repos/okx     --src-dir src_root --deps-dir build/Release/_deps
$IDX --name deribit --version 7.2.0 --kind adapter \
     --repo-path /repos/deribit --src-dir src_root --deps-dir build/Release/_deps
# ...etc
```

Crontab — re-index hourly:

```cron
0 * * * * /opt/codeindex/reindex_all.sh >> /var/log/codeindex.log 2>&1
```

Two indexer invocations writing to the *same* `v<X>.db` are safe: SQLite WAL plus `BEGIN IMMEDIATE` queues them.

## 5. Running the MCP server

```bash
python3 /opt/codeindex/mcp_server.py \
    --db-dir /var/lib/codeindex \
    --host 0.0.0.0 \
    --port 8765
```

The server is read-only (`PRAGMA query_only=ON`). It opens connections lazily and recreates them when a DB's mtime advances, so cron-driven re-indexes become visible without restarting.

systemd unit example (`/etc/systemd/system/codeindex.service`):

```ini
[Unit]
Description=codeindex MCP server
After=network.target

[Service]
ExecStart=/usr/bin/python3 /opt/codeindex/mcp_server.py --db-dir /var/lib/codeindex --port 8765
Restart=on-failure
User=codeindex

[Install]
WantedBy=multi-user.target
```

## 6. Connecting Claude Code

Add the HTTP MCP server to `.mcp.json` — either at the repo root (per-repo) or in `~/.claude/mcp.json` (global). The global form is usually right for this since every adapter repo benefits from the same server.

`~/.claude/mcp.json`:

```json
{
  "mcpServers": {
    "codeindex": {
      "url": "http://indexserver.internal:8765/mcp"
    }
  }
}
```

Verify with `/mcp` inside Claude Code — you should see `codeindex` listed with seven tools.

Pre-approve the tools in `~/.claude/settings.json` so the agent isn't prompted per call:

```json
{
  "permissions": {
    "allow": [
      "mcp__codeindex__find_symbol",
      "mcp__codeindex__symbol_references",
      "mcp__codeindex__header_users",
      "mcp__codeindex__repo_of",
      "mcp__codeindex__list_versions",
      "mcp__codeindex__list_repos",
      "mcp__codeindex__index_status"
    ]
  }
}
```

## 7. How to write prompts for the agent

This is the part that actually unlocks the value. Two things matter: the `CLAUDE.md` nudge in each repo, and how you phrase tasks.

### The `CLAUDE.md` nudge

Drop a short section into each adapter repo's `CLAUDE.md`. Without it, the agent has the MCP tools available and ignores them — it still greps. Template:

```markdown
## Code lookup

This repo is the `binance` adapter on base library v7.1.0. For symbol,
header, and repo lookups, use the `codeindex` MCP tools and pass
`version="7.1.0"` on every call:

- Finding a class, function, typedef, etc. → `mcp__codeindex__find_symbol`
- Who includes header `X` → `mcp__codeindex__header_users`
- Which repo owns a path or a symbol → `mcp__codeindex__repo_of`

Use grep ONLY for non-symbol text (string literals, log messages, comments).
Do not grep for class/function names — the MCP returns typed results in one
call across this adapter and its base library.

When in doubt about freshness, check `mcp__codeindex__index_status`.
```

Replace `binance` and `7.1.0` per repo. A tiny shell loop can apply this template across all adapter repos at once.

### Symbol-anchored prompts

Phrase tasks in terms the agent can route to `find_symbol` directly. The difference is large in practice.

- Weak: *"look at the order routing code and add timestamp logging"*
- Strong: *"find where `OrderRouter::submit` is defined, then in every adapter that includes its header, add a timestamp log line before the call"*

The strong version maps to `find_symbol("OrderRouter::submit", version="7.1.0")` and `header_users("order_router.h", version="7.1.0", transitive=true)` — two MCP calls, no grep.

### Disambiguating version

Always have the agent pass the version that matches the repo it's working in. The `CLAUDE.md` nudge above states the version explicitly so the agent doesn't guess. For cross-version checks ("does this symbol still exist in 7.2.0?"), issue two `find_symbol` calls with different `version` args.

### When to fall back to grep

Grep is correct for:

- String literals (error messages, log lines, format strings)
- Comments and TODOs
- Build files (`CMakeLists.txt`, configs)
- Any non-symbol text

Tell the agent this explicitly in the `CLAUDE.md` snippet. Otherwise, it may overcorrect and try `find_symbol` on free text.

### Three example prompts

1. **Bug fix anchored on a symbol**
   *"`OrderBook::apply` is dropping updates when the sequence number wraps. Find its definition, locate every call site in this adapter, and add a wrap-aware guard. Pass version=\"7.1.0\"."*

2. **Feature addition that crosses adapter/base**
   *"Add a `tick_ts_us` field to `MarketTick` in the base library. Find every adapter that includes `market_tick.h` in v7.1.0, list the call sites, and propose a patch."*

3. **Refactor scoped by repo**
   *"In the `binance` adapter (v7.1.0), find every function whose name starts with `legacy_` and propose renames. Don't touch the base library."*

## 8. Troubleshooting

| Symptom | Check |
|---|---|
| "Symbol I know exists isn't found" | Call `mcp__codeindex__index_status` — confirm the repo's `indexed_at` is recent. If stale, re-run the indexer for that repo. |
| MCP returns `no index for version 'X'` | The DB doesn't exist. Confirm the version arg matches a `v<X>.db` file in `--db-dir`. |
| Cross-repo include doesn't resolve | The base wasn't indexed before the adapter. Re-index the adapter — the indexer re-resolves all include edges in the DB on every run, so one adapter pass fixes it. |
| Indexer hangs on `setup.sh` | Your setup script is prompting for input. Make sure it runs non-interactively under cron. |
| `find_symbol` returns vendored dupes | You ran the indexer with `--include-deps`. Drop the flag; the base library should be indexed via its own repo, not as vendored data inside the adapter. |
| Server log shows `database is locked` briefly | Normal — two indexer runs writing to the same DB serialize via `BEGIN IMMEDIATE`. The second waits, no data loss. |

Manual DB inspection — these are normal sqlite queries:

```bash
sqlite3 /var/lib/codeindex/v7.1.0.db "SELECT name, kind, indexed_at FROM repos"
sqlite3 /var/lib/codeindex/v7.1.0.db "SELECT name, COUNT(*) FROM symbols GROUP BY name HAVING COUNT(*) > 5 ORDER BY COUNT(*) DESC LIMIT 20"
sqlite3 /var/lib/codeindex/v7.1.0.db "SELECT path FROM files WHERE path LIKE '%order%' LIMIT 20"
```

## 9. Operating tips

- **Backup**: each `v*.db` is self-contained. `cp v*.db /backup/` is enough. They're regenerable, so backups are convenience, not necessity.
- **Retiring a base version**: `rm /var/lib/codeindex/v6.3.3.db`. The MCP server picks up the absence on the next request to that version.
- **DB size**: roughly linear in code size. A 500-file adapter is a few MB. A version DB with the base plus 10 adapters is typically under 100MB.
- **Fuzzy symbol matching**: if the agent needs prefix or substring search, add an FTS5 table on `symbols.name` and expose a `find_symbol_like` tool. Deferred from v1.
- **Performance pragmas**: the server applies `journal_mode=WAL`, `mmap_size=256MB`, `cache_size=64MB`, and `query_only=ON` at connection open. No further tuning needed for the scales described here.
