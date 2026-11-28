import json

import pytest

import fetch


PROFILE_HTML = """
<html><head>
<meta property="og:title" content="Mark Zuckerberg" />
<meta property="og:url" content="https://www.facebook.com/zuck/" />
<meta property="og:image" content="https://scontent.example/pic.jpg" />
<meta property="og:description" content="Mark Zuckerberg. 121,451,836 likes." />
<meta property="al:android:url" content="fb://profile/4" />
</head><body>
<script>{"gender":"male","cover_photo":{"photo":{"uri":"https://scontent.example/cover.jpg"}}}</script>
</body></html>
"""

UID_ONLY_HTML = """
<html><head>
<meta property="og:title" content="Some One" />
<meta property="og:url" content="https://www.facebook.com/profile.php?id=61550000000000" />
</head><body></body></html>
"""

JSON_ID_HTML = """
<html><head>
<meta property="og:title" content="Somya" />
<meta property="og:url" content="https://www.facebook.com/somya" />
</head><body><script>{"userID":"1234567"}</script></body></html>
"""

APPS_HTML = r"""
<html><body><script>
{"__bbox":{"complete":true,"result":{"data":{"activeApps":{"edges":[
 {"node":{"app_name":"Spotify","install_timestamp":"1700000000","app_status":"Active"}},
 {"node":{"app_name":"Duplicated","install_timestamp":"1600000000"}},
 {"node":{"app_name":"Duplicated","install_timestamp":"1600000000"}}
]},"expiredApps":{"edges":[
 {"node":{"app_name":"OldGame","install_timestamp":"1500000000","uninstall_timestamp":"1600000000"}}
]},"removedApps":{"edges":[
 {"node":{"app_name":"GoneApp","disconnected_facebook_login_timestamp":"1400000000"}}
]}}},"sequence_number":0}}
</script></body></html>
"""


@pytest.fixture(autouse=True)
def reset_limiter():
    fetch.limiter._hits.clear()
    yield
    fetch.limiter._hits.clear()


@pytest.fixture
def client():
    fetch.app.config["TESTING"] = True
    return fetch.app.test_client()


def fake_fetch(html=PROFILE_HTML, final_url="https://www.facebook.com/zuck/"):
    calls = []

    def _fetch(url, cookies=None):
        calls.append({"url": url, "cookies": cookies})
        return final_url, 200, html

    _fetch.calls = calls
    return _fetch


class TestBuildTarget:
    def test_username(self):
        assert fetch.build_target({"username": "zuck"}) == "https://www.facebook.com/zuck"

    def test_username_with_at_sign(self):
        assert fetch.build_target({"username": "@zuck"}) == "https://www.facebook.com/zuck"

    def test_uid(self):
        assert fetch.build_target({"uid": "4"}) == "https://www.facebook.com/profile.php?id=4"

    def test_user_id_alias(self):
        assert fetch.build_target({"user_id": 100}) == "https://www.facebook.com/profile.php?id=100"

    def test_http_upgraded_to_https(self):
        assert (
            fetch.build_target({"url": "http://www.facebook.com/zuck"})
            == "https://www.facebook.com/zuck"
        )

    @pytest.mark.parametrize(
        "bad",
        [
            {"url": "https://example.com/zuck"},
            {"url": "http://127.0.0.1:12000/?facebook.com"},
            {"url": "https://facebook.com.evil.test/zuck"},
            {"url": "https://www.facebook.com:8443/zuck"},
            {"url": "ftp://www.facebook.com/zuck"},
            {"uid": "4abc"},
            {"username": "bad name"},
            {"username": "profile.php"},
            {"username": ""},
        ],
    )
    def test_rejected(self, bad):
        with pytest.raises(fetch.ValidationError):
            fetch.build_target(bad)


