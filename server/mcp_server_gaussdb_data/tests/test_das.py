"""das.py 单测：mock _DasHttp 验证两步执行、驼峰解析、列名还原、5018 自愈与池接口兼容。"""

import pytest

from mcp_server_gaussdb_data import das as das_mod
from mcp_server_gaussdb_data.config import DataMcpSettings
from mcp_server_gaussdb_data.credentials import DbCredentials


def _settings():
    return DataMcpSettings(max_rows=200)


def _creds(**kw):
    base = dict(
        dbname="postgres", user="root", password="pw",
        das_connection_id="conn-1", das_ak="ak", das_sk="sk",
        das_project_id="proj", das_region="cn-north-4", das_schema="public",
    )
    base.update(kw)
    return DbCredentials(**base)


class _FakeHttp:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []

    def post(self, path, body):
        if "login-actions" in path:
            return {}  # 前置登录被 mock 吸收（不消费队列、不计 calls）
        self.calls.append((path, body))
        r = self._responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


_RAW_RESULT = {
    "rows": 2,
    "metadata": [{"label": "datname", "name": "COLUMN_1"}, {"label": "datdba", "name": "COLUMN_2"}],
    "columnValues": [
        {"COLUMN_1": "postgres", "COLUMN_2": "10"},
        {"COLUMN_1": "test", "COLUMN_2": "16750"},
    ],
    "executeStatus": "finished", "timeDelay": 40, "sql": "SELECT 1",
}


def _backend(http):
    b = das_mod.DasBackend(_settings())
    b._http = lambda creds: http
    return b


def test_execute_two_steps_and_parsing():
    http = _FakeHttp([
        {"success": True, "executeId": "e1"},          # 受理
        dict(_RAW_RESULT),                              # 取结果
    ])
    b = _backend(http)
    cur = das_mod.DasCursor(b, _creds(), _settings())
    cur.execute("SELECT 1")
    assert http.calls[0][0].endswith("async-execute-sql-without-key")
    body = http.calls[0][1]
    assert body["database_name"] == "postgres" and body["schema_name"] == "public"
    assert body["ignore_limit"] is False
    assert http.calls[1][1] == {"execute_id": "e1"}
    assert [d[0] for d in cur.description] == ["datname", "datdba"]   # label 还原
    assert cur.fetchall() == [("postgres", "10"), ("test", "16750")]


def test_execute_5018_rejected_no_heal():
    # 5018 只出现在取结果阶段（实测）；受理阶段 5018 直接失败不自愈
    http = _FakeHttp([{"errorCodeStr": "DAS.5018", "error_msg": "timed out"}])
    b = _backend(http)
    with pytest.raises(Exception, match="DAS execute rejected"):
        b.execute(_creds(), _settings(), "SELECT 1")


def test_result_5018_self_heal():
    http = _FakeHttp([
        {"success": True, "executeId": "e3"},
        {"errorCodeStr": "DAS.5018"},                             # 取结果时失效
        {"success": True, "executeId": "e4"},                      # 重新受理
        dict(_RAW_RESULT),                                         # 重新取结果
    ])
    b = _backend(http)
    cur = das_mod.DasCursor(b, _creds(), _settings())
    cur.execute("SELECT 1")
    assert len(cur.fetchall()) == 2


def test_run_write_returns_affected_rows():
    http = _FakeHttp([{"success": True, "executeId": "e5"},
                      {**_RAW_RESULT, "rows": 3}])
    b = _backend(http)
    assert b.run_write(_creds(), settings=_settings(), sql="INSERT 1") == 3


def test_missing_connection_id_fails_fast():
    b = _backend(_FakeHttp([]))
    with pytest.raises(Exception, match="das_connection_id"):
        b.execute(_creds(das_connection_id=""), _settings(), "SELECT 1")


def test_das_driver_meta():
    d = das_mod.DasDriver()
    assert d.driver_name() == "das" and d.placeholder() == "%s"


