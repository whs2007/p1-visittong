"""双轨一致性对拍：Python 自研 runtime vs TypeScript + Pi Agent SDK。

## 为什么这样对拍

两条轨的**执行体**是同一个（`POST /api/runtime/tool` 背后的 `ToolPipeline`），
所以差异只可能来自「驱动层」：TS 侧的参数要经过 Pi 的 tool schema 校验、
经 `defineTool` 的执行签名、经 `SessionManager` 的会话；Python 侧直接调网关。
这正是我们要证明的东西 —— Pi 链路没有把合法参数拦掉、没有改写入参、
也没有把结果形状扭变形。

## 对称性怎么保证

启动**两个独立服务实例**，各带一份种子相同的数据库快照：

    轨 A（Python）: sqlite=py.db  + 网关直调
    轨 B（TS/Pi）  : sqlite=ts.db  + Pi defineTool 链路

两边起点数据完全相同、互不干扰，所以「同一剧本跑出同一结果」是可判定的。
若共用一份 DB，写操作会让第二遍跑在不同状态上，比对就退化成比谁的执行顺序占优。

## 判据（全部来自本脚本实测，不手写）

- `status` / `card` / `decision` / `is_error`：业务判定必须逐条相等；
- `output`：规范化（抹掉实体 ID 与时间戳）后逐条相等；
- `eventNames`：事件序列形状相等（seq/ts 不参与比较，那是各轨自己的时钟）。

用法：
    python scripts/twin_parity.py            # 自动起两个服务、跑完、写证据
    python scripts/twin_parity.py --reuse    # 复用已有结果，只重新比对
"""
from __future__ import annotations

import argparse
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
BACKEND = Path(__file__).resolve().parents[1]
RUNTIME_TS = ROOT / "runtime-ts"
# 结论文件落在 backend/evals/（随仓库提交，CI 里也能被 verify_claims 读到）；
# docs/evidence/ 只是给人翻的副本——docs/ 整个目录有意不入库，放那儿等于只在本机有证据。
RESULT = ROOT / "backend" / "evals" / "twin_parity.json"
EVIDENCE = ROOT / "docs" / "evidence"

sys.path.insert(0, str(BACKEND))

ID_RE = re.compile(r"\b(?:ap|turn|tr|c|p|s|log|t|u)_[0-9a-f]{6,}\b")
TS_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:[+-]\d{2}:\d{2}|Z)?"
)


def normalize(text: str | None) -> str:
    if not text:
        return ""
    return TS_RE.sub("<ts>", ID_RE.sub("<id>", text)).strip()


# --------------------------------------------------------------------------- #
# 服务与数据准备
# --------------------------------------------------------------------------- #
def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def prepare_db(path: Path) -> None:
    """按 main 的启动顺序造一份种子数据库（两轨各一份，内容相同）。"""
    from app.domain import migrations
    from app.domain.db import Database
    from app.sessions.tree import SessionTree, ensure_columns
    from app.trace.store import TraceStore

    db = Database(str(path))
    db.init()
    db.seed_demo()
    db.ensure_auth_columns()
    migrations.apply(str(path))
    ensure_columns(db)
    traces = TraceStore(db)
    traces.init()
    traces.ensure_schema_columns()
    SessionTree(db)


def start_service(db_path: Path, port: int) -> subprocess.Popen[str]:
    env = {
        **os.environ,
        "SQLITE_PATH": str(db_path),
        # 故意指向不存在的 Redis：走内存降级档，对拍不该依赖本机有没有起 Redis
        "REDIS_URL": "redis://127.0.0.1:1/0",
        "AUTH_MODE": "strict",
        "LLM_MODE": "mock",
        "AUTH_SECRET": "parity-secret-for-local-only-32bytes",
        "AUTH_ALLOW_INSECURE_SECRET": "1",
        "DB_BACKEND": "sqlite",
        "KAFKA_BOOTSTRAP_SERVERS": "",
        "PYTHONUNBUFFERED": "1",
    }
    return subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app",
         "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
        cwd=str(BACKEND), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )


def wait_ready(port: int, timeout: float = 90) -> None:
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=2) as res:
                if res.status == 200:
                    return
        except (urllib.error.URLError, ConnectionError, TimeoutError) as exc:
            last = str(exc)
        time.sleep(0.4)
    raise RuntimeError(f"服务 {port} 未就绪：{last}")