class TestParseProfile:
    def test_full_profile(self):
        data = fetch.parse_profile(PROFILE_HTML, "https://www.facebook.com/zuck/")
        assert data["name"] == "Mark Zuckerberg"
        assert data["username"] == "zuck"
        assert data["user_id"] == "4"
        assert data["gender"] == "Male"
        assert data["follower_count"] == "121451836"
        assert data["profile_pic"] == "https://scontent.example/pic.jpg"
        assert data["cover_photo"] == "https://scontent.example/cover.jpg"
        assert data["profile_url"] == "https://www.facebook.com/zuck"

    def test_uid_only_profile_keeps_id(self):
        data = fetch.parse_profile(
            UID_ONLY_HTML, "https://www.facebook.com/profile.php?id=61550000000000"
        )
        assert data["username"] == "Not found"
        assert data["user_id"] == "61550000000000"
        assert data["profile_url"] == "https://www.facebook.com/profile.php?id=61550000000000"

    def test_user_id_from_json_fallback(self):
        data = fetch.parse_profile(JSON_ID_HTML, "https://www.facebook.com/somya")
        assert data["user_id"] == "1234567"
        assert data["username"] == "somya"


class TestExtractApps:
    def test_edges_parsed_and_deduplicated(self):
        apps = fetch.extract_apps(APPS_HTML)
        assert [a["name"] for a in apps["active"]] == ["Spotify", "Duplicated"]
        assert apps["active"][0]["connected_date"] == "2023-11-14 22:13:20"
        assert apps["expired"][0]["name"] == "OldGame"
        assert apps["expired"][0]["expired_date"] == "2020-09-13 12:26:40"
        assert apps["removed"][0]["name"] == "GoneApp"

    def test_empty_page_returns_empty_buckets(self):
        assert fetch.extract_apps("<html></html>") == {"active": [], "expired": [], "removed": []}

    def test_broken_json_does_not_crash(self):
        assert fetch.extract_apps('"activeApps":{"edges":[{"node":')["active"] == []


class TestCookies:
    def test_parse(self):
        assert fetch.parse_cookies("c_user=1; xs=abc=def;") == {"c_user": "1", "xs": "abc=def"}

    def test_empty(self):
        assert fetch.parse_cookies(None) == {}


class TestProfileApi:
    def test_get_by_username(self, client, monkeypatch):
        fake = fake_fetch()
        monkeypatch.setattr(fetch.client, "fetch", fake)
        body = client.get("/profile?username=zuck").get_json()
        assert body["success"] is True
        assert body["data"]["username"] == "zuck"
        assert fake.calls[0]["url"] == "https://www.facebook.com/zuck"

    def test_post_by_uid(self, client, monkeypatch):
        monkeypatch.setattr(fetch.client, "fetch", fake_fetch())
        body = client.post("/profile", json={"uid": "4"}).get_json()
        assert body["data"]["user_id"] == "4"

    def test_missing_input(self, client):
        response = client.get("/profile")
        assert response.status_code == 400
        assert response.get_json()["success"] is False

    def test_upstream_failure(self, client, monkeypatch):
        monkeypatch.setattr(fetch.client, "fetch", lambda url, cookies=None: (url, 500, None))
        assert client.get("/profile?username=zuck").status_code == 502

    def test_requires_api_key_when_configured(self, client, monkeypatch):
        monkeypatch.setattr(fetch, "API_KEY", "secret")
        monkeypatch.setattr(fetch.client, "fetch", fake_fetch())
        assert client.get("/profile?username=zuck").status_code == 401
        ok = client.get("/profile?username=zuck", headers={"X-API-Key": "secret"})
        assert ok.status_code == 200

    def test_rate_limit(self, client, monkeypatch):
        monkeypatch.setattr(fetch, "API_KEY", "")
        monkeypatch.setattr(fetch.limiter, "limit", 1)
        monkeypatch.setattr(fetch.client, "fetch", fake_fetch())
        assert client.get("/profile?username=zuck").status_code == 200
        throttled = client.get("/profile?username=zuck")
        assert throttled.status_code == 429
        assert "Retry-After" in throttled.headers


class TestAppsApi:
    def test_get_not_allowed(self, client):
        assert client.get("/apps?cookies=c_user=1;xs=2").status_code == 405

    def test_missing_cookies(self, client):
        assert client.post("/apps", json={}).get_json()["error"] == "Missing cookies"

    def test_incomplete_cookies(self, client):
        body = client.post("/apps", json={"cookies": "c_user=1"}).get_json()
        assert body["missing"] == ["xs"]

    def test_success(self, client, monkeypatch):
        monkeypatch.setattr(
            fetch.client,
            "fetch",
            lambda url, cookies=None: ("https://www.facebook.com/settings/", 200, APPS_HTML),
        )
        body = client.post("/apps", json={"cookies": "c_user=1; xs=2"}).get_json()
        assert body["summary"] == {
            "total_active": 2,
            "total_expired": 1,
            "total_removed": 1,
            "total_apps": 4,
        }