def test_credentials_das_branch_validates(monkeypatch):
    # v2：connection_id 缺失合法（自动注册）；ak/sk/region 必填
    monkeypatch.setenv("GAUSSDB_DATA_MCP_DRIVER", "das")
    monkeypatch.delenv("GAUSSDB_DATA_MCP_CREDENTIALS_FILE", raising=False)
    s = DataMcpSettings.from_env()
    try:
        DbCredentials.load(s)
        raise AssertionError("should raise")
    except Exception as e:
        assert "ak" in str(e)


def test_region_chinese_alias():
    assert DbCredentials._load_das.__doc__ is not None  # 冒烟：方法存在
    from mcp_server_gaussdb_data.credentials import normalize_region
    assert normalize_region("北京四") == "cn-north-4"
    assert normalize_region("cn-north-4") == "cn-north-4"
    assert normalize_region("") == ""


def test_blank_shell_self_heal():
    # 新连接未激活：200 空响应（无报错）——retry_login 后重试成功
    http = _FakeHttp([
        {"success": True, "executeId": "e6"},
        {"rows": 0, "metadata": None, "columnValues": None, "executeStatus": None},  # 空壳
        {"success": True, "executeId": "e7"},
        dict(_RAW_RESULT),
    ])
    b = _backend(http)
    cur = das_mod.DasCursor(b, _creds(), _settings())
    cur.execute("SELECT 1")
    # login 被 mock 吸收，重试受理在 calls[2]
    assert http.calls[2][0].endswith("async-execute-sql-without-key")
    assert len(cur.fetchall()) == 2


def test_v2_multi_instance(tmp_path, monkeypatch):
    import json as _json
    cred = tmp_path / 'cred.json'
    cred.write_text(_json.dumps({
        'ak': 'AKX', 'sk': 'SKX', 'region': '北京四', 'default_instance': 'inst-a',
        'instances': {
            'inst-a': {'das_connection_id': 'conn-a', 'dbname': 'test',
                       'user': 'u', 'password': 'p'},
            'inst-b': {'user': 'root', 'password': 'pw', 'dbname': 'postgres'},
        }}), encoding='utf-8')
    monkeypatch.setenv('GAUSSDB_DATA_MCP_DRIVER', 'das')
    monkeypatch.setenv('GAUSSDB_DATA_MCP_CREDENTIALS_FILE', str(cred))
    s = DataMcpSettings.from_env()
    a = DbCredentials.load(s)
    assert (
        a.das_connection_id, a.das_region, a.dbname, a.instance_id
    ) == ('conn-a', 'cn-north-4', 'test', 'inst-a')
    b = DbCredentials.load(s, instance='inst-b')
    assert b.das_connection_id == '' and b.instance_id == 'inst-b' and b.user == 'root'
    try:
        DbCredentials.load(s, instance='nope')
        raise AssertionError('should raise')
    except Exception as e:
        assert 'nope' in str(e)


def test_save_das_connection_roundtrip(tmp_path):
    import json as _json

    from mcp_server_gaussdb_data.credentials import save_das_connection
    p = tmp_path / 'cred.json'
    p.write_text('{"ak": "A", "instances": {}}', encoding='utf-8')
    save_das_connection(str(p), 'inst-1', 'conn-9', 'mydb')
    data = _json.loads(p.read_text(encoding='utf-8'))
    assert data['instances']['inst-1'] == {'das_connection_id': 'conn-9', 'dbname': 'mydb'}
    # 0600 chmod 在 Windows 上不可校验（POSIX-only），内容正确性已覆盖


def test_create_database_uses_dbe_alert_schema():
    http = _FakeHttp([{'success': True, 'executeId': 'e8'}, dict(_RAW_RESULT)])
    b = _backend(http)
    das_mod.DasCursor(b, _creds(), _settings()).execute('CREATE DATABASE x_db')
    assert http.calls[0][1]['schema_name'] == 'dbe_alert'


