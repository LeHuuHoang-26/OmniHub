"""HTML-to-Article / Markdown / Reader HTML extractor (lazy-imports BeautifulSoup)."""

from __future__ import annotations

import html as html_lib
import json
import re
from typing import Any
from urllib.parse import urljoin, urlparse

from .media_utils import upgrade_highres_image_url

_ARTICLE_SELECTORS: tuple[str, ...] = (
    "#chapter-c",
    ".chapter-c",
    "#content-chapter",
    ".chapter-content",
    "#chapter-content",
    ".reading-content",
    ".box-chap",
    ".truyen-content",
    ".vung-doc",
    ".noi-dung-chuong",
    ".fck_detail",
    ".detail-content",
    ".article-body",
    ".article-content",
    ".post-content",
    ".entry-content",
    ".markdown-body",
    "#mw-content-text .mw-parser-output",
    "article",
    "main",
    '[role="main"]',
)

_NOISE_SELECTORS: tuple[str, ...] = (
    "script",
    "style",
    "noscript",
    "template",
    "svg",
    "header",
    ".site-header",
    ".navbar",
    "nav",
    "footer",
    "aside",
    "form",
    "button",
    "input",
    "select",
    "textarea",
    ".ads",
    ".ad-box",
    ".advertisement",
    ".social-share",
    ".share-buttons",
    ".related-posts",
    ".related-news",
    ".comments",
    ".comment-section",
    "#comments",
    ".sidebar",
    ".breadcrumb",
    ".breadcrumbs",
    ".chapter-nav",
    ".chap-nav",
    ".chapter-control",
    ".nav-chapter",
    ".pagination",
    ".chapter-setting",
    "#chapter-nav-top",
    "#chapter-nav-bot",
    '[class*="breadcrumb"]',
    '[class*="chapter-nav"]',
    '[class*="nav-chap"]',
    '[id*="chapter-nav"]',
    '[aria-hidden="true"]',
)

_NAV_CHROME_ONLY_RE = re.compile(
    r"^(?:<<|>>|‹|›|«|»|chương\s*(?:trước|tiếp(?:\s*theo)?|sau)|danh\s*sách\s*chương|mục\s*lục|cài\s*đặt|báo\s*lỗi|đổi\s*giao\s*diện|[\s>|/·•-]+)+$",
    re.IGNORECASE,
)

_NEXT_CHAP_TEXT_RE = re.compile(
    r"(?:chương\s*(?:tiếp(?:\s*theo)?|sau|kế)|next\s*chapter|\bnext\b|tiếp\s*theo)",
    re.IGNORECASE,
)
_IMAGE_SKIP_RE = re.compile(
    r"(?:spacer|pixel|blank|1x1|favicon|emoji|smiley|avatar|logo-small|icon)",
    re.IGNORECASE,
)


def _clean_ws(text: str) -> str:
    return re.sub(r"[ \t\r\f\v]+", " ", (text or "")).strip()


def _pick_best_srcset(srcset_raw: str) -> str:
    best_url = ""
    best_score = -1.0
    for part in (srcset_raw or "").split(","):
        tokens = part.strip().split()
        if not tokens:
            continue
        candidate = tokens[0]
        score = 1.0
        if len(tokens) > 1:
            m = re.match(r"(\d+(?:\.\d+)?)(w|x)", tokens[1], re.I)
            if m:
                score = float(m.group(1)) * (1000.0 if m.group(2).lower() == "x" else 1.0)
        if score > best_score:
            best_score = score
            best_url = candidate
    return best_url


_HIGHRES_IMG_ATTRS: tuple[str, ...] = (
    "data-full-url",
    "data-full-src",
    "data-orig-file",
    "data-large-file",
    "data-original",
    "data-hires",
)
_STD_IMG_ATTRS: tuple[str, ...] = ("data-lazy-src", "data-src", "data-actualsrc", "src")
_IMG_URL_EXT_RE = re.compile(r"\.(?:jpe?g|png|webp|gif|avif|bmp)(?:$|[?#])", re.IGNORECASE)


