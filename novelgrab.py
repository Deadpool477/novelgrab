#!/usr/bin/env python3
"""NovelGrab - paste a chapter URL, it follows chapters (TOC or Next links) and saves every page.
Run:  python novelgrab_fixed.py      (opens http://127.0.0.1:8765 in your browser)
Recommended (Cloudflare & manga sites):  pip install curl_cffi
Make an exe:  pip install pyinstaller && pyinstaller --onefile novelgrab_fixed.py
"""
import re, os, json, time, gzip, zlib, base64, zipfile, io, threading, webbrowser
from html import unescape, escape
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse, urlunparse, parse_qsl, urlencode, quote, unquote
from urllib.request import Request, urlopen
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from concurrent.futures import ThreadPoolExecutor

try:
    from curl_cffi import requests as cr
except Exception:
    cr = None

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
ROOT = os.path.join(os.getcwd(), "downloads")
S = {
    "running": False, "paused": False, "stop": False, "items": [], "log": [],
    "dir": "", "start_url": "", "cookie": "", "ua": "", "job_id": 0,
}
lock = threading.Lock()
pause_ev = threading.Event()
pause_ev.set()  # set = running, clear = paused
_tls = threading.local()


def log(m):
    with lock:
        S["log"] = (S["log"] + [time.strftime("%H:%M:%S  ") + m])[-300:]


def wait_if_paused():
    while not pause_ev.is_set() and not S["stop"]:
        time.sleep(0.2)


# ---------------------------------------------------------------- network (persistent curl_cffi session + CF detection)
def _session():
    if not cr:
        return None
    jid = S["job_id"]
    if getattr(_tls, "sess", None) is None or getattr(_tls, "jid", -1) != jid:
        _tls.sess = cr.Session(impersonate="chrome")
        _tls.jid = jid
    return _tls.sess


CF_SIG_RX = re.compile(
    r"<title>\s*(?:Just a moment|Attention Required!?\s*\|\s*Cloudflare|Please Wait\.\.\.)|"
    r"cf-browser-verification|/cdn-cgi/challenge-platform|Enable JavaScript and cookies to continue",
    re.I,
)


def is_cf_block(b, status=200):
    if status in (403, 503):
        head = (b or b"")[:16384].decode("latin1", "ignore")
        if "cloudflare" in head.lower() or CF_SIG_RX.search(head):
            return True
    if b and len(b) < 40000:
        head = b[:16384].decode("latin1", "ignore")
        if CF_SIG_RX.search(head):
            return True
    return False


def fetch(url, referer=None, tries=3, accept=None, timeout=30, post=False, ajax=False, img=False):
    h = {
        "Accept": accept or "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8,zh;q=0.7",
    }
    if referer:
        h["Referer"] = referer
    if ajax:
        o = urlparse(referer or url)
        h["X-Requested-With"] = "XMLHttpRequest"
        h["Origin"] = "%s://%s" % (o.scheme, o.netloc)
    if img:
        h["Sec-Fetch-Dest"] = "image"
        h["Sec-Fetch-Mode"] = "no-cors"
    if S["cookie"]:
        h["Cookie"] = S["cookie"]
    # Only override User-Agent if user supplied one or curl_cffi is unavailable;
    # otherwise let curl_cffi send the exact UA matching its Chrome TLS fingerprint.
    if S["ua"]:
        h["User-Agent"] = S["ua"]
    elif not cr:
        h["User-Agent"] = UA

    err = None
    for i in range(tries):
        wait_if_paused()
        if S["stop"]:
            raise IOError("stopped")
        try:
            sess = _session()
            if sess is not None:
                r = (sess.post if post else sess.get)(url, headers=h, timeout=timeout, allow_redirects=True)
                if is_cf_block(r.content, r.status_code):
                    raise IOError("Cloudflare challenge (HTTP %d) — paste browser Cookie/UA in Advanced Options" % r.status_code)
                if r.status_code >= 400:
                    raise IOError("HTTP %d" % r.status_code)
                return r.content, str(r.url), r.headers.get("content-type", "")
            req_h = {**h, "Accept-Encoding": "gzip, deflate"}
            with urlopen(Request(url, data=b"" if post else None, method="POST" if post else "GET", headers=req_h), timeout=timeout) as r:
                b, enc = r.read(), r.headers.get("Content-Encoding", "")
                if enc == "gzip":
                    b = gzip.decompress(b)
                elif enc == "deflate":
                    try:
                        b = zlib.decompress(b)
                    except zlib.error:
                        b = zlib.decompress(b, -15)
                if is_cf_block(b, getattr(r, "status", 200)):
                    raise IOError("Cloudflare block — install curl_cffi (pip install curl_cffi) or paste browser Cookie")
                return b, r.geturl(), r.headers.get("Content-Type", "")
        except Exception as e:
            err = e
            msg = str(e)
            if "Cloudflare" in msg or getattr(e, "code", 0) in (403, 404, 410) or "HTTP 40" in msg:
                if getattr(e, "code", 0) == 403 and not cr:
                    err = IOError("HTTP 403 (blocked) — run 'pip install curl_cffi' or paste browser Cookie")
                break
            time.sleep(1 + i)
    raise err


# ---------------------------------------------------------------- smart encoding decoder
def norm_charset(cs):
    if not cs:
        return None
    c = re.sub(r"[^a-z0-9_-]", "", cs.strip().lower())
    if re.match(r"^(gb2312|gb_?2312|gbk|x-?gbk|cp936|ms936|chinese|csgb2312|gb18030)$", c):
        return "gb18030"
    if re.match(r"^(big5|big5-?hkscs|cp950|x-?big5)$", c):
        return "big5hkscs"
    if re.match(r"^(shift_?jis|sjis|x-?sjis|ms932|cp932|windows-?31j)$", c):
        return "cp932"
    if re.match(r"^(euc-?kr|ks_c_5601|cp949|uhc)$", c):
        return "cp949"
    if re.match(r"^(euc-?jp|x-?euc-?jp)$", c):
        return "euc_jp"
    if re.match(r"^(utf-?8|utf8)$", c):
        return "utf-8"
    if re.match(r"^(iso-?8859-?1|latin1|windows-?1252|cp1252)$", c):
        return "cp1252"
    return c


def score_text(t):
    if not t:
        return -10**9
    sample = t[:30000]
    repl = sample.count("\ufffd")
    ctrl = sum(1 for ch in sample if (ord(ch) < 9 or (13 < ord(ch) < 32) or 0x80 <= ord(ch) <= 0x9F))
    cjk = sum(1 for ch in sample if 0x4E00 <= ord(ch) <= 0x9FFF or 0x3400 <= ord(ch) <= 0x4DBF)
    punct = sum(1 for ch in sample if 0x3000 <= ord(ch) <= 0x303F or 0xFF00 <= ord(ch) <= 0xFFEF)
    pua = sum(1 for ch in sample if 0xE000 <= ord(ch) <= 0xF8FF)
    low = sample.lower()
    hits = (50 if any(k in low for k in ("<html", "<body", "<div", "<title")) else 0) + \
           (80 if any(k in low for k in ("下一", "目录", "章节", "chapter")) else 0)
    return cjk * 3 + punct * 4 + hits - repl * 90 - ctrl * 30 - pua * 25


def decode(b, ct=""):
    if not b:
        return ""
    if b.startswith(b"\xef\xbb\xbf"):
        return b.decode("utf-8-sig", "replace")
    if b.startswith((b"\xff\xfe", b"\xfe\xff")):
        return b.decode("utf-16", "replace")

    m = re.search(r"charset\s*=\s*[\"']?([\w-]+)", ct or "", re.I)
    hcs = norm_charset(m.group(1)) if m else None
    head = b[:8192].decode("latin1")
    mm = re.search(r"<meta[^>]+charset\s*=\s*[\"']?\s*([\w-]+)", head, re.I) or \
         re.search(r"<meta[^>]+content\s*=\s*[\"'][^\"']*charset\s*=\s*([\w-]+)", head, re.I)
    mcs = norm_charset(mm.group(1)) if mm else None

    if all(x < 128 for x in b[:65536]):
        return b.decode("utf-8", "replace")

    try:
        ut = b.decode("utf-8")
        if mcs != "gb18030" and hcs != "gb18030":
            return ut
        if score_text(ut) > 0:
            return ut
    except UnicodeDecodeError:
        pass

    cands = []
    for c in (mcs, hcs, "gb18030", "big5hkscs", "cp932", "cp949", "cp1252", "utf-8"):
        if c and c not in cands:
            cands.append(c)

    best_txt, best_sc = "", -10**9
    for c in cands:
        try:
            txt = b.decode(c, "replace")
            sc = score_text(txt) + (25 if c == mcs else 0) + (15 if c == hcs else 0)
            if sc > best_sc:
                best_txt, best_sc = txt, sc
        except Exception:
            pass
    return best_txt or b.decode("utf-8", "replace")


def detect_lang(text):
    sample = (text or "")[:6000]
    cjk = sum(1 for ch in sample if 0x4E00 <= ord(ch) <= 0x9FFF or 0x3400 <= ord(ch) <= 0x4DBF)
    kana = sum(1 for ch in sample if 0x3040 <= ord(ch) <= 0x30FF)
    hangul = sum(1 for ch in sample if 0xAC00 <= ord(ch) <= 0xD7AF)
    cyr = sum(1 for ch in sample if 0x0400 <= ord(ch) <= 0x04FF)
    if kana >= 15:
        return "ja"
    if hangul >= 15:
        return "ko"
    if cjk >= 25:
        return "zh-CN"
    if cyr >= 25:
        return "ru"
    return "en"


# ---------------------------------------------------------------- built-in Google Translate
def translate_chunk(text, src="auto", tgt="en"):
    if not text or not text.strip():
        return text
    url = "https://translate.googleapis.com/translate_a/single?client=gtx&sl=%s&tl=%s&dt=t&q=%s" % (
        quote(src or "auto"), quote(tgt), quote(text))
    for i in range(3):
        wait_if_paused()
        if S["stop"]:
            return text
        try:
            b, _, _ = fetch(url, tries=1, accept="application/json,*/*", timeout=20)
            data = json.loads(b.decode("utf-8", "replace"))
            if isinstance(data, list) and data and isinstance(data[0], list):
                return "".join(part[0] for part in data[0] if isinstance(part, list) and part and part[0])
        except Exception:
            time.sleep(1.0 + i)
    return text


def translate_paragraphs(paras, src="auto", tgt="en"):
    out, batch, blen = [], [], 0

    def flush():
        nonlocal batch, blen
        if not batch:
            return
        joined = "\n\n".join(batch)
        res = translate_chunk(joined, src, tgt)
        parts = [x.strip() for x in re.split(r"\n{2,}", res) if x.strip()]
        if len(parts) == len(batch):
            out.extend(parts)
        else:
            lines = [x.strip() for x in res.splitlines() if x.strip()]
            out.extend(lines if lines else [res])
        batch, blen = [], 0
        time.sleep(0.15)

    for p in paras:
        if blen + len(p) + 2 > 1400 and batch:
            flush()
        if len(p) > 1500:
            chunks = re.findall(r"[^。！？.!?\n]+[。！？.!?\n]*", p) or [p]
            sub = ""
            for c in chunks:
                if len(sub) + len(c) > 1400 and sub:
                    batch.append(sub)
                    flush()
                    sub = ""
                sub += c
            if sub:
                batch.append(sub)
                flush()
        else:
            batch.append(p)
            blen += len(p) + 2
    flush()
    return out


