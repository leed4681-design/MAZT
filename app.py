"""거실 아지트 — 책·LP·영화 표지/포스터 검색과 이미지 백엔드.

- GET /                          : 페이지(index.html) — 로컬 확인용
- GET /api/load                  : 정적 응답(열릴 때마다 같은 값)
- GET /api/search-books?q=...    : 알라딘 검색에서 제목/저자/출판사/표지 URL
- GET /api/search-songs?q=...    : Apple iTunes Search에서 곡/가수/앨범/재킷
- GET /api/search-movies?q=...   : 알라딘 DVD + IMDb + 다음 검색(방송·영화 카드)에서 제목·연도·포스터
- GET /api/cover-proxy?url=...   : 표지·포스터 이미지 바이너리(허용 호스트만, 썸네일용)
- GET /api/cover-data?url=...    : 표지를 서버에서 직접 받아 360px JPEG dataUrl(JSON)로 반환
                                  iOS WebView에서 canvas 없이도 표지가 100% 저장되게 하는 경로.

표준 라이브러리 + Flask + requests 만 사용한다. (PIL은 있으면 쓰고, 없으면 원본 폴백)
"""

import base64
import hashlib
import html as html_lib
import io
import json
import os
import re
import tempfile
import time
from urllib.parse import quote, unquote, urlparse

import requests
from flask import Flask, Response, abort, jsonify, request, send_file, send_from_directory

app = Flask(__name__)

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR") or os.path.join(HERE, "data")

UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)
DESKTOP_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
TIMEOUT = 6
SEARCH_TTL = 60 * 60 * 24 * 3          # 같은 검색어는 사흘 캐시
COVER_TTL = 60 * 60 * 24 * 60          # 표지 캐시는 두 달
MAX_COVER = 180 * 1024                 # cover-proxy 응답 상한(192KB) 안쪽
MAX_SOURCE = 4 * 1024 * 1024           # cover-data가 받아 볼 원본 상한
FALLBACK_MAX = 100 * 1024              # PIL 없이 원본을 그대로 쓸 때의 상한(base64 팽창 고려)
# 검색 결과 — 시트 안에서 손가락으로 쓸어 내려 볼 수 있게 넉넉히 담는다
MAX_BOOKS = 20
MAX_SONGS = 20
MAX_MOVIES = 20

# IMDb 제안 API 의 작품 종류(q) — 영화·드라마를 모두 받는다
IMDB_OK_KINDS = {
    "feature", "tvmovie", "video", "short",
    "tvseries", "tvminiseries", "tvspecial", "tvshort",
}

ITUNES_SEARCH = "https://itunes.apple.com/search"
IMDB_SUGGEST = "https://v2.sg.media-imdb.com/suggestion/x/"
# Daum 통합검색 — 한국 드라마·OTT 작품은 알라딘 DVD에도 IMDb 한글 검색에도 없어서
# 방송(tv-main)/영화(movie-main) 카드의 공식 포스터와 제목·연도를 여기서 가져온다.
DAUM_SEARCH = "https://search.daum.net/search?w=tot&q="
ALADIN_SEARCH = (
    "https://www.aladin.co.kr/search/wsearchresult.aspx"
    "?SearchTarget={target}&SearchWord="
)

ALLOWED_HOSTS = {
    "image.aladin.co.kr",
    "image.yes24.com",
    "image.kyobobook.co.kr",
    "m.media-amazon.com",
    "upload.wikimedia.org",
    "thumb.wikimedia.org",
    "image.tmdb.org",
    "search1.kakaocdn.net",
    # 옷장 제품 검색 — 무신사 · 29CM · 다음 쇼핑 썸네일
    "image.msscdn.net",
    "img.29cm.co.kr",
    "search1.daumcdn.net",
}

TAG_RE = re.compile(r"<[^>]+>")
BRACKET_HEAD = re.compile(r"^\[[^\]]{0,24}\]\s*")


# ---------------------------------------------------------------- storage
def _dir(name):
    path = os.path.join(DATA_DIR, name)
    try:
        os.makedirs(path, exist_ok=True)
    except OSError:
        return None
    return path


def _read(kind, key):
    base = _dir(kind)
    if not base:
        return None
    try:
        with open(os.path.join(base, key), "rb") as fh:
            return fh.read()
    except OSError:
        return None


def _write(kind, key, blob):
    base = _dir(kind)
    if not base:
        return
    path = os.path.join(base, key)
    tmp = path + ".tmp"
    try:
        with open(tmp, "wb") as fh:
            fh.write(blob)
        os.replace(tmp, path)
    except OSError:
        pass


def _key(*parts):
    return hashlib.sha1("\u0001".join(parts).encode("utf-8")).hexdigest()


