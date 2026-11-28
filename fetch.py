"""Facebook profile / connected-apps info API.

Run:  PORT=12000 python fetch.py
Auth: set API_KEY env var to require the X-API-Key header on every data endpoint.
"""

import hmac
import json
import logging
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from functools import wraps
from threading import Lock
from urllib.parse import parse_qs, parse_qsl, unquote, urlencode, urlparse, urlunparse

import requests
from bs4 import BeautifulSoup
from html import unescape
from flask import Flask, g, jsonify, request

APP_VERSION = "3.0"
PORT = int(os.getenv("PORT", "12000"))
API_KEY = os.getenv("API_KEY", "").strip()
# Session cookies configured on the deployment itself, used when a request brings none.
DEFAULT_COOKIES = os.getenv("FB_COOKIES", "").strip()
RATE_LIMIT_PER_MIN = int(os.getenv("RATE_LIMIT_PER_MIN", "60"))
BATCH_MAX_URLS = int(os.getenv("BATCH_MAX_URLS", "20"))
REQUEST_TIMEOUT = float(os.getenv("REQUEST_TIMEOUT", "20"))
BATCH_WORKERS = int(os.getenv("BATCH_WORKERS", "4"))
PROXY_URL = os.getenv("PROXY_URL", "").strip()

ALLOWED_HOSTS = {
    "facebook.com",
    "www.facebook.com",
    "m.facebook.com",
    "web.facebook.com",
    "mbasic.facebook.com",
    "fb.com",
    "www.fb.com",
}

USERNAME_RE = re.compile(r"^[A-Za-z0-9.]{1,50}$")
UID_RE = re.compile(r"^\d{1,20}$")
RESERVED_PATHS = {
    "profile.php",
    "people",
    "pages",
    "groups",
    "watch",
    "marketplace",
    "settings",
}
LOGIN_PATHS = {"login", "checkpoint", "recover", "login.php"}

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
log = logging.getLogger("fbx")
# Werkzeug logs the full request line, which can leak cookies passed in query strings.
logging.getLogger("werkzeug").setLevel(logging.WARNING)

app = Flask(__name__)
app.json.ensure_ascii = False
app.config["JSON_SORT_KEYS"] = False


class ValidationError(ValueError):
    """Raised when a caller-supplied profile reference cannot be turned into a safe URL."""


class RateLimiter:
    def __init__(self, limit, window_seconds=60.0):
        self.limit = limit
        self.window = window_seconds
        self._hits = {}
        self._lock = Lock()

    def check(self, key):
        """Return (allowed, retry_after_seconds)."""
        now = time.monotonic()
        with self._lock:
            bucket = [t for t in self._hits.get(key, ()) if now - t < self.window]
            if len(bucket) >= self.limit:
                self._hits[key] = bucket
                return False, round(self.window - (now - bucket[0]), 1)
            bucket.append(now)
            self._hits[key] = bucket
            if len(self._hits) > 5000:
                self._prune(now)
            return True, 0.0

    def _prune(self, now):
        for key in [k for k, v in self._hits.items() if not v or now - v[-1] >= self.window]:
            del self._hits[key]


limiter = RateLimiter(RATE_LIMIT_PER_MIN)


def normalize_url(raw):
    """Upgrade to https and reject anything outside the Facebook host allowlist."""
    parsed = urlparse(raw if "://" in raw else f"https://{raw}")
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValidationError("Only http(s) URLs are supported")
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_HOSTS or parsed.port not in (None, 443):
        raise ValidationError(f"Unsupported host: {host or raw!r}")
    return urlunparse(("https", host, parsed.path or "/", "", parsed.query, ""))


