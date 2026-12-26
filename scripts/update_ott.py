#!/usr/bin/env python3
"""Daily OTT ranking updater for 지금 뜨는 OTT (https://newsnet-inman.github.io/newsnet/ott/).

Standalone (standard library only) version of fetch_all_live() from
mini-apps/ott-movie-now/app.py. It collects Korean OTT daily rankings and
new-release lists from public pages and writes ott/data.json.

Since the poster/rating upgrade it also extracts real metadata from the same
public pages (no TMDB API key needed):

  * poster   - ott.raondr.com poster image (CloudFront webp), movienote.kr
               poster image (TMDB image CDN)
  * overview - short synopsis from ott.raondr.com work data / movienote.kr
               줄거리 section
  * rating   - ott.raondr.com platform rating (e.g. 쿠팡플레이 4.4/5) or
               movienote.kr ★ score (10-point)

Each item carries ``poster``, ``overview`` and ``rating`` (+ ``rating_scale``,
``rating_source``, ``rating_count`` when a rating exists). These are optional
(TMDB-ready) fields; missing values are written as ``null`` so the app renders
a dark gradient poster badge and hides the rating/synopsis cleanly.

If the TMDB_API_KEY environment variable is set, items still missing a
poster/overview/rating are filled from the official TMDB API and marked with
``rating_source: "TMDB"`` / ``tmdb_id``. Without the key nothing is claimed as
TMDB — the public-page values are kept as-is.

Usage:
    python scripts/update_ott.py                 # writes ott/data.json next to repo root
    python scripts/update_ott.py --out ott/data.json
"""

from __future__ import annotations

import argparse
import concurrent.futures
import html as htmllib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from urllib.parse import quote

HDR = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.7",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

TIMEOUT = 10
RETRIES = 1
MAX_OVERVIEW = 600

RAON_PLATFORMS = [
    ("total", "통합"),
    ("netflix", "넷플릭스"),
    ("tving", "티빙"),
    ("coupang", "쿠팡플레이"),
    ("disney", "디즈니+"),
    ("wavve", "웨이브"),
]


def _get(url: str, timeout: float = TIMEOUT, retries: int = RETRIES) -> str:
    """HTTP GET returning UTF-8 text, with one retry on transient failure."""
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=HDR)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                if status != 200:
                    raise RuntimeError(f"HTTP {status}")
                raw = resp.read()
                return raw.decode("utf-8", errors="replace")
        except Exception as exc:  # noqa: BLE001 - retry any network/parse error
            last_err = exc
            if attempt < retries:
                time.sleep(0.8)
    raise RuntimeError(f"GET {url} failed: {last_err}")


def _clean(s: str) -> str:
    s = re.sub(r"<!--.*?-->", "", s, flags=re.S)
    s = re.sub(r"<[^>]+>", " ", s)
    s = htmllib.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


def _norm_title(title: str) -> str:
    return re.sub(r"\s+", " ", (title or "")).strip().lower()


def _shorten(text: str, limit: int = MAX_OVERVIEW) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    if len(text) <= limit:
        return text
    cut = text[:limit].rstrip()
    # cut at a sentence/word boundary when reasonable
    for sep in (". ", "다. ", "! ", "? "):
        pos = cut.rfind(sep)
        if pos >= limit * 0.6:
            return cut[: pos + 1].strip()
    pos = cut.rfind(" ")
    return (cut[:pos] if pos > limit * 0.6 else cut).strip() + "…"


# ---------------------------------------------------------------------------
# ott.raondr.com — Next.js flight payload carries work metadata per ranking
# ---------------------------------------------------------------------------

def _flight_text(html_text: str) -> str:
    chunks = re.findall(r'self\.__next_f\.push\(\[1,"(.*?)"\]\)</script>', html_text, re.S)
    out = []
    for c in chunks:
        try:
            out.append(json.loads('"' + c + '"'))
        except Exception:
            continue
    return "".join(out)


def _extract_json_array(s: str, start: int) -> str | None:
    """Return the balanced JSON array starting at s[start] == '['."""
    if start >= len(s) or s[start] != "[":
        return None
    depth = 0
    in_str = False
    esc = False
    for k in range(start, len(s)):
        ch = s[k]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
                if depth == 0:
                    return s[start : k + 1]
    return None


def _raon_meta_from_work(work: dict) -> dict:
    """Poster / synopsis / platform rating / clean meta line for a work."""
    meta: dict = {}
    poster = (work.get("poster_url") or "").strip()
    if poster.startswith("http"):
        meta["poster"] = poster
    raw_syn = (work.get("synopsis") or "").strip()
    paras = [p.strip() for p in re.split(r"\n\s*\n", raw_syn) if p.strip()]
    if (
        len(paras) > 1
        and len(paras[0]) <= 60
        and ("종료 예정" in paras[0] or "서비스 종료" in paras[0])
    ):
        paras = paras[1:]
    syn = _shorten(" ".join(paras))
    if syn:
        meta["overview"] = syn

    genres = (work.get("genres") or "").replace(", ", " · ").strip()
    actors = [a.strip() for a in (work.get("actors") or "").split(",") if a.strip()]
    parts = [p for p in [genres, " · ".join(actors[:2])] if p]
    if parts:
        meta["meta"] = " · ".join(parts)

    pr = work.get("platform_rating")
    if isinstance(pr, dict):
        avg = pr.get("average")
        if isinstance(avg, (int, float)) and avg > 0:
            meta["rating"] = round(float(avg), 1)
            scale = pr.get("scale")
            meta["rating_scale"] = int(scale) if isinstance(scale, (int, float)) and scale else 5
            src = (pr.get("provider_name") or "").strip()
            meta["rating_source"] = src or "제공처"
            cnt = pr.get("count")
            if isinstance(cnt, (int, float)) and cnt > 0:
                meta["rating_count"] = int(cnt)
    return meta


