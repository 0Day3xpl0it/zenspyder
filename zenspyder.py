#!/usr/bin/env python3
"""
zenspyder - a fast, katana-style web crawler / spider in Python.

Features (mirroring ProjectDiscovery katana):
  * asyncio worker pool with global rate limiting       (-c / -rl)
  * breadth-first crawl with max depth                  (-d)
  * scope control: rdn / fqdn / dn + regex in/out scope (-fs / -cs / -cos)
  * endpoint extraction from HTML (20+ tag/attr pairs), forms, inline JS,
    external JS files and JSON responses               (-jc on by default)
  * known files: robots.txt and sitemap.xml (recursive) (-kf)
  * optional headless mode (Playwright/Chromium) that renders pages and
    captures XHR/fetch requests                         (-hl)
  * URL normalisation + de-duplication, optional "same params" dedup (-iqp)
  * plain, field or JSONL output                        (-f / -j / -o)

Install (see README.md):
    pipx install ".[headless]"        # from the source folder; plain "." skips headless
    zenspyder-install-browser         # Chromium for --headless (optional: the first -hl run downloads it)
    zenspyder-install-jsluice         # optional: build jsluice for -jsl
Falls back to the standard library if aiohttp / lxml are not installed.

Changes:
  2.1.2  -j no longer keeps printed lines in memory or the resume file; -mdc/-fdc handle quoted || and &&,
         compile regexes once and no longer lowercase them; soft-404 detection ignores echoed paths and ids.
  2.1.1  Corrected 429 logic: a burst of 429s slows a host down once, and the rate recovers afterwards.

Only crawl targets you own or are authorised to test.
"""
from __future__ import annotations

__version__ = "2.1.2"

import argparse
import asyncio
import gzip
import hashlib
import io
import ipaddress
import json
import os
import random
import re
import shutil
import subprocess
import tempfile
import ssl
import sys
import time
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from html.parser import HTMLParser
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlsplit, urlunsplit

try:
    import aiohttp  # type: ignore
except ImportError:  # pragma: no cover
    aiohttp = None
try:
    import lxml.html  # type: ignore
except ImportError:  # pragma: no cover
    lxml = None
try:
    import tldextract  # type: ignore
except ImportError:  # pragma: no cover
    tldextract = None

# User-Agent: by default one browser UA is picked at random per run (-ua random); zenspyder never sends its own name.
# Chromium-family entries come first so headless mode (a real Chromium) can pick a UA that matches its engine.
_CHROME = "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"
CHROMIUM_UAS = (
    f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) {_CHROME}",
    f"Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) {_CHROME}",
    f"Mozilla/5.0 (X11; Linux x86_64) {_CHROME}",
    f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) {_CHROME} Edg/158.0.0.0",
)
BROWSER_UAS = CHROMIUM_UAS + (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:161.0) Gecko/20100101 Firefox/161.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:161.0) Gecko/20100101 Firefox/161.0",
    "Mozilla/5.0 (X11; Linux x86_64; rv:161.0) Gecko/20100101 Firefox/161.0",
)


def random_user_agent(chromium_only: bool = False) -> str:
    """A current desktop browser User-Agent, chosen at random."""
    return random.choice(CHROMIUM_UAS if chromium_only else BROWSER_UAS)


DEFAULT_UA = "random"

# Discovered and reported, but never fetched (like katana's default extension filter)
STATIC_EXT = {
    "png", "jpg", "jpeg", "gif", "svg", "ico", "webp", "bmp", "tif", "tiff", "avif",
    "woff", "woff2", "ttf", "eot", "otf", "css", "mp3", "mp4", "avi", "mov", "webm",
    "wav", "ogg", "flv", "pdf", "zip", "gz", "tar", "rar", "7z", "exe", "dmg", "iso",
    "doc", "docx", "xls", "xlsx", "ppt", "pptx",
}
URL_ATTRS = {
    "href", "src", "action", "data", "formaction", "poster", "background",
    "codebase", "cite", "longdesc", "manifest", "ping", "data-src", "data-href",
    "data-url", "data-original", "lowsrc", "dynsrc",
}

# ----------------------------------------------------------------------------
# JavaScript / text endpoint extraction (LinkFinder-style, tuned to cut noise)
# ----------------------------------------------------------------------------
JS_ENDPOINT_RE = re.compile(r"""
    (?:"|'|`)
    (
        (?:[a-zA-Z][a-zA-Z0-9+.\-]{1,9}:)?//[^"'`\s<>\\]{3,}                  # absolute / protocol-relative
      | (?:/|\.\./|\./)[^"'`\s<>(){}\[\],;|*\\][^"'`\s<>(){}\[\],;|\\]*      # /relative ./path ../path
      | [a-zA-Z0-9_\-/]+/[a-zA-Z0-9_\-/.]+\.(?:[a-zA-Z]{1,4}|action)(?:[?#][^"'`\s]*)?  # dir/file.ext
      | [a-zA-Z0-9_\-]+/[a-zA-Z0-9_\-/]{3,}(?:[?#][^"'`\s]*)?               # api/v1/users
      | [a-zA-Z0-9_\-]+\.(?:php|aspx?|jsp|json|action|html?|js|txt|xml|cgi|do)(?:[?#][^"'`\s]*)?
    )
    (?:"|'|`)
""", re.X)
MIME_RE = re.compile(r"^(?:application|text|image|audio|video|font|multipart|model)/", re.I)
NUMERIC_RE = re.compile(r"^[\d/.\-:]+$")
# "/R30EdY8zTfXJvU92DbcNg==" style tokens: base64 padding at the end of a single path segment
BASE64ISH_RE = re.compile(r"^/?[A-Za-z0-9+]{8,}={1,2}$")
SITEMAP_LOC_RE = re.compile(r"<loc>\s*(?:<!\[CDATA\[)?\s*([^<\s\]]+)\s*(?:\]\]>)?\s*</loc>", re.I)
RSS_LINK_RE = re.compile(r"<link>\s*(?:<!\[CDATA\[)?\s*(https?://[^<\s\]]+)", re.I)
ATOM_LINK_RE = re.compile(r"<link\b[^>]*\bhref=[\"']([^\"']+)[\"']", re.I)
META_REFRESH_RE = re.compile(r"url\s*=\s*['\"]?([^'\";]+)", re.I)
SOURCEMAP_RE = re.compile(r"//[#@]\s*sourceMappingURL=([^\s'\"]+)")
# SPA router tables:  {path: "/about"}   <Route path="/x">   <Link to="/y">   router.push('/z')
ROUTE_RE = re.compile(r"""(?:\bpath\s*[:=]\s*|\bto\s*=\s*|\bhref\s*[:=]\s*|\.(?:push|replace|navigate)\(\s*)
                          \{?["'`](/[A-Za-z0-9_\-/.:%]*)["'`]""", re.X)
LINK_HDR_RE = re.compile(r"<([^>]+)>")
URLISH_KEYS = {"url", "href", "@id", "src", "link", "path", "uri", "canonical", "permalink",
               "contenturl", "embedurl", "sameas", "mainentityofpage", "image", "thumbnailurl"}
KNOWN_FILES = ("robots.txt", "sitemap.xml", "sitemap_index.xml", "wp-sitemap.xml",
               ".well-known/security.txt", "manifest.json", "site.webmanifest",
               "feed", "rss.xml", "atom.xml", "wp-json/")
INTERSTITIAL_RE = re.compile(r"<title>\s*(?:Just a moment\.\.\.|Attention Required! \| Cloudflare|Checking your browser)", re.I)
BLOCK_BODY_RE = re.compile(r"__cf_chl_|cdn-cgi/challenge-platform|g-recaptcha|h-captcha|hcaptcha|"
                           r"Just a moment\.\.\.|Attention Required! \| Cloudflare|"
                           r"Access Denied.{0,80}(?:Akamai|Imperva|Incapsula)|Request unsuccessful\. Incapsula", re.I | re.S)


def walk_json(obj, out: list[str] | None = None, key: str = "") -> list[str]:
    """Collect URL-ish strings from parsed JSON (JSON-LD, __NEXT_DATA__, API responses)."""
    out = [] if out is None else out
    if isinstance(obj, dict):
        for k, v in obj.items():
            walk_json(v, out, str(k).lower())
    elif isinstance(obj, list):
        for v in obj:
            walk_json(v, out, key)
    elif isinstance(obj, str) and 1 < len(obj) <= 400 and not any(c in obj for c in " \n\t<>{}"):
        if obj.startswith(("http://", "https://", "//")) or (obj.startswith("/") and not obj.startswith("/*")) \
                or (key in URLISH_KEYS and "/" in obj and not MIME_RE.match(obj)):
            out.append(obj)
    return out


def json_endpoints(text: str) -> list[str]:
    try:
        return walk_json(json.loads(text))
    except ValueError:
        return []


def detect_block(status: int, headers: dict[str, str], body: bytes) -> str:
    """Label bot-protection / challenge pages so they are reported, not parsed. Never bypassed.

    Cloudflare injects /cdn-cgi/challenge-platform scripts into perfectly normal 200 pages, so those
    strings only count on error statuses; on a 200 only an unmistakable interstitial title does.
    """
    if headers.get("cf-mitigated") == "challenge":
        return "cloudflare"
    if "html" not in headers.get("content-type", ""):
        return ""
    server = headers.get("server", "").lower()
    head = body[:20000].decode("utf-8", errors="replace")
    if status in (401, 403, 429, 503):
        m = BLOCK_BODY_RE.search(head)
        if m:
            low = m.group(0).lower()
            if "captcha" in low:
                return "captcha"
            if any(x in low for x in ("cf", "cloudflare", "just a moment", "cdn-cgi")):
                return "cloudflare"
            return "waf"
        if status == 403 and any(x in server for x in ("cloudflare", "akamai", "sucuri", "imperva")):
            return "waf"
    elif status == 200 and len(body) < 20000 and INTERSTITIAL_RE.search(head):
        return "cloudflare"
    return ""


TZ_RE = re.compile(r"^/?(?:Africa|America|Antarctica|Arctic|Asia|Atlantic|Australia|Europe|Indian|Pacific|Etc|US)"
                   r"/[A-Za-z_\-+0-9/]+$")


def is_junk_endpoint(s: str) -> bool:
    """Strings that look like paths but are not: '/$', '/&', 'America/Chicago', bare symbols..."""
    path = re.split(r"[?#]", s, maxsplit=1)[0]
    return (not re.search(r"[A-Za-z0-9]", path) or TZ_RE.match(path) is not None
            or len(path.strip("/")) < 2 and not path.startswith(("http", "//")))


TECH_HEADERS = [
    ("server", r"nginx", "Nginx"), ("server", r"apache", "Apache"), ("server", r"cloudflare", "Cloudflare"),
    ("server", r"microsoft-iis", "IIS"), ("server", r"openresty", "OpenResty"), ("server", r"litespeed", "LiteSpeed"),
    ("server", r"caddy", "Caddy"), ("server", r"gunicorn", "Gunicorn"), ("server", r"vercel", "Vercel"),
    ("x-powered-by", r"php", "PHP"), ("x-powered-by", r"express", "Express"), ("x-powered-by", r"asp\.net", "ASP.NET"),
    ("x-powered-by", r"next\.js", "Next.js"), ("x-powered-by", r"wp engine", "WP Engine"),
    ("set-cookie", r"phpsessid", "PHP"), ("set-cookie", r"laravel_session", "Laravel"),
    ("set-cookie", r"connect\.sid", "Express"), ("set-cookie", r"jsessionid", "Java"),
    ("set-cookie", r"asp\.net_sessionid", "ASP.NET"), ("set-cookie", r"__cf_bm|cf_clearance", "Cloudflare"),
    ("cf-ray", r".", "Cloudflare"), ("x-vercel-id", r".", "Vercel"), ("x-amz-cf-id", r".", "Amazon CloudFront"),
    ("x-github-request-id", r".", "GitHub Pages"), ("x-shopify-stage", r".", "Shopify"),
    ("x-wix-request-id", r".", "Wix"), ("via", r"varnish", "Varnish"), ("x-served-by", r"cache-", "Fastly"),
    ("x-drupal-cache", r".", "Drupal"), ("x-generator", r"drupal", "Drupal"),
]
TECH_HTML = [
    (r"wp-content/|wp-includes/", "WordPress"), (r"/_next/|__next_data__", "Next.js"), (r"/_nuxt/|__nuxt", "Nuxt"),
    (r"ng-version=", "Angular"), (r"data-reactroot|react-dom|__react", "React"), (r"cdn\.shopify\.com", "Shopify"),
    (r"static\.wixstatic\.com|wixsite", "Wix"), (r"squarespace", "Squarespace"), (r"jquery", "jQuery"),
    (r"bootstrap", "Bootstrap"), (r"googletagmanager\.com", "Google Tag Manager"),
    (r"google-analytics\.com|gtag/js", "Google Analytics"), (r"/assets/index-[\w-]{8}\.(?:js|css)", "Vite"),
    (r"webpack", "webpack"), (r"data-v-[0-9a-f]{8}|vue(?:\.min)?\.js", "Vue.js"), (r"tailwind", "Tailwind CSS"),
    (r"drupal-settings-json|/sites/default/files", "Drupal"), (r"/media/jui/|joomla", "Joomla"),
    (r"/static/frontend/|mage/cookies", "Magento"), (r"cdn-cgi/", "Cloudflare"), (r"gatsby", "Gatsby"),
]
_GENERATOR_RE = re.compile(r"<meta[^>]+name=[\"']generator[\"'][^>]*content=[\"']([^\"']+)", re.I)


