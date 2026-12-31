"""工具层单测：SQL 三通道/explain、metadata、connection 工具与错误映射。"""

import asyncio
import json

from mcp_server_gaussdb_data.config import DataMcpSettings
from mcp_server_gaussdb_data.credentials import DbCredentials
from mcp_server_gaussdb_data.tools import connection as conn_tools
from mcp_server_gaussdb_data.tools import metadata as meta_tools
from mcp_server_gaussdb_data.tools import sql as sql_tools


def _creds(**kw):
    base = dict(
        dbname="mydb", user="u", password="p", das_connection_id="c1",
        das_ak="ak", das_sk="sk", das_project_id="proj",
        das_region="cn-north-4", das_schema="public",
        instance_id="inst-1", fingerprint="fp123",
    )
    base.update(kw)
    return DbCredentials(**base)


class _Cursor:
    def __init__(self, rows=None, description="col", execute_error=None):
        if description is None:
            self.description = None
        else:
            cols = [description] if isinstance(description, str) else list(description)
            self.description = [(c, None, None, None, None, None, None) for c in cols]
        self._rows = list(rows or [])
        self._execute_error = execute_error
        self.executed = []
        self.affected_rows = 0

    def execute(self, sql, params=None):
        self.executed.append((sql, params))
        if self._execute_error:
            raise self._execute_error

    def fetchmany(self, size):
        out, self._rows = self._rows[:size], self._rows[size:]
        return out

    def fetchone(self):
        return self._rows.pop(0) if self._rows else None

    def fetchall(self):
        out, self._rows = self._rows, []
        return out

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None


class _Conn:
    def __init__(self, cursor):
        self._cursor = cursor

    def cursor(self):
        return self._cursor

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None


class _Backend:
    def __init__(self, cursor=None, write_result=1, read_error=None, register_id="conn-new"):
        self.cursor = cursor or _Cursor()
        self.write_result = write_result
        self.read_error = read_error
        self.register_id = register_id
        self.write_calls = []
        self.register_calls = []

    def free_count(self):
        return 0

    def read_connection(self, creds, *, settings):
        if self.read_error:
            raise self.read_error
        return _Conn(self.cursor)

    def run_write(self, creds, *, settings, sql):
        self.write_calls.append(sql)
        return self.write_result

    def register_db_user(self, creds, instance_id):
        self.register_calls.append((creds.user, creds.password, instance_id))
        return self.register_id


def _wire(monkeypatch, backend=None, settings=None, creds=None):
    backend = backend or _Backend()
    settings = settings or DataMcpSettings()
    creds = creds or _creds()
    monkeypatch.setattr(
        DbCredentials, "load",
        classmethod(lambda cls, _s, _i=None: creds),
    )
    for mod in (sql_tools, meta_tools, conn_tools):
        if hasattr(mod, "_settings"):
            monkeypatch.setattr(mod, "_settings", lambda: settings)
        if hasattr(mod, "_pool"):
            monkeypatch.setattr(mod, "_pool", lambda _s: backend)
    return backend, settings, creds


def test_execute_sql_read_formats_and_truncates(monkeypatch):
    cursor = _Cursor(rows=[["abcdef"], [None], ["x"]], description="v")
    _wire(monkeypatch, _Backend(cursor), DataMcpSettings(max_rows=2, max_cell_chars=3))
    res = asyncio.run(sql_tools.gaussdb_execute_sql("SELECT 1"))
    assert res == {
        "columns": ["v"], "row_count": 2,
        "rows": [["abc…"], [None]], "truncated": True,
    }
    assert cursor.executed[0][0] == "SELECT 1"


def test_execute_sql_read_without_description_returns_empty(monkeypatch):
    cursor = _Cursor(description=None)
    _wire(monkeypatch, _Backend(cursor))
    assert asyncio.run(sql_tools.gaussdb_execute_sql("SELECT 1")) == {
        "columns": [], "row_count": 0, "rows": [], "truncated": False,
    }


def test_risk_mismatch_and_ddl_disabled(monkeypatch):
    _wire(monkeypatch)
    res = asyncio.run(sql_tools.gaussdb_execute_sql("INSERT INTO t VALUES (1)"))
    assert res["error"]["code"] == "GAUSSDB_DATA_MCP_RISK_MISMATCH"
    assert "READ channel" in res["error"]["message"]

    res = asyncio.run(sql_tools.gaussdb_execute_sql_dangerous("CREATE TABLE t (id int)"))
    assert res["error"]["code"] == "GAUSSDB_DATA_MCP_DDL_DISABLED"


