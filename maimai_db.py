"""International catalogue, community data and CLI refresh. No Discord connection."""

import json
import logging
import os
from contextlib import contextmanager, closing
from collections import defaultdict
from pathlib import Path
import re
import sqlite3
import time
from urllib.parse import quote

from mai_calculator import era
import requests
from dotenv import load_dotenv

from song_lookup import SongLookup, normalize, read_aliases, ALIAS_PATH
from song_search import get_data

load_dotenv(".env")
DB = Path(os.getenv("MAIMAI_DB", "data/maimai.sqlite3"))
MANIFEST = "https://mai-notes.com/data/manifest.json"
VERSIONS = (
    "maimai",
    "maimai PLUS",
    "GreeN",
    "GreeN PLUS",
    "ORANGE",
    "ORANGE PLUS",
    "PiNK",
    "PiNK PLUS",
    "MURASAKi",
    "MURASAKi PLUS",
    "MiLK",
    "MiLK PLUS",
    "FiNALE",
    "maimaiでらっくす",
    "maimaiでらっくす PLUS",
    "Splash",
    "Splash PLUS",
    "UNiVERSE",
    "UNiVERSE PLUS",
    "FESTiVAL",
    "FESTiVAL PLUS",
    "BUDDiES",
    "BUDDiES PLUS",
    "PRiSM",
    "PRiSM PLUS",
    "CiRCLE",
    "CiRCLE PLUS",
    "MAGiCAL",
)
TYPES = {"STANDARD": "std", "DX": "dx", "standard": "std", "deluxe": "dx"}


@contextmanager
def connect():
    with closing(sqlite3.connect(DB, timeout=5)) as db, db:
        if os.name != "nt" and DB.stat().st_mode & 0o077:
            DB.chmod(0o600)
        yield db


def backup():
    with connect() as db, closing(sqlite3.connect(str(DB) + ".bak")) as dest:
        if os.name != "nt":
            Path(str(DB) + ".bak").chmod(0o600)
        db.backup(dest)


def migrate():
    DB.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with connect() as db:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == 1:
            return
        if version:
            raise ValueError("지원하지 않는 DB 버전")
        if DB.stat().st_size:
            backup()
        db.executescript("""
        BEGIN IMMEDIATE;
        CREATE TABLE IF NOT EXISTS songs(id TEXT PRIMARY KEY, data TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS sheets(song TEXT, kind TEXT, diff TEXT, data TEXT NOT NULL,
          shift_song INTEGER, chart INTEGER UNIQUE, notes_url TEXT, PRIMARY KEY(song,kind,diff));
        CREATE TABLE IF NOT EXISTS issues(source TEXT, id TEXT, reason TEXT);
        CREATE TABLE IF NOT EXISTS aliases(id INTEGER PRIMARY KEY AUTOINCREMENT, song TEXT, name TEXT,
          term TEXT UNIQUE, author INTEGER, created INTEGER);
        CREATE TABLE IF NOT EXISTS history(alias INTEGER, song TEXT, name TEXT, actor INTEGER, action TEXT, stamp INTEGER);
        CREATE TABLE IF NOT EXISTS presets(user INTEGER PRIMARY KEY, data TEXT);
        CREATE TABLE IF NOT EXISTS cache(key TEXT PRIMARY KEY, stamp REAL, data TEXT);
        CREATE TABLE IF NOT EXISTS state(key TEXT PRIMARY KEY, value TEXT);
        PRAGMA user_version=1;
        COMMIT;
        """)


def cache(key):
    with connect() as db:
        row = db.execute("SELECT stamp,data FROM cache WHERE key=?", (key,)).fetchone()
        return (time.time() - row[0], json.loads(row[1])) if row else (float("inf"), None)


def save_cache(key, data):
    with connect() as db:
        db.execute(
            "REPLACE INTO cache VALUES (?,?,?)", (key, time.time(), json.dumps(data, ensure_ascii=False))
        )


