"""Offline protocol and REST integration checks; no Pica account is required."""
import copy
import importlib.util
import io
import os
from pathlib import Path
import struct
import sys
import unittest
from unittest.mock import patch
from urllib.parse import quote, urlsplit

from PIL import Image
import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "cloud-functions"))
# Tests must not initialize a developer's real SQLite / Redis cache at import.
with patch.dict(os.environ, {"CACHE_DB": "", "REDIS_URL": ""}):
    import backend
    import pica
    import runtime

COMIC = "507f1f77bcf86cd799439011"
EPISODE = "507f191e810c19729de860ea"
ENVIRONMENT = {
    "PUBLIC_URL": "https://reader.example/base",
    "PICA_API_URL": "https://api.example",
    "PICA_API_DOMAINS": "",
    "PICA_IMAGE_QUALITY": "medium",
    "PICA_TOKEN": "server-token",
    "PICA_EMAIL": "",
    "PICA_PASSWORD": "",
    "CACHE_NAMESPACE": "pica-test",
    "CACHE_DB": "",
    "REDIS_URL": "",
}


def media(path):
    return {"fileServer": "https://images.example", "path": path, "originalName": path}


class FakeResponse:
    def __init__(self, status=200, data=None, content=b"", code=None):
        self.status_code = status
        self.payload = {"code": code or status, "data": data or {}}
        self.content = content

    def json(self):
        return copy.deepcopy(self.payload)


class FakeTransport:
    RequestException = requests.RequestException

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if not self.responses:
            raise AssertionError("Unexpected HTTP request: " + url)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    def get(self, url, **kwargs):
        return self.request("GET", url, **kwargs)


class PicaTestCase(unittest.TestCase):
    def setUp(self):
        self.environment = patch.dict(os.environ, ENVIRONMENT)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        with runtime.cache.guard:
            runtime.cache.items.clear()
            runtime.cache.leases.clear()
            runtime.cache.size = 0
        self.api = backend.app.test_client()


