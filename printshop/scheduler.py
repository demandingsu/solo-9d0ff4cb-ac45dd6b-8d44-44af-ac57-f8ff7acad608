"""续印排程：用 Dijkstra 搜索换版次数最少的批次序列。

每张纸的应印版序视为一个队列，一批只能印同一种色版；
本批把所有「队首正好是该色版」的纸各推进一步。
换版代价 = 本批色版与当前装机色版不同（首版与印台当前色版一致则零换版）。
"""
import heapq


def parse_seq(raw):
    """'青,品,黄' -> ['青', '品', '黄']，空白项忽略。"""
    if raw is None:
        return []
    return [tok.strip() for tok in str(raw).split(",") if tok.strip()]


def is_prefixed(should_seq, printed_seq):
    """已印版序是否与应印版序开头一致（含一张未印的情况）。"""
    return should_seq[: len(printed_seq)] == printed_seq


def remaining_queues(should_seq, printed_seq):
    """已印前缀正确时，返回剩余待印队列；否则返回 None（错版，须重印）。"""
    if not is_prefixed(should_seq, printed_seq):
        return None
    return should_seq[len(printed_seq):]


def plan_batches(paper_queues, current_plate):
    """为仍有待印版序的纸排续印单。

    paper_queues: {paper_no: [剩余色版, ...]}（只含剩余非空的纸）
    current_plate: 印台当前实装色版（可为空字符串）
    返回: [{"plate": str, "papers": [paper_no, ...]}, ...]
    """
    paper_queues = {p: list(q) for p, q in paper_queues.items() if q}
    if not paper_queues:
        return []

    papers = sorted(paper_queues)
    # 状态用每张纸的已推进步数表示；起点全 0
    start = tuple(0 for _ in papers)
    targets = tuple(len(paper_queues[p]) for p in papers)

    # dist[state] = 到该状态为止的最少换版次数
    dist = {start: 0}
    prev = {}
    heap = [(0, 0, start)]  # (换版次数, 平局键, 状态)
    tie = 0
    best_final_cost = None

    while heap:
        cost, _, state = heapq.heappop(heap)
        if cost != dist[state]:
            continue
        if state == targets:
            best_final_cost = cost
            break

        heads = {}
        for idx, pos in enumerate(state):
            if pos < targets[idx]:
                heads.setdefault(paper_queues[papers[idx]][pos], []).append(idx)

        # 固定色版遍历顺序，保证结果稳定
        for plate in sorted(heads):
            idxs = heads[plate]
            nxt = list(state)
            for idx in idxs:
                nxt[idx] += 1
            nxt = tuple(nxt)
            new_cost = cost + (0 if plate == current_plate else 1)
            if new_cost < dist.get(nxt, 10**9):
                dist[nxt] = new_cost
                tie += 1
                prev[nxt] = (state, plate)
                heapq.heappush(heap, (new_cost, tie, nxt))

    if best_final_cost is None:  # 理论上不可达
        raise RuntimeError("排程失败：存在无法推进的纸")

    # 回溯重建批次，相邻同色版合并（搜索中不会出现，但稳妥起见合并一次）
    steps = []
    state = targets
    while state != start:
        old_state, plate = prev[state]
        batch_papers = [
            papers[idx]
            for idx in range(len(papers))
            if state[idx] == old_state[idx] + 1
        ]
        steps.append((plate, sorted(batch_papers)))
        state = old_state
    steps.reverse()

    batches = []
    for plate, batch_papers in steps:
        if batches and batches[-1]["plate"] == plate:
            batches[-1]["papers"].extend(batch_papers)
            batches[-1]["papers"].sort()
        else:
            batches.append({"plate": plate, "papers": list(batch_papers)})
    return batches


def total_plate_changes(batches, current_plate):
    """统计续印单的换版总次数。"""
    changes = 0
    plate = current_plate
    for b in batches:
        if b["plate"] != plate:
            changes += 1
            plate = b["plate"]
    return changes