def detect_tech(headers: dict[str, str], text: str = "") -> list[str]:
    """Small built-in fingerprint set (headers, cookies, <meta generator>, asset paths). Opt-in via -td."""
    found: set[str] = set()
    for name, pat, tech in TECH_HEADERS:
        v = headers.get(name)
        if v and re.search(pat, v, re.I):
            found.add(tech)
    if text:
        low = text[:500_000].lower()
        for pat, tech in TECH_HTML:
            if re.search(pat, low):
                found.add(tech)
        m = _GENERATOR_RE.search(text[:100_000])
        if m:
            found.add(m.group(1).strip()[:40])
    return sorted(found)


def extract_js_endpoints(text: str) -> list[str]:
    out = []
    for m in JS_ENDPOINT_RE.finditer(text):
        s = m.group(1).strip()
        if (len(s) < 2 or len(s) > 400 or "${" in s or "{{" in s
                or MIME_RE.match(s) or NUMERIC_RE.match(s) or s in ("//", "./", "../")
                or "cdn-cgi/" in s or BASE64ISH_RE.match(s) or is_junk_endpoint(s)):
            continue
        out.append(s)
    return out


def extract_routes(text: str) -> list[str]:
    return [u for u in ROUTE_RE.findall(text) if not is_junk_endpoint(u)]


def classify(path: str, content_type: str, body: bytes) -> str:
    """What kind of response is this? One of: robots, xml, html, json, sourcemap, js, other.

    The one place that decides, from the URL path, the Content-Type and a peek at the body. The order is part of the
    contract: a robots.txt path beats any type; an XML prolog or type beats a text/html label; html is checked before
    json and js; a .map path means a source map. `path` is the URL path (matched case-insensitively)."""
    path, ct = path.lower(), content_type.lower()
    if path.endswith("/robots.txt"):
        return "robots"
    if ("xml" in ct and "html" not in ct) or path.endswith((".xml", ".xml.gz")) or body.lstrip()[:5] == b"<?xml":
        return "xml"
    if "html" in ct or (not ct and body.lstrip()[:1] == b"<"):
        return "html"
    if "json" in ct or path.endswith((".json", ".map")):
        return "sourcemap" if path.endswith(".map") else "json"
    if "javascript" in ct or path.endswith((".js", ".mjs")):
        return "js"
    return "other"


def gunzip_body(body: bytes, limit: int) -> bytes:
    """A gzip payload served as-is (e.g. sitemap.xml.gz) is unpacked; anything else, or a corrupt stream, is returned unchanged."""
    if body[:2] != b"\x1f\x8b":
        return body
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(body)) as gz:
            return gz.read(limit)
    except Exception:
        return body


# ----------------------------------------------------------------------------
# HTML extraction (lxml if available, html.parser otherwise; same events)
# ----------------------------------------------------------------------------
@dataclass
class Form:
    action: str
    method: str
    params: list[str]
    inputs: list[dict] = field(default_factory=list)  # full detail for -fx (never submitted)
    enctype: str = ""
    method_explicit: bool = True


def _input_info(tag: str, attrs) -> dict:
    t = (attrs.get("type") or "").lower()
    keep_value = tag == "input" and t in ("hidden", "submit", "button", "radio", "checkbox")  # never password values
    return {"tag": tag, "name": attrs.get("name", ""), "type": t,
            "value": (attrs.get("value") or "") if keep_value else ""}


@dataclass
class PageLinks:
    links: list[tuple[str, str, str]] = field(default_factory=list)  # (url, tag, attr)
    forms: list[Form] = field(default_factory=list)
    scripts: list[str] = field(default_factory=list)                 # inline JS
    json_scripts: list[str] = field(default_factory=list)            # ld+json, __NEXT_DATA__, ...
    text_len: int = 0                                                # visible text length (SPA detection)
    noscript_js: bool = False                                        # <noscript> asks for JavaScript
    base: str | None = None
    title: str = ""


class _Collector:
    def __init__(self) -> None:
        self.r = PageLinks()
        self._form: Form | None = None

    def tag(self, tag: str, attrs: dict[str, str]) -> None:
        tag = tag.lower()
        if tag == "base" and attrs.get("href") and not self.r.base:
            self.r.base = attrs["href"]
        if tag == "meta" and attrs.get("http-equiv", "").lower() == "refresh":
            m = META_REFRESH_RE.search(attrs.get("content", ""))
            if m:
                self.r.links.append((m.group(1), "meta", "refresh"))
        for a, v in attrs.items():
            a = a.lower()
            if not v:
                continue
            if a in URL_ATTRS and not (tag == "form" and a == "action"):  # forms handled separately
                self.r.links.append((v.strip(), tag, a))
            elif a in ("srcset", "data-srcset"):
                for part in v.split(","):
                    u = part.strip().split(" ")[0]
                    if u:
                        self.r.links.append((u, tag, a))
        if tag == "form":
            self._form = Form(attrs.get("action", ""), (attrs.get("method") or "GET").upper(), [], [],
                              attrs.get("enctype", ""), bool(attrs.get("method")))
            self.r.forms.append(self._form)
        elif tag in ("input", "select", "textarea", "button") and self._form and attrs.get("name"):
            self._form.params.append(attrs["name"])
            self._form.inputs.append(_input_info(tag, attrs))

    def end_form(self) -> None:
        self._form = None


def _is_json_script(attrs: dict[str, str]) -> bool:
    return "json" in attrs.get("type", "").lower() or attrs.get("id", "") in ("__NEXT_DATA__", "__NUXT_DATA__")


class _StdParser(HTMLParser):
    def __init__(self, col: _Collector) -> None:
        super().__init__(convert_charrefs=True)
        self.col, self._in, self._json, self._skip = col, None, False, 0

    def handle_starttag(self, tag, attrs):
        d = {k: (v or "") for k, v in attrs}
        self.col.tag(tag, d)
        if tag in ("script", "style", "noscript"):
            self._skip += 1
        if tag in ("script", "title") and not (tag == "script" and d.get("src")):
            self._in = tag
            self._json = tag == "script" and _is_json_script(d)

    def handle_endtag(self, tag):
        if tag == "form":
            self.col.end_form()
        if tag in ("script", "style", "noscript") and self._skip:
            self._skip -= 1
        if tag == self._in:
            self._in = None

    def handle_data(self, data):
        if self._in == "script" and data.strip():
            (self.col.r.json_scripts if self._json else self.col.r.scripts).append(data)
        elif self._in == "title":
            self.col.r.title += data.strip()
        if not self._skip:
            self.col.r.text_len += len(data.strip())
        elif "enable javascript" in data.lower() or "requires javascript" in data.lower():
            self.col.r.noscript_js = True


def parse_html(body: bytes, text: str) -> PageLinks:
    col = _Collector()
    if lxml is not None:
        try:
            doc = lxml.html.document_fromstring(body)
            for el in doc.iter():
                if not isinstance(el.tag, str):
                    continue
                col.tag(el.tag, dict(el.attrib))
                if el.tag == "script" and not el.get("src") and el.text:
                    (col.r.json_scripts if _is_json_script(el.attrib) else col.r.scripts).append(el.text)
                elif el.tag == "title" and el.text and not col.r.title:
                    col.r.title = el.text.strip()
                elif el.tag == "noscript":
                    t = (el.text_content() or "").lower()
                    if "enable javascript" in t or "requires javascript" in t:
                        col.r.noscript_js = True
            col.r.text_len = len(" ".join(doc.xpath(
                "//body//text()[not(ancestor::script or ancestor::style or ancestor::noscript)]")).strip())
            # lxml iterates depth-first, so attribute form fields to the form by ancestry
            col.r.forms = []
            for f in doc.iter("form"):
                named = [i for i in f.iter("input", "select", "textarea", "button") if i.get("name")]
                col.r.forms.append(Form(f.get("action", ""), (f.get("method") or "GET").upper(),
                                        [i.get("name") for i in named], [_input_info(i.tag, i.attrib) for i in named],
                                        f.get("enctype", ""), bool(f.get("method"))))
            return col.r
        except Exception:
            col = _Collector()
    p = _StdParser(col)
    try:
        p.feed(text)
        p.close()
    except Exception:
        pass
    return col.r


# ----------------------------------------------------------------------------
# Scope & normalisation
# ----------------------------------------------------------------------------
_TWO_LEVEL = {"co.uk", "org.uk", "ac.uk", "gov.uk", "com.au", "net.au", "org.au", "co.jp",
              "co.nz", "com.br", "co.in", "co.za", "com.mx", "com.cn", "com.tr", "co.kr"}


SHARED_SUFFIXES = (
    "workers.dev", "pages.dev", "github.io", "gitlab.io", "vercel.app", "netlify.app", "herokuapp.com",
    "web.app", "firebaseapp.com", "onrender.com", "fly.dev", "azurewebsites.net", "cloudfront.net",
    "appspot.com", "glitch.me", "repl.co", "surge.sh", "pythonanywhere.com", "ngrok.io", "ngrok-free.app",
    "blogspot.com", "wordpress.com", "myshopify.com", "wixsite.com", "weebly.com", "s3.amazonaws.com",
    "trycloudflare.com", "r2.dev", "deno.dev", "streamlit.app", "hf.space", "lovable.app", "framer.app",
)


def registered_domain(host: str) -> str:
    import ipaddress
    try:
        ipaddress.ip_address(host.strip("[]"))
        return host  # IPs have no parent domain
    except ValueError:
        pass
    if host == "localhost" or "." not in host:
        return host
    # Shared hosting suffixes: everyone gets a subdomain, so "workers.dev" is NOT one owner's domain.
    # The owner's scope is <account>.<suffix> (or the exact host when there is no account label).
    for suf in SHARED_SUFFIXES:
        if host == suf:
            return host
        if host.endswith("." + suf):
            return host[:-len(suf) - 1].split(".")[-1] + "." + suf
    if tldextract is not None:
        ext = tldextract.extract(host)
        # newer tldextract renamed registered_domain and warns on the old name
        rd = getattr(ext, "top_domain_under_public_suffix", None) or ext.registered_domain
        if rd:
            return rd
    parts = host.split(".")
    if len(parts) >= 3 and ".".join(parts[-2:]) in _TWO_LEVEL:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def normalize(url: str, ignore_query_values: bool = False) -> str:
    s = urlsplit(url)
    scheme, host = s.scheme.lower(), (s.hostname or "").lower()
    port = s.port
    netloc = host if port is None or (scheme, port) in (("http", 80), ("https", 443)) else f"{host}:{port}"
    path = s.path or "/"
    q = sorted(parse_qsl(s.query, keep_blank_values=True))
    if ignore_query_values:
        q = [(k, "") for k, _ in q]
    return urlunsplit((scheme, netloc, path, urlencode(q), ""))