def test_explain_only_accepts_select_class(monkeypatch):
    _wire(monkeypatch)
    res = asyncio.run(sql_tools.gaussdb_explain_sql("INSERT INTO t VALUES (1)"))
    assert res["error"]["code"] == "GAUSSDB_DATA_MCP_RISK_MISMATCH"
    assert "only accepts SELECT-class" in res["error"]["message"]
    res = asyncio.run(sql_tools.gaussdb_explain_sql(
        "WITH x AS (INSERT INTO t VALUES (1)) SELECT * FROM x"
    ))
    assert res["error"]["code"] == "GAUSSDB_DATA_MCP_RISK_MISMATCH"


def test_explain_happy_path(monkeypatch):
    cursor = _Cursor(rows=[["Seq Scan on t"]], description="QUERY PLAN")
    _wire(monkeypatch, _Backend(cursor))
    res = asyncio.run(sql_tools.gaussdb_explain_sql("SELECT * FROM t"))
    assert res["rows"] == [["Seq Scan on t"]]
    assert cursor.executed[0][0] == "EXPLAIN SELECT * FROM t"


def test_execute_sql_write_returns_rows_affected(monkeypatch):
    backend, _, _ = _wire(monkeypatch, _Backend(write_result=5))
    res = asyncio.run(sql_tools.gaussdb_execute_sql_write("DELETE FROM t"))
    assert res == {"statement_kind": "DELETE", "rows_affected": 5}
    assert backend.write_calls == ["DELETE FROM t"]


def test_dangerous_ddl_verified_create_drop_and_unmatched(monkeypatch):
    settings = DataMcpSettings(enable_ddl=True)

    cursor = _Cursor(rows=[("1",)])
    _wire(monkeypatch, _Backend(cursor, write_result=1), settings)
    res = asyncio.run(sql_tools.gaussdb_execute_sql_dangerous("CREATE DATABASE mydb"))
    assert res == {"statement_kind": "CREATE", "rows_affected": 1, "verified": True}
    assert cursor.executed[0][1] == ("mydb",)

    _wire(monkeypatch, _Backend(_Cursor(rows=[]), write_result=1), settings)
    res = asyncio.run(sql_tools.gaussdb_execute_sql_dangerous("DROP DATABASE mydb"))
    assert res["verified"] is True  # DROP 验证 = pg_database 已不存在

    _wire(monkeypatch, _Backend(_Cursor(rows=[]), write_result=1), settings)
    res = asyncio.run(sql_tools.gaussdb_execute_sql_dangerous("CREATE TABLE t (id int)"))
    assert res["verified"] is None


def test_dangerous_ddl_verify_error_is_reported_as_none(monkeypatch):
    settings = DataMcpSettings(enable_ddl=True)
    backend = _Backend(write_result=1)
    backend.read_error = RuntimeError("verify failed")
    _wire(monkeypatch, backend, settings)
    res = asyncio.run(sql_tools.gaussdb_execute_sql_dangerous("CREATE DATABASE mydb"))
    assert res["verified"] is None


def test_exec_failed_truncates_long_message(monkeypatch):
    cursor = _Cursor(execute_error=RuntimeError("x" * 400))
    _wire(monkeypatch, _Backend(cursor))
    res = asyncio.run(sql_tools.gaussdb_execute_sql("SELECT 1"))
    assert res["error"]["code"] == "GAUSSDB_DATA_MCP_EXEC_FAILED"
    assert len(res["error"]["message"]) <= 300
    assert res["error"]["message"].endswith("…")
    assert "network connectivity" in res["error"]["hint"]

    res = asyncio.run(sql_tools.gaussdb_explain_sql("SELECT 1"))
    assert res["error"]["code"] == "GAUSSDB_DATA_MCP_EXEC_FAILED"


def test_pool_lazy_init(monkeypatch):
    monkeypatch.setattr(sql_tools, "_POOL", None)
    sentinel = object()
    calls = []
    monkeypatch.setattr(sql_tools, "get_das_backend",
                        lambda settings: calls.append(settings) or sentinel)
    settings = DataMcpSettings()
    assert sql_tools._pool(settings) is sentinel
    assert sql_tools._pool(settings) is sentinel
    assert len(calls) == 1