def build_target(payload):
    """Resolve url / username / uid into a canonical profile URL."""
    payload = payload or {}
    raw_url = str(payload.get("url") or "").strip()
    username = str(payload.get("username") or "").strip().lstrip("@")
    uid = str(payload.get("uid") or payload.get("user_id") or "").strip()

    if raw_url:
        return normalize_url(raw_url)
    if uid:
        if not UID_RE.match(uid):
            raise ValidationError("uid must be numeric")
        return f"https://www.facebook.com/profile.php?id={uid}"
    if username:
        if not USERNAME_RE.match(username) or username.lower() in RESERVED_PATHS:
            raise ValidationError("Invalid username")
        return f"https://www.facebook.com/{username}"
    raise ValidationError("Provide one of: url, username, uid")


class FacebookClient:
    def __init__(self, proxy_url=None):
        proxy_url = PROXY_URL if proxy_url is None else proxy_url
        self.session = requests.Session()
        if proxy_url:
            self.session.proxies.update({"http": proxy_url, "https": proxy_url})
        self.session.headers.update(
            {
                "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "accept-language": "en-US,en;q=0.9",
                "sec-ch-ua": '"Chromium";v="146", "Not-A.Brand";v="24", "Microsoft Edge";v="146"',
                "sec-ch-ua-mobile": "?0",
                "sec-ch-ua-platform": '"Windows"',
                "sec-fetch-dest": "document",
                "sec-fetch-mode": "navigate",
                "sec-fetch-site": "none",
                "sec-fetch-user": "?1",
                "upgrade-insecure-requests": "1",
                "user-agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36 Edg/146.0.0.0"
                ),
            }
        )

    def fetch(self, url, cookies=None):
        """Fetch a page; returns (final_url, status_code, html). html is None on failure."""
        try:
            response = self.session.get(
                url,
                timeout=REQUEST_TIMEOUT,
                allow_redirects=True,
                cookies=cookies,
            )
        except requests.RequestException as exc:
            log.warning("fetch failed url=%s error=%s", url, exc)
            return url, None, None
        if response.status_code != 200:
            log.warning("fetch status=%s url=%s", response.status_code, url)
            return response.url, response.status_code, None
        return response.url, response.status_code, response.text


def username_from_login_wall(final_url):
    """A login-wall redirect carries the canonical profile URL in its `next` param."""
    target = (parse_qs(urlparse(final_url).query).get("next") or [""])[0]
    for _ in range(2):
        target = unquote(target)
    match = re.search(r"facebook\.com/([^/?#&]+)", target) or re.match(r"^/?([^/?#&]+)", target)
    if not match:
        return None
    candidate = match.group(1)
    if candidate.lower() in LOGIN_PATHS or candidate.lower() in RESERVED_PATHS:
        return None
    return candidate


def is_login_wall(url):
    path = (urlparse(url).path or "").strip("/").lower()
    return path.split("/")[0] in LOGIN_PATHS


def _decode_json_value(raw):
    """Decode the \\uXXXX escapes Facebook uses for non-Latin names (Bengali included)."""
    if not raw:
        return ""
    if "\\u" in raw:
        try:
            raw = json.loads(f'"{raw}"')
        except ValueError:
            pass
    return unescape(raw).strip()


def _meta(soup, prop):
    tag = soup.find("meta", property=prop)
    return tag["content"] if tag and tag.get("content") else None


FOLLOWER_SUFFIXES = {"K": 1_000, "M": 1_000_000, "B": 1_000_000_000}


def _expand_count(value, suffix=None):
    """Turn "121M" / "1,234" into a digit string; None when it cannot be exact enough."""
    value = (value or "").replace(",", "").strip()
    if not value:
        return None
    multiplier = FOLLOWER_SUFFIXES.get((suffix or "").upper())
    if multiplier:
        try:
            return str(int(round(float(value) * multiplier)))
        except ValueError:
            return None
    if "." in value:
        return None
    return value if value.isdigit() else None