class Scope:
    def __init__(self, seeds: list[str], mode: str, include: list[str], exclude: list[str], no_scope: bool = False):
        self.mode = mode
        self.no_scope = no_scope
        hosts = {(urlsplit(s).hostname or "").lower() for s in seeds}
        self.fqdns = hosts
        self.rdns = {registered_domain(h) for h in hosts}
        self.keywords = {r.split(".")[0] for r in self.rdns}
        self.inc = [re.compile(p) for p in include]
        self.exc = [re.compile(p) for p in exclude]

    def __call__(self, url: str) -> bool:
        s = urlsplit(url)
        if s.scheme not in ("http", "https"):
            return False
        h = (s.hostname or "").lower()
        if self.no_scope:
            ok = True
        elif self.mode == "fqdn":
            ok = h in self.fqdns
        elif self.mode == "dn":
            ok = any(k in h for k in self.keywords)
        else:  # rdn
            ok = any(h == r or h.endswith("." + r) for r in self.rdns)
        if not ok:
            return False
        if self.inc and not any(p.search(url) for p in self.inc):
            return False
        return not any(p.search(url) for p in self.exc)


def ext_of(url: str) -> str:
    last = urlsplit(url).path.rsplit("/", 1)[-1]
    return last.rsplit(".", 1)[-1].lower() if "." in last else ""


# ----------------------------------------------------------------------------
# Output fields and filter conditions (katana: -f / -sf / -mdc / -fdc)
# ----------------------------------------------------------------------------
FIELDS = ["url", "path", "fqdn", "rdn", "rurl", "qurl", "qpath", "file", "key", "value", "kv", "dir", "udir"]


def field_value(url: str, f: str) -> str:
    u = urlsplit(url)
    path, host = u.path or "/", (u.hostname or "")
    q = parse_qsl(u.query, keep_blank_values=True)
    last = path.rsplit("/", 1)[-1]
    d = path[:path.rfind("/") + 1] if "." in last else (path if path.endswith("/") else path + "/")
    return {
        "path": path, "fqdn": host, "rdn": registered_domain(host) if host else "",
        "rurl": f"{u.scheme}://{u.netloc}", "qurl": url if u.query else "",
        "qpath": path + ("?" + u.query if u.query else ""),
        "file": last if "." in last else "",
        "key": ",".join(sorted({k for k, _ in q})), "value": ",".join(sorted({v for _, v in q})),
        "kv": ",".join(f"{k}={v}" for k, v in q), "dir": d, "udir": f"{u.scheme}://{u.netloc}{d}",
    }.get(f, url)


_VOLATILE_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"      # UUID
    r"|\b[0-9a-f]{12,}\b"                                                 # long hex token / request id
    r"|\b\d{4}-\d{2}-\d{2}(?:[t ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?z?)?\b"  # date or ISO timestamp
    r"|\b\d{1,2}:\d{2}(?::\d{2})?\b"                                      # clock time
    r"|\b\d{10,13}\b",                                                    # epoch seconds / milliseconds
    re.I)


SOFT_FP_MAX_BYTES = 256 * 1024


def page_fingerprint(body: bytes, url: str) -> tuple[str, str, str]:
    """Hashes of a page with the parts that change per request removed (timestamps, UUIDs, long hex ids), in three
    variants: as is, with the requested URL/path removed everywhere, and with it removed only from visible text
    (not from attribute values, so a page that links to itself still matches). Two answers of a catch-all host
    share a hash even when the page echoes the path it was asked for; compare with `set(a) & set(b)`."""
    if len(body) > SOFT_FP_MAX_BYTES:  # a catch-all shell is small; do not spend seconds of event-loop time on a huge page
        return (hashlib.sha1(body).hexdigest(),) * 3
    text = body.decode("utf-8", "replace").lower()
    path = urlsplit(url).path
    keys = sorted({s.lower() for s in (url, unquote(url), path, unquote(path)) if len(s.strip("/")) >= 2}, key=len, reverse=True)
    everywhere, text_only = text, text  # remove the path first: the volatile patterns would otherwise eat part of it
    for s in keys:
        everywhere = everywhere.replace(s, " ")
        text_only = re.sub(r"(?<![\"'=])" + re.escape(s) + r"(?![\"'])", " ", text_only)
    return tuple(hashlib.sha1(_VOLATILE_RE.sub(" ", x).encode()).hexdigest() for x in (text, everywhere, text_only))


_COND_RE = re.compile(r"^\s*([A-Za-z_\-]+)\s*(!contains|contains|matches|==|!=|>=|<=|>|<)\s*(.+?)\s*$")
_ALIASES = {"status_code": "status", "content_length": "length", "content-type": "content_type",
            "content_len": "length", "endpoint": "url"}


def _split_unquoted(s: str, sep: str) -> list[str]:
    """Split on sep, but not inside '...' or "..." (a backslash keeps the next character from closing a quote)."""
    parts, cur, quote, i = [], [], "", 0
    while i < len(s):
        c = s[i]
        if quote:
            if c == "\\" and i + 1 < len(s):
                cur.append(s[i:i + 2])
                i += 2
                continue
            if c == quote:
                quote = ""
        elif c in "'\"":
            quote = c
        elif s.startswith(sep, i):
            parts.append("".join(cur))
            cur, i = [], i + len(sep)
            continue
        cur.append(c)
        i += 1
    parts.append("".join(cur))
    return parts


def compile_condition(expr: str):
    """'status==200 && content_type contains json || blocked != ""' -> predicate(rec). No eval()."""
    groups = []
    for part in _split_unquoted(expr, "||"):
        atoms = []
        for atom in _split_unquoted(part, "&&"):
            m = _COND_RE.match(atom)
            if not m:
                raise ValueError(f"bad condition: {atom.strip()!r} (use: field OP value; OPs == != > < >= <= contains !contains matches)")
            name, op, val = m.group(1).lower(), m.group(2), m.group(3).strip("'\"")
            if op == "matches":  # compile once, here: a bad pattern fails at start-up instead of on the first record
                try:
                    val = re.compile(val, re.IGNORECASE)
                except re.error as e:
                    raise ValueError(f"bad regex in condition {atom.strip()!r}: {e}") from None
            elif re.fullmatch(r"-?\d+", val):
                val = int(val)
            atoms.append((_ALIASES.get(name, name), op, val))
        groups.append(atoms)

    def get(rec, name):
        if name in rec:
            return rec[name]
        if name in FIELDS:
            return field_value(rec.get("url", ""), name)
        return ""

    def test(rec, name, op, val):
        v = get(rec, name)
        if isinstance(val, int):
            try:
                v = int(v)
            except (TypeError, ValueError):
                return op == "!="
            return {"==": v == val, "!=": v != val, ">": v > val, "<": v < val, ">=": v >= val, "<=": v <= val}.get(op, False)
        if op == "matches":  # val is a compiled, case-insensitive pattern (not lowercased: that would turn \D into \d)
            return val.search(str(v)) is not None
        v, val = str(v).lower(), str(val).lower()
        if op == "==":
            return v == val
        if op == "!=":
            return v != val
        if op == "contains":
            return val in v
        if op == "!contains":
            return val not in v
        return False
    return lambda rec: any(all(test(rec, *a) for a in atoms) for atoms in groups)


# ----------------------------------------------------------------------------
# Fetchers
# ----------------------------------------------------------------------------
@dataclass
class Response:
    url: str
    status: int
    headers: dict[str, str]
    body: bytes
    extra: list[tuple[str, str, str]] = field(default_factory=list)  # (url, method, tag) from headless
    xhr: list[dict] = field(default_factory=list)                   # -xhr: method/headers/body/status from headless

    @property
    def content_type(self) -> str:
        return self.headers.get("content-type", "").lower()

    @property
    def text(self) -> str:
        m = re.search(r"charset=([\w\-]+)", self.content_type)
        if not m and "html" in self.content_type:  # fall back to <meta charset> in the first 2 KB
            m = re.search(rb"<meta[^>]+charset=[\"']?([\w\-]+)", self.body[:2048], re.I)
            enc = m.group(1).decode("ascii", "ignore") if m else None
        else:
            enc = m.group(1) if m else None
        try:
            return self.body.decode(enc or "utf-8", errors="replace")
        except LookupError:
            return self.body.decode("utf-8", errors="replace")


class HTTPFetcher:
    """aiohttp when installed; otherwise urllib in a thread pool."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.headers = {"User-Agent": cfg.user_agent, "Accept": "*/*", **cfg.headers}
        self.session = None
        self._opener = None  # urllib fallback: built once (build_opener re-reads proxy settings every call)
        self._pool = None

    async def start(self):
        if aiohttp is not None:
            sslctx = False if self.cfg.insecure else None
            conn = aiohttp.TCPConnector(limit=self.cfg.concurrency * 2, ssl=sslctx, ttl_dns_cache=300)
            self.session = aiohttp.ClientSession(
                connector=conn, headers=self.headers, trust_env=True,
                max_line_size=65536, max_field_size=65536,  # sites like x.com send huge CSP headers
                timeout=aiohttp.ClientTimeout(total=self.cfg.timeout))
        else:  # one thread per worker instead of asyncio's small default pool
            from concurrent.futures import ThreadPoolExecutor
            self._pool = ThreadPoolExecutor(max_workers=max(4, self.cfg.concurrency), thread_name_prefix="fetch")

    async def close(self):
        if self.session:
            await self.session.close()
        if self._pool:
            self._pool.shutdown(wait=False, cancel_futures=True)

    on_throttle = None  # set by Crawler: called with the URL when a host answers 429/503

    async def fetch(self, url: str) -> Response:
        last = None
        for attempt in range(self.cfg.retries + 2):  # +1 extra attempt reserved for throttling
            try:
                r = await (self._aio(url) if self.session else asyncio.get_running_loop().run_in_executor(self._pool, self._sync, url))
            except Exception as e:  # network errors -> retry
                last = e
                continue
            if r.status in (429, 503) and attempt < self.cfg.retries + 1:
                if self.on_throttle:
                    self.on_throttle(url)
                ra = r.headers.get("retry-after", "")
                delay = float(ra) if ra.replace(".", "", 1).isdigit() else min(2 ** attempt, 30) + random.random()
                await asyncio.sleep(min(delay, 60))
                continue
            return r
        if last is not None:
            raise last
        raise RuntimeError("throttled")

    async def _aio(self, url):
        async with self.session.get(url, proxy=self.cfg.proxy, allow_redirects=not self.cfg.disable_redirects) as r:
            # StreamReader.read(n) returns whatever is buffered (often one chunk),
            # so keep reading until EOF or the size cap.
            chunks, size = [], 0
            limit = self.cfg.max_response_size
            while size < limit:
                chunk = await r.content.read(limit - size)
                if not chunk:
                    break
                chunks.append(chunk)
                size += len(chunk)
            body = b"".join(chunks)
            return Response(str(r.url), r.status, {k.lower(): v for k, v in r.headers.items()}, body)

    def _build_opener(self):
        import urllib.request
        handlers = []
        if self.cfg.insecure:
            ctx = ssl.create_default_context()
            ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
            handlers.append(urllib.request.HTTPSHandler(context=ctx))
        if self.cfg.proxy:
            handlers.append(urllib.request.ProxyHandler({"http": self.cfg.proxy, "https": self.cfg.proxy}))
        if self.cfg.disable_redirects:
            class _NoRedirect(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, *a, **k):
                    return None
            handlers.append(_NoRedirect())
        return urllib.request.build_opener(*handlers)

    def _sync(self, url):
        import urllib.error
        import urllib.request
        if self._opener is None:
            self._opener = self._build_opener()
        opener = self._opener
        req = urllib.request.Request(url, headers=self.headers)
        try:
            with opener.open(req, timeout=self.cfg.timeout) as r:
                return Response(r.geturl(), r.status, {k.lower(): v for k, v in r.headers.items()},
                                r.read(self.cfg.max_response_size))
        except urllib.error.HTTPError as e:
            return Response(e.geturl(), e.code, {k.lower(): v for k, v in e.headers.items()},
                            e.read(self.cfg.max_response_size) if e.fp else b"")


def browser_not_downloaded(e: Exception) -> bool:
    """Playwright's own Chromium is missing (never downloaded, or Playwright was upgraded to a new browser build)."""
    msg = str(e)
    return "Executable doesn't exist" in msg or "playwright install" in msg


