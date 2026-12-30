"""Private rating projections, paged directly from the local snapshot."""

import asyncio
from decimal import Decimal
import threading

import discord
from discord import app_commands

import mai_calculator as calc
import maimai_db
import maishift
from distribution import chart_label
from song_presentation import DIFFICULTY_ORDER

ERA = {"old": "구곡", "new": "신곡"}
COLOR = 0xE59B74


def pct(value):
    return f"{value // 10000}.{value % 10000:04d}%"


def choose(index, song, difficulty, constant):
    if not song:
        if (
            constant is None
            or not 1 <= constant <= 15
            or Decimal(str(constant)) * 10 != round(constant * 10)
        ):
            raise ValueError("곡제목 또는 1.0~15.0 사이 상수를 0.1 단위로 입력하세요.")
        return None, None, round(constant * 10)
    if not index:
        raise ValueError("곡 목록을 준비 중입니다.")
    key = index.resolve_selection(song)
    chart, kind = index.selections[key]
    if kind == "utage":
        raise ValueError("UTAGE는 레이팅 대상이 아닙니다.")
    available = [s["difficulty"] for s in chart["sheets"] if s["type"] == kind and index.available(s)]
    if not difficulty:
        difficulty = max(available, key=DIFFICULTY_ORDER.index)
    chart, s, _ = index.select(key, difficulty)
    return chart, s, round(s["internalLevelValue"] * 10)


def build_player(index, data):
    remote = maimai_db.cache("songs")[1]
    try:
        charts = calc.catalogue(index.songs, remote)
        return calc.Player(data, charts, remote["version"])
    except (KeyError, TypeError, IndexError):
        raise ValueError("국제판 개인 기록 또는 곡 정보가 누락되었습니다.") from None


def score_ranges(rows):
    spans = []
    reverse = []
    for score, value in rows:
        if score in calc.REVERSE:
            reverse.append(str(value))
            continue
        if spans and value <= spans[-1][1] + 1:
            spans[-1][1] = value
        else:
            spans.append([value, value])
    normal = ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in spans)
    return normal + (" (" + ", ".join(reverse) + ")" if reverse else "")


def rating_pages(level, song=None, sheet=None, player=None):
    title = f"레이팅계산 · {level / 10:.1f}"
    lines = []
    c = None
    ap = False
    ceiling = calc.CAP
    if song:
        title = f"{song['title']} · {chart_label(sheet)}"
        if (sheet.get("noteCounts") or {}).get("break") == 0:
            ceiling = 1000000
        lines.append(ERA[sheet["era"]])
        if player:
            c = player.charts.get(sheet.get("chartId"))
            if not c or c.level != level or c.era != sheet["era"]:
                lines.append("국제판 매핑 미확인 · 개인 예측 제외")
                player = None
            else:
                r = player.records.get(c.id)
                if r:
                    ap = r["combo"] in calc.AP
                    lines.append(
                        f"현재 {pct(r['achievement'])} · 단곡 {r['rating']}"
                        + (" (AP +1 포함)" if ap else "")
                    )
                else:
                    lines.append("현재 기록 없음")
                lines.append(
                    f"B{calc.LIMITS[c.era]} " + ("편입" if c.id in player.best[c.era] else "미편입")
                )
    if player:
        lines.insert(
            0, f"@{player.handle} · 현재 {player.current}" if player.handle else f"현재 {player.current}"
        )

    def entry(score, value, bonus=False):
        label = f"{pct(score)} → {value}"
        if score in calc.REVERSE:
            label += " (역보더)"
        if bonus:
            label += " (AP +1)"
        if player:
            if c:
                label += f"   ·   전체 +{player.gain(c, value)}"
            else:
                for group in ("new", "old"):
                    temp = calc.Chart(-1, group, level, "", "")
                    label += f"   {ERA[group]} +{player.gain(temp, value)}"
        return label

    groups = {}
    for a, v in calc.steps(level):
        if a <= ceiling:
            groups.setdefault(calc.rank(a), []).append((a, v))
    # Keep rank boundaries visible even if a low constant rounds two ranks to the same value.
    for a, (name, _) in calc.BORDERS.items():
        if a <= ceiling and not any(x == a for x, _ in groups.get(name, [])) and name != "D":
            groups.setdefault(name, []).insert(0, (a, calc.rating(level, a)))
    fields = []
    for name in reversed(dict.fromkeys(v[0] for v in calc.BORDERS.values())):
        rows = groups.get(name, [])
        if not rows:
            continue
        values = [entry(a, v) for a, v in rows]
        if rows[-1][0] == ceiling and (not player or player.version >= 25):
            values.append(
                "AP 보너스 이미 반영됨" if ap else entry(ceiling, calc.rating(level, ceiling, True), True)
            )
        for start in range(0, len(values), 12):
            fields.append(
                (
                    f"{name} · Rating {score_ranges(rows)}" + (" (계속)" if start else ""),
                    "\n".join(values[start : start + 12]),
                )
            )
    pages = []
    count = 0
    for name, value in fields:
        n = value.count("\n") + 1
        if not pages or n + count > 16 or len(pages[-1].fields) >= 5:
            pages.append(discord.Embed(title=title[:256], description="\n".join(lines), color=COLOR))
            count = 0
        pages[-1].add_field(name=name, value=value, inline=False)
        count += n
    source = (
        maishift.NOTICE if player or sheet and sheet.get("chartId") else ("arcade-songs" if song else "")
    )
    for i, page in enumerate(pages):
        page.set_footer(text=f"{i + 1} / {len(pages)}" + (f" · {source}" if source else ""))
    return pages


