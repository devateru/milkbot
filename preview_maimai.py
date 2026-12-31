"""Offline Discord object previews. Run after python maimai_db.py."""

import asyncio
from pathlib import Path
import os
import re
from unittest.mock import patch, Mock, AsyncMock
import tempfile
import sys
import sqlite3
from contextlib import closing
from PIL import Image, ImageDraw

os.environ.setdefault("DISCORD_TOKEN", "preview")
os.environ.setdefault("BOT_DEVELOPER_ID", "1")
import bot
import distribution as stats
import maimai_db
from maimai_image import text, jacket, cover, note_image, list_page
from maimai_ui import Pages
import discord
import threading
import mai_calculator as calc
import rating_ui as ui
from song_filter import SongFilterView, SongModal, FilterState

OUT = Path("previews/integrated" if "--integrated" in sys.argv else "previews/public" if "--public" in sys.argv else "previews/v4")
BG = "#292b30"
CARD = "#222429"
FG = "#f4f5f8"
DIM = "#bbbec6"


def clean(s):
    for raw, label in [(bot.DX_ICON, "DX"), (bot.STD_ICON, "ST")]:
        s = s.replace(raw, label)
    return (
        re.sub(r"<@\d+>", "@테스트 유저", s)
        .replace("**", "")
        .replace("`", "")
        .replace("\u200b", "")
        .replace("\\", "")
    )