def _raon_work_map(html_text: str) -> dict:
    """title(normalized) -> metadata dict parsed from the flight payload."""
    flight = _flight_text(html_text)
    out: dict = {}
    if not flight:
        return out
    idx = 0
    needle = '"items":['
    while True:
        i = flight.find(needle, idx)
        if i < 0:
            break
        idx = i + len(needle)
        arr = _extract_json_array(flight, i + len('"items":'))
        if not arr:
            continue
        try:
            items = json.loads(arr)
        except Exception:
            continue
        if not isinstance(items, list):
            continue
        for it in items:
            if not isinstance(it, dict):
                continue
            w = it.get("work")
            if not isinstance(w, dict) or not w.get("title"):
                continue
            rec = _raon_meta_from_work(w)
            if rec:
                out[_norm_title(w["title"])] = rec
    return out


def _apply_meta(item: dict, rec: dict | None, only_missing: bool = False) -> None:
    if not rec:
        return
    for key in ("poster", "overview", "rating", "rating_scale", "rating_source", "rating_count"):
        val = rec.get(key)
        if val in (None, ""):
            continue
        if only_missing and item.get(key) not in (None, ""):
            continue
        item[key] = val


# ---------------------------------------------------------------------------
# platform helpers
# ---------------------------------------------------------------------------

def _direct_platform_url(platform_name: str, title: str, fallback_url: str = "") -> str:
    q = quote(title)
    p = (platform_name or "").strip()
    if fallback_url and any(
        d in fallback_url
        for d in (
            "netflix.com",
            "tving.com",
            "coupangplay.com",
            "disneyplus.com",
            "wavve.com",
            "tv.apple.com",
            "watcha.com",
        )
    ):
        return fallback_url
    if "넷플릭스" in p:
        return f"https://www.netflix.com/kr/search?q={q}"
    if "티빙" in p:
        return f"https://www.tving.com/search?keyword={q}"
    if "쿠팡" in p:
        return f"https://www.coupangplay.com/search?q={q}"
    if "디즈니" in p:
        return "https://www.disneyplus.com/ko-kr/search"
    if "웨이브" in p:
        return f"https://www.wavve.com/search/search?searchWord={q}"
    if "애플" in p or "Apple" in p:
        return f"https://tv.apple.com/kr/search?term={q}"
    if "왓챠" in p:
        return f"https://watcha.com/search?query={q}"
    if "극장" in p:
        return f"https://www.cgv.co.kr/search/?query={q}"
    return f"https://search.naver.com/search.naver?query={quote(title + ' 보는곳')}"


def _theater_links(title: str) -> dict:
    q = quote(title)
    return {
        "CGV": f"https://www.cgv.co.kr/search/?query={q}",
        "메가박스": f"https://www.megabox.co.kr/movie?searchText={q}",
        "롯데시네마": f"https://www.lottecinema.co.kr/NLCHS/Movie/Search?searchText={q}",
    }


# ---------------------------------------------------------------------------
# ott.raondr.com rankings
# ---------------------------------------------------------------------------

def _fetch_raon(slug: str, label: str, kind: str):
    # kind: "movie" or "series"
    url = f"https://ott.raondr.com/rankings/{slug}/{kind}"
    text = _get(url)
    work_map = _raon_work_map(text)

    date_m = re.search(r"(\d{4}\.\d{2}\.\d{2})\s*기준", text)
    rank_date = date_m.group(1) if date_m else ""
    limit = 20 if slug == "total" else 10

    items = []
    # \b after li keeps <link ...> in <head> from being matched
    for raw in re.findall(r"<li\b[^>]*>(.*?)</li>", text, re.S):
        h3 = re.search(r"<h3[^>]*>(.*?)</h3>", raw, re.S)
        if not h3:
            continue
        title = _clean(h3.group(1))
        if not title:
            continue

        rank = len(items) + 1
        p_m = re.search(r'<p class="mt-0\.5[^"]*"[^>]*>(.*?)</p>', raw, re.S)
        if not p_m:
            p_m = re.search(r"<p[^>]*>(.*?)</p>", raw, re.S)
        meta = _clean(p_m.group(1)) if p_m else ""

        ext_m = re.search(
            r'href="(https?://(?:www\.)?(?:netflix|tving|coupangplay|disneyplus|wavve|tv\.apple|watcha)[^"]*)"',
            raw,
            re.I,
        )
        plat = ""
        if slug == "total":
            pl_m = re.search(
                r'class="truncate">([^<]+)</span>\s*<span[^>]*>↗</span>', raw
            )
            if pl_m:
                plat = _clean(pl_m.group(1))
        plat_final = plat or (label if slug != "total" else "")
        item_url = _direct_platform_url(
            plat_final, title, ext_m.group(1) if ext_m else ""
        )

        raw_clean = re.sub(r"<!--.*?-->", "", raw, flags=re.S)
        delta = ""
        is_new = False
        if re.search(r">\s*NEW\s*<", raw_clean):
            delta = "NEW"
            is_new = True
        else:
            dm = re.search(r"(▲|▼)\s*(\d+)", raw_clean)
            if dm:
                delta = f"{dm.group(1)}{dm.group(2)}"

        item = {
            "rank": rank,
            "title": title,
            "meta": meta,
            "platform": plat_final,
            "kind": "영화" if kind == "movie" else "드라마·TV",
            "delta": delta,
            "is_new": is_new,
            "url": item_url,
        }
        rec = work_map.get(_norm_title(title))
        if rec:
            # use the cleaner genre·cast line from the work data when available
            if rec.get("meta"):
                item["meta"] = rec["meta"]
            _apply_meta(item, rec)

        items.append(item)
        if len(items) >= limit:
            break

    return slug, kind, rank_date, items