def test_normal_sql_uses_public_schema():
    http = _FakeHttp([{'success': True, 'executeId': 'e9'}, dict(_RAW_RESULT)])
    b = _backend(http)
    das_mod.DasCursor(b, _creds(), _settings()).execute('SELECT 1 FROM t')
    assert http.calls[0][1]['schema_name'] == 'public'


def test_swallowed_sql_error_fails_fast():
    # DAS 把 SQL 错误吞进 errorMessage 且状态层全成功——必须 fail-fast
    http = _FakeHttp([{'success': True, 'executeId': 'ea'},
                      {'errorCodeStr': '200',
                       'errorMessage': 'ERROR: CREATE DATABASE cannot be executed '
                                       'in a transaction block.',
                       'rows': 0, 'executeStatus': 'finished'}])
    b = _backend(http)
    with pytest.raises(Exception, match='transaction block'):
        das_mod.DasCursor(b, _creds(), _settings()).execute('CREATE DATABASE x')


def test_panel_key_only_for_cross_db_ddl():
    # panelKey 仅在 postgres 库 + DDL 时附加（pg 库全部 DDL 挂死实测；数据一致性约束）
    http_db = _FakeHttp([{'success': True, 'executeId': 'eb2'}, dict(_RAW_RESULT)])
    das_mod.DasCursor(_backend(http_db), _creds(), _settings()).execute('CREATE DATABASE x')
    assert http_db.calls[0][1]['panelKey'] == 'c1eac952-4d96-4f50-8873-86015231'
    http_drop = _FakeHttp([{'success': True, 'executeId': 'ee'}, dict(_RAW_RESULT)])
    das_mod.DasCursor(_backend(http_drop), _creds(), _settings()).execute('DROP DATABASE x')
    assert http_drop.calls[0][1]['panelKey'] == 'c1eac952-4d96-4f50-8873-86015231'
    http_tbl = _FakeHttp([{'success': True, 'executeId': 'ef'}, dict(_RAW_RESULT)])
    das_mod.DasCursor(_backend(http_tbl), _creds(), _settings()).execute('CREATE TABLE x (id int)')
    assert 'panelKey' not in http_tbl.calls[0][1]
    http2 = _FakeHttp([{'success': True, 'executeId': 'ec'}, dict(_RAW_RESULT)])
    das_mod.DasCursor(_backend(http2), _creds(), _settings()).execute('SELECT 1')
    assert 'panelKey' not in http2.calls[0][1]


def test_gaussdb_list_user_databases_status_ready(monkeypatch, tmp_path):
    # dbname 已是用户库 → status=ready，无 guidance（直接使用）
    import asyncio
    import json
    cred = tmp_path / 'cred.json'
    cred.write_text(json.dumps({'ak': 'A', 'sk': 'S', 'region': 'cn-north-4',
        'default_instance': 'i1',
        'instances': {'i1': {'das_connection_id': 'c1', 'dbname': 'test',
                             'password': 'p'}}}), encoding='utf-8')
    monkeypatch.setenv('GAUSSDB_DATA_MCP_DRIVER', 'das')
    monkeypatch.setenv('GAUSSDB_DATA_MCP_CREDENTIALS_FILE', str(cred))
    from mcp_server_gaussdb_data.tools import connection as conn_tools
    # 模拟查询结果
    class _Cur:
        def execute(self, q, p=None): pass
        def fetchall(self): return [('postgres', 'A'), ('test', 'A')]
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def close(self): pass
    class _Conn:
        def cursor(self): return _Cur()
        def __enter__(self): return self
        def __exit__(self, *a): pass
    monkeypatch.setattr(conn_tools, '_pool', lambda s: type('B', (), {
        'read_connection': staticmethod(lambda c, settings: _Conn())})())
    r = asyncio.run(conn_tools.gaussdb_list_user_databases())
    assert r['status'] == 'ready' and r['user_databases'] == ['test'] and 'guidance' not in r


