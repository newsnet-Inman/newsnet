#!/usr/bin/env python3
"""Daily OTT ranking updater for 지금 뜨는 OTT (https://newsnet-inman.github.io/newsnet/ott/).

Standalone (standard library only) version of fetch_all_live() from
mini-apps/ott-movie-now/app.py. It collects Korean OTT daily rankings and
new-release lists from public pages and writes ott/data.json.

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


def _fetch_raon(slug: str, label: str, kind: str):
    # kind: "movie" or "series"
    url = f"https://ott.raondr.com/rankings/{slug}/{kind}"
    text = _get(url)

    date_m = re.search(r"(\d{4}\.\d{2}\.\d{2})\s*기준", text)
    rank_date = date_m.group(1) if date_m else ""
    limit = 20 if slug == "total" else 10

    items = []
    for raw in re.findall(r"<li[^>]*>(.*?)</li>", text, re.S):
        h3 = re.search(r"<h3[^>]*>(.*?)</h3>", raw, re.S)
        if not h3:
            continue
        title = _clean(h3.group(1))
        if not title:
            continue

        rank = len(items) + 1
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

        items.append(
            {
                "rank": rank,
                "title": title,
                "meta": meta,
                "platform": plat_final,
                "kind": "영화" if kind == "movie" else "드라마·TV",
                "delta": delta,
                "is_new": is_new,
                "url": item_url,
            }
        )
        if len(items) >= limit:
            break

    return slug, kind, rank_date, items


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

        cards = [
            _clean(t)
            for t in re.findall(r'<span class="t">([^<]+)</span>', sec)
            if _clean(t)
        ]

        if "극장 박스오피스" in heading:
            dm = re.search(r"(\d{4}-\d{2}-\d{2})", heading)
            bo_date = dm.group(1).replace("-", ".") if dm else ""
            for i, title in enumerate(cards[:10], 1):
                boxoffice.append(
                    {
                        "rank": i,
                        "title": title,
                        "meta": "극장 박스오피스 · CGV/메가박스/롯데시네마",
                        "platform": "극장",
                        "kind": "영화",
                        "delta": "",
                        "is_new": False,
                        "url": f"https://www.cgv.co.kr/search/?query={quote(title)}",
                        "theater_links": _theater_links(title),
                    }
                )
        elif "애플TV+ 영화" in heading:
            for i, title in enumerate(cards[:10], 1):
                apple_movie.append(
                    {
                        "rank": i,
                        "title": title,
                        "meta": "Apple TV+ 영화 TOP",
                        "platform": "애플TV+",
                        "kind": "영화",
                        "delta": "",
                        "is_new": False,
                        "url": f"https://tv.apple.com/kr/search?term={quote(title)}",
                    }
                )
        elif "애플TV+ 드라마" in heading:
            for i, title in enumerate(cards[:10], 1):
                apple_series.append(
                    {
                        "rank": i,
                        "title": title,
                        "meta": "Apple TV+ 드라마·시리즈 TOP",
                        "platform": "애플TV+",
                        "kind": "드라마·TV",
                        "delta": "",
                        "is_new": False,
                        "url": f"https://tv.apple.com/kr/search?term={quote(title)}",
                    }
                )
        elif "새로 올라온 영화" in heading:
            for title in cards[:12]:
                new_movies.append(
                    {
                        "title": title,
                        "platform": "신작 등록",
                        "kind": "영화",
                        "meta": "최신 공개 영화",
                        "url": f"https://search.naver.com/search.naver?query={quote(title + ' 영화 보는곳')}",
                    }
                )
        elif "새로 올라온 시리즈" in heading:
            for title in cards[:12]:
                new_series.append(
                    {
                        "title": title,
                        "platform": "신작 등록",
                        "kind": "드라마·TV",
                        "meta": "최신 공개 시리즈·TV",
                        "url": f"https://search.naver.com/search.naver?query={quote(title + ' OTT 보는곳')}",
                    }
                )

    return bo_date, boxoffice, apple_movie, apple_series, new_movies, new_series


def _fetch_movienote_list(kind: str):
    # kind: "movie" or "series"
    text = _get(f"https://movienote.kr/{kind}/")

    out = []
    label = "영화" if kind == "movie" else "드라마·TV"
    for m in re.finditer(
        r'<a[^>]*class="card[^"]*"[^>]*href="([^"]+)"[^>]*>.*?<span class="t">([^<]+)</span>',
        text,
        re.S,
    ):
        href, title = m.group(1), _clean(m.group(2))
        if not title:
            continue
        out.append(
            {
                "title": title,
                "platform": "OTT·극장 신작" if kind == "movie" else "OTT·TV 신작",
                "kind": label,
                "meta": f"최신 공개 {label}",
                "url": f"https://movienote.kr{href}" if href.startswith("/") else href,
            }
        )
        if len(out) >= 20:
            break
    return out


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


def fetch_all_live():
    def empty_bucket(name, source):
        return {"name": name, "source": source, "date": "", "items": []}

    order = [
        "total",
        "netflix",
        "tving",
        "coupang",
        "disney",
        "wavve",
        "apple",
        "watcha",
        "boxoffice",
    ]
    movies = {
        "total": empty_bucket("통합", "ott.raondr.com"),
        "netflix": empty_bucket("넷플릭스", "ott.raondr.com"),
        "tving": empty_bucket("티빙", "ott.raondr.com"),
        "coupang": empty_bucket("쿠팡플레이", "ott.raondr.com"),
        "disney": empty_bucket("디즈니+", "ott.raondr.com"),
        "wavve": empty_bucket("웨이브", "ott.raondr.com"),
        "apple": empty_bucket("애플TV+", "movienote.kr"),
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
        "apple": empty_bucket("애플TV+", "movienote.kr"),
        "watcha": empty_bucket("왓챠", "키노라이츠 기준"),
    }
    new_movies, new_series = [], []
    primary_date = ""

    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
        raon_futs = []
        for slug, label in RAON_PLATFORMS:
            raon_futs.append(ex.submit(_fetch_raon, slug, label, "movie"))
            raon_futs.append(ex.submit(_fetch_raon, slug, label, "series"))

        mn_home_fut = ex.submit(_fetch_movienote_home)
        mn_new_m_fut = ex.submit(_fetch_movienote_list, "movie")
        mn_new_s_fut = ex.submit(_fetch_movienote_list, "series")
        watcha_fut = ex.submit(_fetch_watcha)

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
                movies["apple"]["date"] = bo_date or primary_date
            if aser:
                series["apple"]["items"] = aser
                series["apple"]["date"] = bo_date or primary_date
            new_movies.extend(hnm)
            new_series.extend(hns)
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] movienote home failed: {exc}", file=sys.stderr)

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

    return {
        "date": primary_date,
        "order": order,
        "series_order": [x for x in order if x != "boxoffice"],
        "movies": movies,
        "series": series,
        "new_movies": merge_new(movies, new_movies, "영화"),
        "new_series": merge_new(series, new_series, "드라마·TV"),
    }


def _count_items(data: dict) -> int:
    total = 0
    for section in ("movies", "series"):
        for bucket in (data.get(section) or {}).values():
            total += len(bucket.get("items") or [])
    total += len(data.get("new_movies") or [])
    total += len(data.get("new_series") or [])
    return total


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

    old = None
    if os.path.exists(out_path):
        with open(out_path, "r", encoding="utf-8") as fh:
            old = fh.read()

    summary = (
        f"date={data.get('date') or '-'} "
        f"movies.total={len(data['movies']['total']['items'])} "
        f"series.total={len(data['series']['total']['items'])} "
        f"new_movies={len(data['new_movies'])} new_series={len(data['new_series'])} "
        f"total_items={count}"
    )

    if old == payload:
        print(f"[ok] unchanged ({summary})")
        return 0

    tmp_path = out_path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        fh.write(payload)
    os.replace(tmp_path, out_path)
    print(f"[ok] wrote {out_path} ({summary}, {len(payload.encode('utf-8'))} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