# ---------------------------------------------------------------------------
# movienote.kr
# ---------------------------------------------------------------------------

_MN_CARD_RE = re.compile(r'<a\b([^>]*class="card[^"]*"[^>]*)>(.*?)</a>', re.S)


def _parse_mn_cards(fragment: str):
    cards = []
    for m in _MN_CARD_RE.finditer(fragment):
        attrs, inner = m.group(1), m.group(2)
        href_m = re.search(r'href="([^"]+)"', attrs)
        t_m = re.search(r'<span class="t">([^<]+)</span>', inner)
        if not (href_m and t_m):
            continue
        img_m = re.search(r'<img[^>]*src="([^"]+)"', inner)
        href = href_m.group(1)
        title = _clean(t_m.group(1))
        if not title:
            continue
        cards.append(
            {
                "title": title,
                "href": href,
                "detail_url": ("https://movienote.kr" + href) if href.startswith("/") else href,
                "poster": img_m.group(1) if img_m else "",
            }
        )
    return cards


def _fetch_movienote_home():
    text = _get("https://movienote.kr/")

    apple_movie, apple_series, boxoffice = [], [], []
    new_movies, new_series = [], []
    bo_date = ""

    for sec in re.findall(r"<section[^>]*>(.*?)</section>", text, re.S):
        h2_m = re.search(r"<h2[^>]*>(.*?)</h2>", sec, re.S)
        if not h2_m:
            continue
        heading = _clean(h2_m.group(1))
        cards = _parse_mn_cards(sec)

        if "극장 박스오피스" in heading:
            dm = re.search(r"(\d{4}-\d{2}-\d{2})", heading)
            bo_date = dm.group(1).replace("-", ".") if dm else ""
            for i, c in enumerate(cards[:10], 1):
                boxoffice.append(
                    {
                        "rank": i,
                        "title": c["title"],
                        "meta": "극장 박스오피스 · CGV/메가박스/롯데시네마",
                        "platform": "극장",
                        "kind": "영화",
                        "delta": "",
                        "is_new": False,
                        "url": f"https://www.cgv.co.kr/search/?query={quote(c['title'])}",
                        "theater_links": _theater_links(c["title"]),
                        "poster": c["poster"] or None,
                        "_detail_url": c["detail_url"],
                    }
                )
        elif "애플TV+ 영화" in heading:
            for i, c in enumerate(cards[:10], 1):
                apple_movie.append(
                    {
                        "rank": i,
                        "title": c["title"],
                        "meta": "Apple TV+ 영화 TOP",
                        "platform": "애플TV+",
                        "kind": "영화",
                        "delta": "",
                        "is_new": False,
                        "url": f"https://tv.apple.com/kr/search?term={quote(c['title'])}",
                        "poster": c["poster"] or None,
                        "_detail_url": c["detail_url"],
                    }
                )
        elif "애플TV+ 드라마" in heading:
            for i, c in enumerate(cards[:10], 1):
                apple_series.append(
                    {
                        "rank": i,
                        "title": c["title"],
                        "meta": "Apple TV+ 드라마·시리즈 TOP",
                        "platform": "애플TV+",
                        "kind": "드라마·TV",
                        "delta": "",
                        "is_new": False,
                        "url": f"https://tv.apple.com/kr/search?term={quote(c['title'])}",
                        "poster": c["poster"] or None,
                        "_detail_url": c["detail_url"],
                    }
                )
        elif "새로 올라온 영화" in heading:
            for c in cards[:12]:
                new_movies.append(
                    {
                        "title": c["title"],
                        "platform": "신작 등록",
                        "kind": "영화",
                        "meta": "최신 공개 영화",
                        "url": f"https://search.naver.com/search.naver?query={quote(c['title'] + ' 영화 보는곳')}",
                        "poster": c["poster"] or None,
                        "_detail_url": c["detail_url"],
                    }
                )
        elif "새로 올라온 시리즈" in heading:
            for c in cards[:12]:
                new_series.append(
                    {
                        "title": c["title"],
                        "platform": "신작 등록",
                        "kind": "드라마·TV",
                        "meta": "최신 공개 시리즈·TV",
                        "url": f"https://search.naver.com/search.naver?query={quote(c['title'] + ' OTT 보는곳')}",
                        "poster": c["poster"] or None,
                        "_detail_url": c["detail_url"],
                    }
                )

    return bo_date, boxoffice, apple_movie, apple_series, new_movies, new_series


def _fetch_movienote_list(kind: str):
    # kind: "movie" or "series"
    text = _get(f"https://movienote.kr/{kind}/")

    out = []
    label = "영화" if kind == "movie" else "드라마·TV"
    for c in _parse_mn_cards(text):
        out.append(
            {
                "title": c["title"],
                "platform": "OTT·극장 신작" if kind == "movie" else "OTT·TV 신작",
                "kind": label,
                "meta": f"최신 공개 {label}",
                "url": c["detail_url"],
                "poster": c["poster"] or None,
                "_detail_url": c["detail_url"],
            }
        )
        if len(out) >= 20:
            break
    return out


