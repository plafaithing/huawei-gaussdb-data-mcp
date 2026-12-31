# GaussDB Data MCP Server

> **语言切换：** [English](./README.md) | 中文

GaussDB **数据面 MCP 服务**：AI 客户端（Dify、Claude Code 等）通过它在三层安全防护下查询与操作 GaussDB 业务数据。连接走 **DAS 传输轨**——SQL 经数据管理服务（DAS）的管控面 HTTPS 接口执行，**数据库端口零公网可达**，MCP 可部署在任意能访问华为云管控面的位置（本地 / 云上均可，无需 VPC、专线或 EIP）。

**Oracle 兼容（A/ORA）库是第一优先场景**：MERGE INTO、DUAL、MINUS、DECODE、NVL、varchar2 等 Oracle 系语法已在真实 A 兼容库上实测通过（DAS 轨验证）。

## 1. 安全模型

| 层 | 机制 |
|---|---|
| 第一层 | 服务端 SQL 白名单分类 + 通道锁（READ/WRITE/DANGEROUS 三工具，语句与通道不符即拒） |
| 第二层 | 最小权限账号（业务操作用 `mcp_ro` 类只读/受限账号，管理员账号仅用于初始化） |
| 第三层 | 凭证域分离：数据库密码只存服务端 credentials 文件，仅用于向 DAS 的登录/激活请求（`retry_login`）；不返回给 LLM/客户端、不出现在 SQL 执行请求体与日志中；每次调用一行 JSONL 审计 |

DAS 轨下 MCP 只持 AK/SK（管控面签名）+ 连接 id；数据库密码仅用于首联与会话失效后的重新激活（交给 DAS 托管），不进入 SQL 执行链路，连接串不落盘。

## 2. 安装

```bash
uv sync
uv run mcp_server_gaussdb_data            # stdio（默认）
uv run mcp_server_gaussdb_data -t streamable-http
```

### 2.1 在 AI agent（MCP 客户端）中配置

**stdio**（本地 agent——Claude Code / Claude Desktop / 任何标准 MCP 客户端）。写入客户端的 `mcpServers` 配置：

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

Claude Code 也可用快捷命令：`claude mcp add gaussdb-data -- <上面的启动命令>`。

**streamable-http**（远程 / 共享部署——Dify 等仅 HTTP 的客户端）：按 §8 启动服务后，客户端配置

```json
{"url": "http://<host>:8000/mcp", "headers": {"Authorization": "Bearer <token>"}}
```

注意：Dify 仅支持 HTTP 传输——接入 Dify 必须用 streamable-http 形态。首次连上后先用 `gaussdb_is_database_connected` 验证连通、用 `gaussdb_list_user_databases` 选库（§4）。

## 3. 配置

### 3.1 credentials.json（0600，热轮换）

```json
{
  "ak": "...", "sk": "...", "region": "北京四",
  "default_instance": "<instance_id>",
  "instances": {
    "<instance_id>": {
      "das_connection_id": "<DAS 连接 id>",
      "dbname": "mydb",
      "schema": "public",
      "user": "mcp_ro",
      "password": "..."
    }
  }
}
```

| 字段 | 说明 |
|---|---|
| ak/sk | 华为云 AK/SK（管控面签名；DAS 接口与 IAM 自动查 project_id 均使用） |
| region | 支持中文区域名（"北京四"→cn-north-4 自动映射） |
| das_connection_id | DAS 连接 id。来源：DAS 控制台登录实例产生，或 `gaussdb_register_das_connection` 工具注册产生；**缺失时 das 轨自动注册**（需条目内有 user/password） |
| dbname | 执行 SQL 的库。**已配置用户库则直接使用**；落在系统库（postgres 等）时首次调用 `gaussdb_list_user_databases` 获取选择/建库引导 |
| schema | 默认 `public`（业务表/业务 DDL/DML 所在 schema，可自定义业务 schema） |
| user/password | **必填**：用于首联激活以及长期未激活/会话过期后的带密码重新激活；保留以启用全自动自愈 |
| activated | 自动维护的状态位，**不要手填**：密码登录激活成功后写回 true；重新激活失败时复位 false。DAS 登录态会过期（约 1 小时/长期未激活后需密码重新激活） |