def alias_change(song, name, actor, alias_id=None):
    import unicodedata

    now = int(time.time())
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if alias_id:
            old = db.execute("SELECT song,name FROM aliases WHERE id=?", (alias_id,)).fetchone()
            if not old:
                raise ValueError("이미 제거된 별명입니다.")
            song = old[0]
        if name is None and alias_id:
            db.execute("DELETE FROM aliases WHERE id=?", (alias_id,))
            action, name = "remove", old[1]
        else:
            name = " ".join(unicodedata.normalize("NFKC", name).split())
            term = normalize(name)
            if (
                not 1 <= len(name) <= 40
                or not any(c.isalnum() for c in term)
                or re.search(r"[@<>]|https?://|discord\.gg", name, re.I)
                or any(unicodedata.category(c).startswith("C") for c in name)
            ):
                raise ValueError(
                    "문자나 숫자를 포함해 1~40자로 입력하세요. 멘션·링크·제어문자는 사용할 수 없습니다."
                )
            if db.execute("SELECT 1 FROM aliases WHERE term=?", (term,)).fetchone():
                raise ValueError("이미 등록된 별명입니다.")
            if alias_id:
                action = "edit"
                db.execute("UPDATE aliases SET name=?,term=? WHERE id=?", (name, term, alias_id))
            else:
                action = "create"
                alias_id = db.execute(
                    "INSERT INTO aliases(song,name,term,author,created) VALUES(?,?,?,?,?)",
                    (song, name, term, actor, now),
                ).lastrowid
        db.execute("INSERT INTO history VALUES(?,?,?,?,?,?)", (alias_id, song, name, actor, action, now))
        return alias_id, name, now


def identity(song, kind):
    return normalize(song["title"]), normalize(song["artist"] or ""), kind


def merge(songs, shift, manifest, prior):
    issues = []
    maps = defaultdict(list)
    notes = defaultdict(list)
    local = defaultdict(set)
    for song in songs:
        for sheet in song["sheets"]:
            local[identity(song, sheet["type"])].add(song["songId"])
    by_id = {}
    if shift:
        if shift["region"] != "intl" or not shift["songs"]:
            raise ValueError("국제판 곡 응답 오류")
        for row in shift["songs"]:
            maps[identity(row, TYPES[row["type"]])].append(row)
            by_id[row["id"]] = row
    if manifest:
        for row in manifest["charts"]:
            if row["has_chart_data"] and re.fullmatch(
                r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", row["id"]
            ):
                song = manifest["songs"][row["song_id"]]
                notes[
                    identity(song, TYPES[song["type"]]), row["difficulty"].lower().replace(":", "")
                ].append(row)
    catalog = []
    used = set()
    for song in songs:
        sid = song["songId"]
        keep = []
        for original in song["sheets"]:
            sheet = {**original, **original.get("regionOverrides", {}).get("intl", {})}
            sheet.pop("regionOverrides", None)
            kind, diff = sheet["type"], sheet["difficulty"]
            key = identity(song, kind)
            ident = (sid, kind, diff)
            before = prior.get(ident)
            candidates = maps[key]
            if before and before[0] in by_id:
                known = by_id[before[0]]
                if known in candidates:
                    candidates = [known]
            if shift and kind != "utage":
                if (
                    not all(key)
                    or len(candidates) != 1
                    or (len(local[key]) != 1 and not (before and before[0] == candidates[0]["id"]))
                ):
                    issues.append(("maishift", str(ident), "ambiguous" if candidates else "unmatched"))
                    if before and before[0] and before[0] not in by_id:
                        # A previously confirmed international release has been withdrawn.
                        continue
                else:
                    remote = candidates[0]
                    charts = [
                        c for c in remote["charts"] if c["difficulty"].lower().replace("_", "") == diff
                    ]
                    if len(charts) != 1:
                        issues.append(("maishift", str(ident), "missing or duplicate chart"))
                        continue
                    c = charts[0]
                    if type(c["id"]) is not int or c["id"] <= 0 or not 10 <= c["internalLevel"] <= 150:
                        raise ValueError("채보 데이터 오류")
                    used.add(c["id"])
                    sheet.update(
                        shiftSong=remote["id"],
                        chartId=c["id"],
                        internalLevelValue=c["internalLevel"] / 10,
                        internalLevel=f"{c['internalLevel'] / 10:.1f}",
                        level=c["level"],
                        ko=remote["titleTranslations"].get("ko", ""),
                        version=VERSIONS[remote["version"]],
                        regions={"intl": True},
                        era=era(remote["version"], shift["version"]),
                        arcadeLevel=sheet.get("internalLevelValue"),
                    )
            if not sheet["regions"].get("intl"):
                continue
            version = sheet.get("version") or song["version"]
            sheet.setdefault("era", "new" if version in ("CiRCLE", "CiRCLE PLUS") else "old")
            sheet["version"] = version
            if kind != "utage":
                rows = notes[key, diff]
                total = (sheet.get("noteCounts") or {}).get("total")
                rows = [r for r in rows if not total or not r.get("notes") or r["notes"] == total]
                if len(rows) == 1 and len(local[key]) == 1 and all(key):
                    sheet["notesUrl"] = "https://mai-notes.com/player/" + rows[0]["id"]
                elif rows or notes[key, diff]:
                    issues.append(("mai-notes", str(ident), "ambiguous or note count mismatch"))
                q = "　".join(
                    (
                        "maimai外部出力",
                        song["title"],
                        "DX" if kind == "dx" else "STD",
                        "Re:MASTER" if diff == "remaster" else diff.upper(),
                    )
                )
                sheet["external"] = "https://www.youtube.com/results?search_query=" + quote(q, safe="")
            keep.append(sheet)
        if keep:
            catalog.append({**song, "version": keep[0]["version"], "sheets": keep})
    if shift:
        for item in shift["songs"]:
            for c in item["charts"]:
                if c["id"] not in used:
                    issues.append(("maishift", str(c["id"]), "no arcade match"))
    return catalog, issues


