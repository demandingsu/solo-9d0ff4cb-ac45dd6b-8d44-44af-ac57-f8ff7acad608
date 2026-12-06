"""排程算法单测：正确性 + 换版次数最优性（与全排列穷举对比）。"""
import itertools

from printshop.scheduler import (
    is_prefixed,
    parse_seq,
    plan_batches,
    remaining_queues,
    total_plate_changes,
)


def simulate(paper_queues, order, current_plate=None):
    """按给定的逐纸印刷顺序模拟，返回所需换版次数；非法顺序返回 None。

    换版口径与排程器一致：首版若与印台当前色版相同则不换版。
    """
    queues = {p: list(q) for p, q in paper_queues.items()}
    current = current_plate or None
    changes = 0
    for paper_no in order:
        if not queues[paper_no]:
            return None
        plate = queues[paper_no].pop(0)
        if plate != current:
            changes += 1
            current = plate
    if any(queues.values()):
        return None
    return changes


def best_brute_force(paper_queues, current_plate=None):
    """穷举所有逐纸印刷顺序，取最少换版次数。"""
    expanded = []
    for p, q in paper_queues.items():
        expanded.extend([p] * len(q))
    best = None
    for order in set(itertools.permutations(expanded)):
        r = simulate(
            {p: list(q) for p, q in paper_queues.items()},
            order,
            current_plate,
        )
        if r is not None and (best is None or r < best):
            best = r
    return best


def check_plan(paper_queues, current_plate):
    """排程结果必须：每批同色版、按序推进、且换版次数不劣于穷举最优。"""
    batches = plan_batches(paper_queues, current_plate)

    # 1. 每批同色版
    for b in batches:
        assert b["papers"], "出现空批次"
        assert len({b["plate"]}) == 1

    # 2. 按序推进，所有纸恰好印完
    progress = {p: 0 for p in paper_queues}
    for b in batches:
        for p in b["papers"]:
            assert progress[p] < len(paper_queues[p]), f"{p} 被多印"
            assert paper_queues[p][progress[p]] == b["plate"], (
                f"{p} 版序被打乱"
            )
            progress[p] += 1
    assert progress == {p: len(q) for p, q in paper_queues.items()}

    # 3. 换版次数最优（与穷举对比，同一印台当前色版口径）
    got = total_plate_changes(batches, current_plate)
    brute = best_brute_force(paper_queues, current_plate)
    assert got == brute, (paper_queues, current_plate, got, brute)
    return batches


def test_parse_and_prefix():
    assert parse_seq(" 青, 品 ,黄,") == ["青", "品", "黄"]
    assert is_prefixed(["青", "品", "黄"], ["青"])
    assert is_prefixed(["青", "品", "黄"], [])
    assert not is_prefixed(["青", "品", "黄"], ["品"])
    assert remaining_queues(["青", "品"], ["青"]) == ["品"]
    assert remaining_queues(["青", "品"], ["品"]) is None
    assert remaining_queues(["青", "品"], ["青", "品"]) == []


def test_current_plate_saves_a_change():
    queues = {"p1": ["青", "品"], "p2": ["品", "黄"]}
    b0 = plan_batches(queues, "青")
    assert b0[0]["plate"] == "青"
    assert total_plate_changes(b0, "青") == 2  # 青 -> 品 -> 黄
    b1 = plan_batches(queues, "")
    assert total_plate_changes(b1, "") == 3


def test_grouping_same_heads_into_one_batch():
    queues = {"p1": ["青", "黄"], "p2": ["青", "黑"], "p3": ["青"]}
    batches = plan_batches(queues, "")
    assert batches[0] == {"plate": "青", "papers": ["p1", "p2", "p3"]}


def test_optimality_exhaustive_small_cases():
    cases = [
        {"p1": ["A", "B"], "p2": ["B", "A"]},
        {"p1": ["A", "B", "A"], "p2": ["B", "A"]},
        {"p1": ["A", "B"], "p2": ["A", "C"], "p3": ["B", "C"]},
        {"p1": ["A", "A", "B"], "p2": ["B", "B", "A"]},
        {"p1": ["A"], "p2": ["B"], "p3": ["A", "B"]},
    ]
    for q in cases:
        for cur in ("", "A", "B", "C"):
            check_plan(q, cur)


def test_empty_and_single():
    assert plan_batches({}, "青") == []
    batches = plan_batches({"p1": ["青"]}, "青")
    assert batches == [{"plate": "青", "papers": ["p1"]}]
    assert total_plate_changes(batches, "青") == 0
