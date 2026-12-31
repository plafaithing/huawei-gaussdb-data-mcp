# GaussDB Data MCP Server 设计文档

> **状态**：与当前仓库 `main`（2026-12-31，`9666114` + 文档同步）代码一致。本文从实现反向整理，不是代码的输入规格；两者不一致时以代码为准。
> **读者**：维护者、接入方（Dify / Claude Code 等）、安全评审。
> 面向用户的安装与使用说明见 [README_zh.md](./README_zh.md)；仓库级开发规范见 `docs/development/`。

---

## 1. 背景与目标

### 1.1 问题

AI 客户端（Dify、Claude Code、Claude Desktop 等）需要查询和操作 GaussDB 业务数据，但：

- 数据库端口通常不暴露公网，客户端拿不到 VPC 内直连能力；
- 把数据库密码交给 LLM/客户端不可接受；
- LLM 生成的 SQL 不可全信，需要服务端强制剪裁能力边界。

### 1.2 方案一句话

MCP 服务把 SQL 经**数据管理服务 DAS 的管控面 HTTPS 接口**下发执行——数据库端口零公网可达，MCP 可部署在任何能访问华为云管控面的位置（本地或云上，无需 VPC / 专线 / EIP）。所有 SQL 在进入 DAS 前先经服务端白名单分类器剪裁，并按 READ / WRITE / DANGEROUS 三通道隔离。

### 1.3 目标

| 目标 | 落地方式 |
|---|---|
| 数据查询与操作 | 11 个 MCP 工具：SQL 执行、执行计划、元数据浏览、连接管理 |
| Oracle 兼容（A 兼容库）优先 | MERGE / DUAL / MINUS / DECODE / NVL / varchar2 / 层次查询均已实测 |
| 数据库端口不暴露 | DAS 管控面传输，无需直连数据库 |
| 密码不进入执行链路 | 密码仅在首次登录/注册时交给 DAS，之后免密重登 |
| 能力可审计、可限权 | 三通道 + 只读开关 + DDL 开关 + JSONL 审计 |
| 部署形态灵活 | stdio（本地 agent）与 streamable-http（共享部署）双形态 |

### 1.4 非目标

- **不是管控面 MCP**：实例创建、备份、计费等属于 `server/mcp_huaweicloud_gaussdb`，本服务只做数据面。
- **不提供事务/会话级能力**：每次调用恰好一条语句、自动提交，不支持多语句事务编排。
- **不做行级权限**：权限边界最终由数据库账号（最小权限）与 DAS 账号授权决定。
- **不做结果脱敏**（除审计参数外）：查询结果原样返回给客户端，敏感数据治理依赖数据库账号权限。

---

## 2. 总体架构

```
┌──────────────┐   stdio / streamable-http    ┌─────────────────────────────┐
│ MCP 客户端    │ ───────────────────────────► │ MCP Server (gaussdb-data)   │
│ (Claude Code │      Bearer token(HTTP)      │                             │
│  / Dify ...) │ ◄─────────────────────────── │  tools/        (11 个工具)   │
└──────────────┘     结构化 JSON 结果          │    │                        │
                                              │    ├─ sql_guard  分类器      │
                                              │    ├─ credentials 热轮换     │
                                              │    ├─ das        DAS 驱动    │
                                              │    ├─ audit      JSONL 审计  │
                                              │    └─ auth       Bearer 鉴权 │
                                              └──────┬──────────────────────┘
                                                     │ HTTPS (SDK-HMAC-SHA256)
                                                     ▼
                                     ┌──────────────────────────────┐
                                     │ DAS 管控面                    │
                                     │ das.{region}.myhuaweicloud…  │
                                     │  async-execute-sql-without-key│
                                     │  get-execute-result-without…  │
                                     │  login-actions / db-users     │
                                     └──────────────┬───────────────┘
                                                    │ 华为云内部链路
                                                    ▼
                                     ┌──────────────────────────────┐
                                     │ GaussDB 实例（数据库端口不暴露）│
                                     └──────────────────────────────┘
             IAM /v3/projects（按 AK/SK 自动解析 project_id，缓存）
```

### 2.1 传输形态

| 形态 | 启动 | 信任边界 | 鉴权 |
|---|---|---|---|
| stdio（默认） | `uv run mcp_server_gaussdb_data` | 本机进程间，信任本机 | 无（本地信任） |
| streamable-http | `-t streamable-http` + uvicorn | 网络 | 非回环监听**强制** Bearer token（fail-closed） |

非回环监听且未配置 `GAUSSDB_DATA_MCP_TOKENS_FILE` 时进程直接拒绝启动。回环地址（`127.0.0.1` / `::1` / `localhost`）允许无 token（本地调试），配置了 token 则同样校验。

生产部署建议：MCP 监听 `127.0.0.1:8000`，前置 nginx 终结 TLS 并反向代理 `/mcp`（`proxy_buffering off` 为流式必需），见 `deploy/nginx.conf.example`。

