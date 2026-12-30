"""Private rating projections, paged directly from the local snapshot."""

import asyncio
from bisect import bisect_right
from decimal import Decimal
from itertools import groupby
import threading

import discord
from discord import app_commands

import mai_calculator as calc
import maimai_db
import maishift
import interactions as ui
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
        raise ui.Problem("국제판 개인 기록 또는 곡 정보가 누락되었습니다.") from None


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


def score_goal(move):
    if move.ap:
        return pct(move.score) + " AP"
    if move.score == calc.CAP:
        return pct(move.score) + " ↑"
    steps = calc.steps(move.chart.level)
    next_index = bisect_right(steps, (move.score, move.value))
    upper = min(move.chart.ceiling, steps[next_index][0] - 1 if next_index < len(steps) else calc.CAP)
    if upper == move.score:
        return pct(move.score)
    return f"{pct(move.score)[:-1]}~{pct(upper)}"


def combination(search, path):
    player = search.player
    # Display updates first. Regrouping fresh charts changes which play replaces each cutoff.
    groups = []
    fresh = {}
    for move in path:
        c = move.chart
        if c.id in player.best[c.era]:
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
        record = player.records.get(c.id) if c.id in player.best[c.era] else None
        if record:
            goal = "AP" if m.ap and record["achievement"] >= m.score else score_goal(m)
            label = (
                f"갱신 · {c.title[:160]} · {c.label} {c.level / 10:.1f}\n"
                f"{pct(record['achievement'])} → {goal}"
            )
        else:
            label = f"{ERA[c.era]} {c.level / 10:.1f} {score_goal(m)}"
            if len(group) > 1:
                label += f" × {len(group)}"
        gains = []
        for move in group:
            played.append(move)
            updated = player.total(played)
            gains.append(updated - total)
            total = updated
        parts = []
        for gain, runs in groupby(gains):
            count = len(list(runs))
            parts.append(f"+{gain}" + (f" × {count}" if count > 1 else ""))
        lines.append(f"{label} ({', '.join(parts)})")
    return lines


def combo_pages(search):
    p = search.player
    description = f"{p.current} → {search.target}   ·   필요 +{max(0, search.target - p.current)}"
    if search.max_ap:
        matches = sum(any(m.ap for m in path) for path in search.results)
        description += f"\nAP 최대 {search.max_ap}개 · AP 사용 조합 {matches:,}개"
    warning = search.status.removeprefix("탐색 완료").removeprefix(" · ")
    if warning:
        description += "\n" + warning
    if search.results and p.total(search.results[0]) > search.target:
        description += "\n" + ("최소 초과" if search.status == "탐색 완료" else "확인된 초과 후보")
        description += f" {p.total(search.results[0])}"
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
    search.ap_pages = {}
    def priority(path):
        # An all-SSS+ path precedes every path that needs a lower score.
        scores = sorted(-m.score for m in path)
        return scores[-1], len(path), scores, sum(m.ap for m in path)

    for n, path in enumerate(sorted(search.results, key=priority), 1):
        title = f"조합 {n} · {len(path)}회"
        chunks = [""]
        for line in combination(search, path):
            if len(chunks[-1]) + len(line) > 960:
                chunks.append("")
            chunks[-1] += line + "\n"
        for j, chunk in enumerate(chunks):
            if len(page.fields) >= 4 or len(page) + len(chunk) > 5000:
                page = new()
            if j == 0:
                search.ap_pages.setdefault(sum(m.ap for m in path), len(pages) - 1)
            page.add_field(name=title + (" (계속)" if j else ""), value=chunk.strip(), inline=False)
    for i, page in enumerate(pages):
        page.set_footer(text=f"{i + 1} / {len(pages)} · {maishift.NOTICE}")
    return pages


class Pager(ui.View):
    def __init__(self, pages, uid=None):
        super().__init__(timeout=600)
        self.uid = uid
        self.pages = pages
        self.page = 0
        self.prev.disabled = True
        self.next.disabled = len(pages) == 1

    async def interaction_check(self, i):
        if self.uid is None or i.user.id == self.uid:
            return True
        await i.response.send_message("명령어 실행자만 변경할 수 있습니다.", ephemeral=True)
        return False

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


class Cancel(ui.View):
    def __init__(self, uid):
        super().__init__(timeout=60)
        self.uid = uid
        self.event = threading.Event()

    @discord.ui.button(label="탐색 취소", style=discord.ButtonStyle.danger)
    async def cancel(self, i, b):
        if i.user.id != self.uid:
            return await i.response.send_message("실행자만 취소할 수 있습니다.", ephemeral=True)
        self.event.set()
        await i.response.defer()


class ComboPager(Pager):
    def __init__(self, pages, search, busy, uid=None):
        super().__init__(pages, uid)
        self.player = search.player
        self.target = search.target
        self.max_ap = search.max_ap
        self.busy = busy
        self.minus.disabled = self.max_ap == 0
        self.plus.disabled = self.max_ap == 2
        self.count.label = f"AP 개수: {self.max_ap}개"

        count = max(search.ap_pages, default=0)
        if count:
            self.ap_page = search.ap_pages[count]
            self.jump.label = f"AP {count}개 조합 보기"
        else:
            self.remove_item(self.jump)

    @discord.ui.button(label="AP 조합 보기", row=0)
    async def jump(self, i, b):
        await self.turn(i, self.ap_page - self.page)

    async def adjust(self, i, delta):
        limit = self.max_ap + delta
        if self.is_finished() or not 0 <= limit <= 2:
            return await i.response.defer()
        if getattr(self, "adjusting", False):
            return await i.response.defer()
        self.adjusting = True
        try:
            ui.begin(i)
            if await show_combos(i, self.player, self.target, limit, self.busy, update=True):
                self.stop()
        finally:
            self.adjusting = False
            if not self.is_finished():
                await i.edit_original_response(content=None, embed=self.pages[self.page], view=self)

    @discord.ui.button(label="-", row=1)
    async def minus(self, i, b):
        await self.adjust(i, -1)

    @discord.ui.button(label="AP 개수: 0개", row=1, disabled=True)
    async def count(self, i, b):
        await i.response.defer()

    @discord.ui.button(label="+", row=1)
    async def plus(self, i, b):
        await self.adjust(i, 1)