`project_id` 可不填：执行流程第一步会用 AK/SK + region 调 IAM `/v3/projects` 解析并缓存（按 `(ak, region)` 缓存）；也可在 credentials.json 顶层显式填写 `project_id` 直接使用。多实例：`instances` 下多个条目，`default_instance` 指定默认；所有执行工具有可选 `instance` 参数。

### 3.2 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `GAUSSDB_DATA_MCP_READ_ONLY` | `true` | 拦截 WRITE/DANGEROUS 工具 |
| `GAUSSDB_DATA_MCP_ENABLE_DDL` | `false` | 开启 DANGEROUS（DDL）通道 |
| `GAUSSDB_DATA_MCP_CREDENTIALS_FILE` | 空 | credentials.json 路径 |
| `GAUSSDB_DATA_MCP_TOKENS_FILE` | 空 | HTTP Bearer token 文件（非回环监听必配） |
| `GAUSSDB_DATA_MCP_AUDIT_FILE` | 空 | 审计 JSONL（始终同时写 stderr） |
| `GAUSSDB_DATA_MCP_MAX_ROWS` | `200` | 单次查询行数上限（das 轨同时作为 perpage） |
| `GAUSSDB_DATA_MCP_MAX_CELL_CHARS` | `256` | 单元格截断长度 |
| `GAUSSDB_DATA_MCP_MAX_SQL_CHARS` | `65536` | SQL 长度上限 |
| `GAUSSDB_DATA_MCP_GUARDRAILS_CONFIG` | 空 | YAML 规则文件路径 |
| `GAUSSDB_DATA_MCP_PROTECTED_IDS/NAMES/TAGS` | 空 | 规则资源保护名单（逗号分隔；数据面参数是 SQL 文本，通常用 tools/risks 匹配） |
| `MCP_SERVER_HOST` / `MCP_SERVER_PORT` | `127.0.0.1` / `8000` | HTTP 监听地址 / 端口 |
| `GAUSSDB_DATA_MCP_CLOUD_AK/SK/REGION/PROJECT_ID` | 空 | credentials 字段的环境变量兜底 |

本服务为 das-only（唯一传输为 DAS 管控面 HTTPS），无需配置驱动开关。

## 4. 首次使用流程

```text
1) gaussdb_list_user_databases
   ├─ status=ready（dbname 已是用户库）→ 直接执行 SQL
   ├─ status=guidance_needed + user_databases 非空
   │    → 从清单选择，把 dbname 改为目标库（热轮换即生效）
   └─ status=guidance_needed + 无用户库
        → gaussdb_execute_sql_dangerous("CREATE DATABASE mydb")   ← 自动带 panelKey，verified 确认建成
        → dbname 改为 mydb
2) 之后一切操作（读写/建表/DML/Oracle 语法）都在该用户库执行
   —— 表/业务对象落在库的 public（或自定义）schema；CREATE/DROP DATABASE 由系统自动处理，无需关心 schema
```

系统库（postgres/template*）只用于查系统目录与建库，**不要**在其中建业务表（pg 库 DDL 会挂死）。

## 5. 工具（11 个）

| 工具 | 通道 | 用途 |
|---|---|---|
| `gaussdb_execute_sql` | READ | 单条只读 SQL（SELECT/SHOW/EXPLAIN/TABLE/WITH…SELECT） |
| `gaussdb_execute_sql_write` | WRITE | 单条 DML（INSERT/UPDATE/DELETE/MERGE） |
| `gaussdb_execute_sql_dangerous` | DANGEROUS | 单条 DDL（确认信封 + `ENABLE_DDL=true`；建库自动带 panelKey 并返回 verified） |
| `gaussdb_explain_sql` | READ | SELECT 类语句的执行计划 |
| `gaussdb_list_schemas` / `gaussdb_list_tables` / `gaussdb_describe_table` | READ | schema/表/列浏览（describe 含列注释） |
| `gaussdb_is_database_connected` / `gaussdb_get_connection_info` | READ | 探活（SELECT 1）/ 连接与凭证状态 |
| `gaussdb_list_user_databases` | READ | 用户库清单 + 兼容模式 + 引导（status=ready/guidance_needed） |
| `gaussdb_register_das_connection` | WRITE | 注册 DAS 连接（RegisterDbUser）并写回 credentials——首次接入用 |

