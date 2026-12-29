import random
import requests
from song_presentation import enrich_song_catalog

DATA_URL = "https://dp4p6x0xfi5o9.cloudfront.net/maimai/data.json"


def get_data():
    response = requests.get(DATA_URL, timeout=20)
    response.raise_for_status()
    data = response.json()
    return data["songs"], data["updateTime"]


def search_chart(
    category=None,
    version=None,
    type_=("dx", "std"),
    difficulty=None,
    diff_min=None,
    diff_max=None,
    p2_difficulty=None,
    p2_diff_min=None,
    p2_diff_max=None,
    region="intl",
    songs=None,
    era=None,
):
    if songs is None:
        songs = enrich_song_catalog(get_data()[0], region)
    use_p2 = bool(p2_difficulty) or p2_diff_min is not None or p2_diff_max is not None
    results = []

    def matches(s, diffs, low, high):
        level = s.get("internalLevelValue")
        return (
            (not diffs or s["difficulty"] in diffs)
            and (low is None or level is not None and low <= level)
            and (high is None or level is not None and level <= high)
        )

    for song in songs:
        if category and song["category"] not in category:
            continue
        sheets = [
            {**s, **s.get("regionOverrides", {}).get(region, {})}
            for s in song["sheets"]
            if (not region or s["regions"].get(region)) and (not type_ or s["type"] in type_)
        ]
        selected = []
        for sheet in sheets:
            if version and sheet.get("version", song["version"]) not in version:
                continue
            if era and sheet.get("era") != era:
                continue
            if not matches(sheet, difficulty, diff_min, diff_max):
                continue
            if not use_p2:
                selected.append(sheet)
            else:
                p2 = [
                    s
                    for s in sheets
                    if s["type"] == sheet["type"] and matches(s, p2_difficulty, p2_diff_min, p2_diff_max)
                ]
                if p2:
                    selected.append({"p1_sheet": sheet, "p2_sheets": p2})
        if selected:
            results.append({**song, "sheets": selected})
    return results


def choose_chart(results):
    chart = random.choice(results)

    selected = random.choice(chart["sheets"])

    # 2P 조건으로 검색된 결과
    if "p1_sheet" in selected:
        p1_sheet = selected["p1_sheet"]
        p2_sheet = random.choice(selected["p2_sheets"])

    # 일반 1P 검색 결과
    else:
        p1_sheet = selected
        p2_sheet = None

    return chart, p1_sheet, p2_sheet
