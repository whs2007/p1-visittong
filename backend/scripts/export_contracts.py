"""把 Python 侧的 Tool / Skill 定义导出成跨栈契约文件。

为什么要导出而不是让 TS 侧各写一份：
- 双轨的「一致性」如果靠两份手写定义，那测的只是「人有没有写错」，不是架构一致性；
- 单一真源 + 导出物，才让「同一份 Skill 定义被两个 runtime 消费」这句话站得住；
- 导出物进 git（`contracts/tools.json` / `contracts/skills.json`），
  TS 侧不 import Python、也不需要 Python 环境就能启动（离线演示档）。

用法：
    python scripts/export_contracts.py            # 写入 contracts/
    python scripts/export_contracts.py --check    # 只比对，不写；不一致时退出码 1
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

CONTRACT_VERSION = "0.2.0"
OUT_DIR = ROOT / "contracts"


def _load_registry() -> Any:
    import app.skills.tools as _tools  # noqa: F401  装饰器副作用：注册 10 个内置工具
    from app.skills.registry import registry

    return registry


def build_tools() -> list[dict[str, Any]]:
    """按 `contracts/tool.schema.json` 的字段形状导出，不留 Python 专有对象。"""
    registry = _load_registry()
    tools = []
    for spec in registry.all():
        tools.append(
            {
                "name": spec.name,
                "label": spec.label,
                "description": spec.description,
                "parameters": spec.parameters,
                "risk": spec.risk,
                "scope": spec.scope,
                "roles": list(spec.roles),
                "skill": spec.skill,
                "enabled": spec.enabled,
                "slot_filling": spec.slot_filling,
                "card": spec.card,
            }
        )
    tools.sort(key=lambda item: item["name"])
    return tools


def build_skills() -> list[dict[str, Any]]:
    from app.skills.visit_skills import SKILLS

    registry = _load_registry()
    skills = []
    for spec in SKILLS.values():
        skills.append(
            {
                "name": spec.name,
                "label": spec.label,
                "description": spec.description,
                "prompt": spec.prompt,
                # 声明式白名单：只用于展示与提示词，不是执行期授权集合。
                "tools": list(spec.tools),
                # 执行期授权集合：以 registry 的 skill 归属为准（与 Python
                # `authorized_tool_names()` 同一口径）。两者曾经不一致
                # （transcribe_audio 归属 visit_log 但没写进声明），
                # 导出让 TS 侧拿授权集，避免它按声明集裁剪工具、行为对不上。
                "registered_tools": sorted(
                    t.name for t in registry.all() if t.skill == spec.name and t.enabled
                ),
                "card": spec.card,
                "status": "PROD",
            }
        )
    skills.sort(key=lambda item: item["name"])
    return skills


def build_payload() -> dict[str, Any]:
    tools = build_tools()
    skills = build_skills()
    return {
        "contract_version": CONTRACT_VERSION,
        "generated_by": "backend/scripts/export_contracts.py",
        "note": (
            "跨栈单一真源。TS 侧只读这两个文件，不 import Python。"
            "改动后必须重跑 `--check`，双轨对拍会校验两边消费的是同一版本。"
        ),
        "tools": tools,
        "skills": skills,
        "counts": {"tools": len(tools), "skills": len(skills)},
    }


def _dump(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2, sort_keys=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="只检查导出物是否与代码一致")
    ap.add_argument("--out", default=str(OUT_DIR))
    args = ap.parse_args(argv)

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    payload = build_payload()

    files = {
        "tools.json": {"contract_version": payload["contract_version"],
                       "tools": payload["tools"]},
        "skills.json": {"contract_version": payload["contract_version"],
                        "skills": payload["skills"]},
    }

    drift: list[str] = []
    for name, data in files.items():
        target = out_dir / name
        text = _dump(data)
        if args.check:
            current = target.read_text(encoding="utf-8") if target.is_file() else ""
            if json.loads(current or "{}") != json.loads(text):
                drift.append(name)
        else:
            target.write_text(text, encoding="utf-8")

    counts = payload["counts"]
    print(f"tools={counts['tools']} skills={counts['skills']} version={CONTRACT_VERSION}")
    if args.check:
        if drift:
            print(f"契约漂移：{', '.join(drift)}（请重跑 export_contracts.py 并提交）")
            return 1
        print("契约与代码一致")
        return 0
    print(f"已写入 {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