### 2.2 与管控面 MCP 的边界

| | 本服务（数据面） | 管控面 MCP |
|---|---|---|
| 包 | `mcp_server_gaussdb_data` | `mcp_huaweicloud_gaussdb` |
| 接口 | DAS 数据接口 + IAM | GaussDB OpenAPI（实例/备份/监控/计费） |
| 凭证 | AK/SK + DAS 连接 id（+ 可选库账号密码用于自愈） | AK/SK |
| 风险面 | 业务数据读写 | 实例生命周期 |

---

## 3. 关键设计决策

| # | 决策 | 理由 / 代价 |
|---|---|---|
| D1 | **das-only**：唯一传输是 DAS 管控面 HTTPS，无数据库协议直连轨 | 数据库端口零公网可达、部署无网络前提；代价：受 DAS 频率保护与怪癖约束（见 §7.2） |
| D2 | **三通道工具拆分**（READ / WRITE / DANGEROUS 三个执行工具），语句与通道不符即拒 | 把"用户意图"编码进工具选择；服务端 `classify_sql` 二次校验，任何一层都不能单独放行 |
| D3 | **凭证域分离**：密码只存服务端文件，注册/登录时一次性交给 DAS，执行链路不持有 | LLM/客户端永远拿不到密码；代价：自愈需要密码留在条目内（可自愿省略，但失去自动自愈） |
| D4 | **每次调用恰好一条语句**，自动提交 | 消除多语句拼接注入面，审计粒度=语句粒度；代价：无事务编排 |
| D5 | **文件热轮换**：credentials / tokens 每个工具调用重新读取，原子替换即生效 | 免重启换密码、换 token；写回（注册产物）用临时文件 + `os.replace` 原子替换，权限 0600 |
| D6 | **fail-closed 默认值**：只读默认开、DDL 默认关、HTTP 非回环无 token 拒启动 | 默认部署即安全；写能力是显式决策 |
| D7 | **不用 DAS 官方 SDK 的 model 层**，自行签名 + 直解析原始驼峰 JSON | SDK model 会丢驼峰字段（`columnValues` / `executeStatus` 等），且 DAS 接口不在 SDK 标准覆盖内 |
| D8 | **不自建连接池**：DAS 轨 HTTP 无状态，"连接"只是一个 connection id | `free_count()` 恒 0；并发由 DAS 侧配额决定 |
| D9 | **DAS 异常行为显式建模**（吞错 fail-fast、panelKey、空壳自愈、限流不重试） | 这些是实测得到的契约事实，不建模就会"假成功"或挂死（见 §7） |

---

## 4. 模块设计

### 4.1 模块职责与依赖

```
server.py ──► mcp.server MCPServer + core GuardrailsMiddleware
   │             │
   │             ├─ config.DataMcpSettings（环境变量）
   │             ├─ core load_rules（guardrails 规则）
   │             └─ audit.SqlAuditLogger
   │
tools/sql.py ──────► sql_guard.classify_sql
tools/metadata.py ─┘        │
tools/connection.py ────────┘
   │
   ├─► credentials.DbCredentials.load / save_das_connection / load_tokens
   └─► das.DasBackend ──► das._DasHttp ──► requests（HTTPS 到 DAS / IAM）

auth.BearerAuthMiddleware ──► credentials.load_tokens + audit.client_name(contextvar)
```

依赖方向单向向下，无循环；`tools/*` 之间只共享 `sql.py` 的内部 helper（`_pool` / `_settings` / `_format_rows` / `_exec_failed`）。

### 4.2 模块清单

| 模块 | 职责 | 关键接口 |
|---|---|---|
| `config.py` | 环境变量解析与启动期校验 | `DataMcpSettings.from_env()`；布尔/整数非法值统一抛 `McpToolError("MCP_INVALID_ARGS")` |
| `credentials.py` | 凭证/token 热读、区域别名、注册产物写回 | `DbCredentials.load(settings, instance)`、`normalize_region`、`save_das_connection`、`load_tokens` |
| `sql_guard.py` | 单语句分类 READ/WRITE/DANGEROUS，默认拒绝 | `classify_sql(sql, max_sql_chars) -> SqlClassification` |
| `das.py` | DAS 签名 HTTP、两步异步执行、结果解析、注册、会话自愈 | `DasBackend.execute/run_write/register_db_user`、`DasCursor`（DB-API 形态） |
| `audit.py` | JSONL 审计（stderr 恒写 + 可选文件），SQL 截断放宽至 2000 字符，附加客户端身份 | `SqlAuditLogger.emit` |
| `auth.py` | ASGI Bearer 鉴权（常数时间比较、热轮换、失败 401 / 文件坏 503） | `BearerAuthMiddleware` |
| `server.py` | 组装 MCPServer + 中间件，注册 11 个工具，双传输入口 | `build_sql_server()`、`main()` |
| `tools/sql.py` | 三通道执行 + EXPLAIN；通道锁、DDL 开关、建库 verified | 4 个工具 + `_run_channel` |
| `tools/metadata.py` | schema / 表 / 列浏览；标识符白名单 + 参数内联转义 | `gaussdb_list_schemas/list_tables/describe_table` |
| `tools/connection.py` | 探活、连接信息、用户库引导、DAS 连接注册 | 4 个工具 |