def _fetch_movienote_detail(url: str) -> dict:
    """Read the ★ rating and the 줄거리 section from a movienote.kr detail page."""
    text = _get(url)
    rec: dict = {}
    st = re.search(r'<span class="st">\s*★\s*([0-9]+(?:\.[0-9]+)?)\s*</span>', text)
    if st:
        try:
            val = float(st.group(1))
            if val > 0:
                rec["rating"] = round(val, 1)
                rec["rating_scale"] = 10
                rec["rating_source"] = "무비노트 ★"
        except ValueError:
            pass
    hm = re.search(
        r'<h2[^>]*>[^<]*줄거리[^<]*</h2>(.*?)(?=<h2|<div class="admid"|</article>|$)',
        text,
        re.S,
    )
    if hm:
        chunk = hm.group(1)
        fold = re.search(r'<div class="fold">(.*?)</div>', chunk, re.S)
        body = fold.group(1) if fold else chunk
        ps = re.findall(r"<p[^>]*>(.*?)</p>", body, re.S)
        syn = " ".join(_clean(p) for p in ps if _clean(p))
        syn = _shorten(syn)
        if syn:
            rec["overview"] = syn
    return rec


# ---------------------------------------------------------------------------
# mobolrang.com — Apple TV+ Korea TOP 10 (drama + movie rows)
# ---------------------------------------------------------------------------

_MB_RANK_A_RE = re.compile(r"<a\b([^>]*)>(.*?)</a>", re.S)


def _parse_mobolrang_rank(seg: str) -> list:
    """Parse the ranked <a> rows (hero / card / row) of one mobolrang section."""
    out: list = []
    seen_ranks: set = set()
    for m in _MB_RANK_A_RE.finditer(seg):
        attrs, inner = m.group(1), m.group(2)
        cls_m = re.search(r'class="([^"]*)"', attrs)
        cls = cls_m.group(1) if cls_m else ""
        # the narrow layout repeats low ranks in <a class="row only-narrow">
        if "only-narrow" in cls:
            continue
        if not (cls.startswith("hero") or cls.startswith("card") or cls.startswith("row")):
            continue
        rk_m = re.search(r'<span class="rk">(\d+)</span>', inner)
        if not rk_m:
            continue
        rank = int(rk_m.group(1))
        if rank in seen_ranks:
            continue

        aria_m = re.search(r'aria-label="([^"]*)"', attrs)
        title = _clean(aria_m.group(1)) if aria_m else ""
        if not title:
            t_m = re.search(r'<span class="(?:tt|sronly)">(.*?)</span>', inner, re.S)
            title = _clean(t_m.group(1)) if t_m else ""
        if not title:
            continue

        href_m = re.search(r'href="([^"]+)"', attrs)
        detail_url = ""
        if href_m:
            slug_m = re.search(r"/title/([^/?#]+)/?", href_m.group(1))
            if slug_m:
                detail_url = f"https://mobolrang.com/title/{slug_m.group(1)}/"

        img_m = re.search(r'<img class="(?:bg|th)"[^>]*src="([^"]+)"', inner)
        poster = img_m.group(1) if img_m else ""
        if poster:
            poster = re.sub(r"/t/p/(?:w\d+|original)/", "/t/p/w342/", poster)

        delta = ""
        is_new = False
        b_m = re.search(r'<span class="b ([^"]*)">([^<]*)</span>', inner)
        if b_m:
            bcls, btxt = b_m.group(1), _clean(b_m.group(2))
            if "new" in bcls:
                delta, is_new = "NEW", True
            elif ("up" in bcls or "down" in bcls) and btxt:
                delta = btxt.replace(" ", "")

        rating = None
        sc_m = re.search(r'<span class="sc[^"]*">\s*★\s*([0-9]+(?:\.[0-9]+)?)\s*</span>', inner)
        if sc_m:
            try:
                val = float(sc_m.group(1))
                if val > 0:
                    rating = round(val, 1)
            except ValueError:
                rating = None
        gen_m = re.search(r'<span class="gen">([^<]*)</span>', inner)
        yr_m = re.search(r'<span class="yr">([^<]*)</span>', inner)

        out.append(
            {
                "rank": rank,
                "title": title,
                "detail_url": detail_url,
                "poster": poster,
                "delta": delta,
                "is_new": is_new,
                "rating": rating,
                "genre": _clean(gen_m.group(1)) if gen_m else "",
                "year": _clean(yr_m.group(1)) if yr_m else "",
            }
        )
        seen_ranks.add(rank)
    return out