def combination(search, path):
    player = search.player
    # Display updates first. Regrouping fresh charts changes which play replaces each cutoff.
    groups = []
    fresh = {}
    for move in path:
        c = move.chart
        if c.id in player.records:
            groups.append([move])
        else:
            fresh.setdefault((c.era, c.level, move.score, move.ap), []).append(move)
    groups.extend(fresh.values())
    lines = []
    played = []
    total = player.current
    for group in groups:
        m = group[0]
        c = m.chart
        record = player.records.get(c.id)
        ap = " AP" if m.ap else ""
        if record:
            goal = "AP" if m.ap and record["achievement"] >= m.score else pct(m.score) + ap
            label = (
                f"갱신 · {c.title[:160]} · {c.label} {c.level / 10:.1f}\n"
                f"{pct(record['achievement'])} → {goal}"
            )
        else:
            label = f"신규 · {ERA[c.era]} {c.level / 10:.1f} {calc.rank(m.score)} {pct(m.score)}{ap} × {len(group)}"
        played.extend(group)
        updated = player.total(played)
        lines.append(f"{label} (+{updated - total})")
        total = updated
    return lines


def combo_pages(search):
    p = search.player
    description = f"{p.current} → {search.target}   ·   필요 +{max(0, search.target - p.current)}"
    warning = search.status.removeprefix("탐색 완료").removeprefix(" · ")
    if warning:
        description += "\n" + warning
    if search.results and p.total(search.results[0]) > search.target:
        description += "\n" + ("최소 초과" if search.status == "탐색 완료" else "확인된 초과 후보")
    if not search.results and search.target > p.current:
        description += "\n확인된 조합이 없습니다."
    pages = []

    def new():
        embed = discord.Embed(
            title="딱코계산" + (f" · @{p.handle}" if p.handle else ""), description=description, color=COLOR
        )
        pages.append(embed)
        return embed

    page = new()
    for n, path in enumerate(search.results, 1):
        title = f"조합 {n} · {len(path)}회 · 최종 {p.total(path)}"
        chunks = [""]
        for line in combination(search, path):
            if len(chunks[-1]) + len(line) > 960:
                chunks.append("")
            chunks[-1] += line + "\n"
        for j, chunk in enumerate(chunks):
            if len(page.fields) >= 4 or len(page) + len(chunk) > 5000:
                page = new()
            page.add_field(name=title + (" (계속)" if j else ""), value=chunk.strip(), inline=False)
    for i, page in enumerate(pages):
        page.set_footer(text=f"{i + 1} / {len(pages)} · {maishift.NOTICE}")
    return pages


class Pager(discord.ui.View):
    def __init__(self, pages):
        super().__init__(timeout=600)
        self.pages = pages
        self.page = 0
        self.prev.disabled = True
        self.next.disabled = len(pages) == 1

    async def turn(self, i, delta):
        self.page = max(0, min(self.page + delta, len(self.pages) - 1))
        self.prev.disabled = self.page == 0
        self.next.disabled = self.page == len(self.pages) - 1
        await i.response.edit_message(embed=self.pages[self.page], view=self)

    @discord.ui.button(label="이전 페이지")
    async def prev(self, i, b):
        await self.turn(i, -1)

    @discord.ui.button(label="다음 페이지")
    async def next(self, i, b):
        await self.turn(i, 1)


class Cancel(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=60)
        self.event = threading.Event()

    @discord.ui.button(label="탐색 취소", style=discord.ButtonStyle.danger)
    async def cancel(self, i, b):
        self.event.set()
        await i.response.defer()


class ComboPager(Pager):
    def __init__(self, pages, search, busy):
        super().__init__(pages)
        self.player = search.player
        self.target = search.target
        self.max_ap = search.max_ap
        self.busy = busy
        self.minus.disabled = self.max_ap == 0
        self.plus.disabled = self.max_ap == 2
        self.count.label = f"AP 개수: {self.max_ap}개"

    async def adjust(self, i, delta):
        limit = self.max_ap + delta
        if self.is_finished() or not 0 <= limit <= 2:
            return await i.response.defer()
        self.stop()
        await i.response.defer()
        await show_combos(i, self.player, self.target, limit, self.busy)

    @discord.ui.button(label="-", row=1)
    async def minus(self, i, b):
        await self.adjust(i, -1)

    @discord.ui.button(label="AP 개수: 0개", row=1, disabled=True)
    async def count(self, i, b):
        await i.response.defer()

    @discord.ui.button(label="+", row=1)
    async def plus(self, i, b):
        await self.adjust(i, 1)


async def show_combos(i, player, target, max_ap, busy):
    search = calc.Search(player, target, max_ap)
    view = Cancel()
    await i.edit_original_response(content="기록 조합 탐색 대기 중…", embed=None, view=view)
    try:
        async with busy:
            if view.event.is_set():
                return await i.edit_original_response(content="탐색을 취소했습니다.", view=None)
            await i.edit_original_response(content="B35 · B15 조합 탐색 중…", view=view)
            task = asyncio.create_task(asyncio.to_thread(search.run, view.event))
            while not (await asyncio.wait([task], timeout=3))[0]:
                await i.edit_original_response(
                    content=f"탐색 중 · 후보 {search.visited:,}건 검사", view=view
                )
            await task
            pages = await asyncio.to_thread(combo_pages, search)
    finally:
        view.event.set()
        view.stop()
    await i.edit_original_response(content=None, embed=pages[0], view=ComboPager(pages, search, busy))


def register(tree, index, autocomplete):
    busy = asyncio.Lock()

    @tree.command(name="레이팅계산", description="상수 또는 곡으로 단곡 레이팅과 전체 상승량을 계산합니다.")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.rename(
        song="곡제목", difficulty="난이도", constant="상수", user="유저", handle="핸들"
    )
    @app_commands.describe(
        user="공개 기록을 조회할 Discord 사용자", handle="마이시프트 핸들 또는 프로필 URL"
    )
    @app_commands.choices(
        difficulty=[
            app_commands.Choice(name="Re:MASTER" if k == "remaster" else k.upper(), value=k)
            for k in DIFFICULTY_ORDER
        ]
    )
    async def compute(
        i: discord.Interaction,
        song: str = "",
        difficulty: str = "",
        constant: float | None = None,
        user: discord.User | None = None,
        handle: str = "",
    ):
        await i.response.defer(ephemeral=True, thinking=True)
        try:
            if user is not None and handle:
                raise ValueError(maishift.ONE_TARGET)
            chart, s, level = choose(index(), song, difficulty, constant)
            data = await asyncio.to_thread(maishift.target_player, i.user.id, user, handle)
            player = None
            warning = None
            if data and index() is None:
                raise ValueError("곡 데이터를 준비 중입니다.")
            if data and index():
                try:
                    player = await asyncio.to_thread(build_player, index(), data)
                except ValueError as exc:
                    label = f"@{data['handle']} · " if data.get("handle") else ""
                    warning = f"{label}개인 예측 생략 · {exc}"
            pages = await asyncio.to_thread(rating_pages, level, chart, s, player)
            await i.edit_original_response(content=warning, embed=pages[0], view=Pager(pages))
        except ValueError as e:
            await i.edit_original_response(content=str(e))

    compute.autocomplete("song")(autocomplete)

    @tree.command(name="딱코계산", description="개인 기록으로 목표 레이팅에 맞는 플레이 조합을 찾습니다.")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.rename(target="목표레이팅", user="유저", handle="핸들")
    @app_commands.describe(
        user="공개 기록을 조회할 Discord 사용자", handle="마이시프트 핸들 또는 프로필 URL"
    )
    async def exact(
        i: discord.Interaction,
        target: app_commands.Range[int, 1],
        user: discord.User | None = None,
        handle: str = "",
    ):
        await i.response.defer(ephemeral=True, thinking=True)
        try:
            data = await asyncio.to_thread(
                maishift.target_player, i.user.id, user, handle, refresh=True
            )
            if not data:
                raise ValueError("/마이시프트 연동을 실행하거나 공개 핸들을 입력하세요.")
            if not isinstance(data.get("rating"), int):
                raise ValueError("현재 레이팅 정보가 없습니다.")
            if data["rating"] >= target and not data.get("stale"):
                label = f"@{data['handle']} · " if data.get("handle") else ""
                return await i.edit_original_response(
                    content=f"{label}이미 달성했습니다. 현재 {data['rating']} · 목표 {target}\n{maishift.NOTICE}"
                )
            if index() is None:
                raise ValueError("곡 데이터를 준비 중입니다.")
            player = await asyncio.to_thread(build_player, index(), data)
            await show_combos(i, player, target, 0, busy)
        except ValueError as e:
            await i.edit_original_response(content=str(e), view=None)