def _changes(db, catalog, prior):
    # Compare parsed data so JSON key order never counts as a song edit.
    songs = {row["songId"]: {k: v for k, v in row.items() if k != "sheets"} for row in catalog}
    sheets = {(row["songId"], s["type"], s["difficulty"]): s for row in catalog for s in row["sheets"]}
    existing = set()
    modified = set()
    for sid, data in db.execute("SELECT id,data FROM songs"):
        existing.add(sid)
        if sid in songs and songs[sid] != json.loads(data):
            modified.add(sid)
    for sid, kind, diff, data in db.execute("SELECT song,kind,diff,data FROM sheets"):
        old = json.loads(data)
        old.pop("jacketUrl", None)
        old.pop("arcadeLevel", None)
        old.pop("source", None)  # Legacy constant provenance is not a chart change.
        current = sheets.get((sid, kind, diff), {})
        if sid in songs and {k:v for k,v in current.items() if k != "arcadeLevel"} != old:
            modified.add(sid)
    added = sheets.keys() - prior.keys()
    modified.update(sid for sid, _, _ in added if sid in existing)
    return dict(
        old_songs=len(existing),
        songs=len(songs),
        old_sheets=len(prior),
        sheets=len(sheets),
        added_songs=len(songs.keys() - existing),
        added_sheets=len(added),
        modified=len(modified),
        mapped=sum(bool(s.get("chartId")) for s in sheets.values()),
    )


