"""One public route card and one owner-only editing message per editor."""

import asyncio
from dataclasses import replace
from io import BytesIO
import time
import discord

import interactions as ui
import combo
from combo import ERA, Goal, Plan, pct
import combo_tree
import mai_calculator as calc


def files(images):
    return [discord.File(BytesIO(data), filename=f"route-{i}.png") for i, data in enumerate(images, 1)]


def count_text(plan):
    if plan.final is None:
        return "탐색 제한 내 조합 없음" if plan.partial else "도달 가능한 조합 없음"
    extra = plan.final - plan.target
    kind = (
        ("확인한 최소 초과" if plan.partial else "최소 초과") + f" +{extra}" if extra > 0 else "정확히 일치"
    )
    return f"{kind} · {len(plan.paths):,}개" + (" 확인 · 일부 탐색" if plan.partial else "")


def calculate(p, target, ap, goals):
    return Plan(p, target, ap, goals, combo.cached_stats(p.current)).run()


class Session:
    def __init__(self, uid, plan, index, busy, private, refresh):
        self.uid = uid
        self.plan = plan
        self.index = index
        self.busy = busy
        self.private = private
        self.refresh = refresh
        self.expires = time.monotonic() + 600

    async def compute(self, goals, ap, *, reuse=False):
        async with self.busy:
            player = self.plan.p
            index = self.index
            if self.refresh:
                player, index = await asyncio.to_thread(self.refresh, player, index)
            if reuse and player is self.plan.p and index is self.index:
                return self.plan
            if player.current >= self.plan.target:
                raise ValueError("이미 목표를 달성했습니다. 다시 조회하세요.")
            plan = await asyncio.to_thread(calculate, player, self.plan.target, ap, tuple(goals))
            self.index = index
            return plan


class Owner(ui.View):
    def __init__(self, session):
        super().__init__(timeout=600)
        self.session = session
        self.working = False

    async def interaction_check(self, i):
        if i.user.id != self.session.uid:
            await i.response.send_message("명령어 실행자만 변경할 수 있습니다.", ephemeral=True)
            return False
        if self.is_finished() or time.monotonic() >= self.session.expires:
            await i.response.send_message("만료된 화면입니다. 딱코계산을 다시 실행하세요.", ephemeral=True)
            return False
        if self.working:
            await i.response.defer()
            return False
        ui.begin(i)
        return True


async def output(session, plan):
    images = await asyncio.to_thread(combo_tree.trees, plan, session.index)
    return dict(
        attachments=files(images),
        content=None if images else count_text(plan),
        embed=None,
        view=Routes(session),
    )


async def show(i, p, target, busy, index, private, refresh):
    edit = i.edit_original_response
    if private:
        message = await ui.private_reply(i, "추천 경로 계산 중…")
        edit = message.edit
    else:
        await edit(content="추천 경로 계산 중…")
    async with busy:
        plan = await asyncio.to_thread(calculate, p, target, 0, ())
    session = Session(i.user.id, plan, index, busy, private, refresh)
    await edit(**await output(session, plan))


class Routes(Owner):
    def __init__(self, session):
        super().__init__(session)
        plan = session.plan
        self.ap_count = plan.ap
        self.minus.disabled = plan.ap == 0
        self.plus.disabled = plan.ap >= 2 or plan.p.version < 25
        self.count.label = f"AP 개수: {plan.ap}개"

    @discord.ui.button(label="조합 만들기", style=discord.ButtonStyle.primary)
    async def create(self, i, b):
        s = self.session
        await ui.start(i)
        session = Session(s.uid, s.plan, s.index, s.busy, s.private, s.refresh)
        if s.refresh:
            try:
                session.plan = await session.compute((), s.plan.ap, reuse=True)
            except ui.Problem:
                raise
            except ValueError as exc:
                return await i.edit_original_response(content=str(exc))
        editor = Editor(session)
        await i.edit_original_response(embed=editor.home(), view=editor)

    async def adjust(self, i, delta):
        if self.working or self.is_finished():
            return await i.response.defer()
        self.working = True
        try:
            await i.response.defer(thinking=False)
            s = self.session
            plan = await s.compute((), s.plan.ap + delta)
            new = Session(s.uid, plan, s.index, s.busy, s.private, s.refresh)
            await i.edit_original_response(**await output(new, plan))
            self.stop()
        except ui.Problem:
            raise
        except ValueError as e:
            await i.followup.send(str(e), ephemeral=True)
        finally:
            self.working = False

    @discord.ui.button(label="-")
    async def minus(self, i, b):
        await self.adjust(i, -1)

    @discord.ui.button(label="AP 개수: 0개", disabled=True)
    async def count(self, i, b):
        await i.response.defer()

    @discord.ui.button(label="+")
    async def plus(self, i, b):
        await self.adjust(i, 1)