def translate_html_text(html, src="auto", tgt="en"):
    parts = re.split(r"(<(?:style|script)\b[^>]*>.*?</(?:style|script)>|<[^>]+>)", html, flags=re.I | re.S)
    text_slots = []
    for idx, tok in enumerate(parts):
        if idx % 2 == 0:
            cleaned = unescape(tok).strip()
            if len(cleaned) >= 2 and re.search(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af\u0400-\u04ffA-Za-z]", cleaned):
                text_slots.append((idx, cleaned))
    if not text_slots:
        return html

    batch_idx, batch_txt, blen = [], [], 0

    def flush():
        nonlocal batch_idx, batch_txt, blen
        if not batch_txt:
            return
        res = translate_chunk("\n\n".join(batch_txt), src, tgt)
        tr_parts = [x.strip() for x in re.split(r"\n{2,}", res) if x.strip()]
        if len(tr_parts) == len(batch_idx):
            for slot_i, tr_t in zip(batch_idx, tr_parts):
                parts[slot_i] = " " + escape(tr_t) + " "
        else:
            for slot_i, orig_t in zip(batch_idx, batch_txt):
                parts[slot_i] = " " + escape(translate_chunk(orig_t, src, tgt)) + " "
        batch_idx, batch_txt, blen = [], [], 0
        time.sleep(0.15)

    for slot_i, txt in text_slots:
        if S["stop"]:
            break
        if blen + len(txt) + 2 > 1300 and batch_txt:
            flush()
        if len(txt) > 1400:
            parts[slot_i] = " " + escape(" ".join(translate_paragraphs([txt], src, tgt))) + " "
        else:
            batch_idx.append(slot_i)
            batch_txt.append(txt)
            blen += len(txt) + 2
    flush()
    return "".join(parts)


# ---------------------------------------------------------------- next-link & TOC detection
def norm(u):
    p = urlparse(u)
    q = [(k, v) for k, v in parse_qsl(p.query) if not k.lower().startswith("utm_") and k.lower() not in ("fbclid", "gclid")]
    return urlunparse((p.scheme.lower(), p.netloc.lower(), p.path.rstrip("/") or "/", "", urlencode(q), ""))


def host(u):
    h = urlparse(u).netloc.lower()
    return h[4:] if h.startswith("www.") else h


def same_folder(u1, u2):
    p1, p2 = urlparse(u1), urlparse(u2)
    if host(u1) != host(u2):
        return False
    d1, d2 = re.sub(r"[^/]*/?$", "", p1.path.rstrip("/")), re.sub(r"[^/]*/?$", "", p2.path.rstrip("/"))
    return d1 == d2 and d1 != "/" and d1 != ""


RX = [
    re.compile(r"(?<![a-z])(?:chapter|chap|ch|episode|ep|eps|cap|capitulo|c)[-_/. ]?(\d+)", re.I),
    re.compile(r"[-_/](\d+)(?:[._-]\d+)?(?:\.html?|\.php|\.aspx?)?/?$", re.I),
]


def chap(path):
    """-> (path_prefix_before_number, number, path_suffix_after_number) or None"""
    for rx in RX:
        ms = list(rx.finditer(path))
        if ms:
            m = ms[-1]
            return path[:m.start(1)], int(m.group(1)), path[m.end(1):]


def chap_key(c):
    if not c:
        return None
    m = re.match(r"^[._-](\d+)", c[2] or "")
    return (c[1], int(m.group(1)) if m else 0)


def is_index_url(u):
    p = urlparse(u).path.lower()
    # CRITICAL FIX: trailing slash URLs like /manga/foo/chapter-576/ are chapters, NOT index pages!
    if chap(p):
        return False
    return bool(
        re.search(r"/(?:index|toc|contents?|list|catalog|menu)(?:\.html?|\.php)?/?$", p)
        or p.endswith("/")
        or p.startswith("/bookinfo/")
    )


NEXT_T = re.compile(r"下一[章页頁回节節话話]|下[章页頁]|后一[章页頁]|次へ|次の[話章ページ]|다음\s*화?|\bnext\b|nxt|siguiente|suivant|weiter|pr[oó]ximo|[›»→▶➡❯]|>>", re.I)
PREV_T = re.compile(r"上一[章页頁回节節话話]|上[章页頁]|前一[章页頁]|前へ|前の[話章ページ]|이전|\bprev\b|previous|anterior|pr[eé]c[eé]dent|\bback\b|[‹«←◀]|<<", re.I)
TOC_T = re.compile(r"目录|目錄|章节目录|章節目錄|返回目录|返回目錄|返回书目|返回書目|书目|書目|章节列表|章節列表|全部章节|书页|書頁|目次|목록|목차|chapter\s*list|all\s*chapters|table\s*of\s*contents|\bindex\b|\btoc\b|contents|novel\s*info|manga\s*info|series|details?\b|catalog", re.I)
# Underscore-safe attribute matchers (handles Madara's `next_page` / `prev_page`!)
NEXT_ATTR_RX = re.compile(r"(?:^|[\s_-])(?:next|nxt)(?:[\s_-]|$)|next[-_]?page|next[-_]?chap|xiayizhang", re.I)
PREV_ATTR_RX = re.compile(r"(?:^|[\s_-])prev(?:ious)?(?:[\s_-]|$)|prev[-_]?page|prev[-_]?chap|disabled", re.I)

JS_NEXT_RX = re.compile(r"""(?:var|let|const)?\s*["']?(?:next[_-]?(?:page|chapter|chap|url|link)|nextpage|nexturl|url_next|chapter_next)["']?\s*[:=]\s*["']([^"'\r\n]{1,300})["']""", re.I)
JS_PREV_RX = re.compile(r"""(?:var|let|const)?\s*["']?(?:prev(?:iew)?[_-]?(?:page|chapter|chap|url|link)|prevpage|url_prev)["']?\s*[:=]\s*["']([^"'\r\n]{1,300})["']""", re.I)
JS_IDX_RX = re.compile(r"""(?:var|let|const)?\s*["']?(?:index[_-]?(?:page|url|link)|indexpage|book[_-]?url|toc[_-]?url|url_index|chapter_list)["']?\s*[:=]\s*["']([^"'\r\n]{1,300})["']""", re.I)


class P(HTMLParser):
    def __init__(s):
        super().__init__()
        s.links, s.cur, s.rel, s.scripts, s.ins = [], None, None, [], False

    def handle_starttag(s, t, a):
        a = dict(a)
        if t == "a" and a.get("href"):
            s.cur = [a, ""]
        elif t == "option":
            hv = a.get("data-redirect") or a.get("data-href") or a.get("data-url") or a.get("value")
            if hv:
                s.links.append([{"href": hv}, ""])
        elif t == "link" and "next" in (a.get("rel") or "").lower().split():
            s.rel = a.get("href")
        elif t == "script":
            s.ins = True

    def handle_endtag(s, t):
        if t == "a" and s.cur:
            s.links.append(s.cur)
            s.cur = None
        elif t == "script":
            s.ins = False

    def handle_data(s, d):
        if s.cur:
            s.cur[1] += d
        if s.ins:
            s.scripts.append(d)


def find_next(html, url, seen):
    """Ranked list of candidate next-page URLs (best first)."""
    p = P()
    try:
        p.feed(html)
    except Exception:
        pass
    cur = chap(urlparse(url).path)
    cur_k = chap_key(cur)
    cands = {}
    all_js = "\n".join(s for s in p.scripts if len(s) < 250000)
    prev_norms = {norm(urljoin(url, m.group(1).strip().replace("\\/", "/"))) for m in JS_PREV_RX.finditer(all_js)}

    def add(h, s, explicit=False):
        h = (h or "").strip().replace("\\/", "/")
        if not h or h[0] == "#" or h.lower().startswith(("javascript", "mailto", "tel", "data:")):
            return
        u = urljoin(url, h)
        if urlparse(u).scheme not in ("http", "https") or host(u) != host(url):
            return
        k = norm(u)
        if k == norm(url) or k in seen or k in prev_norms or is_index_url(u):
            return
        c = chap(urlparse(u).path)
        ck = chap_key(c)
        if cur and c and c[0] == cur[0]:
            if c[1] == cur[1] + 1 and ck[1] == 0:
                s += 55
            elif ck > cur_k:
                s += 35 if c[1] == cur[1] else 25
            elif ck < cur_k and not explicit:
                return
            elif ck == cur_k:
                return
        elif same_folder(u, url) and explicit:
            s += 25
        if s > 0 and s > cands.get(k, (0,))[0]:
            cands[k] = (s, u)

    add(p.rel, 100, True)
    for m in JS_NEXT_RX.finditer(all_js):
        add(m.group(1), 85, True)
    for a, txt in p.links:
        attrs = " ".join(str(a.get(k, "")) for k in ("class", "id", "title", "aria-label", "rel"))
        txt = " ".join(txt.split())[:35]
        if PREV_T.search(txt) or PREV_ATTR_RX.search(attrs):
            continue
        if TOC_T.search(txt) and not NEXT_T.search(txt):
            continue
        if "next" in (a.get("rel") or "").lower().split():
            add(a["href"], 100, True)
        elif NEXT_T.search(txt):
            add(a["href"], 80, True)
        elif NEXT_ATTR_RX.search(attrs):
            add(a["href"], 65, True)
        else:
            add(a["href"], 0, False)

    out = [u for _, u in sorted(cands.values(), reverse=True)][:3]
    probe = None
    if cur and not out:
        b = urlparse(url)
        probe = urlunparse((b.scheme, b.netloc, cur[0] + str(cur[1] + 1) + cur[2], "", "", ""))
    return out, probe, p


# ---------------------------------------------------------------- manga & novel image extraction
IMG = re.compile(r"<img\b[^>]*>", re.I)
ATTR = re.compile(r"""([\w:-]+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""")
LAZY = (
    "data-src", "data-lazy-src", "data-original", "data-full-url", "data-cfsrc",
    "data-lazy", "data-url", "data-echo", "data-img", "data-sv1", "data-sv2", "src",
)
EXT = re.compile(r"\.(?:jpe?g|png|webp|avif|gif)(?:[?#]|$)", re.I)
PLACEHOLDER_IMG_RX = re.compile(
    r"(?:^data:|^about:|^javascript:|/(?:loading|loader|spinner|blank|placeholder|lazy|pixel|spacer|transparent|1x1)\.(?:gif|png|svg|webp|jpe?g)(?:[?#]|$))",
    re.I,
)
ARR_GEN = re.compile(r"""\[\s*(?:(?:"[^"]*"|'[^']*')\s*,\s*)+(?:"[^"]*"|'[^']*')\s*,?\s*\]""")
ARR_NAMED = re.compile(
    r"""(?:slides_p_path|chapter_preloaded_images|chapter_images|img_list|image_list|pages|images)\s*[:=]\s*(\[\s*(?:(?:"[^"]*"|'[^']*')\s*,\s*)*(?:"[^"]*"|'[^']*')\s*,?\s*\])""",
    re.I,
)
OBJ_NAMED = re.compile(
    r"""(?:chapter_preloaded_images|slides_p_path|chapter_images|images)\s*[:=]\s*(\{[^{}]{10,500000}\})""",
    re.I,
)
QSTR = re.compile(r"""["']([^"'\r\n]+)["']""")
IMGPOOL = ThreadPoolExecutor(8)

READER_BOX_RX = re.compile(
    r"(?:^|[\s_-])(?:reading[-_]?content|read[-_]?content|reading[-_]?detail|readerarea|chapter[-_]?content|"
    r"chapter[-_]?images?|chapter[-_]?img|page[-_]?break|container[-_]?chapter[-_]?reader|vung[-_]?doc|"
    r"comic[-_]?content|manga[-_]?reader|image[-_]?vertical)(?:[\s_-]|$)",
    re.I,
)
BOX_TAGS = {"div", "section", "article", "main", "figure", "ul", "ol"}
JUNK_IMG_RX = re.compile(
    r"gravatar|avatar|logo|banner|favicon|emoji|sprite|pixel|doubleclick|googlesyndication|pubadx|"
    r"infolinks|adserver|/ads?/|\bad[sx]?[-_.]|disquscdn|wp-emoji|loading\.gif",
    re.I,
)

NOISE_LINE_RX = re.compile(
    r"^(?:温馨提示[:：]|按[←→]|按回车|记住本站|一秒记住|请收藏本站|飘天文学|www\.piaotia|piaotia\.com|章节报错|加入书签|投票推荐|上一[章页]|下一[章页]|返回书目|返回目录|目录|本章未完|天才一秒|无弹窗|手机用户请浏览|推荐阅读[:：]|热门小说[:：]|求推荐票|求月票)$",
    re.I,
)


