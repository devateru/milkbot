from dataclasses import dataclass, field, asdict
import json
import re
from maimai_db import connect, VERSIONS

import discord
import interactions as ui


# =========================================================
# 필터 기본값
# =========================================================

CATEGORY_OPTIONS = [
    ("팝/애니", "POPS＆アニメ"),
    ("보카로", "niconico＆ボーカロイド"),
    ("동방", "東方Project"),
    ("버라이어티", "ゲーム＆バラエティ"),
    ("마이마이", "maimai"),
    ("게키츄", "オンゲキ＆CHUNITHM"),
]

ALL_CATEGORIES = {value for _, value in CATEGORY_OPTIONS}


TYPE_OPTIONS = [
    ("DX", "dx"),
    ("STD", "std"),
]

DEFAULT_TYPES = {
    "dx",
    "std",
}


DIFFICULTY_OPTIONS = [
    ("BAS", "basic"),
    ("ADV", "advanced"),
    ("EXP", "expert"),
    ("MAS", "master"),
    ("Re:MAS", "remaster"),
]

DEFAULT_DIFFICULTIES = {
    "master",
    "remaster",
}


# UTAGE는 일반 장르와 별도 카테고리로 처리
UTAGE_CATEGORY = "宴会場"


# =========================================================
# 버전
# 실제 data.json 값과 다르면 여기만 수정
# =========================================================

OLD_VERSIONS = list(VERSIONS[:13])
NEW_VERSIONS = list(VERSIONS[13:-1])
ALL_VERSIONS = set(OLD_VERSIONS + NEW_VERSIONS)


@dataclass
class FilterState:
    # 카테고리 기본 전체 ON
    categories: set[str] = field(default_factory=lambda: ALL_CATEGORIES.copy())

    # DX / STD 기본 전체 ON
    types: set[str] = field(default_factory=lambda: DEFAULT_TYPES.copy())

    # 기본 MAS / Re:MAS ON
    difficulties: set[str] = field(default_factory=lambda: DEFAULT_DIFFICULTIES.copy())

    # UTAGE 기본 OFF
    utage: bool = False
    era: str = ""

    # 버전 기본 전체 ON
    versions: set[str] = field(default_factory=lambda: ALL_VERSIONS.copy())

    # 1P 난이도
    diff_min: float = 1.0
    diff_max: float = 15.0

    # 2P 난이도 종류
    p2_difficulties: set[str] = field(default_factory=set)

    # 2P 범위
    p2_diff_min: float = 1.0
    p2_diff_max: float = 15.0

    # 사용자가 2P 범위를 직접 건드렸는지
    # 기본값 1~15 때문에 자동으로 P2 검색이 켜지는 것을 방지
    p2_range_touched: bool = False


# =========================================================
# 난이도 입력 Modal


def save_preset(uid, state):
    with connect() as db:
        db.execute("REPLACE INTO presets VALUES(?,?)", (uid, json.dumps(asdict(state), default=sorted)))


def preset(uid):
    with connect() as db:
        row = db.execute("SELECT data FROM presets WHERE user=?", (uid,)).fetchone()
    if not row:
        return FilterState()
    return FilterState(**{k: set(v) if isinstance(v, list) else v for k, v in json.loads(row[0]).items()})


def build_result(s):
    pair = bool(s.p2_difficulties or s.p2_range_touched)
    return dict(
        category=[UTAGE_CATEGORY] if s.utage else list(s.categories),
        type_=["utage"] if s.utage else list(s.types),
        difficulty=None if s.utage else list(s.difficulties),
        version=list(s.versions),
        era=s.era,
        diff_min=s.diff_min,
        diff_max=s.diff_max,
        p2_difficulty=list(s.p2_difficulties) or None,
        p2_diff_min=s.p2_diff_min if pair else None,
        p2_diff_max=s.p2_diff_max if pair else None,
    )


def limits(value):
    m = re.fullmatch(r"\s*(\d{1,2}(?:\.\d)?)\s*[~-]\s*(\d{1,2}(?:\.\d)?)\s*", value)
    if not m or not 1 <= float(m[1]) <= float(m[2]) <= 15:
        raise ValueError("상수는 1.0~15.0 범위에서 13.9~14.2처럼 입력하세요.")
    return float(m[1]), float(m[2])