def _cache_read(kind, key, ttl):
    blob = _read(kind, key + ".json")
    if not blob:
        return None
    try:
        payload = json.loads(blob.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if ttl is not None and time.time() - float(payload.get("at", 0)) >= ttl:
        return None
    return payload


def _cache_write(kind, key, field, rows):
    try:
        _write(kind, key + ".json",
               json.dumps({"at": time.time(), field: rows}, ensure_ascii=False).encode("utf-8"))
    except (TypeError, ValueError):
        pass


# ---------------------------------------------------------------- helpers
def _clean(text):
    return html_lib.unescape(TAG_RE.sub("", text or "")).strip()


def _host_allowed(host):
    if not host:
        return False
    if host in ALLOWED_HOSTS:
        return True
    # Apple 이 미리듣기/재킷을 내려주는 CDN (is1-ssl.mzstatic.com 등)
    if host == "mzstatic.com" or host.endswith(".mzstatic.com"):
        return True
    # Daum/카카오 검색 썸네일 CDN (search1.kakaocdn.net)
    if host == "kakaocdn.net" or host.endswith(".kakaocdn.net"):
        return True
    # 무신사 상품 이미지 · 다음 썸네일 CDN
    if host.endswith(".msscdn.net"):
        return True
    if host.endswith(".daumcdn.net"):
        return True
    # 옷장 제품 검색 — SSF샵 · 29CM · W컨셉 · 네이버 쇼핑 썸네일
    for suf in ("ssfshop.com", "29cm.co.kr", "wconcept.co.kr", "pstatic.net"):
        if host == suf or host.endswith("." + suf):
            return True
    return False


def _fetch_image(url, max_bytes=MAX_SOURCE, referer="https://www.aladin.co.kr/", _try=0):
    try:
        resp = requests.get(
            url,
            headers={
                "User-Agent": UA,
                "Referer": referer,
                "Accept": "image/avif,image/webp,image/jpeg,image/png,image/*,*/*;q=0.8",
            },
            timeout=TIMEOUT,
            stream=True,
        )
    except requests.RequestException:
        return None
    try:
        if resp.status_code != 200:
            # CDN 이 동시 요청을 잠깐 막을 때(429·5xx)는 한 번 더 시도한다
            if _try < 1 and resp.status_code in (403, 429, 500, 502, 503, 504):
                resp.close()
                time.sleep(0.3)
                return _fetch_image(url, max_bytes, referer, _try + 1)
            return None
        ctype = (resp.headers.get("content-type") or "").lower()
        if "image" not in ctype:
            return None
        buf = bytearray()
        for chunk in resp.iter_content(32 * 1024):
            if not chunk:
                continue
            buf.extend(chunk)
            if len(buf) > max_bytes:
                return None
        if len(buf) < 400:
            return None
        return bytes(buf)
    except requests.RequestException:
        return None
    finally:
        resp.close()


def _encode_cover(blob):
    """표지 바이트 → dataUrl. PIL이 있으면 360px JPEG q80, 없으면 작은 원본만 통과."""
    try:
        from PIL import Image
    except Exception:
        Image = None
    if Image is not None:
        try:
            img = Image.open(io.BytesIO(blob))
            img = img.convert("RGB")
            w, h = img.size
            if not w or not h:
                raise ValueError("empty")
            scale = min(1.0, 360.0 / float(w), 540.0 / float(h))
            if scale < 1.0:
                img = img.resize((max(1, int(round(w * scale))), max(1, int(round(h * scale)))),
                                 Image.LANCZOS)
            out = io.BytesIO()
            img.save(out, format="JPEG", quality=80, optimize=True)
            return "data:image/jpeg;base64," + base64.b64encode(out.getvalue()).decode("ascii")
        except Exception:
            pass
    if len(blob) <= FALLBACK_MAX:
        mime = "image/png" if blob[:8] == b"\x89PNG\r\n\x1a\n" else "image/jpeg"
        return "data:%s;base64,%s" % (mime, base64.b64encode(blob).decode("ascii"))
    return None


# ---------------------------------------------------------------- books
def _parse_aladin(html):
    books = []
    seen = set()
    for block in html.split('class="browse_list_box')[1:]:
        m_title = re.search(r'<span class="b_book_t"[^>]*>(.*?)</span>', block, re.S)
        if not m_title:
            continue
        title = _clean(m_title.group(1))
        if not title:
            continue
        m_cover = re.search(r'<img\s+src=["\']([^"\']+)["\'][^>]*(?:class=["\']?front_cover|class=["\']i_cover)', block)
        cover = html_lib.unescape(m_cover.group(1)) if m_cover else ""
        names = [_clean(x) for x in re.findall(
            r'<a class="nm_book_title_a"[^>]*>(.*?)</a>', block, re.S)]
        author = names[0] if names else ""
        publisher = names[1] if len(names) > 1 else ""
        m_item = re.search(r'itemId="(\d+)"', block)
        link = ("https://www.aladin.co.kr/shop/wproduct.aspx?ItemId=" + m_item.group(1)) if m_item else ""

        if (title, author) in seen:
            continue
        seen.add((title, author))

        books.append({
            "title": title,
            "author": author,
            "publisher": publisher,
            "coverUrl": cover,
            "link": link,
        })
        if len(books) >= MAX_BOOKS:
            break
    return books


@app.get("/api/search-books")
def search_books():
    q = (request.args.get("q") or "").strip()[:60]
    if not q:
        return jsonify(books=[], error="empty query"), 400

    key = _key("search", "book2", q.lower())
    payload = _cache_read("search", key, SEARCH_TTL)
    if payload:
        return jsonify(books=payload.get("books", []), query=q, cached=True)

    try:
        resp = requests.get(
            ALADIN_SEARCH.format(target="Book") + quote(q),
            headers={
                "User-Agent": UA,
                "Accept-Language": "ko-KR,ko;q=0.9",
                "Accept": "text/html,application/xhtml+xml",
            },
            timeout=TIMEOUT,
        )
        resp.encoding = "utf-8"
        books = _parse_aladin(resp.text) if resp.status_code == 200 else []
    except requests.RequestException:
        stale = _cache_read("search", key, None)
        if stale:
            return jsonify(books=stale.get("books", []), query=q, cached=True, stale=True)
        return jsonify(books=[], error="lookup failed"), 502

    if books:
        _cache_write("search", key, "books", books)
    return jsonify(books=books, query=q)


# ---------------------------------------------------------------- songs
@app.get("/api/search-songs")
def search_songs():
    q = (request.args.get("q") or "").strip()[:80]
    if not q:
        return jsonify(songs=[], error="empty query"), 400

    key = _key("search", "song2", q.lower())
    payload = _cache_read("search", key, SEARCH_TTL)
    if payload:
        return jsonify(songs=payload.get("songs", []), query=q, cached=True)

    try:
        resp = requests.get(
            ITUNES_SEARCH,
            params={"term": q, "entity": "song", "country": "us", "limit": 30},
            headers={"User-Agent": UA, "Accept": "application/json"},
            timeout=TIMEOUT,
        )
        if resp.status_code != 200:
            raise ValueError("bad status %s" % resp.status_code)
        data = resp.json()
    except (requests.RequestException, ValueError):
        stale = _cache_read("search", key, None)
        if stale:
            return jsonify(songs=stale.get("songs", []), query=q, cached=True, stale=True)
        return jsonify(songs=[], error="lookup failed"), 502

    songs = []
    for item in data.get("results", []):
        # 미리듣기가 있는 곡만: 없으면 재생 버튼이 빈 채로 남는다
        if not item.get("previewUrl"):
            continue
        art = item.get("artworkUrl100") or ""
        art = art.replace("100x100bb", "600x600bb").replace("100x100.jpg", "600x600bb.jpg")
        songs.append({
            "title": item.get("trackName") or "",
            "artist": item.get("artistName") or "",
            "album": item.get("collectionName") or "",
            "coverUrl": art,
            "trackId": item.get("trackId"),
            "trackViewUrl": item.get("trackViewUrl") or "",
        })
        if len(songs) >= MAX_SONGS:
            break

    if songs:
        _cache_write("search", key, "songs", songs)
    return jsonify(songs=songs, query=q)


# ---------------------------------------------------------------- movies
EDITION_WORDS = re.compile(
    r"(ver\.?|스틸북|한정판|디지팩|풀슬립|슬립|리마스터|블루레이|dvd|disc|디스크|o링|패키지|특별판|초회|렌티큘러|아웃박스|풀패키지|일반판|SE|박스세트)",
    re.I)


def _tidy_movie_title(title):
    """'[4K 블루레이] 헤어질 결심 : 스틸북 풀슬립 A Ver (3disc: ...)' → '헤어질 결심'"""
    t = BRACKET_HEAD.sub("", title or "").strip()
    t = re.sub(r"\s*\(\s*\d+\s*disc[^)]*\)\s*$", "", t, flags=re.I).strip()
    t = re.sub(r"\s*\[[^\]]*\]\s*$", "", t).strip()
    m = re.search(r"\s*:\s*(.+)$", t)
    if m and EDITION_WORDS.search(m.group(1)):
        t = t[:m.start()].strip()
    return t


def _parse_aladin_movies(html):
    movies = []
    seen = set()
    for block in html.split('class="browse_list_box')[1:]:
        m_title = re.search(r'<span class="b_book_t"[^>]*>(.*?)</span>', block, re.S)
        if not m_title:
            continue
        raw = _clean(m_title.group(1))
        title = _tidy_movie_title(raw)
        if not title:
            continue
        m_cover = re.search(r"<img\s+src=['\"]([^'\"]+)['\"][^>]*class=['\"]?(?:i_cover|front_cover)", block)
        cover = html_lib.unescape(m_cover.group(1)) if m_cover else ""
        if cover:
            cover = re.sub(r"/cover(200|150|310)/", "/cover500/", cover)
        names = [_clean(x) for x in re.findall(
            r'<a class="nm_book_title_a"[^>]*>(.*?)</a>', block, re.S)]
        # '박찬욱 (감독)' 처럼 감독 표시가 붙은 이름만 감독으로 쓴다
        m_dir = re.search(
            r'<a class="nm_book_title_a"[^>]*>([^<]{1,40})</a>\s*\(\s*감독\s*\)', block)
        if m_dir:
            director = _clean(m_dir.group(1))
        else:
            director = ""
        m_item = re.search(r'itemId="(\d+)"', block)
        link = ("https://www.aladin.co.kr/shop/wproduct.aspx?ItemId=" + m_item.group(1)) if m_item else ""
        year = ""
        m_year = re.search(r"(\d{4})년\s*\d{1,2}월", _clean(block))
        released = m_year.group(1) if m_year else ""  # 디스크 출시연도(작품 연도 아님) — 표시하지 않고 보관만

        # 수입판 상세 문구가 제목에 붙은 목록은 걸러낸다 (한글무자막·지역코드 등)
        if re.search(r"한글무자막|지역코드|자막없음", title):
            continue
        dkey = title.replace(" ", "").lower()
        if dkey in seen:
            continue
        seen.add(dkey)

        movies.append({
            "title": title,
            "year": year,
            "released": released,
            "director": director,
            "coverUrl": cover,
            "link": link,
            "source": "aladin",
            "label": "블루레이·DVD",
        })
        if len(movies) >= MAX_MOVIES:
            break
    return movies


def _search_imdb(q):
    try:
        resp = requests.get(
            IMDB_SUGGEST + quote(q) + ".json",
            headers={"User-Agent": UA, "Accept": "application/json"},
            timeout=TIMEOUT,
        )
        if resp.status_code != 200:
            return []
        data = resp.json()
    except (requests.RequestException, ValueError):
        return []

    rows = []
    for item in data.get("d", []):
        # 영화뿐 아니라 드라마(TV series / mini-series / special)도 받는다.
        # 예전에는 feature·TV movie·video 만 통과시켜 ‘무브 투 헤븐’ 같은 작품이 모두 버려졌다.
        kind = re.sub(r"[^a-z]", "", (item.get("q") or "").lower())
        if kind not in IMDB_OK_KINDS:
            continue
        img = (item.get("i") or {}).get("imageUrl") or ""
        if img:
            # 원본 포스터는 수백 KB → 400px 변형으로 받는다
            img = img.replace("._V1_.jpg", "._V1_SX400_.jpg").replace("._V1_.png", "._V1_SX400_.png")
        is_tv = kind.startswith("tv") and kind != "tvmovie"
        rows.append({
            "title": item.get("l") or "",
            "year": str(item.get("y") or ""),
            "director": "",
            "coverUrl": img,
            "link": ("https://www.imdb.com/title/" + item["id"] + "/") if item.get("id") else "",
            "source": "imdb",
            "label": "드라마" if is_tv else "영화",
        })
        if len(rows) >= MAX_MOVIES:
            break
    return rows


DAUM_TITLE_RE = re.compile(
    r'<strong class="tit-g clamp-g">\s*<a\s+href="([^"]*coll=(tv-main|movie-main)[^"]*)"[^>]*>\s*(.*?)\s*</a>',
    re.S)
DAUM_SRC_RE = re.compile(r'data-original-src="([^"]+)"')
DAUM_SPLIT_RE = re.compile(r'<span class="txt[-_]split">([^<]*)</span>')
DAUM_DIR_RE = re.compile(
    r"<dt>\s*(?:연출|감독)\s*</dt>\s*<dd>\s*<a[^>]*>\s*([^<]{1,40}?)\s*</a>", re.S)


def _daum_poster(block):
    """방송/영화 카드의 공식 포스터 — 작은 썸네일 주소를 400x560 으로 키워 쓴다."""
    for m in DAUM_SRC_RE.finditer(block):
        url = html_lib.unescape(m.group(1))
        if "kakaocdn.net/thumb/" not in url:
            continue
        plain = unquote(url)
        if "contentshub" not in plain and "/movie/" not in plain:
            continue
        if "ottContents" in plain:      # 넷플릭스·티빙 같은 OTT 로고 아이콘
            continue
        return re.sub(r"/thumb/C\d+x\d+\.q\d+/", "/thumb/C400x560.q85/", url)
    return ""


def _search_daum_media(q):
    """다음 통합검색의 방송(tv-main)·영화(movie-main) 카드에서 제목·연도·포스터를 가져온다.
    한국 드라마·OTT 작품은 알라딘 DVD에도 IMDb 한글 검색에도 없어서 이 길이 필요하다."""
    try:
        resp = requests.get(
            DAUM_SEARCH + quote(q),
            headers={
                "User-Agent": DESKTOP_UA,
                "Accept-Language": "ko-KR,ko;q=0.9",
                "Accept": "text/html,application/xhtml+xml",
            },
            timeout=TIMEOUT,
        )
        if resp.status_code != 200:
            return []
        resp.encoding = "utf-8"
        html = resp.text
    except requests.RequestException:
        return []

    rows = []
    for block in re.split(r'<div class="c-tit-exact">', html)[1:]:
        block = block[:16000]           # 카드 하나(정보 패널·포스터 포함) 범위
        m = DAUM_TITLE_RE.search(block)
        if not m:
            continue
        title = _clean(m.group(3))
        if not title:
            continue
        is_tv = m.group(2) == "tv-main"
        parts = [_clean(x) for x in DAUM_SPLIT_RE.findall(block)]
        year = ""
        for p in parts:                  # 방송 기간 ‘14.10.17. ~ 12.20.’
            ym = re.match(r"(\d{2})\.\d{2}\.\d{2}\.", p)
            if ym:
                year = "20" + ym.group(1)
                break
        if not year:
            for p in parts:              # 영화 카드 ‘PARASITE, 2019’
                ym = re.search(r"(?:19|20)\d{2}", p)
                if ym:
                    year = ym.group(0)
                    break
        if not year:
            ym = re.search(r"<dt>\s*개봉\s*</dt>\s*<dd>\s*<span>\s*((?:19|20)\d{2})", block)
            if ym:
                year = ym.group(1)
        director = ""
        dm = DAUM_DIR_RE.search(block)
        if dm:
            director = _clean(dm.group(1))
        rows.append({
            "title": title,
            "year": year,
            "director": director,
            "coverUrl": _daum_poster(block),
            "link": "https://search.daum.net/search?w=tot&q=" + quote(title),
            "source": "daum",
            "label": "드라마" if is_tv else "영화",
        })
        if len(rows) >= MAX_MOVIES:
            break
    return rows


@app.get("/api/search-movies")
def search_movies():
    q = (request.args.get("q") or "").strip()[:60]
    if not q:
        return jsonify(movies=[], error="empty query"), 400

    key = _key("search", "movie5", q.lower())
    payload = _cache_read("search", key, SEARCH_TTL)
    if payload:
        return jsonify(movies=payload.get("movies", []), query=q, cached=True)

    aladin = []
    try:
        resp = requests.get(
            ALADIN_SEARCH.format(target="DVD") + quote(q),
            headers={
                "User-Agent": UA,
                "Accept-Language": "ko-KR,ko;q=0.9",
                "Accept": "text/html,application/xhtml+xml",
            },
            timeout=TIMEOUT,
        )
        resp.encoding = "utf-8"
        if resp.status_code == 200:
            aladin = _parse_aladin_movies(resp.text)
    except requests.RequestException:
        aladin = []

    imdb = _search_imdb(q)
    daum = _search_daum_media(q)

    # 한글 질의는 다음(방송·영화 카드) → 알라딘 DVD 순으로 쓰고, 둘 다 비었을 때만 IMDb(영문 제목)로 보충한다.
    # (알라딘만 ‘나의 아저씨’ 같은 동명 DVD를 먼저 물고 와서 드라마 카드를 가리는 경우가 있었다)
    hangul = bool(re.search(r"[가-힣]", q))
    if hangul:
        merged = daum + aladin + ([] if (aladin or daum) else imdb)
    else:
        merged = imdb + daum + aladin

    rows = []
    seen = set()
    qkey = re.sub(r"[^0-9a-z가-힣]", "", q.lower())
    for row in merged:
        title = (row.get("title") or "").strip()
        if not title:
            continue
        dkey = re.sub(r"[^0-9a-z가-힣]", "", title.lower())
        if not dkey or dkey in seen:
            continue
        seen.add(dkey)
        rows.append(row)

    # 검색어와 제목이 똑같은 작품을 맨 앞으로, 그다음 검색어를 포함한 작품.
    # 같은 단계에서는 다음 검색(방송·영화 카드) → 알라딘 DVD → IMDb 순으로 둔다.
    def _rank(row):
        t = re.sub(r"[^0-9a-z가-힣]", "", (row.get("title") or "").lower())
        if qkey and t == qkey:
            tier = 0
        elif qkey and qkey in t:
            tier = 1
        else:
            tier = 2
        src = row.get("source")
        src_rank = 0 if src == "daum" else (2 if src == "aladin" else 1)
        tv_rank = 0 if row.get("label") == "드라마" else 1
        # 제목에 검색어가 들어 있는 방송(드라마) 카드는 한 단계 위로 — ‘카지노’를 찾을 때
        # 1996년 영화보다 드라마 ‘카지노 시즌2’를 먼저 보여 주기 위해서
        if tv_rank == 0 and tier > 0:
            tier -= 1
        return (tier, src_rank, tv_rank)

    rows.sort(key=_rank)
    total = rows[:MAX_MOVIES]
    # 드라마 카드가 목록 밖으로 밀렸으면 마지막 한 칸을 그 카드로 바꿔 드라마가 늘 보이게 한다
    tv_rows = [r for r in rows if r.get("label") == "드라마"]
    if tv_rows and not any(r.get("label") == "드라마" for r in total):
        if total:
            total[-1] = tv_rows[0]
        else:
            total = tv_rows[:1]
    for r in total:
        r.pop("_tv", None)
    rows = total

    if not rows:
        stale = _cache_read("search", key, None)
        if stale:
            return jsonify(movies=stale.get("movies", []), query=q, cached=True, stale=True)
        return jsonify(movies=[], query=q, error="not found")

    _cache_write("search", key, "movies", rows)
    return jsonify(movies=rows, query=q)


# ---------------------------------------------------------------- covers
def _cover_variants(url):
    out = []
    big = re.sub(r"/cover(200|150|310)/", "/cover500/", url)
    if big != url:
        out.append(big)
    out.append(url)
    return out


def _download_cover(url, max_bytes=MAX_COVER):
    for candidate in _cover_variants(url):
        blob = _fetch_image(candidate, max_bytes)
        if blob:
            return blob
    return None


# 옷장 검색 썸네일 호스트 — 무신사 _500.jpg 처럼 200~300KB 짜리 표지도 있어 따로 넉넉히 받는다
CLOTHES_COVER_HOSTS = ("msscdn.net", "daumcdn.net", "ssfshop.com", "29cm.co.kr", "wconcept.co.kr", "pstatic.net")
CLOTHES_COVER_MAX = 800 * 1024


@app.get("/api/cover-proxy")
def cover_proxy():
    url = (request.args.get("url") or "").strip()
    if not url:
        return jsonify(error="no url"), 400
    parsed = urlparse(url)
    if parsed.scheme not in ("https", "http") or not _host_allowed(parsed.hostname):
        return jsonify(error="host not allowed"), 400

    key = _key("cover", url) + ".img"
    blob = _read("covers", key)
    if not blob:
        host = (parsed.hostname or "").lower()
        cap = CLOTHES_COVER_MAX if any(host == h or host.endswith("." + h) for h in CLOTHES_COVER_HOSTS) else MAX_COVER
        blob = _download_cover(url, cap)
        if not blob:
            return jsonify(error="image unavailable"), 502
        _write("covers", key, blob)

    return Response(
        blob,
        mimetype="image/jpeg",
        headers={
            "Cache-Control": "public, max-age=2592000",
            "Content-Length": str(len(blob)),
        },
    )


@app.get("/api/cover-data")
def cover_data():
    """표지를 서버가 직접 받아 360px JPEG dataUrl로 돌려준다.

    iOS WebView에서 <img>→<canvas> 변환이 실패해 표지가 저장되지 않던 문제의 대체 경로.
    """
    url = (request.args.get("url") or "").strip()
    if not url:
        return jsonify(ok=False, error="no url"), 400
    parsed = urlparse(url)
    if parsed.scheme not in ("https", "http") or not _host_allowed(parsed.hostname):
        return jsonify(ok=False, error="host not allowed"), 400

    key = _key("cover_data", url)
    payload = _cache_read("coverdata", key, COVER_TTL)
    if payload and payload.get("dataUrl"):
        return jsonify(ok=True, dataUrl=payload["dataUrl"], cached=True)

    referer = "https://www.aladin.co.kr/"
    if "media-amazon" in (parsed.hostname or ""):
        referer = "https://www.imdb.com/"

    blob = None
    for candidate in _cover_variants(url):
        blob = _fetch_image(candidate, MAX_SOURCE, referer=referer)
        if blob:
            break
    if not blob:
        return jsonify(ok=False, error="image unavailable"), 502

    data_url = _encode_cover(blob)
    if not data_url:
        return jsonify(ok=False, error="image too large"), 502

    _cache_write("coverdata", key, "dataUrl", data_url)
    return jsonify(ok=True, dataUrl=data_url, bytes=len(blob), resized=len(data_url))


# ---------------------------------------------------------------- photos
# 사진첩: 사진 원본은 data/photos/ 에 JPEG로 두고, 페이지는 api/photo/<id>.jpg 로 읽는다.
# 요청 본문 상한(192KB) 안에서 끝나도록 페이지가 96KB씩 나눠 보낸다.
PHOTO_MAX = 14 * 1024 * 1024
CHUNK_MAX = 168 * 1024


def _photo_id(pid):
    pid = re.sub(r"[^0-9A-Za-z_-]", "", pid or "")
    return pid if 6 <= len(pid) <= 48 else ""


def _photo_dirs():
    return _dir("photos"), _dir("photos_tmp")


@app.post("/api/photo-chunk")
def photo_chunk():
    pid = _photo_id(request.args.get("id"))
    if not pid:
        return jsonify(ok=False, error="bad id"), 400
    try:
        i = int(request.args.get("i", 0))
        n = int(request.args.get("n", 1))
    except (TypeError, ValueError):
        return jsonify(ok=False, error="bad range"), 400
    if i < 0 or n < 1 or i >= n:
        return jsonify(ok=False, error="bad range"), 400

    blob = request.get_data(cache=False)
    if not blob or len(blob) > CHUNK_MAX:
        return jsonify(ok=False, error="bad chunk"), 400
    if i == 0 and not blob.startswith(b"\xff\xd8"):
        return jsonify(ok=False, error="not jpeg"), 400

    final_dir, tmp_dir = _photo_dirs()
    if not final_dir or not tmp_dir:
        return jsonify(ok=False, error="no storage"), 500

    tmp = os.path.join(tmp_dir, pid + ".part")
    if i == 0:
        try:
            os.remove(tmp)
        except OSError:
            pass
    try:
        with open(tmp, "ab") as fh:
            fh.write(blob)
        size = os.path.getsize(tmp)
    except OSError:
        return jsonify(ok=False, error="write failed"), 500

    if size > PHOTO_MAX:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return jsonify(ok=False, error="too large"), 413

    if i == n - 1:
        # 마지막 조각까지 다 왔는지 JPEG 끝표시로 확인한다 — 반쯔 올라간 사진이
        # "깨진 사진"으로 저장되는 것을 막는다.
        try:
            with open(tmp, "rb") as fh:
                fh.seek(-2, os.SEEK_END)
                tail = fh.read(2)
        except OSError:
            tail = b""
        if tail != b"\xff\xd9":
            try:
                os.remove(tmp)
            except OSError:
                pass
            return jsonify(ok=False, error="incomplete"), 422
        os.replace(tmp, os.path.join(final_dir, pid + ".jpg"))
        return jsonify(ok=True, done=True, size=size, url="api/photo/%s.jpg" % pid)
    return jsonify(ok=True, part=i)


@app.get("/api/photo/<pid>.jpg")
def photo_file(pid):
    pid = _photo_id(pid)
    if not pid:
        abort(404)
    final_dir, _ = _photo_dirs()
    if not final_dir:
        abort(404)
    path = os.path.join(final_dir, pid + ".jpg")
    if not os.path.exists(path):
        abort(404)

    # 썸네일(?w=480) — PIL이 있으면 줄여서 캐시하고, 없으면 원본을 그대로 준다
    w = (request.args.get("w") or "").strip()
    if w.isdigit() and 64 <= int(w) <= 1280:
        thumb_dir = _dir("photo_thumbs")
        thumb = os.path.join(thumb_dir, "%s-%s.jpg" % (pid, w)) if thumb_dir else None
        if thumb and not os.path.exists(thumb):
            # 반쯤 쓴 썸네일이 그대로 서빙되지 않도록 임시 파일에 쓰고 한 번에 바꾼다
            part = None
            try:
                from PIL import Image
                img = Image.open(path).convert("RGB")
                img.thumbnail((int(w) * 2, int(w) * 2), Image.LANCZOS)
                fd, part = tempfile.mkstemp(dir=thumb_dir, prefix=pid + "-", suffix=".tmp")
                os.close(fd)
                img.save(part, "JPEG", quality=82, optimize=True)
                os.replace(part, thumb)
            except Exception:
                thumb = None
                if part:
                    try:
                        os.remove(part)
                    except Exception:
                        pass
        if thumb and os.path.exists(thumb):
            path = thumb

    resp = send_file(path, mimetype="image/jpeg", conditional=True)
    # 한 번 깨져 받은 사진이 1년짜리 캐시로 굳는 바람에 "계속 깨져 보이는" 일이 있었다.
    # 조건부 요청(304)은 그대로 쓰고, 캐시는 매번 다시 확인하게 둔다.
    resp.headers["Cache-Control"] = "private, no-cache"
    return resp


@app.delete("/api/photo/<pid>")
def photo_delete(pid):
    pid = _photo_id(pid)
    if not pid:
        return jsonify(ok=False, error="bad id"), 400
    final_dir, tmp_dir = _photo_dirs()
    removed = False
    for base, name in ((final_dir, pid + ".jpg"), (tmp_dir, pid + ".part")):
        if not base:
            continue
        try:
            os.remove(os.path.join(base, name))
            removed = True
        except OSError:
            pass
    return jsonify(ok=True, removed=removed)


@app.get("/api/load")
def load():
    return jsonify(ready=True)


# ---------------------------------------------------------------- clothes
# 옷장 제품 검색 — 국내(무신사 · 다음 쇼핑)와 글로벌 웹(Bing)을 함께 뒤져
# 제품명 · 브랜드 · 가격 · 썸네일을 돌려준다. 썸네일은 cover-proxy 로 한 번 받아 두고
# 있는 옷에 담을 때는 cover-data 로 dataURL 로 바꿔 iOS 에서도 깨지지 않게 한다.
MUSINSA_SEARCH = "https://www.musinsa.com/search/goods?keyword="
MUSINSA_API = "https://api.musinsa.com/api2/dp/v2/plp/goods"
CM29_SEARCH = "https://search-api.29cm.co.kr/api/v4/products"
CM29_IMAGE_BASE = "https://img.29cm.co.kr"
CM29_PRODUCT_BASE = "https://www.29cm.co.kr/products/"
DAUM_TOT = "https://search.daum.net/search?w=tot&q="
BING_SEARCH = "https://www.bing.com/search?q="
CLOTHES_MAX = 24
CLOTHES_RESULT_MAX = 36   # 화면에 보여 주는 상위 결과 — 넉넉히 담고 시트 안에서 스크롤

# 브랜드 이름 매칭 — 한글·영문 표기가 달라도 같은 브랜드로 본다 (브랜드 칸에 적은 말로 결과를 추린다)
BRAND_ALIASES = {
    "룰루레몬": ("lululemon", "lulu"),
    "아크네": ("acne", "acnestudios"),
    "아크네 스튜디오": ("acne", "acnestudios"),
    "나이키": ("nike",),
    "아디다스": ("adidas",),
    "뉴발란스": ("newbalance",),
    "자라": ("zara",),
    "유니클로": ("uniqlo",),
    "코스": ("cos",),
    "무신사": ("musinsa", "musinsastandard"),
    "랄프로렌": ("ralphlauren", "polo"),
    "폴로": ("polo", "ralphlauren"),
    "파타고니아": ("patagonia",),
    "노스페이스": ("northface", "thenorthface"),
    "디스커버리": ("discovery",),
    "컬럼비아": ("columbia",),
    "아크테릭스": ("arcteryx",),
    "스톤아일랜드": ("stoneisland",),
    "스투시": ("stussy",),
    "슈프림": ("supreme",),
    "커먼프로젝트": ("commonprojects",),
    "메종키츠네": ("maisonkitsune", "kitsune"),
    "디올": ("dior",),
    "구찌": ("gucci",),
    "프라다": ("prada",),
    "몽클레어": ("moncler",),
    "버버리": ("burberry",),
    "캐나다구스": ("canadagoose",),
    "살로몬": ("salomon",),
    "호카": ("hoka",),
    "반스": ("vans",),
    "컨버스": ("converse",),
    "닥터마틴": ("drmartens", "docmartens"),
    "챔피온": ("champion",),
    "아미": ("ami", "amiparis"),
    "코치": ("coach",),
    "마르지엘라": ("margiela", "maisonmargiela"),
    "메종마르지엘라": ("margiela", "maisonmargiela"),
    "입생로랑": ("ysl", "saintlaurent"),
    "생로랑": ("saintlaurent", "ysl"),
    "발렌시아가": ("balenciaga",),
    "보테가": ("bottega",),
    "셀린느": ("celine",),
    "루이비통": ("louisvuitton",),
    "에르메스": ("hermes",),
    "로에베": ("loewe",),
    "르메르": ("lemaire",),
    "아워레가시": ("ourlegacy",),
    "스튜디오니콜슨": ("studionicholson",),
    "유니폼브릿지": ("uniformbridge",),
    "에잇세컨즈": ("8seconds",),
    "스파오": ("spao",),
    "탑텐": ("topten",),
    "빈폴": ("beanpole",),
    "헤지스": ("hazzys",),
    "카하트": ("carhartt",),
    "디키즈": ("dickies",),
    "노티카": ("nautica",),
    "타미힐피거": ("tommyhilfiger", "tommy"),
    "캘빈클라인": ("calvinklein", "ck"),
    "리바이스": ("levis",),
}


def _brand_keys(brand):
    """브랜드 칸에 적은 말(+한영 별칭)을 정규화한 비교용 키 목록"""
    raw = (brand or "").strip()
    k = _cloth_key(raw)
    keys = [k] if k else []
    for name, aliases in BRAND_ALIASES.items():
        nk = _cloth_key(name)
        if nk and k and (nk in k or k in nk):
            for a in aliases:
                ak = _cloth_key(a)
                if ak and ak not in keys:
                    keys.append(ak)
    return keys


def _brand_match(row, keys):
    if not keys:
        return False
    b = _cloth_key(row.get("brand"))
    t = _cloth_key(row.get("title"))
    for k in keys:
        if not k:
            continue
        if b and (k in b or b in k):
            return True
        if k in t:
            return True
    return False


# 성별 표기 — 제목·브랜드에 여성/남성 전용 표시가 있으면 골라낸다 (남녀공용·유니섹스는 유지)
CLOTHES_FEMALE_KOR_RE = re.compile(r"여성|우먼|우먼스|레이디|레이디스|\(여\)|\[여\]")
CLOTHES_MALE_KOR_RE = re.compile(r"남성|맨즈|\(남\)|\[남\]")
CLOTHES_FEMALE_LAT_RE = re.compile(r"(?<![A-Za-z])(?:WMNS|WOMEN(?:'S|S)?|WOMAN(?:'S|S)?|LADIES)(?![A-Za-z])|(?<![A-Za-z])W(?=\s|[-/])|\((?:W|F)\)")
CLOTHES_MALE_LAT_RE = re.compile(r"(?<![A-Za-z])MEN(?:'S|S)?(?![A-Za-z])|(?<![A-Za-z])M(?=\s|[-/])|\(M\)")

# 검색어 안에 브랜드가 들어 있으면 그 브랜드를 뽑아 낸다 (예: ‘아크네 니트’ → 아크네)
# 흔한 브랜드 이름 목록은 제목 앞머리 브랜드 추출에도 쓴다 (긴 이름부터 맞춘다)
TITLE_BRAND_NAMES = tuple(sorted(set(list(BRAND_ALIASES) + [
    "무신사스탠다드", "폴햄", "휠라", "리복", "아식스", "미즈노", "데상트", "르꼬끄",
    "블랙야크", "케이투", "코오롱스포츠", "아이더", "밀레", "내셔널지오그래픽",
    "마인드브릿지", "지오지아", "앤드지", "올젠", "크리스챤폴햄", "쉐시",
    "커버낫", "아크메드라비", "마르디메크르디", "아더에러", "꼼데가르송",
    "미우미우", "보테가베네타", "버켄스탁", "크록스", "클락스", "머렐", "온러닝",
    "스파오", "탑텐", "에잇세컨즈", "유니클로", "자라", "코스", "게스", "리바이스",
    "폴로 랄프 로렌", "랄프 로렌", "아크네스튜디오",
]), key=len, reverse=True))
BRAND_STOP_TOKENS = ("남성", "여성", "공용", "유니섹스", "맨즈", "우먼", "우먼스", "레이디", "레이디스")
SEASON_TOKEN_RE = re.compile(r"^(?:(?:FW|SS|SP|AW|SF)?\d{2}(?:FW|SS|S/S|F/W)?|(?:FW|SS|SP|AW)\d{4})$", re.I)
CLOTH_HEAD_STOP_WORDS = (
    "니트", "스웨터", "가디건", "재킷", "자켓", "코트", "패딩", "다운", "점퍼", "후드", "후디",
    "맨투맨", "셔츠", "티셔츠", "티셔", "팬츠", "바지", "청바지", "데님", "스커트", "원피스",
    "슬랙스", "조거", "베스트", "블루종", "무스탕", "스트랩", "케이블", "라운드", "크루넥",
    "브이넥", "하이넥", "터틀넥", "리브", "프린트", "기모", "오버핏", "릴렉스", "셋업", "세트",
    "양말", "모자", "가방", "바람막이", "트레이닝", "레깅스", "상의", "하의", "아우터", "신발",
)


def _query_brand_keys(q):
    """검색어 안에 브랜드가 분명히 들어 있으면 그 브랜드의 비교 키를 돌려준다."""
    ql = (q or "").lower()
    qk = _cloth_key(q)
    if not qk:
        return []
    qtoks = set(re.findall(r"[0-9a-z]+", ql))
    best = None      # (길이, 브랜드이름)
    for name, aliases in BRAND_ALIASES.items():
        nk = _cloth_key(name)
        if nk and len(nk) >= 2 and nk in qk:
            if best is None or len(nk) > best[0]:
                best = (len(nk), name)
        for a in aliases:
            ak = _cloth_key(a)
            if not ak:
                continue
            if ak in qtoks or (len(ak) >= 4 and ak in qk):
                if best is None or len(ak) > best[0]:
                    best = (len(ak), name)
    if not best:
        return []
    return _brand_keys(best[1])


def _cloth_gender_hit(row, gender):
    """성별 필터(‘M’/‘F’)에서 골라내야 할 상품이면 True. 남녀공용·유니섹스는 남긴다."""
    if gender not in ("M", "F"):
        return False
    gtext = (row.get("gender") or "").strip()
    if gtext:
        if gender == "M" and gtext.startswith("여성"):
            return True
        if gender == "F" and gtext.startswith("남성"):
            return True
    hay = (row.get("title") or "") + " " + (row.get("brand") or "")
    if gender == "M":
        return bool(CLOTHES_FEMALE_KOR_RE.search(hay) or CLOTHES_FEMALE_LAT_RE.search(hay))
    return bool(CLOTHES_MALE_KOR_RE.search(hay) or CLOTHES_MALE_LAT_RE.search(hay))


def _title_brand(title, brand=""):
    """제목 앞머리에서 브랜드를 짐작한다 — 영문 대문자(‘ACNE STUDIOS …’)·한글 브랜드(‘아크네 스튜디오 …’)."""
    t = _clean(title or "")
    if not t:
        return ""
    bk = _cloth_key(brand)
    # 상점 이름이 앞에 붙은 제목은 떼고 본다 (예: ‘[AK수원점] 아크네스튜디오 …’)
    probe = re.sub(r"^(?:\[[^\]]{1,24}\]\s*)+", "", t) or t
    # 영문 대문자로 시작하는 브랜드 (대문자 토큰만 — ‘ACNE STUDIOS Men …’ → ACNE STUDIOS)
    head = re.match(r"^([A-Z][A-Z0-9&'\.\-]*(?:\s+[A-Z][A-Z0-9&'\.\-]*){0,3})(?=\s)", probe)
    if head:
        return head.group(1).strip()
    # 알려진 브랜드 이름이 맨 앞에 오면
    for name in TITLE_BRAND_NAMES:
        if not name:
            continue
        if re.match(r"^\s*" + re.escape(name) + r"(?:\s|$|[\(\[/·\-])", probe, re.I):
            return name
    # 띄어쓰기 없이 붙은 브랜드 (예: ‘아크네스튜디오’)
    pk = _cloth_key(probe)
    for name in TITLE_BRAND_NAMES:
        nk = _cloth_key(name)
        if len(nk) >= 4 and pk.startswith(nk):
            return name
    # 성별·시즌 표기 앞까지를 브랜드로 본다 (예: ‘아크네 스튜디오 FW26 남성 …’ → 아크네 스튜디오)
    toks = t.split()
    stop_at = None
    for i, tok in enumerate(toks[:6]):
        bare = re.sub(r"[\(\[].*?[\)\]]", "", tok).strip()
        if (not bare) or bare in BRAND_STOP_TOKENS or SEASON_TOKEN_RE.match(bare) \
                or CLOTHES_FEMALE_KOR_RE.search(bare) or CLOTHES_MALE_KOR_RE.search(bare):
            stop_at = i
            break
    if stop_at is not None and 1 <= stop_at <= 3:
        picked = []
        for x in toks[:stop_at]:
            if re.search(r"[가-힣]", x):
                picked.append(x)
            else:
                break
        cand = re.sub(r"[\(\[].*?[\)\]]", "", " ".join(picked)).strip()
        if cand and len(cand) <= 20 and cand not in CLOTH_HEAD_STOP_WORDS:
            first = cand.split()[0]
            if first not in CLOTH_HEAD_STOP_WORDS and len(first) >= 2 and not first.isdigit():
                return cand
    # 제목 앞머리에서 못 찾았으면 브랜드 칸에 적은 말이 제목에 들어 있을 때 쓴다
    if bk and bk in _cloth_key(t):
        return brand.strip()
    return ""

# 제품 이름·카테고리에서 옷의 종류를 짐작한다
CLOTH_CAT_WORDS = [
    ("outer", ("아우터", "재킷", "자켓", "코트", "패딩", "다운", "점퍼", "가디건", "집업",
               "무스탕", "블루종", "베스트", "야상", "후리스", "플리스")),
    ("top", ("상의", "티셔츠", "티셔", "셔츠", "니트", "스웨트", "맨투맨", "후디", "후드",
             "탑", "블라우스", "폴로", "카라", "슬리브리스", "나시", "저지")),
    ("bottom", ("하의", "팬츠", "바지", "조거", "슬랙스", "데님", "청바지", "진", "스커트",
                "레깅스", "숏츠", "숏팬츠", "카고", "트레이닝")),
    ("shoes", ("신발", "스니커즈", "운동화", "부츠", "로퍼", "구두", "슬리퍼", "샌들", "플랫",
               "힐", "뮬", "더비", "모카신", "워커", "블로퍼")),
]
BEAUTY_WORDS = ("크림", "세럼", "로션", "토너", "앰플", "마스크", "립", "향수", "샴푸", "패치", "클렌징")


def _cloth_cat(*texts):
    hay = " ".join([t for t in texts if t]).lower()
    best, best_n = "etc", 0
    for key, words in CLOTH_CAT_WORDS:
        n = sum(1 for w in words if w in hay)
        if n > best_n:
            best, best_n = key, n
    return best


def _price_text(price):
    try:
        n = int(price)
    except (TypeError, ValueError):
        return ""
    if n <= 0:
        return ""
    return format(n, ",") + "원"


def _cloth_row(title, brand, price, thumb, link, cat, source, label):
    title = _clean(title or "")[:90]
    if not title:
        return None
    return {
        "title": title,
        "brand": _clean(brand or "")[:40],
        "price": int(price) if str(price).isdigit() else 0,
        "priceText": _price_text(price),
        "thumb": thumb or "",
        "link": link or "",
        "cat": cat,
        "source": source,
        "label": label,
    }


def _musinsa_api_clothes(q, gender=""):
    """무신사 PLP 검색 API(v2) — 로그인 없이 JSON 으로 상품 목록을 바로 받는다.
    gender 가 ‘M’/‘F’ 면 gf=M/F, 전체는 gf=A. 실패하면 빈 목록(→ HTML 폴백)."""
    try:
        resp = requests.get(
            MUSINSA_API,
            params={
                "gf": gender if gender in ("M", "F") else "A",
                "keyword": q,
                "sortCode": "POPULAR",
                "isUsed": "false",
                "page": 1,
                "size": 60,
                "caller": "SEARCH",
            },
            headers={
                "User-Agent": DESKTOP_UA,
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "ko-KR,ko;q=0.9",
                "Referer": "https://www.musinsa.com/",
                "Origin": "https://www.musinsa.com",
            },
            timeout=TIMEOUT,
        )
        if resp.status_code != 200:
            app.logger.warning("musinsa api HTTP %s", resp.status_code)
            return []
        payload = resp.json()
    except (requests.RequestException, ValueError) as exc:
        app.logger.warning("musinsa api fail: %r", exc)
        return []
    items = ((payload.get("data") or {}).get("list")) or []
    if not isinstance(items, list):
        return []

    beauty_query = any(w in q for w in BEAUTY_WORDS)
    rows = []
    for it in items:
        if not isinstance(it, dict):
            continue
        cat1 = it.get("displayCategoryDepth1Name") or ""
        if "뷰티" in cat1 and not beauty_query:
            continue
        title = it.get("goodsName") or ""
        brand = it.get("brandName") or it.get("brand") or ""
        price = it.get("finalPrice") or it.get("price") or it.get("normalPrice") or 0
        thumb = it.get("thumbnail") or ""
        if not thumb:
            continue
        link = it.get("goodsLinkUrl") or ""
        if not link and it.get("goodsNo"):
            link = "https://www.musinsa.com/products/%s" % it.get("goodsNo")
        cat = _cloth_cat(cat1, it.get("displayCategoryDepth2Name"),
                         it.get("displayCategoryDepth3Name"),
                         it.get("displayCategoryDepth4Name"), title)
        row = _cloth_row(title, brand, price, thumb, link, cat, "musinsa", "무신사")
        if row:
            gtext = _clean(it.get("displayGenderText") or "")
            if gtext:
                row["gender"] = gtext
            if _cloth_gender_hit(row, gender):
                continue
            rows.append(row)
    return rows


def _musinsa_clothes(q, gender=""):
    """무신사 검색 결과 — PLP 검색 API(v2)를 먼저 쓰고, 막히면 예전 __NEXT_DATA__ HTML 로 폴백.
    gender 가 ‘M’/‘F’ 면 무신사 성별(gf=M/F)으로 남성/여성 상품만 받는다."""
    rows = _musinsa_api_clothes(q, gender=gender)
    if rows:
        return rows
    url = MUSINSA_SEARCH + quote(q)
    if gender in ("M", "F"):
        url += "&gf=" + gender
    try:
        resp = requests.get(
            url,
            headers={
                "User-Agent": DESKTOP_UA,
                "Accept-Language": "ko-KR,ko;q=0.9",
                "Accept": "text/html,application/xhtml+xml",
                "Referer": "https://www.musinsa.com/",
            },
            timeout=TIMEOUT,
        )
        if resp.status_code != 200:
            return []
        m = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', resp.text, re.S)
        if not m:
            return []
        data = json.loads(m.group(1))
    except (requests.RequestException, ValueError):
        return []

    items = []
    try:
        queries = data["props"]["pageProps"]["dehydratedState"]["queries"]
        for qu in queries:
            pages = ((qu.get("state") or {}).get("data") or {}).get("pages") or []
            if pages:
                items = pages[0].get("items") or []
                break
    except (KeyError, TypeError, AttributeError):
        return []

    beauty_query = any(w in q for w in BEAUTY_WORDS)
    rows = []
    for it in items:
        if not isinstance(it, dict):
            continue
        cat1 = it.get("displayCategoryDepth1Name") or ""
        if "뷰티" in cat1 and not beauty_query:
            continue
        title = it.get("goodsName") or ""
        brand = it.get("brandName") or it.get("brand") or ""
        price = it.get("finalPrice") or it.get("price") or it.get("normalPrice") or 0
        thumb = it.get("thumbnail") or ""
        link = it.get("goodsLinkUrl") or ""
        if not thumb:
            continue
        cat = _cloth_cat(cat1, it.get("displayCategoryDepth2Name"),
                         it.get("displayCategoryDepth3Name"),
                         it.get("displayCategoryDepth4Name"), title)
        row = _cloth_row(title, brand, price, thumb, link, cat, "musinsa", "무신사")
        if row:
            gtext = _clean(it.get("displayGenderText") or "")
            if gtext:
                row["gender"] = gtext
            if _cloth_gender_hit(row, gender):
                continue
            rows.append(row)
    return rows


# 29CM 카테고리 중 옷 검색과 무관한 비(非)패션 대분류 — 뷰티 검색어가 아니면 뺀다
CM29_NON_FASHION_CATS = ("뷰티", "어스", "컬처", "푸드", "리빙", "홈", "도서", "음반", "반려", "키친", "가구", "조명")


def _29cm_search_items(q, gender=""):
    """29CM 공개 검색 API(v4) 호출 — 상품 item 목록을 그대로 돌려준다. 실패하면 None."""
    params = {"keyword": q, "page": 1}
    if gender in ("M", "F"):
        params["gender"] = gender
    try:
        resp = requests.get(
            CM29_SEARCH,
            params=params,
            headers={
                "User-Agent": DESKTOP_UA,
                "Accept": "application/json",
                "Accept-Language": "ko-KR,ko;q=0.9",
                "Referer": "https://www.29cm.co.kr/",
            },
            timeout=TIMEOUT,
        )
        if resp.status_code != 200:
            app.logger.warning("29cm api HTTP %s", resp.status_code)
            return None
        payload = resp.json()
    except (requests.RequestException, ValueError) as exc:
        app.logger.warning("29cm api fail: %r", exc)
        return None
    items = payload.get("data")
    if not isinstance(items, list):
        return None
    return items


def _29cm_clothes(q, gender="", items=None):
    """29CM 공개 검색 API(v4) — 로그인 없이 JSON 으로 상품 목록을 받는다.
    imageUrl 은 ‘/item/...’ 같은 상대 경로라 img.29cm.co.kr 을 붙이고, 상품 링크는
    https://www.29cm.co.kr/products/<itemNo> 로 만든다.
    gender 가 ‘M’/‘F’ 면 29CM 성별 필터(gender=M/F)로 남성/여성 상품만 받는다."""
    if items is None:
        items = _29cm_search_items(q, gender=gender)
    if not items:
        return []

    beauty_query = any(w in q for w in BEAUTY_WORDS)
    rows = []
    for it in items:
        if not isinstance(it, dict):
            continue
        title = _clean(it.get("itemName") or "")
        if not title or len(title) < 2:
            continue
        cat_names = []
        g_flags = set()
        for c in it.get("frontCategoryInfo") or []:
            if not isinstance(c, dict):
                continue
            lname = _clean(c.get("categoryLargeName") or "")
            if lname:
                cat_names.append(lname)
                if "남성" in lname:
                    g_flags.add("M")
                elif "여성" in lname or "우먼" in lname:
                    g_flags.add("F")
        if cat_names and not beauty_query and all(
                any(bad in n for bad in CM29_NON_FASHION_CATS) for n in cat_names):
            continue      # 뷰티·도서·리빙 등 옷이 아닌 상품만 있는 결과는 뺀다
        img = it.get("imageUrl") or ""
        if img and not img.startswith("http"):
            img = CM29_IMAGE_BASE + (img if img.startswith("/") else "/" + img)
        if not img:
            continue
        sale = it.get("saleInfoV2") or {}
        price = (it.get("lastSalePrice") or sale.get("totalSellPrice")
                 or sale.get("sellPrice") or it.get("consumerPrice") or 0)
        brand = it.get("frontBrandNameKor") or it.get("frontBrandNameEng") or ""
        link = CM29_PRODUCT_BASE + str(it.get("itemNo") or "")
        cat = _cloth_cat(" ".join(cat_names), title)
        row = _cloth_row(title, brand, price, img, link, cat, "29cm", "29CM")
        if not row:
            continue
        if g_flags == {"M"}:
            row["gender"] = "남성"
        elif g_flags == {"F"}:
            row["gender"] = "여성"
        if _cloth_gender_hit(row, gender):
            continue
        rows.append(row)
        if len(rows) >= CLOTHES_MAX:
            break
    return rows


DAUM_ITEM_SPLIT = re.compile(r'class="c-item-content"')
DAUM_TIT_RE = re.compile(r'<strong class="tit-g clamp-g">(.*?)</strong>', re.S)
DAUM_PRICE_RE = re.compile(r'class="txt_price">\s*([\d,]+)')
DAUM_MALL_RE = re.compile(r'class="txt_mallname">([^<]*)<')
DAUM_THUMB_RE = re.compile(r'data-original-src="([^"]+)"')


def _daum_clothes(q, brand="", gender=""):
    """다음 통합검색의 쇼핑 카드 — 여러 쇼핑몰(글로벌 브랜드 포함)의 상품이 섞여 나온다.
    브랜드 칸에 적은 말이나 제목 앞머리 한글 브랜드도 brand 에 채운다."""
    try:
        resp = requests.get(
            DAUM_TOT + quote(q),
            headers={
                "User-Agent": DESKTOP_UA,
                "Accept-Language": "ko-KR,ko;q=0.9",
                "Accept": "text/html,application/xhtml+xml",
            },
            timeout=TIMEOUT,
        )
        if resp.status_code != 200:
            return []
        resp.encoding = "utf-8"
        html = resp.text
    except requests.RequestException:
        return []

    rows = []
    for block in DAUM_ITEM_SPLIT.split(html)[1:]:
        block = block[:9000]
        m = DAUM_TIT_RE.search(block)
        if not m:
            continue
        title = _clean(m.group(1))
        if not title or len(title) < 2:
            continue
        pm = DAUM_PRICE_RE.search(block)
        price = pm.group(1).replace(",", "") if pm else "0"
        if not price or price == "0":
            continue        # 가격 없는 카드(블로그·커뮤니티 글)는 상품이 아니므로 뺀다
        mm = DAUM_MALL_RE.search(block)
        mall = _clean(mm.group(1)) if mm else ""
        tm = DAUM_THUMB_RE.search(block)
        thumb = html_lib.unescape(tm.group(1)) if tm else ""
        if thumb.startswith("data:"):
            thumb = ""
        cat = _cloth_cat(title)
        b = _title_brand(title, brand)
        row = _cloth_row(title, b, price, thumb,
                         "https://search.daum.net/search?w=tot&q=" + quote(title),
                         cat, "daum", "다음쇼핑" + ((" · " + mall) if mall else ""))
        if not row:
            continue
        if _cloth_gender_hit(row, gender):
            continue
        rows.append(row)
        if len(rows) >= CLOTHES_MAX:
            break
    return rows


BING_ITEM_SPLIT = re.compile(r'<li class="b_algo"')
BING_LINK_RE = re.compile(r'<h2[^>]*>\s*<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', re.S)
BING_CITE_RE = re.compile(r'<cite[^>]*>(.*?)</cite>', re.S)
BING_U_RE = re.compile(r"[?&]u=a1([A-Za-z0-9_\-=%]+)")


def _bing_target(href):
    """bing.com/ck/a?...&u=a1<base64> 리다이렉트에서 진짜 주소를 꺼낸다."""
    if not href:
        return ""
    m = BING_U_RE.search(href)
    if not m:
        return ""
    raw = unquote(m.group(1))
    try:
        pad = "=" * (-len(raw) % 4)
        return base64.urlsafe_b64decode(raw + pad).decode("utf-8", "ignore")
    except Exception:
        return ""


def _cite_url(cite):
    """‘www.acnestudios.com › us › en › scarves’ → https://www.acnestudios.com/us/en/scarves"""
    if not cite:
        return ""
    t = _clean(cite).replace(" › ", "/").replace("›", "/").replace(" ", "")
    if not t:
        return ""
    if not t.startswith("http"):
        t = "https://" + t
    return t


# 웹 검색 결과에서 빙·마이크로소프트 자기 소개 페이지 같은 잡음을 버린다
WEB_HOST_BLOCK = (
    "bing.com", "microsoft.com", "msn.com", "wikipedia.org", "duckduckgo.com",
    "google.com", "youtube.com", "facebook.com", "instagram.com", "pinterest.com",
)


def _web_ok(row, q):
    link = (row.get("link") or "").lower()
    host = re.sub(r"^https?://", "", link).split("/")[0]
    for bad in WEB_HOST_BLOCK:
        if host == bad or host.endswith("." + bad):
            return False
    toks = [t for t in re.split(r"\s+", q.lower()) if len(t) >= 2]
    if not toks:
        return True
    hay = ((row.get("title") or "") + " " + host).lower()
    return any(t in hay for t in toks)


BING_RSS_ITEM = re.compile(r"<item>(.*?)</item>", re.S)
BING_RSS_T = re.compile(r"<title>(.*?)</title>", re.S)
BING_RSS_L = re.compile(r"<link>(.*?)</link>", re.S)


def _bing_rss(q, source="web", label=None):
    """같은 빙을 RSS( format=rss )로 받는다 — 데이터센터 IP 에서도 HTML 보다 잘 돌아온다.
    site: 로 좁혀 부르면 그 플랫폼(29CM·W컨셉 등)의 상품 페이지만 모은다."""
    try:
        resp = requests.get(
            BING_SEARCH,
            params={"q": q, "format": "rss"},
            headers={
                "User-Agent": DESKTOP_UA,
                "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.8",
                "Accept": "application/rss+xml,application/xml,text/xml,*/*",
            },
            timeout=TIMEOUT,
        )
        if resp.status_code != 200:
            return []
        xml = resp.text
    except requests.RequestException:
        return []

    rows = []
    for item in BING_RSS_ITEM.findall(xml):
        mt = BING_RSS_T.search(item)
        ml = BING_RSS_L.search(item)
        if not mt or not ml:
            continue
        title = _clean(mt.group(1))[:90]
        link = html_lib.unescape(ml.group(1)).strip()
        if not title or not link.startswith("http") or "bing.com" in link:
            continue
        site = re.sub(r"^https?://", "", link).split("/")[0].replace("www.", "")
        row = _cloth_row(title, "", 0, "", link, _cloth_cat(title), source,
                         label or site or "웹 검색")
        if row and _web_ok(row, q):
            rows.append(row)
        if len(rows) >= CLOTHES_MAX:
            break
    return rows


def _bing_web(q):
    """글로벌 브랜드가 국내 검색에 없을 때 — 웹 검색 결과의 제목·사이트를 담는다(가격 없음)."""
    try:
        resp = requests.get(
            BING_SEARCH + quote(q),
            headers={
                "User-Agent": DESKTOP_UA,
                "Accept-Language": "ko-KR,ko;q=0.9",
                "Accept": "text/html,application/xhtml+xml",
            },
            timeout=TIMEOUT,
        )
        if resp.status_code != 200:
            return []
        html = resp.text
    except requests.RequestException:
        return []

    rows = []
    for block in BING_ITEM_SPLIT.split(html)[1:]:
        block = block[:6000]
        m = BING_LINK_RE.search(block)
        if not m:
            continue
        href = html_lib.unescape(m.group(1))
        title = _clean(m.group(2))[:90]
        if not title:
            continue
        cm = BING_CITE_RE.search(block)
        cite = _clean(cm.group(1)) if cm else ""
        link = _bing_target(href) or _cite_url(cite)
        if not link or "bing.com" in link:
            continue
        site = re.sub(r"^https?://", "", link).split("/")[0].replace("www.", "")
        row = _cloth_row(title, "", 0, "", link, _cloth_cat(title), "web", site or "웹 검색")
        if row and _web_ok(row, q):
            rows.append(row)
        if len(rows) >= CLOTHES_MAX:
            break
    return rows


def _cloth_key(text):
    return re.sub(r"[^0-9a-z가-힣]", "", (text or "").lower())


# 검색어에서 ‘종류·계절·성별’ 같은 수식어를 빼고 남는 핵심 말(브랜드·제품명) — 하나도 안 맞으면 관련도 최하위
CLOTH_GENERIC_WORDS = set(CLOTH_HEAD_STOP_WORDS) | set(BRAND_STOP_TOKENS) | {
    "가을", "겨울", "봄", "여름", "신상", "세일", "최신", "인기", "데일리", "출근", "캐주얼",
    "남자", "여자", "남녀", "공용", "커플", "빅사이즈", "오버핏", "슬림", "정장", "캠핑", "등산",
} | {w for _, words in CLOTH_CAT_WORDS for w in words}
CLOTH_CAT_TOKENS = set(CLOTH_HEAD_STOP_WORDS) | {w for _, words in CLOTH_CAT_WORDS for w in words}


def _cloth_rank(row, q, bkeys=None):
    qk = _cloth_key(q)
    tk = _cloth_key(row.get("title"))
    bk = _cloth_key(row.get("brand"))
    toks = [t for t in re.split(r"\s+", q.lower()) if t]
    hay = ((row.get("title") or "") + " " + (row.get("brand") or "")).lower()
    hit = sum(1 for t in toks if t in hay)
    core = [t for t in toks if t not in CLOTH_GENERIC_WORDS and not SEASON_TOKEN_RE.match(t) and len(t) >= 2]
    cat_toks = [t for t in toks if t in CLOTH_CAT_TOKENS and len(t) >= 2]
    if qk and qk in bk:
        tier = 0
    elif qk and qk in tk:
        tier = 1
    elif bk and toks and hit * 2 >= len(toks):
        tier = 1
    elif toks and hit * 2 >= len(toks):
        tier = 2
    else:
        tier = 3
    if core and not any(t in hay for t in core):
        tier = 3                # 핵심 말이 하나도 안 맞으면 관련도 최하위
    elif cat_toks and not any(t in hay for t in cat_toks):
        tier = min(3, tier + 1)   # 종류 말(니트·바람막이 등)이 빠진 상품은 한 단계 뒤로
    bmatch = 1 if (bkeys and _brand_match(row, bkeys)) else 0
    if bkeys:
        if bmatch:
            tier = min(tier, 2)     # 브랜드가 분명한 검색 — 브랜드 일치 상품은 관련도 상위
        else:
            tier = 3                # 엉뚱한 타 브랜드 상품은 최하위
    src = SOURCE_PRIORITY.get(row.get("source"), 5)
    return (tier, 0 if row.get("thumb") else 1, 0 if (bmatch or not bkeys) else 1, src)


SOURCE_ORDER = ("musinsa", "29cm", "daum", "ssf", "platform", "web")
SOURCE_PRIORITY = {"musinsa": 0, "29cm": 1, "daum": 2, "ssf": 3, "platform": 4, "web": 5}


def _spread_sources(pairs):
    """관련도 순으로 정렬된 (rank, row) 를 같은 등급 안에서 소스가 몰리지 않게 번갈아 펼친다."""
    out = []
    i, n = 0, len(pairs)
    while i < n:
        key = pairs[i][0][:3]           # (관련도, 썸네일, 브랜드 일치) 까지 같은 묶음
        j = i
        while j < n and pairs[j][0][:3] == key:
            j += 1
        lanes = {}
        for rank, row in pairs[i:j]:
            lanes.setdefault(row.get("source") or "web", []).append(row)
        keys = [k for k in SOURCE_ORDER if k in lanes] + [k for k in lanes if k not in SOURCE_ORDER]
        while any(lanes[k] for k in keys):
            for k in keys:
                if lanes[k]:
                    out.append(lanes[k].pop(0))
        i = j
    return out



# ---------------------------------------------------------------- SSF샵 · 플랫폼 검색
SSF_SEARCH = "https://www.ssfshop.com/search?searchWord="
SSF_SPLIT = re.compile(r'<div class="gods-item"[^>]*view-godno="([^"]+)"')
SSF_HREF = re.compile(r'<a href="([^"]+)"', re.S)
SSF_IMG = re.compile(r'<img[^>]+data-src="([^"]+)"', re.S)
SSF_BRAND = re.compile(r'class="brand">(.*?)</p>', re.S)
SSF_NAME = re.compile(r'class="name">(.*?)</p>', re.S)
SSF_PRICE = re.compile(r'class="price">(.*?)</p>', re.S)
SSF_SALE = re.compile(r'class="sale"[^>]*>(.*?)</em>', re.S)
DIGITS_RE = re.compile(r'[\d,]{3,}')


def _ssf_clothes(q, gender=""):
    """SSF샵 검색 — 백화점 브랜드 상품 카드(이름·브랜드·가격·썸네일)를 그대로 읽는다."""
    try:
        resp = requests.get(
            SSF_SEARCH + quote(q),
            headers={
                "User-Agent": DESKTOP_UA,
                "Accept-Language": "ko-KR,ko;q=0.9",
                "Accept": "text/html,application/xhtml+xml",
                "Referer": "https://www.ssfshop.com/",
            },
            timeout=TIMEOUT,
        )
        if resp.status_code != 200:
            return []
        resp.encoding = "utf-8"
        html = resp.text
    except requests.RequestException:
        return []

    parts = SSF_SPLIT.split(html)
    rows = []
    # split 은 [앞머리, godno1, block1, godno2, block2, ...]
    for i in range(1, len(parts) - 1, 2):
        block = parts[i + 1][:6000]
        m_name = SSF_NAME.search(block)
        if not m_name:
            continue
        title = _clean(m_name.group(1))
        if not title or len(title) < 2:
            continue
        m_brand = SSF_BRAND.search(block)
        brand = _clean(m_brand.group(1)) if m_brand else ""
        price = 0
        m_price = SSF_PRICE.search(block)
        if m_price:
            # ‘원가 259,000 / 할인율 5% / 판매가 246,050’ — 맨 끝 숫자가 실제 판매가
            nums = DIGITS_RE.findall(m_price.group(1))
            if nums:
                price = nums[-1].replace(",", "")
        m_img = SSF_IMG.search(block)
        thumb = html_lib.unescape(m_img.group(1)) if m_img else ""
        m_href = SSF_HREF.search(block)
        link = ""
        if m_href:
            href = html_lib.unescape(m_href.group(1))
            link = href if href.startswith("http") else ("https://www.ssfshop.com" + href)
        row = _cloth_row(title, brand, price, thumb, link, _cloth_cat(title, brand), "ssf", "SSF샵")
        if not row:
            continue
        if _cloth_gender_hit(row, gender):
            continue
        rows.append(row)
        if len(rows) >= CLOTHES_MAX:
            break
    return rows


# 검색 결과를 넓히는 플랫폼 — 빙에 site: 를 걸어 상품 페이지만 골라 온다.
PLATFORM_SITES = (
    ("29cm.co.kr", "29CM"),
    ("wconcept.co.kr", "W컨셉"),
    ("naver.com", "네이버"),
)


def _platform_clothes(q):
    rows = []
    for site, label in PLATFORM_SITES:
        try:
            rows.extend(_bing_rss("site:%s %s" % (site, q), source="platform", label=label))
        except Exception:
            pass
    return rows


@app.get("/api/search-clothes")
def search_clothes():
    """옷 제품 검색 — 브랜드 + 상세 검색어(제품명·품번·모델명) + 성별(전체/남성/여성).

    브랜드가 있으면 그 브랜드와 일치하는 결과 위주로 추리고, 관련도 높은 상위
    CLOTHES_RESULT_MAX(36)건만 돌려준다.
    gender=M/F 면 무신사는 gf=M/F 로 남성/여성 전용만 받고, 다른 소스(다음 쇼핑·SSF·
    플랫폼·웹) 결과에서도 반대 성별 표기가 붙은 상품은 걸러 낸다(남녀공용·유니섹스는 유지).
    무신사(PLP 검색 API → __NEXT_DATA__ 폴백) · 29CM(공개 검색 API) · 다음 쇼핑 · SSF샵 → 국내 결과가 빈약하면
    29CM·W컨셉·네이버(site: 검색)와 글로벌 웹(Bing RSS/HTML)까지 넓히고,
    그래도 5건이 안 되면 브랜드 이름만으로 한 번 더 찾아 채운다.
    """
    q = (request.args.get("q") or "").strip()[:80]
    brand = (request.args.get("brand") or "").strip()[:40]
    detail = (request.args.get("detail") or "").strip()[:60]
    gender = (request.args.get("gender") or "").strip().upper()[:1]
    if gender not in ("M", "F"):
        gender = ""
    if not q:
        q = " ".join(x for x in (brand, detail) if x)
    if not q:
        return jsonify(clothes=[], error="empty query"), 400

    key = _key("search", "clothes7", (q + "|" + brand + "|" + gender).lower())
    payload = _cache_read("search", key, SEARCH_TTL)
    if payload:
        cached_rows = payload.get("clothes", [])
        return jsonify(clothes=cached_rows, query=q, brand=brand, gender=gender, count=len(cached_rows), cached=True)

    def collect(fn, *args, **kwargs):
        try:
            rows.extend(fn(*args, **kwargs))
        except Exception:      # 한 곳이 막혀도 나머지 결과로 답한다
            pass

    rows = []
    collect(_musinsa_clothes, q, gender=gender)
    # 29CM 공개 검색 API — 검색어 전체로 0건일 때(예: ‘아크네 니트’ → 0건)만
    # 첫 단어(브랜드)로 한 번 더 찾는다. 성별 필터로 지워진 경우엔 다시 부르지 않는다.
    cm29_raw = None
    try:
        cm29_raw = _29cm_search_items(q, gender=gender)
    except Exception:
        cm29_raw = None
    if cm29_raw:
        try:
            rows.extend(_29cm_clothes(q, gender=gender, items=cm29_raw))
        except Exception:
            pass
    else:
        q_bkeys = _brand_keys(brand) if brand else _query_brand_keys(q)
        first_word = q.split()[0] if q.split() else q
        for alt in (first_word, brand):
            if not alt or alt == q:
                continue
            alt_rows = []
            try:
                alt_rows = _29cm_clothes(alt, gender=gender)
            except Exception:
                alt_rows = []
            if q_bkeys:
                alt_rows = [r for r in alt_rows if _brand_match(r, q_bkeys)]
            if alt_rows:
                rows.extend(alt_rows)
                break
    collect(_daum_clothes, q, brand=brand, gender=gender)
    collect(_ssf_clothes, q, gender=gender)

    # 성별을 고른 검색에서 다음 쇼핑이 한쪽 성별뿐이면 성별 단어를 붙여 한 번 더 찾는다
    def thumbs(src_skip_ssf=True):
        # SSF샵 HTML 은 검색어와 무관한 인기 상품만 돌려줘서 빈약함 판단에서 뺀다
        return len([r for r in rows if r.get("thumb") and not (src_skip_ssf and r.get("source") == "ssf")])

    gword = "남성" if gender == "M" else ("여성" if gender == "F" else "")
    if gword and gword not in q \
            and len([r for r in rows if r.get("source") == "daum" and r.get("thumb")]) < 6:
        collect(_daum_clothes, (q + " " + gword).strip(), brand=brand, gender=gender)

    # 국내 결과가 빈약하면 플랫폼(29CM·W컨셉·네이버)과 글로벌 웹까지 넓힌다
    if thumbs() < 8:
        collect(_platform_clothes, q)
    if thumbs() < 5:
        collect(_bing_rss, q)
        collect(_bing_web, q)

    # 그래도 모자라면 브랜드 이름만으로 한 번 더 (예: ‘룰루레몬 조거’ → ‘룰루레몬’)
    first_token = q.split()[0] if q.split() else q
    if first_token and first_token != q and thumbs() < 5:
        collect(_musinsa_clothes, first_token, gender=gender)
        collect(_29cm_clothes, first_token, gender=gender)
        collect(_daum_clothes, first_token, brand=brand, gender=gender)
    # 브랜드 칸을 따로 줬으면 브랜드만으로도 한 번 더 (예: 브랜드 ‘룰루레몬’ + 상세 ‘ABC 조거’)
    if brand and brand != q and thumbs() < 8:
        collect(_musinsa_clothes, brand, gender=gender)
        collect(_29cm_clothes, brand, gender=gender)
        collect(_daum_clothes, brand, brand=brand, gender=gender)
    # 상세어만으로도 한 번 더
    if detail and detail != q and thumbs() < 5:
        collect(_musinsa_clothes, detail, gender=gender)
        collect(_29cm_clothes, detail, gender=gender)
        collect(_daum_clothes, detail, brand=brand, gender=gender)

    # 무신사 외 소스(다음·SSF·플랫폼·웹)에 섞인 반대 성별 상품을 걸러 낸다
    if gender:
        rows = [r for r in rows if not _cloth_gender_hit(r, gender)]

    seen = set()
    uniq = []
    for row in rows:
        k = _cloth_key(row.get("title")) + "|" + _cloth_key(row.get("brand"))
        if not k.strip("|") or k in seen:
            continue
        seen.add(k)
        uniq.append(row)

    # 브랜드가 분명한 검색(브랜드 칸 또는 검색어 속 브랜드)이면 그 브랜드 일치 상품 위주로
    bkeys = _brand_keys(brand) if brand else _query_brand_keys(q)
    if bkeys:
        matched = [row for row in uniq if _brand_match(row, bkeys)]
        if len(matched) >= 6:
            uniq = matched      # 일치가 충분하면 엉뚱한 타 브랜드는 아예 뺀다
        elif not matched:
            uniq = []           # 브랜드를 정해 찾았는데 맞는 게 없으면 엉뚱한 브랜드를 채우지 않는다

    relevant, rest = [], []
    for row in uniq:
        rank = _cloth_rank(row, q, bkeys)
        if row.get("source") == "ssf" and rank[0] >= 3:
            continue      # SSF샵은 검색어와 무관한 인기 상품이 섞여 와서 관련도 낮은 것은 버린다
        if row.get("thumb") and rank[0] <= 2:
            relevant.append((rank, row))
        else:
            rest.append((rank, row))
    relevant.sort(key=lambda x: x[0])
    rest.sort(key=lambda x: x[0])

    # 관련도 순으로 펼치되 같은 등급 안에서는 소스가 몰리지 않게 번갈아 담는다
    top = _spread_sources(relevant)[:CLOTHES_RESULT_MAX]
    if len(top) < CLOTHES_RESULT_MAX:
        for rank, row in rest:
            if len(top) >= CLOTHES_RESULT_MAX:
                break
            top.append(row)
    if top:
        _cache_write("search", key, "clothes", top)
        return jsonify(clothes=top, query=q, brand=brand, gender=gender, count=len(top))

    stale = _cache_read("search", key, None)
    if stale:
        stale_rows = stale.get("clothes", [])
        return jsonify(clothes=stale_rows, query=q, brand=brand, gender=gender, count=len(stale_rows), cached=True, stale=True)
    return jsonify(clothes=[], query=q, gender=gender,
                   note="검색 결과가 없어요. 브랜드 이름을 한글로 넣어 보세요 (예: 룰루레몬, 아크네 스튜디오).")



# ---------------------------------------------------------------- 링크에서 읽기 (레시피 · 옷)
SCRIPT_RE = re.compile(r"<script[^>]*>.*?</script>|<style[^>]*>.*?</style>", re.S | re.I)
TAG_STRIP = re.compile(r"<[^>]+>")
LD_RE = re.compile(r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', re.S | re.I)
META_RE = re.compile(r"<meta[^>]+>", re.I)
META_K = re.compile(r'(?:property|name)\s*=\s*["\']([^"\']+)["\']', re.I)
META_V = re.compile(r'content\s*=\s*["\']([^"\']*)["\']', re.I)
YT_DESC = re.compile(r'"shortDescription":"((?:[^"\\]|\\.)*)"')
ING_LINE = re.compile(
    r"^(?:[-•·*]\s*\S|\d+(?:\.\d+)?\s*(?:g|kg|ml|mL|L|컵|큰술|작은술|tbsp|tsp|T|t|개|장|쪽|알|인분|스푼|스틱|팩|봉|조각|cm|모|줌|꼬집|개월))"
)
STEP_LINE = re.compile(r"^(?:\d{1,2}[.)]\s+\S|STEP\s*\d|step\s*\d)")
ISO_DUR = re.compile(r"PT(?:(\d+)H)?(?:(\d+)M)?")


def _safe_url(raw):
    """외부 링크를 받을 때 사설망·로컬 주소는 거른다."""
    u = (raw or "").strip()
    if not u:
        return ""
    if not u.lower().startswith(("http://", "https://")):
        u = "https://" + u
    try:
        p = urlparse(u)
    except Exception:
        return ""
    host = (p.hostname or "").lower()
    if p.scheme not in ("http", "https") or not host:
        return ""
    if host in ("localhost", "0.0.0.0", "::1", "127.0.0.1") or host.endswith((".local", ".internal")):
        return ""
    m = re.match(r"^(\d+)\.(\d+)\.(\d+)\.(\d+)$", host)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        if a in (0, 10, 127) or (a == 192 and b == 168) or (a == 172 and 16 <= b <= 31) \
                or (a == 169 and b == 254) or (a == 100 and 64 <= b <= 127):
            return ""
    return u


def _page_get(url):
    resp = requests.get(
        url,
        headers={
            "User-Agent": DESKTOP_UA,
            "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.8",
            "Accept": "text/html,application/xhtml+xml",
            "Referer": "https://www.google.com/",
        },
        timeout=max(TIMEOUT, 8),
        allow_redirects=True,
    )
    if resp.status_code != 200:
        raise requests.RequestException("http %s" % resp.status_code)
    if not resp.encoding or resp.encoding.lower() in ("iso-8859-1", "ascii"):
        resp.encoding = resp.apparent_encoding or "utf-8"
    return resp.text


def _meta_map(html):
    out = {}
    for tag in META_RE.findall(html):
        k = META_K.search(tag)
        v = META_V.search(tag)
        if k and v:
            out.setdefault(k.group(1).lower(), html_lib.unescape(v.group(1)).strip())
    return out


def _ld_nodes(html):
    out = []

    def walk(o):
        if isinstance(o, dict):
            out.append(o)
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    for raw in LD_RE.findall(html):
        raw = raw.strip()
        try:
            walk(json.loads(raw))
        except Exception:
            continue
    return out


def _ld_type(node, name):
    t = node.get("@type") if isinstance(node, dict) else None
    types = t if isinstance(t, list) else [t]
    return any(str(x).lower() == name for x in types if x)


def _ld_text(v):
    if isinstance(v, str):
        return _clean(v)
    if isinstance(v, list):
        return " ".join([_ld_text(x) for x in v if x])
    if isinstance(v, dict):
        if v.get("text"):
            return _clean(v.get("text"))
        if v.get("name"):
            return _clean(v.get("name"))
    return ""


def _visible_lines(html):
    body = SCRIPT_RE.sub(" ", html)
    body = re.sub(r"<(?:br|/p|/div|/li|/h\d)[^>]*>", "\n", body, flags=re.I)
    body = TAG_STRIP.sub(" ", body)
    body = html_lib.unescape(body)
    lines = [re.sub(r"[ \t]+", " ", x).strip() for x in body.replace("\r", "").split("\n")]
    return [x for x in lines if x and len(x) <= 120]


def _lines_to_recipe(lines):
    """본문 줄에서 재료·순서를 추측한다 (JSON-LD 가 없을 때)."""
    ings, steps = [], []
    for ln in lines:
        if len(ings) < 24 and 2 <= len(ln) <= 40 and ING_LINE.match(ln) and not ln.endswith("다."):
            ings.append(re.sub(r"^[-•·*]\s*", "", ln))
        elif len(steps) < 20 and STEP_LINE.match(ln) and len(ln) >= 4:
            steps.append(re.sub(r"^(?:\d{1,2}[.)]\s+|STEP\s*\d+[.)]?\s*)", "", ln))
    return ings, steps


def _yt_oembed(url):
    """유튜브 공식 oEmbed — 시청 페이지가 봇 차단(403/429)으로 막혀도 제목·채널·썸네일은 받는다."""
    urls = [url]
    m = re.search(r"(?:v=|youtu\.be/|shorts/|embed/)([A-Za-z0-9_-]{11})", url or "")
    if m:
        canon = "https://www.youtube.com/watch?v=" + m.group(1)
        if canon not in urls:
            urls.append(canon)
    for u in urls:
        try:
            oe = requests.get(
                "https://www.youtube.com/oembed",
                params={"url": u, "format": "json"},
                headers={"User-Agent": DESKTOP_UA, "Accept-Language": "ko-KR,ko;q=0.9"},
                timeout=min(TIMEOUT, 8),
            )
            if oe.status_code != 200:
                continue
            od = oe.json()
            out = {
                "title": re.sub(r"\s*[-|]\s*YouTube\s*$", "", str(od.get("title") or "")).strip(),
                "author": str(od.get("author_name") or "").strip(),
                "photo": str(od.get("thumbnail_url") or "").strip(),
            }
            if out["title"] or out["author"] or out["photo"]:
                return out
        except Exception:
            continue
    return {}


def _parse_recipe_page(url):
    host0 = (urlparse(url).hostname or "").lower()
    is_yt = ("youtube.com" in host0 or "youtu.be" in host0)
    html = ""
    try:
        html = _page_get(url)
    except Exception:
        # 유튜브 시청 페이지는 서버 출구에서 봇 차단(403/429)이 잦다 — 아래 oEmbed 로 제목·채널·썸네일을 채운다
        if not is_yt:
            raise
    # 유튜브는 가끔 메타·설명란이 빠진 껍데기 페이지만 돌려줄 때가 있어 다시 받는다
    if is_yt and html:
        for _ in range(3):
            if YT_DESC.search(html):
                break
            time.sleep(0.35)
            try:
                again = _page_get(url)
                if YT_DESC.search(again) or len(again) > len(html):
                    html = again
            except Exception:
                pass
    meta = _meta_map(html)
    nodes = _ld_nodes(html)

    rec = None
    for n in nodes:
        if _ld_type(n, "recipe"):
            rec = n
            break

    title = _clean((rec or {}).get("name") or "") or meta.get("og:title") or meta.get("twitter:title") or ""
    title = re.sub(r"\s*[-|]\s*YouTube\s*$", "", title).strip()
    if not title:
        m = re.search(r"<title[^>]*>(.*?)</title>", html, re.S | re.I)
        if m:
            title = _clean(m.group(1)).split(" : ")[0].strip()

    desc = _clean((rec or {}).get("description") or "") or _clean(meta.get("og:description") or "")
    # 유튜브 설명란(shortDescription) — 줄바꿈 그대로 description 에도 담아 준다
    yt_desc = ""
    ym = YT_DESC.search(html)
    if ym:
        try:
            yt_desc = json.loads('"%s"' % ym.group(1)).strip()
        except Exception:
            yt_desc = ""
    if yt_desc:
        desc_flat = re.sub(r"\s+", " ", yt_desc).strip()
        if len(desc_flat) > len(desc):
            desc = desc_flat
    desc_full = yt_desc or desc
    photo = ""
    if rec:
        img = rec.get("image")
        if isinstance(img, list) and img:
            img = img[0]
        if isinstance(img, dict):
            img = img.get("url")
        photo = img or ""
    photo = photo or meta.get("og:image") or meta.get("twitter:image") or ""

    # 유튜브 — 봇 확인(LOGIN_REQUIRED)·403/429 로 시청 페이지를 못 받거나 껍데기만 올 때가 있어
    # 제목·채널·썸네일은 공식 oEmbed 로 받아 둔다 (설명란은 받았을 때만).
    author = ""
    if is_yt:
        od = _yt_oembed(url)
        if od.get("title") and (not html or not yt_desc or not title or title.strip().lower() in ("youtube", "- youtube")):
            title = od["title"]
        if od.get("author"):
            author = od["author"]
        if od.get("photo") and not photo:
            photo = od["photo"]
    if title.strip().lower() in ("youtube", "- youtube"):
        title = ""

    ings = []
    if rec:
        ings = [_clean(x) for x in (rec.get("recipeIngredient") or []) if _clean(x)]

    steps = []
    if rec:
        ins = rec.get("recipeInstructions")
        items = ins if isinstance(ins, list) else ([ins] if ins else [])
        for it in items:
            txt = _ld_text(it)
            if txt:
                steps.append(txt)

    minutes = ""
    dur = str((rec or {}).get("totalTime") or (rec or {}).get("cookTime") or (rec or {}).get("prepTime") or "")
    m = ISO_DUR.search(dur)
    if m and (m.group(1) or m.group(2)):
        minutes = str(int(m.group(1) or 0) * 60 + int(m.group(2) or 0))

    # 설명·본문에서 재료와 순서를 보강한다 (유튜브 설명란 포함)
    body_lines = []
    yt = YT_DESC.search(html)
    if yt:
        try:
            body_lines = [_clean(x) for x in json.loads('"%s"' % yt.group(1)).split("\n")]
        except Exception:
            body_lines = []
    if not is_yt:
        body_lines += _visible_lines(html)
    guess_ings, guess_steps = _lines_to_recipe([x for x in body_lines if x])
    # 빈 유튜브 껍데기 페이지에서 튀어나오는 'YouTube' 같은 잡음은 버린다
    guess_ings = [x for x in guess_ings if str(x).strip().lower() not in ("youtube", "youtube.com", "- youtube")]
    if not ings:
        ings = guess_ings
    if not steps:
        steps = guess_steps

    if not minutes:
        m = re.search(r"(\d{1,3})\s*분", (title + " " + desc))
        if m:
            minutes = m.group(1)

    return {
        "title": title[:80],
        "sub": desc[:80],
        "minutes": minutes,
        "ingredients": "\n".join(ings[:24]),
        "steps": "\n".join(steps[:20]),
        "description": desc_full[:3000],
        "photo": photo,
        "author": author,
        "source": urlparse(url).hostname or "",
    }


def _musinsa_by_goodsno(goods_no):
    """무신사 상품 페이지가 403 으로 막힐 때 — 상품번호로 검색해 같은 상품을 찾는다."""
    try:
        rows = _musinsa_clothes(str(goods_no))
    except Exception:
        return None
    for r in rows:
        if str(goods_no) in (r.get("link") or ""):
            return r
    return rows[0] if rows else None


def _parse_cloth_page(url):
    host = (urlparse(url).hostname or "").lower()
    try:
        html = _page_get(url)
    except Exception:
        # 무신사 상품 페이지는 서버에서 바로 열리지 않는다(403) — 번호로 다시 찾는다
        m = re.search(r"/products?/(\d{5,})", url)
        if m and host.endswith("musinsa.com"):
            row = _musinsa_by_goodsno(m.group(1))
            if row:
                return {
                    "title": row.get("title", ""),
                    "brand": row.get("brand", ""),
                    "price": str(row.get("price") or ""),
                    "photo": row.get("thumb", ""),
                    "url": url,
                    "cat": row.get("cat", "etc"),
                    "source": host,
                }
        raise
    meta = _meta_map(html)
    nodes = _ld_nodes(html)

    prod = None
    for n in nodes:
        if _ld_type(n, "product"):
            prod = n
            break

    title = _clean((prod or {}).get("name") or "") or meta.get("og:title") or ""
    title = re.sub(r"\s*[-|]\s*[^-|]{2,20}$", "", title).strip() or title
    if not title:
        m = re.search(r"<title[^>]*>(.*?)</title>", html, re.S | re.I)
        if m:
            title = _clean(m.group(1))

    brand = ""
    if prod:
        b = prod.get("brand")
        if isinstance(b, dict):
            brand = _clean(b.get("name") or "")
        elif isinstance(b, str):
            brand = _clean(b)
    brand = brand or meta.get("product:brand") or meta.get("og:site_name") or ""

    photo = ""
    if prod:
        img = prod.get("image")
        if isinstance(img, list) and img:
            img = img[0]
        if isinstance(img, dict):
            img = img.get("url")
        photo = img or ""
    photo = photo or meta.get("og:image") or meta.get("twitter:image") or ""

    price = ""
    if prod:
        off = prod.get("offers")
        if isinstance(off, list) and off:
            off = off[0]
        if isinstance(off, dict):
            price = off.get("price") or (off.get("lowPrice") or "")
    price = str(price or meta.get("product:price:amount") or meta.get("og:price:amount") or "")
    price = re.sub(r"[^0-9]", "", price)

    return {
        "title": title[:80],
        "brand": brand[:40],
        "price": price,
        "photo": photo,
        "url": url,
        "cat": _cloth_cat(title, brand, meta.get("og:description") or ""),
        "source": urlparse(url).hostname or "",
    }



def _photo_as_data(url, referer=""):
    """og:image 같은 외부 그림을 서버에서 받아 dataURL 로 바꾼다.
    (핫링크가 막힌 블로그·쇼핑몰 그림도 화면에 바로 뜨고, 오프라인 파일에도 담긴다)"""
    if not url or not str(url).lower().startswith("http"):
        return ""
    try:
        blob = _fetch_image(url, max_bytes=MAX_SOURCE, referer=referer or url)
    except Exception:
        blob = None
    if not blob:
        return ""
    try:
        return _encode_cover(blob) or ""
    except Exception:
        return ""


@app.get("/api/parse-recipe")
def parse_recipe():
    url = _safe_url(request.args.get("url"))
    if not url:
        return jsonify(ok=False, note="주소를 확인해 주세요 (http/https)"), 400
    try:
        data = _parse_recipe_page(url)
    except Exception:
        return jsonify(ok=False, note="이 링크는 읽을 수 없어요. 직접 적어 주세요.")
    if not data.get("title") and not data.get("ingredients") and not data.get("steps"):
        return jsonify(ok=False, note="이 링크에서는 레시피를 찾지 못했어요.")
    # 대표 사진은 서버가 미리 받아 dataURL 로 넘긴다 (블로그 핫링크 차단 회피)
    data["photo"] = _photo_as_data(data.get("photo"), referer=url) or data.get("photo") or ""
    data["ok"] = True
    return jsonify(**data)


@app.get("/api/parse-cloth-url")
def parse_cloth_url():
    url = _safe_url(request.args.get("url"))
    if not url:
        return jsonify(ok=False, note="주소를 확인해 주세요 (http/https)"), 400
    try:
        data = _parse_cloth_page(url)
    except Exception:
        return jsonify(ok=False, note="이 링크는 읽을 수 없어요. 직접 적어 주세요.")
    if not data.get("title"):
        return jsonify(ok=False, note="이 링크에서는 상품 정보를 찾지 못했어요.")
    data["photo"] = _photo_as_data(data.get("photo"), referer=url) or data.get("photo") or ""
    data["ok"] = True
    return jsonify(**data)


# ---------------------------------------------------------------- 코디 참고 룩 (Pinterest · YouTube · 룩북)
LOOK_FALLBACK_NOTE = "이 링크는 봇 차단으로 읽지 못했어요 — 직접 캡처 사진을 올려 주세요."

def _look_source(url):
    host = (urlparse(url).hostname or "").lower()
    if "pinterest." in host or host == "pin.it" or host.endswith(".pin.it"):
        return "Pinterest"
    if "youtube.com" in host or "youtu.be" in host:
        return "YouTube"
    if "instagram.com" in host:
        return "Instagram"
    if "lookbook.nu" in host:
        return "Lookbook"
    if host.startswith("www."):
        host = host[4:]
    return host


def _look_get(url):
    """참고 룩 페이지를 사람 브라우저처럼 받아 온다 — 최종 도착 주소까지 돌려준다(pin.it 짧은 링크 해소)."""
    resp = requests.get(
        url,
        headers={
            "User-Agent": DESKTOP_UA,
            "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.8",
            "Accept": "text/html,application/xhtml+xml",
            "Referer": "https://www.google.com/",
        },
        timeout=max(TIMEOUT, 8),
        allow_redirects=True,
    )
    if resp.status_code != 200:
        raise requests.RequestException("http %s" % resp.status_code)
    if not resp.encoding or resp.encoding.lower() in ("iso-8859-1", "ascii"):
        resp.encoding = resp.apparent_encoding or "utf-8"
    return resp.text, (resp.url or url)


def _parse_look(url):
    """참고 룩 링크에서 대표 사진·제목·출처를 읽는다.
    YouTube 는 페이지가 막혀도 공식 oEmbed(제목·썸네일)를 먼저 쓰고,
    Pinterest·일반 룩북은 og:image·og:title(없으면 JSON-LD 이미지·핀 대표 이미지)을 읽는다."""
    src = _look_source(url)
    out = {"title": "", "photo": "", "url": url, "source": src}
    if src == "YouTube":
        oe = _yt_oembed(url) or {}
        out["title"] = str(oe.get("title") or "")[:80]
        out["photo"] = str(oe.get("photo") or "")
        if not out["title"] and not out["photo"]:
            try:
                html, final_url = _look_get(url)
                meta = _meta_map(html)
                t = meta.get("og:title") or meta.get("twitter:title") or ""
                out["title"] = re.sub(r"\s*[-|]\s*YouTube\s*$", "", t).strip()[:80]
                out["photo"] = meta.get("og:image") or meta.get("twitter:image") or ""
                out["url"] = final_url
            except Exception:
                pass
        return out
    try:
        html, final_url = _look_get(url)
    except Exception:
        return out
    out["url"] = final_url or url
    meta = _meta_map(html)
    title = (meta.get("og:title") or meta.get("twitter:title") or "").strip()
    if not title:
        m = re.search(r"<title[^>]*>(.*?)</title>", html, re.S | re.I)
        if m:
            title = _clean(m.group(1))
    title = re.sub(r"\s*[-|•]\s*Pinterest\s*$", "", title, flags=re.I).strip()
    out["title"] = title[:80]
    photo = meta.get("og:image") or meta.get("og:image:secure_url") or meta.get("twitter:image") or ""
    if not photo:
        for n in _ld_nodes(html):
            img = n.get("image") if isinstance(n, dict) else None
            if isinstance(img, list) and img:
                img = img[0]
            if isinstance(img, dict):
                img = img.get("url") or img.get("contentUrl")
            if isinstance(img, str) and img.startswith("http"):
                photo = img
                break
    if not photo and src == "Pinterest":
        # 핀 페이지 안에 섞인 i.pinimg 주소 — 파일 확장자까지 정확히 끊고, 목록용 크기(736x·564x)를 먼저 쓴다
        cands = re.findall(r"https://i\.pinimg\.com/(?:originals|736x|564x|474x)/[A-Za-z0-9/_.-]+\.(?:jpg|jpeg|png|webp)", html)
        cands = list(dict.fromkeys(cands))
        def _rank(u):
            return 0 if "/736x/" in u else (1 if "/564x/" in u else (2 if "/474x/" in u else 3))
        if cands:
            photo = sorted(cands, key=_rank)[0]
    out["photo"] = photo
    return out


@app.get("/api/parse-look-url")
def parse_look_url():
    url = _safe_url(request.args.get("url"))
    if not url:
        return jsonify(ok=False, note="주소를 확인해 주세요 (http/https)"), 400
    src = _look_source(url)
    try:
        data = _parse_look(url)
    except Exception:
        data = {"title": "", "photo": "", "url": url, "source": src}
    if not data.get("title") and not data.get("photo"):
        return jsonify(ok=False, source=data.get("source") or src, url=data.get("url") or url, note=LOOK_FALLBACK_NOTE)
    if not data.get("title"):
        data["title"] = "%s 참고 룩" % (data.get("source") or src)
    raw_photo = data.get("photo") or ""
    photo = _photo_as_data(raw_photo, referer=data.get("url") or url) or raw_photo
    data["photo"] = photo
    data["ok"] = True
    if photo.startswith("data:"):
        data["note"] = ""
    elif photo:
        data["note"] = "사진은 링크 주소 그대로 담았어요 — 안 보이면 캡처 사진을 올려 주세요."
    else:
        data["note"] = "대표 사진은 없어 링크만 담았어요 — 캡처 사진을 올려 주세요."
    return jsonify(**data)


# ---------------------------------------------------------------- 오늘 서울 날씨
# Open-Meteo(무료·무키)에서 서울 현재 기온·체감·날씨 코드를 가져와 30분 동안 캐시한다.
WEATHER_TTL = 30 * 60
WEATHER_CACHE = {"ts": 0.0, "data": None}
WEATHER_URL = (
    "https://api.open-meteo.com/v1/forecast"
    "?latitude=37.5665&longitude=126.9780"
    "&current=temperature_2m,apparent_temperature,precipitation,rain,snowfall,weather_code,is_day"
    "&timezone=Asia%2FSeoul"
)


def _weather_info(code, temp=0.0, precip=0.0, snow=0.0, rain=0.0):
    """WMO weather_code → (kind, label). kind: clear | cloudy | rain | snow"""
    code = int(code or 0)
    if code in (71, 73, 75, 77, 85, 86) or (float(snow or 0) > 0 and code in (0, 1, 2, 3, 45, 48, 51, 53, 55, 61, 63, 65, 80, 81, 82)):
        label = "눈"
        if code in (85, 86):
            label = "소나기 눈"
        return "snow", label
    if code in (51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 80, 81, 82, 95, 96, 99) or (float(precip or 0) > 0 and code >= 51) or (float(rain or 0) > 0):
        if code in (95, 96, 99):
            return "rain", "뇌우"
        if code in (80, 81, 82):
            return "rain", "소나기"
        return "rain", "비"
    if code in (2, 3, 45, 48):
        return "cloudy", ("안개" if code in (45, 48) else "흐림")
    if code == 0:
        return "clear", "맑음"
    return "clear", "대체로 맑음"


# wttr.in(WorldWeatherOnline 코드) → 종류/라벨. Open-Meteo가 막힐 때(429 등) 두 번째 경로.
WW_SNOW = {179, 182, 227, 230, 317, 320, 323, 326, 329, 332, 335, 338, 362, 365, 368, 371, 374, 377, 392, 395}
WW_RAIN = {176, 185, 200, 263, 266, 281, 284, 293, 296, 299, 302, 305, 308, 311, 314, 350, 353, 356, 359, 386, 389}
WW_CLOUD = {119, 122, 143, 248, 260}


def _weather_from_openmeteo():
    r = requests.get(WEATHER_URL, timeout=TIMEOUT, headers={"User-Agent": UA})
    r.raise_for_status()
    cur = (r.json() or {}).get("current") or {}
    temp = float(cur.get("temperature_2m"))
    feels = cur.get("apparent_temperature")
    feels = float(feels) if feels is not None else temp
    code = int(cur.get("weather_code") or 0)
    precip = float(cur.get("precipitation") or 0)
    rain = float(cur.get("rain") or 0)
    snow = float(cur.get("snowfall") or 0)
    kind, label = _weather_info(code, temp, precip, snow, rain)
    return {
        "ok": True, "city": "서울", "temp": round(temp, 1), "feels": round(feels, 1),
        "code": code, "kind": kind, "label": label, "isDay": bool(cur.get("is_day")),
        "at": cur.get("time") or "", "source": "open-meteo",
    }


def _weather_from_wttr():
    r = requests.get("https://wttr.in/Seoul?format=j1", timeout=TIMEOUT, headers={"User-Agent": UA})
    r.raise_for_status()
    cur = ((r.json() or {}).get("current_condition") or [{}])[0]
    temp = float(cur.get("temp_C"))
    feels = cur.get("FeelsLikeC")
    feels = float(feels) if feels not in (None, "") else temp
    code = int(cur.get("weatherCode") or 113)
    if code in WW_SNOW:
        kind, label = "snow", "눈"
    elif code in WW_RAIN:
        kind, label = "rain", ("뇌우" if code in (200, 386, 389) else "비")
    elif code in WW_CLOUD:
        kind, label = "cloudy", ("안개" if code in (143, 248, 260) else "흐림")
    elif code == 116:
        kind, label = "clear", "대체로 맑음"
    else:
        kind, label = "clear", "맑음"
    return {
        "ok": True, "city": "서울", "temp": round(temp, 1), "feels": round(feels, 1),
        "code": code, "kind": kind, "label": label, "isDay": False,
        "at": cur.get("observation_time") or "", "source": "wttr.in",
    }


@app.get("/api/weather")
def weather():
    now = time.time()
    cached = WEATHER_CACHE.get("data")
    if cached and (now - WEATHER_CACHE.get("ts", 0.0)) < WEATHER_TTL:
        out = dict(cached)
        out["cached"] = True
        return jsonify(**out)
    data, err = None, ""
    for fetch in (_weather_from_openmeteo, _weather_from_wttr):
        try:
            data = fetch()
            break
        except Exception as e:  # noqa: BLE001 — 한 경로가 막히면 다음 경로로
            err = str(e)[:120]
    if data:
        data["fetchedAt"] = int(now)
        data["cached"] = False
        WEATHER_CACHE["ts"] = now
        WEATHER_CACHE["data"] = data
        return jsonify(**data)
    if cached:
        out = dict(cached)
        out["cached"] = True
        out["stale"] = True
        return jsonify(**out)
    return jsonify(ok=False, city="서울", note="날씨를 불러오지 못했어요", error=err), 200


# ---------------------------------------------------------------- static files
STATIC_DIRS = {"bgm", "assets"}
STATIC_EXT = {
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg", ".ico",
    ".mp3", ".m4a", ".ogg", ".webmanifest", ".css", ".js", ".txt", ".json",
    ".woff", ".woff2", ".ttf",
}


@app.get("/<path:filename>")
def static_files(filename):
    """index.html 이 상대경로로 부르는 정적 파일(bgm/…, *.png, *.jpg, manifest)을 서빙한다.

    gunicorn 으로 띄우면 Flask 기본 static(/static/) 만 열리므로, 화면에 필요한
    그림·음악·매니페스트를 같은 폴더에서 직접 내려준다.
    """
    parts = filename.replace("\\", "/").split("/")
    if filename.startswith("api/") or ".." in parts or "" in parts:
        abort(404)
    ext = os.path.splitext(filename)[1].lower()
    if "/" in filename and parts[0] not in STATIC_DIRS:
        abort(404)
    if ext not in STATIC_EXT:
        abort(404)
    if not os.path.isfile(os.path.join(HERE, filename)):
        abort(404)

    resp = send_from_directory(HERE, filename, conditional=True)
    if ext == ".webmanifest":
        resp.headers["Content-Type"] = "application/manifest+json"
    if ext in (".mp3", ".m4a", ".ogg", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg", ".ico"):
        resp.headers["Cache-Control"] = "public, max-age=604800"
    else:
        resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.get("/")
def index():
    resp = send_from_directory(HERE, "index.html")
    resp.headers["Cache-Control"] = "no-cache"
    return resp


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8000)))