def _fetch_mobolrang_title(url: str) -> dict:
    """Read poster (w342), synopsis and ★ rating from a mobolrang title page's JSON-LD."""
    text = _get(url)
    rec: dict = {}
    for m in re.finditer(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', text, re.S):
        try:
            obj = json.loads(m.group(1).strip())
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("@type") not in ("Movie", "TVSeries", "TVMiniSeries"):
            continue
        img = obj.get("image")
        if isinstance(img, str) and "image.tmdb.org" in img:
            rec["poster"] = img
        desc = (obj.get("description") or "").strip()
        if desc:
            rec["overview"] = _shorten(desc)
        ar = obj.get("aggregateRating") or {}
        try:
            val = float(ar.get("ratingValue"))
            if val > 0:
                rec["rating"] = round(val, 1)
                rec["rating_scale"] = 10
                rec["rating_source"] = "머볼랭 ★"
                rc = ar.get("ratingCount")
                if rc:
                    rec["rating_count"] = int(rc)
        except (TypeError, ValueError):
            pass
        break
    return rec


def _fetch_mobolrang_apple():
    """Apple TV+ Korea TOP 10 for movies and series from mobolrang.com.

    Returns (movie_items, series_items). The page's Apple TV+ block holds two
    <section> lists: '드라마 TOP 10' and '영화 TOP 10'.
    """
    text = _get("https://mobolrang.com/rank/apple-tv/")
    block = text
    am = re.search(r'<div class="rkit[^"]*"\s+data-pf="apple-tv"', text)
    if am:
        nxt = re.search(r'<div class="rkit\b', text[am.end():])
        block = text[am.start(): am.end() + nxt.start()] if nxt else text[am.start():]

    parsed = {"movie": [], "series": []}
    for sec in re.findall(r"<section[^>]*>(.*?)</section>", block, re.S):
        h2 = re.search(r"<h2[^>]*>(.*?)</h2>", sec, re.S)
        heading = _clean(h2.group(1)) if h2 else ""
        ranks = _parse_mobolrang_rank(sec)
        if not ranks:
            continue
        if "드라마" in heading and not parsed["series"]:
            parsed["series"] = [r for r in ranks if r["rank"] <= 10][:10]
        elif "영화" in heading and not parsed["movie"]:
            parsed["movie"] = [r for r in ranks if r["rank"] <= 10][:10]

    urls = sorted({r["detail_url"] for k in parsed for r in parsed[k] if r.get("detail_url")})
    details: dict = {}
    if urls:
        def _one(u):
            try:
                return u, _fetch_mobolrang_title(u)
            except Exception as exc:  # noqa: BLE001
                print(f"[warn] mobolrang title failed {u}: {exc}", file=sys.stderr)
                return u, {}

        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
            for u, rec in ex.map(_one, urls):
                details[u] = rec

    def build(ranks, kind_label, fallback_meta):
        items = []
        for r in ranks:
            rec = details.get(r.get("detail_url") or "") or {}
            meta_bits = [x for x in (r.get("genre"), r.get("year")) if x]
            item = {
                "rank": r["rank"],
                "title": r["title"],
                "meta": " · ".join(meta_bits) if meta_bits else fallback_meta,
                "platform": "애플TV+",
                "kind": kind_label,
                "delta": r["delta"],
                "is_new": r["is_new"],
                "url": f"https://tv.apple.com/kr/search?term={quote(r['title'])}",
                "poster": rec.get("poster") or r.get("poster") or None,
            }
            if rec.get("overview"):
                item["overview"] = rec["overview"]
            if rec.get("rating"):
                item["rating"] = rec["rating"]
                item["rating_scale"] = rec.get("rating_scale", 10)
                item["rating_source"] = rec.get("rating_source", "머볼랭 ★")
                if rec.get("rating_count"):
                    item["rating_count"] = rec["rating_count"]
            elif r.get("rating"):
                item["rating"] = r["rating"]
                item["rating_scale"] = 10
                item["rating_source"] = "머볼랭 ★"
            items.append(item)
        return items

    return (
        build(parsed["movie"], "영화", "Apple TV+ 영화 TOP 10"),
        build(parsed["series"], "드라마·TV", "Apple TV+ 드라마 TOP 10"),
    )


def _fetch_watcha():
    text = _get("https://ott.helperjd.com/platform/watcha/")

    items = []
    seen = set()
    for m in re.finditer(r"<h3[^>]*>(.*?)</h3>", text, re.S):
        title = _clean(m.group(1))
        if not title or "왓챠 키노라이츠" in title or "목록" in title or title in seen:
            continue
        seen.add(title)
        items.append(
            {
                "rank": len(items) + 1,
                "title": title,
                "meta": "키노라이츠 공개 필터 기준 (영화·TV 통합)",
                "platform": "왓챠",
                "kind": "영화·TV",
                "delta": "",
                "is_new": False,
                "url": f"https://watcha.com/search?query={quote(title)}",
            }
        )
        if len(items) >= 12:
            break

    dm = re.search(r"(\d{4}-\d{2}-\d{2})", text)
    w_date = dm.group(1).replace("-", ".") if dm else ""
    return w_date, items


# ---------------------------------------------------------------------------
# optional TMDB API enrichment (only when TMDB_API_KEY is set)
# ---------------------------------------------------------------------------

def _tmdb_lookup(title: str, kind: str, api_key: str) -> dict | None:
    search_type = "tv" if ("드라마" in kind or "TV" in kind) else "movie"
    qs = urllib.parse.urlencode({"api_key": api_key, "language": "ko-KR", "query": title})
    url = f"https://api.themoviedb.org/3/search/{search_type}?{qs}"
    try:
        text = _get(url, timeout=8)
        data = json.loads(text)
    except Exception:
        return None
    results = data.get("results") or []
    if not results:
        return None
    r = results[0]
    rec: dict = {}
    if r.get("poster_path"):
        rec["poster"] = f"https://image.tmdb.org/t/p/w342{r['poster_path']}"
    if (r.get("overview") or "").strip():
        rec["overview"] = _shorten(r["overview"].strip())
    va = r.get("vote_average")
    vc = r.get("vote_count")
    if isinstance(va, (int, float)) and va > 0 and (not vc or vc >= 5):
        rec["rating"] = round(float(va), 1)
        rec["rating_scale"] = 10
        rec["rating_source"] = "TMDB"
        if isinstance(vc, (int, float)):
            rec["rating_count"] = int(vc)
    if r.get("id"):
        rec["tmdb_id"] = r["id"]
    return rec or None


def _tmdb_fill(meta_by_title: dict, titles: list, api_key: str) -> int:
    """Fill items that still lack poster/overview/rating from the TMDB API."""
    todo = []
    for t in titles:
        rec = meta_by_title.get(t)
        if not rec or not (rec.get("poster") and rec.get("overview") and rec.get("rating")):
            todo.append(t)
    filled = 0
    if not todo:
        return 0

    def work(t):
        rec = meta_by_title.get(t) or {}
        got = _tmdb_lookup(rec.get("title_display") or t, rec.get("kind") or "영화", api_key)
        return t, got

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        for t, got in ex.map(work, todo):
            if not got:
                continue
            rec = meta_by_title.setdefault(t, {})
            for k, v in got.items():
                rec.setdefault(k, v)
            filled += 1
    return filled


# ---------------------------------------------------------------------------
# metadata merge
# ---------------------------------------------------------------------------

def _iter_all_items(data: dict):
    for section in ("movies", "series"):
        for bucket in (data.get(section) or {}).values():
            for it in bucket.get("items") or []:
                yield it
    for key in ("new_movies", "new_series"):
        for it in data.get(key) or []:
            yield it


def _merge_rec(base: dict, extra: dict) -> dict:
    for k, v in extra.items():
        if v in (None, ""):
            continue
        if base.get(k) in (None, ""):
            base[k] = v
    return base


def _finalize_metadata(data: dict, meta_by_title: dict) -> None:
    """Apply collected metadata to every item and normalise optional fields."""
    for it in _iter_all_items(data):
        title_key = _norm_title(it.get("title") or "")
        rec = meta_by_title.get(title_key)
        if rec:
            _apply_meta(it, rec, only_missing=True)
        it.pop("_detail_url", None)
        # optional TMDB-ready fields always present (null when unavailable)
        it.setdefault("poster", None)
        it.setdefault("overview", None)
        it.setdefault("rating", None)
        if it.get("rating") in (None, ""):
            it["rating"] = None
            for k in ("rating_scale", "rating_source", "rating_count", "tmdb_id"):
                it.pop(k, None)
        else:
            it.setdefault("rating_scale", 10)
            it.setdefault("rating_source", "")

    # top-level provenance note
    items = list(_iter_all_items(data))
    total = len(items)
    with_poster = sum(1 for x in items if x.get("poster"))
    with_overview = sum(1 for x in items if x.get("overview"))
    with_rating = sum(1 for x in items if x.get("rating") is not None)
    tmdb_key = os.environ.get("TMDB_API_KEY", "").strip()
    data["meta"] = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "metadata": {
            "poster": "공개 페이지 포스터 이미지 URL — ott.raondr.com(CloudFront webp), movienote.kr(TMDB image CDN)",
            "overview": "공개 페이지 줄거리·작품 소개 — ott.raondr.com synopsis, movienote.kr 줄거리",
            "rating": "공개 페이지 평점 — rating_source·rating_scale 참고 (ott.raondr.com 제공처 평점 5점제, movienote.kr ★ 10점제)",
            "coverage": {
                "total_items": total,
                "with_poster": with_poster,
                "with_overview": with_overview,
                "with_rating": with_rating,
            },
        },
        "tmdb_api": {
            "connected": bool(tmdb_key),
            "note": (
                "TMDB_API_KEY 환경변수로 official TMDB API 보강이 켜져 있음 (rating_source: TMDB)."
                if tmdb_key
                else "TMDB API 키 미연결 — 위 값은 공개 페이지에서 추출한 실제 값이며, poster·overview·rating 필드는 TMDB 필드와 같은 이름·형태로 두어 키 연결 시 그대로 보강할 수 있음."
            ),
        },
    }