def headless_error_hint(e: Exception) -> str:
    """Short, actionable reason a browser launch failed (Playwright's own message carries a long banner)."""
    msg = str(e)
    if browser_not_downloaded(e):
        return ("Playwright's Chromium is not downloaded (or Playwright was updated since) and could not be fetched now.\n"
                "  Check the network/proxy, then run: zenspyder-install-browser\n"
                "  Or use an installed browser: -scp /usr/bin/chromium  (Linux)  /  -sc  (Google Chrome)")
    if "missing dependencies" in msg or "error while loading shared libraries" in msg:
        return ("Chromium is missing system libraries.\n"
                "  Run: zenspyder-install-browser --with-deps   (asks for sudo on Linux)\n"
                "  Or use an installed browser: -scp /usr/bin/chromium")
    if isinstance(e, ImportError):
        return "Playwright is not installed. Reinstall zenspyder with the [headless] extra (see README: Install)."
    first = next((ln.strip() for ln in msg.splitlines() if ln.strip()), repr(e))
    return f"{first}\n  (check -scp / -sc / -cwu, or run zenspyder-install-browser)"


class HeadlessFetcher:
    """Renders pages in Chromium (Playwright) and records XHR/fetch requests."""

    BLOCK = {"image", "font", "media"}

    # The page can see this variable, so its name is random per run (no tool name) and it is not enumerable.
    ROUTES_VAR = "_" + "".join(random.choice("abcdefghijklmnopqrstuvwxyz") for _ in range(10))
    ROUTE_HOOK = """
    (() => {
      const routes = [];
      Object.defineProperty(window, 'ROUTES_VAR', {value: routes, enumerable: false});
      for (const m of ['pushState', 'replaceState']) {
        const orig = history[m];
        history[m] = function (s, t, u) {
          try { if (u) routes.push(new URL(u, location.href).href); } catch (e) {}
          return orig.apply(this, arguments);
        };
      }
    })();
    """.replace("ROUTES_VAR", ROUTES_VAR)

    def __init__(self, cfg):
        self.cfg = cfg
        self._started = False
        self._error: Exception | None = None
        self._lock = None

    async def ensure_started(self):
        """Start Chromium on first use (so `-hl auto` costs nothing on plain sites)."""
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            if self._error:  # a failed launch is not retried on every page
                raise self._error
            if not self._started:
                try:
                    try:
                        await self.start()
                    except Exception as e:
                        await self._stop_driver()
                        if not (self._uses_bundled_chromium() and browser_not_downloaded(e)):
                            raise
                        if not await self._download_chromium():
                            raise e
                        await self.start()  # downloaded: one more try
                except Exception as e:
                    self._error = e
                    await self._stop_driver()
                    raise
                self._started = True

    def _uses_bundled_chromium(self) -> bool:
        c = self.cfg
        return not (c.system_chrome or c.system_chrome_path or c.chrome_ws_url)

    async def _download_chromium(self) -> bool:
        """First headless run (or Playwright was upgraded): fetch Playwright's Chromium once, like zenspyder-install-browser."""
        if not self.cfg.silent:
            print("[*] headless: Playwright's Chromium is not downloaded yet, downloading it now (one time, ~150 MB) ...",
                  file=sys.stderr, flush=True)
        cmd = [sys.executable, "-m", "playwright", "install", "chromium"]
        try:  # progress goes to stderr, so -j / -o output on stdout stays clean
            rc = await asyncio.to_thread(subprocess.call, cmd, stdout=sys.stderr.fileno(),
                                         stderr=subprocess.DEVNULL if self.cfg.silent else None)
        except Exception as e:
            print(f"[!] headless: Chromium download failed: {e!r}", file=sys.stderr)
            return False
        if rc != 0:
            print(f"[!] headless: Chromium download failed (exit {rc}). Try: zenspyder-install-browser", file=sys.stderr)
            return False
        if not self.cfg.silent:
            print("[*] headless: Chromium downloaded", file=sys.stderr, flush=True)
        return True

    async def _stop_driver(self):
        pw, self.pw = getattr(self, "pw", None), None
        if pw:
            try:
                await pw.stop()
            except Exception:
                pass

    async def start(self):
        from playwright.async_api import async_playwright
        c = self.cfg
        self.pw = await async_playwright().start()
        args = [x.strip() for x in (c.headless_options or "").split(",") if x.strip()]
        if c.no_sandbox:
            args.append("--no-sandbox")
        kw: dict = {"headless": not c.show_browser}
        if args:
            kw["args"] = args
        if c.system_chrome_path:
            kw["executable_path"] = c.system_chrome_path
        elif c.system_chrome:
            kw["channel"] = "chrome"
        if c.proxy:
            kw["proxy"] = {"server": c.proxy}
        ctx_kw = dict(ignore_https_errors=c.insecure, user_agent=c.user_agent, extra_http_headers=c.headers or None)
        self.browser = None
        if c.chrome_ws_url:  # attach to an already running Chrome (DevTools endpoint)
            self.browser = await self.pw.chromium.connect_over_cdp(c.chrome_ws_url)
            self.ctx = self.browser.contexts[0] if self.browser.contexts else await self.browser.new_context(**ctx_kw)
        elif c.chrome_data_dir or c.no_incognito:  # persistent profile instead of a throwaway one
            self.ctx = await self.pw.chromium.launch_persistent_context(
                c.chrome_data_dir or "zenspyder_chrome_profile", **kw, **ctx_kw)
        else:
            self.browser = await self.pw.chromium.launch(**kw)
            self.ctx = await self.browser.new_context(**ctx_kw)

        async def router(route):
            if route.request.resource_type in self.BLOCK:
                await route.abort()
            else:
                await route.continue_()
        await self.ctx.route("**/*", router)
        await self.ctx.add_init_script(self.ROUTE_HOOK)
        self.sem = asyncio.Semaphore(max(1, min(self.cfg.concurrency, 8)))

    async def close(self):
        if not self._started:
            return
        try:
            await self.ctx.close()
        except Exception:  # an attached browser's default context cannot always be closed
            pass
        if self.browser:
            await self.browser.close()
        await self.pw.stop()

    async def fetch(self, url: str) -> Response:
        await self.ensure_started()
        async with self.sem:
            page = await self.ctx.new_page()
            seen: list[tuple[str, str, str]] = []
            page.on("request", lambda r: seen.append((r.url, r.method, r.resource_type)))
            first_doc: dict = {}  # first HTML document the page loaded (a <meta refresh> page is replaced by its target)

            async def grab(resp):
                try:
                    if (not first_doc and resp.request.resource_type == "document" and resp.frame == page.main_frame
                            and 200 <= resp.status < 300 and "html" in resp.headers.get("content-type", "")):
                        first_doc["url"], first_doc["body"] = resp.url, await resp.body()
                except Exception:
                    pass
            page.on("response", lambda resp: asyncio.ensure_future(grab(resp)))
            xhr: list[dict] = []
            statuses: dict[str, int] = {}
            if self.cfg.xhr_extraction:
                def on_request(r):
                    if r.resource_type in ("xhr", "fetch"):
                        try:
                            body = (r.post_data or "")[:2000]
                        except Exception:
                            body = ""
                        hd = {k: ("[redacted]" if k.lower() in ("cookie", "authorization", "proxy-authorization") else v)
                              for k, v in r.headers.items()}
                        xhr.append({"url": r.url, "method": r.method, "headers": hd, "body": body})
                page.on("request", on_request)
                page.on("response", lambda resp: statuses.__setitem__(resp.url, resp.status))
            try:
                resp = await page.goto(url, wait_until="domcontentloaded", timeout=self.cfg.timeout * 1000)
                try:
                    await page.wait_for_load_state("networkidle", timeout=int(self.cfg.time_stable * 1000))
                except Exception:
                    pass
                for _ in range(3):  # trigger lazy-loaded / infinite-scroll content
                    try:
                        await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                        await page.wait_for_timeout(400)
                    except Exception:
                        break
                html = (await page.content()).encode()
                try:  # client-side route changes recorded by the history hook
                    routes = await page.evaluate(f"window.{self.ROUTES_VAR} || []")
                except Exception:
                    routes = []
                status = resp.status if resp else 0
                headers = {k.lower(): v for k, v in (resp.headers if resp else {}).items()}
                headers["content-type"] = "text/html; charset=utf-8"  # rendered DOM
                extra = [(u, m, "xhr") for u, m, t in seen if t in ("xhr", "fetch", "websocket")]
                extra += [(u, m, t) for u, m, t in seen if t in ("script", "document") and u != url]
                extra += [(u, "GET", "route") for u in routes]
                if first_doc:  # also keep the links of the HTML as served (the page may have navigated away at once)
                    fd = parse_html(first_doc["body"], first_doc["body"].decode("utf-8", errors="replace"))
                    fbase = urljoin(first_doc["url"], fd.base) if fd.base else first_doc["url"]
                    extra += [(urljoin(fbase, u), "GET", tag) for u, tag, _a in fd.links]
                # resp.url = URL of the navigation response; page.url may have been changed by pushState
                for x in xhr:
                    x["status"] = statuses.get(x["url"], 0)
                return Response(resp.url if resp else page.url, status, headers, html, extra, xhr)
            finally:
                await page.close()


# ----------------------------------------------------------------------------
# Crawler
# ----------------------------------------------------------------------------
class RateLimiter:
    SLOW_COOLDOWN = 2.0  # seconds: 429s from one burst of concurrent requests count as a single slow-down
    RECOVER_AFTER = 10   # clean responses in a row before the rate is raised again

    def __init__(self, rps: float):
        self.base = self.interval = 1.0 / rps if rps > 0 else 0.0
        self.next = 0.0
        self.lock = asyncio.Lock()
        self._slowed_at = -1e9
        self._clean = 0

    def slow_down(self) -> None:
        """Called when the host answers 429/503: halve the request rate (never slower than 1 request / 5 s).
        Concurrent workers all see the same burst of 429s, so only one slow-down per SLOW_COOLDOWN counts."""
        now = time.monotonic()
        self._clean = 0
        if now - self._slowed_at < self.SLOW_COOLDOWN:
            return
        self._slowed_at = now
        self.interval = min((self.interval * 2) or 0.25, 5.0)

    def speed_up(self) -> None:
        """Called after a response that was not throttled: after RECOVER_AFTER in a row, double the rate again
        until the configured rate is back (a host that stopped complaining must not stay slow for the whole run)."""
        if self.interval <= self.base:
            return
        self._clean += 1
        if self._clean >= self.RECOVER_AFTER:
            self._clean = 0
            half = self.interval / 2
            self.interval = self.base if half <= max(self.base, 0.01) else half

    async def wait(self):
        if not self.interval:
            return
        async with self.lock:
            now = time.monotonic()
            t = max(self.next, now)
            self.next = t + self.interval
        if t > now:
            await asyncio.sleep(t - now)


@dataclass
class Task:
    url: str
    depth: int
    source: str
    tag: str
    attr: str
    method: str = "GET"


# ----------------------------------------------------------------------------
# Output records: the only place that knows the shape of what zenspyder prints (-mdc/-fdc and -j depend on it)
# ----------------------------------------------------------------------------
def endpoint_record(t: "Task", r: "Response | None" = None, title: str = "", techs: list[str] | None = None, **flags) -> dict:
    """A discovered URL: what found it, and when fetched what came back. flags (fetched, error, blocked, soft404) go last."""
    rec = {"type": "endpoint", "url": t.url, "method": t.method, "source": t.source,
           "tag": t.tag, "attribute": t.attr, "depth": t.depth,
           "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
           "request": {"method": t.method, "endpoint": t.url, "tag": t.tag, "attribute": t.attr, "source": t.source}}
    if r is not None:
        rec.update(status=r.status, content_type=r.content_type.split(";")[0], length=len(r.body), final_url=r.url)
        rec["response"] = {"status_code": r.status, "content_type": rec["content_type"], "content_length": len(r.body)}
        if techs:
            rec["technologies"] = techs
        if title:
            rec["title"] = title
    return rec | flags


def out_of_scope_record(url: str, method: str, source: str, tag: str, attr: str, depth: int) -> dict:
    return {"type": "endpoint", "url": url, "method": method, "source": source, "tag": tag,
            "attribute": attr, "depth": depth, "out_of_scope": True}