def _pick_img_url(tag: Any, base_url: str) -> str:
    raw = ""
    # 1. Explicit high-resolution attributes first
    for attr in _HIGHRES_IMG_ATTRS:
        val = str(tag.get(attr) or "").strip()
        if val and not val.startswith("data:"):
            raw = val
            break

    # 2. Wrapping <a href="...full.jpg"> link around a thumbnail <img>
    if not raw and getattr(tag, "parent", None) is not None:
        parent = tag.parent
        if (getattr(parent, "name", "") or "").lower() == "a":
            href = str(parent.get("href") or "").strip()
            if href and not href.startswith("data:") and _IMG_URL_EXT_RE.search(href):
                raw = href

    # 3. <picture> sibling <source srcset/data-srcset>
    if not raw and getattr(tag, "parent", None) is not None and (getattr(tag.parent, "name", "") or "").lower() == "picture":
        for src_tag in tag.parent.find_all("source"):
            ss = str(src_tag.get("data-srcset") or src_tag.get("srcset") or "").strip()
            if ss:
                picked = _pick_best_srcset(ss)
                if picked and not picked.startswith("data:"):
                    raw = picked
                    break

    # 4. Tag's own data-srcset / srcset (prefer widest candidate over small src)
    if not raw:
        ss = str(tag.get("data-srcset") or tag.get("srcset") or "").strip()
        if ss:
            picked = _pick_best_srcset(ss)
            if picked and not picked.startswith("data:"):
                raw = picked

    # 5. Fallback to lazy-src or standard src
    if not raw:
        for attr in _STD_IMG_ATTRS:
            val = str(tag.get(attr) or "").strip()
            if val and not val.startswith("data:"):
                raw = val
                break

    if not raw or raw.startswith("data:"):
        return ""
    resolved = urljoin(base_url, raw)
    parsed = urlparse(resolved)
    if parsed.scheme not in ("http", "https"):
        return ""
    if _IMAGE_SKIP_RE.search(resolved):
        return ""
    # Skip tiny fixed pixel badges if explicitly declared <= 36px
    for dim_attr in ("width", "height"):
        val = str(tag.get(dim_attr) or "").strip().rstrip("px")
        if val.isdigit() and 0 < int(val) <= 36:
            return ""
    return upgrade_highres_image_url(resolved)