def clean_url_val(v):
    v = unescape(v or "").strip()
    if not v or PLACEHOLDER_IMG_RX.search(v):
        return None
    return v


def imgurl_from_dict(a, base):
    s = next((clean_url_val(a.get(k)) for k in LAZY if clean_url_val(a.get(k))), None)
    if not s:
        s = next((clean_url_val(v) for k, v in a.items()
                  if k not in ("alt", "class", "id", "style") and "srcset" not in k
                  and clean_url_val(v) and EXT.search(v) and re.fullmatch(r"\S+", v.strip())), None)
    if not s:
        ss = a.get("srcset") or a.get("data-srcset") or a.get("data-lazy-srcset")
        if ss:
            cand = ss.split(",")[-1].strip().split()[0]
            s = clean_url_val(cand)
    return urljoin(base, s) if s else None


def imgurl(tag, base):
    a = {k.lower(): (x or y or z).strip() for k, x, y, z in ATTR.findall(tag)}
    return a, imgurl_from_dict(a, base)


def try_decode_js_img(raw_s, base, require_ext=False):
    s = (raw_s or "").strip().replace("\\/", "/").replace("\\u002F", "/").replace("\\u002f", "/")
    if not s:
        return None
    # 1. Plain URL
    if re.match(r"^(?:https?:)?//\S+", s, re.I) or (s.startswith("/") and not s.startswith("//") and EXT.search(s)):
        if (not require_ext or EXT.search(s)) and not JUNK_IMG_RX.search(s):
            return urljoin(base, s)
    # 2. Base64-encoded URL (used by manga18.club `slides_p_path`, hanman18, etc.)
    if 12 <= len(s) <= 2000 and re.fullmatch(r"[A-Za-z0-9+/=_-]+", s):
        try:
            b64 = s.replace("-", "+").replace("_", "/")
            b64 += "=" * (-len(b64) % 4)
            dec = base64.b64decode(b64).decode("utf-8").strip()
            if dec and not any(ord(c) < 32 or ord(c) == 127 for c in dec):
                if (re.match(r"^(?:https?:)?//\S+", dec, re.I) or (dec.startswith("/") and EXT.search(dec))) and not JUNK_IMG_RX.search(dec):
                    return urljoin(base, dec)
        except Exception:
            pass
    return None


def extract_script_images(scripts, base):
    """Extracts chapter image lists hidden in JS arrays/objects (plain URLs OR base64 like manga18.club)."""
    found, seen = [], set()

    def add_list(items, require_ext=False, min_count=1):
        urls = []
        for x in items:
            u = try_decode_js_img(x, base, require_ext=require_ext)
            if u:
                urls.append(u)
        if len(urls) >= min_count and (min_count == 1 or len(urls) >= 0.7 * max(1, len(items))):
            for u in urls:
                if u not in seen:
                    seen.add(u)
                    found.append(u)

    for blk in scripts:
        if len(blk) > 3000000:
            continue
        # Priority 1: Named manga arrays (e.g. `var slides_p_path = [...]`, `chapter_preloaded_images = [...]`)
        for m in ARR_NAMED.finditer(blk):
            add_list(QSTR.findall(m.group(1)), require_ext=False, min_count=1)
        # Priority 2: Named manga JSON objects (e.g. `chapter_preloaded_images = {"0": "https://..."}`)
        for m in OBJ_NAMED.finditer(blk):
            raw_obj = m.group(1)
            vals = re.findall(r""":\s*["']([^"'\r\n]+)["']""", raw_obj)
            add_list(vals, require_ext=False, min_count=1)
        # Priority 3: Anonymous JS string arrays (either plain image URLs or base64-encoded image URLs)
        if not found:
            for m in ARR_GEN.finditer(blk):
                items = QSTR.findall(m.group(0))
                if len(items) >= 3:
                    add_list(items, require_ext=True, min_count=3)
    return found


class ReaderImgParser(HTMLParser):
    """Finds images inside dedicated manga/comic reader containers (e.g. Madara .reading-content)."""
    def __init__(s, base):
        super().__init__()
        s.base, s.depth, s.skip, s.imgs, s.seen, s.text_len = base, 0, 0, [], set(), 0

    def handle_starttag(s, t, attrs):
        t = t.lower()
        a = {k.lower(): (v or "").strip() for k, v in attrs}
        if t in ("script", "style", "noscript"):
            s.skip += 1
            return
        if s.depth > 0:
            if t in BOX_TAGS:
                s.depth += 1
            elif t == "img":
                u = imgurl_from_dict(a, s.base)
                if u and u not in s.seen and not JUNK_IMG_RX.search(u):
                    s.seen.add(u)
                    s.imgs.append(u)
        elif t in BOX_TAGS:
            ident = (a.get("class", "") + " " + a.get("id", "")).strip()
            if ident and READER_BOX_RX.search(ident):
                s.depth = 1

    def handle_endtag(s, t):
        t = t.lower()
        if t in ("script", "style", "noscript") and s.skip > 0:
            s.skip -= 1
            return
        if s.depth > 0 and t in BOX_TAGS:
            s.depth -= 1

    def handle_data(s, d):
        if s.depth > 0 and s.skip == 0:
            s.text_len += len(d.strip())


def sniff(b):
    for sig, t in ((b"\xff\xd8", "jpeg"), (b"\x89PNG", "png"), (b"GIF8", "gif")):
        if b.startswith(sig):
            return "image/" + t
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return "image/webp"
    if b[4:12] in (b"ftypavif", b"ftypavis"):
        return "image/avif"


def grab(u, ref):
    o = urlparse(ref)
    for r in (ref, "%s://%s/" % (o.scheme, o.netloc), None):
        for _ in range(2):
            wait_if_paused()
            if S["stop"]:
                return None
            try:
                b, _, ct = fetch(u, r, 1, "image/avif,image/webp,image/apng,image/*,*/*;q=0.8", 60, img=True)
                t = ct.split(";")[0].strip().lower()
                t = t if t.startswith("image/") else sniff(b)
                if t and len(b) > 100:
                    return "data:%s;base64,%s" % (t, base64.b64encode(b).decode())
            except Exception:
                pass
            time.sleep(0.5)
    return None


def slug(title, url):
    # Pure ASCII filenames prevent Windows->Android USB/MTP & ZIP extractors from corrupting links
    raw = title or urlparse(url).path.strip("/").split("/")[-1]
    s = re.sub(r"[^A-Za-z0-9\-]+", "_", raw).strip("_-")[:55]
    if not s or not re.search(r"[A-Za-z0-9]", s):
        stem = urlparse(url).path.strip("/").split("/")[-1].rsplit(".", 1)[0]
        s = re.sub(r"[^A-Za-z0-9\-]+", "_", stem).strip("_-")[:40]
    return s or "chapter"


def name_of(it):
    return "%03d_%s.html" % (it["n"], slug(it["title"], it["url"]))


NB = "display:inline-block;padding:8px 16px;border-radius:10px;background:#8B93FF;color:#0B0D1F;text-decoration:none;font:700 14px system-ui"
PHONE_TIP_JS = (
    "if(location.protocol==='content:'&&window===window.top){const d=document.createElement('div');"
    "d.style.cssText='background:#2b2310;color:#fde68a;border-bottom:1px solid #d97706;padding:10px 14px;font:600 13px/1.4 system-ui;text-align:center';"
    "d.innerHTML='Android blocks links between separate HTML files opened from File Manager. Open <b>000_FOLDER_READER.html</b> (5 KB) in this folder to read chapters one-by-one with Prev/Next.';"
    "document.body.prepend(d);}"
)
KEYS = ("<script>addEventListener('keydown',e=>{const a=document.getElementById(e.key=='ArrowRight'?'ng-n':"
        "e.key=='ArrowLeft'?'ng-p':'-');a&&location.assign(a.href)});" + PHONE_TIP_JS + "</script>")
HREF = re.compile(r"""(?<![\w-])(href\s*=\s*)("[^"]*"|'[^']*'|[^\s>]+)""", re.I)


def btn(h, t, i=""):
    if h:
        return '<a %shref="%s" style="%s">%s</a>' % ("id=%s " % i if i else "", quote(h), NB, t)
    return '<span style="%s;opacity:.35">%s</span>' % (NB, t)


def nav(P, N, top):
    return ('<div id=ngnav%s style="%sdisplay:flex;justify-content:space-between;gap:8px;padding:8px;'
            'background:#0E1021;border-bottom:1px solid rgba(255,255,255,.12);text-align:center">%s%s%s</div>') % (
        "" if top else "2", "position:sticky;top:0;z-index:99999;" if top else "",
        btn(P, "&lsaquo; Prev", top and "ng-p"), btn("index.html", "&#9776; Index"), btn(N, "Next &rsaquo;", top and "ng-n"))


def relink(html, url, nmap):
    def fix(m, anchors):
        tag, hm = m.group(0), HREF.search(m.group(0))
        if not hm:
            return tag
        h = unescape(hm.group(2).strip("\"'")).strip()
        if not h or h[0] == "#" or h.lower().startswith(("javascript", "mailto", "tel", "data:")):
            return tag
        u = urljoin(url, h)
        f = nmap.get(norm(u)) if anchors else None
        new = quote(f) if f else u
        return tag[:hm.start()] + hm.group(1) + '"%s"' % new.replace('"', "%22") + tag[hm.end():]
    html = re.sub(r"<a\b[^>]*>", lambda m: fix(m, True), html, flags=re.I)
    return re.sub(r"<link\b[^>]*>", lambda m: fix(m, False), html, flags=re.I)


def extract_clean_article(html, title, imgs_html):
    body_m = re.search(r"<body\b[^>]*>(.*)</body>", html, re.I | re.S)
    chunk = body_m.group(1) if body_m else html
    chunk = re.sub(r"<(nav|header|footer|aside|form|style|script|iframe|noscript)\b[^>]*>.*?</\1>", "", chunk, flags=re.I | re.S)
    chunk = re.sub(r"""<div\b[^>]*(?:toplink|bottomlink|bottem|con_top|page_chapter|hottext|advert|ads|comment|share|sidebar)[^>]*>.*?</div>""",
                   "", chunk, flags=re.I | re.S)
    chunk = re.sub(r"<a\b[^>]*>.*?</a>", "", chunk, flags=re.I | re.S)
    chunk = re.sub(r"<br\s*/?>", "\n", chunk, flags=re.I)
    chunk = re.sub(r"</?(?:p|div|h[1-6]|li|tr|td|blockquote)[^>]*>", "\n", chunk, flags=re.I)
    text = unescape(re.sub(r"<[^>]+>", "", chunk)).replace("\u00a0", " ").replace("\u3000", " ")
    paras = []
    for line in text.splitlines():
        s = " ".join(line.split()).strip()
        if len(s) >= 2 and not NOISE_LINE_RX.match(s):
            paras.append(s)
    if paras and title and paras[0].replace(" ", "") == title.replace(" ", ""):
        paras.pop(0)
    return paras, imgs_html


