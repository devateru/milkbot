"""Discord filters, paginated distribution and private player commands."""

import asyncio
from io import BytesIO

import discord
from discord import app_commands

import distribution as stats
import maimai_image as art
import maishift
import interactions as ui


def distribution_embed(result, page):
    title = "달성률 분포" + (f" · @{result.handle}" if result.handle else "")
    embed = discord.Embed(title=title, description=result.header, color=0xFA957E)
    for song, s, ratio, checked, _, _ in result.rows[page * 10 : page * 10 + 10]:
        n = round((ratio or 0) * 12 / 100)
        bar = "█" * n + "░" * (12 - n)
        title = discord.utils.escape_markdown(song["title"])[:170]
        embed.add_field(
            name=("☑ " if checked else "") + title + " · " + stats.chart_label(s),
            value=f"`{bar}`  **{stats.ratio_label(ratio)}**",
            inline=False,
        )
    pages = (len(result.rows) + 9) // 10
    embed.set_footer(
        text=f"{page + 1} / {pages}  ·  전체 평균 졸업률 {stats.ratio_label(result.average)}\n{maishift.NOTICE}"
        + ("\n" + result.note if result.note else "")
    )
    return embed


async def images(interaction, result, offset=0, *, top15=False, private=False, size=None):
    await ui.start(interaction)
    end = min(len(result.rows), 15) if top15 else len(result.rows)
    limit = getattr(interaction, "filesize_limit", 8 << 20)
    size = size or min(end, art.row_limit(result.header))
    files = []
    first = offset
    while offset < end and len(files) < 5:
        raw, n = await asyncio.to_thread(art.list_page, result, offset, limit, top15=top15, size=size)
        if n < min(end - offset, size):
            if first:
                raise ui.Problem("이미지 크기 제한이 바뀌었습니다. 전체 이미지를 다시 요청하세요.")
            if files:
                offset = first
                files.clear()
            size = n
            continue
        files.append(discord.File(BytesIO(raw), filename=f"list-{offset + 1}-{offset + n}.png"))
        offset += n
    view = ui.View(timeout=600)
    if offset < end:
        button = discord.ui.Button(label=f"이미지 계속 받기 ({offset + 1}번부터)")

        async def more(i):
            if private and i.user.id != interaction.user.id:
                return await i.response.send_message("본인만 열 수 있습니다.", ephemeral=True)
            await images(i, result, offset, top15=top15, private=private, size=size)

        button.callback = more
        view.add_item(button)
    await ui.result(interaction, files=files, view=view, private=private)