def test_metadata_tools_queries_and_identifier_validation(monkeypatch):
    cursor = _Cursor(rows=[["public"]], description=["schema_name"])
    _wire(monkeypatch, _Backend(cursor))
    res = asyncio.run(meta_tools.gaussdb_list_schemas())
    assert res["columns"] == ["schema_name"]
    assert "information_schema.schemata" in cursor.executed[-1][0]

    res = asyncio.run(meta_tools.gaussdb_list_tables("public"))
    assert "information_schema.tables" in cursor.executed[-1][0]
    assert cursor.executed[-1][1] == ("public",)

    res = asyncio.run(meta_tools.gaussdb_describe_table("public", "t1"))
    assert "information_schema.columns" in cursor.executed[-1][0]
    assert cursor.executed[-1][1] == ("public", "t1")

    res = asyncio.run(meta_tools.gaussdb_list_tables("bad;drop"))
    assert res["error"]["code"] == "GAUSSDB_DATA_MCP_INVALID_IDENTIFIER"
    assert "must match" in res["error"]["message"]
    res = asyncio.run(meta_tools.gaussdb_describe_table("public", "bad name"))
    assert res["error"]["code"] == "GAUSSDB_DATA_MCP_INVALID_IDENTIFIER"


def test_metadata_query_maps_driver_error(monkeypatch):
    cursor = _Cursor(execute_error=ValueError("boom"))
    _wire(monkeypatch, _Backend(cursor))
    res = asyncio.run(meta_tools.gaussdb_list_schemas())
    assert res["error"]["code"] == "GAUSSDB_DATA_MCP_EXEC_FAILED"


def test_connection_probe_success_and_failure(monkeypatch):
    cursor = _Cursor(rows=[("1",)])
    backend = _Backend(cursor)
    _wire(monkeypatch, backend)
    res = asyncio.run(conn_tools.gaussdb_is_database_connected())
    assert res == {"connected": True, "driver": "das", "pool_free": 0}
    assert cursor.executed[0][0] == "SELECT 1"

    _wire(monkeypatch, _Backend(_Cursor(execute_error=RuntimeError("down"))))
    res = asyncio.run(conn_tools.gaussdb_is_database_connected())
    assert res["connected"] is False and res["error"] == "RuntimeError"


def test_connection_info(monkeypatch):
    _wire(monkeypatch, _Backend())
    res = asyncio.run(conn_tools.gaussdb_get_connection_info())
    assert res["driver"] == "das"
    assert res["das_host"] == "das.cn-north-4.myhuaweicloud.com"
    assert res["instance_id"] == "inst-1" and res["credential_fingerprint"] == "fp123"


def test_register_das_connection_persists(monkeypatch, tmp_path):
    log = tmp_path / "cred.json"
    backend = _Backend()
    _wire(monkeypatch, backend, DataMcpSettings(credentials_file=str(log)))
    res = asyncio.run(conn_tools.gaussdb_register_das_connection(
        "inst-1", "newuser", "newpw", "newdb"
    ))
    assert res == {
        "instance_id": "inst-1",
        "das_connection_id": "conn-new",
        "database_name": "newdb",
        "persisted": True,
    }
    assert backend.register_calls == [("newuser", "newpw", "inst-1")]
    data = json.loads(log.read_text(encoding="utf-8"))
    assert data["instances"]["inst-1"]["das_connection_id"] == "conn-new"

    _wire(monkeypatch, backend, DataMcpSettings())
    res = asyncio.run(conn_tools.gaussdb_register_das_connection(
        "inst-1", "newuser", "newpw"
    ))
    assert res["persisted"] is False
    assert res["database_name"] == "mydb"


def test_list_user_databases_guidance_branches(monkeypatch):
    cursor = _Cursor(rows=[("postgres", "A"), ("mydb", "A")])
    _wire(monkeypatch, _Backend(cursor), creds=_creds(dbname="postgres"))
    res = asyncio.run(conn_tools.gaussdb_list_user_databases())
    assert res["status"] == "guidance_needed"
    assert res["user_databases"] == ["mydb"]
    assert "Pick a user database" in res["guidance"]

    cursor = _Cursor(rows=[("postgres", "A")])
    _wire(monkeypatch, _Backend(cursor), creds=_creds(dbname="postgres"))
    res = asyncio.run(conn_tools.gaussdb_list_user_databases())
    assert "No user database found" in res["guidance"]