每次调用恰好执行一条语句；多语句、UTILITY、危险函数默认拒绝。CREATE/DROP DATABASE 的响应含 `verified` 字段（自动查 pg_database 确认生效——DAS 侧"受理成功"不等于实际执行）。

## 6. 运行期自动机制

| 机制 | 触发 | 行为 |
|---|---|---|
| panelKey | CREATE/DROP DATABASE | 请求自动携带 DAS 面板会话 id，schema 路由到 `dbe_alert`（否则 DAS 包事务执行，GaussDB 拒绝且错误被吞、伪装成功）。当前使用 DAS 侧生成的固定值（随机 UUID 不被 DAS 识别），先按该值运行，正式发放机制待 DAS/研发确认 |
| errorMessage fail-fast | DAS 吞错（状态层全"成功"） | 立即报错：普通 SQL 错误抛 `GAUSSDB_DATA_MCP_SQL_ERROR`；密码/认证类归一为 `GAUSSDB_DATA_MCP_DAS_AUTH_FAILED`；会话失效类（DAS.3048/logout）归一为 `GAUSSDB_DATA_MCP_DAS_SESSION_EXPIRED` |
| verified | 建库/删库完成 | 自动查 pg_database 确认生效 |
| 会话自愈 | 取结果空壳 / DAS.3048 / logout 类错误 | 曾激活先免密 `retry_login` 续期；仍失效或长期未激活则带密码重新激活并重试一次；仍失败则复位 activated 并报明确错误（会话失效类归一为 `GAUSSDB_DATA_MCP_DAS_SESSION_EXPIRED`） |
| 空结果兜底 | 自愈重试后仍为空壳 | 抛 `GAUSSDB_DATA_MCP_DAS_EMPTY_RESULT`，不静默返回空结果 |
| 限流退避 | 请求挂死 | 不自动重试，报错交由调用方决策 |

### 6.1 常见错误排查

| 错误码 | 含义 | 处理 |
|---|---|---|
| `GAUSSDB_DATA_MCP_DAS_AUTH_FAILED` | 账号密码错误/已改密 | 更新 credentials 的 `password`，删除或置 `activated=false` 后重试 |
| `GAUSSDB_DATA_MCP_DAS_LOGIN_FAILED` | login-actions 失败（HTTP 非 2xx 等） | 检查网络、AK/SK、实例连接 id |
| `GAUSSDB_DATA_MCP_DAS_SESSION_EXPIRED` | 会话失效且免密+密码重新激活均失败（DAS.3048 等） | 不是真的“SQL 超 1 小时”；核对密码，必要时控制台重新登录/重建连接 |
| `GAUSSDB_DATA_MCP_DAS_EMPTY_RESULT` | 自愈重试后仍返回空壳 | 检查连接会话是否激活，必要时重建连接后重试 |
| `GAUSSDB_DATA_MCP_DAS_PROJECT_UNRESOLVED` | IAM 查不到 project_id | 检查 AK/SK 的 IAM projects 权限，或显式配置 `project_id` |

## 7. 使用纪律

- **DAS 对连接有调用频率保护**（超限后无响应式封锁，不返回 429）；DAS 控制台界面与 MCP **共享同一连接配额**——保持低频，请求挂死时**不要重试**（等待或重建连接）
- 业务操作一律在用户库执行；系统库只做建库引导与系统目录查询
- credentials 中的 user/password 必填：会话过期或长期未激活时需要密码重新激活；密码错误或登录失败会复位 `activated` 并报错（见 §6.1），需更新密码或控制台重新登录激活

## 8. 部署（streamable-http + Bearer）

```bash
GAUSSDB_DATA_MCP_CREDENTIALS_FILE=/path/credentials.json \
GAUSSDB_DATA_MCP_TOKENS_FILE=/path/tokens.json \
  uv run mcp_server_gaussdb_data -t streamable-http
```

客户端：`{"url": "http://<host>:8000/mcp", "headers": {"Authorization": "Bearer <token>"}}`。审计 JSONL 与 token 轮换细节见 `--help` 与源码内注释。

## 许可证

MIT