def _follower_count(soup, html):
    """Public pages carry the count in og:description; logged-in pages only in UI text."""
    desc = _meta(soup, "og:description") or ""
    match = re.search(r"([\d,.]+)\s*(K|M|B)?\s+(?:likes|followers)", desc, re.IGNORECASE)
    if match:
        return _expand_count(match.group(1), match.group(2)) or "Not found"
    match = re.search(r'"text":"([\d,.]+)\s*(K|M|B)?\s*followers"', html, re.IGNORECASE)
    if match:
        return _expand_count(match.group(1), match.group(2)) or "Not found"
    match = re.search(r"([\d,]+)\s+(?:likes|followers)", html, re.IGNORECASE)
    return (_expand_count(match.group(1)) if match else None) or "Not found"


def _unescape_uri(value):
    return value.replace("\\/", "/").replace("\\", "")


def _window_uri(html, marker, limit=1200):
    """First escaped image URI appearing shortly after `marker`."""
    start = html.find(marker)
    if start == -1:
        return None
    window = html[start:start + limit]
    match = re.search(r'"uri":"(https:[^"]+)"', window) or re.search(r'"url":"(https:[^"]+)"', window)
    return _unescape_uri(match.group(1)) if match else None


def _max_resolution(url):
    """Strip Facebook's ctp= size hint so the CDN serves the original image instead of a thumbnail."""
    if not isinstance(url, str) or not url.startswith("http"):
        return url
    parts = urlparse(url)
    if not parts.query:
        return url
    pairs = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "ctp"]
    return urlunparse(parts._replace(query=urlencode(pairs)))


def parse_profile(html, url):
    """Parse profile fields out of already-fetched HTML. Pure function, unit-testable."""
    soup = BeautifulSoup(html, "html.parser")

    name = _decode_json_value(_meta(soup, "og:title"))
    if not name:
        # Logged-in pages drop the og: meta tags; the owner sits in the header renderer.
        match = re.search(
            r'"XFBProfileEntityConvergenceHeaderRenderer","user":\{"__isProfile":"\w+",'
            r'"name":"((?:\\u[0-9a-fA-F]{4}|[^"\\]){1,120})"',
            html,
        ) or re.search(
            r'"__isProfile":"(?:User|Page|Profile)","name":"((?:\\u[0-9a-fA-F]{4}|[^"\\]){1,120})"',
            html,
        )
        if match:
            name = _decode_json_value(match.group(1))
    name = name or "Not found"

    user_id = "Not found"
    match = re.search(r"[?&]id=(\d+)", url)
    if match:
        user_id = match.group(1)

    android_url = _meta(soup, "al:android:url") or ""
    match = re.search(r"profile/(\d+)", android_url)
    if match:
        user_id = match.group(1)

    if user_id == "Not found":
        for pattern in (r'"userID":"(\d+)"', r'"profile_id":(\d+)', r'"user_id":"(\d+)"'):
            match = re.search(pattern, html)
            if match:
                user_id = match.group(1)
                break

    username = "Not found"
    og_url = _meta(soup, "og:url") or url
    match = re.search(r"facebook\.com/([^/?#]+)", og_url)
    if match:
        candidate = match.group(1).lower()
        if candidate not in LOGIN_PATHS and candidate not in RESERVED_PATHS:
            username = match.group(1)

    if username == "Not found":
        match = re.search(r'"userVanity":"([^"/?#]+)"', html)
        if match:
            username = match.group(1)

    if username != "Not found":
        profile_url = f"https://www.facebook.com/{username}"
    elif user_id != "Not found":
        profile_url = f"https://www.facebook.com/profile.php?id={user_id}"
    else:
        profile_url = "Not found"

    gender = "Not found"
    match = re.search(r'"gender":"(MALE|FEMALE|male|female)"', html)
    if match:
        raw = match.group(1)
        gender = {"male": "Male", "female": "Female"}.get(raw.lower(), raw)

    cover_photo = "Not found"
    match = re.search(r'"cover_photo"[^}]*"uri":"([^"]+)"', html)
    if match:
        cover_photo = _unescape_uri(match.group(1))
    else:
        cover_photo = _window_uri(html, '"cover_photo"') or "Not found"

    profile_pic = _meta(soup, "og:image") or "Not found"
    if profile_pic == "Not found":
        profile_pic = (
            _window_uri(html, '"profile_picture_for_sticky_bar"')
            or _window_uri(html, '"profilePicLarge"')
            or "Not found"
        )

    data = {
        "name": name,
        "username": username,
        "user_id": user_id,
        "profile_url": profile_url,
        "gender": gender,
        "profile_pic": _max_resolution(profile_pic),
        "cover_photo": _max_resolution(cover_photo),
        "follower_count": _follower_count(soup, html),
        "status": "success",
    }
    if name == "Not found":
        data["status"] = "partial"
        data["note"] = "No public metadata on the page (private, blocked, or login wall)"
    return data