def form_record(f: "Form", action: str, source: str, depth: int, extract: bool) -> dict:
    rec = {"type": "form", "url": action, "method": f.method, "params": f.params, "source": source, "depth": depth}
    if not f.method_explicit:
        rec["method_explicit"] = False  # no method attribute: browsers default to GET
    if extract:  # -fx
        rec |= {"inputs": f.inputs, "enctype": f.enctype}
    return rec


def sourcemap_record(path: str, source: str, depth: int) -> dict:
    return {"type": "sourcemap", "url": path, "source": source, "tag": "sourcemap", "depth": depth}


def xhr_record(x: dict, source: str, depth: int) -> dict:
    return {"type": "xhr", **x, "source": source, "depth": depth}


class Fatal(Exception):
    """The crawl cannot start or go on; main() prints the message and exits with status 1."""


class Reporter:
    """Status lines for whoever runs the crawl, on stderr. -silent: nothing. -v: detail() lines too."""

    def __init__(self, silent: bool = False, verbose: bool = False, stream=None):
        self.silent, self.verbose, self.stream = silent, verbose, stream

    def say(self, msg: str) -> None:
        if not self.silent:
            print(msg, file=self.stream or sys.stderr)

    def detail(self, msg: str) -> None:
        if self.verbose:
            self.say(msg)


class Exclusions:
    """-e: hosts, domains (suffix match) or CIDR ranges that must never be touched. Call it with a hostname."""

    def __init__(self, specs: list[str]):
        self.hosts: set[str] = set()
        self.nets: list = []
        for spec in specs:
            for item in spec.split(","):
                item = item.strip().lower()
                if not item:
                    continue
                try:
                    self.nets.append(ipaddress.ip_network(item, strict=False))
                except ValueError:
                    self.hosts.add(item)

    def __call__(self, host: str | None) -> bool:
        h = (host or "").lower()
        if any(h == x or h.endswith("." + x) for x in self.hosts):
            return True
        try:
            ip = ipaddress.ip_address(h.strip("[]"))
        except ValueError:
            return False
        return any(ip in n for n in self.nets if n.version == ip.version)


class Frontier:
    """Which URLs are known, which are waiting, which a worker holds right now, and the resume file.

    Interface: see(key) -> is it new; push(task); next(); done(task); drained(); waiting(); pending();
    save(path, ...); load(path). Order is FIFO, or LIFO when depth_first. The resume file is format version 1."""

    def __init__(self, depth_first: bool = False):
        self._q: asyncio.Queue[Task] = asyncio.LifoQueue() if depth_first else asyncio.Queue()
        self._held: dict[int, Task] = {}
        self.seen: set[str] = set()

    def see(self, key: str) -> bool:
        """Record a URL key; True the first time it is seen."""
        if key in self.seen:
            return False
        self.seen.add(key)
        return True

    def push(self, t: Task) -> None:
        self._q.put_nowait(t)

    def waiting(self) -> int:
        return self._q.qsize()

    async def next(self) -> Task:
        t = await self._q.get()
        self._held[id(t)] = t
        return t

    def done(self, t: Task) -> None:
        self._held.pop(id(t), None)
        self._q.task_done()

    async def drained(self) -> None:
        await self._q.join()

    def pending(self) -> list[Task]:
        """Everything not finished: still waiting plus held by a worker (those would be re-fetched on resume)."""
        return list(self._q._queue) + list(self._held.values())  # type: ignore[attr-defined]

    def save(self, path: str, fetched: int, emitted: set[str], pending: list[Task] | None = None) -> None:
        data = {"version": 1, "seen": sorted(self.seen), "fetched": fetched, "emitted": sorted(emitted),
                "pending": [asdict(t) for t in (self.pending() if pending is None else pending)]}
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.replace(tmp, path)

    def load(self, path: str) -> tuple[int, set[str], int]:
        """Restore from a resume file; returns (fetched, emitted, number of pending tasks)."""
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        self.seen = set(data["seen"])
        for d in data["pending"]:
            self.push(Task(**d))
        return data.get("fetched", 0), set(data.get("emitted", [])), len(data["pending"])