class Pages(ui.View):
    def __init__(self, result, uid, private=False):
        super().__init__(timeout=600)
        self.result = result
        self.uid = uid
        self.private = private
        self.page = 0
        self.prev.disabled = True
        self.next.disabled = len(result.rows) <= 10

    def embed(self):
        self.prev.disabled = self.page == 0
        self.next.disabled = (self.page + 1) * 10 >= len(self.result.rows)
        return distribution_embed(self.result, self.page)

    async def interaction_check(self, i):
        if not self.private and (i.data or {}).get("custom_id") in (self.full.custom_id, self.top.custom_id):
            return True
        if i.user.id == self.uid:
            return True
        await i.response.send_message("명령어를 실행한 사용자만 조작할 수 있습니다.", ephemeral=True)
        return False

    @discord.ui.button(label="이전 페이지")
    async def prev(self, i, b):
        self.page = max(0, self.page - 1)
        await i.response.edit_message(embed=self.embed(), view=self)

    @discord.ui.button(label="다음 페이지")
    async def next(self, i, b):
        self.page = min((len(self.result.rows) - 1) // 10, self.page + 1)
        await i.response.edit_message(embed=self.embed(), view=self)

    @discord.ui.button(label="상위 15개 이미지", style=discord.ButtonStyle.primary, row=1)
    async def top(self, i, b):
        await images(i, self.result, top15=True, private=self.private)

    @discord.ui.button(label="전체 이미지", style=discord.ButtonStyle.primary, row=1)
    async def full(self, i, b):
        await images(i, self.result, private=self.private)


async def distribute(i, index, *values, user=None, handle="", include_updated=False, personal_defaults=False):
    await ui.start(i)
    try:
        if index is None:
            raise ui.Problem("곡 데이터를 준비 중입니다.")
        auto = not values
        explicit = bool(user or handle)
        data = None
        private = False
        if auto or explicit or not all(values[:3]) or personal_defaults:
            lookup = maishift.compatible_player if auto else maishift.target_player
            if not explicit:
                session = await asyncio.to_thread(maishift.load, i.user.id)
                handle = (session or {}).get("handle") or ""
            try:
                data = await asyncio.to_thread(lookup, i.user.id, user, handle)
            except ValueError as exc:
                if explicit or not handle or str(exc) != maishift.NO_PUBLIC:
                    raise
                handle = ""
                data = await asyncio.to_thread(lookup, i.user.id)
            private = bool(data and not (user or handle))
        if (auto or personal_defaults) and not data:
            raise ValueError(stats.MANUAL)
        if auto:
            index = await asyncio.to_thread(maishift.current_index, index, data)
        options = stats.filters(data, *values)
        result = await asyncio.to_thread(
            stats.query, index.songs, data, options, preset=auto, include_updated=include_updated
        )
        view = Pages(result, i.user.id, private)
        await ui.result(i, embed=view.embed(), view=view, private=private)
    except ui.Problem as e:
        await ui.failure(i, e)
    except ValueError as e:
        await i.followup.send(str(e), ephemeral=True)


class DistributionModal(ui.Modal, title="달성률분포 필터"):
    def __init__(self, index, user=None, handle="", data=None, include_updated=False):
        super().__init__(timeout=300)
        self.index = index
        self.user = user
        self.handle = handle
        self.include_updated = include_updated
        defaults = [None, None, None]
        if data and type(data.get("rating")) is int:
            defaults[1:] = [str(data["rating"]), str(data["rating"] + 250)]
            try:
                a, b = stats.automatic(data, "new")
                if (a, b) == stats.automatic(data, "old"):
                    defaults[0] = f"{a / 10:.1f}~{b / 10:.1f}"
            except ValueError:
                pass
        self.defaults = defaults if not (user or handle) else []
        for name, hint, n in [
            ("채보 상수 범위", "13.9~14.2", 12),
            ("최소 레이팅", "15740", 5),
            ("최대 레이팅 (미포함)", "15990", 5),
        ]:
            self.add_item(
                discord.ui.Label(
                    text=name,
                    description="기록이 있으면 빈칸은 자동 계산",
                    component=discord.ui.TextInput(
                        required=False, placeholder=hint, max_length=n, default=defaults[len(self.children)]
                    ),
                )
            )
        for name, values in [("정렬 기준", {s: "≥ " + s for s in stats.SORTS}), ("수록 구분", stats.ERAS)]:
            self.add_item(
                discord.ui.Label(
                    text=name,
                    component=discord.ui.Select(
                        options=[
                            discord.SelectOption(label=v, value=k, default=j == 0)
                            for j, (k, v) in enumerate(values.items())
                        ]
                    ),
                )
            )

    async def on_submit(self, i):
        fields = [label.component for label in self.children]
        await distribute(
            i,
            self.index,
            *(f.value.strip() for f in fields[:3]),
            *(f.values[0] for f in fields[3:]),
            user=self.user,
            handle=self.handle,
            include_updated=self.include_updated,
            personal_defaults=any(v and field.value.strip() == v for field, v in zip(fields, self.defaults)),
        )


class Confirm(ui.Modal, title="마이시프트 연동 확인"):
    pin = discord.ui.Label(
        text="본인이 인증한 브라우저의 확인 번호",
        component=discord.ui.TextInput(min_length=10, max_length=10),
    )

    def __init__(self, state):
        super().__init__(timeout=600)
        self.state = state

    async def on_submit(self, i):
        await ui.start(i)
        try:
            item = maishift.consume(self.state, i.user.id, self.pin.component.value)
            await asyncio.to_thread(maishift.finish, item)
            reply = "연동했습니다. /마이시프트 기록으로 확인하세요."
        except ui.Problem as e:
            return await ui.failure(i, e)
        except ValueError as e:
            reply = str(e)
        await i.followup.send(reply, ephemeral=True)


class Link(ui.View):
    def __init__(self, uid):
        super().__init__(timeout=600)
        self.state, url = maishift.start(uid)
        self.add_item(discord.ui.Button(label="마이시프트 열기", url=url))

    @discord.ui.button(label="확인 번호 입력", style=discord.ButtonStyle.primary)
    async def confirm(self, i, b):
        await i.response.send_modal(Confirm(self.state))


def register(tree, index, ready):
    @tree.command(name="달성률분포", description="국제판 레이팅 구간별 달성률을 비교합니다.")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.rename(options="옵션", include_updated="갱신곡포함", user="유저", handle="핸들")
    @app_commands.describe(include_updated="이미 갱신한 채보도 결과에 포함할지 선택합니다.")
    @app_commands.describe(user="공개 기록을 조회할 Discord 사용자", handle="마이시프트 핸들 또는 프로필 URL")
    async def distribution(
        i: discord.Interaction,
        options: bool = False,
        include_updated: bool = False,
        user: discord.User | None = None,
        handle: str = "",
    ):
        if user is not None and handle:
            return await i.response.send_message(maishift.ONE_TARGET, ephemeral=True)
        if options:
            try:
                cached_handle = handle
                if not (user or handle):
                    session = await asyncio.to_thread(maishift.load, i.user.id)
                    cached_handle = (session or {}).get("handle") or ""
                data = await asyncio.to_thread(maishift.cached_player, i.user.id, user, cached_handle)
            except ui.Problem as e:
                return await ui.failure(i, e)
            except ValueError as e:
                return await i.response.send_message(str(e), ephemeral=True)
            await i.response.send_modal(DistributionModal(index(), user, handle, data, include_updated))
        else:
            await distribute(i, index(), user=user, handle=handle, include_updated=include_updated)

    group = app_commands.Group(
        name="마이시프트",
        description="마이시프트 데이터로 기록을 조회합니다. 밀크봇은 SEGA와 관계없는 비공식 봇입니다.",
        allowed_installs=app_commands.AppInstallationType(guild=True, user=True),
        allowed_contexts=app_commands.AppCommandContext(guild=True, dm_channel=True, private_channel=True),
    )
    tree.add_command(group)

    @group.command(name="연동", description="내 국제판 기록 읽기 권한을 연결합니다.")
    async def link(i: discord.Interaction):
        if not ready():
            await i.response.send_message("관리자의 마이시프트 OAuth 설정이 필요합니다.", ephemeral=True)
            return
        await i.response.send_message(
            "마이시프트에서 인증한 다음 확인 번호를 입력하세요. 링크와 번호를 공유하지 마세요.\n"
            "연동하면 다른 사용자가 Discord에서 회원님을 지정해 연동된 핸들과 마이시프트 공개 기록을 조회할 수 있습니다. 비공개 기록은 본인만 볼 수 있습니다.\n"
            "레이팅 계산과 개인 기록 비교에 사용합니다. 인증 정보와 기록은 암호화하며 기록은 약 하루 보관합니다. "
            "/마이시프트 해제로 삭제할 수 있습니다.\n" + maishift.NOTICE,
            view=Link(i.user.id),
            ephemeral=True,
        )

    @group.command(name="해제", description="계정 연동을 해제하고 저장한 기록을 삭제합니다.")
    async def unlink(i: discord.Interaction):
        await ui.start(i)
        for key, item in list(maishift.pending.items()):
            if item["uid"] == i.user.id:
                maishift.pending.pop(key)
        try:
            reply = await asyncio.to_thread(maishift.unlink, i.user.id)
        except ui.Problem as e:
            return await ui.failure(i, e)
        except ValueError as e:
            reply = str(e)
        await i.followup.send(reply, ephemeral=True)

    @group.command(name="기록", description="현재 레이팅과 B35·B15 또는 곡별 달성률을 조회합니다.")
    @app_commands.rename(song="곡", user="유저", handle="핸들")
    @app_commands.describe(user="공개 기록을 조회할 Discord 사용자", handle="마이시프트 핸들 또는 프로필 URL")
    async def records(
        i: discord.Interaction, song: str = "", user: discord.User | None = None, handle: str = ""
    ):
        await ui.start(i)
        try:
            data = await asyncio.to_thread(maishift.target_player, i.user.id, user, handle)
            if not data:
                raise ValueError("/마이시프트 연동을 실행하거나 공개 핸들을 입력하세요.")
            rows = {r["chartId"]: r for r in data["records"]}
            if song:
                from song_lookup import normalize

                query = normalize(song)
                ids = set()
                if index():
                    for option in index().autocomplete(song):
                        chart, kind = index().selections[option["value"]]
                        ids.update(s.get("chartId") for s in chart["sheets"] if s["type"] == kind)
                groups = [
                    (
                        "곡별 달성률",
                        [k for k, r in rows.items() if query in normalize(r["title"]) or k in ids],
                    )
                ]
            else:
                groups = [("B35", data["best"]["old"]), ("B15", data["best"]["new"])]
            title = "마이시프트 기록" + (f" · @{data['handle']}" if data.get("handle") else "")
            if data.get("stale"):
                raise ui.Problem("최신 개인 기록을 조회하지 못했습니다.")
            summary = f"레이팅 {data['rating']} · {data['syncedAt']}"
            embed = discord.Embed(title=title, description=summary, color=0xFA957E)
            lines = [title, summary]
            for name, keys in groups:
                lines.append("\n" + name)
                top = []
                for k in keys:
                    if k in rows:
                        r = rows[k]
                        info = f"{r['type']} {r['difficulty']} {r['internalLevel'] / 10:.1f} · {r['achievement'] / 10000:.4f}% · {r['rating']}"
                        lines.append(f"{r['title']} · {info}")
                        if len(top) < 3:
                            top.append(f"{discord.utils.escape_markdown(r['title'][:80])} · {info}")
                embed.add_field(name=name, value="\n".join(top) or "해당 기록이 없습니다.", inline=False)
            embed.set_footer(text="전체 기록은 첨부 파일에서 확인하세요 · " + maishift.NOTICE)
            await ui.result(
                i,
                embed=embed,
                file=discord.File(BytesIO("\n".join(lines).encode("utf-8-sig")), filename="records.txt"),
                private=not (user or handle),
            )
        except ui.Problem as e:
            await ui.failure(i, e)
        except ValueError as e:
            await i.followup.send(str(e), ephemeral=True)