def fetch_all_live():
    def empty_bucket(name, source):
        return {"name": name, "source": source, "date": "", "items": []}

    order = [
        "total",
        "netflix",
        "tving",
        "coupang",
        "wavve",
        "disney",
        "watcha",
        "apple",
        "boxoffice",
    ]
    movies = {
        "total": empty_bucket("통합", "ott.raondr.com"),
        "netflix": empty_bucket("넷플릭스", "ott.raondr.com"),
        "tving": empty_bucket("티빙", "ott.raondr.com"),
        "coupang": empty_bucket("쿠팡플레이", "ott.raondr.com"),
        "disney": empty_bucket("디즈니+", "ott.raondr.com"),
        "wavve": empty_bucket("웨이브", "ott.raondr.com"),
        "apple": empty_bucket("애플TV+", "mobolrang.com"),
        "watcha": empty_bucket("왓챠", "키노라이츠 기준"),
        "boxoffice": empty_bucket("극장", "movienote.kr"),
    }
    series = {
        "total": empty_bucket("통합", "ott.raondr.com"),
        "netflix": empty_bucket("넷플릭스", "ott.raondr.com"),
        "tving": empty_bucket("티빙", "ott.raondr.com"),
        "coupang": empty_bucket("쿠팡플레이", "ott.raondr.com"),
        "disney": empty_bucket("디즈니+", "ott.raondr.com"),
        "wavve": empty_bucket("웨이브", "ott.raondr.com"),
        "apple": empty_bucket("애플TV+", "mobolrang.com"),
        "watcha": empty_bucket("왓챠", "키노라이츠 기준"),
    }
    new_movies, new_series = [], []
    primary_date = ""
    bo_date = ""

    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
        raon_futs = []
        for slug, label in RAON_PLATFORMS:
            raon_futs.append(ex.submit(_fetch_raon, slug, label, "movie"))
            raon_futs.append(ex.submit(_fetch_raon, slug, label, "series"))

        mn_home_fut = ex.submit(_fetch_movienote_home)
        mn_new_m_fut = ex.submit(_fetch_movienote_list, "movie")
        mn_new_s_fut = ex.submit(_fetch_movienote_list, "series")
        watcha_fut = ex.submit(_fetch_watcha)
        apple_fut = ex.submit(_fetch_mobolrang_apple)

        for fut in raon_futs:
            try:
                slug, kind, rdate, items = fut.result(timeout=30)
                target = movies if kind == "movie" else series
                if items:
                    target[slug]["items"] = items
                    target[slug]["date"] = rdate
                    if rdate and not primary_date:
                        primary_date = rdate
            except Exception as exc:  # noqa: BLE001
                print(f"[warn] raon fetch failed: {exc}", file=sys.stderr)

        try:
            bo_date, bo, am, aser, hnm, hns = mn_home_fut.result(timeout=30)
            if bo:
                movies["boxoffice"]["items"] = bo
                movies["boxoffice"]["date"] = bo_date
            if am:
                movies["apple"]["items"] = am
                movies["apple"]["source"] = "movienote.kr"
                movies["apple"]["date"] = bo_date or primary_date
            if aser:
                series["apple"]["items"] = aser
                series["apple"]["source"] = "movienote.kr"
                series["apple"]["date"] = bo_date or primary_date
            new_movies.extend(hnm)
            new_series.extend(hns)
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] movienote home failed: {exc}", file=sys.stderr)

        # Apple TV+ TOP 10 (drama + movie) from mobolrang.com; replaces the
        # movienote TOP 5 when it returns a clean list.
        try:
            mb_movies, mb_series = apple_fut.result(timeout=90)
            if mb_movies:
                movies["apple"]["items"] = mb_movies
                movies["apple"]["source"] = "mobolrang.com"
                movies["apple"]["date"] = bo_date or primary_date or time.strftime("%Y.%m.%d")
            if mb_series:
                series["apple"]["items"] = mb_series
                series["apple"]["source"] = "mobolrang.com"
                series["apple"]["date"] = bo_date or primary_date or time.strftime("%Y.%m.%d")
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] mobolrang apple fetch failed: {exc}", file=sys.stderr)

        try:
            more_m = mn_new_m_fut.result(timeout=30)
            seen = {x["title"] for x in new_movies}
            for x in more_m:
                if x["title"] not in seen:
                    new_movies.append(x)
                    seen.add(x["title"])
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] movienote movie list failed: {exc}", file=sys.stderr)

        try:
            more_s = mn_new_s_fut.result(timeout=30)
            seen = {x["title"] for x in new_series}
            for x in more_s:
                if x["title"] not in seen:
                    new_series.append(x)
                    seen.add(x["title"])
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] movienote series list failed: {exc}", file=sys.stderr)

        try:
            w_date, w_items = watcha_fut.result(timeout=30)
            if w_items:
                movies["watcha"]["items"] = w_items
                movies["watcha"]["date"] = w_date
                series["watcha"]["items"] = w_items
                series["watcha"]["date"] = w_date
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] watcha fetch failed: {exc}", file=sys.stderr)

    def merge_new(bucket_dict, raw_list, kind_label):
        chart_rank_map = {}
        chart_url_map = {}
        for it in bucket_dict.get("total", {}).get("items", []):
            if it["title"] not in chart_rank_map:
                chart_rank_map[it["title"]] = (it["rank"], "통합")
                chart_url_map[it["title"]] = (it.get("platform") or "", it.get("url") or "")
        for slug in ("netflix", "tving", "coupang", "disney", "wavve", "apple"):
            for it in bucket_dict.get(slug, {}).get("items", []):
                if it["title"] not in chart_rank_map:
                    chart_rank_map[it["title"]] = (it["rank"], bucket_dict[slug]["name"])
                    chart_url_map[it["title"]] = (bucket_dict[slug]["name"], it.get("url") or "")

        chart_new = []
        seen = set()
        for slug in ("netflix", "tving", "coupang", "disney", "wavve"):
            for it in bucket_dict[slug]["items"]:
                if it.get("is_new") and it["title"] not in seen:
                    seen.add(it["title"])
                    cr = chart_rank_map.get(it["title"])
                    chart_new.append(
                        {
                            "title": it["title"],
                            "platform": bucket_dict[slug]["name"],
                            "kind": kind_label,
                            "meta": it.get("meta") or f'{bucket_dict[slug]["name"]} 차트 신규 진입',
                            "url": it["url"],
                            "is_chart_new": True,
                            "chart_rank": cr[0] if cr else it["rank"],
                            "chart_label": f"{cr[1]} {cr[0]}위" if cr else f"{bucket_dict[slug]['name']} {it['rank']}위",
                            "poster": it.get("poster"),
                            "overview": it.get("overview"),
                            "rating": it.get("rating"),
                            "rating_scale": it.get("rating_scale"),
                            "rating_source": it.get("rating_source"),
                            "rating_count": it.get("rating_count"),
                        }
                    )
        chart_new.sort(key=lambda x: x.get("chart_rank", 999))

        ranked_raw = []
        unranked_raw = []
        for x in raw_list:
            if x["title"] in seen:
                continue
            seen.add(x["title"])
            cr = chart_rank_map.get(x["title"])
            if cr:
                x = dict(x)
                x["chart_rank"] = cr[0]
                x["chart_label"] = f"{cr[1]} {cr[0]}위"
                cu = chart_url_map.get(x["title"])
                if cu:
                    if cu[0]:
                        x["platform"] = cu[0]
                    if cu[1]:
                        x["url"] = cu[1]
                ranked_raw.append(x)
            else:
                x = dict(x)
                if "movienote.kr" in (x.get("url") or ""):
                    x["url"] = f"https://search.naver.com/search.naver?query={quote(x['title'] + ' 보는곳')}"
                unranked_raw.append(x)
        ranked_raw.sort(key=lambda x: x.get("chart_rank", 999))

        out = chart_new + ranked_raw + unranked_raw
        out = out[:28]
        for idx, item in enumerate(out, 1):
            item["rank"] = idx
        return out

    data = {
        "date": primary_date,
        "order": order,
        "series_order": [x for x in order if x != "boxoffice"],
        "movies": movies,
        "series": series,
        "new_movies": merge_new(movies, new_movies, "영화"),
        "new_series": merge_new(series, new_series, "드라마·TV"),
    }

    # ---- collect metadata by title (raondr first, movienote detail fills gaps)
    meta_by_title: dict = {}
    for it in _iter_all_items(data):
        key = _norm_title(it.get("title") or "")
        if not key:
            continue
        rec = {}
        for k in ("poster", "overview", "rating", "rating_scale", "rating_source", "rating_count"):
            if it.get(k) not in (None, ""):
                rec[k] = it[k]
        if rec:
            base = meta_by_title.setdefault(key, {})
            _merge_rec(base, rec)

    # ---- movienote detail pages: ★ rating + 줄거리 (unique detail URLs only)
    detail_urls = {}
    for it in _iter_all_items(data):
        du = it.get("_detail_url")
        if du:
            detail_urls.setdefault(du, None)

    detail_results: dict = {}
    if detail_urls:
        def _one(u):
            try:
                return u, _fetch_movienote_detail(u)
            except Exception as exc:  # noqa: BLE001
                print(f"[warn] movienote detail failed {u}: {exc}", file=sys.stderr)
                return u, {}

        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
            for u, rec in ex.map(_one, list(detail_urls.keys())):
                detail_results[u] = rec

    for it in _iter_all_items(data):
        du = it.get("_detail_url")
        if not du:
            continue
        rec = detail_results.get(du) or {}
        key = _norm_title(it.get("title") or "")
        if rec and key:
            base = meta_by_title.setdefault(key, {})
            _merge_rec(base, rec)

    # ---- optional TMDB API fill (no-op without TMDB_API_KEY)
    tmdb_key = os.environ.get("TMDB_API_KEY", "").strip()
    if tmdb_key:
        display = {}
        for it in _iter_all_items(data):
            key = _norm_title(it.get("title") or "")
            if key and key not in display:
                display[key] = {"title_display": it.get("title") or "", "kind": it.get("kind") or ""}
        for k, v in display.items():
            meta_by_title.setdefault(k, {}).update(v)
        try:
            filled = _tmdb_fill(meta_by_title, list(display.keys()), tmdb_key)
            print(f"[ok] TMDB API filled {filled} titles", file=sys.stderr)
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] TMDB fill failed: {exc}", file=sys.stderr)
        for k in display:
            meta_by_title.get(k, {}).pop("title_display", None)
            meta_by_title.get(k, {}).pop("kind", None)

    _finalize_metadata(data, meta_by_title)
    return data


