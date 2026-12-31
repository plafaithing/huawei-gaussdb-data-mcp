# GaussDB Data MCP Server

> **Language:** English | [中文](./README_zh.md)

GaussDB **data-plane MCP server**: AI clients (Dify, Claude Code, etc.) query and operate GaussDB business data through it under three-layer security protection. Connection goes through the **DAS transport track** — SQL is executed via the Data Admin Service (DAS) control-plane HTTPS interface, so the **database port is never reachable from outside**; the MCP can be deployed anywhere with access to the Huawei Cloud control plane (local or cloud, no VPC / dedicated line / EIP required).

**Oracle-compatible (A/ORA) databases are the first-priority scenario**: MERGE INTO, DUAL, MINUS, DECODE, NVL, varchar2 and other Oracle-style syntax are verified on a real A-compatible database (DAS track).

## 1. Security model

| Layer | Mechanism |
|---|---|
| 1 | Server-side SQL whitelist classification + channel lock (READ/WRITE/DANGEROUS tools; statement/channel mismatch is rejected) |
| 2 | Least-privilege account (business operations via a restricted `mcp_ro`-style account; admin account only for initialization) |
| 3 | Credential domain separation: the database password lives in the server-side credentials file and is only used for DAS login/activation requests (`retry_login`); it is never returned to the LLM/client, never appears in SQL execution bodies or logs; one JSONL audit line per call |

On the DAS track the MCP only holds AK/SK (control-plane signature) + connection id; the database password is used only for first-connect and re-activation after session expiry (handed to DAS for hosting), never in the SQL execution path, and connection strings are not stored.

## 2. Install

```bash
uv sync
uv run mcp_server_gaussdb_data            # stdio (default)
uv run mcp_server_gaussdb_data -t streamable-http
```

### 2.1 Configure your AI agent (MCP client)

**stdio** (local agent — Claude Code / Claude Desktop / any standard MCP client). Add to the client's `mcpServers` config:

```json
{
  "mcpServers": {
    "gaussdb-data": {
      "command": "uv",
      "args": [
        "run", "--directory", "/path/to/mcp_server_gaussdb_data",
        "mcp_server_gaussdb_data"
      ],
      "env": {
        "GAUSSDB_DATA_MCP_CREDENTIALS_FILE": "/path/to/credentials.json"
      }
    }
  }
}
```

Claude Code also accepts the shorthand `claude mcp add gaussdb-data -- <command above>`.

**streamable-http** (remote / shared deployment — Dify and HTTP-only clients): start the server as in §8, then point the client at

```json
{"url": "http://<host>:8000/mcp", "headers": {"Authorization": "Bearer <token>"}}
```

Note: Dify supports the HTTP transport only — use the streamable-http form for it. After the first successful connection, verify reachability with `gaussdb_is_database_connected` and pick the database with `gaussdb_list_user_databases` (§4).

## 3. Configuration

### 3.1 credentials.json (0600, hot-reloaded)

```json
{
  "ak": "...", "sk": "...", "region": "cn-north-4",
  "default_instance": "<instance_id>",
  "instances": {
    "<instance_id>": {
      "das_connection_id": "<DAS connection id>",
      "dbname": "mydb",
      "schema": "public",
      "user": "mcp_ro",
      "password": "..."
    }
  }
}
```

| Field | Notes |
|---|---|
| ak/sk | Huawei Cloud AK/SK (control-plane signature; used by DAS interfaces and the automatic IAM project_id lookup) |
| region | Localized names supported ("北京四" → cn-north-4 auto-mapped) |
| das_connection_id | DAS connection id. Source: created when logging into the instance from the DAS console, or produced by the `gaussdb_register_das_connection` tool; **auto-registered when missing** (needs user/password in the entry; RegisterDbUser requires the newer server build) |
| dbname | Database where SQL runs. **If already a user database it is used directly**; when it lands on a system database (postgres etc.) call `gaussdb_list_user_databases` once for selection/creation guidance |
| schema | Default `public` (where business tables/DDL/DML live; use your own business schema if needed). CREATE/DROP DATABASE is routed to the system schema automatically |
| user/password | **Required**: used for first-connect activation and password re-activation after long inactivity / session expiry; keep it for fully automatic self-healing |
| activated | Auto-maintained state flag, **do not set manually**: written true after a password login succeeds; reset to false when re-activation fails. The DAS session expires (~1 hour / after long inactivity, password login is required to re-activate) |

