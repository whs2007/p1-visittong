"""定位判定单一真源：策略引擎与签到工具必须用同一套距离。

为什么单独抽一个模块（docs/18 补强后的审计发现）：

原实现有两套距离——
- `policy/engine.py` 只读 `args["distance_m"]`（客户端声明值）；
- `skills/tools.py:checkin` 改成按门店坐标 + 设备坐标算服务端距离。

两套并存时会出现「策略按 320 米放行、工具算出 1500 米」的裂缝：500~2000 米
审批带在服务端距离下被绕过。审计口径里这比"没做定位"更糟——因为系统对外
宣称校验过。

本模块只做一件事：给定门店与本次上报，回答「距离多少、来源是什么、能不能
作为判定依据」。策略层和工具层都调它，任何一侧改规则都会同时影响另一侧。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.adapters import poi

#: 距离来源。server = 按门店坐标在服务端算出来的；client = 客户端自报；
#: unknown = 既没有可用坐标也没有自报值，不能作为放行依据。
SOURCE_SERVER = "server"
SOURCE_CLIENT = "client"
SOURCE_UNKNOWN = "unknown"


@dataclass(frozen=True)
class GeoReading:
    """一次定位判定结果。`distance_m` 为 None 表示没有可用定位。"""

    distance_m: int | None
    source: str
    lng: float | None = None
    lat: float | None = None

    @property
    def verifiable(self) -> bool:
        """只有服务端算出来的距离才算"校验过"。"""
        return self.source == SOURCE_SERVER and self.distance_m is not None

    def as_dict(self) -> dict[str, Any]:
        return {
            "distance_m": self.distance_m,
            "distance_source": self.source,
            "lng": self.lng,
            "lat": self.lat,
        }


def _coord(value: Any, *, low: float, high: float) -> float | None:
    """把上报值转成合法坐标；非法值当作"没上报"，不抛异常也不静默取默认点。"""
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number < low or number > high:  # NaN / 越界
        return None
    return number


def device_coords(args: dict[str, Any]) -> tuple[float | None, float | None]:
    return (
        _coord(args.get("lng"), low=-180.0, high=180.0),
        _coord(args.get("lat"), low=-90.0, high=90.0),
    )


def resolve(store: dict[str, Any] | None, args: dict[str, Any]) -> GeoReading:
    """解析本次签到的距离。

    优先级：服务端（门店坐标 + 设备坐标都有）> 客户端自报 > 无。

    注意这里**没有**默认坐标。旧实现用 `args.get("lng") or 116.316` 兜底，
    等于把所有没传定位的人都放在北京中关村，还能标成 `server`——那是伪造
    校验结果，比降级更危险。
    """
    lng, lat = device_coords(args)
    if store and store.get("lng") is not None and store.get("lat") is not None and lng is not None and lat is not None:
        return GeoReading(poi.store_distance_m(store, lng, lat), SOURCE_SERVER, lng, lat)

    declared = args.get("distance_m")
    if isinstance(declared, bool):  # bool 是 int 的子类，显式排除
        declared = None
    if isinstance(declared, (int, float)) and declared >= 0:
        return GeoReading(int(declared), SOURCE_CLIENT, lng, lat)

    return GeoReading(None, SOURCE_UNKNOWN, lng, lat)


def band(distance_m: int, *, ok_m: int, approval_m: int) -> str:
    """距离分档：ok / approval / deny。策略层与工具层共用，避免两边阈值不一致。"""
    if distance_m > approval_m:
        return "deny"
    if distance_m > ok_m:
        return "approval"
    return "ok"