class ProtocolTests(PicaTestCase):
    def test_signature_matches_reference_vector_and_covers_query(self):
        self.assertEqual(
            pica.signature("comics/advanced-search?page=2", "1797062400", "AbCd1234", "POST"),
            "ed7c8c2f3835a5275aff03e3f06523b17780f235441d13640eac2b752d280f61",
        )
        self.assertNotEqual(
            pica.signature("comics?page=1", "1", "abc", "GET"),
            pica.signature("comics?page=2", "1", "abc", "GET"),
        )

    def test_headers_sign_exact_wire_path_and_strip_bearer(self):
        transport = FakeTransport(FakeResponse(data={"comics": {}}))
        with backend.app.test_request_context(headers={"Authorization": "Bearer caller-token"}):
            pica.PicaClient(transport).request("POST", "comics/advanced-search", params={"page": 2},
                                               body={"keyword": "test", "sort": "dd"})
        method, url, kwargs = transport.calls[0]
        self.assertEqual(url, "https://api.example/comics/advanced-search?page=2")
        headers = kwargs["headers"]
        self.assertEqual(headers["authorization"], "caller-token")
        self.assertEqual(headers["signature"], pica.signature(url.split(".example/")[1], headers["time"], headers["nonce"], method))
        self.assertEqual(headers["app-version"], "20251017")
        self.assertEqual(headers["app-uuid"], "webUUIDv2")
        self.assertEqual(len(headers["nonce"]), 32)
        self.assertFalse(kwargs["allow_redirects"])

    def test_cookie_token_and_empty_bearer_do_not_fall_back_to_server(self):
        with backend.app.test_request_context(headers={"Cookie": "pica_token=from-cookie"}):
            self.assertEqual(pica.credentials()[0:2], ("caller", "from-cookie"))
        transport = FakeTransport()
        with backend.app.test_request_context(headers={"Authorization": "Bearer "}):
            with self.assertRaises(runtime.ApiError) as raised:
                pica.PicaClient(transport).request("GET", "comics/test")
        self.assertEqual(raised.exception.status, 401)
        self.assertEqual(transport.calls, [])

    def test_account_login_commits_after_profile_and_reuses_token(self):
        os.environ.update(PICA_TOKEN="", PICA_EMAIL="person@example.com", PICA_PASSWORD="secret")
        transport = FakeTransport(
            FakeResponse(data={"token": "login-token"}),
            FakeResponse(data={"user": {"_id": "user-id"}}),
            FakeResponse(data={"comic": {"_id": COMIC}}),
            FakeResponse(data={"comic": {"_id": COMIC}}),
        )
        client = pica.PicaClient(transport)
        with backend.app.test_request_context():
            client.request("GET", "comics/" + COMIC)
            client.request("GET", "comics/" + COMIC)
        self.assertEqual(len(transport.calls), 4)
        self.assertTrue(transport.calls[0][1].endswith("/auth/sign-in"))
        self.assertEqual(transport.calls[0][2]["json"], {"email": "person@example.com", "password": "secret"})
        self.assertNotIn("authorization", transport.calls[0][2]["headers"])
        self.assertTrue(transport.calls[1][1].endswith("/users/profile"))
        self.assertEqual(transport.calls[-1][2]["headers"]["authorization"], "login-token")

    def test_profile_failure_does_not_cache_login(self):
        os.environ.update(PICA_TOKEN="", PICA_EMAIL="person@example.com", PICA_PASSWORD="secret")
        transport = FakeTransport(FakeResponse(data={"token": "bad-token"}), FakeResponse(data={"user": {}}))
        client = pica.PicaClient(transport)
        with backend.app.test_request_context(), self.assertRaises(runtime.ApiError):
            client.request("GET", "comics/" + COMIC)
        self.assertIsNone(runtime.cache.get(client._session_key("person@example.com", "secret")))

    def test_account_401_reauthenticates_once(self):
        os.environ.update(PICA_TOKEN="", PICA_EMAIL="person@example.com", PICA_PASSWORD="secret")
        transport = FakeTransport(
            FakeResponse(data={"token": "stale"}), FakeResponse(data={"user": {"_id": "u"}}),
            FakeResponse(status=401),
            FakeResponse(data={"token": "renewed"}), FakeResponse(data={"user": {"_id": "u"}}),
            FakeResponse(data={"comic": {"_id": COMIC}}),
        )
        with backend.app.test_request_context():
            result = pica.PicaClient(transport).request("GET", "comics/" + COMIC)
        self.assertEqual(result["comic"]["_id"], COMIC)
        self.assertEqual(len(transport.calls), 6)
        self.assertEqual(transport.calls[-1][2]["headers"]["authorization"], "renewed")

    def test_caller_401_preserved_without_server_login(self):
        transport = FakeTransport(FakeResponse(status=401))
        with backend.app.test_request_context(headers={"Authorization": "bad-token"}):
            with self.assertRaises(runtime.ApiError) as raised:
                pica.PicaClient(transport).request("GET", "comics/" + COMIC)
        self.assertEqual(raised.exception.status, 401)
        self.assertEqual(len(transport.calls), 1)

    def test_domain_failover_on_network_error_and_5xx(self):
        os.environ.update(PICA_API_URL="", PICA_API_DOMAINS="first.example,second.example,third.example")
        transport = FakeTransport(requests.ConnectionError(), FakeResponse(status=503), FakeResponse(data={"ok": True}))
        with backend.app.test_request_context():
            self.assertTrue(pica.PicaClient(transport).request("GET", "comics")["ok"])
        self.assertEqual([urlsplit(call[1]).hostname for call in transport.calls], ["first.example", "second.example", "third.example"])

    def test_redirects_try_another_domain_without_following_location(self):
        os.environ.update(PICA_API_URL="", PICA_API_DOMAINS="first.example,second.example")
        transport = FakeTransport(FakeResponse(status=301), FakeResponse(data={"ok": True}))
        with backend.app.test_request_context():
            self.assertTrue(pica.PicaClient(transport).request("GET", "comics")["ok"])
        self.assertEqual(len(transport.calls), 2)
        self.assertTrue(all(not call[2]["allow_redirects"] for call in transport.calls))

    def test_account_reauthentication_stops_after_one_retry(self):
        os.environ.update(PICA_TOKEN="", PICA_EMAIL="person@example.com", PICA_PASSWORD="secret")
        transport = FakeTransport(
            FakeResponse(data={"token": "first"}), FakeResponse(data={"user": {"_id": "u"}}),
            FakeResponse(status=401),
            FakeResponse(data={"token": "second"}), FakeResponse(data={"user": {"_id": "u"}}),
            FakeResponse(status=401),
        )
        with backend.app.test_request_context(), self.assertRaises(runtime.ApiError) as raised:
            pica.PicaClient(transport).request("GET", "comics/" + COMIC)
        self.assertEqual(raised.exception.status, 401)
        self.assertEqual(len(transport.calls), 6)

    def test_all_unavailable_domains_fail_with_502(self):
        os.environ.update(PICA_API_URL="", PICA_API_DOMAINS="first.example,second.example")
        transport = FakeTransport(requests.ConnectionError(), FakeResponse(status=503))
        with backend.app.test_request_context(), self.assertRaises(runtime.ApiError) as raised:
            pica.PicaClient(transport).request("GET", "comics")
        self.assertEqual(raised.exception.status, 502)
        self.assertEqual(len(transport.calls), 2)

    def test_business_errors_do_not_fail_over(self):
        os.environ.update(PICA_API_URL="", PICA_API_DOMAINS="first.example,second.example")
        for status in (401, 403, 404, 429):
            with self.subTest(status=status):
                transport = FakeTransport(FakeResponse(status=status))
                with backend.app.test_request_context(), self.assertRaises(runtime.ApiError) as raised:
                    pica.PicaClient(transport).request("GET", "comics")
                self.assertEqual(raised.exception.status, status)
                self.assertEqual(len(transport.calls), 1)

    def test_json_business_status_is_preserved(self):
        transport = FakeTransport(FakeResponse(status=200, code=429))
        with backend.app.test_request_context(), self.assertRaises(runtime.ApiError) as raised:
            pica.PicaClient(transport).request("GET", "comics")
        self.assertEqual(raised.exception.status, 429)

    def test_image_download_receives_no_api_credentials(self):
        transport = FakeTransport(FakeResponse(content=b"image"))
        with backend.app.test_request_context(headers={"Authorization": "private-token", "Cookie": "pica_token=secret"}):
            result = pica.PicaClient(transport).fetch_image(media("book/a b.jpg"))
        self.assertEqual(result, b"image")
        self.assertEqual(transport.calls[0], ("GET", "https://images.example/static/book/a%20b.jpg", {}))

    def test_invalid_api_origin_is_rejected(self):
        for url in ("http://api.example", "https://api.example/path", "https://user:secret@api.example", "https://api.example?a=b"):
            with self.subTest(url=url):
                os.environ["PICA_API_URL"] = url
                with self.assertRaises(runtime.ApiError):
                    pica.api_origins()


