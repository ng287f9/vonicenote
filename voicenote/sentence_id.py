"""逐句判断说话人：先手工校对前面若干句的发言人，再用这些句子的声纹，去判断其余句子是谁说的。

这里只放“怎么下结论”的规则（纯 Python，不依赖模型）。算声纹、算相似度在 pipeline.sentence_scores。
"""
MIN_SECONDS = 1.0         # 短于这个时长的句子（“嗯”“对”）声纹不可靠，不判断
DEFAULT_THRESHOLD = 0.5   # 和最像的那位说话人的相似度至少这么高，才改
DEFAULT_MARGIN = 0.05     # 最像的和第二像的至少差这么多，否则算“拿不准”，不改


def decide(scores: dict, threshold: float, margin: float):
    """scores: {说话人: 相似度}。返回 (说话人, 相似度, 与第二名的差距)；拿不准返回 None"""
    if not scores:
        return None
    ranked = sorted(scores.items(), key=lambda kv: -kv[1])
    best_spk, best = ranked[0]
    gap = best - ranked[1][1] if len(ranked) > 1 else best
    if best < threshold or gap < margin:
        return None
    return best_spk, best, gap


def plan(utts: list, scores: dict, short: set, threshold: float, margin: float) -> dict:
    """utts: 当前所有句子；scores: {句子序号: {说话人: 相似度}}（只含需要判断的句子）。
    返回 {"changes": [...], "same": n, "uncertain": [...]}"""
    changes, same, uncertain = [], 0, []
    for i, sc in scores.items():
        if i in short:
            continue
        verdict = decide(sc, threshold, margin)
        if verdict is None:
            uncertain.append(i)
        elif verdict[0] == utts[i]["speaker"]:
            same += 1
        else:
            changes.append({"index": i, "from": utts[i]["speaker"], "to": verdict[0],
                            "score": round(verdict[1], 3), "gap": round(verdict[2], 3)})
    return {"changes": changes, "same": same, "uncertain": sorted(uncertain)}