def _extract_jsonld_article(soup: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    for sc in soup.find_all("script", attrs={"type": re.compile(r"ld\+json", re.I)}):
        raw = sc.string or sc.get_text() or ""
        if not raw.strip():
            continue
        try:
            data = json.loads(raw)
        except Exception:
            continue
        queue = data if isinstance(data, list) else [data]
        while queue:
            obj = queue.pop(0)
            if not isinstance(obj, dict):
                continue
            if "@graph" in obj and isinstance(obj["@graph"], list):
                queue.extend(obj["@graph"])
            t = obj.get("@type")
            types = {str(x).lower() for x in (t if isinstance(t, list) else [t]) if x}
            if types & {"article", "newsarticle", "blogposting", "techarticle", "report", "creativework"}:
                if obj.get("headline") and not out.get("title"):
                    out["title"] = _clean_ws(str(obj["headline"]))
                if obj.get("datePublished") and not out.get("published_at"):
                    out["published_at"] = str(obj["datePublished"]).strip()[:32]
                auth = obj.get("author")
                if auth and not out.get("author"):
                    if isinstance(auth, list) and auth:
                        auth = auth[0]
                    if isinstance(auth, dict) and auth.get("name"):
                        out["author"] = _clean_ws(str(auth["name"]))
                    elif isinstance(auth, str):
                        out["author"] = _clean_ws(auth)
                if obj.get("description") and not out.get("description"):
                    out["description"] = _clean_ws(str(obj["description"]))
                out["is_article_schema"] = "1"
    return out


def _detect_next_chapter_url(soup: Any, base_url: str) -> str:
    rel_next = soup.find("a", attrs={"rel": lambda v: v and "next" in (v if isinstance(v, list) else [v])})
    if rel_next and rel_next.get("href"):
        u = urljoin(base_url, str(rel_next["href"]))
        if urlparse(u).scheme in ("http", "https"):
            return u
    for sel in ("#next_chap", ".next-chap", "a.next-chapter", ".chapter-nav a.next", "a#next"):
        el = soup.select_one(sel)
        if el and el.get("href"):
            u = urljoin(base_url, str(el["href"]))
            if urlparse(u).scheme in ("http", "https"):
                return u
    for a in soup.find_all("a", href=True):
        txt = _clean_ws(a.get_text(" ", strip=True))
        if txt and len(txt) <= 40 and _NEXT_CHAP_TEXT_RE.search(txt):
            href = str(a["href"]).strip()
            if href and not href.startswith(("#", "javascript:")):
                u = urljoin(base_url, href)
                if urlparse(u).scheme in ("http", "https") and u != base_url:
                    return u
    return ""


def _collect_embedded_videos(soup: Any, base_url: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()

    def _add(raw_u: str) -> None:
        if not raw_u or raw_u.startswith(("data:", "blob:")):
            return
        abs_u = urljoin(base_url, raw_u.strip())
        if urlparse(abs_u).scheme in ("http", "https") and abs_u not in seen:
            seen.add(abs_u)
            found.append(abs_u)

    for vid in soup.find_all("video"):
        _add(str(vid.get("src") or ""))
        for src in vid.find_all("source"):
            _add(str(src.get("src") or ""))
    for ifr in soup.find_all("iframe"):
        s = str(ifr.get("src") or ifr.get("data-src") or "")
        if any(dom in s.lower() for dom in ("youtube.com/embed", "youtu.be", "player.vimeo.com", "facebook.com/plugins/video")):
            _add(s)
    return found


def _node_to_markdown(node: Any, base_url: str, *, list_depth: int = 0) -> str:
    from bs4.element import Comment, NavigableString, Tag

    if isinstance(node, Comment):
        return ""
    if isinstance(node, NavigableString):
        txt = re.sub(r"\s+", " ", str(node))
        return txt

    if not isinstance(node, Tag):
        return ""

    name = (node.name or "").lower()
    if name in ("script", "style", "noscript", "svg", "nav", "footer", "aside", "form", "button"):
        return ""

    if name == "br":
        return "  \n"
    if name == "hr":
        return "\n\n---\n\n"
    if name == "img":
        img_u = _pick_img_url(node, base_url)
        if not img_u:
            return ""
        alt = _clean_ws(str(node.get("alt") or "")).replace("[", "").replace("]", "")
        return f"\n\n![{alt}]({img_u})\n\n"

    if name == "pre":
        code_el = node.find("code")
        lang = ""
        if code_el and code_el.get("class"):
            for cls in code_el.get("class"):
                if str(cls).startswith("language-"):
                    lang = str(cls)[9:]
                    break
        code_text = (code_el or node).get_text("\n")
        return f"\n\n```{lang}\n{code_text.strip()}\n```\n\n"

    if name == "code" and node.parent and (node.parent.name or "").lower() != "pre":
        inner = _clean_ws(node.get_text(" ", strip=True))
        return f"`{inner}`" if inner else ""

    if name == "table":
        rows: list[list[str]] = []
        for tr in node.find_all("tr"):
            cells = [
                _clean_ws(td.get_text(" ", strip=True)).replace("|", "\\|")
                for td in tr.find_all(["th", "td"])
            ]
            if cells:
                rows.append(cells)
        if not rows:
            return ""
        cols = max(len(r) for r in rows)
        norm = [r + [""] * (cols - len(r)) for r in rows]
        lines = [
            "| " + " | ".join(norm[0]) + " |",
            "| " + " | ".join(["---"] * cols) + " |",
        ]
        for r in norm[1:]:
            lines.append("| " + " | ".join(r) + " |")
        return "\n\n" + "\n".join(lines) + "\n\n"

    children_md = "".join(_node_to_markdown(ch, base_url, list_depth=list_depth) for ch in node.children)

    if name in ("h1", "h2", "h3", "h4", "h5", "h6"):
        lvl = min(4, int(name[1]))
        txt = _clean_ws(children_md)
        return f"\n\n{'#' * lvl} {txt}\n\n" if txt else ""

    if name == "blockquote":
        lines = [ln.strip() for ln in children_md.strip().splitlines() if ln.strip()]
        if not lines:
            return ""
        quoted = "\n".join(f"> {ln}" for ln in lines)
        return f"\n\n{quoted}\n\n"

    if name in ("ul", "ol"):
        items: list[str] = []
        idx = 1
        for li in node.find_all("li", recursive=False):
            body = "".join(_node_to_markdown(ch, base_url, list_depth=list_depth + 1) for ch in li.children)
            body = re.sub(r"\n{2,}", "\n", body).strip()
            if not body:
                continue
            indent = "  " * list_depth
            prefix = f"{idx}. " if name == "ol" else "- "
            items.append(f"{indent}{prefix}{body}")
            idx += 1
        return "\n\n" + "\n".join(items) + "\n\n" if items else ""

    if name in ("strong", "b"):
        txt = children_md.strip()
        return f"**{txt}**" if txt else ""
    if name in ("em", "i"):
        txt = children_md.strip()
        return f"*{txt}*" if txt else ""
    if name == "a":
        txt = _clean_ws(children_md)
        href = str(node.get("href") or "").strip()
        if not txt:
            return children_md
        if href and not href.startswith(("#", "javascript:")):
            abs_u = urljoin(base_url, href)
            if urlparse(abs_u).scheme in ("http", "https") and "![" not in children_md:
                return f"[{txt}]({abs_u})"
        return txt

    if name in ("p", "figcaption", "figure", "section", "article", "div"):
        cleaned = children_md.strip()
        if not cleaned:
            return ""
        if name == "p" or re.search(r"^(?:p|figure)$", name):
            return f"\n\n{cleaned}\n\n"
        return f"\n{cleaned}\n"

    return children_md


def _sanitize_reader_body_html(root: Any, base_url: str) -> str:
    """Return clean HTML fragment for Reader screenshot mode without scripts/handlers/ads."""
    for tag in root.find_all(["script", "style", "noscript", "iframe", "form", "button", "input"]):
        tag.decompose()
    for tag in root.find_all(True):
        attrs = dict(tag.attrs or {})
        clean_attrs: dict[str, Any] = {}
        for k, v in attrs.items():
            kl = str(k).lower()
            if kl.startswith("on") or kl in ("style", "srcset", "data-srcset", "loading"):
                continue
            if kl in ("href", "src"):
                clean_attrs[k] = urljoin(base_url, str(v))
            elif kl in ("colspan", "rowspan", "alt", "title"):
                clean_attrs[k] = v
        if (tag.name or "").lower() == "img":
            real_src = _pick_img_url(tag, base_url)
            if not real_src:
                tag.decompose()
                continue
            clean_attrs = {"src": real_src, "alt": str(attrs.get("alt") or "")}
        tag.attrs = clean_attrs
    return root.decode_contents()


def build_reader_html(
    title: str,
    *,
    body_html: str,
    url: str = "",
    author: str = "",
    published_at: str = "",
    site_name: str = "",
    description: str = "",
) -> str:
    """Build crisp distraction-free HTML document for Full-Page & Sliced PNG capture."""
    meta_parts = [p for p in (site_name, author, published_at) if p]
    meta_line = " · ".join(meta_parts)
    lead_html = f'<p class="lead">{html_lib.escape(description)}</p>' if description else ""
    source_html = (
        f'<div class="src-url">Nguồn: {html_lib.escape(url)}</div>' if url else ""
    )
    return f"""<!doctype html>
<html lang="vi">
<head>
  <meta charset="UTF-8" />
  <title>{html_lib.escape(title)}</title>
  <style>
    * {{ box-sizing: border-box; }}
    html, body {{
      margin: 0;
      padding: 0;
      background: #FBF9F5;
      color: #1F1B18;
      font-family: "Segoe UI", system-ui, -apple-system, sans-serif;
      font-size: 19px;
      line-height: 1.72;
      -webkit-font-smoothing: antialiased;
    }}
    .page {{
      max-width: 820px;
      margin: 0 auto;
      padding: 44px 48px 56px;
      background: #FFFFFF;
      min-height: 100vh;
      box-shadow: 0 0 0 1px rgba(0, 0, 0, 0.05);
    }}
    .meta {{
      font-size: 13.5px;
      font-weight: 600;
      color: #C45338;
      letter-spacing: 0.2px;
      margin-bottom: 10px;
    }}
    h1.article-title {{
      font-size: 31px;
      line-height: 1.28;
      margin: 0 0 14px;
      color: #171412;
      font-weight: 800;
    }}
    .lead {{
      font-size: 18px;
      line-height: 1.6;
      color: #4E463F;
      font-weight: 500;
      padding: 12px 16px;
      border-left: 3.5px solid #E26346;
      background: #FAF5EE;
      border-radius: 6px;
      margin: 0 0 24px;
    }}
    .article-body h1, .article-body h2, .article-body h3, .article-body h4 {{
      color: #1A1614;
      line-height: 1.35;
      margin: 26px 0 10px;
    }}
    .article-body h2 {{ font-size: 24px; }}
    .article-body h3 {{ font-size: 20px; }}
    .article-body p {{ margin: 0 0 16px; }}
    .article-body img {{
      display: block;
      max-width: 100%;
      height: auto;
      margin: 20px auto;
      border-radius: 8px;
    }}
    .article-body figure {{
      margin: 22px 0;
      text-align: center;
    }}
    .article-body figcaption {{
      font-size: 13.5px;
      color: #6B6259;
      margin-top: 6px;
    }}
    .article-body blockquote {{
      margin: 18px 0;
      padding: 10px 18px;
      border-left: 3px solid #C9B9A6;
      color: #463E37;
      background: #F7F3EC;
      border-radius: 4px;
    }}
    .article-body pre {{
      background: #1D1A18;
      color: #F4EDE4;
      padding: 14px 16px;
      border-radius: 8px;
      overflow-x: auto;
      font-family: Consolas, monospace;
      font-size: 14px;
      line-height: 1.5;
    }}
    .article-body code {{
      font-family: Consolas, monospace;
      font-size: 0.88em;
      background: #F1EAE0;
      padding: 1px 5px;
      border-radius: 4px;
    }}
    .article-body pre code {{
      background: transparent;
      padding: 0;
    }}
    .article-body table {{
      width: 100%;
      border-collapse: collapse;
      margin: 18px 0;
      font-size: 15px;
    }}
    .article-body th, .article-body td {{
      border: 1px solid #DFD5C7;
      padding: 8px 10px;
      text-align: left;
    }}
    .article-body th {{
      background: #F4EDE4;
      font-weight: 700;
    }}
    .src-url {{
      margin-top: 32px;
      padding-top: 14px;
      border-top: 1px solid #EAE1D5;
      font-size: 12.5px;
      color: #7D7369;
      word-break: break-all;
    }}
  </style>
</head>
<body>
  <main class="page">
    {f'<div class="meta">{html_lib.escape(meta_line)}</div>' if meta_line else ""}
    <h1 class="article-title">{html_lib.escape(title)}</h1>
    {lead_html}
    <div class="article-body">{body_html}</div>
    {source_html}
  </main>
</body>
</html>"""


def _select_custom_root(work: Any, selectors: list[str] | None, start_selector: str, end_selector: str) -> Any | None:
    """Build a focused BeautifulSoup container from Visual Picker selectors or start-downward rule."""
    clean_sels = [str(s).strip() for s in (selectors or []) if str(s).strip()]
    if clean_sels:
        chosen: list[Any] = []
        seen_ids: set[int] = set()
        for sel in clean_sels:
            try:
                matches = work.select(sel)
            except Exception:
                matches = []
            for el in matches:
                if id(el) not in seen_ids:
                    seen_ids.add(id(el))
                    chosen.append(el)
        # Drop nested descendants if an ancestor was already selected
        filtered: list[Any] = []
        for el in chosen:
            if any(id(anc) in seen_ids for anc in getattr(el, "parents", [])):
                continue
            filtered.append(el)
        if filtered:
            box = work.new_tag("div", attrs={"class": "lnkscan-custom-root"})
            for el in filtered:
                box.append(el)
            return box

    if start_selector:
        try:
            start_el = work.select_one(start_selector)
        except Exception:
            start_el = None
        if start_el is not None:
            end_el = None
            if end_selector:
                try:
                    end_el = work.select_one(end_selector)
                except Exception:
                    end_el = None
            box = work.new_tag("div", attrs={"class": "lnkscan-custom-root"})
            cur = start_el
            collected: list[Any] = []
            # Walk siblings from start_el forward; if few siblings, lift up one non-body parent if needed
            while cur is not None:
                if getattr(cur, "name", None):
                    if end_el is not None and cur is end_el:
                        break
                    collected.append(cur)
                cur = cur.next_sibling
            # Include parent's next siblings when start_el sits inside a small wrapper heading block
            parent = start_el.parent
            while parent is not None and getattr(parent, "name", None) not in ("body", "html", "[document]") and len(collected) <= 2:
                sib = parent.next_sibling
                while sib is not None:
                    if getattr(sib, "name", None):
                        if end_el is not None and sib is end_el:
                            break
                        collected.append(sib)
                    sib = sib.next_sibling
                parent = parent.parent
            for el in collected:
                box.append(el)
            if _clean_ws(box.get_text(" ", strip=True)):
                return box
    return None


def _strip_inline_nav_chrome(root: Any) -> None:
    """Drop tiny prev/next/breadcrumb navigation fragments left inside article containers."""
    for el in list(root.find_all(["div", "p", "ul", "span", "a"])):
        if getattr(el, "decomposed", False) or el.parent is None:
            continue
        if el.find(["img", "video", "table", "pre", "blockquote"]):
            continue
        txt = _clean_ws(el.get_text(" ", strip=True))
        if not txt:
            continue
        if len(txt) <= 80 and _NAV_CHROME_ONLY_RE.match(txt):
            el.decompose()


def extract_article_from_html(
    html_text: str,
    url: str,
    *,
    custom_selectors: list[str] | None = None,
    start_selector: str = "",
    end_selector: str = "",
) -> dict[str, Any]:
    """Parse HTML page into clean article metadata, Markdown text, images, embedded videos, and Reader HTML."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html_text or "", "html.parser")
    meta: dict[str, str] = {}
    for m in soup.find_all("meta"):
        k = str(m.get("property") or m.get("name") or "").strip().lower()
        v = str(m.get("content") or "").strip()
        if k and v and k not in meta:
            meta[k] = html_lib.unescape(v)

    ld = _extract_jsonld_article(soup)
    raw_title = (
        ld.get("title")
        or meta.get("og:title")
        or meta.get("twitter:title")
        or (_clean_ws(soup.title.get_text(" ", strip=True)) if soup.title else "")
        or url
    )
    title = _clean_ws(raw_title)
    author = ld.get("author") or meta.get("author") or meta.get("article:author") or ""
    published_at = ld.get("published_at") or meta.get("article:published_time") or meta.get("pubdate") or ""
    site_name = meta.get("og:site_name") or urlparse(url).netloc
    description = _clean_ws(ld.get("description") or meta.get("og:description") or meta.get("description") or "")
    og_image = urljoin(url, meta["og:image"]) if meta.get("og:image") else ""
    og_video = urljoin(url, meta.get("og:video:secure_url") or meta.get("og:video") or "") if (meta.get("og:video:secure_url") or meta.get("og:video")) else ""

    next_chapter_url = _detect_next_chapter_url(soup, url)
    embedded_videos = _collect_embedded_videos(soup, url)
    if og_video and og_video not in embedded_videos:
        embedded_videos.insert(0, og_video)

    # Work on a cloned/clean tree so noise removal never alters earlier detections
    work = BeautifulSoup(html_text or "", "html.parser")
    for sel in _NOISE_SELECTORS:
        for el in work.select(sel):
            el.decompose()

    root = _select_custom_root(work, custom_selectors, start_selector, end_selector)
    region_applied = root is not None
    best_len = 0
    if root is None:
        for sel in _ARTICLE_SELECTORS:
            for cand in work.select(sel):
                txt_len = len(_clean_ws(cand.get_text(" ", strip=True)))
                if txt_len > best_len and txt_len >= 120:
                    best_len = txt_len
                    root = cand
            if root is not None and best_len >= 320:
                break

    if root is None:
        # Fallback: score container blocks by paragraph text density
        best_score = 0
        for block in work.find_all(["div", "section", "td"]):
            p_len = sum(len(_clean_ws(p.get_text(" ", strip=True))) for p in block.find_all("p", recursive=True))
            if p_len > best_score and p_len >= 160:
                best_score = p_len
                root = block

    if root is None:
        root = work.body or work

    if not region_applied:
        _strip_inline_nav_chrome(root)

    # Collect high-resolution images inside main article root
    photo_urls: list[str] = []
    seen_photos: set[str] = set()
    for img in root.find_all("img"):
        u = _pick_img_url(img, url)
        if u and u not in seen_photos:
            seen_photos.add(u)
            photo_urls.append(u)
    if not photo_urls and og_image and urlparse(og_image).scheme in ("http", "https"):
        photo_urls.append(og_image)

    body_md = _node_to_markdown(root, url)
    body_md = re.sub(r"\n{3,}", "\n\n", body_md).strip()
    no_img_md = re.sub(r"!\[[^\]]*\]\([^\)]*\)", " ", body_md)
    plain_text = re.sub(r"[`*_>#|\-\[\]\(\)!]+", " ", no_img_md)
    plain_words = [w for w in plain_text.split() if w]
    char_count = len(_clean_ws(plain_text))

    is_article = bool(
        ld.get("is_article_schema")
        or meta.get("og:type", "").lower() == "article"
        or bool(next_chapter_url)
        or char_count >= 280
        or len(plain_words) >= 55
    )

    body_html = _sanitize_reader_body_html(root, url)
    header_lines = [f"# {title}", ""]
    meta_info = [x for x in (f"Nguồn: {site_name}" if site_name else "", f"Tác giả: {author}" if author else "", f"Ngày: {published_at}" if published_at else "", f"URL: {url}" if url else "") if x]
    if meta_info:
        header_lines.append(" · ".join(meta_info))
        header_lines.append("")
    if description and description not in body_md[: len(description) + 120]:
        header_lines.append(f"> {description}")
        header_lines.append("")
    full_markdown = "\n".join(header_lines) + body_md + "\n"

    reader_html = build_reader_html(
        title,
        body_html=body_html,
        url=url,
        author=author,
        published_at=published_at,
        site_name=site_name,
        description=description if description and description not in body_md[: len(description) + 120] else "",
    )

    return {
        "title": title,
        "author": author,
        "published_at": published_at,
        "site_name": site_name,
        "description": description,
        "og_image": og_image or (photo_urls[0] if photo_urls else ""),
        "photo_urls": photo_urls,
        "embedded_videos": embedded_videos,
        "next_chapter_url": next_chapter_url,
        "is_webnovel": bool(next_chapter_url),
        "is_article": is_article,
        "region_applied": region_applied,
        "word_count": len(plain_words),
        "char_count": char_count,
        "markdown": full_markdown,
        "body_markdown": body_md,
        "body_html": body_html,
        "reader_html": reader_html,
    }