def _json_value_after(text, marker):
    """Return the JSON object/array that starts right after `marker` using brace matching."""
    index = text.find(marker)
    if index < 0:
        return None
    index += len(marker)
    while index < len(text) and text[index] not in "[{":
        if text[index] not in " \t\r\n:,":
            return None
        index += 1
    start = index
    stack = []
    in_string = False
    escaped = False
    for position in range(start, len(text)):
        char = text[position]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char in "[{":
            stack.append(char)
        elif char in "]}":
            if not stack:
                return None
            stack.pop()
            if not stack:
                return text[start : position + 1]
    return None


def _load_edges(text, key):
    chunk = _json_value_after(text, f'"{key}":{{"edges":')
    if not chunk:
        return []
    try:
        return json.loads(chunk)
    except json.JSONDecodeError:
        log.debug("could not decode %s edges", key)
        return []


def _format_timestamp(value):
    try:
        timestamp = int(value)
    except (TypeError, ValueError):
        return "N/A"
    if timestamp <= 0:
        return "N/A"
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _app_name(node):
    return node.get("app_name") or node.get("name") or "Unknown"


def extract_apps(html):
    text = html.replace('\\"', '"').replace("\\/", "/")

    active = [
        {
            "name": _app_name(edge["node"]),
            "connected_date": _format_timestamp(edge["node"].get("install_timestamp")),
            "status": "active",
        }
        for edge in _load_edges(text, "activeApps")
        if "node" in edge
    ]

    expired = [
        {
            "name": _app_name(edge["node"]),
            "connected_date": _format_timestamp(edge["node"].get("install_timestamp")),
            "expired_date": _format_timestamp(edge["node"].get("uninstall_timestamp")),
            "status": "expired",
        }
        for edge in _load_edges(text, "expiredApps")
        if "node" in edge
    ]

    removed = [
        {
            "name": _app_name(edge["node"]),
            "disconnected_date": _format_timestamp(
                edge["node"].get("disconnected_facebook_login_timestamp")
            ),
            "status": "removed",
        }
        for edge in _load_edges(text, "removedApps")
        if "node" in edge
    ]

    apps = {"active": active, "expired": expired, "removed": removed}
    for category, items in apps.items():
        seen = set()
        apps[category] = [
            item for item in items if not (item["name"] in seen or seen.add(item["name"]))
        ]
    return apps


def parse_cookies(cookie_string):
    cookies = {}
    for pair in (cookie_string or "").split(";"):
        if "=" in pair:
            key, value = pair.split("=", 1)
            cookies[key.strip()] = value.strip()
    return cookies


client = FacebookClient()


