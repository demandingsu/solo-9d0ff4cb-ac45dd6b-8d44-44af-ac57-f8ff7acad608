"""叠裁（共享裁位）算法与 0.1 毫米刻度工具。

业务场景
--------
印完的海报叠齐后一次裁成同样大小的成品框。所有纸共用**同一个**成品框
（宽 ``fw`` × 高 ``fh``，单位均为 0.1 毫米整数），框在纸面坐标系中的位置
``(x, y)`` 对整叠纸相同（即「共用裁位」）。

每张已印完的纸标注：
- 一个必须保住的矩形图文框 ``art``；
- 最多两个矩形瑕疵 ``defects``。

可行裁位必须同时满足：

1. 成品框完全在纸面内：``0 <= x``、``x + fw <= pw``、``y`` 同理；
2. 成品框包住该纸的图文框（允许重合边）；
3. 成品框与每个瑕疵**没有面积重叠**——只允许贴边（共边/共点不算面积重叠）。

目标：在全部「已标注、未领走」的纸中，选一个共用裁位，使可行纸数最多；
并列时取最靠上、再最靠左的裁位（确定性结果）。

搜索空间是 0.1mm 整数网格，纸面最大 1200mm → 单边最多 12000 格，
不能逐点暴力。注意每张纸的可行裁位集合是「图文框约束矩形」减去至多两个
瑕疵造成的禁放矩形，成员关系只在若干整数边界处变化；把所有 x/y 边界
坐标压缩成网格单元，每个单元内可行纸数恒定，只需评估每个单元的左上
代表点即可得到全局最优。
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

TENTHS_PER_MM = 10
PAPER_MAX_MM = 1200
PAPER_MAX_TENTHS = PAPER_MAX_MM * TENTHS_PER_MM  # 12000
MAX_DEFECTS = 2

_MM_RE = re.compile(r"^[0-9]+(?:\.[0-9]{0,1})?$|^\.[0-9]$")


class CutValidationError(ValueError):
    """表单尺寸/坐标不合法（消息可直接 flash 给师傅）。"""


# ---------------------------------------------------------------------------
# 0.1 毫米刻度解析与格式化
# ---------------------------------------------------------------------------

def parse_mm(raw: Any, field: str = "尺寸", *, allow_zero: bool = True) -> int:
    """把毫米字符串解析为 0.1 毫米整数（第十位小数）。

    只接受整数毫米或至多一位小数（严格按 0.1mm 刻度），例如 ``"1200"`` →
    12000、``"12.5"`` → 125、``".5"`` → 5。空串/多位小数/负数/非数字拒收。
    """
    if raw is None:
        raise CutValidationError(f"{field}不能为空。")
    text = str(raw).strip()
    if not text:
        raise CutValidationError(f"{field}不能为空。")
    if not _MM_RE.match(text):
        raise CutValidationError(
            f"{field}「{raw}」不符合 0.1 毫米刻度：请填毫米数，最多一位小数"
            "（如 1200 或 120.5）。"
        )
    if "." in text:
        whole, frac = text.split(".", 1)
        tenths = int(whole or "0") * 10 + int(frac.ljust(1, "0"))
    else:
        tenths = int(text) * TENTHS_PER_MM
    if tenths < 0 or (tenths == 0 and not allow_zero):
        if tenths == 0 and not allow_zero:
            raise CutValidationError(f"{field}必须大于 0。")
        raise CutValidationError(f"{field}不能为负数。")
    return tenths


def format_mm(tenths: int | None) -> str:
    """0.1 毫米整数 → 页面显示字符串（始终带一位小数），如 200 → '20.0'。"""
    if tenths is None:
        return ""
    return f"{int(tenths) // TENTHS_PER_MM}.{int(tenths) % TENTHS_PER_MM}"


def mm_pair(tenths_x: int, tenths_y: int) -> str:
    return f"({format_mm(tenths_x)}, {format_mm(tenths_y)}) mm"


# ---------------------------------------------------------------------------
# 矩形几何（坐标单位均为 0.1mm 整数；矩形用左上角 + 宽高表示）
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Rect:
    x: int
    y: int
    w: int
    h: int

    @property
    def x2(self) -> int:
        return self.x + self.w

    @property
    def y2(self) -> int:
        return self.y + self.h

    def as_tuple(self) -> tuple[int, int, int, int]:
        return (self.x, self.y, self.w, self.h)

    def mm_dict(self) -> dict[str, str]:
        return {
            "x": format_mm(self.x),
            "y": format_mm(self.y),
            "w": format_mm(self.w),
            "h": format_mm(self.h),
        }


def interiors_overlap(a: Rect, b: Rect) -> bool:
    """两个闭矩形是否有**面积**重叠。

    仅共边（如 ``a.x2 == b.x``）或仅共点时重叠长度为 0，返回 False，
    即业务上允许的「贴边」。
    """
    return (
        max(a.x, b.x) < min(a.x2, b.x2)
        and max(a.y, b.y) < min(a.y2, b.y2)
    )


def contains_rect(outer: Rect, inner: Rect) -> bool:
    """outer 是否完整包住 inner（边重合也算包住）。"""
    return (
        outer.x <= inner.x
        and inner.x2 <= outer.x2
        and outer.y <= inner.y
        and inner.y2 <= outer.y2
    )


def frame_within_paper(pw: int, ph: int, frame: Rect) -> bool:
    return (
        frame.x >= 0
        and frame.y >= 0
        and frame.x2 <= pw
        and frame.y2 <= ph
    )


def placement_feasible(
    pw: int,
    ph: int,
    fw: int,
    fh: int,
    art: Rect,
    defects: Sequence[Rect],
    x: int,
    y: int,
) -> bool:
    """判定共用裁位 (x, y) 对单张纸是否可行。"""
    frame = Rect(x, y, fw, fh)
    if not frame_within_paper(pw, ph, frame):
        return False
    if not contains_rect(frame, art):
        return False
    for defect in defects:
        if interiors_overlap(frame, defect):
            return False
    return True


# ---------------------------------------------------------------------------
# 共用裁位优化
# ---------------------------------------------------------------------------

def _axis_representatives(edges: Iterable[int], limit: int) -> list[int]:
    """把半开区间边界压缩成域内代表坐标。

    所有约束区间都是整数端点的半开区间；相邻边界之间的整数点成员关系恒定，
    每个单元的左上整数点就是落在 ``[0, limit]`` 内的边界坐标本身。
    """
    return sorted({e for e in edges if 0 <= e <= limit})


def best_shared_cut(
    pw: int,
    ph: int,
    fw: int,
    fh: int,
    sheets: Sequence[dict[str, Any]],
) -> dict[str, Any] | None:
    """求能同时裁最多张的共用裁位。

    参数
    -----
    pw, ph : 纸面宽高（0.1mm 整数，<= PAPER_MAX_TENTHS）
    fw, fh : 成品框宽高（0.1mm 整数，须 <= pw/ph）
    sheets : 候选纸列表，每项::

        {"paper_no": str, "art": Rect, "defects": [Rect, ...]}

    返回
    -----
    ``{"x", "y", "count", "papers": [纸号, ...按传入顺序]}``；
    没有任何一张纸可行（含候选为空）时返回 ``None``。
    并列最优取 y 最小、再 x 最小的裁位。
    """
    if fw <= 0 or fh <= 0 or pw <= 0 or ph <= 0:
        raise CutValidationError("纸面与成品宽高必须为正数。")
    if fw > pw or fh > ph:
        raise CutValidationError("成品框宽高不能超过纸面宽高（成品框须在纸内）。")
    if pw > PAPER_MAX_TENTHS or ph > PAPER_MAX_TENTHS:
        raise CutValidationError(
            f"纸面宽高各支持到 {PAPER_MAX_MM} 毫米（"
            f"{PAPER_MAX_TENTHS} 个 0.1 毫米刻度）。"
        )

    domain_x_max = pw - fw  # 裁位 x 的最大合法整数刻度
    domain_y_max = ph - fh

    x_edges: set[int] = {0, domain_x_max + 1}
    y_edges: set[int] = {0, domain_y_max + 1}

    for sheet in sheets:
        art: Rect = sheet["art"]
        # 图文框包含约束给出的裁位区间（闭整数区间 → 半开边）：
        #   x ∈ [art.x + art.w - fw, art.x]
        x_edges.add(art.x + art.w - fw)
        x_edges.add(art.x + 1)
        y_edges.add(art.y + art.h - fh)
        y_edges.add(art.y + 1)

        for defect in sheet.get("defects", []):
            # 与瑕疵有正面积重叠的裁位区间：
            #   x ∈ [defect.x - fw + 1, defect.x + defect.w - 1]
            # 转半开边为 [defect.x - fw + 1, defect.x + defect.w)
            x_edges.add(defect.x - fw + 1)
            x_edges.add(defect.x + defect.w)
            y_edges.add(defect.y - fh + 1)
            y_edges.add(defect.y + defect.h)

    xs = _axis_representatives(x_edges, domain_x_max)
    ys = _axis_representatives(y_edges, domain_y_max)

    best_x = best_y = None
    best_papers: list[str] = []
    best_count = 0

    # y 外层、x 内层升序：首次达到最大计数的代表点即字典序最小最优裁位。
    for y in ys:
        for x in xs:
            selected = []
            for sheet in sheets:
                if placement_feasible(
                    pw, ph, fw, fh,
                    sheet["art"], sheet.get("defects", []), x, y,
                ):
                    selected.append(sheet["paper_no"])
            if len(selected) > best_count:
                best_count = len(selected)
                best_x, best_y = x, y
                best_papers = selected

    if best_count == 0:
        return None
    return {
        "x": best_x,
        "y": best_y,
        "count": best_count,
        "papers": best_papers,
    }


def evaluate_cut(
    pw: int,
    ph: int,
    fw: int,
    fh: int,
    sheets: Sequence[dict[str, Any]],
    x: int,
    y: int,
) -> dict[str, Any]:
    """评估指定共用裁位下每张纸是否入选（供出单快照/页面展示）。"""
    per_sheet = []
    selected = []
    for sheet in sheets:
        ok = placement_feasible(
            pw, ph, fw, fh,
            sheet["art"], sheet.get("defects", []), x, y,
        )
        per_sheet.append(
            {
                "paper_no": sheet["paper_no"],
                "feasible": ok,
                "art": sheet["art"].as_tuple(),
                "defects": [d.as_tuple() for d in sheet.get("defects", [])],
            }
        )
        if ok:
            selected.append(sheet["paper_no"])
    return {"x": x, "y": y, "count": len(selected),
            "papers": selected, "per_sheet": per_sheet}


# ---------------------------------------------------------------------------
# 上下文指纹：尺寸 / 候选纸 / 标注任何变化都会改变指纹，用于退回旧单
# ---------------------------------------------------------------------------

def context_fingerprint(dims: Sequence[int], context_sheets: Sequence[dict[str, Any]]) -> str:
    """对裁切上下文做稳定哈希。

    ``dims`` = ``(pw, ph, fw, fh)``（0.1mm 整数）；
    ``context_sheets`` 为可 JSON 序列化的候选/相关纸状态快照
    （纸号、印刷状态、领纸状态、图文框、瑕疵）。
    """
    payload = json.dumps(
        {"dims": list(dims), "sheets": list(context_sheets)},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def rect_canonical(rect: Rect | None) -> list[int] | None:
    return list(rect.as_tuple()) if rect is not None else None
