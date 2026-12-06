"""叠裁算法单测：0.1mm 刻度解析、贴边语义、共用裁位最优性（含全网格穷举对照）。"""
import random

import pytest

from printshop.cutting import (
    CutValidationError,
    Rect,
    best_shared_cut,
    contains_rect,
    context_fingerprint,
    format_mm,
    interiors_overlap,
    parse_mm,
    placement_feasible,
)


# ---------------------------------------------------------------- 刻度解析

def test_parse_mm_tenths():
    assert parse_mm("1200") == 12000
    assert parse_mm("1200.0") == 12000
    assert parse_mm("12.5") == 125
    assert parse_mm(".5") == 5
    assert parse_mm("  300.2 ") == 3002
    assert format_mm(200) == "20.0"
    assert format_mm(5) == "0.5"
    assert format_mm(12000) == "1200.0"


@pytest.mark.parametrize("bad", ["", "   ", "12.55", "abc", "-1", "1.2.3", "１２"])
def test_parse_mm_rejects_bad_scale(bad):
    with pytest.raises(CutValidationError):
        parse_mm(bad, "测试尺寸")


def test_parse_mm_zero_rules():
    assert parse_mm("0", allow_zero=True) == 0
    with pytest.raises(CutValidationError):
        parse_mm("0", allow_zero=False)
    with pytest.raises(CutValidationError):
        parse_mm("0.0", allow_zero=False)


# ---------------------------------------------------------------- 几何语义

def test_edge_touch_is_not_area_overlap():
    frame = Rect(0, 0, 100, 100)
    # 瑕疵左边 == 成品框右边：贴边，允许
    assert not interiors_overlap(frame, Rect(100, 0, 10, 100))
    # 瑕疵上边 == 成品框下边：贴边，允许
    assert not interiors_overlap(frame, Rect(0, 100, 100, 10))
    # 仅共点
    assert not interiors_overlap(frame, Rect(100, 100, 10, 10))
    # 深入一个刻度：有面积重叠
    assert interiors_overlap(frame, Rect(99, 0, 10, 100))
    assert interiors_overlap(frame, Rect(0, 99, 100, 10))


def test_contains_allows_shared_edges():
    outer = Rect(0, 0, 2000, 1500)
    inner = Rect(200, 100, 1800, 1400)  # 右边/下边与外框重合
    assert contains_rect(outer, inner)
    assert not contains_rect(Rect(0, 0, 10, 10), Rect(9, 0, 2, 2))


def test_placement_requires_frame_inside_paper():
    art = Rect(0, 0, 10, 10)
    assert placement_feasible(100, 100, 50, 50, art, [], 0, 0)
    assert not placement_feasible(100, 100, 50, 50, art, [], 51, 0)  # 右出界
    assert not placement_feasible(100, 100, 50, 50, art, [], 0, 51)  # 下出界
    # 裁位恰在右下角、成品框贴纸边；图文框放在该框内即合法
    art_corner = Rect(50, 50, 10, 10)
    assert placement_feasible(100, 100, 50, 50, art_corner, [], 50, 50)


# ---------------------------------------------------------------- 手工场景

def _web_trial_sheets():
    """与网页试跑同构的 4 张纸（单位：0.1mm 刻度）。

    纸面 300.0×200.0mm，成品 200.0×150.0mm；
    p1/p2/p3 的图文框右缘都在 2200、下缘都在 1600，
    共同可行裁位的字典序最小点为 (200,100) = (20.0mm, 10.0mm)；
    p1/p2 各有一处与该裁位贴边的瑕疵；p4 图文框宽 250mm > 成品宽 200mm，
    永远无法入选。
    """
    return [
        {"paper_no": "p1", "art": Rect(1000, 700, 1200, 900),
         "defects": [Rect(0, 100, 200, 200)]},   # 右缘 x=200 与裁位框左边贴边
        {"paper_no": "p2", "art": Rect(1200, 800, 1000, 800),
         "defects": [Rect(1200, 0, 400, 100)]},  # 下缘 y=100 与裁位框上边贴边
        {"paper_no": "p3", "art": Rect(800, 600, 1400, 1000), "defects": []},
        {"paper_no": "p4", "art": Rect(0, 0, 2500, 1000), "defects": []},
    ]