class RouteTests(PicaTestCase):
    def setUp(self):
        super().setUp()
        self.calls = []
        self.search_keywords = []
        self.chapter_pages = 3
        self.changed_episode = False
        self.changed_page_count = False
        self.image_patcher = patch.object(backend.client, "fetch_image", return_value=self.image_bytes())
        self.fetch_image = self.image_patcher.start()
        self.addCleanup(self.image_patcher.stop)
        self.request_patcher = patch.object(backend.client, "request", side_effect=self.upstream)
        self.request_mock = self.request_patcher.start()
        self.addCleanup(self.request_patcher.stop)

    @staticmethod
    def image_bytes():
        output = io.BytesIO()
        with Image.new("RGBA", (64, 32), (40, 100, 160, 128)) as image:
            image.save(output, "PNG")
        return output.getvalue()

    def upstream(self, method, path, body=None, params=None):
        self.calls.append((method, path, body, params))
        page = (params or {}).get("page", 1)
        if path == "comics/advanced-search":
            self.search_keywords.append(body["keyword"])
            return {"comics": {"docs": [{"_id": COMIC, "title": "Sample", "pagesCount": 88}], "page": page, "pages": 2}}
        if path == "comics/" + COMIC:
            return {"comic": {"_id": COMIC, "title": "Sample", "thumb": media("cover.jpg"),
                              "categories": ["Adventure"], "tags": ["Adventure", "Action"],
                              "author": "Author", "description": "Description", "pagesCount": 88, "totalViews": 123}}
        if path == f"comics/{COMIC}/eps":
            if page == 1:
                docs = [{"_id": "episode-20", "order": 20, "title": "Second"}]
            else:
                docs = [{"_id": EPISODE, "order": 5, "title": "First"}]
            return {"eps": {"docs": docs, "page": page, "pages": 2}}
        if path == f"comics/{COMIC}/order/5/pages":
            episode_id = "different" if self.changed_episode and page > 1 else EPISODE
            docs = [{"media": media(f"pages/{number}.jpg")} for number in range((page - 1) * 40 + 1, min(page * 40, 83) + 1)]
            return {"ep": {"_id": episode_id, "title": "First"},
                    "pages": {"docs": docs, "page": page, "pages": self.chapter_pages + (1 if self.changed_page_count and page > 1 else 0)}}
        raise AssertionError("Unexpected API path: " + path)

    def test_config_health_and_serverless_entries(self):
        config = self.api.get("/config/").get_json()["PicaComic"]
        self.assertEqual(config["idType"], "string")
        self.assertEqual(config["apiUrl"], "https://reader.example/base")
        self.assertEqual(self.api.get("/health").get_json()["source"], "PicaComic")
        for index, path in enumerate((ROOT / "index.py", ROOT / "cloud-functions/index.py", ROOT / "cloud-functions/[[default]].py")):
            spec = importlib.util.spec_from_file_location(f"entry_{index}", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            self.assertEqual(module.app.test_client().get("/health").status_code, 200)
        self.assertEqual(self.calls, [])

    def test_search_mapping_and_single_url_decode(self):
        for keyword in ("测试漫画", "%E4%BD%A0", "100%", "a+b"):
            response = self.api.get("/search/" + quote(keyword, safe="") + "/1")
            self.assertEqual(response.status_code, 200)
            data = response.get_json()
            self.assertTrue(data["has_more"])
            self.assertEqual(data["results"][0]["comic_id"], COMIC)
            self.assertEqual(data["results"][0]["pages"], 88)
            self.assertEqual(self.search_keywords[-1], keyword)
        response = self.api.get("/search/test/2?sort=vd")
        self.assertFalse(response.get_json()["has_more"])
        self.assertEqual(self.calls[-1][2]["sort"], "vd")

    def test_album_maps_string_id_and_first_chapter_page_count(self):
        response = self.api.get("/album/" + COMIC)
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(data["item_id"], COMIC)
        self.assertEqual(data["page_count"], 83)
        self.assertEqual(data["total_pages"], 88)
        self.assertEqual(data["total_chapters"], 2)
        self.assertEqual(data["tags"], ["Adventure", "Action"])
        self.assertEqual(data["views"], 123)
        self.assertEqual(self.fetch_image.call_count, 0)

    def test_reads_all_episode_and_image_pages_in_order(self):
        response = self.api.get(f"/photo/{COMIC}/chapter/1")
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(len(data["images"]), 83)
        self.assertEqual(data["title"], "First")
        self.assertIn(f"/image/episode/{COMIC}/5/", data["images"][0]["url"])
        self.assertTrue(data["images"][-1]["url"].endswith("/83"))
        self.assertEqual([call[3]["page"] for call in self.calls if call[1].endswith("/pages")], [1, 2, 3])
        self.assertEqual(self.fetch_image.call_count, 0)

    def test_changed_episode_is_rejected_during_pagination(self):
        self.changed_episode = True
        response = self.api.get(f"/photo/{COMIC}/chapter/1")
        self.assertEqual(response.status_code, 409)
        self.assertNotIn("images", response.get_json())

    def test_changed_page_count_is_rejected_during_pagination(self):
        self.changed_page_count = True
        self.assertEqual(self.api.get(f"/photo/{COMIC}/chapter/1").status_code, 409)

    def test_versioned_image_warm_cache_precedes_metadata(self):
        listing = self.api.get(f"/photo/{COMIC}/chapter/1").get_json()
        url = listing["images"][0]["url"].replace("https://reader.example/base", "")
        response = self.api.get(url + "?width=32&quality=75")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "image/jpeg")
        self.assertEqual(response.headers["X-Image-Actual-Size"], "32x16")
        self.assertEqual(response.headers["Cache-Control"], "private, no-store")
        self.assertEqual(int(response.headers["Content-Length"]), len(response.data))
        call_count = len(self.calls)
        with patch.object(backend, "chapter_content", side_effect=AssertionError("metadata should not be read")):
            cached = self.api.get(url + "?width=32&quality=75")
        self.assertEqual(cached.headers["X-Cache"], "HIT")
        self.assertEqual(len(self.calls), call_count)
        self.assertEqual(self.fetch_image.call_count, 1)
        conditional = self.api.get(url + "?width=32&quality=75", headers={"If-None-Match": response.headers["ETag"]})
        self.assertEqual(conditional.status_code, 304)
        self.assertEqual(conditional.headers["Cache-Control"], "private, no-store")

    def test_old_content_version_is_rejected(self):
        response = self.api.get(f"/image/episode/{COMIC}/5/0000000000000000/1")
        self.assertEqual(response.status_code, 404)
        self.fetch_image.assert_not_called()

    def test_content_version_tracks_id_and_path_but_not_cdn_host(self):
        content = {"episode": {"_id": EPISODE}, "images": [media("a.jpg")]}
        version = backend.content_token(content)
        content["images"][0]["fileServer"] = "https://new-images.example"
        self.assertEqual(version, backend.content_token(content))
        content["images"][0]["path"] = "b.jpg"
        self.assertNotEqual(version, backend.content_token(content))

    def test_legacy_page_route_fetches_correct_global_page(self):
        response = self.api.get(f"/photo/{COMIC}/chapter/1/83.jpg?ifPNG=1")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "image/png")
        self.fetch_image.assert_called_once_with(media("pages/83.jpg"))

    def test_jpeg_png_lvgl8_lvgl9_and_user_agent_compatibility(self):
        cover = f"/album/{COMIC}/cover"
        for options, mimetype in (("", "image/jpeg"), ("?ifPNG=1", "image/png")):
            with self.subTest(options=options):
                response = self.api.get(cover + options)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.mimetype, mimetype)
        for major in (8, 9):
            response = self.api.get(cover + f"?ifLVGL=1&ifPNG=1&lvgl={major}&w=16")
            self.assertEqual(response.mimetype, "application/octet-stream")
            if major == 9:
                self.assertEqual(struct.unpack("<BBHHHHH", response.data[:12]), (0x19, 10, 0, 16, 8, 16, 0))
                self.assertEqual(len(response.data), 12 + 1024 + 16 * 8)
            else:
                self.assertEqual(struct.unpack("<I", response.data[:4])[0], 10 | 16 << 10 | 8 << 21)
                self.assertEqual(len(response.data), 4 + 1024 + 16 * 8)
        inferred = self.api.get(cover + "?ifLVGL=1&w=16", headers={"User-Agent": "Reader/O65M/1.0"})
        self.assertEqual(inferred.data[0], 0x19)

    def test_cache_separates_callers_and_server_accounts(self):
        cover = f"/album/{COMIC}/cover"
        first = self.api.get(cover)
        self.assertEqual(first.headers["X-Cache"], "MISS")
        self.assertEqual(self.api.get(cover).headers["X-Cache"], "HIT")
        self.assertEqual(self.api.get(cover, headers={"Authorization": "caller-a"}).headers["X-Cache"], "MISS")
        self.assertEqual(self.api.get(cover, headers={"Authorization": "caller-b"}).headers["X-Cache"], "MISS")
        os.environ["PICA_TOKEN"] = "different-server-token"
        self.assertEqual(self.api.get(cover).headers["X-Cache"], "MISS")
        self.assertEqual(self.fetch_image.call_count, 4)
        os.environ["PICA_IMAGE_QUALITY"] = "original"
        self.assertEqual(self.api.get(cover).headers["X-Cache"], "MISS")

    def test_invalid_arguments_return_json_and_do_not_download_images(self):
        for path, status in (
            ("/search/test/0", 400), ("/search/test/1?sort=bad", 400),
            (f"/photo/{COMIC}/chapter/0", 400), (f"/photo/{COMIC}/chapter/3", 404),
            (f"/photo/{COMIC}/chapter/1/0.jpg", 400), (f"/photo/{COMIC}/chapter/1/1.jpg.evil", 400),
            (f"/album/{COMIC}/cover?width=99999", 400), ("/album/invalid!", 400),
            ("/unknown", 404),
        ):
            with self.subTest(path=path):
                response = self.api.get(path)
                self.assertEqual(response.status_code, status)
                self.assertEqual(response.get_json()["code"], status)
        self.assertEqual(self.api.post("/config").status_code, 405)
        self.fetch_image.assert_not_called()

    def test_debug_headers_redact_all_credentials(self):
        response = self.api.get("/debug/headers", headers={"Authorization": "secret", "X-Api-Key": "secret", "Proxy-Authorization": "secret"})
        self.assertNotIn(b"secret", response.data)
        self.assertEqual(response.get_json()["headers"]["Authorization"], "[redacted]")

    def test_missing_authentication_returns_401_before_network(self):
        os.environ["PICA_TOKEN"] = ""
        self.request_patcher.stop()
        transport = FakeTransport()
        with patch.object(backend.client, "transport", transport):
            response = self.api.get("/search/test/1")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(transport.calls, [])


if __name__ == "__main__":
    unittest.main()
