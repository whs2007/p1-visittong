"""业务数据访问层（SQLite；DDL 兼容 MySQL，见 docs/04）。

MVP 采用"每请求新连接 + 短事务"，单机演示足够；生产替换 MySQL 只改 connect()。
"""
from __future__ import annotations

import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any, Iterator

from app.auth import hash_password
from app.utils import business_today, business_tz, new_id, now_iso

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  user_id     TEXT PRIMARY KEY,
  name        TEXT NOT NULL,
  role        TEXT NOT NULL,
  password_hash TEXT,
  region      TEXT,
  created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS customers (
  customer_id TEXT PRIMARY KEY,
  name        TEXT NOT NULL,
  alias       TEXT,
  brand       TEXT,
  owner_id    TEXT NOT NULL,
  created_at  TEXT NOT NULL,
  status      TEXT NOT NULL DEFAULT 'active',
  disabled_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_customers_owner ON customers(owner_id);

CREATE TABLE IF NOT EXISTS stores (
  store_id    TEXT PRIMARY KEY,
  customer_id TEXT NOT NULL,
  name        TEXT NOT NULL,
  address     TEXT,
  lng         REAL,
  lat         REAL,
  region      TEXT,
  status      TEXT NOT NULL DEFAULT 'active',
  disabled_at TEXT
);

CREATE TABLE IF NOT EXISTS visit_plans (
  plan_id      TEXT PRIMARY KEY,
  customer_id  TEXT NOT NULL,
  store_id     TEXT,
  owner_id     TEXT NOT NULL,
  planned_at   TEXT NOT NULL,
  duration_min INTEGER DEFAULT 60,
  topic        TEXT,
  status       TEXT NOT NULL,
  version      INTEGER DEFAULT 1,
  created_at   TEXT NOT NULL,
  updated_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_plans_owner_time ON visit_plans(owner_id, planned_at);

CREATE TABLE IF NOT EXISTS plan_change_log (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  plan_id    TEXT NOT NULL,
  field      TEXT NOT NULL,
  old_value  TEXT,
  new_value  TEXT,
  changed_by TEXT,
  changed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS checkins (
  checkin_id TEXT PRIMARY KEY,
  plan_id    TEXT NOT NULL,
  user_id    TEXT NOT NULL,
  lng        REAL,
  lat        REAL,
  distance_m INTEGER,
  status     TEXT NOT NULL,
  checked_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS visit_logs (
  log_id       TEXT PRIMARY KEY,
  plan_id      TEXT,
  customer_id  TEXT,
  summary      TEXT,
  feedback     TEXT,
  next_action  TEXT,
  follow_up_at TEXT,
  transcript   TEXT,
  created_by   TEXT,
  created_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS todos (
  todo_id  TEXT PRIMARY KEY,
  owner_id TEXT NOT NULL,
  title    TEXT NOT NULL,
  due_at   TEXT,
  status   TEXT NOT NULL,
  plan_id  TEXT
);
CREATE INDEX IF NOT EXISTS idx_todos_owner ON todos(owner_id, due_at);

CREATE TABLE IF NOT EXISTS outbox (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  channel    TEXT NOT NULL,
  target     TEXT,
  content    TEXT,
  -- 默认 pending 而不是 sent：写进 outbox 只代表"有一条待外发的通知"，
  -- 不代表已经送达。原来的默认值是 sent，等于系统自己替外部渠道签收。
  status     TEXT DEFAULT 'pending',
  attempts   INTEGER NOT NULL DEFAULT 0,
  delivered_at TEXT,
  last_error TEXT,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS session_entries (
  entry_id   TEXT PRIMARY KEY,
  session_id TEXT NOT NULL,
  parent_id  TEXT,
  role       TEXT NOT NULL,
  content    TEXT,
  tool_calls TEXT,
  card       TEXT,
  tool_call_id TEXT,
  name       TEXT,
  entry_type TEXT DEFAULT 'message',
  is_leaf    INTEGER DEFAULT 0,
  created_at TEXT NOT NULL,
  content_hash TEXT,
  causality_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_entries_session ON session_entries(session_id, created_at);

CREATE TABLE IF NOT EXISTS traces (
  trace_id    TEXT PRIMARY KEY,
  session_id  TEXT NOT NULL,
  user_id     TEXT,
  input       TEXT NOT NULL,
  skill       TEXT,
  status      TEXT NOT NULL,
  latency_ms  INTEGER DEFAULT 0,
  tool_calls  INTEGER DEFAULT 0,
  tokens_in   INTEGER DEFAULT 0,
  tokens_out  INTEGER DEFAULT 0,
  cost_usd    REAL DEFAULT 0,
  error       TEXT,
  created_at  TEXT NOT NULL,
  finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_traces_created ON traces(created_at);

CREATE TABLE IF NOT EXISTS trace_events (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  trace_id   TEXT NOT NULL,
  seq        INTEGER NOT NULL,
  type       TEXT NOT NULL,
  name       TEXT,
  status     TEXT DEFAULT 'ok',
  latency_ms INTEGER DEFAULT 0,
  payload    TEXT,
  ts         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_trace ON trace_events(trace_id, seq);

CREATE TABLE IF NOT EXISTS approvals (
  approval_id     TEXT PRIMARY KEY,
  trace_id        TEXT,
  session_id      TEXT,
  tool            TEXT NOT NULL,
  args            TEXT,
  risk            TEXT,
  reason          TEXT,
  status          TEXT NOT NULL,
  approver        TEXT,
  decision_reason TEXT,
  decision_nonce  TEXT,
  nonce_used_at   TEXT,
  created_at      TEXT NOT NULL,
  decided_at      TEXT,
  expires_at      TEXT
);
CREATE INDEX IF NOT EXISTS idx_approvals_status ON approvals(status);

CREATE TABLE IF NOT EXISTS state_transitions (
  transition_id TEXT PRIMARY KEY,
  entity_type   TEXT NOT NULL,
  entity_id     TEXT NOT NULL,
  from_state    TEXT NOT NULL,
  to_state      TEXT NOT NULL,
  event         TEXT NOT NULL,
  actor         TEXT,
  trace_id      TEXT,
  created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_transitions_entity ON state_transitions(entity_type, entity_id, created_at);

-- 长期记忆：Pi 没有内置的内存记忆（它的「记忆」是 AGENTS.md 分层文件 + 会话树），
-- 这里是本项目在其之上的扩展：可撤销、带来源、可审计的动态记忆。
CREATE TABLE IF NOT EXISTS memories (
  memory_id    TEXT PRIMARY KEY,
  scope        TEXT NOT NULL,               -- project | agent | user
  owner_id     TEXT,                        -- agent 名 / user_id；project 作用域为 NULL
  kind         TEXT NOT NULL DEFAULT 'fact',-- fact | preference | decision
  content      TEXT NOT NULL,
  tags         TEXT,
  confidence   REAL DEFAULT 0.7,
  status       TEXT NOT NULL DEFAULT 'active',  -- active | revoked
  source_session_id TEXT,                    -- 这条记忆从哪次对话来
  source_entry_id   TEXT,
  created_by   TEXT,
  created_at   TEXT NOT NULL,
  revoked_at   TEXT,
  revoked_by   TEXT
);
CREATE INDEX IF NOT EXISTS idx_memories_scope ON memories(scope, owner_id, status);

-- Durable Execution：任务运行、步骤检查点、工具执行去重（崩溃后可 resume）
CREATE TABLE IF NOT EXISTS task_runs (
  turn_id      TEXT PRIMARY KEY,
  session_id   TEXT NOT NULL,
  user_id      TEXT NOT NULL,
  trace_id     TEXT,
  status       TEXT NOT NULL,
  step         INTEGER DEFAULT 0,
  skill        TEXT,
  user_input   TEXT,
  stop_reason  TEXT,
  error        TEXT,
  resume_count INTEGER DEFAULT 0,
  created_at   TEXT NOT NULL,
  updated_at   TEXT NOT NULL,
  finished_at  TEXT
);
CREATE INDEX IF NOT EXISTS idx_task_runs_session ON task_runs(session_id, created_at);
CREATE INDEX IF NOT EXISTS idx_task_runs_status ON task_runs(status);

CREATE TABLE IF NOT EXISTS turn_checkpoints (
  checkpoint_id TEXT PRIMARY KEY,
  turn_id       TEXT NOT NULL,
  step          INTEGER NOT NULL,
  skill         TEXT,
  messages      TEXT,
  slots         TEXT,
  tool_calls    INTEGER DEFAULT 0,
  tokens_in     INTEGER DEFAULT 0,
  tokens_out    INTEGER DEFAULT 0,
  agent_name    TEXT,
  capability_fingerprint TEXT,
  capability_json TEXT,
  created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_checkpoints_turn ON turn_checkpoints(turn_id, step);

CREATE TABLE IF NOT EXISTS tool_executions (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  turn_id     TEXT NOT NULL,
  step        INTEGER NOT NULL,
  call_id     TEXT NOT NULL,
  name        TEXT NOT NULL,
  status      TEXT NOT NULL,
  output      TEXT,
  data        TEXT,
  created_at  TEXT NOT NULL,
  UNIQUE(turn_id, step, call_id)
);

-- 操作审计（工具/审批/手工接口），与 Trace 分离，可独立导出
CREATE TABLE IF NOT EXISTS audit_log (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  actor       TEXT,
  action      TEXT NOT NULL,
  target_type TEXT,
  target_id   TEXT,
  before      TEXT,
  after       TEXT,
  trace_id    TEXT,
  created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_log(created_at);

-- 请求级幂等（Idempotency-Key），防重复提交/重复执行
CREATE TABLE IF NOT EXISTS idempotency_keys (
  key        TEXT PRIMARY KEY,
  user_id    TEXT,
  session_id TEXT,
  trace_id   TEXT,
  created_at TEXT NOT NULL
);

-- 知识库（客户/门店/规则）：本地向量索引；生产替换 Milvus（接口见 adapters/knowledge.py）
CREATE TABLE IF NOT EXISTS knowledge_docs (
  doc_id     TEXT PRIMARY KEY,
  kind       TEXT NOT NULL,
  ref_id     TEXT,
  title      TEXT NOT NULL,
  text       TEXT NOT NULL,
  vector     TEXT,
  source_version INTEGER DEFAULT 0,
  deleted_at TEXT,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_knowledge_kind ON knowledge_docs(kind);

-- 数据管道模拟（Hive -> Kafka -> consumer 的事件箱）
CREATE TABLE IF NOT EXISTS ingest_events (
  event_id    TEXT PRIMARY KEY,
  topic       TEXT NOT NULL,
  payload     TEXT,
  status      TEXT NOT NULL DEFAULT 'pending',
  created_at  TEXT NOT NULL,
  processed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_ingest_status ON ingest_events(status, created_at);

-- 工具输出引用化：超长输出落这里，上下文只留 ref + 首尾。
-- 存的是**脱敏后**全文（PII 最小化留存），sha256 用于校验「回查到的就是注入的那段」。
CREATE TABLE IF NOT EXISTS tool_outputs (
  ref         TEXT PRIMARY KEY,
  trace_id    TEXT,
  session_id  TEXT,
  user_id     TEXT,
  tool        TEXT,
  content     TEXT NOT NULL,
  sha256      TEXT NOT NULL,
  chars       INTEGER DEFAULT 0,
  created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tool_outputs_trace ON tool_outputs(trace_id);

-- 死信队列：consumer 重试耗尽的事件进这里，可人工/接口重放。
-- 不静默丢：丢了就永远不知道「哪条客户档案没同步上」。
CREATE TABLE IF NOT EXISTS knowledge_dlq (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id     TEXT,
  doc_id       TEXT,
  op           TEXT,
  reason       TEXT,
  attempts     INTEGER DEFAULT 0,
  payload      TEXT,
  status       TEXT NOT NULL DEFAULT 'dead',   -- dead | replayed | discarded
  created_at   TEXT NOT NULL,
  replayed_at  TEXT
);
CREATE INDEX IF NOT EXISTS idx_dlq_status ON knowledge_dlq(status, created_at);
"""

PLAN_FIELDS = ("planned_at", "store_id", "topic", "duration_min")


class _CompatRow(dict):
    """pymysql 的 DictCursor 行：既支持 ``row["col"]``，也支持 ``row[0]``。

    Store 层是老代码，混用了两种取值方式（``fetchone()[0]`` 取标量、``row["col"]``
    取字段）。MySQL 下统一包一层，避免为了「换库」把几百行 SQL 取值全改一遍。
    """

    def __init__(self, data: dict[str, Any]) -> None:
        super().__init__(data)
        self._order = list(data.keys())

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, int):
            return super().__getitem__(self._order[key])
        return super().__getitem__(key)


class _CursorProxy:
    def __init__(self, cursor: Any) -> None:
        self._cursor = cursor

    def fetchone(self) -> _CompatRow | None:
        row = self._cursor.fetchone()
        return _CompatRow(row) if row is not None else None

    def fetchall(self) -> list[_CompatRow]:
        return [_CompatRow(row) for row in self._cursor.fetchall()]

    def __iter__(self):
        return iter(self.fetchall())

    @property
    def rowcount(self) -> int:
        return int(self._cursor.rowcount)

    @property
    def lastrowid(self) -> int | None:
        return getattr(self._cursor, "lastrowid", None)


class _MysqlConnection:
    """把 pymysql 连接包装成 sqlite3.Connection 的常用子集（execute/executemany）。"""

    def __init__(self, conn: Any, db: "Database") -> None:
        self._conn = conn
        self._db = db

    def execute(self, sql: str, params: tuple = ()) -> _CursorProxy:
        cursor = self._conn.cursor()
        cursor.execute(self._db._sql(sql), params)
        return _CursorProxy(cursor)

    def executemany(self, sql: str, seq: Any) -> _CursorProxy:
        cursor = self._conn.cursor()
        cursor.executemany(self._db._sql(sql), list(seq))
        return _CursorProxy(cursor)

    def executescript(self, script: str) -> None:
        for statement in [s.strip() for s in script.split(";") if s.strip()]:
            self.execute(statement)

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        self._conn.close()

    def cursor(self):
        return self._conn.cursor()


def today_str() -> str:
    return business_today().isoformat()


def today_at(hour: int, minute: int = 0) -> str:
    # 同 router.parse_time：业务时间挂业务时区，不跟部署机本地时区走
    return datetime.combine(business_today(), time(hour, minute), tzinfo=business_tz()).isoformat(timespec="seconds")


class Database:
    """业务库访问层：默认 SQLite；`backend="mysql"` 时切到 MySQL（需 pymysql）。

    两种方言共用同一套 SQL（`?` 占位符、INSERT OR IGNORE、ON CONFLICT），
    由 `_sql()` 自动翻译。MySQL 路径需真实实例验证，本地默认仍用 SQLite。
    """

    def __init__(
        self,
        path: str,
        demo_password: str = "123456",
        *,
        backend: str = "sqlite",
        dsn: str = "",
    ) -> None:
        self.dialect = backend if backend in ("sqlite", "mysql") else "sqlite"
        self.dsn = dsn
        self.path = str(Path(path)) if self.dialect == "sqlite" else ""
        self.demo_password = demo_password

    # ------------------------------------------------------------------ #
    # SQL 方言翻译
    # ------------------------------------------------------------------ #
    @staticmethod
    def translate_sql(sql: str) -> str:
        """SQLite 方言 -> MySQL：占位符 / INSERT OR IGNORE / ON CONFLICT。"""
        if "?" not in sql:
            translated = sql
        else:
            translated = sql.replace("?", "%s")
        translated = translated.replace("INSERT OR IGNORE", "INSERT IGNORE")
        # INSERT OR REPLACE 在 MySQL 的等价物是 REPLACE INTO（先删后插）。
        # 少了这一条，v0.10 新增的 sop_progress / visit_effectiveness 在 MySQL
        # 上直接语法错误——SQLite 全绿、MySQL 一跑就炸，属于方言漂移。
        translated = translated.replace("INSERT OR REPLACE", "REPLACE INTO")
        # SQLite 的 BEGIN IMMEDIATE（拿写锁）在 MySQL 无对应语义：pymysql 连接本身
        # autocommit=False，已处于事务中，这里降成 START TRANSACTION 保语义可用。
        translated = translated.replace("BEGIN IMMEDIATE", "START TRANSACTION")
        # rowid 是 SQLite 的隐式插入序号，MySQL 没有。去掉后按 created_at 排序：
        # 同一秒内的多条顺序不再严格等于插入顺序（now_iso 精度到秒），
        # 对 trace / 会话回放属于可接受的取舍，已在文档里标注。
        translated = translated.replace(", rowid DESC", "").replace(", rowid", "")
        if "ON CONFLICT(" in translated:
            head, _, tail = translated.partition("ON CONFLICT(")
            _, _, updates = tail.partition("DO UPDATE SET ")
            if updates:
                pairs = []
                for item in updates.split(","):
                    name, _, value = item.partition("=")
                    value = value.strip()
                    # 只有引用 excluded.<col> 的值才需要包 VALUES()；
                    # `deleted_at=NULL` 这类字面量保持原样，否则会拼出 `NULL)` 这种语法错。
                    if "excluded." in value:
                        value = value.replace("excluded.", "VALUES(")
                        if value.endswith("))"):
                            value = value[:-2] + ")"  # 已经是函数调用，不再补右括号
                        elif not value.endswith(")"):
                            value += ")"
                    pairs.append(f"{name.strip()}={value}")
                translated = head + "ON DUPLICATE KEY UPDATE " + ", ".join(pairs)
        return translated

    # MySQL 保留字做列名时必须加反引号（before / after / key 在审计与幂等表里用到）
    _RESERVED = re.compile(r"(?<![\w`])(before|after|key)(?![\w`])")

    @classmethod
    def _quote_reserved(cls, sql: str) -> str:
        return cls._RESERVED.sub(r"`\1`", sql)

    def _sql(self, sql: str) -> str:
        if self.dialect != "mysql":
            return sql
        return self._quote_reserved(self.translate_sql(sql))

    # ------------------------------------------------------------------ #
    # 基础
    # ------------------------------------------------------------------ #
    def init(self) -> None:
        if self.dialect == "mysql":
            try:
                import pymysql  # type: ignore
            except ImportError as exc:
                raise RuntimeError("mysql 后端需要安装 pymysql：pip install pymysql") from exc

            conn = self._conn()
            try:
                with conn.cursor() as cursor:
                    for statement in [s.strip() for s in SCHEMA.split(";") if s.strip()]:
                        try:
                            cursor.execute(self._mysql_schema(statement))
                        except pymysql.err.OperationalError as exc:
                            # 1050 表已存在 / 1061 索引已存在：DDL 是幂等的，重复跑不算错
                            if exc.args and exc.args[0] in (1050, 1061):
                                continue
                            raise
                conn.commit()
            finally:
                conn.close()
            return
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)
            # 轻量迁移：v0.5 之前建的库没有能力快照列。MySQL 分支只做方言
            # 翻译、无真实实例，旧库迁移仅覆盖 SQLite（见 docs/08 红线）。
            cols = {row[1] for row in conn.execute("PRAGMA table_info(turn_checkpoints)").fetchall()}
            for column, ddl in (
                ("agent_name", "TEXT"),
                ("capability_fingerprint", "TEXT"),
                ("capability_json", "TEXT"),
            ):
                if column not in cols:
                    conn.execute(f"ALTER TABLE turn_checkpoints ADD COLUMN {column} {ddl}")

    # MySQL 不接受 TEXT 做主键 / 无前缀长度的索引列，这里按列名把「短字段」收窄成 VARCHAR。
    # 只收窄 id、时间戳、枚举类字段；正文（content/summary/payload）仍是 TEXT，不截断。
    _MYSQL_NARROW = (
        # 任何 TEXT 主键都必须收窄（MySQL 不允许 TEXT 建主键，jti / idem_key 这类不带动词后缀）
        (re.compile(r"\b(\w+)\s+TEXT\s+PRIMARY KEY"), r"\1 VARCHAR(128) PRIMARY KEY"),
        (re.compile(r"\b(\w+_id|key|ref)\s+TEXT\b"), r"\1 VARCHAR(128)"),
        (re.compile(
            r"\b(created_at|updated_at|finished_at|decided_at|replayed_at|revoked_at|"
            r"checked_at|processed_at|due_at|planned_at|follow_up_at|expires_at)\s+TEXT\b"
        ), r"\1 VARCHAR(32)"),
        (re.compile(
            r"\b(status|kind|scope|op|role|state|from_state|to_state|channel|action|"
            r"step|target_type|entity_type|entry_type|stop_reason|agent_name|skill|field|client_ip)\s+TEXT\b"
        ), r"\1 VARCHAR(64)"),
    )

    @classmethod
    def _mysql_schema(cls, statement: str) -> str:
        sql = (
            statement.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "INT AUTO_INCREMENT PRIMARY KEY")
            .replace("AUTOINCREMENT", "AUTO_INCREMENT")
        )
        for pattern, repl in cls._MYSQL_NARROW:
            sql = pattern.sub(repl, sql)
        # MySQL 的 CREATE INDEX 不支持 IF NOT EXISTS，重复索引由 init() 捕获 1061 跳过
        sql = sql.replace("CREATE INDEX IF NOT EXISTS", "CREATE INDEX")
        return cls._quote_reserved(sql)

    def _conn(self):
        if self.dialect == "mysql":
            try:
                import pymysql  # type: ignore
                from pymysql.cursors import DictCursor
            except ImportError as exc:  # pragma: no cover - 由部署环境决定
                raise RuntimeError("mysql 后端需要安装 pymysql：pip install pymysql") from exc
            from urllib.parse import urlparse

            parsed = urlparse(self.dsn)
            return pymysql.connect(
                host=parsed.hostname or "127.0.0.1",
                port=parsed.port or 3306,
                user=parsed.username or "root",
                password=parsed.password or "",
                database=(parsed.path or "/storymaker").lstrip("/"),
                charset="utf8mb4",
                cursorclass=DictCursor,
                autocommit=False,
            )
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def raw_conn(self) -> Any:
        """返回一个 sqlite 风格的连接（调用方自己 commit/close）。

        给「自己管事务边界」的 store 用（IdempotencyStore / GovernanceStore /
        TraceStore 是 try-commit-finally-close 写法，不能用自动提交的 with 块）。
        """
        raw = self._conn()
        return _MysqlConnection(raw, self) if self.dialect == "mysql" else raw

    @contextmanager
    def conn(self) -> Iterator[Any]:
        """统一连接上下文：退出时显式 commit。

        pymysql 的连接没有「with 块结束自动提交」的语义，不显式提交会出现
        「写进去了但连接一关就回滚」这种最难查的 bug。
        """
        raw = self._conn()
        wrapped: Any = _MysqlConnection(raw, self) if self.dialect == "mysql" else raw
        try:
            yield wrapped
            raw.commit()
        finally:
            raw.close()

    @staticmethod
    def _row(row: Any) -> dict[str, Any] | None:
        if row is None:
            return None
        if isinstance(row, dict):
            return dict(row)
        return {k: row[k] for k in row.keys()}

    def _rows(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        if self.dialect == "mysql":
            conn = self._conn()
            try:
                with conn.cursor() as cursor:
                    cursor.execute(self._sql(sql), params)
                    rows = cursor.fetchall()
                return [dict(row) for row in rows]
            finally:
                conn.close()
        with self._conn() as conn:
            return [{k: r[k] for k in r.keys()} for r in conn.execute(sql, params).fetchall()]

    def _fetchone(self, sql: str, params: tuple = ()) -> dict[str, Any] | None:
        """单行查询：两种方言共用，避免调用方直接摸 `_conn().execute`。"""
        rows = self._rows(sql, params)
        return rows[0] if rows else None

    def _exec(self, sql: str, params: tuple = ()) -> int:
        if self.dialect == "mysql":
            conn = self._conn()
            try:
                with conn.cursor() as cursor:
                    cursor.execute(self._sql(sql), params)
                    count = cursor.rowcount
                conn.commit()
                return int(count)
            finally:
                conn.close()
        with self._conn() as conn:
            return conn.execute(sql, params).rowcount

    # ------------------------------------------------------------------ #
    # 种子数据
    # ------------------------------------------------------------------ #
    def seed_demo(self) -> None:
        """种子数据：走 _exec/_fetchone，SQLite 与 MySQL 同一套代码路径。"""
        if int((self._fetchone("SELECT COUNT(*) AS n FROM users") or {}).get("n") or 0) > 0:
            return
        created = now_iso()
        for row in [
            ("sales-001", "张伟", "sales", "北京", created),
            ("manager-001", "李敏", "manager", "北京", created),
        ]:
            self._exec(
                "INSERT INTO users (user_id,name,role,region,created_at) VALUES (?,?,?,?,?)", row
            )
        for uid in ("sales-001", "manager-001"):
            self._exec(
                "UPDATE users SET password_hash=? WHERE user_id=?",
                (hash_password(self.demo_password), uid),
            )
        for row in [
            ("c_byte", "字节跳动", "字节", "互联网", "sales-001", created),
            ("c_ali", "阿里巴巴", "阿里", "互联网", "sales-001", created),
            ("c_yunqi_a", "云启科技", "云启", "SaaS", "sales-001", created),
            ("c_yunqi_b", "云启科技", "云启", "硬件", "sales-001", created),
        ]:
            self._exec(
                "INSERT INTO customers (customer_id,name,alias,brand,owner_id,created_at)"
                " VALUES (?,?,?,?,?,?)", row,
            )
        for row in [
            ("st_byte_zgc", "c_byte", "中关村店", "北京市海淀区中关村大街 1 号", 116.316, 39.983, "北京"),
            ("st_byte_wj", "c_byte", "望京店", "北京市朝阳区望京 SOHO", 116.481, 39.996, "北京"),
            ("st_ali_xixi", "c_ali", "西溪园区", "杭州市余杭区文一西路 969 号", 120.026, 30.279, "杭州"),
            ("st_yunqi_a", "c_yunqi_a", "上地店", "北京市海淀区上地信息路 2 号", 116.306, 40.041, "北京"),
            ("st_yunqi_b", "c_yunqi_b", "酒仙桥店", "北京市朝阳区酒仙桥路 10 号", 116.494, 39.973, "北京"),
        ]:
            self._exec(
                "INSERT INTO stores (store_id,customer_id,name,address,lng,lat,region)"
                " VALUES (?,?,?,?,?,?,?)", row,
            )
        plans = [
            ("p_demo_1", "c_byte", "st_byte_zgc", "sales-001", today_at(10, 0), 60, "产品方案沟通", "planned"),
            ("p_demo_2", "c_ali", "st_ali_xixi", "sales-001", today_at(14, 0), 60, "季度复盘", "planned"),
            ("p_demo_3", "c_yunqi_a", "st_yunqi_a", "sales-001", today_at(16, 30), 45, "续约谈判", "planned"),
        ]
        for row in plans:
            self._exec(
                "INSERT INTO visit_plans (plan_id,customer_id,store_id,owner_id,planned_at,"
                "duration_min,topic,status,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (*row, created, created),
            )
        for row in [
            ("todo_1", "sales-001", "准备字节跳动的产品方案", today_at(10, 0), "open", "p_demo_1"),
            ("todo_2", "sales-001", "整理阿里季度复盘数据", today_at(14, 0), "open", "p_demo_2"),
            ("todo_3", "sales-001", "云启科技续约合同确认", today_at(16, 30), "open", "p_demo_3"),
            ("todo_4", "sales-001", "回访上周未成交客户", today_at(18, 0), "open", None),
        ]:
            self._exec(
                "INSERT INTO todos (todo_id,owner_id,title,due_at,status,plan_id) VALUES (?,?,?,?,?,?)",
                row,
            )

    # ------------------------------------------------------------------ #
    # 用户 / 客户 / 门店
    # ------------------------------------------------------------------ #
    def ensure_auth_columns(self) -> None:
        """轻量迁移：给旧库补 password_hash 并回填 demo 账号密码（仅 SQLite）。"""
        if self.dialect != "sqlite":
            return
        with self._conn() as conn:
            cols = {row[1] for row in conn.execute("PRAGMA table_info(users)").fetchall()}
            if "password_hash" not in cols:
                conn.execute("ALTER TABLE users ADD COLUMN password_hash TEXT")
            for uid in ("sales-001", "manager-001"):
                row = conn.execute(
                    "SELECT password_hash FROM users WHERE user_id=?", (uid,)
                ).fetchone()
                if row is not None and not row[0]:
                    conn.execute(
                        "UPDATE users SET password_hash=? WHERE user_id=?",
                        (hash_password(self.demo_password), uid),
                    )

    def update_password(self, user_id: str, password_hash_value: str) -> None:
        self._exec(
            "UPDATE users SET password_hash=? WHERE user_id=?",
            (password_hash_value, user_id),
        )

    def get_user(self, user_id: str) -> dict[str, Any] | None:
        return self._fetchone("SELECT * FROM users WHERE user_id=?", (user_id,))

    def list_users(self, role: str | None = None) -> list[dict[str, Any]]:
        """用户列表（只回 id/name/role/region，绝不带 password_hash/token_epoch）。

        归属转移要选"转给谁"，必须有个可枚举的目标列表；但用户表的敏感列
        不能因为"顺手"就跟着返回——接口层的字段白名单必须比表结构窄。
        """
        sql = "SELECT user_id, name, role, region FROM users WHERE 1=1"
        params: list[Any] = []
        if role:
            sql += " AND role=?"
            params.append(role)
        sql += " ORDER BY role, name"
        return self._rows(sql, tuple(params))

    def search_customers(self, name: str) -> list[dict[str, Any]]:
        keyword = f"%{name.strip()}%"
        return self._rows(
            "SELECT * FROM customers WHERE name LIKE ? OR alias LIKE ? OR brand LIKE ?",
            (keyword, keyword, keyword),
        )

    def get_customer(self, customer_id: str) -> dict[str, Any] | None:
        return self._fetchone("SELECT * FROM customers WHERE customer_id=?", (customer_id,))

    def list_stores(
        self, customer_id: str, *, include_disabled: bool = False
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM stores WHERE customer_id=?"
        params: list[Any] = [customer_id]
        if not include_disabled:
            sql += " AND COALESCE(status,'active')='active'"
        sql += " ORDER BY name"
        return self._rows(sql, tuple(params))

    def get_store(self, store_id: str) -> dict[str, Any] | None:
        return self._fetchone("SELECT * FROM stores WHERE store_id=?", (store_id,))

    def default_store(self, customer_id: str) -> dict[str, Any] | None:
        rows = self.list_stores(customer_id)
        return rows[0] if rows else None

    # ------------------------------------------------------------------ #
    # 主数据维护（客户 / 门店）
    # 原先只有种子数据：销售建计划时只能从既有客户里挑，新客户无法录入，
    # 门店也没有归属校验（可以挂到别人的客户下）。这里补最小可用的读写。
    # ------------------------------------------------------------------ #
    def list_customers(
        self,
        owner_id: str | None = None,
        *,
        include_disabled: bool = False,
        keyword: str | None = None,
        limit: int = 500,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """客户列表，带门店数与有效门店数。owner_id=None 表示主管视角（全量）。

        默认过滤停用客户：销售建计划时不该从"已终止合作"的客户里挑。
        但 include_disabled=True 必须保留——历史报表要能看到停用客户的数据。

        要分页：主管视角是"全公司所有客户"，每个客户还带两个子查询计数，
        不分页就是一处实打实的全表扫 + 前端渲染几千行。
        """
        sql = (
            "SELECT c.*,"
            " (SELECT COUNT(*) FROM stores s WHERE s.customer_id=c.customer_id)"
            " AS store_count,"
            " (SELECT COUNT(*) FROM stores s WHERE s.customer_id=c.customer_id"
            "   AND COALESCE(s.status,'active')='active') AS active_store_count"
            " FROM customers c WHERE 1=1"
        )
        params: list[Any] = []
        if owner_id:
            sql += " AND c.owner_id=?"
            params.append(owner_id)
        if not include_disabled:
            sql += " AND COALESCE(c.status,'active')='active'"
        if keyword:
            # 搜索框是分页的配套：客户上千时，翻页不如直接搜。
            # 这里用 LIKE 而不是全文索引——单租户几千行，索引带来的复杂度不划算。
            like = f"%{keyword.strip()}%"
            sql += " AND (c.name LIKE ? OR c.alias LIKE ? OR c.brand LIKE ?)"
            params.extend([like, like, like])
        sql += " ORDER BY c.created_at DESC LIMIT ? OFFSET ?"
        params.extend([max(1, min(int(limit), 1000)), max(0, int(offset))])
        return self._rows(sql, tuple(params))

    def find_customer_by_name(self, name: str, owner_id: str) -> dict[str, Any] | None:
        """同负责人下按名称去重：客户名重复会让后续"按名称唯一匹配"直接失效。"""
        return self._fetchone(
            "SELECT * FROM customers WHERE name=? AND owner_id=?", (name.strip(), owner_id)
        )

    def create_customer(
        self, *, name: str, owner_id: str, alias: str = "", brand: str = ""
    ) -> dict[str, Any]:
        customer_id = new_id("c")
        self._exec(
            "INSERT INTO customers (customer_id,name,alias,brand,owner_id,created_at)"
            " VALUES (?,?,?,?,?,?)",
            (customer_id, name.strip(), alias.strip(), brand.strip(), owner_id, now_iso()),
        )
        return self.get_customer(customer_id)  # type: ignore[return-value]

    def find_store_by_name(self, customer_id: str, name: str) -> dict[str, Any] | None:
        return self._fetchone(
            "SELECT * FROM stores WHERE customer_id=? AND name=?", (customer_id, name.strip())
        )

    def create_store(
        self,
        *,
        customer_id: str,
        name: str,
        address: str = "",
        lng: float | None = None,
        lat: float | None = None,
        region: str = "",
    ) -> dict[str, Any]:
        store_id = new_id("st")
        self._exec(
            "INSERT INTO stores (store_id,customer_id,name,address,lng,lat,region)"
            " VALUES (?,?,?,?,?,?,?)",
            (store_id, customer_id, name.strip(), address.strip(), lng, lat, region.strip()),
        )
        return self.get_store(store_id)  # type: ignore[return-value]

    # --- 主数据编辑与停用 ------------------------------------------------ #
    # 白名单而不是"任意字段可改"：customer_id / owner_id 是归属锚点，
    # 允许改等于允许"把别人的客户转给自己"，这类变更必须走独立流程。
    _CUSTOMER_EDITABLE = ("name", "alias", "brand")
    _STORE_EDITABLE = ("name", "address", "lng", "lat", "region")

    def update_customer(self, customer_id: str, changes: dict[str, Any]) -> dict[str, Any] | None:
        sets, params = [], []
        for field in self._CUSTOMER_EDITABLE:
            if field in changes and changes[field] is not None:
                sets.append(f"{field}=?")
                params.append(str(changes[field]).strip())
        if not sets:
            return self.get_customer(customer_id)
        params.append(customer_id)
        self._exec(f"UPDATE customers SET {', '.join(sets)} WHERE customer_id=?", tuple(params))
        return self.get_customer(customer_id)

    def set_customer_status(self, customer_id: str, status: str) -> dict[str, Any] | None:
        if status not in ("active", "disabled"):
            raise ValueError(f"unknown customer status: {status}")
        self._exec(
            "UPDATE customers SET status=?, disabled_at=? WHERE customer_id=?",
            (status, None if status == "active" else now_iso(), customer_id),
        )
        return self.get_customer(customer_id)

    def update_store(self, store_id: str, changes: dict[str, Any]) -> dict[str, Any] | None:
        sets, params = [], []
        for field in self._STORE_EDITABLE:
            if field not in changes:
                continue
            if field in ("lng", "lat"):
                # 允许显式 null：清空坐标是"这家店还没定位"，与"没改"不是一回事
                sets.append(f"{field}=?")
                params.append(changes[field])
            elif changes[field] is not None:
                sets.append(f"{field}=?")
                params.append(str(changes[field]).strip())
        if not sets:
            return self.get_store(store_id)
        params.append(store_id)
        self._exec(f"UPDATE stores SET {', '.join(sets)} WHERE store_id=?", tuple(params))
        return self.get_store(store_id)

    def set_store_status(self, store_id: str, status: str) -> dict[str, Any] | None:
        if status not in ("active", "disabled"):
            raise ValueError(f"unknown store status: {status}")
        self._exec(
            "UPDATE stores SET status=?, disabled_at=? WHERE store_id=?",
            (status, None if status == "active" else now_iso(), store_id),
        )
        return self.get_store(store_id)

    # --- 归属转移（v0.14） ---------------------------------------------- #
    # 转移只动「归属锚点」和「未完成计划」：
    # - 已完成/已取消的计划记录的是"当时谁跑的"，改了会让历史业绩对不上账；
    # - 未完成计划如果不跟着走，客户换了人之后这些计划仍在原销售名下，
    #   新销售看不到、原销售也不用跑，直接变成孤儿单。
    # 所以口径是"未完成随客户走，历史不动"，预检接口会把这个影响面显式列出来。
    def customer_transfer_impact(self, customer_id: str) -> dict[str, Any]:
        """转移前的影响面：转移会带走什么、留下什么。"""
        store_row = self._fetchone(
            "SELECT COUNT(*) AS total,"
            " SUM(CASE WHEN COALESCE(status,'active')='active' THEN 1 ELSE 0 END) AS active"
            " FROM stores WHERE customer_id=?",
            (customer_id,),
        ) or {}
        plan_row = self._fetchone(
            "SELECT COUNT(*) AS total,"
            " SUM(CASE WHEN status IN ('planned','checked_in') THEN 1 ELSE 0 END) AS open,"
            " SUM(CASE WHEN status='done' THEN 1 ELSE 0 END) AS done,"
            " SUM(CASE WHEN status='cancelled' THEN 1 ELSE 0 END) AS cancelled"
            " FROM visit_plans WHERE customer_id=?",
            (customer_id,),
        ) or {}
        todo_row = self._fetchone(
            "SELECT COUNT(*) AS open FROM todos t"
            " JOIN visit_plans p ON p.plan_id=t.plan_id"
            " WHERE p.customer_id=? AND t.status='open'",
            (customer_id,),
        ) or {}
        minutes_row = self._fetchone(
            "SELECT COUNT(*) AS confirmed FROM audio_minutes m"
            " JOIN visit_plans p ON p.plan_id=m.plan_id"
            " WHERE p.customer_id=? AND m.status='confirmed'",
            (customer_id,),
        ) or {}
        return {
            "stores": {
                "total": int(store_row.get("total") or 0),
                "active": int(store_row.get("active") or 0),
            },
            "plans": {
                "total": int(plan_row.get("total") or 0),
                "open": int(plan_row.get("open") or 0),
                "done": int(plan_row.get("done") or 0),
                "cancelled": int(plan_row.get("cancelled") or 0),
            },
            "todos": {"open": int(todo_row.get("open") or 0)},
            "minutes": {"confirmed": int(minutes_row.get("confirmed") or 0)},
        }

    def transfer_customer(
        self,
        customer_id: str,
        new_owner_id: str,
        *,
        migrate_open_plans: bool = True,
        actor: str = "system",
    ) -> dict[str, Any]:
        """转移客户归属。返回旧负责人与被迁移的计划 ID。

        在同一个事务里改 customers + 未完成 plans + plan_change_log：
        要么全成，要么全不成。只改一半会造成"客户归新人了，单子还在老人名下"，
        这种中间态比失败更难收拾。
        """
        now = now_iso()
        previous_owner = ""
        moved: list[str] = []
        with self.conn() as conn:
            row = conn.execute(
                "SELECT owner_id FROM customers WHERE customer_id=?", (customer_id,)
            ).fetchone()
            if row is None:
                return {"transferred": False, "previous_owner_id": "", "moved_plans": []}
            previous_owner = str(row["owner_id"] or "")
            if migrate_open_plans:
                open_rows = conn.execute(
                    "SELECT plan_id, owner_id FROM visit_plans"
                    " WHERE customer_id=? AND status IN ('planned','checked_in')"
                    " ORDER BY planned_at",
                    (customer_id,),
                ).fetchall()
                for item in open_rows:
                    plan_id = str(item["plan_id"])
                    conn.execute(
                        "UPDATE visit_plans SET owner_id=?,"
                        " updated_at=?, version=COALESCE(version,1)+1"
                        " WHERE plan_id=? AND status IN ('planned','checked_in')",
                        (new_owner_id, now, plan_id),
                    )
                    conn.execute(
                        "INSERT INTO plan_change_log"
                        " (plan_id,field,old_value,new_value,changed_by,changed_at)"
                        " VALUES (?,?,?,?,?,?)",
                        (plan_id, "owner_id", str(item["owner_id"] or ""),
                         new_owner_id, actor, now),
                    )
                    moved.append(plan_id)
            conn.execute(
                "UPDATE customers SET owner_id=? WHERE customer_id=?",
                (new_owner_id, customer_id),
            )
        return {
            "transferred": previous_owner != new_owner_id,
            "previous_owner_id": previous_owner,
            "moved_plans": moved,
        }

    def owner_workload(self, owner_id: str) -> dict[str, int]:
        """目标销售当前的负载：客户数与未完成计划数（转给谁更合理，看这个）。"""
        customers = self._fetchone(
            "SELECT COUNT(*) AS n FROM customers"
            " WHERE owner_id=? AND COALESCE(status,'active')='active'",
            (owner_id,),
        ) or {}
        plans = self._fetchone(
            "SELECT COUNT(*) AS n FROM visit_plans"
            " WHERE owner_id=? AND status IN ('planned','checked_in')",
            (owner_id,),
        ) or {}
        return {"customers": int(customers.get("n") or 0), "open_plans": int(plans.get("n") or 0)}

    def archive_candidates(self, days: int = 90, limit: int = 100) -> dict[str, Any]:
        """软删后的归档候选：停用超过 N 天的客户/门店，附带关联数据量。

        只出报告、不动数据。归档是"要不要把冷数据搬走"的运营决策，
        不是系统能自动判定的动作；先让主管看见"搬走会影响多少历史记录"，
        再谈归档。直接做物理清理的脚本，迟早会有人拿它删错东西。
        """
        days = max(1, min(int(days), 3650))
        now = datetime.now().astimezone()
        cutoff = (now - timedelta(days=days)).isoformat()
        customers = self._rows(
            "SELECT c.customer_id, c.name, c.disabled_at,"
            " (SELECT COUNT(*) FROM stores s WHERE s.customer_id=c.customer_id) AS stores,"
            " (SELECT COUNT(*) FROM visit_plans p WHERE p.customer_id=c.customer_id) AS plans"
            " FROM customers c"
            " WHERE COALESCE(c.status,'active')='disabled'"
            "   AND COALESCE(c.disabled_at,'') <> '' AND c.disabled_at < ?"
            " ORDER BY c.disabled_at LIMIT ?",
            (cutoff, max(1, min(int(limit), 500))),
        )
        stores = self._rows(
            "SELECT s.store_id, s.customer_id, s.name, s.disabled_at,"
            " (SELECT COUNT(*) FROM visit_plans p WHERE p.store_id=s.store_id) AS plans"
            " FROM stores s"
            " WHERE COALESCE(s.status,'active')='disabled'"
            "   AND COALESCE(s.disabled_at,'') <> '' AND s.disabled_at < ?"
            " ORDER BY s.disabled_at LIMIT ?",
            (cutoff, max(1, min(int(limit), 500))),
        )
        return {
            "days": days,
            "cutoff": cutoff,
            "customers": customers,
            "stores": stores,
            "totals": {
                "customers": len(customers),
                "customer_plans": sum(int(row.get("plans") or 0) for row in customers),
                "stores": len(stores),
                "store_plans": sum(int(row.get("plans") or 0) for row in stores),
            },
            "note": "只读报告：归档动作需要人工确认，系统不自动搬移或删除",
        }

    # ------------------------------------------------------------------ #
    # 计划
    # ------------------------------------------------------------------ #
    PLAN_SELECT = """
        SELECT p.*, c.name AS customer_name, c.alias AS customer_alias,
               s.name AS store_name, s.address AS store_address, s.lng, s.lat
        FROM visit_plans p
        LEFT JOIN customers c ON c.customer_id = p.customer_id
        LEFT JOIN stores s ON s.store_id = p.store_id
    """

    def list_plans(
        self,
        owner_id: str | None,
        status: str | None = None,
        day: str | None = None,
        limit: int = 200,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """计划列表。owner_id=None 表示团队视角（仅主管可用，由路由层鉴权）。

        v0.14 补主管旁路的原因：业务看板一直是"主管看全量"，但计划列表只按
        登录人过滤——主管在钉钉上看到团队总量，点进列表却只有自己的几条，
        两个页面对不上，用户会先怀疑数字，再怀疑系统。

        必须分页：团队视角一开，"一次返回全公司三个月的计划"就是几千行，
        前端下拉和表格都会卡。limit+1 的取法让调用方能直接判断 has_more，
        不用再跑一次 COUNT。
        """
        sql = self.PLAN_SELECT + " WHERE 1=1"
        params: list[Any] = []
        if owner_id:
            sql += " AND p.owner_id=?"
            params.append(owner_id)
        if status:
            sql += " AND p.status=?"
            params.append(status)
        if day:
            sql += " AND p.planned_at LIKE ?"
            params.append(f"{day}%")
        sql += " ORDER BY p.planned_at LIMIT ? OFFSET ?"
        params.extend([max(1, min(int(limit), 1000)), max(0, int(offset))])
        return self._rows(sql, tuple(params))

    def get_plan(self, plan_id: str) -> dict[str, Any] | None:
        return self._fetchone(self.PLAN_SELECT + " WHERE p.plan_id=?", (plan_id,))

    def recent_plans(self, owner_id: str, limit: int = 5) -> list[dict[str, Any]]:
        return self._rows(
            self.PLAN_SELECT + " WHERE p.owner_id=? ORDER BY p.created_at DESC LIMIT ?", (owner_id, limit)
        )

    def create_plan(
        self,
        *,
        customer_id: str,
        store_id: str | None,
        owner_id: str,
        planned_at: str,
        topic: str = "客户拜访",
        duration_min: int = 60,
    ) -> dict[str, Any]:
        plan_id = new_id("p")
        created = now_iso()
        self._exec(
            "INSERT INTO visit_plans (plan_id,customer_id,store_id,owner_id,planned_at,duration_min,topic,status,created_at,updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (plan_id, customer_id, store_id, owner_id, planned_at, duration_min, topic, "planned", created, created),
        )
        return self.get_plan(plan_id)  # type: ignore[return-value]

    def update_plan(self, plan_id: str, changes: dict[str, Any], changed_by: str) -> dict[str, Any] | None:
        before = self.get_plan(plan_id)
        if not before:
            return None
        sets, params = [], []
        for field in PLAN_FIELDS:
            if field in changes and changes[field] not in (None, ""):
                sets.append(f"{field}=?")
                params.append(changes[field])
                if str(before.get(field)) != str(changes[field]):
                    self._exec(
                        "INSERT INTO plan_change_log (plan_id,field,old_value,new_value,changed_by,changed_at)"
                        " VALUES (?,?,?,?,?,?)",
                        (plan_id, field, str(before.get(field)), str(changes[field]), changed_by, now_iso()),
                    )
        if not sets:
            return before
        sets.append("version=version+1")
        sets.append("updated_at=?")
        params.extend([now_iso(), plan_id])
        self._exec(f"UPDATE visit_plans SET {', '.join(sets)} WHERE plan_id=?", tuple(params))
        return self.get_plan(plan_id)

    def set_plan_status(self, plan_id: str, status: str) -> None:
        self._exec(
            "UPDATE visit_plans SET status=?, updated_at=? WHERE plan_id=?",
            (status, now_iso(), plan_id),
        )

    # ------------------------------------------------------------------ #
    # 状态迁移（FSM 审计）
    # ------------------------------------------------------------------ #
    def add_state_transition(
        self,
        *,
        transition_id: str,
        entity_type: str,
        entity_id: str,
        from_state: str,
        to_state: str,
        event: str,
        actor: str = "",
        trace_id: str | None = None,
    ) -> None:
        self._exec(
            "INSERT INTO state_transitions (transition_id,entity_type,entity_id,from_state,to_state,event,actor,trace_id,created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (transition_id, entity_type, entity_id, from_state, to_state, event, actor, trace_id, now_iso()),
        )

    def list_state_transitions(
        self, entity_type: str, entity_id: str, limit: int = 50
    ) -> list[dict[str, Any]]:
        return self._rows(
            "SELECT * FROM state_transitions WHERE entity_type=? AND entity_id=?"
            " ORDER BY created_at DESC LIMIT ?",
            (entity_type, entity_id, limit),
        )

    # ------------------------------------------------------------------ #
    # 操作审计 / 请求幂等
    # ------------------------------------------------------------------ #
    def add_audit(
        self,
        *,
        actor: str,
        action: str,
        target_type: str = "",
        target_id: str = "",
        before: dict[str, Any] | None = None,
        after: dict[str, Any] | None = None,
        trace_id: str | None = None,
    ) -> None:
        import json as _json

        self._exec(
            "INSERT INTO audit_log (actor,action,target_type,target_id,before,after,trace_id,created_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (
                actor, action, target_type, target_id,
                _json.dumps(before or {}, ensure_ascii=False),
                _json.dumps(after or {}, ensure_ascii=False),
                trace_id, now_iso(),
            ),
        )

    def list_audit(self, limit: int = 100) -> list[dict[str, Any]]:
        return self._rows("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,))

    def reserve_idempotency(self, key: str, user_id: str, session_id: str) -> bool:
        """预留幂等键：首次返回 True，重复返回 False。"""
        cursor = self._exec(
            "INSERT OR IGNORE INTO idempotency_keys (key,user_id,session_id,trace_id,created_at)"
            " VALUES (?,?,?,?,?)",
            (key, user_id, session_id, None, now_iso()),
        )
        return cursor > 0

    def get_idempotency(self, key: str) -> dict[str, Any] | None:
        return self._fetchone("SELECT * FROM idempotency_keys WHERE key=?", (key,))

    def plan_conflict(self, owner_id: str, planned_at: str, exclude_plan_id: str | None = None) -> dict[str, Any] | None:
        day = planned_at[:10]
        # 返回**完整计划行**（与 get_plan/list_plans 同构）：调用方要拿它给用户
        # 回话、拼卡片、甚至在崩溃恢复时直接认领这条已存在的计划。之前只
        # SELECT 三列，`customer_name` 之类字段在认领分支里会 KeyError —— 副作用
        # 明明已经成功，恢复却报 error（chaos_resume 打到 65ms 偏移时暴露的）。
        rows = self._rows(
            self.PLAN_SELECT
            + " WHERE p.owner_id=? AND p.planned_at LIKE ? AND p.status IN ('planned','checked_in')",
            (owner_id, f"{day}%"),
        )
        target = planned_at[:16]
        for row in rows:
            if row["plan_id"] == exclude_plan_id:
                continue
            if row["planned_at"][:16] == target:
                return row
        return None

    # ------------------------------------------------------------------ #
    # 待办
    # ------------------------------------------------------------------ #
    def list_todos(
        self, owner_id: str, day: str | None = None, status: str | None = None
    ) -> list[dict[str, Any]]:
        """待办列表。

        status 支持 open / done / cancelled / overdue / all。
        overdue 不是存储状态，是「open 且已过到期日」的派生视图——
        把它当成一个 status 存进库里会立刻产生"到期日改了但状态没改"的漂移。
        """
        sql = (
            "SELECT t.*, p.planned_at, p.status AS plan_status, c.name AS customer_name"
            " FROM todos t LEFT JOIN visit_plans p ON p.plan_id = t.plan_id"
            " LEFT JOIN customers c ON c.customer_id = p.customer_id WHERE t.owner_id=?"
        )
        params: list[Any] = [owner_id]
        if day:
            sql += " AND t.due_at LIKE ?"
            params.append(f"{day}%")
        if status and status != "all":
            if status == "overdue":
                sql += " AND t.status='open' AND t.due_at IS NOT NULL AND t.due_at < ?"
                params.append(business_today().isoformat())
            else:
                sql += " AND t.status=?"
                params.append(status)
        sql += " ORDER BY t.due_at"
        return self._rows(sql, tuple(params))

    def count_todos(self, owner_id: str | None = None) -> dict[str, int]:
        """按状态计数 + 逾期数（逾期是派生口径，见 list_todos 注释）。"""
        sql = "SELECT status, COUNT(*) AS n FROM todos"
        params: list[Any] = []
        if owner_id:
            sql += " WHERE owner_id=?"
            params.append(owner_id)
        sql += " GROUP BY status"
        counts = {row["status"]: int(row["n"]) for row in self._rows(sql, tuple(params))}
        overdue_sql = (
            "SELECT COUNT(*) AS n FROM todos WHERE status='open'"
            " AND due_at IS NOT NULL AND due_at < ?"
        )
        overdue_params: list[Any] = [business_today().isoformat()]
        if owner_id:
            overdue_sql += " AND owner_id=?"
            overdue_params.append(owner_id)
        row = self._fetchone(overdue_sql, tuple(overdue_params))
        return {
            "open": counts.get("open", 0),
            "done": counts.get("done", 0),
            "cancelled": counts.get("cancelled", 0),
            "overdue": int(row["n"]) if row else 0,
        }

    # ------------------------------------------------------------------ #
    # 签到 / 日志 / 通知
    # ------------------------------------------------------------------ #
    def create_checkin(
        self, *, plan_id: str, user_id: str, lng: float, lat: float, distance_m: int, status: str
    ) -> dict[str, Any]:
        checkin_id = new_id("chk")
        self._exec(
            "INSERT INTO checkins (checkin_id,plan_id,user_id,lng,lat,distance_m,status,checked_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (checkin_id, plan_id, user_id, lng, lat, distance_m, status, now_iso()),
        )
        return self._fetchone("SELECT * FROM checkins WHERE checkin_id=?", (checkin_id,))

    def list_checkins(self, plan_id: str) -> list[dict[str, Any]]:
        return self._rows("SELECT * FROM checkins WHERE plan_id=? ORDER BY checked_at", (plan_id,))

    def create_log(
        self,
        *,
        plan_id: str | None,
        customer_id: str | None,
        summary: str,
        feedback: str = "",
        next_action: str = "",
        follow_up_at: str | None = None,
        transcript: str | None = None,
        created_by: str = "sales-001",
    ) -> dict[str, Any]:
        log_id = new_id("log")
        self._exec(
            "INSERT INTO visit_logs (log_id,plan_id,customer_id,summary,feedback,next_action,follow_up_at,"
            "transcript,created_by,created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (log_id, plan_id, customer_id, summary, feedback, next_action, follow_up_at, transcript, created_by, now_iso()),
        )
        return self._fetchone("SELECT * FROM visit_logs WHERE log_id=?", (log_id,))

    def add_outbox(self, channel: str, target: str, content: str) -> None:
        """写一条待外发通知。

        状态是 pending，不是 sent：这里只产生"通知意图"，送达要等外部 worker
        回调 `ack_outbox`。原来直接写 sent，等于让系统自己替短信/企微签收。
        """
        self._exec(
            "INSERT INTO outbox (channel,target,content,status,attempts,created_at)"
            " VALUES (?,?,?,?,?,?)",
            (channel, target, content, "pending", 0, now_iso()),
        )

    def list_outbox(
        self, status: str | None = "pending", limit: int = 100
    ) -> list[dict[str, Any]]:
        """待投递队列。按 id 升序：先来的先发，失败重试不会插队。"""
        sql = "SELECT * FROM outbox WHERE 1=1"
        params: list[Any] = []
        if status:
            sql += " AND status=?"
            params.append(status)
        sql += " ORDER BY id LIMIT ?"
        params.append(max(1, min(int(limit), 500)))
        return self._rows(sql, tuple(params))

    def ack_outbox(
        self, outbox_id: int, *, delivered: bool, error: str = ""
    ) -> dict[str, Any] | None:
        """外部投递结果回调。

        幂等：已是 sent 的记录不再改（重复回调不把 attempts 越加越大，
        也不把成功改成失败）。failed 允许重试，引用次数会累加——
        这个数字就是"这条通知试了几次才送到"。
        """
        row = self._fetchone("SELECT * FROM outbox WHERE id=?", (outbox_id,))
        if row is None:
            return None
        if row.get("status") == "sent":
            return {**row, "changed": False}
        status = "sent" if delivered else "failed"
        self._exec(
            "UPDATE outbox SET status=?, attempts=COALESCE(attempts,0)+1,"
            " delivered_at=?, last_error=? WHERE id=?",
            (status, now_iso() if delivered else None,
             "" if delivered else (error or "delivery_failed"), outbox_id),
        )
        updated = self._fetchone("SELECT * FROM outbox WHERE id=?", (outbox_id,)) or {}
        return {**updated, "changed": True}

    def has_visit_log(self, plan_id: str) -> bool:
        return bool(self._fetchone("SELECT 1 AS x FROM visit_logs WHERE plan_id=? LIMIT 1", (plan_id,)))

    # ------------------------------------------------------------------ #
    # 录音同意闸门 / 后续待办 / 拜访有效性（迁移 v0004）
    # ------------------------------------------------------------------ #
    def grant_audio_consent(
        self, *, upload_id: str, user_id: str, script_version: str, script_text: str
    ) -> dict[str, Any]:
        # 重复同意是幂等的：同一 upload_id 只保留首次同意，避免重置 granted_at
        existing = self._fetchone(
            "SELECT * FROM audio_consents WHERE upload_id=?", (upload_id,)
        )
        if existing and existing.get("granted"):
            return existing
        if existing:
            self._exec(
                "UPDATE audio_consents SET granted=1, granted_at=?, revoked_at=NULL,"
                " script_version=?, script_text=? WHERE upload_id=?",
                (now_iso(), script_version, script_text, upload_id),
            )
        else:
            self._exec(
                "INSERT INTO audio_consents (upload_id,user_id,script_version,script_text,"
                "granted,granted_at,created_at) VALUES (?,?,?,?,1,?,?)",
                (upload_id, user_id, script_version, script_text, now_iso(), now_iso()),
            )
        return self._fetchone("SELECT * FROM audio_consents WHERE upload_id=?", (upload_id,))

    def revoke_audio_consent(self, upload_id: str) -> None:
        self._exec(
            "UPDATE audio_consents SET granted=0, revoked_at=? WHERE upload_id=?",
            (now_iso(), upload_id),
        )

    def audio_consent(self, upload_id: str) -> dict[str, Any] | None:
        return self._fetchone("SELECT * FROM audio_consents WHERE upload_id=?", (upload_id,))

    def create_todo(
        self, *, todo_id: str, owner_id: str, title: str, due_at: str | None,
        plan_id: str | None, source: str = "minutes",
    ) -> dict[str, Any]:
        # 幂等由调用方以确定性 todo_id（upload_id）保证；source 记录待办从哪来，
        # 核销率要能区分"AI 纪要生成"与"人工补录"，否则指标混在一起没法解释。
        self._exec(
            "INSERT OR IGNORE INTO todos (todo_id,owner_id,title,due_at,status,plan_id,source)"
            " VALUES (?,?,?,?,?,?,?)",
            (todo_id, owner_id, title, due_at, "open", plan_id, source),
        )
        return self._fetchone("SELECT * FROM todos WHERE todo_id=?", (todo_id,))

    def get_todo(self, todo_id: str) -> dict[str, Any] | None:
        return self._fetchone("SELECT * FROM todos WHERE todo_id=?", (todo_id,))

    def has_plan_todo(self, plan_id: str) -> bool:
        return bool(self._fetchone("SELECT 1 AS x FROM todos WHERE plan_id=? LIMIT 1", (plan_id,)))

    def list_due_todos(self, *, owner_id: str | None = None, until: str | None = None,
                       limit: int = 200) -> list[dict[str, Any]]:
        """到期未完成待办。一次查完，避免每条待办再查一遍通知记录（N+1）。"""
        sql = "SELECT * FROM todos WHERE status='open' AND due_at IS NOT NULL"
        params: list[Any] = []
        if until:
            sql += " AND due_at <= ?"
            params.append(until)
        if owner_id:
            sql += " AND owner_id=?"
            params.append(owner_id)
        sql += " ORDER BY due_at LIMIT ?"
        params.append(max(1, min(limit, 500)))
        return self._rows(sql, tuple(params))

    def set_todo_status(self, todo_id: str, status: str) -> dict[str, Any] | None:
        if status not in ("open", "done", "cancelled"):
            raise ValueError(f"unknown todo status: {status}")
        # completed_at 只在进入终态时写一次：重新打开再核销要能反映最后一次核销时间。
        if status == "open":
            self._exec(
                "UPDATE todos SET status=?, completed_at=NULL WHERE todo_id=?",
                (status, todo_id),
            )
        else:
            self._exec(
                "UPDATE todos SET status=?, completed_at=? WHERE todo_id=?",
                (status, now_iso(), todo_id),
            )
        return self._fetchone("SELECT * FROM todos WHERE todo_id=?", (todo_id,))

    def record_sop_step(
        self, *, plan_id: str, step: str, user_id: str, evidence: str | None = None
    ) -> None:
        self._exec(
            "INSERT OR REPLACE INTO sop_progress (plan_id,step,user_id,evidence,created_at)"
            " VALUES (?,?,?,?,?)",
            (plan_id, step, user_id, evidence, now_iso()),
        )

    def list_sop_progress(self, plan_id: str) -> list[dict[str, Any]]:
        return self._rows(
            "SELECT * FROM sop_progress WHERE plan_id=? ORDER BY step", (plan_id,)
        )

    def save_effectiveness(
        self, *, plan_id: str, user_id: str, effective: bool, duration_min: int,
        sop_done: int, sop_total: int, has_log: bool, missing: list[str],
    ) -> dict[str, Any]:
        # 快照语义：只写第一次，重复签退不覆盖（审计口径"当时判定无效"与
        # "后来补了日志"是两件事）。原实现用 INSERT OR REPLACE，会把快照改掉。
        self._exec(
            "INSERT OR IGNORE INTO visit_effectiveness (plan_id,user_id,effective,duration_min,"
            "sop_done,sop_total,has_log,missing_json,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (plan_id, user_id, 1 if effective else 0, duration_min, sop_done, sop_total,
             1 if has_log else 0, json.dumps(missing, ensure_ascii=False), now_iso()),
        )
        return self._fetchone(
            "SELECT * FROM visit_effectiveness WHERE plan_id=?", (plan_id,)
        ) or {}

    def get_effectiveness(self, plan_id: str) -> dict[str, Any] | None:
        return self._fetchone(
            "SELECT * FROM visit_effectiveness WHERE plan_id=?", (plan_id,)
        )

    # ------------------------------------------------------------------ #
    # 业务看板聚合
    # 原 /api/dashboard/stats 只有技术指标（调用数 / 耗时 / 失败数），
    # 主管真正要看的是"今天几个人出去了、几次有效、待办关了没有"。
    # 这里做的是读模型：只聚合，不写库，口径全部落在下面注释里。
    # ------------------------------------------------------------------ #
    def business_stats(self, *, owner_id: str | None = None, days: int = 1) -> dict[str, Any]:
        """业务指标聚合。owner_id=None 表示主管视角（全量）。

        窗口按**自然日**算，不按"now 往前推 N×24 小时"：
        主管问"今天的计划"时，下午 3 点还没到的拜访当然算今天。
        滚动窗口会把它们排除掉，表现为"早上看有 8 条，下午看只剩 3 条"。

        时间戳用 `now_iso()` 写入（本地时区、带偏移），所以边界也用本地日历日
        拼成 ISO 字符串比较；不跨时区换算，避免"业务时区"和"落库时区"打架。
        """
        days = max(1, min(int(days), 90))
        today = datetime.now().astimezone().date()
        start_day = today - timedelta(days=days - 1)
        start_iso = f"{start_day.isoformat()}T00:00:00"
        end_iso = f"{(today + timedelta(days=1)).isoformat()}T00:00:00"

        # 1) 计划：按状态分布（窗口按 planned_at 算，不是 created_at——
        #    主管看的是"这段时间该发生的拜访"，补录的历史计划不该算进今天）
        plan_sql = (
            "SELECT status, COUNT(*) AS n FROM visit_plans"
            " WHERE planned_at >= ? AND planned_at < ?"
        )
        plan_params: list[Any] = [start_iso, end_iso]
        if owner_id:
            plan_sql += " AND owner_id=?"
            plan_params.append(owner_id)
        plan_sql += " GROUP BY status"
        plan_rows = self._rows(plan_sql, tuple(plan_params))
        plans = {row["status"]: int(row["n"]) for row in plan_rows}

        # 2) 签到：签到次数与去重后的计划数（一次拜访多次签到是异常，要能看出来）
        checkin_sql = (
            "SELECT COUNT(*) AS n, COUNT(DISTINCT c.plan_id) AS plans"
            " FROM checkins c JOIN visit_plans p ON p.plan_id=c.plan_id"
            " WHERE c.checked_at >= ? AND c.checked_at < ?"
        )
        checkin_params: list[Any] = [start_iso, end_iso]
        if owner_id:
            checkin_sql += " AND p.owner_id=?"
            checkin_params.append(owner_id)
        checkin_row = self._fetchone(checkin_sql, tuple(checkin_params)) or {}

        # 3) 有效性快照：签退时落库，按快照时间统计。
        #    注意这张表的归属列是 user_id（不是 owner_id），别照抄计划表的写法。
        eff_sql = (
            "SELECT COUNT(*) AS n, SUM(effective) AS ok, AVG(duration_min) AS avg_min"
            " FROM visit_effectiveness WHERE created_at >= ? AND created_at < ?"
        )
        eff_params: list[Any] = [start_iso, end_iso]
        if owner_id:
            eff_sql += " AND user_id=?"
            eff_params.append(owner_id)
        eff_row = self._fetchone(eff_sql, tuple(eff_params)) or {}
        eff_total = int(eff_row.get("n") or 0)
        eff_ok = int(eff_row.get("ok") or 0)

        # 4) 日志数：窗口内写过日志的计划数（SOP 里 log 那一步的证据）
        log_sql = (
            "SELECT COUNT(DISTINCT l.plan_id) AS n FROM visit_logs l"
            " JOIN visit_plans p ON p.plan_id=l.plan_id"
            " WHERE l.created_at >= ? AND l.created_at < ?"
        )
        log_params: list[Any] = [start_iso, end_iso]
        if owner_id:
            log_sql += " AND p.owner_id=?"
            log_params.append(owner_id)
        log_row = self._fetchone(log_sql, tuple(log_params)) or {}

        # 5) 待办：当前状态计数（不是窗口内，待办关心"现在积压多少"）
        todo_counts = self.count_todos(owner_id)

        # 6) 风控拦截：超距签到、拒绝/撤回同意。台账缺失时返回 0，不让看板整体失败。
        risk = {"out_of_range": 0, "consent_rejected": 0, "consent_revoked": 0}
        try:
            risk_sql = (
                "SELECT action, COUNT(*) AS n FROM governance_events"
                " WHERE created_at >= ? AND created_at < ? AND action IN"
                " ('checkin.out_of_range','audio.consent.reject','audio.consent.revoke')"
            )
            risk_params: list[Any] = [start_iso, end_iso]
            if owner_id:
                risk_sql += " AND actor=?"
                risk_params.append(owner_id)
            risk_sql += " GROUP BY action"
            for row in self._rows(risk_sql, tuple(risk_params)):
                if row["action"] == "checkin.out_of_range":
                    risk["out_of_range"] = int(row["n"])
                elif row["action"] == "audio.consent.reject":
                    risk["consent_rejected"] = int(row["n"])
                elif row["action"] == "audio.consent.revoke":
                    risk["consent_revoked"] = int(row["n"])
        except Exception:  # noqa: BLE001 - 台账未迁移时看板不应整体不可用
            pass

        total_plans = sum(plans.values())
        closed_todos = todo_counts["done"] + todo_counts["cancelled"]
        todo_total = closed_todos + todo_counts["open"]

        # 7) 团队下钻：只在主管视角产出（销售看自己的排行没有意义，还会多三次查询）。
        #    三条聚合各查一次再按 owner_id 合并，避免对每个人各查一遍（N+1）。
        by_owner: list[dict[str, Any]] = []
        by_customer: list[dict[str, Any]] = []
        by_region: list[dict[str, Any]] = []
        if owner_id is None:
            by_owner = self._owner_breakdown(start_iso, end_iso)
            by_customer = self._customer_breakdown(start_iso, end_iso)
            by_region = self._region_breakdown(start_iso, end_iso)

        return {
            "window": {"days": days, "from": start_iso, "to": end_iso},
            "scope": "self" if owner_id else "team",
            "plans": {
                "total": total_plans,
                "planned": plans.get("planned", 0),
                "checked_in": plans.get("checked_in", 0),
                "done": plans.get("done", 0),
                "cancelled": plans.get("cancelled", 0),
                "completion_rate": round(
                    (plans.get("done", 0) + plans.get("cancelled", 0)) / total_plans, 4
                ) if total_plans else 0.0,
            },
            "visits": {
                "checkins": int(checkin_row.get("n") or 0),
                "checked_in_plans": int(checkin_row.get("plans") or 0),
                "with_log": int(log_row.get("n") or 0),
                "avg_duration_min": round(float(eff_row.get("avg_min") or 0), 1),
            },
            "effectiveness": {
                "total": eff_total,
                "effective": eff_ok,
                # 分母是"已判定"的拜访，不是"计划数"：没签退的计划还没判定，
                # 放进分母会把"没去"和"去了但无效"混成一个数。
                "rate": round(eff_ok / eff_total, 4) if eff_total else 0.0,
            },
            "todos": {
                **todo_counts,
                "completion_rate": round(closed_todos / todo_total, 4) if todo_total else 0.0,
            },
            "risk": risk,
            "by_owner": by_owner,
            "by_customer": by_customer,
            "by_region": by_region,
        }

    def _owner_breakdown(self, start_iso: str, end_iso: str) -> list[dict[str, Any]]:
        """主管视角：每个销售的 计划数 / 签到数 / 有效拜访率。

        口径与总量一致（同一窗口、同一分母），否则"总和 ≠ 团队数"会让人
        怀疑看板，进而怀疑所有数字。
        """
        rows: dict[str, dict[str, Any]] = {}

        def slot(uid: str) -> dict[str, Any]:
            if uid not in rows:
                rows[uid] = {
                    "owner_id": uid, "plans": 0, "checkins": 0,
                    "effective_total": 0, "effective": 0, "rate": 0.0,
                }
            return rows[uid]

        for row in self._rows(
            "SELECT owner_id, COUNT(*) AS n FROM visit_plans"
            " WHERE planned_at >= ? AND planned_at < ? GROUP BY owner_id",
            (start_iso, end_iso),
        ):
            slot(str(row["owner_id"]))["plans"] = int(row["n"])

        for row in self._rows(
            "SELECT p.owner_id AS owner_id, COUNT(*) AS n FROM checkins c"
            " JOIN visit_plans p ON p.plan_id=c.plan_id"
            " WHERE c.checked_at >= ? AND c.checked_at < ? GROUP BY p.owner_id",
            (start_iso, end_iso),
        ):
            slot(str(row["owner_id"]))["checkins"] = int(row["n"])

        for row in self._rows(
            "SELECT user_id, COUNT(*) AS n, SUM(effective) AS ok FROM visit_effectiveness"
            " WHERE created_at >= ? AND created_at < ? GROUP BY user_id",
            (start_iso, end_iso),
        ):
            item = slot(str(row["user_id"]))
            item["effective_total"] = int(row["n"])
            item["effective"] = int(row.get("ok") or 0)
            item["rate"] = (
                round(item["effective"] / item["effective_total"], 4)
                if item["effective_total"] else 0.0
            )

        names = {
            str(r["user_id"]): r.get("name") or ""
            for r in self._rows("SELECT user_id, name FROM users")
        }
        result = list(rows.values())
        for item in result:
            item["name"] = names.get(item["owner_id"], item["owner_id"])
        # 拜访多的排前面；没有拜访的人不该占据榜首
        result.sort(key=lambda x: (-x["checkins"], -x["plans"], x["owner_id"]))
        return result

    def _customer_breakdown(
        self, start_iso: str, end_iso: str, limit: int = 10
    ) -> list[dict[str, Any]]:
        """主管视角：窗口内拜访最多的客户 Top N（含有效拜访数）。"""
        return [
            {
                "customer_id": row["customer_id"],
                "name": row.get("customer_name") or row["customer_id"],
                "plans": int(row.get("plans") or 0),
                "checkins": int(row.get("checkins") or 0),
            }
            for row in self._rows(
                "SELECT p.customer_id AS customer_id, c.name AS customer_name,"
                " COUNT(DISTINCT p.plan_id) AS plans,"
                " COUNT(k.checkin_id) AS checkins"
                " FROM visit_plans p LEFT JOIN customers c ON c.customer_id=p.customer_id"
                " LEFT JOIN checkins k ON k.plan_id=p.plan_id"
                " WHERE p.planned_at >= ? AND p.planned_at < ?"
                " GROUP BY p.customer_id, c.name"
                " ORDER BY checkins DESC, plans DESC LIMIT ?",
                (start_iso, end_iso, max(1, min(limit, 50))),
            )
        ]

    def _region_breakdown(self, start_iso: str, end_iso: str) -> list[dict[str, Any]]:
        """主管视角：按门店区域下钻（计划 / 签到 / 有效拜访率）。

        region 为空的门店不能丢：丢掉的话"各区域计划之和"会小于总量，
        看板又会出现"行加起来不等于总数"。统一归到「未分组」，让口径闭合。
        """
        rows: dict[str, dict[str, Any]] = {}

        def slot(region: str | None) -> dict[str, Any]:
            key = (region or "").strip() or "未分组"
            if key not in rows:
                rows[key] = {
                    "region": key, "plans": 0, "checkins": 0,
                    "effective_total": 0, "effective": 0, "rate": 0.0,
                }
            return rows[key]

        for row in self._rows(
            "SELECT COALESCE(NULLIF(TRIM(s.region),''),'未分组') AS region,"
            " COUNT(DISTINCT p.plan_id) AS plans, COUNT(k.checkin_id) AS checkins"
            " FROM visit_plans p"
            " LEFT JOIN stores s ON s.store_id=p.store_id"
            " LEFT JOIN checkins k ON k.plan_id=p.plan_id"
            " WHERE p.planned_at >= ? AND p.planned_at < ?"
            " GROUP BY 1",
            (start_iso, end_iso),
        ):
            item = slot(row.get("region"))
            item["plans"] = int(row.get("plans") or 0)
            item["checkins"] = int(row.get("checkins") or 0)

        for row in self._rows(
            "SELECT COALESCE(NULLIF(TRIM(s.region),''),'未分组') AS region,"
            " COUNT(*) AS n, SUM(e.effective) AS ok"
            " FROM visit_effectiveness e"
            " JOIN visit_plans p ON p.plan_id=e.plan_id"
            " LEFT JOIN stores s ON s.store_id=p.store_id"
            " WHERE e.created_at >= ? AND e.created_at < ?"
            " GROUP BY 1",
            (start_iso, end_iso),
        ):
            item = slot(row.get("region"))
            item["effective_total"] = int(row.get("n") or 0)
            item["effective"] = int(row.get("ok") or 0)
            item["rate"] = (
                round(item["effective"] / item["effective_total"], 4)
                if item["effective_total"] else 0.0
            )

        result = list(rows.values())
        result.sort(key=lambda x: (-x["checkins"], -x["plans"], x["region"]))
        return result

    def export_visit_rows(
        self, *, start: str, end: str, owner_id: str | None = None, limit: int = 2000
    ) -> list[dict[str, Any]]:
        """导出用的宽表：计划 + 签到 + 有效性 + 日志摘要，一次查完。"""
        sql = (
            "SELECT p.plan_id, p.planned_at, p.status, p.topic, p.owner_id,"
            " c.name AS customer_name, s.name AS store_name, s.address AS store_address,"
            " s.region AS store_region,"
            " (SELECT MIN(k.checked_at) FROM checkins k WHERE k.plan_id=p.plan_id) AS checked_at,"
            " (SELECT k.distance_m FROM checkins k WHERE k.plan_id=p.plan_id"
            "   ORDER BY k.checked_at LIMIT 1) AS distance_m,"
            " e.effective, e.duration_min, e.missing_json,"
            " (SELECT l.summary FROM visit_logs l WHERE l.plan_id=p.plan_id"
            "   ORDER BY l.created_at DESC LIMIT 1) AS log_summary"
            " FROM visit_plans p"
            " LEFT JOIN customers c ON c.customer_id=p.customer_id"
            " LEFT JOIN stores s ON s.store_id=p.store_id"
            " LEFT JOIN visit_effectiveness e ON e.plan_id=p.plan_id"
            " WHERE p.planned_at >= ? AND p.planned_at < ?"
        )
        params: list[Any] = [start, end]
        if owner_id:
            sql += " AND p.owner_id=?"
            params.append(owner_id)
        sql += " ORDER BY p.planned_at LIMIT ?"
        params.append(max(1, min(limit, 5000)))
        return self._rows(sql, tuple(params))

    # ------------------------------------------------------------------ #
    # 纪要版本（v0005）：草稿与核准版都留档，人工修正写新版本
    # ------------------------------------------------------------------ #
    def save_minutes(
        self, *, upload_id: str, status: str, payload: dict[str, Any],
        plan_id: str | None = None, created_by: str = "",
    ) -> dict[str, Any]:
        row = self._fetchone(
            "SELECT COALESCE(MAX(version), 0) AS v FROM audio_minutes WHERE upload_id=?",
            (upload_id,),
        )
        version = int(row["v"] if row else 0) + 1
        self._exec(
            "INSERT INTO audio_minutes (upload_id,version,status,plan_id,payload_json,"
            "created_by,created_at) VALUES (?,?,?,?,?,?,?)",
            (upload_id, version, status, plan_id,
             json.dumps(payload, ensure_ascii=False), created_by, now_iso()),
        )
        return {
            "upload_id": upload_id, "version": version, "status": status,
            "plan_id": plan_id, "payload": payload, "created_by": created_by,
        }

    def latest_minutes(self, upload_id: str) -> dict[str, Any] | None:
        row = self._fetchone(
            "SELECT * FROM audio_minutes WHERE upload_id=? ORDER BY version DESC LIMIT 1",
            (upload_id,),
        )
        if row is None:
            return None
        try:
            row["payload"] = json.loads(row.get("payload_json") or "{}")
        except ValueError:
            row["payload"] = {}
        row.pop("payload_json", None)
        return row

    def list_minutes_versions(self, upload_id: str) -> list[dict[str, Any]]:
        rows = self._rows(
            "SELECT upload_id,version,status,plan_id,created_by,created_at"
            " FROM audio_minutes WHERE upload_id=? ORDER BY version",
            (upload_id,),
        )
        return rows

    def minutes_at(self, upload_id: str, version: int) -> dict[str, Any] | None:
        """取指定版本的完整纪要（含 payload），diff 需要两版原文而不只是版本号。"""
        row = self._fetchone(
            "SELECT * FROM audio_minutes WHERE upload_id=? AND version=?",
            (upload_id, version),
        )
        if row is None:
            return None
        try:
            row["payload"] = json.loads(row.get("payload_json") or "{}")
        except ValueError:
            row["payload"] = {}
        row.pop("payload_json", None)
        return row

    def has_confirmed_minutes(self, plan_id: str) -> bool:
        return bool(self._fetchone(
            "SELECT 1 AS x FROM audio_minutes WHERE plan_id=? AND status='confirmed' LIMIT 1",
            (plan_id,),
        ))

    def delete_minutes(self, upload_id: str) -> int:
        return self._exec("DELETE FROM audio_minutes WHERE upload_id=?", (upload_id,))


def parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value)


def add_minutes(iso: str, minutes: int) -> str:
    return (parse_iso(iso) + timedelta(minutes=minutes)).isoformat(timespec="seconds")