def test_shared_cut_crafted_scenario():
    sheets = _web_trial_sheets()
    best = best_shared_cut(3000, 2000, 2000, 1500, sheets)
    assert best is not None
    assert (best["x"], best["y"]) == (200, 100)
    assert best["count"] == 3
    assert best["papers"] == ["p1", "p2", "p3"]

    # 该裁位下三张确实可行，且瑕疵只是贴边
    for p in sheets[:3]:
        assert placement_feasible(
            3000, 2000, 2000, 1500, p["art"], p["defects"], 200, 100
        )
    # p4 任何裁位都不可能（图文框比成品框宽）
    assert best_shared_cut(3000, 2000, 2000, 1500, [sheets[3]]) is None


def test_no_candidate_returns_none():
    assert best_shared_cut(100, 100, 50, 50, []) is None
    sheets = [{"paper_no": "p1", "art": Rect(0, 0, 999, 1), "defects": []}]
    assert best_shared_cut(100, 100, 50, 50, sheets) is None


def test_paper_max_dimension_guard():
    with pytest.raises(CutValidationError):
        best_shared_cut(12001, 1000, 100, 100, [])
    with pytest.raises(CutValidationError):
        best_shared_cut(1000, 12001, 100, 100, [])
    # 恰好 1200mm 合法
    best = best_shared_cut(12000, 12000, 1000, 1000,
                           [{"paper_no": "p1", "art": Rect(0, 0, 100, 100),
                             "defects": []}])
    assert best["count"] == 1


def test_finish_larger_than_paper_rejected():
    with pytest.raises(CutValidationError):
        best_shared_cut(100, 100, 101, 50, [])


# ---------------------------------------------------------------- 穷举对照

def brute_force_best(pw, ph, fw, fh, sheets):
    """逐刻度枚举全部裁位；并列按 y、x 升序取首个（与实现同口径）。"""
    best = None  # (count, x, y, papers)
    for y in range(0, ph - fh + 1):
        for x in range(0, pw - fw + 1):
            selected = []
            for s in sheets:
                if placement_feasible(
                    pw, ph, fw, fh, s["art"], s.get("defects", []), x, y
                ):
                    selected.append(s["paper_no"])
            if selected and (best is None or len(selected) > best[0]):
                best = (len(selected), x, y, selected)
    return best


def random_rect(rng, pw, ph):
    w = rng.randint(1, max(2, min(25, pw)))
    h = rng.randint(1, max(2, min(25, ph)))
    x = rng.randint(0, pw - w)
    y = rng.randint(0, ph - h)
    return Rect(x, y, w, h)


@pytest.mark.parametrize("seed", range(120))
def test_optimizer_matches_exhaustive_grid(seed):
    rng = random.Random(seed)
    pw = rng.randint(20, 55)
    ph = rng.randint(20, 55)
    fw = rng.randint(5, min(25, pw))
    fh = rng.randint(5, min(25, ph))
    n = rng.randint(1, 5)
    sheets = []
    for i in range(n):
        defects = [random_rect(rng, pw, ph) for _ in range(rng.randint(0, 2))]
        sheets.append({
            "paper_no": f"p{i+1}",
            "art": random_rect(rng, pw, ph),
            "defects": defects,
        })

    got = best_shared_cut(pw, ph, fw, fh, sheets)
    want = brute_force_best(pw, ph, fw, fh, sheets)

    if want is None:
        assert got is None, (seed, got)
        return
    assert got is not None
    assert (got["count"], got["y"], got["x"]) == (want[0], want[2], want[1]), (
        seed, got, want
    )
    assert got["papers"] == want[3]
    # 返回点本身必须真的可行
    for p in got["papers"]:
        s = next(s for s in sheets if s["paper_no"] == p)
        assert placement_feasible(pw, ph, fw, fh, s["art"], s["defects"],
                                  got["x"], got["y"])


def test_fingerprint_changes_with_context():
    dims = (3000, 2000, 2000, 1500)
    ctx = [{"no": "p1", "st": "done", "cl": "available",
            "a": [100, 100, 200, 200], "d": []}]
    fp1 = context_fingerprint(dims, ctx)
    assert len(fp1) == 16
    assert context_fingerprint(dims, ctx) == fp1
    assert context_fingerprint((3000, 2000, 1999, 1500), ctx) != fp1  # 尺寸变
    ctx2 = [dict(ctx[0], a=[101, 100, 200, 200])]                     # 标注变
    assert context_fingerprint(dims, ctx2) != fp1
    ctx3 = [dict(ctx[0], cl="claimed")]                                # 领纸状态变
    assert context_fingerprint(dims, ctx3) != fp1