class Crawler:
    def __init__(self, cfg, out, log: Reporter | None = None):
        self.cfg, self.out = cfg, out
        self.log = log or Reporter(cfg.silent, cfg.verbose)
        self.scope = Scope(cfg.urls, cfg.field_scope, cfg.crawl_scope, cfg.crawl_out_scope, cfg.no_scope)
        self.http = HTTPFetcher(cfg)
        self.headless = HeadlessFetcher(cfg) if cfg.headless else None
        self.rl = RateLimiter(cfg.rate_limit)                        # global cap
        self.rlm = RateLimiter(cfg.rate_limit_minute / 60 if cfg.rate_limit_minute else 0)  # -rlm
        self.host_rl: dict[str, RateLimiter] = {}                    # per-host limiters
        self.http.on_throttle = self._throttled
        self.frontier = Frontier(cfg.strategy == "depth-first")
        self._sems: dict[str, asyncio.Semaphore] = {}
        self.out_seen: set[str] = set()
        self.xhr_seen: set[tuple] = set()
        self.excluded = Exclusions(cfg.exclude)
        self.emitted: set[str] = set()
        self.robots: dict[str, "urllib.robotparser.RobotFileParser | None"] = {}
        self._robots_locks: dict[str, asyncio.Lock] = {}
        self.fetched = 0
        self.errors = 0
        self.blocked = 0
        self.rendered = 0
        c = cfg
        self.mr = [re.compile(x) for x in c.match_regex]
        self.fr = [re.compile(x) for x in c.filter_regex]
        self.em = {e.strip().lstrip(".").lower() for e in (c.extension_match or "").split(",") if e.strip()}
        self.ef = {e.strip().lstrip(".").lower() for e in (c.extension_filter or "").split(",") if e.strip()}
        self.mdc = compile_condition(c.match_condition) if c.match_condition else None
        self.fdc = compile_condition(c.filter_condition) if c.filter_condition else None
        self.store_fields = [x.strip() for x in (c.store_field or "").split(",") if x.strip()]
        self.field_values: dict[tuple[str, str], set[str]] = {}
        self.stored = 0
        self.soft404 = 0
        self.soft_fp: dict[str, tuple[str, ...] | None] = {}
        self._soft_locks: dict[str, asyncio.Lock] = {}
        self.t0 = time.monotonic()

    # -- politeness -------------------------------------------------------------
    def _host_limiter(self, url: str) -> RateLimiter:
        h = (urlsplit(url).hostname or "").lower()
        if h not in self.host_rl:
            self.host_rl[h] = RateLimiter(self.cfg.rate_limit_host or self.cfg.rate_limit)
        return self.host_rl[h]

    def _throttled(self, url: str) -> None:
        self._host_limiter(url).slow_down()
        self.log.detail(f"[429/503] backing off {urlsplit(url).hostname}")

    def _robots_ok(self, url: str) -> bool:
        """--respect-robots: True if robots.txt (fetched once per host, up front) allows this URL."""
        rp = self.robots.get(urlsplit(url).netloc.lower())
        return rp is None or rp.can_fetch(self.cfg.user_agent, url)

    async def _robots_allows(self, url: str) -> bool:
        """--respect-robots at fetch time: loads robots.txt the first time a host is seen (subdomains, resumed runs)."""
        netloc = urlsplit(url).netloc.lower()
        if netloc not in self.robots:
            async with self._robots_locks.setdefault(netloc, asyncio.Lock()):
                if netloc not in self.robots:
                    root = urlunsplit(urlsplit(url)._replace(path="/", query="", fragment=""))
                    await self._pace(root)
                    await self._load_robots(root)
        return self._robots_ok(url)

    async def _load_robots(self, root: str) -> None:
        """Fetched like any other page (proxy, -H headers, -insecure, retries); a missing or unreadable file allows everything."""
        import urllib.robotparser
        netloc = urlsplit(root).netloc.lower()
        rp = urllib.robotparser.RobotFileParser()
        try:
            r = await self.http.fetch(urljoin(root, "/robots.txt"))
            if not 200 <= r.status < 300:
                raise ValueError(r.status)
            rp.parse(r.body.decode("utf-8", errors="replace").splitlines())
            self.robots[netloc] = rp
        except Exception:
            self.robots[netloc] = None  # unreachable / absent robots.txt = everything allowed

    # -- output ---------------------------------------------------------------
    def _passes(self, rec: dict) -> bool:
        """katana-style output filters: -mr/-fr (regex), -em/-ef (extension), -mdc/-fdc (conditions)."""
        url = rec["url"]
        if self.mr and not any(p.search(url) for p in self.mr):
            return False
        if any(p.search(url) for p in self.fr):
            return False
        ext = ext_of(url)
        if (self.em and ext not in self.em) or ext in self.ef:
            return False
        if self.mdc and not self.mdc(rec):
            return False
        return not (self.fdc and self.fdc(rec))

    def emit(self, rec: dict) -> None:
        f = self.cfg.field
        if not self._passes(rec):
            return
        for sf in self.store_fields:  # -sf: collect unique values, written out at the end
            v = field_value(rec["url"], sf)
            if v:
                self.field_values.setdefault((urlsplit(rec["url"]).hostname or "unknown", sf), set()).add(v)
        if self.cfg.json:
            line = json.dumps(rec, ensure_ascii=False)
        else:
            line = field_value(rec["url"], f)
            if rec.get("type") == "form" and f == "url":
                line = f"{rec['url']} [form {rec['method']} {','.join(rec['params'])}]"
        if not line or (not self.cfg.json and line in self.emitted):
            return
        if not self.cfg.json:  # JSON lines are never deduplicated, so keeping them would only grow memory and the -resume file
            self.emitted.add(line)
        self.out.write(line + "\n")
        self.out.flush()

    def _flush_fields(self) -> None:
        if not self.field_values:
            return
        d = self.cfg.store_field_dir
        os.makedirs(d, exist_ok=True)
        for (host, sf), vals in self.field_values.items():
            with open(os.path.join(d, f"{host}_{sf}.txt".replace(":", "_")), "w", encoding="utf-8") as fh:
                fh.write("\n".join(sorted(vals)) + "\n")

    def _store(self, t: Task, r: Response) -> None:
        """-sr: save request/response of every in-scope fetch under <dir>/<host>/<sha1(url)>.txt."""
        u = urlsplit(t.url)
        d = os.path.join(self.cfg.store_response_dir, u.hostname or "unknown")
        os.makedirs(d, exist_ok=True)
        name = hashlib.sha1(t.url.encode()).hexdigest()
        head = [t.url, "", f"GET {u.path or '/'}{'?' + u.query if u.query else ''} HTTP/1.1", f"Host: {u.netloc}", "",
                f"HTTP {r.status}"] + [f"{k}: {v}" for k, v in r.headers.items()] + ["", ""]
        with open(os.path.join(d, name + ".txt"), "wb") as fh:
            fh.write("\n".join(head).encode("utf-8", "replace") + (b"" if self.cfg.omit_body else r.body))
        with open(os.path.join(self.cfg.store_response_dir, "index.txt"), "a", encoding="utf-8") as fh:
            fh.write(f"{name}.txt {r.status} {t.url}\n")
        self.stored += 1

    # -- discovery ------------------------------------------------------------
    def submit(self, raw: str, base: str, depth: int, tag: str, attr: str, method="GET") -> None:
        raw = raw.strip()
        if not raw or raw.startswith(("#", "javascript:", "mailto:", "tel:", "data:", "about:", "blob:")):
            return
        try:
            url = urljoin(base, raw)
            url = urlunsplit(urlsplit(url)._replace(fragment=""))
        except ValueError:
            return
        if not self.scope(url):
            if (self.cfg.display_out_scope and url not in self.out_seen and urlsplit(url).scheme in ("http", "https")
                    and not self.excluded(urlsplit(url).hostname)):
                self.out_seen.add(url)  # -do: show what was skipped, never fetch it
                self.emit(out_of_scope_record(url, method, base, tag, attr, depth))
            return
        if "/cdn-cgi/" in urlsplit(url).path or self.excluded(urlsplit(url).hostname):  # Cloudflare internals / -e
            return
        if "__cf_chl_" in urlsplit(url).query:  # Cloudflare challenge tokens look like new URLs
            return
        try:  # e.g. a bad port ("http://host:abc/") raises here, not in urljoin
            key = method + " " + normalize(url, self.cfg.ignore_query_params)
        except ValueError:
            return
        if not self.frontier.see(key):
            return
        t = Task(url, depth, base, tag, attr, method)
        fetchable = (method == "GET" and depth <= self.cfg.depth
                     and (ext_of(url) not in STATIC_EXT or ext_of(url) == "gz" and "sitemap" in url.lower())
                     and (not self.cfg.respect_robots or self._robots_ok(url)))
        capped = bool(self.cfg.max_pages) and self.fetched + self.frontier.waiting() >= self.cfg.max_pages
        if fetchable and not capped:
            self.frontier.push(t)
        elif fetchable:  # -mp reached: would have been fetched
            self.emit(self._rec(t, fetched=False))
        else:
            self.emit(self._rec(t))

    def _rec(self, t: Task, r: Response | None = None, title: str = "", **flags) -> dict:
        techs = detect_tech(r.headers, r.text if "html" in r.content_type else "") if r is not None and self.cfg.tech_detect else None
        return endpoint_record(t, r, title, techs, **flags)

    # -- processing -----------------------------------------------------------
    HEADLESS_EXT = ("", "html", "htm", "php", "asp", "aspx", "jsp", "do", "action")

    def _use_headless(self, url: str) -> bool:
        """`-hl` / `-hl always`: render every page-like URL. (`-hl auto` renders selectively, see process.)"""
        return (self.headless is not None and self.cfg.headless == "always"
                and ext_of(url) in self.HEADLESS_EXT)

    @staticmethod
    def _looks_like_spa(p: PageLinks) -> bool:
        """Empty app shell: almost no visible text but external scripts, or <noscript> begging for JS."""
        has_script_src = any(tag == "script" and attr == "src" for _, tag, attr in p.links)
        anchors = sum(1 for _, tag, _a in p.links if tag == "a")
        return p.noscript_js or (p.text_len < 200 and anchors < 3 and has_script_src)

    async def _soft_fp(self, url: str) -> tuple[str, ...] | None:
        """Fingerprint of a host's answer to a path that cannot exist (None = host returns real 404s)."""
        p = urlsplit(url)
        host = p.netloc.lower()
        async with self._soft_locks.setdefault(host, asyncio.Lock()):
            if host not in self.soft_fp:
                probe = Task(f"{p.scheme}://{p.netloc}/{random.getrandbits(64):016x}", 0, url, "probe", "")  # no tool name
                try:
                    r = await self._fetch(probe)
                    self.soft_fp[host] = page_fingerprint(r.body, probe.url) if r.status == 200 and r.body else None
                except Exception:
                    self.soft_fp[host] = None
        return self.soft_fp[host]

    async def _pace(self, url: str) -> None:
        """Every request to a target goes through here first: global, per-minute and per-host limits, then -delay."""
        await self.rl.wait()
        await self.rlm.wait()
        await self._host_limiter(url).wait()
        if self.cfg.delay:
            await asyncio.sleep(self.cfg.delay)

    async def _fetch(self, t: Task, fetcher: "HTTPFetcher | HeadlessFetcher | None" = None) -> Response:
        await self._pace(t.url)
        fetcher = fetcher or (self.headless if self._use_headless(t.url) else self.http)
        if self.cfg.parallelism:  # -p: at most N simultaneous requests per host
            host = (urlsplit(t.url).hostname or "").lower()
            async with self._sems.setdefault(host, asyncio.Semaphore(self.cfg.parallelism)):
                return await self._fetch_with(fetcher, t.url)
        return await self._fetch_with(fetcher, t.url)

    # Chromium navigation failures that are not crawl errors: the server answered, the browser just will not show it.
    _NOT_RENDERABLE = ("Download is starting", "ERR_HTTP_RESPONSE_CODE_FAILURE")

    async def _fetch_with(self, fetcher, url: str) -> Response:
        try:
            r = await fetcher.fetch(url)
            if r.status not in (429, 503):
                self._host_limiter(url).speed_up()  # the host is answering normally again
            return r
        except Exception as e:
            if fetcher is self.http or not any(m in str(e) for m in self._NOT_RENDERABLE):
                raise
            # A download (e.g. binary served as text/plain) or an error status with an empty body: ask again over
            # plain HTTP so the real status and headers are reported. It is a second request, so it is paced too.
            await self._pace(url)
            return await self.http.fetch(url)

    async def process(self, t: Task) -> None:
        if self.cfg.respect_robots and not await self._robots_allows(t.url):
            self.emit(self._rec(t))  # disallowed: reported, not fetched
            return
        try:
            r = await self._fetch(t)
        except Exception as e:
            self.errors += 1
            self.log.detail(f"[err] {t.url}: {e!r}")
            self.emit(self._rec(t, error=type(e).__name__))
            return
        self.fetched += 1
        nd = t.depth + 1
        if t.tag == "known-file" and r.status >= 400:  # probing standard files: stay quiet when absent
            return
        if not self.scope(r.url):  # redirected off-scope: report, don't parse
            self.emit(self._rec(t, r))
            return
        if self.cfg.store_response:
            self._store(t, r)
        block = detect_block(r.status, r.headers, r.body)
        if block:  # bot-protection / challenge page: label it and move on (never bypassed)
            self.blocked += 1
            self.emit(self._rec(t, r, blocked=block))
            return
        if (r.status == 200 and self.cfg.soft404 and t.tag != "seed"
                and urlsplit(t.url).path not in ("", "/")):
            fp = await self._soft_fp(t.url)  # catch-all hosts (SPAs) answer 200 for any path
            if fp and set(page_fingerprint(r.body, t.url)) & set(fp):
                self.soft404 += 1
                if t.tag != "known-file":
                    self.emit(self._rec(t, r, soft404=True))
                return
        body = gunzip_body(r.body, self.cfg.max_response_size)  # e.g. sitemap.xml.gz
        if body is not r.body:
            r = replace(r, body=body)
        title = ""
        for v in r.headers.get("link", "").split(","):  # Link: <url>; rel=...
            m = LINK_HDR_RE.search(v)
            if m:
                self.submit(m.group(1), r.url, nd, "header", "link")
        for h in ("content-location", "sourcemap", "x-sourcemap", "location"):
            if r.headers.get(h):
                self.submit(r.headers[h], r.url, nd, "header", h)
        kind = classify(urlsplit(r.url).path, r.content_type, r.body)
        if kind == "robots":
            self._from_robots(t, r, nd)
        elif kind == "xml":
            self._from_xml(t, r, nd)
        elif kind == "html":
            r, title = await self._from_html(t, r, nd)
        elif kind in ("json", "sourcemap"):
            self._from_json(r, nd, kind == "sourcemap")
        elif kind == "js":
            await self._from_js(r, nd)
        for u, method, tag in r.extra:  # headless-observed requests
            self.submit(u, r.url, nd, tag, "network", method)
        for x in r.xhr:  # -xhr: the page's own XHR/fetch calls with method, headers and body
            key = (x["method"], x["url"], x["body"])
            if key not in self.xhr_seen and self.scope(x["url"]):
                self.xhr_seen.add(key)
                self.emit(xhr_record(x, r.url, nd))
        self.emit(self._rec(t, r, title))

    # -- what each kind of response yields (see classify) ---------------------
    def _from_robots(self, t: Task, r: Response, nd: int) -> None:
        """robots.txt: Allow/Disallow paths are candidates; Sitemap lines are followed without costing depth."""
        for line in r.text.splitlines():
            k, _, v = line.partition(":")
            v = v.split("#")[0].strip().replace("*", "")
            if k.strip().lower() in ("allow", "disallow") and v and v != "/":
                self.submit(v, r.url, nd, "robots", k.strip().lower())
            elif k.strip().lower() == "sitemap" and v:
                self.submit(v, r.url, t.depth, "robots", "sitemap")  # sitemaps don't cost depth

    def _from_xml(self, t: Task, r: Response, nd: int) -> None:
        """Sitemaps, sitemap indexes, RSS and Atom feeds."""
        txt = r.text
        is_sitemap = "<urlset" in txt[:2000] or "<sitemapindex" in txt[:2000]
        for loc in SITEMAP_LOC_RE.findall(txt):
            self.submit(loc, r.url, t.depth if loc.endswith((".xml", ".xml.gz")) else nd,
                        "sitemap" if is_sitemap else "xml", "loc")
        if not is_sitemap:  # RSS <link>text</link> and Atom <link href=""/>
            for u in RSS_LINK_RE.findall(txt) + ATOM_LINK_RE.findall(txt):
                self.submit(u, r.url, nd, "feed", "link")

    async def _from_html(self, t: Task, r: Response, nd: int) -> tuple[Response, str]:
        """HTML: links, forms, JSON scripts, inline JS. Returns the response actually used (it may have been rendered) and the title."""
        title = ""
        p = parse_html(r.body, r.text)
        if (self.headless is not None and self.cfg.headless == "auto" and ext_of(t.url) in self.HEADLESS_EXT
                and self._looks_like_spa(p)):  # JS app shell: render just this page
            try:
                static_p, static_url = p, r.url
                r = await self._fetch(t, self.headless)  # same -rl/-rlm/-rlh/-rd/-p limits as any request
                p = parse_html(r.body, r.text)
                self.rendered += 1
                # keep what the plain response had too (JS may navigate away, e.g. meta refresh)
                sbase = urljoin(static_url, static_p.base) if static_p.base else static_url
                for u, tag, attr in static_p.links:
                    self.submit(u, sbase, nd, tag, attr)
            except Exception as e:
                if self.headless._error is e and not getattr(self, "_warned_headless", False):
                    self._warned_headless = True  # browser never started: say so once, crawl on without rendering
                    self.log.say(f"[!] -hl auto: cannot start the headless browser, continuing without it: "
                                 f"{headless_error_hint(e)}")
                self.log.detail(f"[render-fail] {t.url}: {str(e).splitlines()[0] if str(e) else repr(e)}")
        title, base = p.title, urljoin(r.url, p.base) if p.base else r.url
        for u, tag, attr in p.links:
            self.submit(u, base, nd, tag, attr)
        seen_forms: set[tuple] = set()
        for f in p.forms:
            sig = (f.action, f.method, tuple(f.params))
            empty = not f.action and not f.params and not f.inputs
            if sig in seen_forms or empty:  # one record per distinct form per page; skip empty button forms
                continue
            seen_forms.add(sig)
            action = urljoin(base, f.action or r.url)
            if self.scope(action):
                self.emit(form_record(f, action, r.url, nd, self.cfg.form_extraction))
            if f.method == "GET":
                self.submit(action, base, nd, "form", "action")
        for s in p.json_scripts:  # JSON-LD, __NEXT_DATA__, ...
            for u in json_endpoints(s):
                self.submit(u, base, nd, "script", "json")
        if self.cfg.js_crawl:
            for s in p.scripts:
                for u in await self._js_urls(s):
                    self.submit(u, base, nd, "script", "inline")
                for u in extract_routes(s):
                    self.submit(u, base, nd, "script", "route")
        return r, title

    def _from_json(self, r: Response, nd: int, is_map: bool) -> None:
        """JSON bodies and source maps (a source map reports its original source paths, not fetched)."""
        txt = r.text
        urls = json_endpoints(txt)
        if is_map:  # source map: report original source paths (not fetched)
            try:
                sm = json.loads(txt)
                for s in sm.get("sources", [])[:500]:
                    self.emit(sourcemap_record(str(s), r.url, nd))
                txt = "\n".join(c for c in sm.get("sourcesContent", [])[:200] if isinstance(c, str))
            except (ValueError, AttributeError):
                pass
            urls = []
        if self.cfg.js_crawl:
            urls += extract_js_endpoints(txt)
        for u in urls:
            self.submit(u, r.url, nd, "js", "endpoint")

    async def _from_js(self, r: Response, nd: int) -> None:
        """JavaScript: endpoints, routes, the Next.js build manifest and sourceMappingURL."""
        path = urlsplit(r.url).path.lower()
        txt = r.text
        if self.cfg.js_crawl:
            for u in await self._js_urls(txt):
                self.submit(u, r.url, nd, "js", "endpoint")
            for u in extract_routes(txt):
                self.submit(u, r.url, nd, "js", "route")
            if path.endswith("_buildmanifest.js"):  # Next.js page table: "/about":["static/chunks/..."]
                for u in re.findall(r'"(/[A-Za-z0-9_\-/]*)"\s*:\s*\[', txt):
                    self.submit(u, r.url, nd, "js", "nextjs-route")
        for u in SOURCEMAP_RE.findall(txt[-2000:]):
            self.submit(u, r.url, nd, "js", "sourcemap")

    # -- JavaScript endpoints ---------------------------------------------------
    _jsluice_warned = False

    async def _js_urls(self, text: str) -> list[str]:
        """Built-in extractor, plus the jsluice binary (AST based) when -jsl is given and it is installed."""
        urls = extract_js_endpoints(text)
        if not self.cfg.jsluice:
            return urls
        exe = shutil.which("jsluice") or _built_jsluice()
        if not exe:
            if not self._jsluice_warned:
                self._jsluice_warned = True
                self.log.say("[!] -jsl: 'jsluice' not found on PATH (build it with: zenspyder-install-jsluice); "
                             "using the built-in extractor only")
            return urls
        fd, path = tempfile.mkstemp(suffix=".js")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", errors="replace") as fh:
                fh.write(text)
            proc = await asyncio.to_thread(subprocess.run, [exe, "urls", path], capture_output=True, text=True, timeout=60)
            for line in proc.stdout.splitlines():
                try:
                    u = json.loads(line).get("url", "")
                except (ValueError, AttributeError):
                    continue
                if u and "EXPR" not in u and not is_junk_endpoint(u):  # jsluice marks unresolved expressions EXPR
                    urls.append(u)
        except Exception as e:
            self.log.detail(f"[jsluice] {e!r}")
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass
        return urls

    # -- resume ---------------------------------------------------------------
    async def _resume_loop(self, path: str) -> None:
        last = (-1, -1)
        while True:
            await asyncio.sleep(10)
            state = (len(self.frontier.seen), self.fetched)
            if state != last:
                last = state
                try:
                    self.frontier.save(path, self.fetched, self.emitted)
                except Exception:
                    pass

    # -- -stats ----------------------------------------------------------------
    def stats_line(self, rate: float) -> str:
        el = int(time.monotonic() - self.t0)
        h, rem = divmod(el, 3600)
        clock = f"{h}:{rem // 60:02d}:{rem % 60:02d}" if h else f"{rem // 60}:{rem % 60:02d}"
        parts = [f"[stats] {clock}", f"fetched {self.fetched}", f"queued {self.frontier.waiting()}",
                 f"found {len(self.frontier.seen)}", f"errors {self.errors}"]
        for name, n in (("blocked", self.blocked), ("soft-404", self.soft404), ("rendered", self.rendered)):
            if n:
                parts.append(f"{name} {n}")
        parts.append(f"{rate:.1f} req/s")
        return " | ".join(parts)

    async def _stats_loop(self, interval: float) -> None:
        interval = max(0.5, interval)
        last_t, last_n = time.monotonic(), self.fetched
        while True:
            await asyncio.sleep(interval)
            now = time.monotonic()
            rate = (self.fetched - last_n) / max(now - last_t, 1e-9)  # recent rate, not the whole-run average
            last_t, last_n = now, self.fetched
            print(self.stats_line(rate), file=sys.stderr, flush=True)

    async def worker(self) -> None:
        while True:
            t = await self.frontier.next()
            try:
                await self.process(t)
            except Exception as e:  # never let a worker die
                self.log.detail(f"[bug] {t.url}: {e!r}")
            finally:
                self.frontier.done(t)

    async def run(self) -> None:
        await self.http.start()
        if self.headless and self.cfg.headless == "always":
            try:
                await self.headless.ensure_started()  # "auto" starts Chromium lazily, on the first JS shell
            except Exception as e:
                await self.http.close()
                raise Fatal(f"zenspyder: cannot start the headless browser: {headless_error_hint(e)}")
        resumed = False
        if self.cfg.resume and os.path.exists(self.cfg.resume):
            self.fetched, self.emitted, n = self.frontier.load(self.cfg.resume)
            if self.cfg.json:
                self.emitted = set()  # JSON lines are never deduplicated: drop what an earlier non-JSON run saved
            resumed = True
            self.log.say(f"[*] resumed {self.cfg.resume}: {len(self.frontier.seen)} known URLs, {n} pending")
        for u in self.cfg.urls:
            self.scope.fqdns.add((urlsplit(u).hostname or "").lower())
            if self.cfg.respect_robots:  # up front for seeds, so disallowed links are not even queued
                await self._robots_allows(u)
            if resumed:
                continue
            root = urlunsplit(urlsplit(u)._replace(path="/", query="", fragment=""))
            self.submit(u, u, 0, "seed", "")
            if self.cfg.known_files:
                kfs = {"all": KNOWN_FILES, "robotstxt": ("robots.txt",), "sitemapxml": ("sitemap.xml",)}[self.cfg.known_files]
                for kf in kfs:
                    self.submit(kf, root, 0, "known-file", kf)
            if self.cfg.passive:
                host = (urlsplit(u).hostname or "").lower()
                dom = host if self.cfg.field_scope == "fqdn" else registered_domain(host)
                self.log.say(f"[*] passive: querying Wayback / Common Crawl indexes for {dom}")
                found = await asyncio.to_thread(fetch_passive, dom, self.cfg.passive_limit, self.cfg.timeout, self.cfg.proxy, self.log.say,
                                                self.cfg.user_agent)
                scheme = urlsplit(u).scheme
                for pu, src in found:
                    sp = urlsplit(pu)
                    if scheme == "https" and sp.scheme == "http":  # archives are full of pre-HTTPS URLs
                        pu = urlunsplit(sp._replace(scheme="https", netloc=sp.netloc.replace(":80", "")))
                    self.submit(pu, u, 1, src, "archive")
                self.log.say(f"[*] passive: {len(found)} archived URLs")
        workers = [asyncio.create_task(self.worker()) for _ in range(self.cfg.concurrency)]
        saver = asyncio.create_task(self._resume_loop(self.cfg.resume)) if self.cfg.resume else None
        stats = (asyncio.create_task(self._stats_loop(getattr(self.cfg, "stats_interval", 5)))
                 if getattr(self.cfg, "stats", False) else None)
        completed = False
        try:
            if self.cfg.crawl_duration:
                await asyncio.wait_for(self.frontier.drained(), self.cfg.crawl_duration)
            else:
                await self.frontier.drained()
            completed = True
        except asyncio.TimeoutError:
            self.log.say("[!] crawl duration reached, stopping")
        finally:
            pending = self.frontier.pending()  # snapshot before the workers are cancelled
            if saver:
                saver.cancel()
            if stats:
                stats.cancel()
            if not completed:  # interrupted or time-limited: leave a resume file behind
                for t in pending:  # found but never fetched: still report them (a resumed run fetches them later)
                    self.emit(self._rec(t, fetched=False))
                rpath = self.cfg.resume or "resume.json"
                try:
                    self.frontier.save(rpath, self.fetched, self.emitted, pending)
                    self.log.say(f"[!] stopped early: {self.fetched} fetched, {len(pending)} discovered but not fetched "
                                 f"(listed in the output with fetched=false). Continue with: -resume {rpath}")
                except Exception as e:
                    self.log.say(f"[!] could not write resume file: {e!r}")
            elif self.cfg.resume and os.path.exists(self.cfg.resume):
                os.remove(self.cfg.resume)  # finished: nothing left to resume
            for w in workers:
                w.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            await self.http.close()
            if self.headless:
                await self.headless.close()
        self._flush_fields()
        dt = time.monotonic() - self.t0
        extra = "".join([
            f" | blocked {self.blocked}" if self.blocked else "",
            f" | soft-404 {self.soft404}" if self.soft404 else "",
            f" | stored {self.stored}" if self.stored else "",
            f" | rendered {self.rendered}" if self.rendered else ""])
        self.log.say(f"[*] fetched {self.fetched} | unique endpoints {len(self.frontier.seen)} | errors {self.errors}{extra} "
                     f"| {dt:.1f}s ({self.fetched / max(dt, 1e-9):.1f} req/s)")