### 4.3 凭证模型

```jsonc
// credentials.json（0600，热轮换）
{
  "ak": "...", "sk": "...", "region": "北京四",       // 全局（可被 GAUSSDB_DATA_MCP_CLOUD_* 环境变量兜底）
  "project_id": "",                                  // 可省略 → IAM /v3/projects 自动解析并缓存
  "default_instance": "<instance_id>",
  "instances": {
    "<instance_id>": {
      "das_connection_id": "",                       // 缺失时：ListDbUsers 查重 → RegisterDbUser → 写回
      "dbname": "mydb",                              // 系统库时触发 list_user_databases 引导
      "schema": "public",
      "user": "mcp_ro", "password": "...",           // 必填：首连激活 / 长期未激活或会话过期后带密码重新激活
      "activated": false,                            // 自动维护：密码登录激活成功后 true；重新激活失败时复位 false
      "region": "", "das_host": ""                   // 可选覆盖（私有化/测试环境）
    }
  }
}
```

要点：

- **v2 多实例结构**，兼容 v1 平铺结构（`save_das_connection` 遇 v1 自动迁移到 v2）；
- `project_id` 缺省时在 `execute()` 第一步通过 AK/SK + region 调 IAM `/v3/projects` 解析（按 `(ak, region)` 缓存），先于登录与所有 DAS 请求；
- `activated` 为**自动维护状态位**（不要手填）：仅表示此前密码登录激活成功、DAS 可能持有保存态，不代表当前会话有效；布尔值按 JSON 布尔/字符串布尔解析（`false` 不再被 `bool("False")` 误判为 true）；
- `instance` 参数优先于 `default_instance`；单实例时自动选中，多实例且未指定则报错并列出可选实例；
- **指纹**：对 `{conn, project, region, db, schema, instance}` 做 SHA-256 取前 16 位，仅用于诊断（`gaussdb_get_connection_info` 返回），不暴露密码；
- 密码字段 `repr=False`，不会被日志/调试输出带出；
- token 文件结构 `{"tokens": {name: token}}`，token 必须是可打印 ASCII（HTTP 头语义），非法 token 加载期即拒绝；name 用于审计中的 `client` 字段。

### 4.4 SQL 分类器（`sql_guard.py`）

设计原则：**词法级保守白名单，宁可误拒不漏放**。sqlparse 只做 tokenize，不做语义校验。

分类流程：

```
输入检查（非空 / 无 NUL / 长度 ≤ max_sql_chars）
  └─► 语句边界检查：只允许一条有效语句；终结分号后仅允许空白
        └─► 首关键词判定
              ├─ DDL 集（CREATE/ALTER/DROP/TRUNCATE/RENAME/COMMENT/GRANT/REVOKE）→ DANGEROUS
              ├─ DML 集（INSERT/UPDATE/DELETE/MERGE/REPLACE）→ WRITE（token 扫描再查 DDL/UTILITY）
              ├─ WITH → 按子句扫描：UTILITY 拒；DDL→DANGEROUS；DML→WRITE；否则 READ
              └─ READ 集（SELECT/VALUES/SHOW/EXPLAIN/TABLE/WITH）→ READ（token 扫描查 DML/DDL/UTILITY/INTO）
                    └─ 其余首关键词 → NOT_WHITELISTED
```

所有通道共同拒绝：

| 检查 | 原因 |
|---|---|
| 多语句 / 分号后残留内容 | 拼接注入面；注释也算残留 |
| UTILITY 关键字（PREPARE/EXECUTE/COPY/CALL/LOCK/VACUUM/BEGIN/COMMIT/…） | 会话与文件级副作用无法在单语句模型下约束 |
| 危险函数（`pg_read_file`、`dblink`、`lo_import/export`、`set_config`、`pg_terminate_backend`、advisory lock 家族等） | 服务端文件访问、会话控制、跨会话锁 |
| 敏感会话变量（`row_security`、`session_replication_role`、`synchronous_commit` 等） | 关闭完整性/安全控制 |
| `U&"..."` Unicode 转义 | 可编码任意标识符（如 `U&"\0070g_sleep"`），归一化无法穷举，直接拒 |

函数名识别覆盖三种形态并统一归一：普通标识符、PG 双引号标识符（`String.Symbol`）、MySQL/GaussDB B 兼容反引号（sqlparse 标为带反引号的 Name）。单引号字符串是数据字面量，不参与匹配。注释穿插在函数名与 `(` 之间不影响识别。