class SongFilterView(ui.View):
    def __init__(self, user_id, draw, state=None):
        super().__init__(timeout=300)
        self.user_id = user_id
        self.draw = draw
        self.state = state or preset(user_id)

    def summary(self):
        s = self.state
        main = (
            "UTAGE"
            if s.utage
            else " · ".join(
                ", ".join(k for k, v in choices if v in selected)
                for choices, selected in [
                    (CATEGORY_OPTIONS, s.categories),
                    (TYPE_OPTIONS, s.types),
                    (DIFFICULTY_OPTIONS, s.difficulties),
                ]
            )
        )
        era = {"": "전체", "new": "신곡", "old": "구곡"}[s.era]
        versions = (
            "전체" if s.versions == ALL_VERSIONS else ", ".join(v for v in VERSIONS if v in s.versions)
        )
        pair = "미사용"
        if s.p2_difficulties or s.p2_range_touched:
            pair = f"{', '.join(sorted(s.p2_difficulties)) or '전체'} · {s.p2_diff_min:.1f}~{s.p2_diff_max:.1f}"
        return (
            f"**랜덤선곡**\n{main} · {era} · {s.diff_min:.1f}~{s.diff_max:.1f}\n버전 {versions}\n2P {pair}"
        )

    async def interaction_check(self, i):
        return i.user.id == self.user_id

    @discord.ui.button(label="선곡", style=discord.ButtonStyle.primary)
    async def submit(self, i, b):
        if await self.draw(i, build_result(self.state), panel=True):
            self.stop()

    @discord.ui.button(label="설정 확인")
    async def details(self, i, b):
        await i.response.send_message(self.summary(), ephemeral=True)

    @discord.ui.button(label="기본 설정")
    async def edit(self, i, b):
        await i.response.send_modal(SongModal(self))

    @discord.ui.button(label="버전 · 2P 설정")
    async def extra(self, i, b):
        await i.response.send_modal(SongModal(self, extra=True))

    @discord.ui.button(label="프리셋 저장", style=discord.ButtonStyle.success)
    async def save(self, i, b):
        save_preset(self.user_id, self.state)
        await i.response.send_message("다음 필터 화면에 이 설정을 불러옵니다.", ephemeral=True)


class SongModal(ui.Modal):
    def __init__(self, view, extra=False):
        super().__init__(title="버전 · 2P 설정" if extra else "랜덤선곡 필터", timeout=300)
        self.panel = view
        self.extra = extra
        s = view.state

        def select(title, choices, selected, optional=False, single=False):
            item = discord.ui.Select(
                options=[discord.SelectOption(label=k, value=v, default=v in selected) for k, v in choices],
                min_values=0 if optional else 1,
                max_values=1 if single else len(choices),
                required=not optional,
            )
            self.add_item(discord.ui.Label(text=title, component=item))

        if extra:
            for title, versions in [("maimai ~ FiNALE", OLD_VERSIONS), ("DX 이후", NEW_VERSIONS)]:
                select(title, [(v, v) for v in versions], s.versions, True)
            select("2P 난이도", DIFFICULTY_OPTIONS, s.p2_difficulties, True)
            self.add_item(
                discord.ui.Label(
                    text="2P 상수 범위",
                    description="난이도와 범위를 모두 비우면 2P 해제",
                    component=discord.ui.TextInput(
                        default=f"{s.p2_diff_min:.1f}~{s.p2_diff_max:.1f}" if s.p2_range_touched else None,
                        placeholder="예) 10.0~13.5",
                        required=False,
                        max_length=16,
                    ),
                )
            )
        else:
            select("장르", CATEGORY_OPTIONS, s.categories or ALL_CATEGORIES)
            select("채보 유형", TYPE_OPTIONS + [("UTAGE", "utage")], {"utage"} if s.utage else s.types)
            select("난이도", DIFFICULTY_OPTIONS, s.difficulties or DEFAULT_DIFFICULTIES)
            select(
                "신곡 / 구곡",
                [("전체", "all"), ("신곡만", "new"), ("구곡만", "old")],
                {s.era or "all"},
                single=True,
            )
            self.add_item(
                discord.ui.Label(
                    text="채보 상수 범위",
                    description="0.1 단위 · UTAGE는 장르와 난이도 선택 제외",
                    component=discord.ui.TextInput(
                        default=f"{s.diff_min:.1f}~{s.diff_max:.1f}", max_length=16
                    ),
                )
            )

    async def on_submit(self, i):
        if i.user.id != self.panel.user_id or self.panel.is_finished():
            return await i.response.send_message("필터를 다시 열어주세요.", ephemeral=True)
        fields = [x.component for x in self.children]
        choices = [set(x.values) for x in fields[:-1]]
        value = fields[-1].value.strip()
        s = self.panel.state
        try:
            if self.extra:
                versions = choices[0] | choices[1]
                if not versions:
                    raise ValueError("버전을 하나 이상 선택하세요.")
                s.p2_diff_min, s.p2_diff_max = limits(value) if value else (1.0, 15.0)
                s.p2_range_touched = bool(value)
                s.versions, s.p2_difficulties = versions, choices[2]
            else:
                categories, kinds, diffs, era = choices
                if "utage" in kinds and len(kinds) > 1:
                    raise ValueError("UTAGE는 단독으로 선택하세요.")
                s.diff_min, s.diff_max = limits(value)
                s.categories, s.difficulties = categories, diffs
                s.utage = "utage" in kinds
                s.types = DEFAULT_TYPES.copy() if s.utage else kinds
                s.era = era.pop()
                if s.era == "all":
                    s.era = ""
        except ValueError as exc:
            return await i.response.send_message(str(exc), ephemeral=True)
        if i.message:
            await i.response.edit_message(content="랜덤선곡 · 설정을 변경했습니다.", view=self.panel)
        else:
            await i.response.send_message("랜덤선곡 · 설정을 확인하거나 선곡하세요.", view=self.panel)