# ----------------------------------------------------------------------------
# Passive sources: public web-archive indexes (only the target domain is sent)
# ----------------------------------------------------------------------------
def fetch_passive(domain: str, limit: int, timeout: float, proxy: str | None = None, say=None,
                  user_agent: str | None = None) -> list[tuple[str, str]]:
    """Historical URLs for `domain` (and its subdomains) from the Wayback Machine and Common Crawl.
    Goes through -proxy when given; custom -H headers are not sent (they are meant for the target, not the archives).
    Sends the crawl's User-Agent (a random browser UA by default), never zenspyder's name."""
    import urllib.error
    import urllib.parse
    import urllib.request
    ua = {"User-Agent": user_agent or random_user_agent()}
    out: list[tuple[str, str]] = []
    say = say or (lambda m: print(m, file=sys.stderr))
    opener = urllib.request.build_opener(*([urllib.request.ProxyHandler({"http": proxy, "https": proxy})] if proxy else []))

    def get(url: str, tries: int = 2) -> str:
        for i in range(tries):
            try:
                with opener.open(urllib.request.Request(url, headers=ua), timeout=max(timeout, 30)) as r:
                    return r.read(32 * 1024 * 1024).decode("utf-8", errors="replace")
            except urllib.error.HTTPError as e:
                if e.code == 404:  # Common Crawl answers 404 when a domain has no captures
                    return ""
                if i == tries - 1:
                    raise
            except Exception:
                if i == tries - 1:
                    raise
        return ""

    q = urllib.parse.quote(domain)
    try:  # Wayback CDX: one line per unique URL
        txt = get(f"https://web.archive.org/cdx/search/cdx?url={q}&matchType=domain&fl=original"
                  f"&collapse=urlkey&output=txt&limit={limit}")
        out += [(l.strip(), "wayback") for l in txt.splitlines() if l.strip().startswith("http")]
    except Exception as e:
        say(f"[!] wayback unavailable: {e!r}")
    try:  # Common Crawl: newest index collection
        cdx = json.loads(get("https://index.commoncrawl.org/collinfo.json"))[0]["cdx-api"]
        txt = get(f"{cdx}?url=*.{q}&output=json&fl=url&limit={limit}")
        for l in txt.splitlines():
            try:
                out.append((json.loads(l)["url"], "commoncrawl"))
            except (ValueError, KeyError):
                pass
    except Exception as e:
        say(f"[!] commoncrawl unavailable: {e!r}")
    return out


# ----------------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------------
def load_config(path: str) -> dict:
    with open(path, "rb") as fh:
        raw = fh.read()
    low = path.lower()
    if low.endswith((".yaml", ".yml")):
        try:
            import yaml  # type: ignore  # optional
        except ImportError:
            raise ValueError("YAML configs need PyYAML (pip install pyyaml); or use a .json config") from None
        return yaml.safe_load(raw) or {}
    if low.endswith(".toml"):
        try:
            import tomllib  # Python 3.11+
        except ImportError:
            try:
                import tomli as tomllib  # type: ignore  # backport for Python 3.10
            except ImportError:
                raise ValueError("TOML configs need Python 3.11+ or the tomli package (pip install tomli); "
                                 "or use a .json config") from None
        return tomllib.loads(raw.decode("utf-8"))
    return json.loads(raw.decode("utf-8"))


def config_arg(argv: list[str]) -> str | None:
    """The -config / --config value, found by exact match only. (A pre-parser built with argparse is not used: on
    Python 3.10/3.11 it treats the real short flag `-c 5` as an abbreviation of `-config`, even with allow_abbrev=False.)"""
    for i, a in enumerate(argv):
        if a == "--":
            break
        if a in ("-config", "--config"):
            return argv[i + 1] if i + 1 < len(argv) else None
        for flag in ("-config=", "--config="):
            if a.startswith(flag):
                return a[len(flag):]
    return None