**已知保守误报**（接受并在模块 docstring 记录）：列名/别名撞保留字（`SELECT comment FROM t`）、`SELECT ... FOR UPDATE`、列名撞敏感变量名、`SELECT u & 'x'`。

### 4.5 DAS 驱动（`das.py`）

#### 4.5.1 签名

自实现 `SDK-HMAC-SHA256`（与官方 SDK 同算法），两个关键细节：

- **CanonicalURI 末尾强制补 `/`**（SDK 隐藏规范，不补会签名不匹配）；
- GET 的 query 参与规范化（按 key 排序并 URL 编码）。

#### 4.5.2 两步异步执行

```
POST async-execute-sql-without-key
  body: {database_name, schema_name, sql_script, curpage:1, perpage:max_rows,
         ignore_limit:false[, panelKey]}
  → {success:true, executeId}
POST get-execute-result-without-key  {"execute_id": ...}   ← 必须立即调用
  → {metadata:[{label}], columnValues:[{COLUMN_1:...}], rows, executeStatus, errorMessage, ...}
```

**受理与取结果之间不得插入任何逻辑**（禁 sleep/节流）：结果有时效且消费型，取一次即空。

结果解析：

- 列名 = `metadata[i].label`（驼峰字段，SDK model 会丢，所以直解析）；
- 行 = `columnValues[*]["COLUMN_{i+1}"]` 按 metadata 序号还原；
- 受影响行数 = `rows`；
- `perpage = max_rows`，DAS 侧即分页。

#### 4.5.3 schema 动态选择

| 语句 | `schema_name` | panelKey |
|---|---|---|
| `CREATE/DROP DATABASE ...` | `dbe_alert` | 必带（常量，见 §7.2 风险） |
| 其他业务 DDL/DML/SELECT | `credentials.schema`（默认 `public`） | 不带 |

原因：跨库 DDL 在 `public` 下会被 DAS 包进事务执行，GaussDB 拒绝且错误被吞、伪装成功；`dbe_alert` + panelKey 走非事务路径。反之业务建表在 `dbe_alert` 报 `System catalog modifications are currently disallowed`。

#### 4.5.4 连接建立与自愈

```
流程第一步（每次 execute，先于登录与 DAS 调用）
  └─ AK/SK + region 调 IAM /v3/projects 解析 project_id（显式配置则直接使用；按 (ak, region) 缓存）

connection_id 缺失
  ├─ 条目缺 instance_id/user/password → DAS_NO_CONNECTION（fail-fast）
  └─ ListDbUsers 按 username 查重 → 命中复用；未命中 RegisterDbUser(gaussdbv5) → 原子写回 credentials

首次执行（activated=false）
  └─ 必须带密码 retry_login（isSavePassword=true，首联不可跳过）→ 成功后写回 activated=true

运行期
  ├─ 会话失效信号：取结果空壳 / DAS.3048 / logout 类错误
  │    ├─ 曾激活（activated=true）：先免密 retry_login(password=null) 续期 → sleep 3s → 重试
  │    └─ 仍失效或长期未激活：带密码 retry_login 重新激活 → sleep 3s → 重试
  │         ├─ 成功 → 继续；activated 保持 true
  │         └─ 仍失败/登录失败 → 复位 activated=false（写回 credentials），抛明确错误
  ├─ errorMessage 非空 → fail-fast
  │    ├─ 密码/认证类 → DAS_AUTH_FAILED（提示改密）
  │    ├─ 会话失效类（DAS.3048/logout 等）→ DAS_SESSION_EXPIRED
  │    └─ 其他 → SQL_ERROR
  ├─ 自愈后仍为空壳 → DAS_EMPTY_RESULT（不再静默返回空结果）
  └─ DAS 挂死/限流 → 不重试，报错交调用方决策
```

- `activated=true` 不免除首联与重新激活要求：DAS 登录态缓存约 1 小时/长期未激活会失效，免密重登（`password: null`）失败时必须回退带密码 `retry_login` 重新激活；
- 登录响应校验：login-actions 的 HTTP 非 2xx 或返回错误信息时立即抛出（`DAS_AUTH_FAILED` / `DAS_LOGIN_FAILED`）；200 空体按成功处理，其实际有效性由后续 execute 结果兜底；
- 登录与 project 解析用 `threading.RLock` 串行化（修复此前持锁重入非重入锁导致 project_id 解析自死锁的挂死问题）；
- 改密后更新 `password`；`activated` 可删除或置 `false`（重新激活失败时工具也会自动复位）。

#### 4.5.5 DB-API 形态适配

`DasConnection.cursor()` / `DasCursor.execute(sql, params)` 提供最小 DB-API 契约（`description` / `fetchmany/fetchone/fetchall` / `affected_rows`）。参数是**客户端内联**（字符串单引号转义后替换 `%s`）；评估后不采用服务端命名参数化（DAS 侧有自身操作处理），调用方（元数据工具）先过标识符白名单，双保险。