def http_json(url: str, *, method: str = "GET", body: dict | None = None,
              token: str | None = None) -> dict[str, Any]:
    payload = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=payload, method=method)
    req.add_header("content-type", "application/json")
    if token:
        req.add_header("authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=60) as res:
        return json.loads(res.read().decode("utf-8"))


def login_and_session(port: int, title: str) -> tuple[str, str]:
    base = f"http://127.0.0.1:{port}"
    auth = http_json(f"{base}/api/auth/login", method="POST",
                     body={"user_id": "sales-001", "password": "123456"})
    token = auth["token"]
    created = http_json(f"{base}/api/sessions", method="POST", body={"title": title}, token=token)
    return token, created["session_id"]


# --------------------------------------------------------------------------- #
# 两条轨的驱动
# --------------------------------------------------------------------------- #
def run_python_track(port: int, token: str, session_id: str, script: list[dict]) -> dict[str, Any]:
    base = f"http://127.0.0.1:{port}"
    variables: dict[str, str] = {}
    steps = []
    for step in script:
        args = substitute(step["args"], variables)
        rec: dict[str, Any] = {"id": step["id"], "tool": step["tool"], "skill": step["skill"]}
        try:
            res = http_json(f"{base}/api/runtime/tool", method="POST", token=token, body={
                "session_id": session_id,
                "tool": step["tool"],
                "args": args,
                "skill": step["skill"],
            })
            rec.update({
                "status": res["status"],
                "output": res.get("output") or "",
                "card": _card(res.get("data")),
                "decision": res.get("decision"),
                "eventNames": [e["event"] for e in res.get("events") or []],
                "isError": res["status"] in ("error", "denied", "approval_required"),
            })
            for var, path in (step.get("set_var") or {}).items():
                value = _pick({"data": res.get("data")}, path)
                if value:
                    variables[var] = value
        except urllib.error.HTTPError as exc:
            rec.update({"status": f"http_{exc.code}", "output": exc.read().decode()[:300]})
        steps.append(rec)
    return {"track": "python", "session_id": session_id, "variables": variables, "steps": steps}


def run_ts_track(port: int, token: str, out_path: Path) -> dict[str, Any]:
    env = {
        **os.environ,
        "VISITTONG_API": f"http://127.0.0.1:{port}",
        "VISITTONG_TOKEN": token,
    }
    proc = subprocess.run(
        ["node", "--experimental-strip-types", "src/parity.ts",
         "--api", f"http://127.0.0.1:{port}", "--out", str(out_path)],
        cwd=str(RUNTIME_TS), env=env, capture_output=True, text=True, timeout=300,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"TS 轨执行失败：\n{proc.stdout[-2000:]}\n{proc.stderr[-3000:]}")
    return json.loads(out_path.read_text(encoding="utf-8"))


def _card(data: dict | None) -> str | None:
    card = (data or {}).get("card") or {}
    return card.get("card_name") if isinstance(card, dict) else None


def _pick(source: Any, path: str) -> str | None:
    cursor = source
    for part in path.split("."):
        if isinstance(cursor, dict):
            cursor = cursor.get(part)
        else:
            return None
    return cursor if isinstance(cursor, str) else None


def substitute(value: Any, variables: dict[str, str]) -> Any:
    if isinstance(value, str):
        return re.sub(r"\$\{(\w+)\}", lambda m: variables.get(m.group(1), m.group(0)), value)
    if isinstance(value, list):
        return [substitute(v, variables) for v in value]
    if isinstance(value, dict):
        return {k: substitute(v, variables) for k, v in value.items()}
    return value


# --------------------------------------------------------------------------- #
# 比对
# --------------------------------------------------------------------------- #
FIELDS = ("status", "card", "decision", "isError", "eventNames")


def compare(py: dict[str, Any], ts: dict[str, Any]) -> list[dict[str, Any]]:
    by_id_ts = {step["id"]: step for step in ts["steps"]}
    diffs: list[dict[str, Any]] = []
    for step in py["steps"]:
        other = by_id_ts.get(step["id"])
        if other is None:
            diffs.append({"id": step["id"], "field": "missing", "python": "present", "ts": "absent"})
            continue
        for field in FIELDS:
            if step.get(field) != other.get(field):
                diffs.append({
                    "id": step["id"], "field": field,
                    "python": step.get(field), "ts": other.get(field),
                })
        left, right = normalize(step.get("output")), normalize(other.get("output"))
        if left != right:
            diffs.append({
                "id": step["id"], "field": "output",
                "python": left, "ts": right,
            })
    return diffs


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--reuse", action="store_true", help="复用上一次两条轨的原始记录，只重新比对")
    ap.add_argument("--keep", action="store_true", help="保留临时数据库（排查用）")
    args = ap.parse_args(argv)

    golden = json.loads((ROOT / "contracts" / "golden-cases.json").read_text(encoding="utf-8"))
    script = golden["script"]
    # 绝不在这里 mkdir docs/：公开仓库的 checkout 本来没有 docs/，
    # 一旦凭空造出一个空的 docs/，下游 verify_docs.py 的「没有 docs 就 SKIP」
    # 判定会失效，13 条锚点正则全落空 → CI 直接红（真红过一次）。
    # 副本只在 docs/ 本来就存在的地方（开发机）才写。
    stamp = time.strftime("%Y%m%d-%H%M%S")
    workdir = BACKEND / "data" / "_parity" / stamp
    workdir.mkdir(parents=True, exist_ok=True)
    py_raw, ts_raw = workdir / "python-track.json", workdir / "ts-track.json"

    procs: list[subprocess.Popen[str]] = []
    try:
        if args.reuse:
            py = json.loads(py_raw.read_text(encoding="utf-8"))
            ts = json.loads(ts_raw.read_text(encoding="utf-8"))
        else:
            py_db, ts_db = workdir / "py.db", workdir / "ts.db"
            print(f"[1/5] 造两份种子数据库：{py_db.name} / {ts_db.name}")
            prepare_db(py_db)
            prepare_db(ts_db)

            py_port, ts_port = free_port(), free_port()
            print(f"[2/5] 起两个服务实例：py:{py_port} ts:{ts_port}")
            procs.append(start_service(py_db, py_port))
            procs.append(start_service(ts_db, ts_port))
            wait_ready(py_port)
            wait_ready(ts_port)

            print("[3/5] 登录 + 建会话（两轨各一份）")
            py_token, py_sid = login_and_session(py_port, "双轨对拍 · Python 轨")
            ts_token, ts_sid = login_and_session(ts_port, "双轨对拍 · TS 轨")

            print(f"[4/5] 跑剧本（{len(script)} 步）：Python 轨")
            py = run_python_track(py_port, py_token, py_sid, script)
            py_raw.write_text(json.dumps(py, ensure_ascii=False, indent=2), encoding="utf-8")

            print(f"      跑剧本（{len(script)} 步）：TS/Pi 轨")
            ts = run_ts_track(ts_port, ts_token, ts_raw)
            # TS 轨的 session 由 parity.ts 自己创建，这里补记以便取证
            ts.setdefault("session_id", ts_sid)

        print("[5/5] 比对")
        diffs = compare(py, ts)

        # 血缘哈希：两条轨各自实现 sha256(json(...))，输入固定时结果必须逐字节相等。
        # 这是「压缩前的原话没被改写」这条承诺在 TS 侧能举证的前提 —— 算出来的
        # 哈希不一样，就说明有一边把内容性字段算进了哈希之外的东西。
        from app.sessions.tree import _entry_hash  # noqa: PLC0415  仅在比对时需要

        probe = (ts.get("hash_probe") or {}).get("input") or {}
        py_hash = (
            _entry_hash(
                role=probe["role"], content=probe["content"], tool_calls=None,
                card=probe.get("card"), entry_type=probe["entry_type"],
                created=probe["created_at"],
            )
            if probe else None
        )
        ts_hash = (ts.get("hash_probe") or {}).get("hash")
        hash_consistent = bool(py_hash) and py_hash == ts_hash
        if not hash_consistent:
            diffs.append({
                "id": "hash_probe", "field": "content_hash",
                "python": py_hash, "ts": ts_hash,
            })

        projection = ts.get("session_projection") or {}
        if projection and not projection.get("ok"):
            diffs.append({
                "id": "session_projection", "field": "missing_fields",
                "python": "契约字段齐备", "ts": projection.get("missing_fields"),
            })

        report = {
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "golden_version": golden.get("version"),
            "contract_version": ts.get("contract_version"),
            "steps": len(script),
            "passed": not diffs,
            "diff_count": len(diffs),
            "diffs": diffs,
            "hash_probe": {
                "consistent": hash_consistent,
                "python": py_hash,
                "ts": ts_hash,
                "input": probe,
            },
            "session_projection": projection,
            "tracks": {
                "python": {
                    "session_id": py.get("session_id"),
                    "variables": py.get("variables"),
                    "statuses": [s.get("status") for s in py["steps"]],
                },
                "ts_pi": {
                    "session_id": ts.get("session_id"),
                    "skills_loaded": ts.get("skills_loaded"),
                    "tools_registered": ts.get("tools_registered"),
                    "variables": ts.get("variables"),
                    "statuses": [s.get("status") for s in ts["steps"]],
                },
            },
            "workdir": str(workdir),
        }
        stamped = EVIDENCE / f"twin-parity-{stamp}.json"
        payload = json.dumps(report, ensure_ascii=False, indent=2)
        RESULT.write_text(payload, encoding="utf-8")
        if EVIDENCE.is_dir():
            stamped.write_text(payload, encoding="utf-8")
            (EVIDENCE / "twin-parity-latest.json").write_text(payload, encoding="utf-8")
        print("证据：" + str(RESULT) + ("" if EVIDENCE.is_dir() else "（docs/ 不存在，未写副本）"))

        print(f"\n步骤 {report['steps']} 条，差异 {report['diff_count']} 处")
        for diff in diffs[:12]:
            print(f"  [{diff['id']}] {diff['field']}: python={diff['python']!r} ts={diff['ts']!r}")
        return 0 if not diffs else 1
    finally:
        for proc in procs:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
        if not args.keep and not args.reuse:
            # 只清理数据库与临时记录，保留目录本身（排查时能看出跑过哪几轮）。
            # Windows 上服务进程退出后句柄释放有延迟，删不掉不算失败 —— 文件已在
            # data/ 下被 gitignore，留着不影响任何结论。
            for name in ("py.db", "ts.db", "py.db-wal", "py.db-shm", "ts.db-wal", "ts.db-shm"):
                target = workdir / name
                if target.exists():
                    try:
                        target.unlink()
                    except OSError:
                        pass


if __name__ == "__main__":
    raise SystemExit(main())