def parse_args(argv=None):
    config_path = config_arg(list(sys.argv[1:] if argv is None else argv))
    cfg_defaults = {}
    if config_path:
        try:
            cfg_defaults = load_config(config_path)
        except Exception as e:
            sys.exit(f"zenspyder: cannot read config {config_path!r}: {e}")
    p = argparse.ArgumentParser(description="katana-style web crawler in Python")
    p.add_argument("-u", "--url", dest="urls", action="append", default=[], help="target URL (repeatable)")
    p.add_argument("-list", "--list", dest="url_list", help="file with target URLs")
    p.add_argument("-d", "--depth", type=int, default=3, help="max crawl depth (default 3)")
    p.add_argument("-c", "--concurrency", type=int, default=20, help="concurrent workers (default 20)")
    p.add_argument("-rl", "--rate-limit", type=float, default=0, help="max requests/second (0 = unlimited)")
    p.add_argument("-timeout", "--timeout", type=float, default=10, help="request timeout seconds")
    p.add_argument("-rlh", "--rate-limit-host", type=float, default=0,
                   help="max requests/second per host (default: same as -rl); 429/503 slows a host automatically")
    p.add_argument("-retry", "--retries", type=int, default=1, help="retries per request (network errors, 429/503)")
    p.add_argument("-fs", "--field-scope", choices=["rdn", "fqdn", "dn"], default="rdn",
                   help="scope: rdn=root domain+subdomains, fqdn=exact host, dn=domain keyword")
    p.add_argument("-cs", "--crawl-scope", action="append", default=[], help="in-scope URL regex")
    p.add_argument("-cos", "--crawl-out-scope", action="append", default=[], help="out-of-scope URL regex")
    p.add_argument("-jsl", "--jsluice", action="store_true",
                   help="also parse JavaScript with the jsluice binary if it is installed (AST based, slower)")
    p.add_argument("-td", "--tech-detect", action="store_true",
                   help="fingerprint technologies from headers, cookies and HTML (adds 'technologies' to records)")
    p.add_argument("-nojc", "--no-js-crawl", dest="js_crawl", action="store_false",
                   help="disable endpoint extraction from JavaScript")
    p.add_argument("-kf", "--known-files", nargs="?", const="all", choices=["all", "robotstxt", "sitemapxml"],
                   help="also probe standard public files: all (robots/sitemaps, feeds, security.txt, manifests, "
                        "wp-json), robotstxt or sitemapxml")
    p.add_argument("-s", "--strategy", choices=["breadth-first", "depth-first"], default="breadth-first",
                   help="crawl order (default breadth-first)")
    p.add_argument("-ns", "--no-scope", action="store_true",
                   help="follow links to ANY host (a page cap of 200 is applied unless -mp/-ct is set)")
    p.add_argument("-do", "--display-out-scope", action="store_true",
                   help="print out-of-scope URLs that were found (they are never fetched)")
    p.add_argument("-e", "--exclude", action="append", default=[],
                   help="host, domain or CIDR range that must never be requested (repeatable / comma list)")
    p.add_argument("-p", "--parallelism", type=int, default=0, help="max simultaneous requests per host (0 = unlimited)")
    p.add_argument("-rd", "--delay", type=float, default=0, help="seconds to wait before each request")
    p.add_argument("-rlm", "--rate-limit-minute", type=float, default=0, help="max requests per minute (0 = unlimited)")
    p.add_argument("-mrs", "--max-response-size", type=int, default=4 * 1024 * 1024,
                   help="max response body bytes to read (default 4194304)")
    p.add_argument("-dr", "--disable-redirects", action="store_true",
                   help="do not follow redirects (the Location target is still reported)")
    p.add_argument("-ts", "--time-stable", type=float, default=3,
                   help="headless: seconds to wait for network idle (default 3)")
    p.add_argument("-resume", "--resume", help="resume file: loaded if it exists, kept up to date while crawling")
    p.add_argument("-config", "--config", help="JSON/TOML/YAML file of long-flag defaults (CLI flags override)")
    p.add_argument("-hl", "--headless", nargs="?", const="always", choices=["always", "auto"],
                   help="render pages with Chromium (Playwright): 'always' (default when given) or "
                        "'auto' = only pages that look like empty JavaScript app shells")
    p.add_argument("-sc", "--system-chrome", action="store_true", help="headless: use the installed Google Chrome")
    p.add_argument("-scp", "--system-chrome-path", help="headless: path of the browser executable to use")
    p.add_argument("-sb", "--show-browser", action="store_true", help="headless: show the browser window")
    p.add_argument("-ho", "--headless-options", help="headless: extra Chromium arguments, comma separated")
    p.add_argument("-nos", "--no-sandbox", action="store_true", help="headless: start Chromium with --no-sandbox")
    p.add_argument("-cdd", "--chrome-data-dir", help="headless: persistent browser profile directory")
    p.add_argument("-noi", "--no-incognito", action="store_true", help="headless: keep a persistent profile")
    p.add_argument("-cwu", "--chrome-ws-url", help="headless: attach to a running Chrome (http://host:9222)")
    p.add_argument("-xhr", "--xhr-extraction", action="store_true",
                   help="headless: report the page's XHR/fetch calls (method, headers, body, status)")
    p.add_argument("-ps", "--passive", action="store_true",
                   help="also pull historical URLs for the domain from Wayback Machine / Common Crawl")
    p.add_argument("-psl", "--passive-limit", type=int, default=5000, help="max archive URLs per source (default 5000)")
    p.add_argument("--no-soft404", dest="soft404", action="store_false",
                   help="disable catch-all detection (one probe request per host; pages identical to the "
                        "answer for a random path are reported as soft404 and not parsed)")
    p.add_argument("--respect-robots", action="store_true",
                   help="do not fetch URLs that robots.txt disallows on each crawled host (still reported)")
    p.add_argument("-iqp", "--ignore-query-params", action="store_true",
                   help="treat URLs that differ only in query values as duplicates")
    p.add_argument("-mp", "--max-pages", type=int, default=0, help="stop fetching after N pages")
    p.add_argument("-ct", "--crawl-duration", type=float, default=0, help="max crawl time in seconds")
    p.add_argument("-H", "--header", dest="raw_headers", action="append", default=[], help="'Name: value'")
    p.add_argument("-ua", "--user-agent", default=DEFAULT_UA, help="User-Agent header, or 'random' (default: a random current browser UA, one per run)")
    p.add_argument("-proxy", "--proxy", help="http(s) proxy URL")
    p.add_argument("-k", "--insecure", action="store_true", help="skip TLS verification")
    p.add_argument("-f", "--field", default="url", choices=FIELDS, help="field to print in plain mode")
    p.add_argument("-sf", "--store-field", help="comma list of fields to save as unique values per host (files in -sfd)")
    p.add_argument("-sfd", "--store-field-dir", default="zenspyder_field", help="directory for -sf output")
    p.add_argument("-mr", "--match-regex", action="append", default=[], help="print only URLs matching regex (repeatable)")
    p.add_argument("-fr", "--filter-regex", action="append", default=[], help="drop URLs matching regex (repeatable)")
    p.add_argument("-em", "--extension-match", help="print only these extensions (comma list)")
    p.add_argument("-ef", "--extension-filter", help="drop these extensions from output (comma list, e.g. png,css)")
    p.add_argument("-mdc", "--match-condition", help="print only records matching e.g. 'status==200 && content_type contains json'")
    p.add_argument("-fdc", "--filter-condition", help="drop records matching a condition (same syntax as -mdc)")
    p.add_argument("-sr", "--store-response", action="store_true", help="save requests/responses to disk (-srd)")
    p.add_argument("-srd", "--store-response-dir", default="zenspyder_output", help="directory for -sr (default zenspyder_output)")
    p.add_argument("-ob", "--omit-body", action="store_true", help="with -sr: store headers only, not bodies")
    p.add_argument("-fx", "--form-extraction", action="store_true",
                   help="include full form detail (inputs, types, enctype) in JSONL; forms are never submitted")
    p.add_argument("-silent", "--silent", action="store_true", help="print only results (no status lines on stderr)")
    p.add_argument("-nc", "--no-color", action="store_true", help="accepted for katana compatibility (no colour is used)")
    p.add_argument("-version", "--version", action="version", version=f"zenspyder {__version__} (katana-style crawler)")
    p.add_argument("-j", "--json", action="store_true", help="JSONL output")
    p.add_argument("-o", "--output", help="write output to file")
    p.add_argument("-v", "--verbose", action="store_true", help="print errors and back-off notices to stderr")
    p.add_argument("-stats", "--stats", action="store_true",
                   help="print a progress line to stderr every -si seconds (shown even with -silent)")
    p.add_argument("-si", "--stats-interval", type=float, default=5, help="seconds between -stats lines (default 5)")
    if cfg_defaults:
        known = {}
        for act in p._actions:
            for o in act.option_strings:
                known[o.lstrip("-").replace("-", "_")] = act.dest
        unknown = [k for k in cfg_defaults if k.replace("-", "_") not in known]
        if unknown:
            p.error(f"unknown key(s) in config file: {', '.join(unknown)}")
        p.set_defaults(**{known[k.replace("-", "_")]: v for k, v in cfg_defaults.items()})
    a = p.parse_args(argv)
    if a.xhr_extraction and not a.headless:
        print("[!] -xhr needs headless mode (-hl or -hl auto); ignoring -xhr", file=sys.stderr)
        a.xhr_extraction = False
    if a.no_scope and not a.max_pages and not a.crawl_duration:
        a.max_pages = 200
        print("[!] -ns: crawling every linked host; page cap set to 200 (override with -mp or -ct)", file=sys.stderr)
    if a.url_list:
        with open(a.url_list) as fh:
            a.urls += [line.strip() for line in fh if line.strip()]
    if not sys.stdin.isatty() and not a.urls:
        a.urls += [line.strip() for line in sys.stdin if line.strip()]
    if not a.urls:
        p.error("no targets: use -u, -list or stdin")
    a.urls = [u if "://" in u else "https://" + u for u in a.urls]
    for rx in a.match_regex + a.filter_regex:
        try:
            re.compile(rx)
        except re.error as e:
            p.error(f"invalid regex {rx!r}: {e}")
    for expr in (a.match_condition, a.filter_condition):
        if expr:
            try:
                compile_condition(expr)
            except ValueError as e:
                p.error(str(e))
    hdrs: list[str] = []
    for h in a.raw_headers:
        if os.path.isfile(h):  # katana allows -H to name a file with one header per line
            with open(h, encoding="utf-8") as fh:
                hdrs += [line.strip() for line in fh if ":" in line]
        else:
            hdrs.append(h)
    a.headers = dict(h.split(":", 1) for h in hdrs if ":" in h)
    a.headers = {k.strip(): v.strip() for k, v in a.headers.items()}
    if not a.user_agent or a.user_agent.strip().lower() == "random":
        # One UA for the whole run (a browser does not change UA between pages); headless needs a Chromium one.
        a.user_agent = random_user_agent(chromium_only=bool(a.headless))
    return a


def jsluice_path() -> str:
    """Where zenspyder-install-jsluice (zenspyder_jsluice.py) puts the jsluice binary (the one rule; the script and the tests use this too)."""
    home = os.path.expanduser("~")
    if os.name == "nt":
        return os.path.join(os.environ.get("LOCALAPPDATA") or os.path.join(home, "AppData", "Local"),
                            "zenspyder", "bin", "jsluice.exe")
    return os.path.join(home, ".local", "bin", "jsluice")


def _built_jsluice() -> str | None:
    """jsluice built by zenspyder-install-jsluice, which may be in a folder that is not on PATH."""
    p = jsluice_path()
    return p if os.path.isfile(p) else None


def install_browser(argv=None) -> int:
    """Console script `zenspyder-install-browser`: downloads Playwright's Chromium for -hl (official command:
    `python -m playwright install chromium`, run with the interpreter that has zenspyder's dependencies)."""
    try:
        import playwright  # noqa: F401
    except ImportError:
        print("Playwright is not installed. Install zenspyder with the headless extra first "
              "(see README.md: pipx install \".[headless]\").", file=sys.stderr)
        return 1
    return subprocess.call([sys.executable, "-m", "playwright", "install", "chromium", *(argv or sys.argv[1:])])


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):  # Windows consoles default to cp1252 and choke on page text
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    cfg = parse_args(argv)
    log = Reporter(cfg.silent, cfg.verbose)
    out = open(cfg.output, "w", encoding="utf-8") if cfg.output else sys.stdout
    try:
        asyncio.run(Crawler(cfg, out, log).run())
    except KeyboardInterrupt:
        log.say("\n[!] interrupted")
    except Fatal as e:
        sys.exit(str(e))  # shown even with -silent: the crawl did not happen
    finally:
        if out is not sys.stdout:
            out.close()


if __name__ == "__main__":
    main()
