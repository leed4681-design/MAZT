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
MAX_BOOKS = 6
MAX_SONGS = 6
MAX_MOVIES = 6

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
    return host == "kakaocdn.net" or host.endswith(".kakaocdn.net")


def _fetch_image(url, max_bytes=MAX_SOURCE, referer="https://www.aladin.co.kr/"):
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

    key = _key("search", "book", q.lower())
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

    key = _key("search", "song", q.lower())
    payload = _cache_read("search", key, SEARCH_TTL)
    if payload:
        return jsonify(songs=payload.get("songs", []), query=q, cached=True)

    try:
        resp = requests.get(
            ITUNES_SEARCH,
            params={"term": q, "entity": "song", "country": "us", "limit": 8},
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

    key = _key("search", "movie4", q.lower())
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


def _download_cover(url):
    for candidate in _cover_variants(url):
        blob = _fetch_image(candidate, MAX_COVER)
        if blob:
            return blob
    return None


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
        blob = _download_cover(url)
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


# ---------------------------------------------------------------- static files
STATIC_DIRS = {"bgm"}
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