def test_ensure_connection_dedup_then_register(tmp_path, monkeypatch):
    # 无 connection_id：ListDbUsers 查重命中 → 直接用，不注册
    import json as _json
    cred = tmp_path / 'cred.json'
    cred.write_text(_json.dumps({'ak': 'A', 'sk': 'S', 'region': 'cn-north-4',
        'default_instance': 'i1',
        'instances': {'i1': {'dbname': 'test', 'user': 'root',
                             'password': 'p'}}}), encoding='utf-8')
    monkeypatch.setenv('GAUSSDB_DATA_MCP_DRIVER', 'das')
    monkeypatch.setenv('GAUSSDB_DATA_MCP_CREDENTIALS_FILE', str(cred))
    s = DataMcpSettings.from_env()
    b = _backend(_FakeHttp([
        {'success': True, 'executeId': 'e1'},
        dict(_RAW_RESULT),
    ]))
    b._find_db_user = lambda c, iid: 'found-1'
    r = b.execute(DbCredentials(dbname='test', user='root', password='p',
                                das_ak='A', das_sk='S', das_region='cn-north-4',
                                das_project_id='proj', instance_id='i1'), s, 'SELECT 1')
    assert r.get('rows') == 2
    # 查重命中后 connection_id 应写回 credentials 文件
    with open(str(cred), encoding='utf-8') as f:
        data = _json.load(f)
    assert data['instances']['i1']['das_connection_id'] == 'found-1'


class _LoginHttp:
    """记录 login 密码并可按序返回非 login 响应（用于会话自愈测试）。"""

    def __init__(self, responses, login_responses=None):
        self._responses = list(responses)
        self._login_responses = list(login_responses or [])
        self.logins = []
        self.calls = []

    def post(self, path, body):
        if "login-actions" in path:
            self.logins.append(body["retry_login"]["password"])
            return self._login_responses.pop(0) if self._login_responses else {}
        self.calls.append((path, body))
        r = self._responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


_DAS_3048 = {
    "errorCodeStr": "DAS.3048",
    "errorMessage": "sql execute time exceeds 1 hour, connection will be closed",
    "rows": 0, "executeStatus": "finished",
}


def test_project_id_resolved_first_without_deadlock():
    import threading

    class _OrderHttp:
        def __init__(self):
            self.events = []
            self._posts = [{"success": True, "executeId": "p1"}, dict(_RAW_RESULT)]

        def get(self, host, path, query):
            self.events.append(("iam", host, path, query))
            return {"projects": [{"id": "proj-auto"}]}

        def post(self, path, body):
            if "login-actions" in path:
                self.events.append(("login", body["retry_login"]["password"]))
                return {}
            self.events.append(("post", path, body))
            return self._posts.pop(0)

    http = _OrderHttp()
    b = _backend(http)
    creds = _creds(das_project_id="", das_activated=False)
    out = {}
    t = threading.Thread(target=lambda: out.setdefault(
        "r", b.execute(creds, _settings(), "SELECT 1")), daemon=True)
    t.start()
    t.join(2)
    assert not t.is_alive(), "project_id 解析/首联发生死锁"
    assert out["r"]["rows"] == 2
    assert http.events[0] == ("iam", "iam.myhuaweicloud.com", "/v3/projects",
                              [("name", "cn-north-4")])
    assert http.events[1] == ("login", "pw")  # 首联必须带密码
    assert all("proj-auto" in path for kind, path, _ in
               [e for e in http.events if e[0] == "post"])


