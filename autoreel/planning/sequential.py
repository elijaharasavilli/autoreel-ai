"""Mode A: split the whole video into Part 1, Part 2, ... at the best natural points.

Uses dynamic programming to choose cut points that are both strong
(topic change, pause) and give parts close to the preferred length.
Cuts are only ever placed between sentences.
"""

from autoreel.planning.boundaries import starts_mid_thought
from autoreel.planning.scoring import PlanContext
from autoreel.planning.suspense import suspense_scores

WEAK_CUT_PENALTY = 0.8
SHORT_PENALTY = 3.0
CONTINUATION_PENALTY = 0.3


def _cut_quality(ctx: PlanContext, j: int, suspense) -> float:
    """How good it is to end a part after sentence j - 1 (the very end is always fine)."""
    if j == ctx.count:
        return 1.0
    if suspense:
        return 0.35 * ctx.strengths[j - 1] + 0.65 * suspense[j - 1].score
    return ctx.strengths[j - 1]


def _part_cost(ctx: PlanContext, i: int, duration: float, weights: tuple, weak_cut: float) -> float:
    """Cost of a part that starts at sentence i, lasts `duration` and ends at a cut this weak."""
    length_weight, continuation_penalty = weights
    rules = ctx.rules
    deviation = (duration - rules.preferred_seconds) / rules.preferred_seconds
    cost = length_weight * deviation * deviation + weak_cut  # same order as before: same sums
    if duration < rules.min_seconds:
        cost += SHORT_PENALTY * (rules.min_seconds - duration) / rules.min_seconds
    if i > 0 and starts_mid_thought(ctx.sentences[i].text):
        cost += continuation_penalty
    return cost


def _walk_back(previous: list[int], n: int) -> list[tuple[int, int]]:
    parts: list[tuple[int, int]] = []
    j = n
    while j > 0:
        i = previous[j]
        parts.append((i, j - 1))
        j = i
    return parts[::-1]


def plan_sequential(ctx: PlanContext, style: str = "topic") -> list[tuple[int, int]]:
    """Return (first, last) sentence index pairs covering every sentence in order.

    style="topic":    cut where the topic changes (calm, complete parts)
    style="suspense": cut right after cliffhangers, so viewers want the next part.
                      Part lengths vary more, because good cliffhangers come when
                      the story decides, not on a timer.
    """
    n = ctx.count
    if n == 0:
        return []
    suspense = suspense_scores(ctx.sentences, ctx.median_wps) if style == "suspense" else None
    weights = (0.5, 0.1) if suspense else (1.0, CONTINUATION_PENALTY)
    best = [float("inf")] * (n + 1)  # best[j] = lowest cost to cover sentences [0, j)
    previous = [-1] * (n + 1)
    best[0] = 0.0

    for j in range(1, n + 1):
        weak_cut = WEAK_CUT_PENALTY * (1 - _cut_quality(ctx, j, suspense))
        for i in range(j - 1, -1, -1):
            duration = ctx.span(i, j - 1)
            if duration > ctx.rules.max_seconds and j - i > 1:
                break  # going further back only makes the part longer
            if best[i] == float("inf"):
                continue
            cost = _part_cost(ctx, i, duration, weights, weak_cut)
            if best[i] + cost < best[j]:
                best[j] = best[i] + cost
                previous[j] = i
    return _walk_back(previous, n)