def build(html, url, mode, content_mode, translate_mode, nmap, P, N, title=""):
    scripts = re.findall(r"<script\b[^>]*>(.*?)</script>", html, re.I | re.S)
    html = re.sub(r"<noscript\b[^>]*>(.*?)</noscript>", lambda m: m.group(1) if "<img" in m.group(1).lower() else "",
                  html, flags=re.I | re.S)
    html = re.sub(r"<(script|iframe)\b.*?</\1>", "", html, flags=re.I | re.S)
    html = re.sub(r"<base\b[^>]*>", "", html, flags=re.I)
    html = re.sub(r"""<meta\b[^>]*(?:charset|http-equiv\s*=\s*["']?content-type)["']?[^>]*>""", "", html, flags=re.I)

    clean = (content_mode != "keep")
    if clean:
        html = re.sub(r"<link\b[^>]*stylesheet[^>]*>|<style\b.*?</style>", "", html, flags=re.I | re.S)

    # 1. Dedicated manga/manhwa image extraction (JS base64/plain arrays + reader containers)
    js_imgs = extract_script_images(scripts, url)
    rp = ReaderImgParser(url)
    try:
        rp.feed(html)
    except Exception:
        pass
    reader_imgs = rp.imgs

    # Merge trusted chapter images while preserving page order
    chapter_imgs = list(js_imgs) if len(js_imgs) >= len(reader_imgs) else list(reader_imgs)
    for u in (reader_imgs if len(js_imgs) >= len(reader_imgs) else js_imgs):
        if u not in chapter_imgs:
            chapter_imgs.append(u)
    trusted_imgs = set(chapter_imgs)

    # Is this a comic/manga chapter (not a text novel)?
    is_manga_chapter = (len(chapter_imgs) >= 3 and rp.text_len < 1200) or (len(js_imgs) >= 1 and rp.text_len < 800)

    # Inject JS-only images into original HTML when keeping full layout
    have = {imgurl(t, url)[1] for t in IMG.findall(html)}
    extra = [u for u in js_imgs if u not in have]
    if extra and not (is_manga_chapter and clean):
        blk = "".join('<img src="%s">' % escape(u) for u in extra)
        html = re.sub(r"</body>", lambda m: blk + "</body>", html, count=1, flags=re.I) \
            if re.search(r"</body>", html, re.I) else html + blk

    if is_manga_chapter and clean:
        # Clean manga reader mode: keep ONLY the chapter images, no sidebar thumbnails or site clutter
        todo = list(chapter_imgs) if mode != "skip" else []
        data = {}
        if mode == "embed" and todo:
            data = dict(zip(todo, IMGPOOL.map(lambda u: grab(u, url), todo)))
            for u in [u for u in todo if not data[u]]:
                if S["stop"]:
                    break
                time.sleep(1)
                data[u] = grab(u, url)
        bad = sum(1 for u in todo if mode == "embed" and not data.get(u))
        out_title = title
        imgs_html = "".join('<img src="%s" loading="lazy">' % (data.get(u) or escape(u)) for u in todo)
        body_inner = ("<h1>%s</h1>" % escape(out_title) if out_title else "") + imgs_html
        html = "<!doctype html><html><head><title>%s</title></head><body>%s</body></html>" % (escape(out_title), body_inner)
    else:
        tags = {t: imgurl(t, url) for t in set(IMG.findall(html))}
        cnt = {}
        for _, u in tags.values():
            if u and not JUNK_IMG_RX.search(u):
                d = re.sub(r"/[^/]*$", "", re.sub(r"[?#].*$", "", u))
                cnt[d] = cnt.get(d, 0) + 1
        mx = max(cnt.values(), default=0)
        keep = {d for d, c in cnt.items() if c == mx or (c >= 3 and c >= mx / 2)}

        def ok(u):
            if not u:
                return True
            if u in trusted_imgs:
                return True
            return not (JUNK_IMG_RX.search(u) or (mx >= 3 and not trusted_imgs and re.sub(r"/[^/]*$", "", re.sub(r"[?#].*$", "", u)) not in keep))

        todo, data = list({u for _, u in tags.values() if u and ok(u)}), {}
        if mode == "embed" and todo:
            data = dict(zip(todo, IMGPOOL.map(lambda u: grab(u, url), todo)))
            for u in [u for u in todo if not data[u]]:
                if S["stop"]:
                    break
                time.sleep(1)
                data[u] = grab(u, url)
        bad = sum(1 for u in todo if mode == "embed" and not data.get(u))

        def rep(m):
            a, u = tags[m.group(0)]
            if not u:
                return m.group(0)
            if mode == "skip" or a.get("width") == "1" or a.get("height") == "1" or not ok(u):
                return ""
            return '<img src="%s" alt="%s">' % (data.get(u) or u, a.get("alt", "").replace('"', "&quot;"))

        html = IMG.sub(rep, html)

        plain_probe = re.sub(r"<[^>]+>", " ", html)
        detected_lang = detect_lang(plain_probe)
        tgt_lang = None
        if translate_mode == "auto":
            if detected_lang != "en":
                tgt_lang = "en"
        elif translate_mode and translate_mode != "off":
            tgt_lang = translate_mode

        out_title = title
        if content_mode == "extract":
            kept_imgs = "".join(IMG.findall(html))
            paras, imgs_blk = extract_clean_article(html, title, kept_imgs)
            if tgt_lang and paras:
                out_title = translate_chunk(title, detected_lang, tgt_lang) if title else title
                paras = translate_paragraphs(paras, detected_lang, tgt_lang)
            body_inner = ("<h1>%s</h1>" % escape(out_title) if out_title else "") + \
                         "".join("<p>%s</p>" % escape(x) for x in paras) + imgs_blk
            html = "<!doctype html><html><head><title>%s</title></head><body>%s</body></html>" % (escape(out_title), body_inner)
        else:
            if tgt_lang:
                out_title = translate_chunk(title, detected_lang, tgt_lang) if title else title
                html = translate_html_text(html, detected_lang, tgt_lang)
            bm = re.search(r"<body\b[^>]*>(.*)</body>", html, re.I | re.S)
            body_inner = bm.group(1) if bm else html

    html = relink(html, url, nmap)
    if re.search(r"<body\b[^>]*>", html, re.I):
        html = re.sub(r"(<body\b[^>]*>)", lambda m: m.group(1) + nav(P, N, True), html, count=1, flags=re.I)
    else:
        html = nav(P, N, True) + html
    tail = nav(P, N, False) + KEYS
    html = re.sub(r"</body>", lambda m: tail + "</body>", html, count=1, flags=re.I) \
        if re.search(r"</body>", html, re.I) else html + tail
    img_gap = "0 auto" if is_manga_chapter else "8px auto"
    css = "img{max-width:100%%;height:auto;display:block;margin:%s}" % img_gap + (
        "body{max-width:900px;margin:0 auto;padding:12px 16px;font:18px/1.8 system-ui,Georgia,serif;background:%s;color:%s}p{margin:0 0 1em}h1{font-size:22px;text-align:center}"
        % (("#111", "#eee") if is_manga_chapter else ("#fff", "#111"))
        if clean else ""
    )
    head = '<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><style>%s</style><!-- saved from %s -->' % (css, url)
    if re.search(r"<head\b[^>]*>", html, re.I):
        html = re.sub(r"(<head\b[^>]*>)", lambda m: m.group(1) + head, html, count=1, flags=re.I)
    else:
        html = head + html
    return html, len(todo), bad, out_title, body_inner


def work(it, html, url, mode, content_mode, translate_mode, folder, sem, prev):
    try:
        it["_ev"].wait()
        wait_if_paused()
        nx = it["_nx"]
        P_name, N_name, nmap = name_of(prev) if prev else None, name_of(nx) if nx else None, {}
        if prev:
            nmap.update({k: P_name for k in prev["_keys"]})
        if nx:
            nmap.update({k: N_name for k in nx["_keys"]})
        out, ni, bad, new_title, body_inner = build(html, url, mode, content_mode, translate_mode, nmap, P_name, N_name, it["title"])
        it["title"] = new_title or it["title"]
        it["_body"] = body_inner
        name = name_of(it)
        with open(os.path.join(folder, name), "w", encoding="utf-8") as f:
            f.write(out)
        note = ("%d images" % ni + (", %d FAILED" % bad if bad else "")) if ni else ""
        it.update(file=name, status="done", note=note)
        if bad:
            log("#%d: %d of %d images could not be downloaded" % (it["n"], bad, ni))
        elif mode == "embed" and not ni and content_mode == "keep":
            log("#%d: no images found in this page" % it["n"])
    except Exception as e:
        it["status"] = "error: %s" % e
    finally:
        sem.release()


# ---------------------------------------------------------------- real chapter list ("index") — DOM ORDER!
IDX = {"v": 0}


def chapter_links(p, base, ref, cur):
    pb = re.sub(r"[^/]*/?$", "", ref.rstrip("/")) + "/"
    raw = []
    for a, _ in p.links:
        h = (a.get("href") or "").strip()
        if not h or h.startswith("#") or h.lower().startswith("javascript"):
            continue
        for b in (base, pb):
            u = urljoin(b, h)
            if host(u) != host(ref) or is_index_url(u):
                continue
            x = chap(urlparse(u).path)
            if (cur and x and x[0] == cur[0]) or (same_folder(u, ref) and re.search(r"\d+(?:[._-]\d+)?(?:\.html?)?/?$", urlparse(u).path, re.I)):
                raw.append((norm(u), chap_key(x), u))
                break
    if len(raw) < 3:
        return []
    last_pos = {item[0]: i for i, item in enumerate(raw)}
    dedup = [item for i, item in enumerate(raw) if last_pos[item[0]] == i]

    up = down = 0
    for i in range(1, len(dedup)):
        a_n, b_n = dedup[i - 1][1], dedup[i][1]
        if a_n is not None and b_n is not None and a_n != b_n:
            if b_n > a_n:
                up += 1
            else:
                down += 1
    if down > up * 3 and down >= 3:
        dedup.reverse()
    return dedup


def valid_toc(L, ref, cur):
    if len(L) < 3:
        return False
    rn = norm(ref)
    if any(k == rn for k, _, _ in L):
        return True
    ck = chap_key(cur)
    return bool(ck and any(n is not None and n <= ck for _, n, _ in L))


def page_index(p, url):
    if IDX["v"]:
        return
    cur = chap(urlparse(url).path)
    L = chapter_links(p, url, url, cur)
    if valid_toc(L, url, cur) and (len(L) >= 15 or (L[0][1] is not None and L[0][1][0] <= 2)):
        IDX["v"] = L
        log("Chapter list found on the page (%d chapters, DOM order)" % len(L))


def index_cands(p, url, cur):
    out, b = [], urlparse(url)

    def add(h):
        h = (h or "").strip().replace("\\/", "/")
        if not h or h.startswith("#") or h.lower().startswith("javascript"):
            return
        u = urljoin(url, h)
        x = chap(urlparse(u).path)
        if host(u) == host(url) and norm(u) != norm(url) and u not in out and (is_index_url(u) or not (cur and x and x[0] == cur[0])):
            out.append(u)

    all_js = "\n".join(s for s in p.scripts if len(s) < 250000)
    for m in JS_IDX_RX.finditer(all_js):
        add(m.group(1))
    for a, t in p.links:
        txt = " ".join(t.split())[:60] + " " + str(a.get("title", "")) + " " + str(a.get("class", ""))
        if TOC_T.search(txt) and not NEXT_T.search(t) and not PREV_T.search(t):
            add(a["href"])
    root = "%s://%s" % (b.scheme, b.netloc)
    folder_path = re.sub(r"/[^/]*/?$", "/", b.path.rstrip("/") + "/")
    # Handle /manga/slug/chapter-1/ -> /manga/slug/ AND /manga/slug
    parent = re.sub(r"/[^/]+/?$", "/", b.path.rstrip("/"))
    if parent and parent != "/":
        add(root + parent)
        add(root + parent.rstrip("/"))
    add(root + folder_path + "index.html")
    add(root + folder_path)
    if cur:
        add(root + re.sub(r"[-_]?(chapter|chap|ch|episode|ep)?[-_/. ]*$", "", cur[0], flags=re.I) + "/")
        add(root + re.sub(r"[-_]?(chapter|chap|ch|episode|ep)?[-_/. ]*$", "", cur[0], flags=re.I))
    return out[:6]


def get_index(p, url):
    if IDX["v"] != 0:
        return IDX["v"]
    cur = chap(urlparse(url).path)
    L = chapter_links(p, url, url, cur)
    if not valid_toc(L, url, cur):
        for c in index_cands(p, url, cur):
            try:
                b, f, ct = fetch(c, url, 2)
                q = P()
                q.feed(decode(b, ct))
                L = chapter_links(q, f, url, cur)
                if not valid_toc(L, url, cur):
                    try:
                        b, f, ct = fetch(c.rstrip("/") + "/ajax/chapters/", c, 1, post=True, ajax=True)
                        q = P()
                        q.feed(decode(b, ct))
                        L = chapter_links(q, c, url, cur)
                    except Exception:
                        pass
                if valid_toc(L, url, cur):
                    log("Chapter list found (%d chapters, DOM order)" % len(L))
                    break
            except Exception:
                pass
    IDX["v"] = L if valid_toc(L, url, cur) else None
    return IDX["v"]