def _count_items(data: dict) -> int:
    total = 0
    for section in ("movies", "series"):
        for bucket in (data.get(section) or {}).values():
            total += len(bucket.get("items") or [])
    total += len(data.get("new_movies") or [])
    total += len(data.get("new_series") or [])
    return total


def _sync_html_inline(html_path: str, data: dict) -> bool:
    """Keep the inline window.initialData in ott/index.html in sync with data.json."""
    if not os.path.exists(html_path):
        return False
    with open(html_path, "r", encoding="utf-8") as fh:
        html = fh.read()
    compact = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    new_html, n = re.subn(
        r"(<script>window\.initialData = ).*?(</script>)",
        lambda m: m.group(1) + compact + m.group(2),
        html,
        count=1,
        flags=re.S,
    )
    if n == 0 or new_html == html:
        return False
    tmp = html_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(new_html)
    os.replace(tmp, html_path)
    return True


def main() -> int:
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    default_out = os.path.join(repo_root, "ott", "data.json")

    ap = argparse.ArgumentParser(description="Update ott/data.json with live OTT rankings")
    ap.add_argument("--out", default=default_out, help="output JSON path (default: ott/data.json)")
    args = ap.parse_args()

    try:
        data = fetch_all_live()
    except Exception as exc:  # noqa: BLE001
        print(f"[error] fetch_all_live failed: {exc}", file=sys.stderr)
        return 1

    count = _count_items(data)
    if count == 0:
        print("[error] no items fetched; keeping existing data.json", file=sys.stderr)
        return 1

    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    out_path = os.path.abspath(args.out)
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    html_path = os.path.join(os.path.dirname(out_path), "index.html")

    cov = data["meta"]["metadata"]["coverage"]
    summary = (
        f"date={data.get('date') or '-'} "
        f"movies.total={len(data['movies']['total']['items'])} "
        f"series.total={len(data['series']['total']['items'])} "
        f"new_movies={len(data['new_movies'])} new_series={len(data['new_series'])} "
        f"total_items={count} "
        f"poster={cov['with_poster']}/{cov['total_items']} "
        f"overview={cov['with_overview']}/{cov['total_items']} "
        f"rating={cov['with_rating']}/{cov['total_items']}"
    )

    old = None
    if os.path.exists(out_path):
        with open(out_path, "r", encoding="utf-8") as fh:
            old = fh.read()

    if old == payload:
        synced = _sync_html_inline(html_path, data)
        print(f"[ok] unchanged ({summary})" + (" [html synced]" if synced else ""))
        return 0

    tmp_path = out_path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        fh.write(payload)
    os.replace(tmp_path, out_path)
    synced = _sync_html_inline(html_path, data)
    print(
        f"[ok] wrote {out_path} ({summary}, {len(payload.encode('utf-8'))} bytes)"
        + (" [html synced]" if synced else "")
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