### 4.6 工具面（11 个）

| 工具 | 通道 | 说明 |
|---|---|---|
| `gaussdb_execute_sql` | READ | 单条只读 SQL |
| `gaussdb_execute_sql_write` | WRITE | 单条 DML；需 `READ_ONLY=false` |
| `gaussdb_execute_sql_dangerous` | DANGEROUS | 单条 DDL；需 `READ_ONLY=false` + `ENABLE_DDL=true` |
| `gaussdb_explain_sql` | READ | 仅 SELECT 类（按 risk 锁 READ，防写 CTE） |
| `gaussdb_list_schemas` | READ | schema 浏览 |
| `gaussdb_list_tables` | READ | 表/视图浏览（schema 参数校验） |
| `gaussdb_describe_table` | READ | 列类型/空值/默认值/注释 |
| `gaussdb_is_database_connected` | READ | `SELECT 1` 全链路探活，失败是返回值不是异常 |
| `gaussdb_get_connection_info` | READ | 驱动/host/实例/库/账号/凭证指纹 |
| `gaussdb_list_user_databases` | READ | 用户库 + 兼容模式 + `status`（ready/guidance_needed） |
| `gaussdb_register_das_connection` | WRITE | RegisterDbUser 并写回 connection id（一次性接入） |

通道锁在两层执行：

1. **core 中间件**：基于工具静态风险——`READ_ONLY=true` 时拦截 WRITE/DANGEROUS；规则引擎可 block/confirm/warn（如示例规则直接 block DDL 通道）；DANGEROUS 工具的 `confirm` 参数供 confirm 规则使用；
2. **工具体内**：`classify_sql` 结果必须与工具通道一致，否则 `RISK_MISMATCH`；DDL 还需 `ENABLE_DDL=true`。

结果格式：`{columns, row_count, rows, truncated}`，行数上限 `max_rows`（多取一行判断 `truncated`），单元格超过 `max_cell_chars` 截断加 `…`。DDL 执行后，`CREATE/DROP DATABASE` 自动查 `pg_database` 回填 `verified`（`null` 表示未验证/验证失败，不吞执行结果）。

### 4.7 审计（`audit.py`）

- 每次工具调用一行 JSONL，**恒写 stderr**，配置了 `GAUSSDB_DATA_MCP_AUDIT_FILE` 时同时追加文件；文件写入失败不中断工具调用，降级在 stderr 输出 `{"event": "audit_file_error", "path": ...}`（与 core 一致）；
- 字段：`ts`（UTC 毫秒格式 `YYYY-MM-DDTHH:MM:SS.mmmZ`，与 core AuditLogger 一致）、`event: "tool_call"`、core 中间件产生的 tool/risk/decision/params 等、`client`（HTTP 下为 token 名，stdio 为 `"stdio"`）；
- `query` 键截断到 2000 字符（诊断需要），其余字符串参数 200 字符；`params` 中值为 `None` 的键省略（与 core 一致）；
- 脱敏：探测 core 的 masking 引擎（1.0 私有 `_masking` / 1.1 公开 `masking`），都没有时降级为不脱敏但照常落盘；
- 双版本兼容：完整重写 `emit` 以放宽 query 截断（core 在方法体内硬编码 200，父类调用会被二次截断）。

### 4.8 HTTP 鉴权（`auth.py`）

- ASGI 中间件，仅处理 `scope.type == "http"`，其他原样透传；
- 每次请求热读 tokens 文件 → 轮换免重启；
- `hmac.compare_digest` 字节比较（常数时间；str 版遇非 ASCII 会 TypeError）；
- scheme 大小写不敏感（RFC 7235）；
- 失败 401 + `WWW-Authenticate: Bearer realm="gaussdb-data-mcp"`；
- tokens 文件缺失/损坏（原子替换中间态）→ 503 + `Retry-After: 5`，不冒泡成 500；
- 匹配到的 token 名写入 `contextvar`，审计用它标识客户端。

### 4.9 中间件（`server.py`）

复用 core `GuardrailsMiddleware`，只覆写错误转换出口以改写只读拦截 hint（指向 `GAUSSDB_DATA_MCP_READ_ONLY`）：`_error`（core 1.1.x）与 `_error_result`（core 1.0.0）两个方法名同时覆写以兼容 `huaweicloud-mcp-core>=1.0,<2`，规则评估、raise 路径、审计 decision 全部保持 core 语义。

不使用 core 的 `build_server`：它读 `HUAWEICLOUD_*`、默认只读 False、服务名带 `huaweicloud` 前缀，均不符合数据面需求。

---

## 5. 关键流程

### 5.1 首次接入

```
1) gaussdb_list_user_databases
   ├─ status=ready（dbname 已是用户库）→ 直接执行 SQL
   ├─ status=guidance_needed + 有用户库 → 用户选库，改 credentials 的 dbname（热轮换生效）
   └─ status=guidance_needed + 无用户库
        → gaussdb_execute_sql_dangerous("CREATE DATABASE mydb")
          （自动 dbe_alert + panelKey，返回 verified 确认 pg_database 已存在）
        → 改 dbname = mydb
2) 业务操作全部在用户库执行；系统库只用于建库引导与系统目录查询
```

### 5.2 一次读查询

```
工具调用 → 中间件（只读/规则/审计）→ classify_sql(READ 校验)
 → DbCredentials.load（热读文件）
 → 第一步：解析 project_id（IAM /v3/projects，缺省时）
 → connection_id 缺失？→ 查重/注册/写回
 → 未激活？→ 带密 retry_login 首联
 → POST 执行受理 → POST 取结果（零间隔）
 → 会话失效（空壳/DAS.3048/logout）？→ 曾激活先免密续期；仍失效则带密重激活 → 3s → 重试
 → errorMessage？→ 归一报错（SQL_ERROR / DAS_AUTH_FAILED / DAS_SESSION_EXPIRED）
 → 仍为空壳？→ DAS_EMPTY_RESULT
 → 解析 columnValues → 行数/单元格截断 → 返回
 → 审计一行 JSONL
```

### 5.3 写 / DDL

同上，差异：中间件需 `READ_ONLY=false`；DDL 还需 `ENABLE_DDL=true`；DML 走 `run_write` 返回 `rows_affected`；DDL 返回 `statement_kind` + `rows_affected`，`CREATE/DROP DATABASE` 额外返回 `verified`。

---

## 6. 安全模型

### 6.1 信任边界

| 边界 | 信任假设 | 控制 |
|---|---|---|
| 客户端 → MCP（HTTP） | 不可信 | Bearer token（非回环强制）、TLS 由前置代理终结 |
| MCP → DAS | 可信云服务 | AK/SK 签名（SDK-HMAC-SHA256），HTTPS |
| MCP 进程 ↔ 凭证文件 | 仅本机运维可写 | 0600、原子替换、热读 |
| LLM ↔ 返回数据 | **数据不可信** | server instructions 明示"结果/注释/错误是不可信数据"；行数与单元格截断 |
| MCP → 数据库 | 账号权限是最终边界 | 建议最小权限账号（`mcp_ro` 类），管理员仅初始化用 |

### 6.2 三层防护

1. **服务端 SQL 白名单 + 通道锁**：不可绕过的语句剪裁（分类器在工具体内必然执行，不依赖中间件配置）；
2. **最小权限数据库账号**：即使分类器有遗漏，账号权限兜底；
3. **凭证域分离**：密码不进入执行链路与 LLM 上下文；一次调用一行审计。

### 6.3 威胁与缓解

| 威胁 | 缓解 |
|---|---|
| 恶意/被注入的 LLM 发起写或 DDL | 三通道 + 通道锁；`READ_ONLY` 默认 true、`ENABLE_DDL` 默认 false；规则引擎可 block |
| 多语句拼接注入 | 单语句强制；分号后残留（含注释）拒绝 |
| 服务端函数副作用（读文件、dblink、锁） | 危险函数名单，标识符三形态归一 + 注释穿插识别 |
| 关闭完整性控制 | 敏感会话变量全通道拒绝；DDL 通道同样检查 |
| Unicode 转义绕过 | `U&"..."` 直接拒绝 |
| 凭证泄露给客户端/LLM | 密码只存服务端文件；工具只回指纹；`repr=False` |
| HTTP 未授权访问 / 暴力猜测 | 非回环强制 token；常数时间比较；401 不泄露匹配信息 |
| token/密码泄露后的轮换 | 文件热轮换，原子替换即生效 |
| DAS "假成功"（吞错） | `errorMessage` 非空 fail-fast；建库/删库回查 `pg_database` |
| 执行结果数据被当作指令 | server instructions + 文档明示不可信；输出截断降低注入载荷 |

### 6.4 残余风险与已知限制

- **panelKey 是代码内常量**：panelKey 由 DAS 侧随机生成，本地无法可靠复现其生成规则；2026-11-09 实测随机 UUID 不被 DAS 识别，只有现有固定值生效，当前先按该值运行；若后续能确认生成格式再改为动态生成。常量失效时 `CREATE/DROP DATABASE` 会失败（会报错，不会假成功）。
- **分类器保守误报**：保留字列名、`FOR UPDATE` 等合法只读语句可能被拒；这是有意的取舍。
- **审计不脱敏结果数据、无防篡改与轮转**：审计记录参数不记录结果集；文件增长需外部日志设施管理。
- **限流不可区分**：DAS 超限后不返回 429 而是挂起，客户端无法区分"慢"与"被限流"；设计选择不自动重试。
- **自愈依赖密码**：credentials 中 `user/password` 必填且必须保留；未配密码会在加载期报错，内联构造无密码时返回 `DAS_NO_PASSWORD`。
- **login-actions 200 空体无法直接判错**：只能校验非 2xx / 错误信息；若 DAS 返回 200 空体但实际未激活，只能靠后续 execute 结果触发自愈或报错。
- **metadata 使用 `col_description` 依赖 `pg_class/pg_namespace` 可见性**：低权限账号可能查不到注释（返回空，不报错）。
- **DAS 接口无事务语义**：DDL 与非 DDL 均为自动提交；无法回滚。
- **中文编码 `?`（U4）**：原贵阳测试报告出现；上海一（cn-east-3，UTF8 库）实测未复现（SELECT 字面量、中文别名、varchar2 均正常返回 UTF-8）。写入路径/其他实例待复测。

---

## 7. 失败模式与运维

### 7.1 错误码与报错格式

统一约定：服务端自定义错误码使用 `GAUSSDB_DATA_MCP_` 前缀；通用框架错误沿用 core 的 `MCP_*`（`MCP_INVALID_ARGS` / `MCP_CREDENTIAL_ERROR` / `MCP_READ_ONLY` / `MCP_GUARDRAIL_*`）。错误 `message` 与 `hint` 统一英文，每个校验/业务错误均带可执行 hint。

| 错误码 | 触发 | 处理建议 |
|---|---|---|
| `EMPTY` / `NUL_BYTE` / `TOO_LONG` | 输入不合法 | 修 SQL |
| `MULTI_STATEMENT` | 多语句/分号后残留 | 拆成多次调用 |
| `NOT_WHITELISTED` | 首关键词不在白名单 | 用对应通道工具 |
| `FORBIDDEN_KEYWORD` / `SENSITIVE_VAR` / `FORBIDDEN_FUNCTION` | 扫描层拒绝 | 改写语句或走审批流程 |
| `RISK_MISMATCH` | 语句通道与工具不符 | 换工具 |
| `DDL_DISABLED` | `ENABLE_DDL=false` | 显式开启 |
| `INVALID_IDENTIFIER` | schema/table 名不合法 | 修正名称 |
| `EXEC_FAILED` | 驱动/执行异常（含 DAS 层） | 检查语法；池连接回收可重试一次 |
| `SQL_ERROR` | DAS `errorMessage` | 按报错修 SQL |
| `DAS_AUTH_FAILED` | 账号密码错误/已改密 | 更新密码并清 `activated`（失败时已自动复位） |
| `DAS_LOGIN_FAILED` | login-actions HTTP 非 2xx 或返回错误信息 | 查网络、AK/SK、连接 id |
| `DAS_SESSION_EXPIRED` | 会话失效且免密+密码重新激活均失败（DAS.3048 等） | 非真实“超 1 小时”；核对密码，必要时控制台重登/重建连接 |
| `DAS_EMPTY_RESULT` | 自愈重试后仍返回空壳 | 检查会话激活态，必要时重建连接后重试 |
| `DAS_NO_PASSWORD` | 需重激活但内联凭据无密码 | 补配 `password` |
| `DAS_EXECUTE_FAILED` | 受理失败/重登后仍失败 | 检查连接 id 与实例状态 |
| `DAS_NO_CONNECTION` | 缺 connection id 且无法自动注册 | 补 instance_id/user/password 或显式注册 |
| `DAS_NO_DATABASE` | 未配置 dbname | 配置库名 |
| `DAS_PROJECT_UNRESOLVED` / `DAS_REGISTER_FAILED` | IAM/注册失败 | 查 AK/SK、region、IAM 权限或显式配置 `project_id` |
| `MCP_CREDENTIAL_ERROR` | 凭证/token 文件不可用或不合法 | 原子替换为合法 JSON + 0600 |
| `MCP_INVALID_ARGS` | 环境变量非法 | 修正 env |
| `MCP_READ_ONLY` | 只读模式拦截写通道 | 合规环境显式关闭只读 |

### 7.2 DAS 使用纪律

- **DAS 对连接有调用频率保护，超限表现为无响应式封锁**（不返回 429）；DAS 控制台界面与 MCP 共享同一连接配额——保持低频。
- 请求挂死时**不要重试**：等待或重建连接；重试会加重挂起态。
- 会话自愈内部在每个重激活尝试后 sleep 3s 重试一次，属于唯一例外。

### 7.3 部署拓扑

| 场景 | 形态 | 要点 |
|---|---|---|
| 本地 agent | stdio | `uv run`，env 指定 credentials 文件；无网络暴露 |
| Dify / 共享部署 | streamable-http | 非回环必须 tokens 文件；TLS 由 nginx 终结；`proxy_buffering off` |
| 多数据库 | 每实例一个 MCP 进程 或 单进程多实例条目 | 单进程多实例通过 `instance` 参数选择；进程级只读/DDL 开关共享 |

---

## 8. 配置参考

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `GAUSSDB_DATA_MCP_READ_ONLY` | `true` | 拦截 WRITE/DANGEROUS（启动快照） |
| `GAUSSDB_DATA_MCP_ENABLE_DDL` | `false` | 开启 DANGEROUS 通道（每调用热读） |
| `GAUSSDB_DATA_MCP_CREDENTIALS_FILE` | 空 | credentials.json 路径 |
| `GAUSSDB_DATA_MCP_TOKENS_FILE` | 空 | HTTP Bearer token 文件 |
| `GAUSSDB_DATA_MCP_AUDIT_FILE` | 空 | 审计 JSONL（stderr 恒写） |
| `GAUSSDB_DATA_MCP_MAX_ROWS` | `200` | 行数上限（DAS 轨同时是 perpage） |
| `GAUSSDB_DATA_MCP_MAX_CELL_CHARS` | `256` | 单元格截断长度 |
| `GAUSSDB_DATA_MCP_MAX_SQL_CHARS` | `65536` | SQL 长度上限 |
| `GAUSSDB_DATA_MCP_GUARDRAILS_CONFIG` | 空 | YAML 规则文件路径 |
| `GAUSSDB_DATA_MCP_PROTECTED_IDS/NAMES/TAGS` | 空 | core guardrails 资源保护（数据面参数是 SQL 文本，通常不命中，见示例说明） |
| `MCP_SERVER_HOST` / `MCP_SERVER_PORT` | `127.0.0.1` / `8000` | HTTP 监听 |
| `GAUSSDB_DATA_MCP_CLOUD_AK/SK/REGION/PROJECT_ID` | 空 | 凭证文件字段的 env 兜底 |

---

## 9. 测试策略

- 单元测试以 mock/fake 替代真实 DAS HTTP（CI 不触云）；共 6 个测试文件（187 用例），覆盖配置、凭证、DAS 驱动、鉴权、分类器、工具层（sql/metadata/connection）；当前覆盖率 87.20%（80% 门禁通过）；
- 2026-12-31 新增回归：project_id 先解析且死锁不挂死、activated 会话过期免密失败回退密码激活、登录失败复位 activated、DAS.3048 归类、空壳兜底、login 响应错误、activated=false 布尔解析；
- `pytest` 强制覆盖率 ≥80%（`--cov-fail-under=80`）；
- 分类器测试含对抗用例：注释穿插函数调用、大小写折叠、反引号/双引号标识符、Unicode 转义、CTE 隐藏 DDL、写 CTE、A 兼容层次查询、`SELECT ... FOR UPDATE` 保守拒绝等；
- 认证测试覆盖热轮换、非 ASCII token fail-closed、503 重试语义、scheme 大小写；
- 版本兼容测试固定断言 `huaweicloud-mcp-core` 与 `sqlparse` 版本区间。

---

## 10. 待决 / 演进方向

1. **panelKey 生成规则**：当前沿用 DAS 侧生成的现有固定值（本地无法确认其随机生成规则；若后续能复现格式再改为动态生成）。
2. **DAS 命名参数化（不做）**：DAS 侧有自己的操作处理，不引入服务端命名参数化；维持客户端内联转义 + 标识符白名单。
3. **限流语义**：DAS 无 429，建议推动服务端返回明确限流错误，以便实现可控退避。
4. **连接元数据持久化**：`activated`/connection id 写回靠文件原子替换；多进程部署时需外部协调（当前假设单进程）。
5. **结果脱敏**：数据面输出未脱敏，若接入含敏感数据的库需另行评估。

---

## 11. 2026-12-31 变更与实测记录

- **死锁修复**：`execute()` 第一步先用 AK/SK 解析 `project_id`；`_lock` 改 `RLock`，修复持锁调用 `_project()` 的自死锁（未填 project_id + 首联场景挂死）。
- **会话激活修复**：`activated=true` 过期后先免密续期，仍失效则回退带密码 `retry_login` 重新激活；全部失败复位 `activated=false`；首联始终带密码。
- **布尔解析修复**：`activated: false` 曾因 `bool("False")` 被当成 true，已按真实布尔解析。
- **错误归一与空壳兜底**：新增 `DAS_LOGIN_FAILED` / `DAS_SESSION_EXPIRED` / `DAS_EMPTY_RESULT` / `DAS_NO_PASSWORD`；login-actions 响应校验。
- **真实实例验证**：上海一（cn-east-3）实例实测通过 project_id IAM 自动解析、`activated=true` 会话自愈（免密续期）、首联带密码激活、SELECT/元数据/用户库查询；中文 UTF-8 往返正常，未复现 `?` 问题。

---

## 附录：相关内部材料

代码注释中的 `survey/00`、`survey/07` 等是立项期的内部调研/实测记录（不在仓库内），本文已把其中的契约事实（DAS 接口形态、吞错、panelKey、空壳、限流）提炼进 §4 / §6 / §7。

## 许可证

MIT
