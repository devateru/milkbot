"""Local preview fixtures: real Arcade-Songs metadata, synthetic IDs and player records."""

import asyncio
import time
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from PIL import Image, ImageDraw
import preview_maimai as preview
from song_lookup import SongLookup
from maimai_image import text
import mai_calculator as calc
import maimai_db
import combo
import combo_ui
from combo_tree import trees

OUT = Path("previews/combo")


def fixture(index, high=False):
    songs = []
    charts = {}
    for song in index.songs:
        sheets = []
        for s in song["sheets"]:
            if s["type"] == "utage" or not index.available(s):
                continue
            k = len(charts) + 1
            sheets.append(dict(s, chartId=k))
            label = (
                ("DX" if s["type"] == "dx" else "ST")
                + " "
                + s["difficulty"].upper().replace("REMASTER", "Re:MASTER")
            )
            charts[k] = calc.Chart(
                k,
                s["era"],
                round(10 * s["internalLevelValue"]),
                song["title"],
                label,
                1000000 if (s.get("noteCounts") or {}).get("break") == 0 else calc.CAP,
            )
        songs.append(dict(song, sheets=sheets))
    records = []
    best = {e: [] for e in calc.LIMITS}
    for e, n in calc.LIMITS.items():
        options = [c for c in charts.values() if c.era == e and c.ceiling == calc.CAP]
        options.sort(
            key=lambda c: (
                not (high and c.title == "OV3RCLOCK" and c.level == 148),
                abs(c.level - (141 if high else 129)),
            )
        )
        for j, c in enumerate(options[: n + 5]):
            score = (
                1001000
                if c.title == "OV3RCLOCK"
                else (983000 if j >= n else 1005000 if high or j % 4 else 1002000)
            )
            records.append(
                dict(
                    chartId=c.id,
                    internalLevel=c.level,
                    combo="PLAYED",
                    achievement=score,
                    rating=calc.rating(c.level, score),
                )
            )
        best[e] = [r["chartId"] for r in sorted(records[-n - 5 :], key=lambda r: -r["rating"])[:n]]
    current = sum(r["rating"] for r in records if r["chartId"] in best["old"] + best["new"])
    return calc.Player(
        dict(version=26, rating=current, handle="milk_test", best=best, records=records), charts, 26
    ), SongLookup(songs, [])


def panel(file, view, embed, expand=False):
    # Read live component payloads, including selected defaults.
    rows = view.to_components()
    im = Image.new("RGB", (990, 2600), preview.BG)
    d = ImageDraw.Draw(im)
    text(d, 40, 45, "밀크봇   /   딱코계산", 26, bold=True)
    text(d, 950, 45, "비공개 · 테스트 데이터 · Discord 미리보기", 21, preview.DIM, 600, "right")
    lines = [(embed.title, 32, preview.FG)] + [
        (preview.clean(t), 24, preview.DIM) for t in embed.description.splitlines()
    ]
    for f in embed.fields:
        lines.append((f.name, 25, preview.FG))
        lines.extend((preview.clean(t), 22, preview.DIM) for t in f.value.splitlines())
    y = 99
    d.rounded_rectangle((28, 80, 962, 120 + len(lines) * 43), 14, preview.CARD)
    d.rectangle((28, 80, 35, 120 + len(lines) * 43), "#fa957e")
    for line, size, color in lines:
        text(d, 56, y + 18, line, size, color, 874, bold=size >= 25)
        y += 43
    y += 44
    for row in rows:
        x = 28
        for item in row["components"]:
            if "options" in item:
                options = item["options"]
                value = next((o["label"] for o in options if o.get("default")), item["placeholder"])
                d.rounded_rectangle((x, y, 962, y + 64), 10, "#191a1d")
                text(d, x + 24, y + 32, value, 24, preview.FG, 817)
                text(d, 920, y + 32, "∨", 24, preview.DIM)
                if expand:
                    for o in options[:7]:
                        y += 58
                        d.rectangle((x, y, 962, y + 58), "#242529")
                        text(d, x + 24, y + 28, o["label"], 22, preview.FG, 882)
            else:
                width = 30 + sum(23 if ord(k) > 255 else 14 for k in item["label"])
                color = {1: "#5865f2", 2: "#454850", 3: "#207d52", 4: "#b63440"}[item["style"]]
                d.rounded_rectangle((x, y, x + width, y + 64), 8, color)
                text(
                    d,
                    x + width / 2,
                    y + 32,
                    item["label"],
                    22,
                    preview.DIM if item.get("disabled") else preview.FG,
                    width - 12,
                    "center",
                )
                x += width + 12
        y += 78
    im.crop((0, 0, 990, y + 20)).save(OUT / file)


async def main():
    OUT.mkdir(parents=True, exist_ok=True)
    raw = maimai_db.index()
    for high, delta, file in [(False, 60, "01-gold"), (True, 6, "02-high")]:
        p, index = fixture(raw, high)
        t = time.monotonic()
        plan = combo.Plan(p, p.current + delta).run()
        print(
            file,
            p.current,
            len(p.charts),
            plan.visited,
            len(plan.paths),
            plan.partial,
            round(time.monotonic() - t, 3),
            flush=True,
        )
        start = time.monotonic()
        for n, data in enumerate(trees(plan, index)):
            (OUT / f"{file}{'-' + str(n + 1) if n else ''}.png").write_bytes(data)
        print("render", round(time.monotonic() - start, 3), flush=True)
    key = next(c.id for c in p.charts.values() if c.title == "OV3RCLOCK" and c.level == 148)
    upgrade = combo.Goal("new", 148, calc.CAP, key)
    goals = [upgrade, combo.Goal("old", 143, calc.CAP), combo.Goal("new", 144, 1000000, fixed=False)]
    plan = combo.Plan(p, p.current + 40, goals=goals).run()
    editor = combo_ui.Editor(combo_ui.Session(1, plan, index, asyncio.Lock(), False, None))
    i = Mock(response=AsyncMock(), edit_original_response=AsyncMock())
    await editor.constant(i)
    panel("03-constant.png", editor, i.response.edit_message.call_args.kwargs["embed"])
    await editor.search(i, "系ぎて")
    panel("04-song.png", editor, i.response.edit_message.call_args.kwargs["embed"], True)
    await editor.upgrades(i)
    panel("05-upgrades.png", editor, i.response.edit_message.call_args.kwargs["embed"], True)
    panel("06-editor.png", editor, editor.home())
    for n, selected in [(7, [goals[1]]), (8, [upgrade])]:
        base = combo.Plan(p, p.current + 40, goals=selected)
        for delta in range(1, 12):
            plan = combo.Plan(p, base.after + delta, goals=selected).run()
            if 1 < len(plan.paths) <= 8 and not plan.partial:
                break
        print("detail", n, plan.after, plan.final, len(plan.paths), plan.partial)
        assert 1 <= len(plan.paths) <= 8 and not plan.partial
        with patch("combo_ui.combo.cached_stats", return_value={}):
            editor.session.plan = plan
            await editor.recalc(i, selected)
        (OUT / f"0{n}-detail.png").write_bytes(editor.images[0])
    for path in OUT.glob("0*.png"):
        with Image.open(path) as im:
            im.thumbnail((760, 650))
            im.save(OUT / ("small-" + path.name))


if __name__ == "__main__":
    asyncio.run(main())