`project_id` may be omitted: the first step of the execution flow resolves and caches it via AK/SK + region against IAM `/v3/projects` (cached per `(ak, region)`); it can also be set explicitly at the top level of credentials.json. Multi-instance: several entries under `instances` with `default_instance`; every execution tool accepts an optional `instance` parameter.

### 3.2 Environment variables

| Variable | Default | Notes |
|---|---|---|
| `GAUSSDB_DATA_MCP_READ_ONLY` | `true` | blocks WRITE/DANGEROUS tools |
| `GAUSSDB_DATA_MCP_ENABLE_DDL` | `false` | enables the DANGEROUS (DDL) channel |
| `GAUSSDB_DATA_MCP_CREDENTIALS_FILE` | empty | credentials.json path |
| `GAUSSDB_DATA_MCP_TOKENS_FILE` | empty | Bearer token file (required for non-loopback HTTP) |
| `GAUSSDB_DATA_MCP_AUDIT_FILE` | empty | audit JSONL (always mirrored to stderr) |
| `GAUSSDB_DATA_MCP_MAX_ROWS` | `200` | row cap per query (also the das perpage) |
| `GAUSSDB_DATA_MCP_MAX_CELL_CHARS` | `256` | cell truncation length |
| `GAUSSDB_DATA_MCP_MAX_SQL_CHARS` | `65536` | SQL length cap |
| `GAUSSDB_DATA_MCP_GUARDRAILS_CONFIG` | empty | YAML rules file path |
| `GAUSSDB_DATA_MCP_PROTECTED_IDS/NAMES/TAGS` | empty | guardrail protected lists (comma-separated; data-plane params are SQL text, so tools/risks matching is typical) |
| `MCP_SERVER_HOST` / `MCP_SERVER_PORT` | `127.0.0.1` / `8000` | HTTP listen address / port |
| `GAUSSDB_DATA_MCP_CLOUD_AK/SK/REGION/PROJECT_ID` | empty | env fallbacks for credentials fields |

This server is das-only (the sole transport is the DAS control-plane HTTPS); no driver switch is needed.

## 4. First-use flow

```text
1) gaussdb_list_user_databases
   ├─ status=ready (dbname is already a user database) → run SQL directly
   ├─ status=guidance_needed + user_databases non-empty
   │    → pick one, set dbname in the credentials entry (hot-reloaded)
   └─ status=guidance_needed + no user database
        → gaussdb_execute_sql_dangerous("CREATE DATABASE mydb")   ← panelKey auto-applied, verified confirms
        → set dbname to mydb
2) All further operations (read/write/DDL/DML/Oracle syntax) run in that user database
   — tables and business objects live in the database's public (or custom) schema; CREATE/DROP DATABASE is routed automatically, no schema concern
```

System databases (postgres/template*) are only for catalog queries and database creation — **never** create business tables there (pg-database DDL hangs).

## 5. Tools (11)

| Tool | Channel | Purpose |
|---|---|---|
| `gaussdb_execute_sql` | READ | single read-only SQL (SELECT/SHOW/EXPLAIN/TABLE/WITH…SELECT) |
| `gaussdb_execute_sql_write` | WRITE | single DML (INSERT/UPDATE/DELETE/MERGE) |
| `gaussdb_execute_sql_dangerous` | DANGEROUS | single DDL (confirmation envelope + `ENABLE_DDL=true`; CREATE DATABASE auto-applies panelKey and returns verified) |
| `gaussdb_explain_sql` | READ | execution plan for SELECT-class statements |
| `gaussdb_list_schemas` / `gaussdb_list_tables` / `gaussdb_describe_table` | READ | schema/table/column browsing (describe includes column comments) |
| `gaussdb_is_database_connected` / `gaussdb_get_connection_info` | READ | liveness (SELECT 1) / connection & credential status |
| `gaussdb_list_user_databases` | READ | user database list + compatibility mode + guidance (status=ready/guidance_needed) |
| `gaussdb_register_das_connection` | WRITE | register a DAS connection (RegisterDbUser) and persist it to credentials |

