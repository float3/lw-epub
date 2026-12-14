"""Build EPUB ebooks from LessWrong sequences and posts, Substack posts, Slate
Star Codex, joecarlsmith.com, WordPress sites (hpmor.com, alexanderwales.com,
*.wordpress.com, ...) and FanFiction.Net stories.

A rewrite of bartbussmann/lesswrong_ebook_library (MIT). Instead of driving a
headless Chrome per post, it asks the LessWrong and Substack APIs for post
HTML, reads the other sites' pages directly, then fetches images in
parallel.
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import html
import ipaddress
import io
import re
import socket
import sys
import textwrap
import time
import uuid
import zipfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from ebooklib import epub

__version__ = "0.4.0"

API = "https://www.lesswrong.com/graphql"
SITE = "https://www.lesswrong.com"
CLOUDINARY = "https://res.cloudinary.com/lesswrong-2-0/image/upload/"
USER_AGENT = f"lw-epub/{__version__} (+https://github.com/float3/lw-epub)"

# Self-hosted WordPress sites that are fetched through /wp-json (any other
# WordPress site can be named with the wp:/wpseries: URL prefixes).
WP_HOSTS = {
    "hpmor.com",
    "alexanderwales.com",
    "parahuman.wordpress.com",
}
# FanFiction.Net refuses plain bot user agents.
FF_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml",
}

# Formats most e-readers display. Anything else is converted to PNG if Pillow
# is installed, or left as a remote link if not. SVG is deliberately absent: it
# is an active-content format (it can carry scripts), and image bytes are never
# sanitized, so serving SVG through the Pillow re-encode keeps the book static.
READER_IMAGE_TYPES = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/gif": "gif",
}

# Bounds for every downloaded response (bodies are streamed and metered).
MAX_BODY_BYTES = 64 * 1024 * 1024
MAX_TOTAL_SECONDS = 120.0
MAX_REDIRECTS = 5

SEQUENCE_QUERY = """
query Sequence($id: String) {
  sequence(input: {selector: {_id: $id}}) {
    result {
      _id
      title
      gridImageId
      bannerImageId
      user { displayName }
      contents { html }
      chapters {
        title
        number
        posts { _id title slug postedAt user { displayName } }
      }
    }
  }
}
"""

POST_QUERY = """
query Post($id: String) {
  post(input: {selector: {_id: $id}}) {
    result {
      _id
      title
      slug
      postedAt
      user { displayName }
      coauthors { displayName }
      contents { html }
    }
  }
}
"""

CSS = """
body { font-family: serif; line-height: 1.5; }
h1.post-title { margin: 1em 0 0.25em; }
p.byline { margin: 0 0 1.5em; font-style: italic; }
p.source { margin-top: 2em; font-size: 0.8em; }
img { max-width: 100%; height: auto; }
blockquote { margin: 1em 1.5em; font-style: italic; }
pre, code { font-family: monospace; white-space: pre-wrap; }
"""


def _assert_public_http_url(url: str) -> None:
    """Refuse http(s) URLs whose host resolves to a non-public address, so
    fetched remote content cannot steer this tool at internal network targets.
    Applies to every request, including each redirect hop."""
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise ValueError(f"not an http(s) URL: {url}")
    try:
        infos = socket.getaddrinfo(p.hostname, None)
    except OSError as e:
        raise ValueError(f"cannot resolve host of {url}: {e}") from e
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if (ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_reserved
                or ip.is_multicast or ip.is_unspecified):
            raise ValueError(f"refusing request to non-public host {ip} ({url})")


@dataclass
class Session:
    """HTTP session with retries and backoff, shared by all workers."""

    retries: int = 5
    delay: float = 0.0
    http: requests.Session = field(default_factory=requests.Session)

    def __post_init__(self) -> None:
        self.http.headers["User-Agent"] = USER_AGENT

    def request(self, method: str, url: str, **kw) -> requests.Response:
        _assert_public_http_url(url)
        kw.setdefault("allow_redirects", False)
        kw.setdefault("stream", True)
        redirects = 0
        wait = 2.0
        for attempt in range(self.retries + 1):
            if self.delay:
                time.sleep(self.delay)
            try:
                while True:
                    r = self.http.request(method, url, timeout=60, **kw)
                    if r.status_code in (301, 302, 303, 307, 308) and "Location" in r.headers:
                        if redirects >= MAX_REDIRECTS:
                            r.close()
                            raise RuntimeError(f"too many redirects: {url}")
                        redirects += 1
                        url = urljoin(url, r.headers["Location"])
                        _assert_public_http_url(url)
                        continue
                    break
            except requests.RequestException:
                if attempt == self.retries:
                    raise
            else:
                if r.status_code not in (429, 500, 502, 503, 504):
                    r.raise_for_status()
                    return self._bounded(r, url)
                if attempt == self.retries:
                    r.raise_for_status()
                r.close()
                retry_after = r.headers.get("Retry-After", "")
                if retry_after.isdigit():
                    wait = max(wait, float(retry_after))
            time.sleep(wait)
            wait = min(wait * 2, 120)
        raise RuntimeError("unreachable")

    def _bounded(self, r: requests.Response, url: str) -> requests.Response:
        """Read a streamed body with a hard size cap and a total time budget
        (the socket timeout only bounds single reads, not whole transfers)."""
        declared = r.headers.get("Content-Length", "")
        if declared.isdigit() and int(declared) > MAX_BODY_BYTES:
            r.close()
            raise RuntimeError(f"{url}: response too large ({declared} bytes)")
        chunks, total, start = [], 0, time.monotonic()
        for chunk in r.iter_content(64 * 1024):
            total += len(chunk)
            if total > MAX_BODY_BYTES:
                r.close()
                raise RuntimeError(f"{url}: response exceeds {MAX_BODY_BYTES} bytes")
            if time.monotonic() - start > MAX_TOTAL_SECONDS:
                r.close()
                raise RuntimeError(f"{url}: response exceeded {MAX_TOTAL_SECONDS}s")
            chunks.append(chunk)
        r._content = b"".join(chunks)
        r._content_consumed = True
        return r

    def graphql(self, query: str, variables: dict) -> dict:
        r = self.request("POST", API, json={"query": query, "variables": variables})
        data = r.json()
        if data.get("errors"):
            raise RuntimeError(f"LessWrong API error: {data['errors'][0].get('message')}")
        return data["data"]


def sequence_id(arg: str) -> str:
    """Accept a sequence URL (https://www.lesswrong.com/s/<id>) or a bare id."""
    m = re.search(r"/s/([A-Za-z0-9]+)", arg)
    if m:
        return m.group(1)
    if re.fullmatch(r"[A-Za-z0-9]+", arg):
        return arg
    raise ValueError(f"not a LessWrong sequence URL or id: {arg}")


def resolve(arg: str) -> tuple[str, str]:
    """Work out what kind of source an argument is: (kind, id or URL)."""
    if re.fullmatch(r"[A-Za-z0-9]+", arg):
        return "lw-sequence", arg
    # Explicit prefixes for sites the URL alone does not identify:
    #   wp:<url>       a WordPress post on any WordPress site
    #   wpseries:<url> every post whose slug starts with this one's prefix
    #                  (e.g. wpseries:https://alexanderwales.com/the-metropolitan-man-1/)
    #   ffnet:<url>    a FanFiction.Net story (all chapters)
    for prefix, kind in (("wpseries:", "wp-series"), ("wpsite:", "wp-site"), ("wp:", "wp-post"),
                         ("ffnet:", "ffnet"), ("htmlcat:", "html-cat"), ("html:", "html"),
                         ("dir:", "dir")):
        # htmlcat keeps any #/path/ filter on the URL
        if arg.startswith(prefix):
            return kind, arg[len(prefix):]
    u = urlparse(arg if "://" in arg else "https://" + arg)
    host = u.netloc.lower()
    host = host[4:] if host.startswith("www.") else host
    path = u.path
    if host == "lesswrong.com":
        if "/s/" in path:
            return "lw-sequence", sequence_id(path)
        m = re.match(r"/posts/([A-Za-z0-9]+)", path)
        if m:
            return "lw-post", m.group(1)
    elif host == "slatestarcodex.com" and re.match(r"/\d{4}/\d{2}/\d{2}/[^/]+", path):
        return "ssc", u.geturl()
    elif host == "joecarlsmith.com" and re.match(r"/\d{4}/\d{2}/\d{2}/[^/]+", path):
        return "carlsmith", u.geturl()
    elif host == "open.substack.com":
        m = re.match(r"/pub/([^/]+)/p/([^/]+)", path)
        if m:
            return "substack", f"https://{m.group(1)}.substack.com/p/{m.group(2)}"
    elif re.match(r"/p/[^/]+", path):
        # Substack publications on their own domain (astralcodexten.com &c)
        # use the same /p/<slug> paths and API as *.substack.com.
        return "substack", f"{u.scheme}://{u.netloc}{path}"
    elif host.endswith(".wordpress.com") or host in WP_HOSTS:
        # WordPress.com blogs and the known self-hosted WordPress sites
        # (hpmor.com, alexanderwales.com, ...). Any other WordPress site can
        # be named with the wp: prefix.
        return "wp-post", u.geturl()
    elif host == "fanfiction.net" and re.match(r"/s/\d+/", path):
        return "ffnet", u.geturl()
    raise ValueError(
        f"not a supported URL: {arg} (LessWrong sequence or post, Substack post, "
        "slatestarcodex.com or joecarlsmith.com post, WordPress post, fanfiction.net story; "
        "use wp:/wpseries:/ffnet: prefixes for other sites)"
    )


def sequence_ids_from_html(path: Path) -> list[str]:
    """Collect sequence ids linked from a saved HTML page (e.g. the Library)."""
    soup = BeautifulSoup(path.read_text(encoding="utf-8"), "html.parser")
    ids = []
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if "/s/" in href and "/p/" not in href:
            try:
                sid = sequence_id(href)
            except ValueError:
                continue
            if sid not in ids:
                ids.append(sid)
    return ids


def slugify(title: str) -> str:
    s = re.sub(r"[^A-Za-z0-9]+", "-", title).strip("-").lower()
    return s or "untitled"


def book_filename(title: str, author: str | None, title_author: bool) -> str:
    """The file name of a book: a slug, or "Title - Author.epub" with the
    characters that Windows and Android refuse replaced."""
    if not title_author:
        return f"{slugify(title)}.epub"
    s = f"{title.strip()} - {author.strip()}" if author and author != "Unknown" else title
    s = re.sub(r"[\u2018\u2019\u201c\u201d\"]", "'", s)
    s = re.sub(r"\s*:\s+", " - ", s)
    s = re.sub(r"[:/\\|]", "-", s)
    s = re.sub(r"[?*<>\x00-\x1f]", "", s)
    s = re.sub(r"\s+", " ", s).strip(" .")
    return f"{s or 'untitled'}.epub"


def name(user: dict | None) -> str:
    return (user or {}).get("displayName") or "Unknown"


@dataclass
class Image:
    uid: str
    file_name: str
    media_type: str
    content: bytes


def fetch_image(session: Session, url: str) -> Image | None:
    """Download one image; convert to PNG if readers would not show it."""
    try:
        r = session.request("GET", url)
    except Exception as e:  # noqa: BLE001 - an image must never fail the book
        print(f"  image skipped ({e}): {url}", file=sys.stderr)
        return None
    media_type = r.headers.get("Content-Type", "").split(";")[0].strip().lower()
    content = r.content
    if media_type not in READER_IMAGE_TYPES:
        try:
            from PIL import Image as PILImage
        except ImportError:
            return None
        try:
            with PILImage.open(io.BytesIO(content)) as im:
                buf = io.BytesIO()
                im.convert("RGBA" if im.mode in ("RGBA", "LA", "P") else "RGB").save(buf, "PNG")
            content, media_type = buf.getvalue(), "image/png"
        except Exception:  # noqa: BLE001
            return None
    digest = hashlib.sha1(url.encode()).hexdigest()[:16]
    ext = READER_IMAGE_TYPES[media_type]
    return Image(f"img-{digest}", f"images/{digest}.{ext}", media_type, content)


# Site furniture that is not part of the text: share buttons, subscribe boxes,
# Substack's image-expand icons, audio players.
JUNK = (".sharedaddy, .jp-relatedposts, .subscription-widget-wrap, .subscription-widget-wrap-editor, "
        ".button-wrapper, .image-link-expand, .post-comments")

# Tags and attributes allowed in fetched post HTML. Fetched pages are
# untrusted and this is the only sanitizer between them and the generated
# EPUB, so everything outside these sets is dropped: event-handler and style
# attributes never survive, and only http(s)/same-document URLs are kept.
ALLOWED_TAGS = {
    "a", "abbr", "b", "blockquote", "br", "caption", "cite", "code", "dd",
    "del", "div", "dl", "dt", "em", "figcaption", "figure", "h1", "h2", "h3",
    "h4", "h5", "h6", "hr", "i", "img", "li", "mark", "ol", "p", "pre", "q",
    "s", "small", "span", "strong", "sub", "sup", "table", "tbody", "td",
    "tfoot", "th", "thead", "tr", "u", "ul",
}
ALLOWED_ATTRS = {
    "a": {"href", "title"},
    "img": {"src", "alt", "title", "width", "height"},
    "td": {"colspan", "rowspan"},
    "th": {"colspan", "rowspan"},
}
_SAFE_SCHEMES = ("http", "https", "")


def _safe_url(url: str) -> str | None:
    """Only http(s) and same-document links; drops javascript:, data:, file:, ..."""
    if urlparse(url or "").scheme.lower() not in _SAFE_SCHEMES:
        return None
    return url


def clean_post_html(raw: str, base: str = SITE) -> BeautifulSoup:
    soup = BeautifulSoup(raw or "", "html.parser")
    for tag in soup(["script", "style", "iframe", "form", "button", "audio", "video", "source"]):
        tag.decompose()
    for tag in soup.select(JUNK):
        tag.decompose()
    for tag in soup.find_all(True):
        if tag.name not in ALLOWED_TAGS:
            tag.decompose()
            continue
        allowed = ALLOWED_ATTRS.get(tag.name, set()) | {"id"}  # id: footnote anchors
        for attr in list(tag.attrs):
            lower = attr.lower()
            if lower.startswith("on") or lower in ("style", "srcset", "sizes",
                                                   "formaction", "xlink:href"):
                del tag.attrs[attr]
            elif attr not in allowed:
                del tag.attrs[attr]
        for url_attr in ("href", "src"):
            if url_attr in tag.attrs and _safe_url(tag[url_attr]) is None:
                del tag.attrs[url_attr]
    # Absolute links so they still work from inside the book; anchors whose
    # target is in the post (footnotes) stay relative so they jump within it.
    ids = {t["id"] for t in soup.find_all(id=True)}
    for a in soup.find_all("a", href=True):
        if not (a["href"].startswith("#") and a["href"][1:] in ids):
            a["href"] = urljoin(base, a["href"])
            if _safe_url(urlparse(a["href"]).scheme) is None:
                del a["href"]
    return soup


@dataclass
class Post:
    title: str
    authors: list
    date: str  # YYYY-MM-DD or ""
    html: str
    url: str


@dataclass
class Part:
    """One sequence or one post, fetched: metadata and post bodies."""

    uid: str
    url: str
    site: str
    title: str
    author: str
    posts: list  # Post, in reading order
    sections: list  # section title per post, or None
    intro_html: str = ""
    cover_url: str | None = None


def lw_post(p: dict, url: str) -> Post:
    return Post(
        title=p.get("title") or "Untitled",
        authors=[name(p.get("user"))] + [name(u) for u in p.get("coauthors") or []],
        date=(p.get("postedAt") or "")[:10],
        html=(p.get("contents") or {}).get("html") or "",
        url=url,
    )


def fetch_sequence(session: Session, sid: str, jobs: int) -> Part | None:
    seq = session.graphql(SEQUENCE_QUERY, {"id": sid})["sequence"]["result"]
    if not seq:
        print(f"sequence {sid}: not found", file=sys.stderr)
        return None
    chapters = sorted(seq.get("chapters") or [], key=lambda c: c.get("number") or 0)
    refs = [(c, p) for c in chapters for p in c.get("posts") or []]
    title = seq["title"] or sid

    # Post bodies are fetched one per request; the sequence query stays small
    # so LessWrong does not time out on long sequences.
    def get_post(ref):
        return session.graphql(POST_QUERY, {"id": ref[1]["_id"]})["post"]["result"]

    with ThreadPoolExecutor(max_workers=jobs) as pool:
        results = list(pool.map(get_post, refs))

    posts = [lw_post(r or {"title": ref.get("title")}, f"{SITE}/s/{sid}/p/{ref['_id']}")
             for (_, ref), r in zip(refs, results)]
    # Credit whoever wrote most of the posts: sequences are often assembled by
    # a curator (e.g. a LessWrong admin), whose name is on the sequence itself.
    writers = Counter(p.authors[0] for p in posts)
    author = writers.most_common(1)[0][0] if writers else name(seq.get("user"))
    print(f"{title} by {author}: {len(posts)} posts")
    cover_id = seq.get("gridImageId") or seq.get("bannerImageId")
    return Part(
        uid=f"lesswrong-{sid}",
        url=f"{SITE}/s/{sid}",
        site="LessWrong",
        title=title,
        author=author,
        posts=posts,
        sections=[c.get("title") if len(chapters) > 1 else None for c, _ in refs],
        intro_html=((seq.get("contents") or {}).get("html") or "").strip(),
        cover_url=CLOUDINARY + cover_id if cover_id else None,
    )


def single(post: Post, site: str, cover_url: str | None = None) -> Part:
    print(f"{post.title} by {', '.join(post.authors)}")
    return Part(uid=post.url, url=post.url, site=site, title=post.title, author=post.authors[0],
                posts=[post], sections=[None], cover_url=cover_url)


def fetch_lw_post(session: Session, pid: str) -> Part | None:
    p = session.graphql(POST_QUERY, {"id": pid})["post"]["result"]
    if not p:
        print(f"post {pid}: not found", file=sys.stderr)
        return None
    return single(lw_post(p, f"{SITE}/posts/{pid}/{p.get('slug') or ''}"), "LessWrong")


def fetch_substack(session: Session, url: str) -> Part:
    u = urlparse(url)
    slug = u.path.split("/p/", 1)[1].strip("/")
    d = session.request("GET", f"{u.scheme}://{u.netloc}/api/v1/posts/{slug}").json()
    if d.get("audience") not in (None, "everyone"):
        print(f"  {url}: paid post, only the free preview is included", file=sys.stderr)
    body = d.get("body_html") or ""
    if d.get("subtitle"):
        body = f"<p><i>{html.escape(d['subtitle'])}</i></p>{body}"
    post = Post(
        title=d.get("title") or slug,
        authors=[b["name"] for b in d.get("publishedBylines") or [] if b.get("name")] or ["Unknown"],
        date=(d.get("post_date") or "")[:10],
        html=body,
        url=d.get("canonical_url") or url,
    )
    return single(post, u.netloc, d.get("cover_image"))


def page(session: Session, url: str) -> BeautifulSoup:
    return BeautifulSoup(session.request("GET", url).text, "html.parser")


def url_date(url: str) -> str:
    m = re.search(r"/(\d{4})/(\d{2})/(\d{2})/", url)
    return "-".join(m.groups()) if m else ""


def og_image(soup: BeautifulSoup) -> str | None:
    m = soup.find("meta", property="og:image")
    return m.get("content") if m else None


def fetch_ssc(session: Session, url: str) -> Part:
    soup = page(session, url)
    body = soup.select_one(".pjgm-postcontent")
    if body is None:
        raise RuntimeError("no post body found; is this a post page?")
    author = soup.select_one(".pjgm-postmeta a[rel=author], .pjgm-postmeta .author a")
    post = Post(
        title=soup.select_one(".pjgm-posttitle").get_text(strip=True),
        authors=[author.get_text(strip=True) if author else "Scott Alexander"],
        date=url_date(url),
        html=body.decode_contents(),
        url=url,
    )
    return single(post, "Slate Star Codex")


def fetch_carlsmith(session: Session, url: str) -> Part:
    soup = page(session, url)
    body = soup.select_one(".single-essay__main-content")
    if body is None:
        raise RuntimeError("no essay body found; is this an essay page?")
    post = Post(
        title=soup.select_one(".single-essay__header-title").get_text(strip=True),
        authors=["Joe Carlsmith"],
        date=url_date(url),
        html=body.decode_contents(),
        url=url,
    )
    return single(post, "joecarlsmith.com", og_image(soup))


def strip_tags(s: str) -> str:
    return BeautifulSoup(s or "", "html.parser").get_text(strip=True)


# A fetched "chapter" with less readable text than this is a site-furniture
# page (a landing/redirect page, a JS-only shell, ...) rather than a chapter.
MIN_CHAPTER_CHARS = 200


def _warn_empty(url: str, text: str, kind: str = "chapter") -> None:
    print(f"  warning: {url} looks like a {kind} with no text "
          f"({len(text)} chars)", file=sys.stderr)


def epub_texts(path: Path) -> list[str]:
    """The readable text of each chapter of a written EPUB, in book order.
    Builds are compared on this, not on raw bytes: an EPUB's zip entries and
    package uuid differ between two builds of the same content."""
    with zipfile.ZipFile(path) as z:
        names = [n for n in z.namelist() if re.search(r"post-\d+\.xhtml$", n)]
        return [BeautifulSoup(z.read(n), "html.parser").get_text()
                for n in sorted(names)]


def epub_diff(old: Path, new: Path) -> list[str]:
    """A unified diff of the readable text of two EPUBs, chapter by chapter."""
    a, b = epub_texts(old), epub_texts(new)
    if len(a) != len(b):
        a, b = a + [""] * (len(b) - len(a)), b + [""] * (len(a) - len(b))
    out = []
    for i, (x, y) in enumerate(zip(a, b), 1):
        if x == y:
            continue
        out.append(f"--- chapter {i}\n+++ chapter {i}")
        wrap = lambda t: textwrap.wrap(t, 78) or [""]
        out.extend(difflib.unified_diff(wrap(x), wrap(y), lineterm=""))
    return out


def _wp_host(url: str) -> str:
    host = urlparse(url).netloc
    return host[4:] if host.startswith("www.") else host


def wp_posts_api(url: str) -> str:
    """REST endpoint listing posts for a WordPress site (wp.com or self-hosted)."""
    host = _wp_host(url)
    if host.endswith(".wordpress.com"):
        return f"https://public-api.wordpress.com/wp/v2/sites/{host}/posts"
    return f"{urlparse(url).scheme}://{urlparse(url).netloc}/wp-json/wp/v2/posts"


def _norm_wp_post(p: dict) -> dict:
    """Normalize a wp.com REST v1.1 post to the wp/v2 shape."""
    if isinstance(p.get("title"), dict):
        return p
    author = p.get("author") or {}
    return {
        "slug": p.get("slug"),
        "link": p.get("link") or p.get("URL"),
        "date": p.get("date"),
        "title": {"rendered": p.get("title") or ""},
        "content": {"rendered": p.get("content") or ""},
        "_embedded": {"author": [{"name": author.get("name") or author.get("login") or ""}]},
    }


def _wp_list(session: Session, url: str, kind: str, params: dict) -> list:
    """All posts or pages of a WordPress site, following pagination. Uses the
    v1.1 API for wordpress.com blogs (their wp/v2 endpoint hides most posts)."""
    host = _wp_host(url)
    if host.endswith(".wordpress.com"):
        api = f"https://public-api.wordpress.com/rest/v1.1/sites/{host}/{kind}"
        params = {k: v for k, v in params.items() if k in ("slug", "search")}
        out, offset = [], 0
        while True:
            d = session.request("GET", api, params={**params, "number": 100, "offset": offset}).json()
            posts = [_norm_wp_post(p) for p in d.get("posts", [])]
            if not posts:
                break
            out.extend(posts)
            if len(out) >= int(d.get("found", 0)) or len(posts) < 100:
                break
            offset += 100
        return out
    api = wp_posts_api(url).replace("/posts", f"/{kind}")
    params = {**params, "per_page": 100, "_embed": "author"}
    out, page_no = [], 1
    while True:
        d = session.request("GET", api, params={**params, "page": page_no}).json()
        if not isinstance(d, list) or not d:
            break
        out.extend(d)
        if len(d) < 100:
            break
        page_no += 1
    return out


def _wp_site_name(session: Session, url: str) -> str:
    """The site's own title from the WordPress REST root (e.g. the blog name)."""
    u = urlparse(url)
    host = u.netloc[4:] if u.netloc.startswith("www.") else u.netloc
    root = (f"https://public-api.wordpress.com/rest/v1.1/sites/{host}"
            if host.endswith(".wordpress.com") else f"{u.scheme}://{u.netloc}/wp-json")
    try:
        return strip_tags(session.request("GET", root).json().get("name") or "")
    except Exception:  # noqa: BLE001
        return ""


def wp_query_posts(session: Session, url: str, params: dict) -> list:
    """All posts matching params, following pagination."""
    return _wp_list(session, url, "posts", params)


def wp_post(post: dict, url: str) -> Post:
    authors = [a.get("name") for a in post.get("_embedded", {}).get("author", []) if a.get("name")]
    # Some sites (alexanderwales.com) return an error object instead of the
    # author in _embedded; the site name is the author there.
    if not authors and isinstance(post.get("author"), str) and post["author"].strip():
        authors = [post["author"]]
    return Post(
        title=strip_tags(post.get("title", {}).get("rendered") or url),
        authors=authors or ["Unknown"],
        date=(post.get("date") or "")[:10],
        html=post.get("content", {}).get("rendered") or "",
        url=post.get("link") or url,
    )


def _wp_author(session: Session, url: str, posts: list) -> str:
    """The author of a WordPress book. Sites that hide author data in the
    REST API (alexanderwales.com returns an error object for _embedded
    author) fall back to the site's name, which there is the author."""
    author = posts[0].authors[0]
    if author != "Unknown":
        return author
    return _wp_site_name(session, url) or author


def fetch_wp_post(session: Session, url: str) -> Part:
    slug = urlparse(url).path.strip("/").split("/")[-1]
    hits = wp_query_posts(session, url, {"slug": slug})
    if not hits:  # chapters of some sites (e.g. hpmor.com) are pages, not posts
        api = wp_posts_api(url).replace("/posts", "/pages")
        hits = session.request("GET", api, params={"slug": slug, "_embed": "author"}).json()
    if not hits:
        raise RuntimeError(f"no WordPress post with slug {slug!r} at {url}")
    p = wp_post(hits[0], url)
    p.authors = [_wp_author(session, url, [p])]
    host = urlparse(url).netloc
    try:
        cover = og_image(page(session, url))
    except Exception:  # noqa: BLE001 - a missing cover must not fail the book
        cover = None
    return single(p, host, cover)


def _wp_path_key(path: str) -> tuple[str, int] | None:
    """Split a post path like /chapter/1 or /the-metropolitan-man-1 into the
    series prefix and the chapter number."""
    m = re.fullmatch(r"(.+?)(\d+)", path.strip("/"))
    return (m.group(1), int(m.group(2))) if m else None


def _wp_all(session: Session, url: str) -> list:
    """Every post and page of a WordPress site, following pagination."""
    try:
        pages = _wp_list(session, url, "pages", {})
    except Exception:  # noqa: BLE001 - some sites expose no pages endpoint
        pages = []
    return _wp_list(session, url, "posts", {}) + pages


def fetch_wp_series(session: Session, url: str, jobs: int) -> Part:
    """Every post whose path is <prefix><number>, in numeric order: one book
    per chaptered work (Metropolitan Man, HPMOR chapters, ...)."""
    key = _wp_path_key(urlparse(url).path)
    if not key:
        raise ValueError(f"not a numbered series post: {url} (path must end in a number)")
    base = key[0]
    numbered = []
    for p in _wp_all(session, url):
        link = p.get("link") or ""
        k = _wp_path_key(urlparse(link).path) if link else None
        if k and k[0] == base:
            numbered.append((k[1], p))
    if not numbered:
        raise RuntimeError(f"no posts with path prefix {base!r}<n> at {url}")
    numbered.sort(key=lambda t: t[0])
    host = urlparse(url).netloc
    site = host[4:] if host.startswith("www.") else host
    first_title = strip_tags(numbered[0][1].get("title", {}).get("rendered") or "")
    title = re.sub(r"[,\s–-]+ch(?:apter)?\.?\s*\d+$", "", first_title, flags=re.I)
    title = re.sub(r"[,\s–-]+\d+$", "", title).strip(" ,-–:")
    if not title or title.lower().rstrip("s") == "chapter":
        title = base.strip("/").replace("-", " ").title()
    if title.lower().rstrip("s") in ("chapter", ""):
        title = _wp_site_name(session, url) or site
    posts = [wp_post(p, p.get("link") or url) for _, p in numbered]
    print(f"{title}: {len(posts)} chapters")
    return Part(uid=f"wp-{site}-{base.strip('/')}", url=url, site=site, title=title,
                author=_wp_author(session, url, posts), posts=posts, sections=[None] * len(posts))


def fetch_wp_site(session: Session, url: str) -> Part:
    """A whole WordPress blog as one book, posts in date order (e.g. Worm on
    parahuman.wordpress.com)."""
    host = urlparse(url).netloc
    site = host[4:] if host.startswith("www.") else host
    items = sorted(_wp_all(session, url), key=lambda p: p.get("date") or "")
    posts = [wp_post(p, p.get("link") or url) for p in items]
    if not posts:
        raise RuntimeError(f"no posts found at {url}")
    print(f"{site}: {len(posts)} posts")
    return Part(uid=f"wp-{site}", url=url, site=site, title=_wp_site_name(session, url) or site,
                author=_wp_author(session, url, posts), posts=posts, sections=[None] * len(posts))


def fetch_ffnet(session: Session, url: str, jobs: int) -> Part:
    """A FanFiction.Net story: the story page lists every chapter."""
    u = urlparse(url)
    m = re.match(r"/s/(\d+)/", u.path)
    sid = m.group(1)
    r = session.request("GET", url, headers=FF_HEADERS)
    soup = BeautifulSoup(r.text, "html.parser")
    title = strip_tags((soup.find("meta", property="og:title") or {}).get("content", "")) or f"FFNet story {sid}"
    title = re.sub(r"\s*Chapter\s+\d+.*$", "", title).strip(" -") or title
    author = soup.select_one('a[href^="/u/"]')
    chapters = sorted({int(n) for n in re.findall(rf"/s/{sid}/(\d+)/", r.text)})
    if not chapters:
        chapters = [1]

    def get_chapter(n: int) -> Post:
        ch_url = f"https://www.fanfiction.net/s/{sid}/{n}/"
        s = BeautifulSoup(session.request("GET", ch_url, headers=FF_HEADERS).text, "html.parser")
        body = s.select_one("#storytext")
        if body is None:
            raise RuntimeError(f"no story text in chapter {n} of {sid}")
        ch_title = strip_tags((s.find("meta", property="og:title") or {}).get("content", ""))
        ch_title = ch_title or f"Chapter {n}"
        return Post(title=ch_title, authors=[author.get_text(strip=True) if author else "Unknown"],
                    date="", html=body.decode_contents(), url=ch_url)

    with ThreadPoolExecutor(max_workers=jobs) as pool:
        posts = list(pool.map(get_chapter, chapters))
    print(f"{title} by {posts[0].authors[0]}: {len(posts)} chapters")
    return Part(uid=f"ffnet-{sid}", url=url, site="FanFiction.Net", title=title,
                author=posts[0].authors[0], posts=posts, sections=[None] * len(posts))


def page_body(soup: BeautifulSoup):
    """The element holding a page's text: the post content itself where the
    theme marks it (so navigation, dates and tags stay out), else the article."""
    for sel in ("article .entry-content", "article .article-content", "article .post-content"):
        body = soup.select_one(sel)
        if body and len(strip_tags(body.decode_contents())) >= MIN_CHAPTER_CHARS:
            return body
    return (soup.select_one("article") or soup.select_one("main")
            or soup.select_one(".post-content") or soup.select_one(".entry-content")
            or soup.select_one(".single-essay__main-content") or soup.body)


def page_title(soup: BeautifulSoup, url: str) -> str:
    """A page's own title. The first <h1> is often the site's name, so the
    headings that belong to the post come first."""
    for sel in ("h1.entry-title", "h1.article-title", "h1.post-title", "article h1"):
        h1 = soup.select_one(sel)
        if h1 and h1.get_text(strip=True):
            return strip_tags(h1.get_text())
    og = soup.find("meta", property="og:title")
    h1 = soup.select_one("h1")
    return (strip_tags(og.get("content", "") if og else "")
            or (strip_tags(h1.get_text()) if h1 else "")
            or (soup.title.get_text(strip=True) if soup.title else url))


def fetch_html(session: Session, url: str) -> Part:
    """A single arbitrary HTML page (Ghost blogs, static sites, ...)."""
    soup = page(session, url)
    body = page_body(soup)
    if body is None:
        raise RuntimeError("no content found; is this a post page?")
    body_text = strip_tags(body.decode_contents())
    if len(body_text) < MIN_CHAPTER_CHARS:
        _warn_empty(url, body_text, "page")
    title = page_title(soup, url)
    author_meta = soup.find("meta", attrs={"name": "author"})
    author = author_meta.get("content", "").strip() if author_meta else "Unknown"
    post = Post(title=title, authors=[author or "Unknown"], date=url_date(url),
                html=body.decode_contents(), url=url)
    return single(post, urlparse(url).netloc, og_image(soup))


def fetch_html_cat(session: Session, ref: str, jobs: int) -> Part:
    """An index page (e.g. a WordPress category archive with the REST API
    disabled): every link under the same path prefix becomes a chapter.
    Append #/path/ to the URL to choose a different link prefix than the
    page's own path (e.g. htmlcat:https://example.com/#/series/)."""
    url, _, path_filter = ref.partition("#")
    base = urlparse(url)
    if path_filter.startswith("re:"):
        path_re = re.compile(path_filter[3:])
        base_path = base.path if base.path.endswith("/") else base.path + "/"
    else:
        path_re = None
        base_path = (path_filter if path_filter.startswith("/") else base.path)
        base_path = base_path if base_path.endswith("/") else base_path + "/"

    def wanted(p: str) -> bool:
        if path_re:
            return bool(path_re.search(p))
        return p.startswith(base_path) and p != base_path
    links, seen, pagers = [], set(), [url]
    # Follow pagination (/page/2/, ...) of the index page itself.
    while pagers:
        try:
            index = page(session, pagers.pop())
        except Exception:  # noqa: BLE001 - a dead pagination link must not fail the book
            continue
        for a in index.find_all("a", href=True):
            u = urljoin(url, a["href"])
            p = urlparse(u)
            if p.netloc != base.netloc or any(x in p.path for x in ("/wp-admin", "/wp-login", "/feed", "/comments")):
                continue
            if "/page/" in p.path:
                if u not in seen:
                    seen.add(u)
                    pagers.append(u)
            elif wanted(p.path) and p.path not in seen:
                seen.add(p.path)
                links.append(u)
    # WordPress sitemaps list every post even when archives paginate away.
    for sm in (f"{base.scheme}://{base.netloc}/sitemap.xml", f"{base.scheme}://{base.netloc}/wp-sitemap.xml"):
        try:
            xml = session.request("GET", sm).text
        except Exception:  # noqa: BLE001 - sitemap is best-effort
            continue
        for loc in re.findall(r"<loc>([^<]+)</loc>", xml):
            p = urlparse(loc)
            if p.netloc == base.netloc and wanted(p.path) and p.path not in seen:
                seen.add(p.path)
                links.append(loc)
    if not links:
        raise RuntimeError(f"no chapter links found under {base_path} at {url}")
    soup = page(session, url)

    def get(u: str) -> Post | None:
        s = page(session, u)
        body = page_body(s)
        html_body = body.decode_contents() if body else ""
        # Sitemaps and index pages link landing or JS-only pages next to real
        # chapters (e.g. daystareld.com lists /hpmor-remix-1/ alongside
        # /blog/hpmor-remix-1/); those would become empty chapters.
        if len(strip_tags(html_body)) < MIN_CHAPTER_CHARS:
            _warn_empty(u, strip_tags(html_body))
            return None
        title = page_title(s, u)
        am = s.find("meta", attrs={"name": "author"})
        return Post(title=title, authors=[am.get("content", "").strip() or "Unknown"] if am else ["Unknown"],
                    date=url_date(u), html=html_body, url=u)

    with ThreadPoolExecutor(max_workers=jobs) as pool:
        posts = [p for p in pool.map(get, links) if p]
    if not posts:
        raise RuntimeError(f"no readable chapters found under {base_path} at {url}")
    og = soup.find("meta", property="og:title")
    # Prefer the index page's own title (og:title, then <title> minus site
    # name) over a path-derived one: a Blogger index page is
    # /p/significant-digits.html, which would name the book "P/Significant
    # Digits.Html".
    title = (strip_tags(og.get("content", "")) if og else "")
    if not title and soup.title:
        title = re.sub(r"\s*[|\u00b7:]\s*[^|\u00b7:]+$", "",
                       strip_tags(soup.title.get_text()), flags=re.UNICODE)
    if not title:
        title = base_path.strip("/").replace("-", " ").title()
    print(f"{title}: {len(posts)} chapters")
    return Part(uid=f"html-{base.netloc}{base_path}", url=url, site=base.netloc, title=title,
                author=posts[0].authors[0], posts=posts, sections=[None] * len(posts))


def fetch_dir(ref: str, source_url: str = "") -> Part:
    """A folder of chapter HTML files, in filename order, as one book (e.g. a
    folder of saved Royal Road chapters). A '*- complete.html' single-file
    version is skipped when per-chapter files are present."""
    d = Path(ref)
    if not d.is_dir():
        raise RuntimeError(f"not a directory: {ref}")
    files = [p for p in sorted(d.glob("*.htm*")) if "complete" not in p.name.lower()]
    if not files:
        big = next(d.glob("*complete*.htm*"), None)
        if big is None:
            raise RuntimeError(f"no .html chapter files in {d}")
        files = [big]
    posts = []
    for f in files:
        soup = BeautifulSoup(f.read_text(encoding="utf-8", errors="replace"), "html.parser")
        body = (soup.select_one(".chapter-content") or soup.select_one("main")
                or soup.select_one("article") or soup.body or soup)
        h1 = soup.select_one("h1.chapter") or soup.select_one("h1") or soup.select_one("title")
        title = h1.get_text(strip=True) if h1 else f.stem
        posts.append(Post(title=title, authors=["Unknown"], date="",
                          html=body.decode_contents(), url=source_url or f.name))
    title = d.name
    print(f"{title}: {len(posts)} chapters")
    return Part(uid=f"dir-{slugify(title)}", url=source_url or str(d), site="local",
                title=title, author="Unknown", posts=posts, sections=[None] * len(posts))


def fetch(session: Session, kind: str, ref: str, jobs: int) -> Part | None:
    if kind == "lw-sequence":
        return fetch_sequence(session, ref, jobs)
    if kind == "lw-post":
        return fetch_lw_post(session, ref)
    if kind == "wp-series":
        return fetch_wp_series(session, ref, jobs)
    if kind == "wp-site":
        return fetch_wp_site(session, ref)
    if kind == "ffnet":
        return fetch_ffnet(session, ref, jobs)
    if kind == "wp-post":
        return fetch_wp_post(session, ref)
    if kind == "html":
        return fetch_html(session, ref)
    if kind == "html-cat":
        return fetch_html_cat(session, ref, jobs)
    if kind == "dir":
        return fetch_dir(ref)
    return {"substack": fetch_substack, "ssc": fetch_ssc, "carlsmith": fetch_carlsmith}[kind](session, ref)


def write_book(session: Session, parts: list[Part], title: str, out: Path, jobs: int,
               author: str | None = None, force: bool = False,
               show_diff: bool = False) -> Path:
    """Write one EPUB. With one part it is a normal book; with several, each
    sequence or post becomes an entry of the table of contents. An existing
    file is only replaced when the new build's text differs and --force was
    given; otherwise the existing book is kept (with a warning, and a diff
    with --diff)."""
    combined = len(parts) > 1
    authors = [author] if author else list(dict.fromkeys(p.author for p in parts))
    if "Unknown" in authors:
        print("  warning: no author found; pass -a AUTHOR", file=sys.stderr)
    book = epub.EpubBook()
    book.set_identifier("-".join(p.uid for p in parts))
    book.set_title(title)
    for a in authors:
        book.add_author(a)
    book.set_language("en")
    for p in parts:
        book.add_metadata("DC", "source", p.url)
    for site in dict.fromkeys(p.site for p in parts):
        book.add_metadata("DC", "publisher", site)

    style = epub.EpubItem(uid="style", file_name="style/book.css", media_type="text/css", content=CSS)
    book.add_item(style)

    cover_url = next((p.cover_url for p in parts if p.cover_url), None)
    if cover_url:
        cover = fetch_image(session, cover_url)
        if cover:
            book.set_cover(f"cover.{READER_IMAGE_TYPES[cover.media_type]}", cover.content)

    # Parse every post, then fetch all distinct images in parallel.
    image_urls: dict = {}
    soups = []
    for p in parts:
        part_soups = []
        for post in p.posts:
            soup = clean_post_html(post.html, post.url)
            for img in soup.find_all("img", src=True):
                src = urljoin(post.url, img["src"])
                if urlparse(src).scheme in ("http", "https"):
                    image_urls.setdefault(src, None)
            part_soups.append(soup)
        soups.append(part_soups)
    urls = list(image_urls)
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        for src, im in zip(urls, pool.map(lambda u: fetch_image(session, u), urls)):
            image_urls[src] = im
    for im in {i.uid: i for i in image_urls.values() if i}.values():
        book.add_item(epub.EpubImage(uid=im.uid, file_name=im.file_name, media_type=im.media_type, content=im.content))

    spine, toc, n = ["nav"], [], 0
    for pi, (p, part_soups) in enumerate(zip(parts, soups), 1):
        if combined and len(p.posts) > 1:
            part_toc: list = []
            toc.append((epub.Section(p.title), part_toc))
        else:
            part_toc = toc
        if p.intro_html:
            intro = epub.EpubHtml(title=p.title if combined else "About this sequence",
                                  file_name=f"intro-{pi:02d}.xhtml", lang="en")
            intro.content = (f"<h1>{html.escape(p.title)}</h1><p class='byline'>{html.escape(p.author)}</p>"
                             f"{clean_post_html(p.intro_html, p.url)}")
            intro.add_item(style)
            book.add_item(intro)
            spine.append(intro)
            part_toc.append(intro)

        current = None
        for post, section_title, soup in zip(p.posts, p.sections, part_soups):
            n += 1
            for img in soup.find_all("img", src=True):
                im = image_urls.get(urljoin(post.url, img["src"]))
                if im:
                    img["src"] = im.file_name
                    for attr in ("srcset", "sizes", "data-src", "data-attrs"):
                        img.attrs.pop(attr, None)
            names = [author if author and a == "Unknown" else a for a in post.authors]
            byline = ", ".join(names) + (f" · {post.date}" if post.date else "")
            ch = epub.EpubHtml(title=post.title, file_name=f"post-{n:03d}.xhtml", lang="en")
            ch.content = (
                f"<h1 class='post-title'>{html.escape(post.title)}</h1>"
                f"<p class='byline'>{html.escape(byline)}</p>{soup}"
                f"<p class='source'>Source: <a href='{html.escape(post.url)}'>{html.escape(post.url)}</a></p>"
            )
            ch.add_item(style)
            book.add_item(ch)
            spine.append(ch)

            if section_title:
                if current is None or current[0].title != section_title:
                    current = (epub.Section(section_title), [])
                    part_toc.append(current)
                current[1].append(ch)
            else:
                current = None
                part_toc.append(ch)

    book.toc = toc
    book.spine = spine
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())

    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(f".{uuid.uuid4().hex[:8]}.tmp")
    epub.write_epub(str(tmp), book)
    if out.exists() and epub_texts(out) == epub_texts(tmp):
        tmp.unlink()
        print(f"  {out} exists with the same content, skipping")
        return out
    if out.exists():
        print(f"warning: {out} exists with different content", file=sys.stderr)
        if show_diff:
            for line in epub_diff(out, tmp):
                print(line)
        if not force:
            hint = "use --force to replace it" + ("" if show_diff
                                                  else " and --diff to see the changes")
            print(f"  keeping existing {out} ({hint})", file=sys.stderr)
            tmp.unlink()
            return out
    tmp.replace(out)
    images = sum(1 for i in image_urls.values() if i)
    print(f"  wrote {out} ({n} posts, {images} images)")
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="lw-epub",
        description="Build EPUB ebooks from LessWrong sequences and posts, Substack posts, "
                    "Slate Star Codex, joecarlsmith.com, WordPress sites and FanFiction.Net stories.",
    )
    ap.add_argument("sources", nargs="*", metavar="URL",
                    help="LessWrong sequence (or bare sequence id) or post, Substack post (including "
                         "custom domains like astralcodexten.com), slatestarcodex.com or joecarlsmith.com post, "
                         "WordPress post (hpmor.com, alexanderwales.com, *.wordpress.com, or wp:<url>), "
                         "wpseries:<url> for a whole numbered series, wpsite:<url> for a whole blog, "
                         "ffnet:<url> for a fanfiction.net story, html:<url> for any other web page, "
                         "dir:<folder> for a folder of saved chapter .html files")
    ap.add_argument("--from-html", type=Path, action="append", default=[], metavar="FILE",
                    help="also build every sequence linked from a saved HTML page (repeatable)")
    ap.add_argument("-o", "--output", type=Path, default=Path("."), help="output directory (default: .)")
    ap.add_argument("-j", "--jobs", type=int, default=4, help="parallel downloads (default: 4)")
    ap.add_argument("--delay", type=float, default=0.0, help="seconds to wait before each request (default: 0)")
    ap.add_argument("-f", "--force", action="store_true",
                    help="replace an existing book when the new build's content differs (without it, "
                         "the existing book is kept and only a warning is printed)")
    ap.add_argument("-d", "--diff", action="store_true",
                    help="when an existing book's content differs from the new build, print a "
                         "chapter-by-chapter text diff instead of overwriting (combine with --force "
                         "to show the diff and replace)")
    ap.add_argument("-c", "--combine", metavar="TITLE",
                    help="put everything given into one book with this title, one section per sequence")
    ap.add_argument("-a", "--author", help="author shown on the book (default: whoever wrote most of its posts)")
    ap.add_argument("-t", "--title-author", action="store_true",
                    help='name files "Title - Author.epub" instead of by slug')
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = ap.parse_args(argv)

    sources: list[tuple[str, str]] = []
    try:
        for s in args.sources:
            sources.append(resolve(s))
    except ValueError as e:
        ap.error(str(e))
    for f in args.from_html:
        sources += [("lw-sequence", sid) for sid in sequence_ids_from_html(f)]
    sources = list(dict.fromkeys(sources))
    if not sources:
        ap.error("give at least one URL or sequence id, or --from-html")

    session = Session(delay=args.delay)
    jobs = max(1, args.jobs)
    failed = 0

    if args.combine:
        parts = []
        for kind, ref in sources:
            try:
                part = fetch(session, kind, ref, jobs)
            except Exception as e:  # noqa: BLE001
                print(f"{ref}: failed: {e}", file=sys.stderr)
                return 1
            if part is None:
                return 1
            parts.append(part)
        if not args.author:
            # One author for the whole book: whoever wrote the most posts in it.
            writers = Counter(post.authors[0] for part in parts for post in part.posts)
            args.author = writers.most_common(1)[0][0] if writers else None
        out = args.output / book_filename(args.combine, args.author, args.title_author)
        write_book(session, parts, args.combine, out, jobs, args.author,
                    args.force, args.diff)
        return 0

    for kind, ref in sources:
        try:
            part = fetch(session, kind, ref, jobs)
            if part is None:
                failed += 1
                continue
            out = args.output / book_filename(part.title, args.author or part.author, args.title_author)
            write_book(session, [part], part.title, out, jobs, args.author,
                       args.force, args.diff)
        except Exception as e:  # noqa: BLE001 - keep going with the other books
            failed += 1
            print(f"{ref}: failed: {e}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