def test_activated_expired_falls_back_to_password_login(monkeypatch):
    monkeypatch.setattr(das_mod.time, "sleep", lambda _s: None)
    http = _LoginHttp([
        {"success": True, "executeId": "x1"}, dict(_DAS_3048),   # 免密重登后仍失效
        {"success": True, "executeId": "x2"}, dict(_DAS_3048),
        {"success": True, "executeId": "x3"}, dict(_RAW_RESULT),  # 密码重激活成功
    ])
    b = _backend(http)
    res = b.execute(_creds(das_activated=True), _settings(), "SELECT 1")
    assert res["rows"] == 2
    assert http.logins == [None, "pw"]


def test_still_blank_after_heal_raises_empty_result(monkeypatch):
    monkeypatch.setattr(das_mod.time, "sleep", lambda _s: None)
    blank = {"rows": 0, "metadata": None, "columnValues": None, "executeStatus": None}
    http = _LoginHttp([
        {"success": True, "executeId": "b1"}, blank,
        {"success": True, "executeId": "b2"}, blank,
    ])
    b = _backend(http)
    with pytest.raises(Exception, match="empty result shell"):
        b.execute(_creds(), _settings(), "SELECT 1")


def test_3048_after_heal_raises_session_expired(monkeypatch):
    monkeypatch.setattr(das_mod.time, "sleep", lambda _s: None)
    http = _LoginHttp([
        {"success": True, "executeId": "s1"}, dict(_DAS_3048),
        {"success": True, "executeId": "s2"}, dict(_DAS_3048),
        {"success": True, "executeId": "s3"}, dict(_DAS_3048),
    ])
    b = _backend(http)
    with pytest.raises(Exception, match="could not be re-activated"):
        b.execute(_creds(das_activated=True), _settings(), "SELECT 1")
    assert http.logins == [None, "pw"]


def test_login_http_error_raises_before_execute():
    class _LoginFailHttp:
        def post(self, path, body):
            if "login-actions" in path:
                return {"_status": 401, "_text": "unauthorized"}
            raise AssertionError("failed login must not execute")

    b = _backend(_LoginFailHttp())
    with pytest.raises(Exception, match="DAS login failed"):
        b.execute(_creds(das_activated=False), _settings(), "SELECT 1")


def test_saved_login_rejected_immediately_falls_back_to_password(monkeypatch):
    monkeypatch.setattr(das_mod.time, "sleep", lambda _s: None)
    http = _LoginHttp(
        [{"success": True, "executeId": "y1"}, dict(_DAS_3048),
         {"success": True, "executeId": "y2"}, dict(_RAW_RESULT)],
        login_responses=[{"_status": 401, "_text": "saved login rejected"}],
    )
    b = _backend(http)
    res = b.execute(_creds(das_activated=True), _settings(), "SELECT 1")
    assert res["rows"] == 2
    assert http.logins == [None, "pw"]


def test_failed_heal_resets_activated_in_credentials_file(tmp_path, monkeypatch):
    import json as _json
    monkeypatch.setattr(das_mod.time, "sleep", lambda _s: None)
    cred = tmp_path / 'cred.json'
    cred.write_text(_json.dumps({
        'ak': 'A', 'sk': 'S', 'region': 'cn-north-4', 'default_instance': 'i1',
        'instances': {'i1': {'das_connection_id': 'c1', 'dbname': 'postgres',
                             'user': 'root', 'password': 'pw', 'activated': True}},
    }), encoding='utf-8')
    http = _LoginHttp([
        {"success": True, "executeId": "z1"}, dict(_DAS_3048),
        {"success": True, "executeId": "z2"}, dict(_DAS_3048),
        {"success": True, "executeId": "z3"}, dict(_DAS_3048),
    ])
    b = _backend(http)
    settings = DataMcpSettings(credentials_file=str(cred))
    with pytest.raises(Exception, match="could not be re-activated"):
        b.execute(_creds(das_activated=True, instance_id="i1"), settings, "SELECT 1")
    data = _json.loads(cred.read_text(encoding='utf-8'))
    assert data['instances']['i1']['activated'] is False