Exactly one statement per call; multi-statement, UTILITY and dangerous functions are rejected by default. CREATE/DROP DATABASE responses carry a `verified` field (pg_database is queried automatically — a DAS "accepted" response does not mean it executed).

## 6. Automatic mechanisms

| Mechanism | Trigger | Behavior |
|---|---|---|
| panelKey | CREATE/DROP DATABASE | DAS panel session id auto-applied and schema routed to `dbe_alert` (otherwise DAS wraps the statement in a transaction, GaussDB rejects it and the error is swallowed as a fake success). Uses the DAS-generated fixed value (random UUIDs are not recognized by DAS) for now; formal provisioning mechanism pending DAS/R&D confirmation |
| errorMessage fail-fast | DAS swallows SQL errors (success-state code/status) | raises immediately: ordinary SQL errors → `GAUSSDB_DATA_MCP_SQL_ERROR`; auth/password class → `GAUSSDB_DATA_MCP_DAS_AUTH_FAILED`; session-stale class (DAS.3048/logout) → `GAUSSDB_DATA_MCP_DAS_SESSION_EXPIRED` |
| verified | database created/dropped | pg_database queried automatically to confirm |
| session self-heal | empty result shell / DAS.3048 / logout-class error | if previously activated, try password-less `retry_login` renewal first; if still stale or long-inactive, re-activate with password and retry once; on failure reset activated and raise a clear error (session errors normalized to `GAUSSDB_DATA_MCP_DAS_SESSION_EXPIRED`) |
| empty-result guard | still blank shell after heal retry | raises `GAUSSDB_DATA_MCP_DAS_EMPTY_RESULT` instead of silently returning an empty result |
| rate-limit backoff | hung request | no auto-retry; the error is surfaced to the caller |

### 6.1 Troubleshooting common errors

| Error code | Meaning | Action |
|---|---|---|
| `GAUSSDB_DATA_MCP_DAS_AUTH_FAILED` | wrong password / password changed | update `password` in credentials, remove or set `activated=false`, retry |
| `GAUSSDB_DATA_MCP_DAS_LOGIN_FAILED` | login-actions failed (non-2xx HTTP etc.) | check network, AK/SK, instance connection id |
| `GAUSSDB_DATA_MCP_DAS_SESSION_EXPIRED` | session stale and both password-less and password re-activation failed (DAS.3048 etc.) | not a real "SQL runs over 1 hour"; verify password, re-login from DAS console / recreate connection if needed |
| `GAUSSDB_DATA_MCP_DAS_EMPTY_RESULT` | still empty shell after self-heal retry | check whether the connection session is active; recreate the connection and retry |
| `GAUSSDB_DATA_MCP_DAS_PROJECT_UNRESOLVED` | IAM cannot resolve project_id | check IAM projects permission for the AK/SK, or set `project_id` explicitly |

## 7. Usage discipline

- **DAS enforces call-rate protection per connection** (over-limit manifests as silent hangs, no 429); the DAS console and MCP **share the same connection quota** — keep traffic low and **never retry** a hung request (wait or recreate the connection)
- All business operations run in a user database; system databases are only for catalog queries and database creation
- user/password in credentials is required: a password is needed to re-activate after session expiry or long inactivity; wrong password / login failure resets `activated` and raises a clear error (see §6.1) — update the password or re-login from the DAS console

## 8. Deployment (streamable-http + Bearer)

```bash
GAUSSDB_DATA_MCP_CREDENTIALS_FILE=/path/credentials.json \
GAUSSDB_DATA_MCP_TOKENS_FILE=/path/tokens.json \
  uv run mcp_server_gaussdb_data -t streamable-http
```

Client: `{"url": "http://<host>:8000/mcp", "headers": {"Authorization": "Bearer <token>"}}`.

## License

MIT