def preview(filename, view, embed=None, message="", song=None, *, sample=True):
    w = 952
    im = Image.new("RGB", (w, 2400), BG)
    d = ImageDraw.Draw(im)
    d.ellipse((32, 28, 82, 78), fill="#93d7ff")
    text(d, 57, 52, "M", 28, BG, align="center", bold=True)
    text(d, 100, 52, "밀크봇", 28, bold=True)
    d.rounded_rectangle((192, 37, 248, 68), 6, "#5865f2")
    text(d, 220, 52, "앱", 19, align="center", bold=True)
    text(
        d,
        914,
        53,
        ("테스트 데이터" if sample else "로컬 DB 갱신") + "   ·   Discord UI 미리보기",
        20,
        DIM,
        align="right",
    )
    y = 102
    if embed:
        data = embed.to_dict()
        for field in data.get("fields", []):
            if field["name"] == "\u200b" and "\n" in field["value"]:
                label, field["value"] = field["value"].split("\n", 1)
                field["linked"] = "](" in label
                field["name"] = re.sub(r"\[(.*?)\]\(https://[^)]+\)", r"\1", label)
        footer = data.get("footer", {}).get("text", "").splitlines()
        inline = bool(embed.fields) and all(f.inline for f in embed.fields)
        h = (
            92
            + len(data.get("description", "").splitlines()) * 39
            + (
                90 * ((len(embed.fields) + 2) // 3)
                if inline
                else sum(90 + 36 * f["value"].count("\n") for f in data.get("fields", []))
            )
            + len(footer) * 36
        )
        d.rounded_rectangle((32, y, 920, y + h), 14, CARD)
        d.rectangle((32, y, 39, y + h), fill="#%06x" % data["color"])
        if song:
            jacket(im, cover(song["imageName"]), 746, y + 24, 148)
        title = data["title"]
        parts = [Path("..") / (name + ".png") for name in re.findall(r"<:(dx\d|st\d):", title)]
        if parts and all(p.is_file() for p in parts):
            length = text(d, 66, y + 49, clean(title.split("<:")[0].strip()), 33, "#78baff", 515, bold=True)
            for k, p in enumerate(parts):
                with Image.open(p) as icon:
                    icon = icon.convert("RGBA")
                    im.paste(icon, (80 + length + 32 * k, y + 33), icon)
        else:
            text(
                d,
                66,
                y + 49,
                clean(title),
                33,
                "#78baff" if "url" in data else FG,
                660 if song else 820,
                bold=True,
            )
        y += 88
        for line in data.get("description", "").splitlines():
            text(d, 66, y + 10, clean(line), 25, DIM, 655 if song else 820)
            y += 39
        for k, field in enumerate(data.get("fields", [])):
            if inline:
                x = 66 + 276 * (k % 3)
                text(d, x, y + 21, clean(field["name"]), 24, FG, 260, bold=True)
                text(d, x, y + 59, clean(field["value"]), 25, DIM, 260)
                if k % 3 == 2 or k == len(embed.fields) - 1:
                    y += 90
                continue
            label = clean(field["name"])
            color = "#78baff" if field.get("linked") else FG
            if label.startswith("☑ "):
                d.rounded_rectangle((66, y + 9, 90, y + 33), 4, fill="#44b689")
                d.line([(71, y + 21), (77, y + 27), (86, y + 15)], FG, 3)
                text(d, 101, y + 21, label[2:], 26, color, 786, bold=True)
            else:
                text(d, 66, y + 21, label, 26, color, 650 if song else 825, bold=True)
            value = clean(field["value"])
            if "█" in value or "░" in value:
                level, bar, pct = value.split(maxsplit=2)
                text(d, 66, y + 58, level, 25, FG, bold=True)
                for i, t in enumerate(bar):
                    x = 142 + i * 21
                    d.rectangle((x, y + 48, x + 18, y + 68), FG if t == "█" else "#565963")
                text(d, 419, y + 58, pct, 25, FG, bold=True)
            else:
                for j, line in enumerate(value.split("\n")):
                    if j:
                        y += 36
                    text(d, 66, y + 59, line, 25, DIM, 825)
            y += 90
        for line in footer:
            text(d, 66, y + 8, clean(line), 21, DIM, 815, bold=True)
            y += 36
        y = max(y + 24, 302 if song else 0)
    if message:
        for line in message.splitlines():
            text(d, 36, y + 15, clean(line), 25, FG, 878)
            y += 44
        y += 8
    if isinstance(view, discord.ui.Modal):
        text(d, 35, y + 17, view.title, 34, bold=True)
        y += 85
        for child in view.children:
            text(d, 35, y, child.text, 26, bold=True)
            if child.description:
                text(d, 909, y, child.description, 20, DIM, 460, "right")
            y += 30
            c = child.component
            select = hasattr(c, "options")
            value = (
                ", ".join(o.label for o in c.options if o.default) if select else c.default or c.placeholder
            )
            d.rounded_rectangle((34, y, 914, y + 66), 9, "#191a1d")
            text(d, 58, y + 33, value, 27, FG if select else DIM, 776)
            if select:
                d.line([(855, y + 29), (867, y + 41), (879, y + 29)], DIM, 3)
            y += 114
        d.rounded_rectangle((742, y, 915, y + 64), 10, "#5865f2")
        text(d, 828, y + 32, "제출", 26, align="center", bold=True)
        y += 65
    elif view:
        for row in view.to_components():
            x = 34
            for b in row["components"]:
                label = b["label"] + (" ↗" if b.get("url") else "")
                width = 54 + sum(26 if ord(c) > 255 else 16 for c in label)
                if x + width > 923:
                    x = 34
                    y += 78
                color = {1: "#5865f2", 2: "#454850", 3: "#207d52", 4: "#b63440", 5: "#454850"}[b["style"]]
                d.rounded_rectangle(
                    (x, y, x + width, y + 63), 10, color if not b.get("disabled") else "#393b42"
                )
                text(
                    d,
                    x + width / 2,
                    y + 31,
                    label,
                    25,
                    FG if not b.get("disabled") else "#9296a1",
                    width - 15,
                    "center",
                    True,
                )
                x += width + 14
            y += 78
    im.crop((0, 0, w, y + 24)).save(OUT / filename)


async def public_previews(index):
    """Use the command callbacks with a synthetic public profile and real chart labels."""
    import maishift
    from song_lookup import SongLookup

    charts, songs, records = {}, [], []
    best = {"new": [], "old": []}
    for song in index.songs:
        for s in song["sheets"]:
            if s["type"] == "utage":
                continue
            group = s["era"]
            level = round(10 * s["internalLevelValue"])
            featured = song["title"] == "OV3RCLOCK" and s["difficulty"] == "master"
            if (
                not featured
                and level < 149
                and not (140 <= level <= 145 and len(best[group]) < calc.LIMITS[group])
            ):
                continue
            k = 1 + len(songs)
            songs.append(dict(song, sheets=[dict(s, chartId=k)]))
            kind = "DX" if s["type"] == "dx" else "STANDARD"
            diff = s["difficulty"].upper().replace("REMASTER", "Re:MASTER")
            charts[k] = calc.Chart(k, group, level, song["title"], f"{kind} {diff}")
            if featured:
                score = 1001000
            elif level >= 149:
                score = (calc.CAP, 999000, 1000000)[k % 3]
            else:
                score = 1000000
            best[group].append(k)
            records.append(
                dict(
                    chartId=k,
                    title=song["title"],
                    type=kind,
                    difficulty=diff,
                    internalLevel=level,
                    achievement=score,
                    rating=calc.rating(level, score),
                    combo="PLAYED",
                )
            )
    for group, limit in calc.LIMITS.items():
        best[group] = sorted(best[group], key=lambda k: -records[k - 1]["rating"])[:limit]
    current = sum(records[k - 1]["rating"] for keys in best.values() for k in keys)
    shared = dict(handle="milk_test", region="intl")
    profile = dict(shared, profile=dict(rating=current))
    response = dict(shared, version=26, syncedAt="2026-12-01T08:30:00Z", records=records, best=best)
    buckets = dict(
        band={"from": 15500, "to": 15750},
        charts=[
            dict(
                chartId=k,
                suppressed=False,
                players=137,
                counts=dict.fromkeys(stats.LOWER, 0) | {"SSS": (k * 17) % 130},
            )
            for k in charts
        ],
    )
    i = Mock(response=AsyncMock(), followup=AsyncMock(), edit_original_response=AsyncMock(), delete_original_response=AsyncMock(), message=AsyncMock())
    i.user.id = 1
    with (
        patch.object(bot, "_song_lookup", SongLookup(songs, [])),
        patch.object(maishift, "profiles", {}),
        patch.object(maishift, "request", side_effect=[profile, response] * 4),
        patch.object(maishift, "public", return_value=buckets),
        patch.object(maimai_db, "cache", return_value=(0, {"version": 26})),
        patch.object(calc, "catalogue", return_value=charts),
    ):
        cmd = bot.tree.get_command
        handle = maishift.BASE + "/profile/milk_test"
        await cmd("마이시프트").get_command("기록").callback(i, handle=handle)
        preview("records.png", None, i.edit_original_response.call_args.kwargs["embed"])
        await cmd("달성률분포").callback(i, options=True,handle=handle)
        modal = i.response.send_modal.call_args.args[0]
        components = modal.to_dict()["components"]
        for item, value in zip(components, ["14.9~15.0", "15500", "15750", ["SSS+"], ["all"]]):
            item["component"]["values" if isinstance(value, list) else "value"] = value
        modal._refresh(i, components, {})
        await modal.on_submit(i)
        payload = i.edit_original_response.call_args.kwargs
        view = payload["view"]
        preview("distribution.png", view, view.embed())
        for name, top in [("top15", True), ("list", False)]:
            raw, n = list_page(view.result, 0, top15=top)
            assert n == (min(15, len(view.result.rows)) if top else len(view.result.rows))
            (OUT / f"{name}.png").write_bytes(raw)
        await cmd("레이팅계산").callback(i, song="OV3RCLOCK", handle=handle)
        payload = i.edit_original_response.call_args.kwargs
        preview("rating.png", payload["view"], payload["embed"])
        await cmd("딱코계산").callback(i, current + 2, handle=handle)
        payload = i.edit_original_response.call_args.kwargs
        preview("exact.png", payload["view"], payload["embed"])


async def integrated(index):
    """Production callbacks, local song metadata and explicitly synthetic player/statistics."""
    from song_lookup import SongLookup
    import interactions
    import maishift

    song, sheet, _ = index.select(index.resolve_selection("系ぎて"), "remaster")
    song = dict(song, aliases=["츠나기테", "잇기", "계승"])
    sheet = dict(sheet, chartId=4375, ko="츠나기테")
    view = bot.SongResultView(user_id=1, current_chart=song, current_p1_sheet=sheet)
    preview("01-search.png", view, bot.make_song_embed(song, sheet, None), song=song)
    for title, name in (("OV3RCLOCK", "02-note"), ("Glorious Crown", "03-zero")):
        song, sheet, _ = index.select(index.resolve_selection(title))
        (OUT / (name + ".png")).write_bytes(note_image(song, sheet))

    songs, records, charts = [], [], {}
    best = {"old": [], "new": []}
    for song in index.songs:
        for s in song["sheets"]:
            level = round(s["internalLevelValue"] * 10)
            group = s["era"]
            if s["type"] == "utage" or not 140 <= level <= 146:
                continue
            k = len(charts) + 1
            if len(best[group]) >= calc.LIMITS[group] and (group == "new" or k > 84):
                continue
            songs.append(dict(song, sheets=[dict(s, chartId=k)]))
            kind = "DX" if s["type"] == "dx" else "STANDARD"
            diff = s["difficulty"].upper().replace("REMASTER", "Re:MASTER")
            charts[k] = calc.Chart(k, group, level, song["title"], kind + " " + diff)
            if len(best[group]) < calc.LIMITS[group]:
                score = 1004500 if level == 146 else calc.CAP
                best[group].append(k)
            else:
                score = 986000
            records.append(
                dict(
                    chartId=k,
                    title=song["title"],
                    type=kind,
                    difficulty=diff,
                    internalLevel=level,
                    achievement=score,
                    rating=calc.rating(level, score),
                    combo="PLAYED",
                )
            )
    for ids in best.values():
        ids.sort(key=lambda k: -records[k - 1]["rating"])
    current = sum(records[k - 1]["rating"] for ids in best.values() for k in ids)
    shared = dict(handle="milk_test", region="intl")
    profile = dict(shared, profile=dict(rating=current))
    response = dict(shared, version=26, syncedAt="2026-12-01T08:30:00Z", records=records, best=best)

    def buckets(path, *args):
        a, b = map(int, path.split("rating=")[1].split("-"))
        return dict(
            band={"from": a, "to": b},
            charts=[
                dict(
                    chartId=k,
                    suppressed=False,
                    players=137,
                    counts=dict.fromkeys(stats.LOWER, 0) | {"SSS": (k * 17 + a // 50) % 130},
                )
                for k in charts
            ],
        )

    i = Mock(
        response=AsyncMock(),
        followup=AsyncMock(),
        edit_original_response=AsyncMock(),
        delete_original_response=AsyncMock(),
        message=AsyncMock(),
        extras={},
        data={},
        guild_id=None,
        channel_id=2,
    )
    i.user = Mock(id=1, display_name="테스트 사용자")
    handle = shared["handle"]
    cmd = bot.tree.get_command
    with (
        patch.object(bot, "_song_lookup", SongLookup(songs, [])),
        patch.object(maishift, "profiles", {}),
        patch.object(maishift, "request", side_effect=[profile, response] * 5),
        patch.object(maishift, "public", side_effect=buckets),
        patch.object(maimai_db, "cache", return_value=(0, {"version": 26})),
        patch.object(calc, "catalogue", return_value=charts),
    ):
        for include, name in [(False, "04-auto"), (True, "05-include")]:
            await cmd("달성률분포").callback(i, handle=handle, include_updated=include)
            payload = i.edit_original_response.call_args.kwargs
            view = payload["view"]
            preview(name + ".png", view, view.embed())
            if not include:
                result = view.result
                for filename, top, size in [
                    ("06-top", True, None),
                    ("07-full", False, None),
                    ("08-split", False, 14),
                ]:
                    raw, n = list_page(result, 0, top15=top, size=size)
                    if filename == "07-full":
                        assert n == len(result.rows) > 18
                    (OUT / (filename + ".png")).write_bytes(raw)
        await cmd("마이시프트").get_command("기록").callback(i, handle=handle)
        preview("09-public.png", None, i.edit_original_response.call_args.kwargs["embed"])
        await cmd("딱코계산").callback(i, current + 2, handle=handle)
        payload = i.edit_original_response.call_args.kwargs
        preview("10-exact.png", payload["view"], payload["embed"])
        i.command = cmd("딱코계산")
        i.data = {"options": [dict(name="목표레이팅", value=current + 2), dict(name="핸들", value=handle)]}
        await interactions.start(i)
        try:
            interactions.trace("공개 기록 캐시 만료 · 2/2 HTTP 502 · 1.4s")
            raise maishift.Unavailable(
                "마이시프트 서버에 일시적인 문제가 발생했습니다. 잠시 후 다시 시도해 주세요.",
                reason="HTTP 502",
            )
        except maishift.Unavailable as exc:
            await interactions.failure(i, exc)
        payload = i.edit_original_response.call_args.kwargs
        report = payload["view"]
        preview("11-error.png", report, message=payload["content"])
        admin = Mock(send=AsyncMock())
        i.client.get_user.return_value = admin
        await report.send.callback(i)
        preview("12-sent.png", None, message=i.edit_original_response.call_args.kwargs["content"])
        preview("13-admin.png", None, message=admin.send.call_args.args[0])

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "preview.sqlite3"
        with maimai_db.connect() as source, closing(sqlite3.connect(path)) as dest:
            source.backup(dest)
        msg = Mock(guild=None, content="m!곡갱신", channel=Mock(spec=discord.DMChannel))
        msg.author = Mock(id=bot.BOT_DEVELOPER_ID, bot=False, create_dm=AsyncMock(return_value=msg.channel))
        progress = Mock(edit=AsyncMock())
        msg.channel.send = AsyncMock(return_value=progress)
        with patch.object(maimai_db, "DB", path), patch.dict(os.environ, MAISHIFT_API_KEY=""):
            await bot.on_message(msg)
        preview("14-refresh.png", None, progress.edit.call_args.kwargs["embed"], sample=False)


async def main():
    OUT.mkdir(exist_ok=True, parents=True)
    index = maimai_db.index()
    if "--integrated" in sys.argv:
        return await integrated(index)
    if "--public" in sys.argv:
        return await public_previews(index)
    for n, title in enumerate(["OV3RCLOCK", "Glorious Crown"]):
        song, s, _ = index.select(index.resolve_selection(title))
        args = dict(user_id=1, current_chart=song, current_p1_sheet=s)
        view = (
            bot.RandomSongResultView(results=[song], current_p2_sheet=None, **args)
            if n
            else bot.SongResultView(**args)
        )
        preview("14-std.png" if n else "01-search.png", view, bot.make_song_embed(song, s, None), song=song)
        (OUT / ("08-glorious.png" if n else "07-ov3rclock.png")).write_bytes(note_image(song, s))
        if not n:
            track, sheet = song, dict(s, chartId=100)
    preview("02-filter.png", SongModal(SongFilterView(1, None, FilterState())))
    # Real international charts, deterministic synthetic score buckets and personal records.
    songs = [song for song in index.songs if any(s["internalLevelValue"] >= 14.9 for s in song["sheets"])]
    ids = []
    for song in songs:
        for s in song["sheets"]:
            if s["internalLevelValue"] >= 14.9 and s["type"] != "utage":
                s["chartId"] = len(ids) + 1
                ids.append(s["chartId"])

    def fixture(path, *args):
        a, b = map(int, path.split("rating=")[1].split("-"))
        return dict(
            band={"from": a, "to": b},
            charts=[
                dict(
                    chartId=k,
                    suppressed=False,
                    players=137 if a == 15500 else 371,
                    counts=dict.fromkeys(stats.LOWER, 0)
                    | {"SSS": (k * 17 % 120 if a == 15500 else k * 47 % 310 + 32)},
                )
                for k in ids
            ],
        )

    data = dict(handle="milk_test", records=[dict(chartId=k, achievement=1005100) for k in ids[1::3]])
    with patch("maishift.public", fixture):
        for name, profile, lo, hi in [
            ("04-personal", data, "15500", "15750"),
            ("05-public", None, "15760", "15990"),
            ("06-estimate", data, "15740", "15990"),
        ]:
            result = stats.query(songs, profile, stats.filters(profile, "14.9~15.0", lo, hi))
            raw, n = list_page(result, 0)
            assert n == len(result.rows)
            (OUT / (name + ".png")).write_bytes(raw)
            if name == "04-personal":
                raw, n = list_page(result, 0, top15=True)
                assert n == min(15, len(result.rows))
                (OUT / "17-top15.png").write_bytes(raw)
                view = Pages(result, 1)
                preview("03-distribution.png", view, view.embed())

    if "--refresh" in sys.argv:
        # Run the same administrator callback against a disposable copy.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "preview.sqlite3"
            with maimai_db.connect() as source, closing(sqlite3.connect(path)) as dest:
                source.backup(dest)
            progress = Mock(edit=AsyncMock())
            message = Mock(guild=None, content="m!곡갱신", channel=Mock(spec=discord.DMChannel))
            message.author = Mock(id=bot.BOT_DEVELOPER_ID, bot=False)
            message.author.create_dm = AsyncMock(return_value=message.channel)
            message.channel.send = AsyncMock(return_value=progress)
            with patch.object(maimai_db, "DB", path), patch.object(bot, "_song_lookup", index):
                await bot.on_message(message)
            payload = progress.edit.call_args.kwargs
            if "embed" not in payload:
                raise RuntimeError(payload["content"])
            preview("18-refresh.png", None, payload["embed"], sample=False)

    p = example_player()
    for name, pages in [
        ("09-basic", ui.rating_pages(148)),
        ("10-linked", ui.rating_pages(148, track, sheet, p)),
        ("11-constant", ui.rating_pages(145, player=p)),
    ]:
        preview(name + ".png", ui.Pager(pages), pages[0])
    for name, delta, limit in [
        ("12-no-ap", 15, 0),
        ("13-ap", 15, 1),
        ("15-multiple", 4, 0),
        ("16-two-ap", 15, 2),
    ]:
        search = calc.Search(p, p.current + delta, limit).run(threading.Event())
        pages = ui.combo_pages(search)
        preview(name + ".png", ui.ComboPager(pages, search, asyncio.Lock()), pages[0])


def example_player():
    charts = {}
    records = []
    best = {"new": [], "old": []}

    def add(k, group, level, name, score, ap=False):
        charts[k] = calc.Chart(k, group, level, name, "DX MASTER")
        if score:
            records.append(
                dict(
                    chartId=k,
                    internalLevel=level,
                    achievement=score,
                    ratingAccurate=True,
                    rating=calc.rating(level, score, ap),
                    combo="ALL_PERFECT" if ap else "PLAYED",
                )
            )
            best[group].append(k)

    for k in range(49):
        add(k, "new" if k < 14 else "old", 140 if k < 14 else 141, "Test Track " + str(k), calc.CAP, k != 1)
    add(100, "new", 148, "OV3RCLOCK", 1001000)
    for k in range(6):
        add(101 + k, "new" if k < 3 else "old", 142 + k % 3, "New " + str(k), None)
    return calc.Player(
        dict(
            rating=sum(r["rating"] for r in records),
            records=records,
            best=best,
            version=26,
            handle="milk_test",
        ),
        charts,
        26,
    )


if __name__ == "__main__":
    asyncio.run(main())