def next_from_toc(L, cur_url, seen):
    if not L:
        return []
    rn = norm(cur_url)
    idx = next((i for i, (k, _, _) in enumerate(L) if k == rn), -1)
    if idx >= 0:
        return [u for k, _, u in L[idx + 1:] if k not in seen][:3]
    ck = chap_key(chap(urlparse(cur_url).path))
    if ck:
        return [u for k, num, u in L if num is not None and num > ck and k not in seen][:3]
    return []


# ---------------------------------------------------------------- index page & Single Offline HTML Book
ICSS = """:root{--bg:#F6F7FE;--s1:#fff;--tx:#1B1F3B;--mu:#5A6090;--bd:rgba(0,0,0,.1);--ac:#4F46E5;--on:#fff}
@media(prefers-color-scheme:dark){:root{--bg:#0E1021;--s1:#171A33;--tx:#E8EAF6;--mu:#9AA3C7;--bd:rgba(255,255,255,.1);--ac:#8B93FF;--on:#0B0D1F}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--tx);font:16px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}.w{max-width:760px;margin:auto;padding:24px 16px 60px}
.hero{position:relative;overflow:hidden;border:1px solid var(--bd);border-radius:22px;padding:28px 22px;background:linear-gradient(160deg,var(--s1),var(--bg))}
.hero:before{content:"";position:absolute;top:-60px;right:-60px;width:220px;height:220px;background:radial-gradient(var(--ac),transparent 70%);opacity:.2}
h1{margin:6px 0;font:700 30px/1.2 Georgia,"Iowan Old Style",serif}.m{color:var(--mu);font-size:14px}
.go{display:inline-block;margin-top:18px;padding:12px 22px;border-radius:12px;background:var(--ac);color:var(--on);font-weight:700;text-decoration:none}
#q{width:100%;margin:20px 0 12px;padding:13px 15px;border-radius:12px;border:1px solid var(--bd);background:var(--s1);color:var(--tx);font:inherit;outline:0}#q:focus{border-color:var(--ac)}
.ch{display:flex;gap:14px;align-items:center;padding:12px 14px;margin-bottom:8px;border:1px solid var(--bd);border-radius:14px;background:var(--s1);color:var(--tx);text-decoration:none;transition:.15s}
.ch:hover{border-color:var(--ac);transform:translateY(-1px)}.ch b{min-width:42px;height:42px;border-radius:12px;display:grid;place-items:center;background:var(--bg);color:var(--ac);font-size:14px}.ch span{flex:1}"""
FILTER_JS = ("document.getElementById('q').oninput=e=>{const v=e.target.value.toLowerCase();"
             "document.querySelectorAll('.ch').forEach(a=>a.style.display=a.textContent.toLowerCase().includes(v)?'':'none')}")


def book_title(t, h):
    r = re.sub(r"\s*[-\u2013\u2014|:]\s*(chapter|chap|ch|episode|ep)\b.*$", "", t or "", flags=re.I).strip()
    r = re.sub(r"[\s\-_|—–]+(?:飘天文学网?|piaotia\.com|最新章节.*|全文阅读.*)$", "", r, flags=re.I).strip()
    return r if r and not re.match(r"(chapter|chap|ch|episode|ep)\b", r, re.I) else h


def short_t(t, b, n):
    s = re.sub(r"^[\s\-\u2013\u2014|:]+", "", (t or "").replace(b, ""))
    s = re.sub(r"[\s\-\u2013\u2014|]+[\w.-]+\.(com|net|org|io|me|app|co|xyz|club)\s*$", "", s, flags=re.I).strip()
    return s or "Chapter %d" % n


def index_page(done, url):
    h = host(url)
    bt = book_title(done[0]["title"] if done else "", h)
    rows = "".join('<a class=ch href="%s"><b>%d</b><span>%s</span></a>' % (quote(i["file"]), i["n"], escape(short_t(i["title"], bt, i["n"])))
                   for i in done)
    go = '<a class=go href="%s">Start reading</a>' % quote(done[0]["file"]) if done else ""
    return ('<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1"><title>%s</title>'
            '<style>%s</style><div class=w><div class=hero><div class=m>%s</div><h1>%s</h1><div class=m>%d chapters &middot; saved %s</div>%s</div>'
            '<input id=q placeholder="Search chapters"><div>%s</div></div><script>%s;%s</script>') % (
        escape(bt), ICSS, escape(h), escape(bt), len(done), time.strftime("%d %b %Y"), go, rows, FILTER_JS, PHONE_TIP_JS)


def _safe_tpl_body(html):
    # Strip any stray script/template closing tags so <template> slots stay 100% intact
    h = re.sub(r"<script\b[^>]*>.*?</script>", "", html or "", flags=re.I | re.S)
    return re.sub(r"</?template\b[^>]*>", "", h, flags=re.I)


def single_html_book(done, url, part_label=""):
    """Mobile-safe all-in-one offline reader:
    - Works on Android content:// URIs & iOS (safe try/catch localStorage + #c= hash fallback)
    - Uses inert <template> chapter slots so phones only decode images for the active chapter
    - Supports Prev/Next buttons, searchable TOC drawer, swipe gestures, keyboard arrows & internal link clicks
    """
    h = host(url)
    bt = book_title(done[0]["title"] if done else "", h) + (part_label or "")
    meta = json.dumps({
        "title": bt,
        "chapters": [
            {"n": i["n"], "title": short_t(i["title"], bt, i["n"]), "file": i.get("file", "")}
            for i in done
        ]
    }, ensure_ascii=False).replace("</script>", "<\/script>")
    tpls = "".join(
        '<template id="ngc%d">%s</template>' % (idx, _safe_tpl_body(i.get("_body", "")))
        for idx, i in enumerate(done)
    )
    return (
        '<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">'
        '<title>%s</title><style>'
        ':root{--bg:#111322;--fg:#e8eaf6;--mu:#9aa3c7;--card:#181b30;--bd:rgba(255,255,255,.12);--ac:#8b93ff;--fs:19px}'
        'body.sepia{--bg:#f4ecd8;--fg:#3b2f23;--mu:#7d6b57;--card:#ebe0c5;--bd:rgba(59,47,35,.15);--ac:#9a5b13}'
        'body.light{--bg:#fafafa;--fg:#181a24;--mu:#636b80;--card:#ffffff;--bd:rgba(0,0,0,.1);--ac:#4f46e5}'
        '*{box-sizing:border-box}html,body{margin:0;background:var(--bg);color:var(--fg);font-family:system-ui,-apple-system,"Segoe UI",sans-serif;-webkit-text-size-adjust:100%%}'
        '.top{position:sticky;top:0;z-index:20;display:flex;align-items:center;gap:6px;padding:9px 12px;background:var(--card);border-bottom:1px solid var(--bd);flex-wrap:wrap}'
        '.top button{background:transparent;color:var(--fg);border:1px solid var(--bd);border-radius:10px;padding:7px 11px;cursor:pointer;font:600 13px system-ui;touch-action:manipulation}'
        '.top button:active{background:rgba(139,147,255,.2)}.top .title{flex:1;min-width:110px;font-weight:700;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-size:14px}'
        '.wrap{max-width:860px;margin:0 auto;padding:18px 14px 72px}.content{font-family:Georgia,"Iowan Old Style","Noto Serif SC",serif;font-size:var(--fs);line-height:1.85;word-wrap:break-word}'
        '.content img{max-width:100%%;height:auto;display:block;margin:0 auto}.content p{margin:0 0 1em}.content h1{font-size:1.35em;line-height:1.35;margin:4px 0 18px}'
        '.nav{display:flex;justify-content:space-between;gap:8px;margin-top:32px;padding-top:16px;border-top:1px solid var(--bd)}'
        '.nav button{flex:1;padding:13px 12px;border-radius:12px;border:1px solid var(--bd);background:var(--card);color:var(--fg);font:700 15px system-ui;cursor:pointer;touch-action:manipulation}'
        '.nav button:active:not(:disabled){border-color:var(--ac);color:var(--ac)}.nav button:disabled{opacity:.35;cursor:not-allowed}'
        '.dbg{position:fixed;inset:0;background:rgba(0,0,0,.55);z-index:40;display:none}.dbg.open{display:block}'
        '.drw{position:fixed;top:0;left:0;bottom:0;width:min(360px,88vw);background:var(--card);z-index:50;transform:translateX(-100%%);transition:transform .2s;display:flex;flex-direction:column;border-right:1px solid var(--bd)}'
        '.drw.open{transform:translateX(0)}.drw-h{padding:12px;border-bottom:1px solid var(--bd);display:flex;gap:8px}'
        '.drw-h input{flex:1;padding:9px 11px;border-radius:9px;border:1px solid var(--bd);background:var(--bg);color:var(--fg);font:15px system-ui}'
        '.drw-h button{background:transparent;color:var(--fg);border:1px solid var(--bd);border-radius:9px;padding:6px 12px;font:700 15px system-ui;cursor:pointer}'
        '.toc{flex:1;overflow:auto;padding:8px;-webkit-overflow-scrolling:touch}.toc a{display:flex;gap:10px;padding:10px 11px;border-radius:10px;color:var(--fg);text-decoration:none;font-size:14px;cursor:pointer}'
        '.toc a.act,.toc a:hover{background:rgba(139,147,255,.18);color:var(--ac)}.toc b{min-width:34px;color:var(--mu)}'
        '</style></head><body>'
        '<div class="top">'
        '<button onclick="tToc()">&#9776; Chapters</button>'
        '<button id="tp" onclick="go(cur-1)" aria-label="Previous">&lsaquo;</button>'
        '<div class="title" id="tt"></div>'
        '<button id="tn" onclick="go(cur+1)" aria-label="Next">&rsaquo;</button>'
        '<button onclick="aFs(-2)">A-</button><button onclick="aFs(2)">A+</button><button onclick="cTh()">Theme</button>'
        '</div>'
        '<div class="dbg" id="dbg" onclick="tToc()"></div>'
        '<aside class="drw" id="drw"><div class="drw-h"><input id="q" placeholder="Search chapters..." oninput="rToc()"><button onclick="tToc()">&#10005;</button></div><div class="toc" id="toc"></div></aside>'
        '<main class="wrap"><article class="content" id="body"></article>'
        '<div class="nav"><button id="pb" onclick="go(cur-1)">&lsaquo; Prev</button><button onclick="tToc()">&#9776; Index</button><button id="nb" onclick="go(cur+1)">Next &rsaquo;</button></div></main>'
        '%s'
        '<script id="bd" type="application/json">%s</script>'
        '<script>'
        'const B=JSON.parse(document.getElementById("bd").textContent),K="ngbk_"+(B.title||"").slice(0,30);'
        'function stGet(k,d){try{const v=window.localStorage.getItem(k);return v!==null?v:d;}catch(e){return d;}}'
        'function stSet(k,v){try{window.localStorage.setItem(k,String(v));}catch(e){}}'
        'const hm=location.hash.match(/^#c=(\d+)$/);'
        'let cur=hm?+hm[1]:+(stGet(K+"_c",0)||0),fs=+(stGet(K+"_f",19)||19),th=stGet(K+"_t","dark")||"dark";'
        'const TH=["dark","sepia","light"],FMAP={};'
        'B.chapters.forEach((c,i)=>{if(c.file)FMAP[c.file]=i;});'
        'function ap(){document.body.className=th==="dark"?"":th;document.documentElement.style.setProperty("--fs",fs+"px");}'
        'function aFs(d){fs=Math.max(13,Math.min(30,fs+d));stSet(K+"_f",fs);ap();}'
        'function cTh(){th=TH[(TH.indexOf(th)+1)%%3];stSet(K+"_t",th);ap();}'
        'function tToc(){document.getElementById("drw").classList.toggle("open");document.getElementById("dbg").classList.toggle("open");}'
        'function esc(s){return String(s||"").replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;","\"":"&quot;"}[c]));}'
        'function rToc(){const v=(document.getElementById("q").value||"").toLowerCase();'
        'document.getElementById("toc").innerHTML=B.chapters.map((c,i)=>v&&!(c.title+" "+c.n).toLowerCase().includes(v)?"":`<a class="${i===cur?"act":""}" onclick="go(${i});tToc()"><b>${c.n}</b><span>${esc(c.title)}</span></a>`).join("");}'
        'function go(i){if(!B.chapters.length||i<0||i>=B.chapters.length)return;cur=i;stSet(K+"_c",cur);'
        'try{history.replaceState(null,"","#c="+cur);}catch(e){try{location.hash="c="+cur;}catch(_){}}'
        'const c=B.chapters[cur];document.getElementById("tt").textContent=B.title+" ("+(cur+1)+"/"+B.chapters.length+")";'
        'const body=document.getElementById("body");body.innerHTML="";'
        'const tpl=document.getElementById("ngc"+cur);if(tpl)body.appendChild(tpl.content.cloneNode(true));'
        'document.getElementById("pb").disabled=document.getElementById("tp").disabled=(cur===0);'
        'document.getElementById("nb").disabled=document.getElementById("tn").disabled=(cur===B.chapters.length-1);'
        'rToc();window.scrollTo(0,0);}'
        'document.getElementById("body").addEventListener("click",e=>{const a=e.target.closest("a[href]");if(!a)return;'
        'const h=decodeURIComponent((a.getAttribute("href")||"").split("/").pop().split("#")[0]);'
        'if(h in FMAP){e.preventDefault();go(FMAP[h]);}});'
        'addEventListener("keydown",e=>{if(e.target.tagName==="INPUT")return;if(e.key==="ArrowRight")go(cur+1);if(e.key==="ArrowLeft")go(cur-1);});'
        'let tx=0,ty=0,tm=0;addEventListener("touchstart",e=>{if(e.touches.length===1){tx=e.touches[0].clientX;ty=e.touches[0].clientY;tm=Date.now();}},{passive:true});'
        'addEventListener("touchend",e=>{if(!tm||e.changedTouches.length!==1)return;const dx=e.changedTouches[0].clientX-tx,dy=e.changedTouches[0].clientY-ty;'
        'if(Date.now()-tm<500&&Math.abs(dx)>90&&Math.abs(dy)<50){if(dx<0)go(cur+1);else go(cur-1);}tm=0;},{passive:true});'
        'ap();go(Math.min(cur,Math.max(0,B.chapters.length-1)));'
        '</script></body></html>'
    ) % (escape(bt), tpls, meta)