class Input(ui.Modal):
    def __init__(self, editor, title, label, handler, *, bulk=False, default=None):
        super().__init__(title=title, timeout=300)
        self.editor = editor
        self.handler = handler
        self.revision = editor.revision
        self.field = discord.ui.TextInput(
            style=discord.TextStyle.paragraph if bulk else discord.TextStyle.short,
            max_length=2000 if bulk else 100,
            default=default,
            placeholder="구곡 / 13.8 / SSS+ / 2개\n[DX] 系ぎて / Re:MASTER / 100%" if bulk else None,
        )
        self.add_item(discord.ui.Label(text=label, component=self.field))

    async def on_submit(self, i):
        if not await self.editor.interaction_check(i):
            return
        if self.revision != self.editor.revision:
            return await i.response.send_message(
                "편집 화면이 변경되었습니다. 다시 선택하세요.", ephemeral=True
            )
        try:
            await self.handler(i, self.field.value.strip())
        except ui.Problem:
            raise
        except ValueError as exc:
            await i.response.send_message(str(exc), ephemeral=True)


def merge(goals, g):
    goals = list(goals)
    if g.key is not None:
        goals = [other for other in goals if other.key != g.key]
    goals.append(g)
    return goals


class Editor(Owner):
    def __init__(self, session):
        super().__init__(session)
        self.revision = 0
        self.images = []
        self.pending = []
        self.batch = []

    @property
    def plan(self):
        return self.session.plan

    def button(self, label, callback, row=0, style=discord.ButtonStyle.secondary, disabled=False):
        item = discord.ui.Button(label=label, style=style, row=row, disabled=disabled)
        item.callback = callback
        self.add_item(item)

    def select(self, hint, options, callback, row, default=None):
        item = discord.ui.Select(
            placeholder=hint,
            row=row,
            options=[
                discord.SelectOption(label=str(label)[:100], value=str(k), default=k == default)
                for k, label in options
            ],
        )

        async def choose(i):
            await callback(i, item.values[0])

        item.callback = choose
        self.add_item(item)

    def modal(self, title, label, handler, **kw):
        async def open_modal(i):
            await i.response.send_modal(Input(self, title, label, handler, **kw))

        return open_modal

    def home(self):
        self.clear_items()
        plan = self.plan
        p = plan.p
        summary = f"{p.current:,} → {plan.target:,}  (+{plan.target - p.current})  ·  AP 최대 {plan.ap}개\n확정 후 **{plan.after:,}**  ·  남은 상승량 **+{max(0, plan.target - plan.after)}**\n"
        if plan.after > plan.target:
            summary += f"확정 목표만으로 {plan.after - plan.target}점 초과"
        else:
            summary += count_text(plan)
        embed = discord.Embed(
            title="조합 만들기" + (f" · @{p.handle}" if p.handle else ""), description=summary, color=0xFA957E
        )
        for fixed, label in [(True, "확정 목표"), (False, "선택 후보")]:
            lines = [
                f"{n + 1}. {discord.utils.escape_markdown(g.label(p))}"
                for n, g in enumerate(plan.goals)
                if g.fixed == fixed
            ]
            text = "\n".join(lines) or "—"
            while len(text) > 1000:
                pos = text.rfind("\n", 0, 1000)
                embed.add_field(name=label, value=text[:pos], inline=False)
                text = text[pos + 1 :]
            embed.add_field(name=label, value=text, inline=False)
        self.button("상수로 추가", self.constant)
        self.button("곡 검색", self.modal("곡 검색", "곡명 또는 별명", self.search))
        self.button("갱신 추천곡", self.upgrades)
        self.button("일괄 추가", self.modal("일괄 추가", "한 줄에 한 목표", self.bulk, bulk=True))
        if plan.goals:
            self.select(
                "등록한 목표 수정 · 삭제",
                [(n, f"{n + 1}. {g.label(p)}") for n, g in enumerate(plan.goals)],
                self.manage,
                1,
            )
        self.button("그래프 생성", self.graph, 2, discord.ButtonStyle.primary, not plan.paths)
        self.button("조합 목록", self.listing, 2, disabled=not plan.paths)
        if self.images and not self.session.private:
            self.button("결과 공유", self.share, 2, discord.ButtonStyle.success)
        embed.set_footer(text="maishift 데이터")
        return embed

    async def panel(self, i, title, description=""):
        self.revision += 1
        self.button("편집으로", self.back, 4)
        await i.response.edit_message(
            embed=discord.Embed(title=title, description=description, color=0xFA957E),
            view=self,
            attachments=[],
        )

    async def back(self, i):
        self.revision += 1
        await i.response.edit_message(embed=self.home(), view=self, attachments=files(self.images))

    async def recalc(self, i, goals, *, manual=False):
        if self.working:
            return await i.response.defer()
        if len(goals) > 25 or sum(g.count for g in goals) > 25:
            return await i.response.send_message(
                "한 편집에서 최대 25개 성과를 등록할 수 있습니다.", ephemeral=True
            )
        self.working = True
        try:
            await i.response.defer(thinking=False)
            s = self.session
            plan = await s.compute(goals, self.plan.ap, reuse=manual)
            images = []
            if plan.paths and (manual or not plan.partial and len(plan.paths) <= 8):
                images = await asyncio.to_thread(combo_tree.trees, plan, s.index, True)
            self.images = images
            s.plan = plan
            self.revision += 1
            await i.edit_original_response(embed=self.home(), attachments=files(images), view=self)
        except ui.Problem:
            raise
        except ValueError as exc:
            await i.followup.send(str(exc), ephemeral=True)
        finally:
            self.working = False

    async def graph(self, i):
        await self.recalc(i, self.plan.goals, manual=True)

    async def share(self, i):
        if self.session.private or not self.images or i.user.id != self.session.uid or self.working:
            return await i.response.send_message("공개 가능한 결과가 없습니다.", ephemeral=True)
        self.working = True
        try:
            await ui.start(i, public=True)
            s = self.session
            if s.refresh:
                player, index = await asyncio.to_thread(s.refresh, self.plan.p, s.index)
                if (
                    player.records != self.plan.p.records
                    or player.version != self.plan.p.version
                    or player.charts != self.plan.p.charts
                ):
                    return await ui.private_reply(i, "기록이 변경되었습니다. 그래프를 다시 생성하세요.")
            await i.edit_original_response(attachments=files(self.images))
        except ui.Problem:
            raise
        except ValueError as exc:
            await ui.private_reply(i, str(exc))
        finally:
            self.working = False

    async def listing(self, i, page=0):
        paths = self.plan.ranked()
        path = paths[page]
        self.clear_items()

        async def prev(i):
            await self.listing(i, page - 1)

        async def nxt(i):
            await self.listing(i, page + 1)

        self.button("이전", prev, disabled=page == 0)
        self.button("다음", nxt, disabled=page + 1 >= len(paths))
        lines = []
        for m, delta in combo.gains(self.plan.p, path):
            c = m.chart
            name = c.title[:22] + " " + c.label if c.id in self.plan.named else ERA[c.era]
            lines.append(
                f"{discord.utils.escape_markdown(name)} {c.level / 10:.1f} · {pct(m.score)}{' AP' if m.ap else ''} (+{delta})"
            )
        await self.panel(
            i, f"조합 {page + 1} / {len(paths)} · " + count_text(self.plan), "\n".join(lines)[:4000]
        )

    async def constant(self, i):
        e = max(ERA, key=lambda k: self.plan.skill.mean[k])
        level = max(10, min(150, round(self.plan.skill.mean[e]) or 130))
        await self.choose_goal(i, Goal(e, level, calc.CAP))

    async def choose_goal(self, i, g, position=None):
        self.clear_items()
        p = self.plan.p

        async def change(i, **kwargs):
            await self.choose_goal(i, replace(g, **kwargs), position)

        if g.key is None:
            band = g.level // 10
            self.select("수록 구분", ERA.items(), lambda i, v: change(i, era=v), 0, g.era)
            self.select(
                "상수 범위",
                [(j, f"{j}.0 ~ {j}.9" if j < 15 else "15.0") for j in range(1, 16)],
                lambda i, v: change(i, level=int(v) * 10),
                1,
                band,
            )
            self.select(
                "채보 상수",
                [(k, f"{k / 10:.1f}") for k in range(band * 10, min(151, band * 10 + 10))],
                lambda i, v: change(i, level=int(v)),
                2,
                g.level,
            )
        ranks = [(score, name) for name, score in reversed(combo.RANKS.items())]
        if self.plan.ap:
            ranks.insert(0, (combo.AP, "AP"))
        self.select("목표 랭크", ranks, lambda i, v: change(i, score=int(v)), 3, g.score)

        async def toggle(i):
            await change(i, fixed=not g.fixed)

        async def custom(i, text):
            await change(i, score=combo.parse_score(text))

        async def quantity(i, text):
            if not text.isdecimal() or not 1 <= int(text) <= 25:
                raise ValueError("1~25 사이의 정수를 입력하세요.")
            await change(i, count=int(text))

        async def submit(i):
            goals = list(self.plan.goals)
            if position is None:
                goals = merge(goals, g)
            else:
                goals[position] = g
            await self.recalc(i, goals)

        self.button("목표 추가" if position is None else "변경 저장", submit, 4, discord.ButtonStyle.primary)
        self.button("후보로 변경" if g.fixed else "확정으로 변경", toggle, 4)
        self.button("달성률", self.modal("달성률 입력", "목표 달성률", custom, default=pct(g.score)), 4)
        if g.key is None:
            self.button(
                f"개수 {g.count}", self.modal("개수 변경", "채보 개수", quantity, default=str(g.count)), 4
            )
        await self.panel(
            i, "확정 목표" if g.fixed else "선택 후보", discord.utils.escape_markdown(g.label(p))
        )

    async def manage(self, i, key):
        n = int(key)
        g = self.plan.goals[n]
        self.clear_items()
        self.button("수정", lambda i: self.choose_goal(i, g, n))
        self.button(
            "삭제",
            lambda i: self.recalc(i, [x for j, x in enumerate(self.plan.goals) if j != n]),
            style=discord.ButtonStyle.danger,
        )
        await self.panel(i, "목표 관리", discord.utils.escape_markdown(g.label(self.plan.p)))

    async def search(self, i, query):
        charts = await asyncio.to_thread(combo.song_choices, self.session.index, self.plan.p, query)
        if not charts:
            raise ValueError("국제판에서 조회 가능한 채보가 없습니다.")
        await self.choices(
            i,
            "곡 · 채보 선택",
            [Goal(c.era, c.level, calc.CAP if c.ceiling == calc.CAP else 995000, c.id) for c in charts],
        )

    async def upgrades(self, i):
        goals = [
            Goal(m.chart.era, m.chart.level, combo.AP if m.ap else m.score, m.chart.id)
            for m in self.plan.upgrades
        ]
        if not goals:
            return await i.response.send_message("갱신 가능한 채보가 없습니다.", ephemeral=True)
        await self.choices(i, "갱신 추천곡", goals)

    async def choices(self, i, title, goals, page=0, bulk=False):
        self.clear_items()
        p = self.plan.p

        from collections import Counter

        names = Counter((p.charts[g.key].title, p.charts[g.key].label) for g in goals)
        artists = (
            {
                s.get("chartId"): song.get("artist", "")
                for song in self.session.index.songs
                for s in song["sheets"]
            }
            if any(n > 1 for n in names.values())
            else {}
        )

        def label(g):
            c = p.charts[g.key]
            v = calc.rating(c.level, g.score, g.score == combo.AP, p.version)
            gain = (
                p.total(self.plan.fixed + (calc.Move(c, g.score, v),)) - self.plan.after
                if all(m.chart.id != c.id for m in self.plan.fixed)
                else 0
            )
            target = "AP" if g.score == combo.AP else pct(g.score)
            name = c.title[:39]
            if names[c.title, c.label] > 1:
                name = f"{c.title[:22]} · {artists.get(c.id, '')[:14]} #{c.id}"
            return f"{name} · {c.label} {c.level / 10:.1f} · {target} (+{gain})"

        async def choose(i, v):
            g = goals[int(v)]
            if bulk:
                pending = self.pending.pop(0)
                self.batch[pending[0]] = g
                try:
                    await self.resolve(i)
                except ValueError as exc:
                    self.pending.insert(0, pending)
                    await i.response.send_message(str(exc), ephemeral=True)
            else:
                await self.choose_goal(i, g)

        self.select(
            "채보 선택",
            [(n, label(goals[n])) for n in range(page * 25, min(len(goals), page * 25 + 25))],
            choose,
            0,
        )
        if len(goals) > 25:
            self.button("이전", lambda i: self.choices(i, title, goals, page - 1, bulk), 1, disabled=not page)
            self.button(
                "다음",
                lambda i: self.choices(i, title, goals, page + 1, bulk),
                1,
                disabled=(page + 1) * 25 >= len(goals),
            )
        await self.panel(i, title, f"{page + 1} / {(len(goals) + 24) // 25} · {len(goals)}채보")

    async def bulk(self, i, text):
        if not text.strip() or len(text.splitlines()) > 25:
            raise ValueError("1~25줄을 입력하세요.")
        batch = {}
        pending = []
        for n, line in enumerate(text.splitlines(), 1):
            if not line.strip():
                continue
            try:
                options = await asyncio.to_thread(combo.parse_line, self.session.index, self.plan.p, line)
                if len(options) > 1:
                    pending.append((n, options))
                else:
                    batch[n] = options[0]
            except ValueError as exc:
                raise ValueError(f"{n}번째 줄 · {exc}") from None
        self.batch, self.pending = batch, pending
        await self.resolve(i)

    async def resolve(self, i):
        if self.pending:
            n, options = self.pending[0]
            return await self.choices(i, f"{n}번째 줄 · 채보 선택", options, bulk=True)
        goals = list(self.plan.goals)
        for n, g in sorted(self.batch.items()):
            goals = merge(goals, g)
            try:
                await asyncio.to_thread(Plan, self.plan.p, self.plan.target, self.plan.ap, goals)
            except ValueError as exc:
                raise ValueError(f"{n}번째 줄 · {exc}") from None
        await self.recalc(i, goals)