def refresh(force=False, *, report=False, version_only=False):
    from maishift import public, Unavailable

    migrate()
    # SQLite releases this independent writer lock even after a killed CLI process.
    with closing(sqlite3.connect(str(DB) + ".lock", timeout=0)) as lock:
        lock.execute("BEGIN IMMEDIATE")
        with connect() as db:
            prior = {
                (s, k, d): (m, c)
                for s, k, d, m, c in db.execute("SELECT song,kind,diff,shift_song,chart FROM sheets")
            }
            previous = db.execute("SELECT count(*) FROM songs").fetchone()[0]
        if previous:
            backup()
        songs, _ = get_data()
        pending = {}
        shift = cache("songs")[1]
        if os.getenv("MAISHIFT_API_KEY"):
            try:
                shift = public(
                    "songs", 10, int(os.getenv("MAISHIFT_SONG_TTL", 43200)), force or version_only, pending=pending
                )
            except Unavailable:
                # Never publish a partial update over a working catalogue.
                if force or previous:
                    raise
                logging.warning("마이시프트 갱신 실패, 초기 목록은 사용 가능한 자료로 구성")
        elif not shift and any(v[0] for v in prior.values()):
            raise Unavailable("마이시프트 API 키와 캐시를 확인하세요.", reason="키 없음")
        age, manifest = cache("manifest")
        if not version_only and (force or age >= int(os.getenv("MAI_NOTES_TTL", 86400))):
            try:
                response = requests.get(MANIFEST, timeout=20)
                response.raise_for_status()
                data = response.json()
                if not data["songs"] or not data["charts"]:
                    raise ValueError()
                # Persist only identifiers and matching metadata.
                candidate = {
                    "songs": {
                        k: {f: v[f] for f in ("type", "title", "artist")} for k, v in data["songs"].items()
                    },
                    "charts": [
                        {f: r[f] for f in ("id", "song_id", "difficulty", "has_chart_data", "notes")}
                        for r in data["charts"]
                        if r["has_chart_data"]
                    ],
                }
                if manifest and len(candidate["charts"]) < len(manifest["charts"]) * 0.9:
                    raise ValueError()
                manifest = candidate
                pending["manifest"] = manifest
                del data
            except (requests.RequestException, ValueError, KeyError):
                logging.warning("mai-notes 갱신 실패")
                if previous and not manifest:
                    raise ValueError("mai-notes 목록 없음") from None
        catalog, issues = merge(songs, shift, manifest, prior)
        if (
            not catalog
            or len(catalog) < previous * 0.9
            or sum(len(row["sheets"]) for row in catalog) < len(prior) * 0.9
            or (shift and not any(s.get("chartId") for row in catalog for s in row["sheets"]))
        ):
            raise ValueError("불완전한 목록으로 갱신을 중단합니다.")
        with connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if report:
                result = _changes(db, catalog, prior)
            db.execute("CREATE TEMP TABLE current(song,kind,diff,PRIMARY KEY(song,kind,diff))")
            for row in catalog:
                sid = row["songId"]
                sheets = row.pop("sheets")
                db.execute(
                    """INSERT INTO songs VALUES(?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data
                              WHERE data<>excluded.data""",
                    (sid, json.dumps(row, ensure_ascii=False)),
                )
                for s in sheets:
                    key = (sid, s["type"], s["difficulty"])
                    db.execute("INSERT INTO current VALUES(?,?,?)", key)
                    db.execute(
                        """INSERT INTO sheets VALUES(?,?,?,?,?,?,?) ON CONFLICT(song,kind,diff)
                     DO UPDATE SET data=excluded.data,shift_song=excluded.shift_song,chart=excluded.chart,
                     notes_url=excluded.notes_url WHERE data<>excluded.data""",
                        (
                            *key,
                            json.dumps(s, ensure_ascii=False),
                            s.get("shiftSong"),
                            s.get("chartId"),
                            s.get("notesUrl"),
                        ),
                    )
            db.execute("DELETE FROM sheets WHERE (song,kind,diff) NOT IN (SELECT * FROM current)")
            db.execute("DELETE FROM songs WHERE id NOT IN (SELECT song FROM current)")
            db.execute("DELETE FROM issues")
            db.executemany("INSERT INTO issues VALUES(?,?,?)", issues)
            db.execute("REPLACE INTO state VALUES('updated',?)", (str(time.time()),))
            # Publish source snapshots only if the catalogue transaction also succeeds.
            for key, data in pending.items():
                db.execute(
                    "REPLACE INTO cache VALUES (?,?,?)",
                    (key, time.time(), json.dumps(data, ensure_ascii=False)),
                )
        if report:
            return result
        return len(catalog), len(issues)


def index():
    with connect() as db:
        db.execute("BEGIN")
        catalog = {k: dict(json.loads(v), sheets=[]) for k, v in db.execute("SELECT id,data FROM songs")}
        if not catalog:
            return None
        for k, v in db.execute("SELECT song,data FROM sheets"):
            catalog[k]["sheets"].append(json.loads(v))
        for k, v in db.execute("SELECT song,name FROM aliases"):
            if k in catalog:
                catalog[k].setdefault("aliases", []).append(v)
        version = db.execute("SELECT json_extract(data,'$.version') FROM cache WHERE key='songs'").fetchone()
    lookup = SongLookup(list(catalog.values()), read_aliases(ALIAS_PATH))
    lookup.version = version[0] if version else None
    return lookup


if __name__ == "__main__":
    print("songs, issues:", refresh(True))