def require_api_key(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if API_KEY and not hmac.compare_digest(request.headers.get("X-API-Key", ""), API_KEY):
            return jsonify({"success": False, "error": "Unauthorized"}), 401
        return view(*args, **kwargs)

    return wrapper


UPSTREAM_MESSAGES = {
    400: "Facebook rejected the request (HTTP 400). Either this server's IP is blocked "
    "(Facebook answers datacenter IPs with this generic error page, even without cookies) "
    "or the cookies are invalid/expired. Try PROXY_URL or fresh cookies",
    403: "Facebook blocked the request (HTTP 403)",
    429: "Facebook rate limited the request (HTTP 429), retry later",
}


def upstream_error(status, target):
    if status is None:
        return error("Could not reach Facebook", 502, target=target)
    message = UPSTREAM_MESSAGES.get(status, f"Facebook returned HTTP {status}")
    return error(message, 502, target=target, upstream_status=status)


def optional_cookies(body):
    """Body cookies win; otherwise fall back to the session configured on the deployment."""
    raw = str(body.get("cookies") or "").strip() if request.method == "POST" else ""
    if not raw:
        raw = DEFAULT_COOKIES
    if not raw:
        return None, None
    cookies = parse_cookies(raw)
    if not cookies.get("c_user"):
        return None, error("cookies must include c_user")
    return cookies, None


def payload():
    if request.method == "POST":
        return request.get_json(silent=True) or {}
    return request.args.to_dict()


def error(reason, status=400, **extra):
    body = {"success": False, "error": reason}
    body.update(extra)
    return jsonify(body), status


@app.before_request
def before_request():
    g.started = time.monotonic()
    if request.path in ("/", "/healthz"):
        return None
    allowed, retry_after = limiter.check(request.remote_addr or "unknown")
    if not allowed:
        log.warning("rate limited ip=%s path=%s", request.remote_addr, request.path)
        response = jsonify({"success": False, "error": "Rate limit exceeded"})
        response.headers["Retry-After"] = str(retry_after)
        return response, 429
    return None


@app.after_request
def after_request(response):
    # Only the path is logged: query strings can carry session cookies.
    log.info(
        "%s %s -> %s %.0fms",
        request.method,
        request.path,
        response.status_code,
        (time.monotonic() - getattr(g, "started", time.monotonic())) * 1000,
    )
    return response


@app.get("/healthz")
def healthz():
    return jsonify({"status": "ok", "version": APP_VERSION})


@app.get("/")
def home():
    return jsonify(
        {
            "name": "Facebook Information Extractor",
            "version": APP_VERSION,
            "auth": "X-API-Key header" if API_KEY else "disabled (set API_KEY to enable)",
            "session": "deployment cookies" if DEFAULT_COOKIES else "per-request only",
            "rate_limit_per_min": RATE_LIMIT_PER_MIN,
            "endpoints": {
                "GET /healthz": "Health probe",
                "GET|POST /profile": "?url= | ?username= | ?uid=; POST body may add 'cookies'",
                "POST /apps": "JSON body with 'cookies' (c_user and xs) - POST only",
                "POST /batch/profile": "JSON body with 'urls' / 'usernames' / 'uids' lists",
            },
            "examples": {
                "profile_by_username": "/profile?username=zuck",
                "profile_by_uid": "/profile?uid=4",
                "profile_by_url": "/profile?url=https://www.facebook.com/zuck",
            },
        }
    )


@app.route("/profile", methods=["GET", "POST"])
@require_api_key
def get_profile():
    body = payload()
    try:
        url = build_target(body)
    except ValidationError as exc:
        return error(str(exc))

    cookies, cookie_error = optional_cookies(body)
    if cookie_error:
        return cookie_error

    final_url, status, html = client.fetch(url, cookies)
    if not html:
        return upstream_error(status, url)
    if is_login_wall(final_url):
        username = username_from_login_wall(final_url)
        if not username:
            return error(
                "Facebook served a login wall (rate limited or blocked)", 502, resolved_url=final_url
            )
        uid = (parse_qs(urlparse(url).query).get("id") or ["Not found"])[0]
        return jsonify(
            {
                "success": True,
                "data": {
                    "name": "Not found",
                    "username": username,
                    "user_id": uid,
                    "profile_url": f"https://www.facebook.com/{username}",
                    "gender": "Not found",
                    "profile_pic": "Not found",
                    "cover_photo": "Not found",
                    "follower_count": "Not found",
                    "status": "partial",
                    "note": "Login wall hit; only the username was resolved from the redirect",
                    "requested_url": url,
                    "resolved_url": final_url,
                },
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        )

    data = parse_profile(html, final_url)
    data["requested_url"] = url
    data["resolved_url"] = final_url
    return jsonify(
        {"success": True, "data": data, "timestamp": datetime.now(timezone.utc).isoformat()}
    )


@app.route("/apps", methods=["POST"])
@require_api_key
def get_apps():
    cookie_string = str(payload().get("cookies") or "").strip()
    if not cookie_string:
        return error("Missing cookies", 400, message="Provide c_user and xs cookies")

    cookies = parse_cookies(cookie_string)
    missing = [name for name in ("c_user", "xs") if not cookies.get(name)]
    if missing:
        return error("Missing required cookies", 400, missing=missing)

    settings_url = "https://www.facebook.com/settings/?tab=applications"
    final_url, status, html = client.fetch(settings_url, cookies)
    if not html:
        return upstream_error(status, settings_url)
    if is_login_wall(final_url):
        return error(
            "Facebook served a login wall (cookies invalid or expired)", 502, resolved_url=final_url
        )
    if not any(marker in html for marker in ("activeApps", "expiredApps", "removedApps")):
        return error(
            "Unexpected page from Facebook (no app data found); cookies may be invalid or expired",
            502,
            resolved_url=final_url,
        )

    apps = extract_apps(html)
    summary = {
        "total_active": len(apps["active"]),
        "total_expired": len(apps["expired"]),
        "total_removed": len(apps["removed"]),
        "total_apps": sum(len(v) for v in apps.values()),
    }
    return jsonify(
        {
            "success": True,
            "data": apps,
            "summary": summary,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    )


@app.route("/batch/profile", methods=["POST"])
@require_api_key
def batch_profile():
    body = payload()
    references = [("url", u) for u in body.get("urls") or []]
    references += [("username", u) for u in body.get("usernames") or []]
    references += [("uid", str(u)) for u in body.get("uids") or []]

    cookies, cookie_error = optional_cookies(body)
    if cookie_error:
        return cookie_error

    if not references:
        return error("Provide a list of urls, usernames or uids")
    if len(references) > BATCH_MAX_URLS:
        return error(f"Too many targets (max {BATCH_MAX_URLS})", 413, total=len(references))

    def run(item):
        field, value = item
        try:
            url = build_target({field: value})
        except ValidationError as exc:
            return {"input": value, "field": field, "result": {"status": "error", "message": str(exc)}}
        final_url, status, html = client.fetch(url, cookies)
        if not html:
            return {
                "input": value,
                "field": field,
                "result": {"status": "error", "message": "Could not fetch profile page"},
            }
        if is_login_wall(final_url):
            return {
                "input": value,
                "field": field,
                "result": {"status": "error", "message": "Facebook served a login wall"},
            }
        data = parse_profile(html, final_url)
        data["requested_url"] = url
        data["resolved_url"] = final_url
        return {"input": value, "field": field, "result": data}

    with ThreadPoolExecutor(max_workers=BATCH_WORKERS) as pool:
        results = list(pool.map(run, references))

    return jsonify(
        {
            "success": True,
            "results": results,
            "total": len(results),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    )


@app.errorhandler(404)
def not_found(_):
    return error("Endpoint not found", 404)


@app.errorhandler(405)
def method_not_allowed(_):
    return error("Method not allowed", 405)


@app.errorhandler(500)
def internal_error(exc):
    log.exception("unhandled error: %s", exc)
    return error("Internal server error", 500)


if __name__ == "__main__":
    if not API_KEY:
        log.warning("API_KEY is not set - endpoints are unauthenticated")
    log.info("starting on 0.0.0.0:%s", PORT)
    app.run(host="0.0.0.0", port=PORT, debug=False, threaded=True)