class TestBatch:
    def test_batch_mixed_inputs(self, client, monkeypatch):
        monkeypatch.setattr(fetch.client, "fetch", fake_fetch())
        response = client.post(
            "/batch/profile",
            json={"usernames": ["zuck"], "uids": [4], "urls": ["https://bad.test/x"]},
        )
        results = response.get_json()["results"]
        assert [r["result"]["status"] for r in results] == ["error", "success", "success"]

    def test_batch_rejects_oversized_input(self, client):
        response = client.post("/batch/profile", json={"uids": list(range(fetch.BATCH_MAX_URLS + 1))})
        assert response.status_code == 413

    def test_batch_requires_input(self, client):
        assert client.post("/batch/profile", json={}).status_code == 400


def test_healthz(client):
    assert client.get("/healthz").get_json()["status"] == "ok"


def test_index_lists_username_and_uid(client):
    body = client.get("/").get_json()
    assert "username" in json.dumps(body["examples"])
    assert body["version"] == fetch.APP_VERSION


def test_unavailable_profile_is_partial():
    data = fetch.parse_profile("<html></html>", "https://www.facebook.com/profile.php?id=5")
    assert data["status"] == "partial"
    assert data["user_id"] == "5"


def test_login_wall_redirect_is_reported(client, monkeypatch):
    monkeypatch.setattr(
        fetch.client,
        "fetch",
        lambda url, cookies=None: (
            "https://www.facebook.com/login/?next=%2Fzuck",
            200,
            PROFILE_HTML,
        ),
    )
    response = client.get("/profile?username=zuck")
    assert response.status_code == 200
    data = response.get_json()["data"]
    assert data["status"] == "partial"
    assert data["username"] == "zuck"
    assert data["profile_url"] == "https://www.facebook.com/zuck"


def test_login_wall_url_not_used_as_username():
    data = fetch.parse_profile(PROFILE_HTML, "https://www.facebook.com/login/")
    assert data["username"] == "zuck"
    assert fetch.is_login_wall("https://www.facebook.com/login/?next=x") is True
    assert fetch.is_login_wall("https://www.facebook.com/zuck") is False


def test_profile_accepts_optional_cookies(client, monkeypatch):
    fake = fake_fetch()
    monkeypatch.setattr(fetch.client, "fetch", fake)
    body = client.post(
        "/profile", json={"username": "zuck", "cookies": "c_user=1; xs=2"}
    ).get_json()
    assert body["success"] is True
    assert fake.calls[0]["cookies"]["c_user"] == "1"

    bad = client.post("/profile", json={"username": "zuck", "cookies": "xs=2"})
    assert bad.status_code == 400


def test_batch_propagates_cookies(client, monkeypatch):
    fake = fake_fetch()
    monkeypatch.setattr(fetch.client, "fetch", fake)
    response = client.post(
        "/batch/profile", json={"usernames": ["zuck"], "cookies": "c_user=1; xs=2"}
    )
    assert response.status_code == 200
    assert fake.calls[0]["cookies"]["xs"] == "2"


def test_facebook_400_is_explained(client, monkeypatch):
    monkeypatch.setattr(fetch.client, "fetch", lambda url, cookies=None: (url, 400, None))
    response = client.get("/profile?username=zuck")
    assert response.status_code == 502
    body = response.get_json()
    assert body["upstream_status"] == 400
    assert "IP is blocked" in body["error"]


def test_unreachable_facebook(client, monkeypatch):
    monkeypatch.setattr(fetch.client, "fetch", lambda url, cookies=None: (url, None, None))
    assert client.get("/profile?username=zuck").get_json()["error"] == "Could not reach Facebook"


def test_apps_rejects_login_wall(client, monkeypatch):
    monkeypatch.setattr(
        fetch.client,
        "fetch",
        lambda url, cookies=None: ("https://www.facebook.com/login/?next=%2Fsettings", 200, "<html></html>"),
    )
    response = client.post("/apps", json={"cookies": "c_user=1; xs=2"})
    assert response.status_code == 502
    assert "login wall" in response.get_json()["error"]