def folder_reader_html(done, url):
    """Tiny (~5 KB) on-demand folder reader for phones.
    Stores ZERO chapter content (no huge combined file!).
    User selects the separate chapter .html files in this folder once; it reads ONLY the active
    chapter from disk when clicking Prev / Next / Index so memory stays tiny even for huge manga.
    """
    h = host(url)
    bt = book_title(done[0]["title"] if done else "", h)
    order_json = json.dumps(
        [{"file": i["file"], "n": i["n"], "title": short_t(i["title"], bt, i["n"])} for i in done],
        ensure_ascii=False,
    ).replace("</script>", "<\/script>")
    tpl = r"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>__TITLE__ - Offline Reader</title><style>
:root{--bg:#0E1021;--card:#171A33;--fg:#E8EAF6;--mu:#9AA3C7;--ac:#8B93FF;--ok:#6EE7B7;--bd:rgba(255,255,255,.12)}
*{box-sizing:border-box}html,body{margin:0;height:100%;background:var(--bg);color:var(--fg);font-family:system-ui,-apple-system,"Segoe UI",sans-serif}
body{display:flex;flex-direction:column}
.bar{display:flex;align-items:center;gap:6px;padding:8px 10px;background:var(--card);border-bottom:1px solid var(--bd);flex-shrink:0}
.bar button{background:transparent;color:var(--fg);border:1px solid var(--bd);border-radius:10px;padding:7px 11px;font:700 13px system-ui;cursor:pointer;touch-action:manipulation}
.bar button:disabled{opacity:.35}.bar .t{flex:1;min-width:80px;font-size:13px;font-weight:700;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;text-align:center}
#pick{flex:1;display:flex;flex-direction:column;align-items:center;justify-content:center;padding:24px;text-align:center;gap:14px;max-width:520px;margin:auto}
#pick h1{margin:0;font:700 24px/1.25 Georgia,serif}#pick p{margin:0;color:var(--mu);font-size:14px;line-height:1.5}
.pbtn{width:100%;padding:15px 18px;border-radius:14px;border:0;background:var(--ok);color:#06231a;font:700 16px system-ui;cursor:pointer}
.pbtn.sec{background:var(--card);color:var(--ac);border:1px solid var(--ac);font-size:14px;padding:12px 16px}
#view{flex:1;width:100%;border:0;display:none;background:#111}
.dbg{position:fixed;inset:0;background:rgba(0,0,0,.55);z-index:40;display:none}.dbg.open{display:block}
.drw{position:fixed;top:0;left:0;bottom:0;width:min(360px,88vw);background:var(--card);z-index:50;transform:translateX(-100%);transition:transform .2s;display:flex;flex-direction:column;border-right:1px solid var(--bd)}
.drw.open{transform:translateX(0)}.drw-h{padding:12px;border-bottom:1px solid var(--bd);display:flex;gap:8px}
.drw-h input{flex:1;padding:9px 11px;border-radius:9px;border:1px solid var(--bd);background:var(--bg);color:var(--fg);font:15px system-ui}
.drw-h button{background:transparent;color:var(--fg);border:1px solid var(--bd);border-radius:9px;padding:6px 12px;font:700 15px system-ui;cursor:pointer}
.toc{flex:1;overflow:auto;padding:8px;-webkit-overflow-scrolling:touch}
.toc a{display:flex;gap:10px;padding:10px 11px;border-radius:10px;color:var(--fg);text-decoration:none;font-size:14px;cursor:pointer}
.toc a.act,.toc a:hover{background:rgba(139,147,255,.18);color:var(--ac)}.toc b{min-width:34px;color:var(--mu)}
</style></head><body>
<div class="bar" id="bar" style="display:none">
<button onclick="tToc()">&#9776;</button>
<button id="bp" onclick="go(cur-1)">&lsaquo; Prev</button>
<div class="t" id="tt"></div>
<button id="bn" onclick="go(cur+1)">Next &rsaquo;</button>
<button onclick="pickFiles()" title="Switch folder">&#128194;</button>
</div>
<div class="dbg" id="dbg" onclick="tToc()"></div>
<aside class="drw" id="drw"><div class="drw-h"><input id="q" placeholder="Search chapters..." oninput="rToc()"><button onclick="tToc()">&#10005;</button></div><div class="toc" id="toc"></div></aside>
<div id="pick">
<h1>__TITLE__</h1>
<p>Android blocks links between separate HTML files opened from File Manager. Tap below, open this chapter folder, tap <b>Select All</b>, and read offline one chapter at a time (no big combined file).</p>
<button class="pbtn" onclick="pickFiles()">&#128194; Select Chapter Files in This Folder</button>
<button class="pbtn sec" onclick="pickDir()">Or Pick Entire Folder (Desktop / Supported Browsers)</button>
<input id="fi" type="file" multiple accept=".html,.htm" style="display:none">
<input id="di" type="file" webkitdirectory multiple style="display:none">
<p id="st" style="font-size:12px"></p>
</div>
<iframe id="view"></iframe>
<script id="ord" type="application/json">__ORDER__</script>
<script>
const ORD=JSON.parse(document.getElementById("ord").textContent),OMAP={};
ORD.forEach((o,i)=>{OMAP[o.file.toLowerCase()]={idx:i,title:o.title,n:o.n};});
let LIST=[],FMAP={},cur=0;
function pickFiles(){document.getElementById("fi").click();}
function pickDir(){document.getElementById("di").click();}
function esc(s){return String(s||"").replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));}
function tToc(){document.getElementById("drw").classList.toggle("open");document.getElementById("dbg").classList.toggle("open");}
function rToc(){const v=(document.getElementById("q").value||"").toLowerCase();
document.getElementById("toc").innerHTML=LIST.map((c,i)=>v&&!(c.title+" "+c.n).toLowerCase().includes(v)?"":`<a class="${i===cur?"act":""}" onclick="go(${i});tToc()"><b>${c.n}</b><span>${esc(c.title)}</span></a>`).join("");}
function loadFiles(fl){
const arr=Array.from(fl||[]).filter(f=>/\.html?$/i.test(f.name)&&!/^(?:index|000_folder_reader|000_read_on_phone.*)\.html?$/i.test(f.name));
if(!arr.length){document.getElementById("st").textContent="No chapter .html files selected. Open the folder and select all chapter files.";return;}
arr.sort((a,b)=>{const oa=OMAP[a.name.toLowerCase()],ob=OMAP[b.name.toLowerCase()];
if(oa&&ob)return oa.idx-ob.idx;return a.name.localeCompare(b.name,undefined,{numeric:true,sensitivity:"base"});});
LIST=arr.map((f,i)=>{const o=OMAP[f.name.toLowerCase()];return{file:f,name:f.name,n:o?o.n:(i+1),title:o?o.title:f.name.replace(/\.html?$/i,"")};});
FMAP={};LIST.forEach((c,i)=>{FMAP[c.name.toLowerCase()]=i;});
document.getElementById("pick").style.display="none";document.getElementById("bar").style.display="flex";document.getElementById("view").style.display="block";
go(0);}
document.getElementById("fi").onchange=e=>loadFiles(e.target.files);
document.getElementById("di").onchange=e=>loadFiles(e.target.files);
const BRIDGE='<scr'+'ipt>document.addEventListener("click",function(e){var a=e.target.closest("a[href]");if(!a)return;var h=a.getAttribute("href")||"";if(/^(?:https?:|mailto:|tel:|javascript:|#)/i.test(h))return;e.preventDefault();parent.postMessage({ngHref:decodeURIComponent(h.split("/").pop().split("#")[0])},"*");});addEventListener("keydown",function(e){if(e.key==="ArrowRight")parent.postMessage({ngStep:1},"*");if(e.key==="ArrowLeft")parent.postMessage({ngStep:-1},"*");});</scr'+'ipt>';
async function go(i){if(!LIST.length||i<0||i>=LIST.length)return;cur=i;const c=LIST[cur];
document.getElementById("tt").textContent=c.n+"/"+LIST.length+" · "+c.title;
document.getElementById("bp").disabled=(cur===0);document.getElementById("bn").disabled=(cur===LIST.length-1);
rToc();
let txt=await c.file.text();
txt=/<\/body>/i.test(txt)?txt.replace(/<\/body>/i,BRIDGE+"</body>"):(txt+BRIDGE);
document.getElementById("view").srcdoc=txt;}
addEventListener("message",e=>{const d=e.data;if(!d)return;
if(d.ngStep){go(cur+d.ngStep);return;}
if(d.ngHref){const k=d.ngHref.toLowerCase();if(k==="index.html"){tToc();return;}if(k in FMAP)go(FMAP[k]);}});
addEventListener("keydown",e=>{if(e.target.tagName==="INPUT")return;if(e.key==="ArrowRight")go(cur+1);if(e.key==="ArrowLeft")go(cur-1);});
</script></body></html>"""
    return tpl.replace("__TITLE__", escape(bt)).replace("__ORDER__", order_json)


# ---------------------------------------------------------------- zero-dependency EPUB builder (iPhone Apple Books + Android readers)
VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
SKIP_XML_TAGS = {"script", "style", "iframe", "noscript", "object", "svg", "form", "button", "input", "select", "textarea"}
SAFE_XML_ATTRS = {"src", "alt", "href", "id", "class", "title", "colspan", "rowspan"}


class _XhtmlSanitizer(HTMLParser):
    """Converts arbitrary chapter HTML into 100% strict XML-valid XHTML and extracts base64 images into EPUB assets."""
    def __init__(s, img_store):
        super().__init__(convert_charrefs=True)
        s.out, s.stack, s.skip, s.img_store = [], [], 0, img_store

    def _xml_esc(s, v):
        v = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", v or "")
        return v.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")

    def _extract_data_img(s, src):
        m = re.match(r"^data:(image/([a-z0-9.+-]+));base64,(.+)$", src.strip(), re.I | re.S)
        if not m:
            return None
        mime = m.group(1).lower()
        ext = m.group(2).lower().replace("jpeg", "jpg").replace("svg+xml", "svg")
        if ext not in ("jpg", "png", "gif", "webp", "avif", "svg"):
            ext = "jpg"
        try:
            raw = base64.b64decode(m.group(3))
        except Exception:
            return None
        idx = len(s.img_store) + 1
        fname = "images/img_%05d.%s" % (idx, ext)
        s.img_store.append((fname, mime, raw))
        return fname

    def handle_starttag(s, tag, attrs):
        t = re.sub(r"[^a-z0-9]", "", tag.lower())
        if not t or t in ("html", "head", "body", "meta", "title"):
            return
        if t in SKIP_XML_TAGS:
            if t not in VOID_TAGS:
                s.skip += 1
            return
        if s.skip > 0:
            return
        clean_attrs = []
        seen_k = set()
        for k, v in attrs:
            kl = k.lower()
            if kl not in SAFE_XML_ATTRS or kl in seen_k or v is None:
                continue
            seen_k.add(kl)
            if t == "img" and kl == "src":
                if v.strip().lower().startswith("data:image/"):
                    local = s._extract_data_img(v)
                    if not local:
                        return
                    v = local
                elif not re.match(r"^https?://", v.strip(), re.I):
                    return
            clean_attrs.append(' %s="%s"' % (kl, s._xml_esc(v)))
        attr_str = "".join(clean_attrs)
        if t in VOID_TAGS:
            s.out.append("<%s%s/>" % (t, attr_str))
        else:
            s.out.append("<%s%s>" % (t, attr_str))
            s.stack.append(t)

    def handle_startendtag(s, tag, attrs):
        t = re.sub(r"[^a-z0-9]", "", tag.lower())
        if t in VOID_TAGS:
            s.handle_starttag(t, attrs)
        else:
            s.handle_starttag(t, attrs)
            if s.stack and s.stack[-1] == t:
                s.out.append("</%s>" % s.stack.pop())

    def handle_endtag(s, tag):
        t = re.sub(r"[^a-z0-9]", "", tag.lower())
        if t in SKIP_XML_TAGS and t not in VOID_TAGS:
            if s.skip > 0:
                s.skip -= 1
            return
        if s.skip > 0 or t in VOID_TAGS:
            return
        if t in s.stack:
            while s.stack:
                top = s.stack.pop()
                s.out.append("</%s>" % top)
                if top == t:
                    break

    def handle_data(s, data):
        if s.skip == 0 and data:
            s.out.append(s._xml_esc(data))

    def finish(s):
        while s.stack:
            s.out.append("</%s>" % s.stack.pop())
        return "".join(s.out)


def build_epub(done, url):
    """Builds a valid EPUB 3 + EPUB 2 offline ebook (works in Apple Books, ReadEra, Moon+ Reader, Kindle, Lithium)."""
    h = host(url)
    bt = book_title(done[0]["title"] if done else "", h)
    uid = "novelgrab-%s" % int(time.time())
    img_store = []
    chap_entries = []

    def xesc(v):
        v = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", v or "")
        return v.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")

    for idx, it in enumerate(done, 1):
        ctitle = short_t(it["title"], bt, it["n"])
        san = _XhtmlSanitizer(img_store)
        try:
            san.feed(it.get("_body", ""))
        except Exception:
            pass
        body_xml = san.finish()
        if not re.search(r"<h1\b", body_xml, re.I):
            body_xml = "<h1>%s</h1>\n%s" % (xesc(ctitle), body_xml)
        xhtml = (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<!DOCTYPE html>\n'
            '<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="en">\n'
            '<head><meta charset="utf-8"/><title>%s</title>'
            '<link rel="stylesheet" type="text/css" href="style.css"/></head>\n'
            '<body>%s</body></html>'
        ) % (xesc(ctitle), body_xml)
        chap_entries.append(("ch_%04d.xhtml" % idx, ctitle, xhtml))

    nav_lis = "".join('<li><a href="%s">%s</a></li>\n' % (fn, xesc(ct)) for fn, ct, _ in chap_entries)
    nav_xhtml = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<!DOCTYPE html>\n'
        '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">\n'
        '<head><meta charset="utf-8"/><title>%s</title></head>\n'
        '<body><nav epub:type="toc" id="toc"><h1>%s</h1><ol>\n%s</ol></nav></body></html>'
    ) % (xesc(bt), xesc(bt), nav_lis)

    ncx_pts = "".join(
        '<navPoint id="np%d" playOrder="%d"><navLabel><text>%s</text></navLabel><content src="%s"/></navPoint>\n'
        % (idx, idx, xesc(ct), fn)
        for idx, (fn, ct, _) in enumerate(chap_entries, 1)
    )
    toc_ncx = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">\n'
        '<head><meta name="dtb:uid" content="%s"/></head>\n'
        '<docTitle><text>%s</text></docTitle>\n'
        '<navMap>\n%s</navMap></ncx>'
    ) % (xesc(uid), xesc(bt), ncx_pts)

    manifest = [
        '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>',
        '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>',
        '<item id="css" href="style.css" media-type="text/css"/>',
    ]
    spine = []
    for idx, (fn, _, _) in enumerate(chap_entries, 1):
        manifest.append('<item id="ch%d" href="%s" media-type="application/xhtml+xml"/>' % (idx, fn))
        spine.append('<itemref idref="ch%d"/>' % idx)
    for idx, (fn, mime, _) in enumerate(img_store, 1):
        manifest.append('<item id="img%d" href="%s" media-type="%s"/>' % (idx, fn, mime))

    content_opf = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="bookid">\n'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">\n'
        '  <dc:identifier id="bookid">%s</dc:identifier>\n'
        '  <dc:title>%s</dc:title>\n'
        '  <dc:language>en</dc:language>\n'
        '  <meta property="dcterms:modified">%s</meta>\n'
        '</metadata>\n'
        '<manifest>\n  %s\n</manifest>\n'
        '<spine toc="ncx">\n  %s\n</spine>\n'
        '</package>'
    ) % (xesc(uid), xesc(bt), time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "\n  ".join(manifest), "\n  ".join(spine))

    container_xml = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
        '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>\n'
        '</container>'
    )
    style_css = "body{font-family:Georgia,serif;line-height:1.75;margin:1em}p{margin:0 0 1em}h1{font-size:1.35em;margin:0 0 1em}img{max-width:100%;height:auto;display:block;margin:0 auto}"

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("mimetype", b"application/epub+zip", compress_type=zipfile.ZIP_STORED)
        z.writestr("META-INF/container.xml", container_xml.encode("utf-8"))
        z.writestr("OEBPS/content.opf", content_opf.encode("utf-8"))
        z.writestr("OEBPS/nav.xhtml", nav_xhtml.encode("utf-8"))
        z.writestr("OEBPS/toc.ncx", toc_ncx.encode("utf-8"))
        z.writestr("OEBPS/style.css", style_css.encode("utf-8"))
        for fn, _, xhtml in chap_entries:
            z.writestr("OEBPS/" + fn, xhtml.encode("utf-8"))
        for fn, _, raw in img_store:
            z.writestr("OEBPS/" + fn, raw, compress_type=zipfile.ZIP_STORED)
    return buf.getvalue()


def job(cfg):
    start, limit, workers, delay, mode = cfg["url"], cfg["limit"], cfg["workers"], cfg["delay"], cfg["images"]
    content_mode = cfg.get("content_mode", "strip")
    translate_mode = cfg.get("translate", "off")
    folder = os.path.join(ROOT, "%s_%s" % (re.sub(r"[^A-Za-z0-9\-]+", "-", host(start)).strip("-") or "novel", time.strftime("%Y%m%d_%H%M%S")))
    os.makedirs(folder, exist_ok=True)
    pause_ev.set()
    S.update(
        running=True, paused=False, stop=False, items=[], log=[],
        dir=folder, start_url=start,
        cookie=(cfg.get("cookie") or "").strip(),
        ua=(cfg.get("ua") or "").strip(),
        job_id=S["job_id"] + 1,
    )
    IDX["v"] = 0
    log("Saving to " + folder + ("  (curl_cffi browser mode)" if cr else "  (urllib mode — tip: pip install curl_cffi)"))
    pool, sem, seen, n = ThreadPoolExecutor(workers), threading.Semaphore(workers * 2), set(), 0
    queue, prev, ctx = [(start, False)], None, None
    try:
        while not S["stop"] and (not limit or n < limit):
            wait_if_paused()
            if S["stop"]:
                break
            if not queue:
                L = get_index(*ctx) if ctx else None
                queue = [(u, False) for u in next_from_toc(L, ctx[1], seen)] if L else []
                if not queue:
                    if n:
                        log("Reached the end of the chapter list.")
                    break
                log("No next link - continuing from the chapter list")
            url, probe = queue.pop(0)
            if norm(url) in seen:
                continue
            if probe and ctx:
                L = get_index(*ctx)
                if L and norm(url) not in {k for k, _, _ in L}:
                    continue
            try:
                b, final, ct = fetch(url, referer=ctx[1] if ctx else None, tries=3 if n == 0 else 2)
            except Exception as e:
                seen.add(norm(url))
                log("Could not open %s (%s)" % (url, e))
                if n == 0:
                    break
                continue
            if ctx and is_index_url(final):
                seen.update((norm(url), norm(final)))
                log("Skipped %s (redirected to index/TOC)" % url)
                continue
            seen.update((norm(url), norm(final)))
            n += 1
            html = decode(b, ct)
            m = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
            it = {"n": n, "url": final, "title": " ".join(unescape(m.group(1)).split()) if m else "",
                  "file": "", "status": "processing", "_keys": [norm(url), norm(final)],
                  "_ev": threading.Event(), "_nx": None, "_body": ""}
            pv, prev = prev, it
            if pv:
                pv["_nx"] = it
                pv["_ev"].set()
            S["items"].append(it)
            log("Found #%d  %s" % (n, final))
            sem.acquire()
            pool.submit(work, it, html, final, mode, content_mode, translate_mode, folder, sem, pv)
            nxt, pr, p = find_next(html, final, seen)
            page_index(p, final)
            if n == 1 and not IDX["v"]:
                get_index(p, final)
            if limit and n >= limit:
                queue = []
            else:
                toc_next = next_from_toc(IDX["v"], final, seen) if IDX["v"] else []
                if toc_next:
                    queue = [(u, False) for u in toc_next]
                else:
                    queue = [(u, False) for u in nxt] + ([(pr, True)] if pr else [])
            ctx = (p, final)
            time.sleep(delay)
        if S["stop"]:
            log("Stopped by user.")
    except Exception as e:
        log("Error: %s" % e)
    finally:
        pause_ev.set()
        if prev:
            prev["_ev"].set()
        pool.shutdown(wait=True)
        try:
            done = [i for i in S["items"] if i["file"]]
            with open(os.path.join(folder, "index.html"), "w", encoding="utf-8") as f:
                f.write(index_page(done, start))
            if done:
                with open(os.path.join(folder, "000_FOLDER_READER.html"), "w", encoding="utf-8") as f:
                    f.write(folder_reader_html(done, start))
                log("Lightweight phone folder reader saved: 000_FOLDER_READER.html (5 KB, reads chapters one-by-one)")
        except Exception as e:
            log("Could not write index/phone reader: %s" % e)
        S["running"] = False
        S["paused"] = False
        log("Finished: %d saved." % sum(1 for i in S["items"] if i["file"]))


# ---------------------------------------------------------------- server + UI
UI = r"""<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>NovelGrab</title><style>
:root{--bg:#0E1021;--s1:#171A33;--s2:#1F2347;--bd:rgba(255,255,255,.1);--tx:#E8EAF6;--mu:#9AA3C7;--ac:#8B93FF;--on:#0B0D1F;--ok:#6EE7B7;--er:#FF8A9B;--wn:#FBBF24}
*{box-sizing:border-box}body{margin:0;min-height:100vh;color:var(--tx);font:15px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif;background:radial-gradient(900px 420px at 85% -10%,rgba(139,147,255,.13),transparent),var(--bg)}
main{max-width:960px;margin:auto;padding:22px 16px 60px}header{display:flex;gap:14px;align-items:center;margin:6px 0 18px}
.logo{width:48px;height:48px;border-radius:14px;display:grid;place-items:center;background:linear-gradient(135deg,#B58CFF,#6C73F5);color:var(--on);font:700 24px Georgia,serif}
h1{margin:0;font:700 26px Georgia,"Iowan Old Style",serif}header p{margin:2px 0 0;color:var(--mu);font-size:14px}
input,select,button{font:inherit;padding:11px 13px;border-radius:12px;border:1px solid var(--bd);background:var(--s2);color:var(--tx);outline:0}
input:focus,select:focus{border-color:var(--ac);box-shadow:0 0 0 3px rgba(139,147,255,.2)}
button{cursor:pointer;background:var(--ac);color:var(--on);border:0;font-weight:700;padding:11px 18px;transition:.15s}button:hover{filter:brightness(1.08)}
button.p{background:transparent;color:var(--wn);border:1px solid var(--wn)}button.c{background:var(--ok);color:#06231a}button.s{background:transparent;color:var(--er);border:1px solid var(--er)}
button:disabled{opacity:.38;cursor:not-allowed}
a.b{display:none;padding:11px 16px;background:var(--s2);color:var(--ac);border:1px solid var(--ac);border-radius:12px;text-decoration:none;font-weight:700}
a.b.ok{background:var(--ok);color:#06231a;border-color:var(--ok)}
.g{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:12px;margin:12px 0 16px}
.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
details{margin:0 0 14px;padding:10px 12px;border-radius:12px;border:1px solid var(--bd);background:var(--s1)}
summary{cursor:pointer;color:var(--mu);font-size:13px;font-weight:600}
details .g{margin:10px 0 2px}
label{font-size:12px;letter-spacing:.4px;text-transform:uppercase;color:var(--mu);display:block;margin-bottom:5px}label[style]{text-transform:none;letter-spacing:0;margin-left:6px}
#u,#cookie,#ua{width:100%}.bar{height:8px;background:var(--s2);border-radius:99px;overflow:hidden;margin:18px 0 8px}#bar{height:100%;width:0;background:linear-gradient(90deg,#6C73F5,#B58CFF);border-radius:99px;transition:width .4s}#sum{color:var(--mu);margin-bottom:8px}
table{width:100%;border-collapse:separate;border-spacing:0 8px;font-size:13px}td{padding:11px 12px;background:var(--s1);border-top:1px solid var(--bd);border-bottom:1px solid var(--bd);word-break:break-word}
td:first-child{border-left:1px solid var(--bd);border-radius:12px 0 0 12px;color:var(--ac);font-weight:700;width:46px}td:last-child{border-right:1px solid var(--bd);border-radius:0 12px 12px 0;text-align:right}
.done{color:var(--ok)}.erro{color:var(--er)}.proc{color:var(--ac)}
pre{background:#0A0B1A;border:1px solid var(--bd);padding:10px;border-radius:12px;max-height:170px;overflow:auto;font-size:12px;color:var(--mu)}</style>
<main><header><div class=logo>N</div><div><h1>NovelGrab</h1><p>Paste a chapter link. Works on text novels, manga/manhwa (Madara &amp; JS-encoded), Chinese GBK sites &amp; Cloudflare.</p></div></header>
<label>First chapter / page URL</label><input id=u placeholder="https://site.com/manga/title/chapter-1/">
<div class=g>
<div><label>How many pages (blank = all)</label><input id=limit type=number min=1></div>
<div><label>Parallel workers</label><select id=workers><option>1<option selected>5<option>10<option>15</select></div>
<div><label>Delay between pages (s)</label><input id=delay type=number value=0.5 step=0.1 min=0></div>
<div><label>Images</label><select id=images><option value=embed>Embed (offline)<option value=links>Keep links<option value=skip>Skip</select></div>
<div><label>Content / Site CSS</label><select id=content_mode><option value=strip selected>Strip CSS (clean reader)<option value=keep>Keep original HTML+CSS<option value=extract>Extract clean text + images</select></div>
<div><label>Translate</label><select id=translate><option value=off selected>Off (Keep original UTF-8)<option value=auto>Auto (Non-English &rarr; EN)<option value=en>English (en)<option value=hi>Hindi (hi)<option value=es>Spanish (es)</select></div>
</div>
<details><summary>Advanced Options (Cloudflare Cookie / User-Agent — only needed if HTTP 403)</summary>
<div class=g>
<div><label>Cookie header (e.g. cf_clearance=...)</label><input id=cookie placeholder="Paste browser Cookie header if Cloudflare blocks"></div>
<div><label>User-Agent (must match Cookie browser)</label><input id=ua placeholder="Optional — leave blank for curl_cffi default"></div>
</div></details>
<div class=row>
<button id=btnStart onclick=start()>&#9654; Start</button>
<button id=btnPause class=p onclick="fetch('/pause',{method:'POST'})" disabled>&#10074;&#10074; Pause</button>
<button id=btnCont class=c onclick="fetch('/resume',{method:'POST'})" disabled>&#9654; Continue</button>
<button id=btnStop class=s onclick="fetch('/stop',{method:'POST'})" disabled>&#9632; Stop</button>
<a class=b id=zip href=/zip>Download ZIP</a>
<a class="b ok" id=single href=/single>Download Single HTML (Phone)</a>
<a class=b id=epub href=/epub>Download EPUB</a>
<label style="display:inline"><input type=checkbox id=auto> auto-save each page</label>
</div>
<div class=bar><div id=bar></div></div><div id=sum></div><table><tbody id=rows></tbody></table><pre id=log></pre></main>
<script>const $=id=>document.getElementById(id),saved=new Set(),esc=s=>String(s).replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));
async function start(){saved.clear();const r=await fetch('/start',{method:'POST',body:JSON.stringify({url:$('u').value.trim(),limit:+$('limit').value||0,workers:+$('workers').value,delay:+$('delay').value||0,images:$('images').value,content_mode:$('content_mode').value,translate:$('translate').value,cookie:$('cookie').value.trim(),ua:$('ua').value.trim()})});if(!r.ok)alert(await r.text())}
function render(s){const d=s.items.filter(i=>i.file).length,t=s.items.length,L=+$('limit').value||0;
$('bar').style.width=(L?Math.min(100,d/L*100):t?d/t*100:0)+'%';
$('sum').textContent=d+' saved / '+t+' found'+(s.running?(s.stop?' - stopping...':s.paused?' - paused':' - running...'):' - idle');
$('btnStart').disabled=s.running;$('btnPause').disabled=!s.running||s.paused;$('btnCont').disabled=!s.running||!s.paused;$('btnStop').disabled=!s.running;
$('zip').style.display=d?'inline-block':'none';$('single').style.display=d?'inline-block':'none';$('epub').style.display=d?'inline-block':'none';
$('rows').innerHTML=s.items.slice().reverse().map(i=>`<tr><td>${i.n}</td><td>${esc(i.title||i.url)}</td><td class="${i.file?'done':i.status.slice(0,4)}">${i.file?'done '+esc(i.note||''):esc(i.status)}</td></tr>`).join('');
$('log').textContent=s.log.join('\n');$('log').scrollTop=1e9;
if($('auto').checked)s.items.forEach(i=>{if(i.file&&!saved.has(i.file)){saved.add(i.file);const a=document.createElement('a');a.href='/file/'+encodeURIComponent(i.file);a.download=i.file;a.click()}})}
(async function poll(){try{render(await(await fetch('/status')).json())}catch(e){}setTimeout(poll,700)})()</script>"""


class H(BaseHTTPRequestHandler):
    def log_message(s, *a):
        pass

    def out(s, body, ct="application/json", code=200, extra=None):
        if not isinstance(body, (bytes, str)):
            body = json.dumps(body)
        body = body.encode("utf-8") if isinstance(body, str) else body
        s.send_response(code)
        s.send_header("Content-Type", ct)
        s.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            s.send_header(k, v)
        s.end_headers()
        s.wfile.write(body)

    def do_GET(s):
        p = urlparse(s.path).path
        if p == "/":
            s.out(UI, "text/html; charset=utf-8")
        elif p == "/status":
            s.out({"running": S["running"], "paused": S["paused"], "stop": S["stop"], "log": S["log"][-50:],
                   "items": [{k: v for k, v in list(i.items()) if not k.startswith("_")} for i in list(S["items"])]})
        elif p == "/zip":
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
                for it in list(S["items"]):
                    if it["file"]:
                        fp = os.path.join(S["dir"], it["file"])
                        if os.path.isfile(fp):
                            z.write(fp, it["file"])
                for extra_f in ("index.html", "000_FOLDER_READER.html"):
                    ef = os.path.join(S["dir"], extra_f)
                    if os.path.isfile(ef):
                        z.write(ef, extra_f)
            s.out(buf.getvalue(), "application/zip",
                  extra={"Content-Disposition": 'attachment; filename="%s.zip"' % (os.path.basename(S["dir"]) or "novelgrab")})
        elif p == "/single":
            done = [i for i in list(S["items"]) if i["file"]]
            book_html = single_html_book(done, S["start_url"] or "https://novelgrab.local/")
            fname = (os.path.basename(S["dir"]) or "novelgrab") + ".html"
            s.out(book_html, "text/html; charset=utf-8",
                  extra={"Content-Disposition": 'attachment; filename="%s"' % fname})
        elif p == "/epub":
            done = [i for i in list(S["items"]) if i["file"]]
            epub_bytes = build_epub(done, S["start_url"] or "https://novelgrab.local/")
            fname = (os.path.basename(S["dir"]) or "novelgrab") + ".epub"
            s.out(epub_bytes, "application/epub+zip",
                  extra={"Content-Disposition": 'attachment; filename="%s"' % fname})
        elif p.startswith("/file/"):
            name = os.path.basename(unquote(p[6:]))
            path = os.path.join(S["dir"], name)
            if os.path.isfile(path):
                with open(path, "rb") as f:
                    s.out(f.read(), "text/html; charset=utf-8",
                          extra={"Content-Disposition": "attachment; filename*=UTF-8''" + quote(name)})
                return
            s.out("not found", "text/plain", 404)
        else:
            s.out("not found", "text/plain", 404)

    def do_POST(s):
        p = urlparse(s.path).path
        if p == "/stop":
            S["stop"] = True
            S["paused"] = False
            pause_ev.set()
            return s.out({"ok": 1})
        if p == "/pause":
            if S["running"]:
                S["paused"] = True
                pause_ev.clear()
                log("Paused by user.")
            return s.out({"ok": 1})
        if p == "/resume":
            if S["running"]:
                S["paused"] = False
                pause_ev.set()
                log("Resumed by user.")
            return s.out({"ok": 1})
        if p == "/start":
            if S["running"]:
                return s.out("A job is already running", "text/plain", 409)
            try:
                c = json.loads(s.rfile.read(int(s.headers.get("Content-Length", 0))))
                c["url"] = c["url"].strip("\"' ")
                if not re.match(r"https?://", c["url"]):
                    c["url"] = "https://" + c["url"]
                c["workers"] = max(1, min(int(c["workers"]), 15))
                S["running"] = True
                threading.Thread(target=job, args=(c,), daemon=True).start()
                return s.out({"ok": 1})
            except Exception as e:
                S["running"] = False
                return s.out("Bad request: %s" % e, "text/plain", 400)


if __name__ == "__main__":
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", 8765), H)
    except OSError:
        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    url = "http://127.0.0.1:%d" % srv.server_address[1]
    print("NovelGrab running at", url, "- press Ctrl+C to quit")
    threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass