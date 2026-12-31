"""DAS 数据面驱动轨：SQL over 管控面 HTTPS（数据库端口零公网可达）。

契约见 survey/07：
- 执行 POST /v3/{project}/connections/{conn}/async-execute-sql-without-key
  body {database_name✱, schema_name✱, sql_script✱, curpage, perpage, ignore_limit:false}
  → {"success": true, "executeId": "..."}
- 取结果 POST .../get-execute-result-without-key body {"execute_id": ...}——须执行后立即调用
  （结果有时效且消费型，取一次即空）
- 响应全驼峰：rows / metadata[{label,...}] / columnValues[{COLUMN_N: value}] / executeStatus /
  timeDelay / bigTable / exceedData——SDK model 会丢驼峰字段，必须直解析原始 JSON
- 列名还原：columnValues 行内键 COLUMN_N → metadata[N-1].label
- DAS.5018 会话失效：execute_login_connection_new(retry_login) 自愈一次后重试
- 签名：SDK-HMAC-SHA256；CanonicalURI 末尾强制补 "/"（SDK 隐藏规范）
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any

import requests
from huaweicloud_mcp_core.errors import McpToolError

from .credentials import DbCredentials

_EXECUTE_PATH = "/v3/{project}/connections/{conn}/async-execute-sql-without-key"
_RESULT_PATH = "/v3/{project}/connections/{conn}/get-execute-result-without-key"
_LOGIN_PATH = "/v3/{project}/connections/{conn}/login-actions"
_REGISTER_PATH = "/v3/{project}/instances/{iid}/db-users"
_REGISTER_DATASTORE = "gaussdbv5"
_LIST_DB_USERS_PATH = "/v3/{project}/instances/{iid}/db-users"
_IAM_HOST = "iam.myhuaweicloud.com"
_TIMEOUT = 30
# 跨库 DDL 语句识别（大小写不敏感）：此类语句必须携带 panelKey（survey/07 实测）
_CROSS_DB_DDL_RE = re.compile(r"^\s*(CREATE|DROP)\s+DATABASE\b", re.IGNORECASE)
# panelKey 必须为服务端认可的有效面板会话 id（2026-11-09 实测：随机 UUID 不被
# 识别，走事务路径必败；研发提供的固定值生效——test_flow_db 建成。发放机制待研发确认）
_PANEL_KEY = "c1eac952-4d96-4f50-8873-86015231"


def _url_quote(s: str) -> str:
    from urllib.parse import quote
    return quote(s, safe="~")


def _die(code: str, message: str, hint: str | None = None) -> McpToolError:
    return McpToolError(code, message, hint=hint) if hint else McpToolError(code, message)


def _auth_error(err: str) -> McpToolError:
    return _die(
        "GAUSSDB_DATA_MCP_DAS_AUTH_FAILED",
        f"Incorrect database password (it may have been changed): {err[:200]}",
        hint="Update 'password' in the credentials entry; remove or reset 'activated', then retry.",
    )


def _is_auth_error(err: str) -> bool:
    low = err.lower()
    return ("password" in low or "密码" in err or "authentication" in low
            or "login denied" in low) and "logout" not in low


def _result_error(result: dict[str, Any]) -> str:
    err = str(result.get("errorMessage") or result.get("error_msg") or "")
    if err:
        return err
    code = str(result.get("errorCodeStr") or "")
    return code if code.upper() in {"DAS.3048", "DAS.5018"} else ""


def _is_session_error(err: str) -> bool:
    low = err.lower()
    return any(m in low for m in ("das.3048", "das.5018", "logout", "exceeds 1 hour"))


def _is_blank_shell(result: dict[str, Any]) -> bool:
    return not (
        result.get("metadata") or result.get("columnValues") or result.get("executeStatus")
    )


class _DasHttp:
    """签名 HTTP：CanonicalURI 尾补 / + SDK-HMAC-SHA256（与官方 SDK 同算法）。"""

    def __init__(self, host: str, ak: str, sk: str) -> None:
        self._host = host
        self._ak = ak
        self._sk = sk

    def post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        return self._send("POST", path, json.dumps(body), [])


    def get(self, host: str, path: str, query: list[tuple[str, str]]) -> dict[str, Any]:
        # GET 签名：query 参与规范化（按 key 排序、URL 编码）
        return self._send("GET", path, "", query, host=host)


    def _send(self, method: str, path: str, body_str: str, query: list[tuple[str, str]],
              host: str | None = None) -> dict[str, Any]:
        host = host or self._host
        date = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        canonical_uri = path if path.endswith("/") else path + "/"
        canonical_query = "&".join(
            f"{_url_quote(k)}={_url_quote(v)}" for k, v in sorted(query)
        )
        canonical_headers = f"content-type:application/json\nhost:{host}\nx-sdk-date:{date}\n"
        signed_headers = "content-type;host;x-sdk-date"
        payload_hash = hashlib.sha256(body_str.encode("utf-8")).hexdigest()
        canonical_request = (
            f"{method}\n{canonical_uri}\n{canonical_query}\n{canonical_headers}\n{signed_headers}\n{payload_hash}"
        )
        string_to_sign = (
            f"SDK-HMAC-SHA256\n{date}\n"
            f"{hashlib.sha256(canonical_request.encode('utf-8')).hexdigest()}"
        )
        signature = hmac.new(
            self._sk.encode("utf-8"), string_to_sign.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        authorization = (
            f"SDK-HMAC-SHA256 Access={self._ak}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        )
        qs = f"?{canonical_query}" if canonical_query else ""
        resp = requests.request(
            method,
            f"https://{host}{path}{qs}",
            data=body_str.encode("utf-8") if body_str else None,
            headers={
                "content-type": "application/json",
                "X-Sdk-Date": date,
                "Host": host,
                "Authorization": authorization,
            },
            timeout=_TIMEOUT,
        )
        try:
            payload: dict[str, Any] = resp.json()
            return payload
        except ValueError:
            # login-actions 等接口成功时返回 200 空体——非 JSON 不视为错误
            return {"_status": resp.status_code, "_text": resp.text[:200]}


@contextmanager
def _cursor(conn: Any) -> Iterator[Any]:
    """cursor 上下文（原 db.py 的 helper；das 轨 cursor 自带 close）。"""
    cur = conn.cursor()
    try:
        yield cur
    finally:
        cur.close()


class DasBackend:
    """DAS 后端（das-only 唯一后端）：read_connection/run_write/free_count 接口。"""

    def __init__(self, settings: Any) -> None:
        self._settings = settings
        self._lock = threading.RLock()
        self._project_cache: dict[tuple[str, str], str] = {}

    # -- 池接口（das 模式无池：free_count 恒 0） --------------------------------
    def free_count(self) -> int:
        return 0

    @contextmanager
    def read_connection(self, creds: DbCredentials, *, settings: Any) -> Iterator[DasConnection]:
        yield DasConnection(self, creds, settings)

    def run_write(self, creds: DbCredentials, *, settings: Any, sql: str) -> int:
        cur = DasCursor(self, creds, settings)
        cur.execute(sql)
        return cur.affected_rows

    # -- DAS 执行 ---------------------------------------------------------------
    def _http(self, creds: DbCredentials) -> _DasHttp:
        host = creds.das_host or f"das.{creds.das_region}.myhuaweicloud.com"
        return _DasHttp(host=host, ak=creds.das_ak, sk=creds.das_sk)

    def _project(self, creds: DbCredentials) -> str:
        if creds.das_project_id:
            return creds.das_project_id
        cache_key = (creds.das_ak, creds.das_region)
        with self._lock:
            cached = self._project_cache.get(cache_key)
        if cached:
            return cached
        resp = self._http(creds).get(_IAM_HOST, "/v3/projects", [("name", creds.das_region)])
        projects = resp.get("projects") or []
        pid = (projects[0] or {}).get("id") if projects else ""
        if not pid:
            raise _die(
                "GAUSSDB_DATA_MCP_DAS_PROJECT_UNRESOLVED",
                f"Cannot resolve project_id for region '{creds.das_region}': "
                f"{json.dumps(resp, ensure_ascii=False)[:200]}",
                hint="Check IAM projects:list permission for the AK/SK or set 'project_id' "
                     "explicitly in credentials.json.",
            )
        with self._lock:
            self._project_cache[cache_key] = pid
        return pid

    def register_db_user(self, creds: DbCredentials, instance_id: str) -> str:
        """DAS RegisterDbUser（datastore_type=gaussdbv5，survey/07 §8）；返回 db_user_id。"""
        body = {"db_username": creds.user, "db_user_password": creds.password,
                "datastore_type": _REGISTER_DATASTORE}
        if creds.dbname:
            body["database_name"] = creds.dbname  # 测试环境实测：注册时可指定默认库
        resp = self._http(creds).post(
            _REGISTER_PATH.format(project=self._project(creds), iid=instance_id), body)
        uid = resp.get("db_user_id")
        if not uid:
            raise _die(
                "GAUSSDB_DATA_MCP_DAS_REGISTER_FAILED",
                f"DAS register rejected: {json.dumps(resp, ensure_ascii=False)[:300]}",
                hint="Check instance_id/user/password and that DAS RegisterDbUser is available "
                     "for this instance.",
            )
        return str(uid)

    def _find_db_user(self, creds: DbCredentials, instance_id: str) -> str | None:
        """ListDbUsers 查重（用户 2026-11-09 安全决策）：按 username 匹配已有连接 id。"""
        resp = self._http(creds).get(
            self._http(creds)._host,
            _LIST_DB_USERS_PATH.format(project=self._project(creds), iid=instance_id),
            [("offset", "0"), ("limit", "100")],
        )
        for u in resp.get("db_users") or []:
            if u.get("db_username") == creds.user:
                matched: str | None = u.get("db_user_id")
                return matched
        return None

    def _ensure_connection(self, creds: DbCredentials, settings: Any) -> DbCredentials:
        """connection_id 缺失（survey/07 §8 流程）：ListDbUsers 查重 → 有则用；
        无则 RegisterDbUser 创建（gaussdbv5 + database_name）→ 原子写回 credentials。"""
        if not (creds.instance_id and creds.user and creds.password):
            raise _die(
                "GAUSSDB_DATA_MCP_DAS_NO_CONNECTION",
                "das_connection_id is missing; auto-register needs "
                "instance_id/user/password in the instance entry.",
                hint="Set 'das_connection_id' or provide instance_id/user/password so the "
                     "connection can be auto-registered.",
            )
        existing = self._find_db_user(creds, creds.instance_id)
        # 查重命中直接使用（不重复注册：一个数据库用户仅能注册一个连接）
        new_id = existing or self.register_db_user(creds, creds.instance_id)
        if settings.credentials_file:
            from .credentials import save_das_connection
            save_das_connection(settings.credentials_file, creds.instance_id,
                                new_id, creds.dbname or None)
        return replace(creds, das_connection_id=new_id)

    def _execute_once(
        self, http: _DasHttp, project: str, conn: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        resp = http.post(_EXECUTE_PATH.format(project=project, conn=conn), body)
        exec_id = resp.get("executeId")
        if not resp.get("success") or not exec_id:
            raise _die(
                "GAUSSDB_DATA_MCP_DAS_EXECUTE_FAILED",
                f"DAS execute rejected: {json.dumps(resp, ensure_ascii=False)[:300]}",
                hint="Check the DAS connection id and instance status.",
            )
        return http.post(
            _RESULT_PATH.format(project=project, conn=conn), {"execute_id": exec_id}
        )

    @staticmethod
    def _needs_relogin(result: dict[str, Any]) -> bool:
        err = _result_error(result)
        if err and _is_auth_error(err):
            return False
        return _is_blank_shell(result) or _is_session_error(err)

    def execute(self, creds: DbCredentials, settings: Any, sql: str) -> dict[str, Any]:
        """两步异步：执行受理 → 立即取结果。返回原始驼峰响应 dict。

        硬约束（研发 2026-11-06 确认）：受理与取结果两个接口之间**不得有任何
        时间间隔**——结果有时效，本方法内部禁止插入 sleep/节流/其他逻辑。
        """
        if not creds.dbname:
            raise _die(
                "GAUSSDB_DATA_MCP_DAS_NO_DATABASE",
                "DAS execution requires database_name.",
                hint="Set 'dbname' in the credentials instance entry.",
            )
        # 流程第一步：用户可不填 project_id，用 AK/SK + region 从 IAM 换取并缓存；
        # 后续所有 DAS 接口路径都必须带 project。
        project = self._project(creds)
        conn = creds.das_connection_id
        if not conn:
            creds = self._ensure_connection(creds, settings)  # 查重→注册→写回（survey/07 §8）
            conn = creds.das_connection_id
        http = self._http(creds)
        activated = creds.das_activated
        # 会话生命周期（2026-11-20 实测）：login 激活一次后会话持续有效（小时级）。
        # 首连保护：未激活过的连接直接 execute 会在服务端挂死并堵死该连接队列
        # （CONNECTION_ALREADY_LOGOUT 家族）——首联必须带密码 login，不可跳过。
        if not activated:
            self._relogin(creds, http, conn, project, with_password=True)
        body = {
            "database_name": creds.dbname,
            # schema 按语句类型动态选择（2026-11-09 实测）：
            #   - CREATE/DROP DATABASE 须 dbe_alert（配合 panelKey 走非事务路径；
            #     public 下被 DAS 包事务吞错伪装成功）
            #   - 业务 DDL/DML 须 public（dbe_alert 是系统 schema，建表报
            #     "System catalog modifications are currently disallowed"）
            "schema_name": (
                "dbe_alert" if _CROSS_DB_DDL_RE.match(sql) else creds.das_schema
            ),
            "sql_script": sql,
            "curpage": 1,
            "perpage": settings.max_rows,
            "ignore_limit": False,
        }
        # panelKey：CREATE/DROP DATABASE 必须携带有效面板 id（survey/07 实测）
        if _CROSS_DB_DDL_RE.match(sql):
            body["panelKey"] = _PANEL_KEY
        result = self._execute_once(http, project, conn, body)
        if self._needs_relogin(result):
            result = self._heal_session(
                creds, http, project, conn, body, result, activated, settings
            )
        self._check_sql_error(result)
        if _is_blank_shell(result):
            raise _die(
                "GAUSSDB_DATA_MCP_DAS_EMPTY_RESULT",
                "DAS returned an empty result shell with no error message.",
                hint="The session may be inactive; verify credentials and retry after re-login.",
            )
        if not activated and settings.credentials_file:
            from .credentials import save_das_connection
            save_das_connection(settings.credentials_file, creds.instance_id,
                                creds.das_connection_id, creds.dbname or None, activated=True)
        return result

    def _heal_session(
        self,
        creds: DbCredentials,
        http: _DasHttp,
        project: str,
        conn: str,
        body: dict[str, Any],
        result: dict[str, Any],
        activated: bool,
        settings: Any,
    ) -> dict[str, Any]:
        """会话失效自愈：曾激活先免密续期；失败/长期未激活必须带密码重新激活。"""
        attempts: list[bool] = []
        if activated:
            attempts.append(False)  # 免密续期（仅 DAS 侧仍有保存态时可用）
        if creds.password:
            attempts.append(True)   # 带密码重新激活（首联 / 长期未激活后）
        if not attempts:
            raise _die(
                "GAUSSDB_DATA_MCP_DAS_NO_PASSWORD",
                "DAS session is stale and no password is configured to re-activate it.",
                hint="Add 'password' to the credentials entry or re-login from the DAS console.",
            )
        last = result
        for with_password in attempts:
            try:
                self._relogin(creds, http, conn, project, with_password=with_password)
            except McpToolError:
                if with_password:
                    self._mark_inactive(creds, settings)
                    raise
                continue  # 免密续期被拒 → 回退带密码重新激活
            time.sleep(3)  # L14：错误后立即重试会撞服务端挂起态，退避后再试
            last = self._execute_once(http, project, conn, body)
            if not self._needs_relogin(last):
                return last
        # 所有激活尝试均无效：清掉 activated，避免后续继续错误跳过首联密码登录
        self._mark_inactive(creds, settings)
        return last

    @staticmethod
    def _mark_inactive(creds: DbCredentials, settings: Any) -> None:
        if settings.credentials_file:
            from .credentials import save_das_connection
            save_das_connection(settings.credentials_file, creds.instance_id,
                                creds.das_connection_id, creds.dbname or None, activated=False)

    @staticmethod
    def _check_sql_error(result: dict[str, Any]) -> None:
        """DAS 把 SQL 错误吞进 errorMessage 且状态层仍为成功态——errorMessage 非空即失败。
        密码错误类与 DAS.3048 会话失效类分别归一为独立错误码，避免误导性透传。"""
        err = _result_error(result)
        if not err:
            return
        if _is_auth_error(err):
            raise _auth_error(err)
        if _is_session_error(err):
            raise _die(
                "GAUSSDB_DATA_MCP_DAS_SESSION_EXPIRED",
                f"DAS session could not be re-activated: {err[:200]}",
                hint="This indicates an inactive/expired DAS session, not a real 1-hour "
                     "query timeout. Verify the credentials password, remove/reset "
                     "'activated', and retry.",
            )
        raise _die(
            "GAUSSDB_DATA_MCP_SQL_ERROR",
            f"DAS SQL error: {err}",
            hint="Fix the SQL statement according to the database error message.",
        )

    def _relogin(
        self, creds: DbCredentials, http: _DasHttp, conn: str, project: str, *,
        with_password: bool,
    ) -> None:
        """登录/激活入口（研发 2026-11-25 规格）：
        - with_password=True：带真实密码并保存（is_save_password=true），用于首联与
          长期未激活/保存态失效后的重新激活；
        - with_password=False：免密重登（password=null，后端取之前保存的密码），
          仅用于已激活且有效保存态的续期。"""
        body = {"retry_login": {
            "databaseName": creds.dbname, "isChangePassword": False,
            "isSavePassword": True,
            "password": creds.password if with_password else None,
            "username": creds.user,
        }}
        with self._lock:
            resp = http.post(_LOGIN_PATH.format(project=project, conn=conn), body)
        self._check_login_response(resp)

    @staticmethod
    def _check_login_response(resp: dict[str, Any]) -> None:
        """login-actions 成功返回 200 空体；失败响应必须当场暴露而不是等后续 execute。"""
        status = resp.get("_status")
        err = str(resp.get("errorMessage") or resp.get("error_msg") or "")
        if isinstance(status, int) and not 200 <= status < 300:
            err = err or f"HTTP {status}: {str(resp.get('_text') or '')[:200]}"
        if not err:
            return
        if _is_auth_error(err):
            raise _auth_error(err)
        raise _die(
            "GAUSSDB_DATA_MCP_DAS_LOGIN_FAILED",
            f"DAS login failed: {err[:200]}",
            hint="Check network connectivity, AK/SK, region and the DAS connection id.",
        )


class DasConnection:
    """连接句柄（conn.cursor() 契约）；das 模式无会话状态，cursor 即完整执行。"""

    def __init__(self, backend: DasBackend, creds: DbCredentials, settings: Any) -> None:
        self._backend = backend
        self._creds = creds
        self._settings = settings

    def cursor(self) -> DasCursor:
        return DasCursor(self._backend, self._creds, self._settings)

    def __enter__(self) -> DasConnection:
        return self

    def __exit__(self, *a: Any) -> None:
        return None


class DasDriver:
    """das 轨元信息（driver_name/placeholder 契约）。"""

    def driver_name(self) -> str:
        return "das"

    def placeholder(self) -> str:
        return "%s"


class DasCursor:
    """符合既有 cursor 契约（description / fetchmany / fetchone / fetchall）。

    每次 execute 都是一次完整 DAS 两步调用（无服务端会话状态）。
    """

    def __init__(self, backend: DasBackend, creds: DbCredentials, settings: Any) -> None:
        self._backend = backend
        self._creds = creds
        self._settings = settings
        self._columns: list[str] = []
        self._rows: list[tuple[Any, ...]] = []
        self.affected_rows = 0
        self.description: list[tuple[Any, ...]] | None = None

    def execute(self, sql: str, params: Any = None) -> None:
        if params:
            # 仅 metadata 工具会带参数（schema/table 已过 _IDENTIFIER 白名单）；
            # 内联时仍做转义，双保险。DAS 命名参数化待契约验证后启用。
            for p in params:
                if isinstance(p, (int, float)):
                    literal = str(p)
                else:
                    literal = "'" + str(p).replace("'", "''") + "'"
                sql = sql.replace("%s", literal, 1)
        result = self._backend.execute(self._creds, self._settings, sql)
        meta = result.get("metadata") or []
        self._columns = [m.get("label") or m.get("name") or "" for m in meta]
        raw_rows = result.get("columnValues") or []
        self._rows = [
            tuple(row.get(f"COLUMN_{i + 1}") for i in range(len(meta))) for row in raw_rows
        ]
        self.affected_rows = int(result.get("rows") or 0)
        self.description = [(c, None, None, None, None, None, None) for c in self._columns]

    def fetchmany(self, size: int) -> list[tuple[Any, ...]]:
        out, self._rows = self._rows[:size], self._rows[size:]
        return out

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._rows.pop(0) if self._rows else None

    def fetchall(self) -> list[tuple[Any, ...]]:
        out, self._rows = self._rows, []
        return out

    def close(self) -> None:
        self._rows = []
        self.description = None

    def __enter__(self) -> DasCursor:
        return self

    def __exit__(self, *a: Any) -> None:
        return None


_backend: DasBackend | None = None
_backend_lock = threading.Lock()


def get_das_backend(settings: Any) -> DasBackend:
    global _backend
    with _backend_lock:
        if _backend is None:
            _backend = DasBackend(settings)
        return _backend