def test_apps_rejects_page_without_app_data(client, monkeypatch):
    monkeypatch.setattr(
        fetch.client,
        "fetch",
        lambda url, cookies=None: ("https://www.facebook.com/settings/?tab=applications", 200, "<html>hi</html>"),
    )
    response = client.post("/apps", json={"cookies": "c_user=1; xs=2"})
    assert response.status_code == 502
    assert "no app data" in response.get_json()["error"]


def test_login_wall_without_username_still_errors(client, monkeypatch):
    monkeypatch.setattr(
        fetch.client,
        "fetch",
        lambda url, cookies=None: ("https://www.facebook.com/login/", 200, "<html></html>"),
    )
    response = client.get("/profile?uid=5")
    assert response.status_code == 502
    assert "login wall" in response.get_json()["error"]


def test_username_from_nested_encoded_next():
    url = (
        "https://www.facebook.com/login/?next=https%3A%2F%2Fwww.facebook.com%2Fsohel%2F"
    )
    assert fetch.username_from_login_wall(url) == "sohel"
    assert fetch.username_from_login_wall("https://www.facebook.com/login/?next=%2Fsettings") is None


def test_proxy_url_is_applied_to_session(monkeypatch):
    monkeypatch.setattr(fetch, "PROXY_URL", "http://proxy.local:8080")
    client_ = fetch.FacebookClient()
    assert client_.session.proxies["https"] == "http://proxy.local:8080"
    assert fetch.FacebookClient(proxy_url=None).session.proxies.get("https")
    monkeypatch.setattr(fetch, "PROXY_URL", "")
    assert not fetch.FacebookClient().session.proxies


LOGGED_IN_HTML = r"""
<html><head><title>Facebook</title></head><body>
<script>{"__bbox":{"complete":true,"result":{"data":{"user":{"profile_header_renderer":
{"user":{"__isProfile":"User","name":"Test Person","profile_picture_for_sticky_bar":
{"uri":"https:\/\/cdn.example.com\/pic.jpg"}},"__isEntity":"User","__typename":"User",
"url":"https:\/\/www.facebook.com\/test.person","gender":"FEMALE","cover_photo":
{"focus":{"x":0.5,"y":0.5},"photo":{"id":"1","image":{"uri":"https:\/\/cdn.example.com\/cover.jpg"}}}}}}}},
"null":null}</script>
<script>:{"__dr":"ProfileCometTimelineListViewRoot.react"},"props":{"viewerID":"9",
"userVanity":"test.person","userID":"12345"}</script>
</body></html>
"""


def test_parse_profile_logged_in_page_without_og_tags():
    data = fetch.parse_profile(LOGGED_IN_HTML, "https://www.facebook.com/")

    assert data["name"] == "Test Person"
    assert data["username"] == "test.person"
    assert data["user_id"] == "12345"
    assert data["gender"] == "Female"
    assert data["profile_pic"] == "https://cdn.example.com/pic.jpg"
    assert data["cover_photo"] == "https://cdn.example.com/cover.jpg"
    assert data["status"] == "success"


def test_window_uri_reads_first_uri_after_marker():
    html = '{"cover_photo":{"photo":{"image":{"uri":"https:\\/\\/cdn.example.com\\/c.jpg"}}}}'

    assert fetch._window_uri(html, '"cover_photo"') == "https://cdn.example.com/c.jpg"
    assert fetch._window_uri(html, '"absent"') is None


def test_parse_profile_public_markup_still_preferred():
    data = fetch.parse_profile(PROFILE_HTML, "https://www.facebook.com/zuck/")

    assert data["name"] == "Mark Zuckerberg"
    assert data["gender"] == "Male"
    assert data["profile_pic"] == "https://scontent.example/pic.jpg"


