"""Render verified paths from left to right, sharing only identical prefixes."""

from itertools import groupby
from PIL import ImageDraw
from maimai_image import canvas, text, cover, jacket, png, render_lock, pool, COLORS
from maimai_theme import WHITE, ACCENT, MUTED, MEAN, BAR
from combo import ERA, gains, pct, signature
from mai_calculator import rank


def trees(plan, index, detail=False):
    paths, short = plan.select(8 if detail else 5, shortest=not detail)
    if not paths:
        return []

    def keys(path):
        return tuple(signature(m, plan.named) for m in path)

    paths.sort(key=lambda path: (path == short, keys(path)))
    ids = {m.chart.id for path in paths for m in path if m.chart.id in plan.named}
    names = {
        s["chartId"]: song.get("imageName")
        for song in getattr(index, "songs", [])
        for s in song["sheets"]
        if s.get("chartId") in ids
    }
    unique = set(names.values())
    covers = dict(zip(unique, pool.map(cover, unique)))
    rows = [list(gains(plan.p, path)) for path in paths]
    depth = max(map(len, paths))
    if not depth:
        return []
    images = []
    for start in range(0, depth, 5):
        with render_lock:
            images.append(draw(plan, paths, short, rows, names, covers, start, depth, detail))
    return images


def draw(plan, paths, short, rows, names, covers, start, depth, detail):
    p = plan.p
    cols = min(5, depth - start)
    gap = 48
    stride = max(352, 1300 // cols)
    width = 390 + stride * cols
    height = 262 + 202 * len(rows)
    image = canvas(width, height)
    d = ImageDraw.Draw(image, "RGBA")

    def mid(j):
        return 295 + j * 202

    text(d, 40, 54, "딱코계산", 44, WHITE, bold=True)
    if p.handle:
        text(d, width - 40, 54, "@" + p.handle, 31, ACCENT, 540, "right", True)
    text(
        d, 42, 124, f"{p.current:,}  →  {plan.target:,}   (+{plan.target - p.current})", 34, WHITE, bold=True
    )
    labels = []
    if plan.final > plan.target:
        labels.append(f"초과 +{plan.final - plan.target}")
    if depth > 5:
        labels.append(f"{start + 1}–{start + cols} / {depth}단계")
    if plan.partial or detail and len(paths) < len(plan.paths):
        labels.append("확인된 경로 중 일부" if len(paths) < len(plan.paths) else "탐색 범위 제한")
    if labels:
        text(d, width - 40, 125, "   ·   ".join(labels), 23, MUTED, width - 690, "right")
    d.line((38, 168, width - 38, 168), fill="#63505c", width=2)

    def edge(x, y, x2, y2, color):
        bend = x + gap // 2
        d.line([(x, y), (bend, y), (bend, y2), (x2 - 4, y2)], fill=color, width=4)
        d.polygon([(x2 - 11, y2 - 7), (x2, y2), (x2 - 11, y2 + 7)], fill=color)

    def pill(x, y, value, color, label):
        d.rounded_rectangle(
            (x, y - 46, x + 138, y + 46), radius=18, fill=(34, 29, 40, 230), outline=color, width=2
        )
        text(d, x + 69, y - 19, label, 19, color, 126, "center", True)
        text(d, x + 69, y + 15, f"{value:,}", 29, WHITE, 128, "center", True)

    def card(x, y, m, delta, gray, fixed):
        c = m.chart
        color = MUTED if gray else MEAN if fixed else BAR
        right = x + stride - gap
        center = (x + right) // 2
        w = right - x - 28
        d.rounded_rectangle(
            (x, y - 86, right, y + 86),
            18,
            fill=(54, 55, 62, 235) if gray else (49, 40, 49, 235),
            outline=color,
            width=2,
        )
        if c.id in plan.named:
            jacket(image, covers.get(names.get(c.id)), x + 12, y - 72, 62)
            text(d, x + 86, y - 57, c.title, 24, WHITE, w - 74, bold=True)
            label = c.label.replace("ST ", "STD ")
            diff = c.label.split()[-1].lower().replace(":", "")
            text(
                d,
                x + 86,
                y - 24,
                f"{label} {c.level / 10:.1f}",
                20,
                MUTED if gray else COLORS.get(diff, ACCENT),
                w - 74,
                bold=True,
            )
            old = p.records.get(c.id, {}).get("achievement")
            before = pct(old) if old is not None else "미플레이"
            target = "AP" if m.ap else pct(m.score)
            text(d, center, y + 14, f"{before} → {target}", 22, WHITE, w, "center")
        else:
            text(d, center, y - 54, f"{ERA[c.era]}  {c.level / 10:.1f}", 29, WHITE, w, "center", True)
            text(d, center, y - 12, "AP" if m.ap else rank(m.score), 25, color, w, "center", True)
            text(d, center, y + 17, pct(m.score), 21, MUTED, w, "center")
        text(
            d, center, y + 55, f"{'확정  ·  ' if fixed else ''}+{delta} Rating", 24, color, w, "center", True
        )

    # A path prefix includes chart identity for named updates and its actual gains.
    def prefix(i, end):
        return tuple((signature(m, plan.named), v) for m, v in rows[i][:end])

    def branch(indices, stage, fromx, fromy, gray):
        line = "#adaeb9" if gray else BAR
        x = 218 + (stage - start) * stride
        for _, group in groupby(indices, key=lambda i: prefix(i, stage + 1)):
            members = list(group)
            first = members[0]
            y = (mid(first) + mid(members[-1])) // 2
            edge(fromx, fromy, x, y, line)
            m, delta = rows[first][stage]
            card(x, y, m, delta, gray, stage < len(plan.fixed))
            right = x + stride - gap
            if stage + 1 < min(len(rows[first]), start + cols):
                branch(members, stage + 1, right, y, gray)
            else:
                end = width - 170
                edge(right, y, end, y, line)
                done = stage + 1 == len(rows[first])
                total = p.current + sum(v for _, v in rows[first][: stage + 1])
                pill(end, y, total, line, ("초과" if total > plan.target else "목표") if done else "계속")

    active = [i for i, row in enumerate(rows) if len(row) > start]
    for _, group in groupby(active, key=lambda i: (paths[i] == short, prefix(i, start))):
        members = list(group)
        first = members[0]
        gray = paths[first] == short
        y = (mid(first) + mid(members[-1])) // 2
        if gray:
            text(
                d, 101, y - 67, "확인된 최단" if plan.partial else "최단 조합", 21, MUTED, 156, "center", True
            )
        pill(
            32,
            y,
            p.current + sum(v for _, v in rows[first][:start]),
            MUTED if gray else BAR,
            "현재" if not start else "이어서",
        )
        branch(members, start, 170, y, gray)
    text(d, 38, height - 36, "maishift 데이터  ·  arcade-songs", 21, MUTED)
    text(d, width - 38, height - 36, "Generated by @밀크봇", 21, MUTED, 440, "right")
    return png(image)