async def show_combos(i, player, target, max_ap, busy, *, private=False, update=False):
    search = calc.Search(player, target, max_ap)
    view = Cancel(i.user.id)
    edit = i.edit_original_response
    pending = f"AP 최대 {max_ap}개 · 기록 조합 탐색 대기 중…"
    if update:
        await i.response.edit_message(content=pending, embed=None, view=view)
    elif private:
        progress = await ui.private_reply(i, pending, view=view)
        edit = progress.edit
    else:
        await edit(content=pending, embed=None, view=view)
    try:
        async with busy:
            if view.event.is_set():
                await edit(content="탐색을 취소했습니다.", view=None)
                return False
            await edit(content=f"AP 최대 {max_ap}개 · B35 · B15 조합 탐색 중…", view=view)
            task = asyncio.create_task(asyncio.to_thread(search.run, view.event))
            while not (await asyncio.wait([task], timeout=3))[0]:
                await edit(content=f"탐색 중 · 후보 {search.visited:,}건 검사", view=view)
            await task
            if update and view.event.is_set():
                return False
            pages = await asyncio.to_thread(combo_pages, search)
    finally:
        view.event.set()
        view.stop()
    pager = ComboPager(pages, search, busy, i.user.id)
    await edit(content=None, embed=pages[0], view=pager)
    return True


def register(tree, index, autocomplete):
    busy = asyncio.Lock()

    @tree.command(name="레이팅계산", description="상수 또는 곡으로 단곡 레이팅과 전체 상승량을 계산합니다.")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.rename(song="곡제목", difficulty="난이도", constant="상수", user="유저", handle="핸들")
    @app_commands.describe(user="공개 기록을 조회할 Discord 사용자", handle="마이시프트 핸들 또는 프로필 URL")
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
        await ui.start(i)
        try:
            if user is not None and handle:
                raise ValueError(maishift.ONE_TARGET)
            catalogue = index()
            chart, s, level = choose(catalogue, song, difficulty, constant)
            try:
                data = await asyncio.to_thread(maishift.compatible_player, i.user.id, user, handle)
                if data and catalogue is None:
                    raise ui.Problem("곡 데이터를 준비 중입니다.")
                if data:
                    current = await asyncio.to_thread(maishift.current_index, catalogue, data)
                    if current is not catalogue:
                        chart, s, level = choose(current, song, difficulty, constant)
                    player = await asyncio.to_thread(build_player, current, data)
                else:
                    player = None
            except ui.Problem:
                if not user and not handle:
                    pages = await asyncio.to_thread(rating_pages, level, chart, s)
                    await ui.result(i, embed=pages[0], view=Pager(pages, i.user.id))
                raise
            pages = await asyncio.to_thread(rating_pages, level, chart, s, player)
            await ui.result(
                i, private=bool(data and not (user or handle)), embed=pages[0], view=Pager(pages, i.user.id)
            )
        except ui.Problem as e:
            await ui.failure(i, e)
        except ValueError as e:
            await i.edit_original_response(content=str(e))

    compute.autocomplete("song")(autocomplete)

    @tree.command(name="딱코계산", description="개인 기록으로 목표 레이팅에 맞는 플레이 조합을 찾습니다.")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.rename(target="목표레이팅", user="유저", handle="핸들")
    @app_commands.describe(user="공개 기록을 조회할 Discord 사용자", handle="마이시프트 핸들 또는 프로필 URL")
    async def exact(
        i: discord.Interaction,
        target: app_commands.Range[int, 1],
        user: discord.User | None = None,
        handle: str = "",
    ):
        await ui.start(i, public=True)
        try:
            data, private = await asyncio.to_thread(
                maishift.shareable_player, i.user.id, user, handle
            )
            if not data:
                raise ValueError("/마이시프트 연동을 실행하거나 공개 핸들을 입력하세요.")
            if not isinstance(data.get("rating"), int):
                raise ui.Problem("현재 레이팅 정보가 없습니다.")
            if data["rating"] >= target and not data.get("stale"):
                label = f"@{data['handle']} · " if data.get("handle") else ""
                message = f"{label}이미 달성했습니다. 현재 {data['rating']} · 목표 {target}\n{maishift.NOTICE}"
                if private:
                    return await ui.private_reply(i, message)
                return await i.edit_original_response(content=message, allowed_mentions=discord.AllowedMentions.none())
            if index() is None:
                raise ui.Problem("곡 데이터를 준비 중입니다.")
            current = await asyncio.to_thread(maishift.current_index, index(), data)
            player = await asyncio.to_thread(build_player, current, data)
            await show_combos(i, player, target, 0, busy, private=private)
        except ui.Problem as e:
            await ui.failure(i,e)
        except ValueError as e:
            await ui.private_reply(i, str(e))
