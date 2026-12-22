# -*- coding: utf-8 -*-
"""
CineLocal - Parser Streaming, Classificador e Banco SQLite para Listas M3U / M3U8 VOD (Filmes e Séries).
"""

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import threading
import time
import urllib.parse

M3U_DB_FILENAME = "m3u_vod.db"
_M3U_LOCK = threading.Lock()
_CACHE_LOCK = threading.Lock()
_QUERY_CACHE = {}
_FTS_CHECKED = {}
_MAX_QUERY_CACHE = 128


def clear_query_cache():
    with _CACHE_LOCK:
        _QUERY_CACHE.clear()
        _FTS_CHECKED.clear()


def _cache_get(key):
    with _CACHE_LOCK:
        return _QUERY_CACHE.get(key)


def _cache_set(key, value):
    with _CACHE_LOCK:
        if len(_QUERY_CACHE) >= _MAX_QUERY_CACHE:
            _QUERY_CACHE.pop(next(iter(_QUERY_CACHE)))
        _QUERY_CACHE[key] = value

_ATTR_RE = re.compile(r'([A-Za-z0-9_-]+)\s*=\s*(?:"([^"]*)"|\'([^\']*)\')')
_EXTINF_PREFIX_RE = re.compile(r'^#EXTINF:\s*[-+]?\d*(?:\.\d+)?\s*', re.IGNORECASE)
_YEAR_RE = re.compile(r'[\(\[]\s*((?:19|20)\d{2})\s*[\)\]]')

# Regexes de identificação de episódios (em ordem de especificidade)
_EP_PATTERNS = (
    re.compile(r'(?:^|[\s\-–|(\[])(?:S|T)(\d{1,2})\s*[-._ ]?\s*(?:E|EP\.?)\s*(\d{1,4})(?:$|[\s\-–|)\].:])', re.IGNORECASE),
    re.compile(r'(?:^|[\s\-–|(\[])(\d{1,2})x(\d{1,3})(?:$|[\s\-–|)\].:])', re.IGNORECASE),
    re.compile(r'(?:temporada|temp\.?)\s*(\d{1,2})\s*[-–| ]*\s*(?:epis[oó]dio|ep\.?)\s*(\d{1,4})', re.IGNORECASE),
)
_EP_ONLY_PATTERN = re.compile(
    r'(?:^|[\s\-–|(\[])(?:epis[oó]dio|ep\.?)\s*(\d{1,4})(?:$|[\s\-–|)\].:])',
    re.IGNORECASE,
)
_SERIES_HINT_RE = re.compile(r'(?:s[eé]rie|series|novela|dorama|anime|temporada)', re.IGNORECASE)

_RES_4K_RE = re.compile(r'(?:4k|uhd|2160p)', re.IGNORECASE)
_RES_1080_RE = re.compile(r'(?:1080p|fhd|full\s*hd)', re.IGNORECASE)
_RES_720_RE = re.compile(r'(?:720p|\bhd\b)', re.IGNORECASE)
_RES_SD_RE = re.compile(r'\bsd\b', re.IGNORECASE)

_AUDIO_DUAL_RE = re.compile(r'(?:dual\s*[aá]udio|\bdual\b)', re.IGNORECASE)
_AUDIO_DUB_RE = re.compile(r'(?:dublad[oa]s?|\bdub\b)', re.IGNORECASE)
_AUDIO_LEG_RE = re.compile(r'(?:legendad[oa]s?|\bleg\b)', re.IGNORECASE)

_GENRE_NOISE_RE = re.compile(
    r'\b(?:filmes?|s[eé]ries?|vod|canais?|br|pt|pt-br|4k|uhd|fhd|hd|sd|dublad[oa]s?|dub|legendad[oa]s?|leg|dual)\b',
    re.IGNORECASE,
)
_GROUP_PREFIX_RE = re.compile(r'^(?:filmes?|s[eé]ries?|series)\s*[|:\->•/]+\s*', re.IGNORECASE)


def get_db_path(data_dir):
    return os.path.join(data_dir, M3U_DB_FILENAME)


def get_store_mtime(data_dir):
    path = get_db_path(data_dir)
    if os.path.exists(path):
        try:
            return os.path.getmtime(path)
        except OSError:
            return 0.0
    return 0.0