class TestDeploymentSession:
    def test_uses_deployment_cookies_when_request_has_none(self, client, monkeypatch):
        fake = fake_fetch()
        monkeypatch.setattr(fetch.client, "fetch", fake)
        monkeypatch.setattr(fetch, "DEFAULT_COOKIES", "c_user=1000; xs=secret")

        body = client.get("/profile?uid=4").get_json()

        assert body["success"] is True
        assert fake.calls[0]["cookies"]["c_user"] == "1000"

    def test_body_cookies_override_deployment_session(self, client, monkeypatch):
        fake = fake_fetch()
        monkeypatch.setattr(fetch.client, "fetch", fake)
        monkeypatch.setattr(fetch, "DEFAULT_COOKIES", "c_user=1000; xs=secret")

        client.post("/profile", json={"uid": "4", "cookies": "c_user=2222; xs=abc"})

        assert fake.calls[0]["cookies"]["c_user"] == "2222"

    def test_without_configured_session_nothing_is_sent(self, client, monkeypatch):
        fake = fake_fetch()
        monkeypatch.setattr(fetch.client, "fetch", fake)
        monkeypatch.setattr(fetch, "DEFAULT_COOKIES", "")

        client.get("/profile?uid=4")

        assert fake.calls[0]["cookies"] is None


THUMB_HTML = """
<html><head>
<meta property="og:title" content="Thumb Tester" />
<meta property="og:url" content="https://www.facebook.com/thumb.tester/" />
<meta property="og:image" content="https://scontent.example/pic.jpg?cstp=mx1364x1364&amp;ctp=s40x40" />
</head><body>
<script>{"cover_photo":{"photo":{"image":{"uri":"https://scontent.example/cover.jpg?cstp=mx3366x1246&ctp=s960x960"}}}}</script>
</body></html>
"""


def test_max_resolution_drops_only_the_size_hint():
    url = "https://scontent.example/x.jpg?stp=cp0&cstp=mx1364x1364&ctp=s40x40&_nc_cat=1"

    assert fetch._max_resolution(url) == "https://scontent.example/x.jpg?stp=cp0&cstp=mx1364x1364&_nc_cat=1"
    assert fetch._max_resolution("https://scontent.example/x.jpg") == "https://scontent.example/x.jpg"
    assert fetch._max_resolution("Not found") == "Not found"


def test_images_returned_at_full_resolution():
    data = fetch.parse_profile(THUMB_HTML, "https://www.facebook.com/thumb.tester/")

    assert data["profile_pic"] == "https://scontent.example/pic.jpg?cstp=mx1364x1364"
    assert data["cover_photo"] == "https://scontent.example/cover.jpg?cstp=mx3366x1246"


BENGALI_PAGE_HTML = r"""
<html><body><script>
{"profile_header_renderer":{"__typename":"XFBProfileEntityConvergenceHeaderRenderer",
"user":{"__isProfile":"User","name":"\u098f\u09b8 \u0986\u09b0 \u09b0\u09cb\u0995\u09a8",
"profile_picture_for_sticky_bar":{"uri":"https:\/\/cdn.example.com\/b.jpg"}}}},
{"text":"12.5M followers","uri":"https:\/\/www.facebook.com\/sr.rokon\/followers\/"}
</script></body></html>
"""


def test_bengali_name_is_decoded_from_escaped_json():
    data = fetch.parse_profile(BENGALI_PAGE_HTML, "https://www.facebook.com/sr.rokon")

    assert data["name"] == "এস আর রোকন"
    assert data["status"] == "success"


def test_follower_count_from_logged_in_text():
    data = fetch.parse_profile(BENGALI_PAGE_HTML, "https://www.facebook.com/sr.rokon")

    assert data["follower_count"] == "12500000"


def test_expand_count_handles_suffixes_and_rejects_noise():
    assert fetch._expand_count("121", "M") == "121000000"
    assert fetch._expand_count("6.4", "M") == "6400000"
    assert fetch._expand_count("1,234") == "1234"
    assert fetch._expand_count("abc") is None
    assert fetch._expand_count("1.2") is None


def test_bengali_names_leave_the_api_as_utf8(client, monkeypatch):
    monkeypatch.setattr(
        fetch.client, "fetch",
        lambda url, cookies=None: ("https://www.facebook.com/sr.rokon", 200, BENGALI_PAGE_HTML),
    )

    body = client.get("/profile?username=sr.rokon").get_data(as_text=True)

    assert "এস আর রোকন" in body
    assert "\\u098f" not in body