def _init_schema(conn):
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS playlists (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            source_type TEXT NOT NULL,
            source_url TEXT NOT NULL,
            imported_at INTEGER NOT NULL,
            movie_count INTEGER NOT NULL,
            series_count INTEGER NOT NULL,
            episode_count INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS movies (
            id TEXT PRIMARY KEY,
            playlist_id TEXT NOT NULL,
            playlist_name TEXT NOT NULL,
            title TEXT NOT NULL,
            title_lower TEXT NOT NULL,
            year INTEGER,
            video_path TEXT NOT NULL,
            poster_path TEXT NOT NULL,
            resolution TEXT NOT NULL,
            format TEXT NOT NULL,
            audio TEXT NOT NULL,
            audio_label TEXT NOT NULL,
            overview TEXT NOT NULL,
            genres_json TEXT NOT NULL,
            m3u_group TEXT NOT NULL,
            referer TEXT NOT NULL,
            user_agent TEXT NOT NULL,
            added_at INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS series (
            id TEXT PRIMARY KEY,
            playlist_id TEXT NOT NULL,
            playlist_name TEXT NOT NULL,
            title TEXT NOT NULL,
            title_lower TEXT NOT NULL,
            year INTEGER,
            poster_path TEXT NOT NULL,
            total_seasons INTEGER NOT NULL,
            total_episodes INTEGER NOT NULL,
            resolution TEXT NOT NULL,
            audio TEXT NOT NULL,
            audio_label TEXT NOT NULL,
            overview TEXT NOT NULL,
            genres_json TEXT NOT NULL,
            m3u_group TEXT NOT NULL,
            added_at INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS episodes (
            id TEXT PRIMARY KEY,
            playlist_id TEXT NOT NULL,
            series_id TEXT NOT NULL,
            season_number INTEGER NOT NULL,
            episode_number INTEGER NOT NULL,
            title TEXT NOT NULL,
            video_path TEXT NOT NULL,
            poster_path TEXT NOT NULL,
            resolution TEXT NOT NULL,
            format TEXT NOT NULL,
            audio TEXT NOT NULL,
            audio_label TEXT NOT NULL,
            referer TEXT NOT NULL,
            user_agent TEXT NOT NULL,
            overview TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_movies_pl ON movies(playlist_id);
        CREATE INDEX IF NOT EXISTS idx_movies_group ON movies(m3u_group);
        CREATE INDEX IF NOT EXISTS idx_movies_res ON movies(resolution);
        CREATE INDEX IF NOT EXISTS idx_movies_title ON movies(title_lower);
        CREATE INDEX IF NOT EXISTS idx_movies_audio ON movies(audio);

        CREATE INDEX IF NOT EXISTS idx_series_pl ON series(playlist_id);
        CREATE INDEX IF NOT EXISTS idx_series_group ON series(m3u_group);
        CREATE INDEX IF NOT EXISTS idx_series_title ON series(title_lower);

        CREATE INDEX IF NOT EXISTS idx_episodes_series ON episodes(series_id, season_number, episode_number);
        CREATE INDEX IF NOT EXISTS idx_episodes_pl ON episodes(playlist_id);
        """
    )
    try:
        conn.executescript(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS movies_fts USING fts5(
                id UNINDEXED,
                title,
                m3u_group,
                tokenize='unicode61 remove_diacritics 2'
            );
            CREATE VIRTUAL TABLE IF NOT EXISTS series_fts USING fts5(
                id UNINDEXED,
                title,
                m3u_group,
                tokenize='unicode61 remove_diacritics 2'
            );
            """
        )
    except sqlite3.OperationalError:
        pass


def _ensure_fts_populated(data_dir):
    db_path = os.path.realpath(get_db_path(data_dir))
    if not os.path.exists(db_path):
        return False
    mtime = get_store_mtime(data_dir)
    with _CACHE_LOCK:
        if _FTS_CHECKED.get(db_path) == mtime:
            return True

    with _M3U_LOCK:
        mtime = get_store_mtime(data_dir)
        with _CACHE_LOCK:
            if _FTS_CHECKED.get(db_path) == mtime:
                return True
        conn = _connect(data_dir)
        try:
            has_fts = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='movies_fts'"
            ).fetchone()
            if not has_fts:
                return False
            mov_cnt = conn.execute("SELECT COUNT(*) FROM movies").fetchone()[0]
            fts_mov_cnt = conn.execute("SELECT COUNT(*) FROM movies_fts").fetchone()[0]
            ser_cnt = conn.execute("SELECT COUNT(*) FROM series").fetchone()[0]
            fts_ser_cnt = conn.execute("SELECT COUNT(*) FROM series_fts").fetchone()[0]
            if (mov_cnt > 0 and fts_mov_cnt == 0) or (ser_cnt > 0 and fts_ser_cnt == 0):
                with conn:
                    if mov_cnt > 0 and fts_mov_cnt == 0:
                        conn.execute("DELETE FROM movies_fts")
                        conn.execute("INSERT INTO movies_fts(id, title, m3u_group) SELECT id, title, m3u_group FROM movies")
                    if ser_cnt > 0 and fts_ser_cnt == 0:
                        conn.execute("DELETE FROM series_fts")
                        conn.execute("INSERT INTO series_fts(id, title, m3u_group) SELECT id, title, m3u_group FROM series")
        except sqlite3.OperationalError:
            return False
        finally:
            conn.close()
        new_mtime = get_store_mtime(data_dir)
        with _CACHE_LOCK:
            _FTS_CHECKED[db_path] = new_mtime
        return True


def _connect(data_dir, readonly=False):
    db_path = get_db_path(data_dir)
    if readonly:
        if not os.path.exists(db_path):
            return None
        conn = sqlite3.connect(db_path, timeout=15)
        conn.row_factory = sqlite3.Row
        return conn
    os.makedirs(data_dir, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=DELETE")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA temp_store=MEMORY")
    _init_schema(conn)
    return conn


def detect_resolution(text):
    if not text:
        return "HD"
    if _RES_4K_RE.search(text):
        return "4K"
    if _RES_1080_RE.search(text):
        return "1080p"
    if _RES_720_RE.search(text):
        return "720p"
    if _RES_SD_RE.search(text):
        return "SD"
    return "HD"


def detect_audio(text):
    if not text:
        return "", ""
    if _AUDIO_DUAL_RE.search(text):
        return "DUAL", "Dual Áudio"
    if _AUDIO_DUB_RE.search(text):
        return "DUB", "Dublado"
    if _AUDIO_LEG_RE.search(text):
        return "LEG", "Legendado"
    return "", ""


def detect_format(url):
    try:
        path = urllib.parse.urlparse(url).path.lower()
    except Exception:
        path = ""
    if path.endswith(".m3u8"):
        return "HLS"
    if path.endswith(".mp4"):
        return "MP4"
    if path.endswith(".mkv"):
        return "MKV"
    if path.endswith(".webm"):
        return "WEBM"
    if path.endswith(".avi"):
        return "AVI"
    if path.endswith(".ts"):
        return "TS"
    return "STREAM"


def extract_year(text):
    if not text:
        return "", None
    year_val = None
    matches = list(_YEAR_RE.finditer(text))
    if matches:
        for m in reversed(matches):
            y = int(m.group(1))
            if 1900 <= y <= 2035:
                year_val = y
                text = (text[:m.start()] + " " + text[m.end():]).strip()
                break
    text = re.sub(r'\s{2,}', ' ', text).strip(" -–|:")
    return text, year_val


def clean_genres(group_title):
    if not group_title:
        return []
    parts = re.split(r'[|/>•]+', group_title)
    genres = []
    seen = set()
    for part in parts:
        cleaned = _GENRE_NOISE_RE.sub(" ", part)
        cleaned = re.sub(r'[\-:]+', ' ', cleaned)
        cleaned = re.sub(r'\s{2,}', ' ', cleaned).strip()
        if cleaned:
            key = cleaned.lower()
            if key not in seen:
                seen.add(key)
                genres.append(cleaned)
    if not genres:
        fallback = re.sub(r'\s{2,}', ' ', group_title).strip(" |-–:>•/")
        if fallback:
            genres.append(fallback)
    return genres


def clean_group_label(group_title):
    if not group_title:
        return ""
    cleaned = _GROUP_PREFIX_RE.sub("", group_title.strip()).strip()
    return cleaned or group_title.strip()


def _clean_tag_brackets(text):
    if not text:
        return ""
    cleaned = re.sub(
        r'[\(\[]\s*(?:4k|uhd|fhd|hd|sd|1080p|720p|2160p|dublad[oa]s?|dub|legendad[oa]s?|leg|dual(?:\s*[aá]udio)?)\s*[\)\]]',
        ' ',
        text,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r'\s{2,}', ' ', cleaned).strip(" -–|:")
    return cleaned


def _parse_extinf_line(line):
    rest = _EXTINF_PREFIX_RE.sub("", line, count=1)
    attrs = {}

    def _collect_attr(match):
        key = match.group(1).lower()
        val = match.group(2) if match.group(2) is not None else (match.group(3) or "")
        attrs[key] = val.strip()
        return " "

    without_attrs = _ATTR_RE.sub(_collect_attr, rest)
    if "," in without_attrs:
        _, title_part = without_attrs.split(",", 1)
        title = title_part.strip()
    else:
        title = attrs.get("tvg-name", "").strip()
    return attrs, title


def _split_inline_url_headers(raw_url):
    if "|" not in raw_url:
        return raw_url.strip(), "", ""
    base_url, header_str = raw_url.split("|", 1)
    base_url = base_url.strip()
    referer = ""
    user_agent = ""
    for part in header_str.split("&"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k_low = k.strip().lower()
        v_dec = urllib.parse.unquote(v.strip())
        if k_low in ("user-agent", "http-user-agent"):
            user_agent = v_dec
        elif k_low in ("referer", "referrer", "http-referrer"):
            referer = v_dec
    return base_url, referer, user_agent


def _match_episode(raw_title, group_title, clean_url):
    if not raw_title:
        return None
    for pat in _EP_PATTERNS:
        m = pat.search(raw_title)
        if m:
            s_num = max(1, int(m.group(1)))
            e_num = max(1, int(m.group(2)))
            return s_num, e_num, m.start(), m.end()

    url_path = ""
    try:
        url_path = urllib.parse.urlparse(clean_url).path.lower()
    except Exception:
        pass
    if _SERIES_HINT_RE.search(group_title or "") or "/series/" in url_path:
        m = _EP_ONLY_PATTERN.search(raw_title)
        if m:
            e_num = max(1, int(m.group(1)))
            return 1, e_num, m.start(), m.end()
    return None


def parse_m3u_vod_lines(lines_iter, playlist_id, playlist_name, imported_at=None):
    """
    Parser streaming linha a linha de listas .m3u/.m3u8 VOD, separando filmes e séries agrupadas.
    """
    if imported_at is None:
        imported_at = int(time.time())

    movies = []
    seen_movie_urls = set()
    series_map = {}
    skipped = 0
    pending = None
    first_line = True

    for raw_line in lines_iter:
        if first_line:
            raw_line = raw_line.lstrip("\ufeff")
            first_line = False

        line = raw_line.strip()
        if not line:
            continue

        if line.startswith("#"):
            upper = line.upper()
            if upper.startswith("#EXTINF:"):
                attrs, title = _parse_extinf_line(line)
                pending = {
                    "attrs": attrs,
                    "title": title,
                    "referer": "",
                    "userAgent": "",
                    "extgrp": "",
                }
            elif upper.startswith("#EXTVLCOPT:") and pending is not None:
                opt = line[11:].strip()
                if opt.lower().startswith("http-user-agent="):
                    pending["userAgent"] = opt.split("=", 1)[1].strip()
                elif opt.lower().startswith("http-referrer="):
                    pending["referer"] = opt.split("=", 1)[1].strip()
            elif upper.startswith("#EXTGRP:") and pending is not None:
                grp = line[8:].strip()
                if grp:
                    pending["extgrp"] = grp
            continue

        clean_url, inline_ref, inline_ua = _split_inline_url_headers(line)
        if not clean_url.lower().startswith(("http://", "https://")):
            skipped += 1
            pending = None
            continue

        entry = pending or {"attrs": {}, "title": "", "referer": "", "userAgent": "", "extgrp": ""}
        pending = None

        attrs = entry["attrs"]
        raw_title = entry["title"] or attrs.get("tvg-name", "") or "Item M3U8"
        group_title = attrs.get("group-title", "") or entry.get("extgrp", "")
        logo_url = attrs.get("tvg-logo", "")
        if logo_url and not logo_url.lower().startswith(("http://", "https://")):
            logo_url = ""
        referer = entry["referer"] or inline_ref
        user_agent = entry["userAgent"] or inline_ua

        combined_meta = f"{raw_title} {group_title}"
        resolution = detect_resolution(combined_meta)
        audio, audio_label = detect_audio(combined_meta)
        fmt = detect_format(clean_url)
        genres = clean_genres(group_title)

        ep_match = _match_episode(raw_title, group_title, clean_url)
        if ep_match is None and attrs.get("tvg-name") and attrs.get("tvg-name") != raw_title:
            ep_match = _match_episode(attrs["tvg-name"], group_title, clean_url)
            if ep_match is not None:
                raw_title = attrs["tvg-name"]

        if ep_match is not None:
            season_num, ep_num, m_start, m_end = ep_match
            prefix = raw_title[:m_start]
            suffix = raw_title[m_end:]

            series_title_raw = _clean_tag_brackets(prefix)
            series_title_clean, year_val = extract_year(series_title_raw)
            if not series_title_clean:
                series_title_clean = _clean_tag_brackets(group_title) or "Série M3U"

            ep_suffix = _clean_tag_brackets(suffix).strip(" -–|:")
            ep_title = f"T{season_num:02d}E{ep_num:02d}" + (f" - {ep_suffix}" if ep_suffix else "")

            series_key = re.sub(r'[^a-z0-9]+', '', series_title_clean.lower()) or hashlib.sha1(
                series_title_clean.encode("utf-8")
            ).hexdigest()[:10]
            series_id = f"m3u_ser_{hashlib.sha1(f'{playlist_id}|{series_key}'.encode('utf-8')).hexdigest()[:12]}"
            ep_id = f"m3u_ep_{hashlib.sha1(f'{playlist_id}|{clean_url}'.encode('utf-8')).hexdigest()[:12]}"

            if series_id not in series_map:
                series_map[series_id] = {
                    "id": series_id,
                    "type": "series",
                    "title": series_title_clean,
                    "year": year_val,
                    "posterPath": logo_url,
                    "addedAt": imported_at,
                    "resolution": resolution,
                    "format": "M3U8",
                    "audio": audio,
                    "audioLabel": audio_label,
                    "hasSubtitles": False,
                    "overview": f"Importado da lista M3U8 ({playlist_name})."
                    + (f" Categoria: {group_title}." if group_title else ""),
                    "cast": [],
                    "creator": "",
                    "genres": genres,
                    "m3uGroup": group_title,
                    "m3uPlaylistId": playlist_id,
                    "m3uPlaylistName": playlist_name,
                    "isM3u": True,
                    "rating": 0,
                    "_seasons": {},
                    "_seen_urls": set(),
                }

            ser_obj = series_map[series_id]
            if not ser_obj["posterPath"] and logo_url:
                ser_obj["posterPath"] = logo_url
            if not ser_obj["year"] and year_val:
                ser_obj["year"] = year_val
            if clean_url in ser_obj["_seen_urls"]:
                continue
            ser_obj["_seen_urls"].add(clean_url)

            seasons_dict = ser_obj["_seasons"]
            if season_num not in seasons_dict:
                seasons_dict[season_num] = []
            seasons_dict[season_num].append({
                "id": ep_id,
                "episodeNumber": ep_num,
                "title": ep_title,
                "videoPath": clean_url,
                "posterPath": logo_url or ser_obj["posterPath"],
                "resolution": resolution,
                "format": fmt,
                "audio": audio,
                "audioLabel": audio_label,
                "hasSubtitles": False,
                "subtitles": [],
                "isM3u": True,
                "referer": referer,
                "userAgent": user_agent,
                "overview": f"Episódio {ep_num} • Temporada {season_num} ({playlist_name}).",
            })
        else:
            if clean_url in seen_movie_urls:
                continue
            seen_movie_urls.add(clean_url)

            clean_title, year_val = extract_year(_clean_tag_brackets(raw_title))
            if not clean_title:
                clean_title = raw_title.strip()

            movie_id = f"m3u_mov_{hashlib.sha1(f'{playlist_id}|{clean_url}'.encode('utf-8')).hexdigest()[:12]}"
            movies.append({
                "id": movie_id,
                "type": "movie",
                "title": clean_title,
                "year": year_val,
                "videoPath": clean_url,
                "posterPath": logo_url,
                "resolution": resolution,
                "format": fmt,
                "audio": audio,
                "audioLabel": audio_label,
                "hasSubtitles": False,
                "subtitles": [],
                "addedAt": imported_at,
                "overview": f"Importado da lista M3U8 ({playlist_name})."
                + (f" Categoria: {group_title}." if group_title else ""),
                "cast": [],
                "director": "",
                "genres": genres,
                "m3uGroup": group_title,
                "m3uPlaylistId": playlist_id,
                "m3uPlaylistName": playlist_name,
                "isM3u": True,
                "referer": referer,
                "userAgent": user_agent,
                "rating": 0,
                "sizeFormatted": "Stream M3U8",
            })

    series_list = []
    total_episodes = 0
    for ser_obj in series_map.values():
        seasons_dict = ser_obj.pop("_seasons")
        ser_obj.pop("_seen_urls", None)
        seasons_data = []
        ser_ep_count = 0
        for s_num in sorted(seasons_dict.keys()):
            eps = sorted(seasons_dict[s_num], key=lambda e: (e["episodeNumber"], e["title"]))
            ser_ep_count += len(eps)
            seasons_data.append({
                "seasonNumber": s_num,
                "title": f"Temporada {s_num:02d}",
                "episodes": eps,
            })
        ser_obj["seasons"] = seasons_data
        ser_obj["totalSeasons"] = len(seasons_data)
        ser_obj["totalEpisodes"] = ser_ep_count
        total_episodes += ser_ep_count
        series_list.append(ser_obj)

    return {
        "movies": movies,
        "series": series_list,
        "movieCount": len(movies),
        "seriesCount": len(series_list),
        "episodeCount": total_episodes,
        "skippedCount": skipped,
    }


def parse_m3u_vod(content, playlist_id, playlist_name, imported_at=None):
    return parse_m3u_vod_lines((content or "").splitlines(), playlist_id, playlist_name, imported_at=imported_at)


def _playlist_row_to_summary(row):
    src_url = row["source_url"] or ""
    src_host = ""
    if src_url:
        try:
            src_host = urllib.parse.urlparse(src_url).netloc or ""
        except Exception:
            src_host = ""
    movie_count = int(row["movie_count"] or 0)
    series_count = int(row["series_count"] or 0)
    episode_count = int(row["episode_count"] or 0)
    return {
        "id": row["id"],
        "name": row["name"],
        "sourceType": row["source_type"],
        "hasSourceUrl": bool(src_url),
        "sourceHost": src_host,
        "importedAt": int(row["imported_at"] or 0),
        "movieCount": movie_count,
        "seriesCount": series_count,
        "episodeCount": episode_count,
        "totalItems": movie_count + series_count,
    }


def _movie_row_to_dict(row):
    try:
        genres = json.loads(row["genres_json"] or "[]")
    except Exception:
        genres = []
    return {
        "id": row["id"],
        "type": "movie",
        "title": row["title"],
        "year": row["year"],
        "videoPath": row["video_path"],
        "posterPath": row["poster_path"],
        "resolution": row["resolution"],
        "format": row["format"],
        "audio": row["audio"],
        "audioLabel": row["audio_label"],
        "hasSubtitles": False,
        "subtitles": [],
        "addedAt": row["added_at"],
        "overview": row["overview"],
        "cast": [],
        "director": "",
        "genres": genres,
        "m3uGroup": row["m3u_group"],
        "m3uPlaylistId": row["playlist_id"],
        "m3uPlaylistName": row["playlist_name"],
        "isM3u": True,
        "referer": row["referer"],
        "userAgent": row["user_agent"],
        "rating": 0,
        "sizeFormatted": "Stream M3U8",
    }


def _series_row_to_dict(row, seasons=None):
    try:
        genres = json.loads(row["genres_json"] or "[]")
    except Exception:
        genres = []
    return {
        "id": row["id"],
        "type": "series",
        "title": row["title"],
        "year": row["year"],
        "posterPath": row["poster_path"],
        "totalSeasons": int(row["total_seasons"] or 0),
        "totalEpisodes": int(row["total_episodes"] or 0),
        "addedAt": row["added_at"],
        "resolution": row["resolution"],
        "format": "M3U8",
        "audio": row["audio"],
        "audioLabel": row["audio_label"],
        "hasSubtitles": False,
        "overview": row["overview"],
        "cast": [],
        "creator": "",
        "genres": genres,
        "m3uGroup": row["m3u_group"],
        "m3uPlaylistId": row["playlist_id"],
        "m3uPlaylistName": row["playlist_name"],
        "isM3u": True,
        "episodesLoaded": seasons is not None,
        "rating": 0,
        "seasons": seasons if seasons is not None else [],
    }


def import_playlist_lines(data_dir, name, lines_iter, source_type="file", source_url="", replace_id=None):
    clean_name = (name or "").strip() or "Minha Lista M3U8"
    now_ts = int(time.time())
    playlist_id = replace_id or f"pl_{hashlib.sha1(f'{clean_name}|{now_ts}|{os.urandom(4).hex()}'.encode('utf-8')).hexdigest()[:10]}"

    parsed = parse_m3u_vod_lines(lines_iter, playlist_id=playlist_id, playlist_name=clean_name, imported_at=now_ts)
    if parsed["movieCount"] == 0 and parsed["seriesCount"] == 0:
        raise ValueError("Nenhuma URL HTTP/HTTPS válida foi encontrada no arquivo M3U/M3U8.")

    movie_rows = [
        (
            m["id"],
            playlist_id,
            clean_name,
            m["title"],
            m["title"].lower(),
            m["year"],
            m["videoPath"],
            m["posterPath"],
            m["resolution"],
            m["format"],
            m["audio"],
            m["audioLabel"],
            m["overview"],
            json.dumps(m["genres"], ensure_ascii=False),
            m["m3uGroup"],
            m["referer"],
            m["userAgent"],
            now_ts,
        )
        for m in parsed["movies"]
    ]

    series_rows = []
    episode_rows = []
    for s in parsed["series"]:
        series_rows.append(
            (
                s["id"],
                playlist_id,
                clean_name,
                s["title"],
                s["title"].lower(),
                s["year"],
                s["posterPath"],
                s["totalSeasons"],
                s["totalEpisodes"],
                s["resolution"],
                s["audio"],
                s["audioLabel"],
                s["overview"],
                json.dumps(s["genres"], ensure_ascii=False),
                s["m3uGroup"],
                now_ts,
            )
        )
        for season in s["seasons"]:
            s_num = season["seasonNumber"]
            for ep in season["episodes"]:
                episode_rows.append(
                    (
                        ep["id"],
                        playlist_id,
                        s["id"],
                        s_num,
                        ep["episodeNumber"],
                        ep["title"],
                        ep["videoPath"],
                        ep["posterPath"],
                        ep["resolution"],
                        ep["format"],
                        ep["audio"],
                        ep["audioLabel"],
                        ep["referer"],
                        ep["userAgent"],
                        ep["overview"],
                    )
                )

    stored_url = source_url if source_type == "url" else ""

    with _M3U_LOCK:
        conn = _connect(data_dir)
        try:
            with conn:
                if replace_id:
                    try:
                        conn.execute("DELETE FROM movies_fts WHERE id IN (SELECT id FROM movies WHERE playlist_id = ?)", (replace_id,))
                        conn.execute("DELETE FROM series_fts WHERE id IN (SELECT id FROM series WHERE playlist_id = ?)", (replace_id,))
                    except sqlite3.OperationalError:
                        pass
                    conn.execute("DELETE FROM episodes WHERE playlist_id = ?", (replace_id,))
                    conn.execute("DELETE FROM series WHERE playlist_id = ?", (replace_id,))
                    conn.execute("DELETE FROM movies WHERE playlist_id = ?", (replace_id,))
                    conn.execute("DELETE FROM playlists WHERE id = ?", (replace_id,))

                conn.execute(
                    """
                    INSERT OR REPLACE INTO playlists (
                        id, name, source_type, source_url, imported_at,
                        movie_count, series_count, episode_count
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        playlist_id,
                        clean_name,
                        source_type,
                        stored_url,
                        now_ts,
                        parsed["movieCount"],
                        parsed["seriesCount"],
                        parsed["episodeCount"],
                    ),
                )
                if movie_rows:
                    conn.executemany(
                        """
                        INSERT OR REPLACE INTO movies (
                            id, playlist_id, playlist_name, title, title_lower, year,
                            video_path, poster_path, resolution, format, audio, audio_label,
                            overview, genres_json, m3u_group, referer, user_agent, added_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        movie_rows,
                    )
                    try:
                        conn.executemany(
                            "INSERT INTO movies_fts(id, title, m3u_group) VALUES (?, ?, ?)",
                            [(r[0], r[3], r[14]) for r in movie_rows],
                        )
                    except sqlite3.OperationalError:
                        pass
                if series_rows:
                    conn.executemany(
                        """
                        INSERT OR REPLACE INTO series (
                            id, playlist_id, playlist_name, title, title_lower, year,
                            poster_path, total_seasons, total_episodes, resolution,
                            audio, audio_label, overview, genres_json, m3u_group, added_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        series_rows,
                    )
                    try:
                        conn.executemany(
                            "INSERT INTO series_fts(id, title, m3u_group) VALUES (?, ?, ?)",
                            [(r[0], r[3], r[14]) for r in series_rows],
                        )
                    except sqlite3.OperationalError:
                        pass
                if episode_rows:
                    conn.executemany(
                        """
                        INSERT OR REPLACE INTO episodes (
                            id, playlist_id, series_id, season_number, episode_number,
                            title, video_path, poster_path, resolution, format,
                            audio, audio_label, referer, user_agent, overview
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        episode_rows,
                    )
            row = conn.execute("SELECT * FROM playlists WHERE id = ?", (playlist_id,)).fetchone()
            summary = _playlist_row_to_summary(row)
        finally:
            conn.close()
        clear_query_cache()

    counts = {
        "movieCount": parsed["movieCount"],
        "seriesCount": parsed["seriesCount"],
        "episodeCount": parsed["episodeCount"],
        "skippedCount": parsed["skippedCount"],
    }
    return summary, counts


def import_playlist(data_dir, name, content, source_type="file", source_url="", replace_id=None):
    return import_playlist_lines(
        data_dir,
        name=name,
        lines_iter=(content or "").splitlines(),
        source_type=source_type,
        source_url=source_url,
        replace_id=replace_id,
    )


def import_playlist_file(data_dir, name, file_path, source_type="file", source_url="", replace_id=None):
    with open(file_path, "r", encoding="utf-8", errors="replace") as f:
        return import_playlist_lines(
            data_dir,
            name=name,
            lines_iter=f,
            source_type=source_type,
            source_url=source_url,
            replace_id=replace_id,
        )


def list_playlists_summary(data_dir):
    conn = _connect(data_dir, readonly=True)
    if conn is None:
        return []
    try:
        rows = conn.execute("SELECT * FROM playlists ORDER BY imported_at DESC").fetchall()
        return [_playlist_row_to_summary(r) for r in rows]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def get_vod_totals(data_dir):
    cache_key = (os.path.realpath(data_dir), get_store_mtime(data_dir), "totals")
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    conn = _connect(data_dir, readonly=True)
    if conn is None:
        return {"playlistCount": 0, "movieCount": 0, "seriesCount": 0, "episodeCount": 0}
    try:
        row = conn.execute(
            """
            SELECT
                COUNT(*) AS pl_cnt,
                COALESCE(SUM(movie_count), 0) AS m_cnt,
                COALESCE(SUM(series_count), 0) AS s_cnt,
                COALESCE(SUM(episode_count), 0) AS e_cnt
            FROM playlists
            """
        ).fetchone()
        result = {
            "playlistCount": int(row["pl_cnt"] or 0),
            "movieCount": int(row["m_cnt"] or 0),
            "seriesCount": int(row["s_cnt"] or 0),
            "episodeCount": int(row["e_cnt"] or 0),
        }
        _cache_set(cache_key, result)
        return result
    except sqlite3.Error:
        return {"playlistCount": 0, "movieCount": 0, "seriesCount": 0, "episodeCount": 0}
    finally:
        conn.close()


def delete_playlist(data_dir, playlist_id=None, delete_all=False):
    with _M3U_LOCK:
        conn = _connect(data_dir, readonly=True)
        if conn is None:
            return 0
        try:
            with conn:
                if delete_all:
                    row = conn.execute("SELECT COUNT(*) AS cnt FROM playlists").fetchone()
                    removed = int(row["cnt"] or 0)
                    try:
                        conn.execute("DELETE FROM movies_fts")
                        conn.execute("DELETE FROM series_fts")
                    except sqlite3.OperationalError:
                        pass
                    conn.execute("DELETE FROM episodes")
                    conn.execute("DELETE FROM series")
                    conn.execute("DELETE FROM movies")
                    conn.execute("DELETE FROM playlists")
                elif playlist_id:
                    try:
                        conn.execute("DELETE FROM movies_fts WHERE id IN (SELECT id FROM movies WHERE playlist_id = ?)", (playlist_id,))
                        conn.execute("DELETE FROM series_fts WHERE id IN (SELECT id FROM series WHERE playlist_id = ?)", (playlist_id,))
                    except sqlite3.OperationalError:
                        pass
                    cur = conn.execute("DELETE FROM playlists WHERE id = ?", (playlist_id,))
                    removed = cur.rowcount or 0
                    conn.execute("DELETE FROM episodes WHERE playlist_id = ?", (playlist_id,))
                    conn.execute("DELETE FROM series WHERE playlist_id = ?", (playlist_id,))
                    conn.execute("DELETE FROM movies WHERE playlist_id = ?", (playlist_id,))
                else:
                    return 0
        finally:
            conn.close()
        clear_query_cache()
        return removed


def get_playlist_source_url(data_dir, playlist_id):
    conn = _connect(data_dir, readonly=True)
    if conn is None:
        return None, None
    try:
        row = conn.execute("SELECT name, source_url FROM playlists WHERE id = ?", (playlist_id,)).fetchone()
        if row:
            return row["name"], row["source_url"]
        return None, None
    finally:
        conn.close()


def find_playlist_id_by_name(data_dir, name):
    conn = _connect(data_dir, readonly=True)
    if conn is None:
        return None
    try:
        row = conn.execute("SELECT id FROM playlists WHERE name = ? LIMIT 1", (name,)).fetchone()
        return row["id"] if row else None
    finally:
        conn.close()


def get_groups(data_dir, item_type="movie"):
    table = "series" if item_type == "series" else "movies"
    cache_key = (os.path.realpath(data_dir), get_store_mtime(data_dir), "groups", table)
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    conn = _connect(data_dir, readonly=True)
    if conn is None:
        return []
    try:
        rows = conn.execute(
            f"""
            SELECT m3u_group, COUNT(*) AS cnt
            FROM {table}
            WHERE m3u_group != ''
            GROUP BY m3u_group
            ORDER BY cnt DESC, m3u_group ASC
            """
        ).fetchall()
        result = [
            {
                "group": r["m3u_group"],
                "label": clean_group_label(r["m3u_group"]),
                "count": int(r["cnt"]),
            }
            for r in rows
        ]
        _cache_set(cache_key, result)
        return result
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def _build_where(table_name="movies", q="", group="", res="", audio="", playlist_id="", kids_only=False, use_fts=True):
    clauses = []
    params = []
    if q:
        tokens = re.findall(r'\w+', q, flags=re.UNICODE)
        if use_fts and tokens:
            fts_table = "series_fts" if table_name == "series" else "movies_fts"
            fts_expr = " AND ".join(f'"{t}"*' for t in tokens)
            clauses.append(f"id IN (SELECT id FROM {fts_table} WHERE {fts_table} MATCH ?)")
            params.append(fts_expr)
        else:
            q_like = f"%{q.strip().lower()}%"
            clauses.append("(title_lower LIKE ? OR LOWER(m3u_group) LIKE ?)")
            params.extend([q_like, q_like])
    if group:
        clauses.append("m3u_group = ?")
        params.append(group)
    if res:
        clauses.append("resolution = ?")
        params.append(res)
    if audio:
        clauses.append("audio = ?")
        params.append(audio)
    if playlist_id:
        clauses.append("playlist_id = ?")
        params.append(playlist_id)
    if kids_only:
        clauses.append(
            "(LOWER(m3u_group) LIKE '%anima%' OR LOWER(m3u_group) LIKE '%infanti%' "
            "OR LOWER(m3u_group) LIKE '%família%' OR LOWER(m3u_group) LIKE '%familia%' "
            "OR LOWER(m3u_group) LIKE '%kids%' OR LOWER(m3u_group) LIKE '%crunchyroll%' "
            "OR LOWER(m3u_group) LIKE '%disney%')"
        )
        clauses.append(
            "LOWER(m3u_group) NOT LIKE '%terror%' AND LOWER(m3u_group) NOT LIKE '%crime%'"
        )
    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    return where_sql, params


def _execute_browse(conn, item_type, page, limit, offset, q, group, res, audio, playlist_id, kids_only, use_fts):
    if item_type == "movie":
        where_sql, params = _build_where("movies", q=q, group=group, res=res, audio=audio, playlist_id=playlist_id, kids_only=kids_only, use_fts=use_fts)
        total = int(conn.execute(f"SELECT COUNT(*) FROM movies {where_sql}", params).fetchone()[0])
        rows = conn.execute(
            f"SELECT * FROM movies {where_sql} ORDER BY rowid ASC LIMIT ? OFFSET ?",
            params + [limit, offset],
        ).fetchall()
        items = [_movie_row_to_dict(r) for r in rows]
    elif item_type == "series":
        where_sql, params = _build_where("series", q=q, group=group, res=res, audio=audio, playlist_id=playlist_id, kids_only=kids_only, use_fts=use_fts)
        total = int(conn.execute(f"SELECT COUNT(*) FROM series {where_sql}", params).fetchone()[0])
        order_by = "title_lower ASC" if q else "total_episodes DESC, title_lower ASC"
        rows = conn.execute(
            f"SELECT * FROM series {where_sql} ORDER BY {order_by} LIMIT ? OFFSET ?",
            params + [limit, offset],
        ).fetchall()
        items = [_series_row_to_dict(r, seasons=None) for r in rows]
    else:
        m_where, m_params = _build_where("movies", q=q, group=group, res=res, audio=audio, playlist_id=playlist_id, kids_only=kids_only, use_fts=use_fts)
        s_where, s_params = _build_where("series", q=q, group=group, res=res, audio=audio, playlist_id=playlist_id, kids_only=kids_only, use_fts=use_fts)
        m_total = int(conn.execute(f"SELECT COUNT(*) FROM movies {m_where}", m_params).fetchone()[0])
        s_total = int(conn.execute(f"SELECT COUNT(*) FROM series {s_where}", s_params).fetchone()[0])
        total = m_total + s_total
        union_sql = f"""
            SELECT 'movie' AS kind, id, title_lower, rowid AS sort_rank FROM movies {m_where}
            UNION ALL
            SELECT 'series' AS kind, id, title_lower, -total_episodes AS sort_rank FROM series {s_where}
            ORDER BY title_lower ASC, sort_rank ASC
            LIMIT ? OFFSET ?
        """
        index_rows = conn.execute(union_sql, m_params + s_params + [limit, offset]).fetchall()
        movie_ids = [r["id"] for r in index_rows if r["kind"] == "movie"]
        series_ids = [r["id"] for r in index_rows if r["kind"] == "series"]

        movies_by_id = {}
        if movie_ids:
            placeholders = ",".join("?" for _ in movie_ids)
            for mr in conn.execute(f"SELECT * FROM movies WHERE id IN ({placeholders})", movie_ids):
                movies_by_id[mr["id"]] = _movie_row_to_dict(mr)

        series_by_id = {}
        if series_ids:
            placeholders = ",".join("?" for _ in series_ids)
            for sr in conn.execute(f"SELECT * FROM series WHERE id IN ({placeholders})", series_ids):
                series_by_id[sr["id"]] = _series_row_to_dict(sr, seasons=None)

        items = []
        for idx_r in index_rows:
            obj = movies_by_id.get(idx_r["id"]) if idx_r["kind"] == "movie" else series_by_id.get(idx_r["id"])
            if obj:
                items.append(obj)

    return {
        "items": items,
        "total": total,
        "page": page,
        "limit": limit,
        "hasMore": (offset + len(items)) < total,
    }


def browse_vod(
    data_dir,
    item_type="movie",
    page=1,
    limit=60,
    q="",
    group="",
    res="",
    audio="",
    playlist_id="",
    kids_only=False,
):
    page = max(1, int(page or 1))
    limit = max(1, min(120, int(limit or 60)))
    offset = (page - 1) * limit
    q_norm = (q or "").strip()

    if q_norm:
        use_fts = _ensure_fts_populated(data_dir)
    else:
        use_fts = False

    cache_key = (
        os.path.realpath(data_dir),
        get_store_mtime(data_dir),
        "browse",
        item_type,
        page,
        limit,
        q_norm.lower(),
        group,
        res,
        audio,
        playlist_id,
        bool(kids_only),
    )
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    conn = _connect(data_dir, readonly=True)
    if conn is None:
        return {"items": [], "total": 0, "page": page, "limit": limit, "hasMore": False}
    try:
        try:
            result = _execute_browse(conn, item_type, page, limit, offset, q_norm, group, res, audio, playlist_id, kids_only, use_fts=use_fts)
        except sqlite3.OperationalError:
            result = _execute_browse(conn, item_type, page, limit, offset, q_norm, group, res, audio, playlist_id, kids_only, use_fts=False)
        _cache_set(cache_key, result)
        return result
    except sqlite3.Error:
        return {"items": [], "total": 0, "page": page, "limit": limit, "hasMore": False}
    finally:
        conn.close()


def get_item_by_id(data_dir, item_id):
    if not item_id:
        return None
    conn = _connect(data_dir, readonly=True)
    if conn is None:
        return None
    try:
        row = conn.execute("SELECT * FROM movies WHERE id = ?", (item_id,)).fetchone()
        if row:
            return _movie_row_to_dict(row)

        s_row = conn.execute("SELECT * FROM series WHERE id = ?", (item_id,)).fetchone()
        if s_row:
            ep_rows = conn.execute(
                """
                SELECT * FROM episodes
                WHERE series_id = ?
                ORDER BY season_number ASC, episode_number ASC, title ASC
                """,
                (item_id,),
            ).fetchall()
            seasons_map = {}
            for er in ep_rows:
                s_num = int(er["season_number"])
                if s_num not in seasons_map:
                    seasons_map[s_num] = []
                seasons_map[s_num].append(
                    {
                        "id": er["id"],
                        "episodeNumber": int(er["episode_number"]),
                        "title": er["title"],
                        "videoPath": er["video_path"],
                        "posterPath": er["poster_path"] or s_row["poster_path"],
                        "resolution": er["resolution"],
                        "format": er["format"],
                        "audio": er["audio"],
                        "audioLabel": er["audio_label"],
                        "hasSubtitles": False,
                        "subtitles": [],
                        "isM3u": True,
                        "referer": er["referer"],
                        "userAgent": er["user_agent"],
                        "overview": er["overview"],
                    }
                )
            seasons_list = [
                {
                    "seasonNumber": s_num,
                    "title": f"Temporada {s_num:02d}",
                    "episodes": seasons_map[s_num],
                }
                for s_num in sorted(seasons_map.keys())
            ]
            return _series_row_to_dict(s_row, seasons=seasons_list)

        e_row = conn.execute("SELECT * FROM episodes WHERE id = ?", (item_id,)).fetchone()
        if e_row:
            return {
                "id": e_row["id"],
                "type": "episode",
                "seriesId": e_row["series_id"],
                "seasonNumber": int(e_row["season_number"]),
                "episodeNumber": int(e_row["episode_number"]),
                "title": e_row["title"],
                "videoPath": e_row["video_path"],
                "posterPath": e_row["poster_path"],
                "resolution": e_row["resolution"],
                "format": e_row["format"],
                "audio": e_row["audio"],
                "audioLabel": e_row["audio_label"],
                "hasSubtitles": False,
                "subtitles": [],
                "isM3u": True,
                "referer": e_row["referer"],
                "userAgent": e_row["user_agent"],
                "overview": e_row["overview"],
            }
        return None
    finally:
        conn.close()


def get_home_carousels(data_dir):
    cache_key = (os.path.realpath(data_dir), get_store_mtime(data_dir), "home")
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    conn = _connect(data_dir, readonly=True)
    if conn is None:
        return {
            "totals": {"playlistCount": 0, "movieCount": 0, "seriesCount": 0, "episodeCount": 0},
            "lancamentos": [],
            "movies4k": [],
            "seriesFeatured": [],
        }
    try:
        t_row = conn.execute(
            """
            SELECT
                COUNT(*) AS pl_cnt,
                COALESCE(SUM(movie_count), 0) AS m_cnt,
                COALESCE(SUM(series_count), 0) AS s_cnt,
                COALESCE(SUM(episode_count), 0) AS e_cnt
            FROM playlists
            """
        ).fetchone()
        totals = {
            "playlistCount": int(t_row["pl_cnt"] or 0),
            "movieCount": int(t_row["m_cnt"] or 0),
            "seriesCount": int(t_row["s_cnt"] or 0),
            "episodeCount": int(t_row["e_cnt"] or 0),
        }

        lanc_rows = conn.execute(
            """
            SELECT * FROM movies
            WHERE poster_path != '' AND LOWER(m3u_group) LIKE '%lançament%'
            ORDER BY rowid ASC LIMIT 24
            """
        ).fetchall()
        if len(lanc_rows) < 6:
            lanc_rows = conn.execute(
                "SELECT * FROM movies WHERE poster_path != '' ORDER BY rowid ASC LIMIT 24"
            ).fetchall()

        uhd_rows = conn.execute(
            """
            SELECT * FROM movies
            WHERE resolution = '4K' AND poster_path != ''
            ORDER BY rowid ASC LIMIT 24
            """
        ).fetchall()

        ser_rows = conn.execute(
            """
            SELECT * FROM series
            WHERE poster_path != '' AND (
                UPPER(m3u_group) LIKE '%NETFLIX%'
                OR UPPER(m3u_group) LIKE '%AMAZON%'
                OR UPPER(m3u_group) LIKE '%MAX%'
                OR UPPER(m3u_group) LIKE '%DISNEY%'
                OR UPPER(m3u_group) LIKE '%APPLE%'
            )
            ORDER BY total_episodes DESC LIMIT 24
            """
        ).fetchall()
        if len(ser_rows) < 6:
            ser_rows = conn.execute(
                "SELECT * FROM series WHERE poster_path != '' ORDER BY total_episodes DESC LIMIT 24"
            ).fetchall()

        result = {
            "totals": totals,
            "lancamentos": [_movie_row_to_dict(r) for r in lanc_rows],
            "movies4k": [_movie_row_to_dict(r) for r in uhd_rows],
            "seriesFeatured": [_series_row_to_dict(r, seasons=None) for r in ser_rows],
        }
        _cache_set(cache_key, result)
        return result
    except sqlite3.Error:
        return {
            "totals": {"playlistCount": 0, "movieCount": 0, "seriesCount": 0, "episodeCount": 0},
            "lancamentos": [],
            "movies4k": [],
            "seriesFeatured": [],
        }
    finally:
        conn.close()


def main():
    if sys.platform == "win32" and hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass

    parser = argparse.ArgumentParser(description="CineLocal - Importador CLI de Listas M3U / M3U8 VOD")
    sub = parser.add_subparsers(dest="command")

    imp = sub.add_parser("import", help="Importa um arquivo .m3u/.m3u8 para o banco SQLite do CineLocal")
    imp.add_argument("file_path", help="Caminho do arquivo .m3u ou .m3u8")
    imp.add_argument("--name", default="", help="Nome da lista no CineLocal")
    imp.add_argument("--replace-name", action="store_true", help="Substitui lista existente com o mesmo nome")
    imp.add_argument("--data-dir", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "data"))

    args = parser.parse_args()
    if args.command == "import":
        if not os.path.exists(args.file_path):
            print(f"[ERRO] Arquivo não encontrado: {args.file_path}")
            sys.exit(1)
        pl_name = args.name.strip() or os.path.splitext(os.path.basename(args.file_path))[0]
        replace_id = find_playlist_id_by_name(args.data_dir, pl_name) if args.replace_name else None
        t0 = time.monotonic()
        summary, counts = import_playlist_file(
            args.data_dir,
            name=pl_name,
            file_path=args.file_path,
            source_type="file",
            replace_id=replace_id,
        )
        elapsed = time.monotonic() - t0
        print(
            f"[OK] Lista '{summary['name']}' importada em {elapsed:.2f}s: "
            f"{counts['movieCount']} filmes, {counts['seriesCount']} séries ({counts['episodeCount']} episódios)."
        )
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
