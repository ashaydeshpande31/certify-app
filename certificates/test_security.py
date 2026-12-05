"""Tests for certificates/security.py: rate limiting, the throttle decorator,
ExtraSecurityMiddleware and the allauth adapters."""

import json
from unittest import mock

from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, override_settings

from certificates import security
from certificates.security import (
    MAX_BODY_BYTES,
    THROTTLE_MESSAGE,
    ExtraSecurityMiddleware,
    GoogleOnlySocialAdapter,
    NoPasswordSignupAdapter,
    allow,
    client_ip,
    throttle,
)


class FakeUser:
    """Just enough of a user for throttle(): authenticated, with a pk."""

    is_authenticated = True

    def __init__(self, pk):
        self.pk = pk


def ok_view(request, *args, **kwargs):
    return HttpResponse("ok")


class CacheClearingTestCase(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.factory = RequestFactory()

    def tearDown(self):
        cache.clear()


# --- client_ip ---------------------------------------------------------------

class ClientIpTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def test_ignores_faked_leading_entries(self):
        request = self.factory.get("/", HTTP_X_FORWARDED_FOR="6.6.6.6, 7.7.7.7, 203.0.113.7")
        self.assertEqual(client_ip(request), "203.0.113.7")

    def test_strips_whitespace_from_forwarded_address(self):
        request = self.factory.get("/", HTTP_X_FORWARDED_FOR="6.6.6.6,   198.51.100.4   ")
        self.assertEqual(client_ip(request), "198.51.100.4")

    @override_settings(TRUSTED_PROXY_COUNT=2)
    def test_uses_entry_at_proxy_depth(self):
        # Visitor fakes 6.6.6.6; first proxy saw 203.0.113.7; second proxy saw the first one.
        request = self.factory.get("/", HTTP_X_FORWARDED_FOR="6.6.6.6, 203.0.113.7, 10.0.0.1")
        self.assertEqual(client_ip(request), "203.0.113.7")

    @override_settings(TRUSTED_PROXY_COUNT=3)
    def test_fewer_entries_than_proxies_uses_leftmost(self):
        request = self.factory.get("/", HTTP_X_FORWARDED_FOR="203.0.113.7, 10.0.0.1")
        self.assertEqual(client_ip(request), "203.0.113.7")

    @override_settings(TRUSTED_PROXY_COUNT=0)
    def test_no_proxy_ignores_forwarded_header(self):
        request = self.factory.get("/", HTTP_X_FORWARDED_FOR="6.6.6.6", REMOTE_ADDR="192.0.2.55")
        self.assertEqual(client_ip(request), "192.0.2.55")

    def test_blank_forwarded_entries_fall_back_to_remote_addr(self):
        request = self.factory.get("/", HTTP_X_FORWARDED_FOR=" , ", REMOTE_ADDR="192.0.2.55")
        self.assertEqual(client_ip(request), "192.0.2.55")

    def test_falls_back_to_remote_addr(self):
        request = self.factory.get("/", REMOTE_ADDR="192.0.2.55")
        self.assertEqual(client_ip(request), "192.0.2.55")

    def test_empty_forwarded_header_falls_back_to_remote_addr(self):
        request = self.factory.get("/", HTTP_X_FORWARDED_FOR="", REMOTE_ADDR="192.0.2.55")
        self.assertEqual(client_ip(request), "192.0.2.55")

    def test_returns_unknown_without_any_address(self):
        request = self.factory.get("/")
        del request.META["REMOTE_ADDR"]
        self.assertEqual(client_ip(request), "unknown")

    def test_truncates_long_forwarded_value_to_64_chars(self):
        request = self.factory.get("/", HTTP_X_FORWARDED_FOR="a" * 500)
        self.assertEqual(client_ip(request), "a" * 64)

    def test_truncates_long_remote_addr_to_64_chars(self):
        request = self.factory.get("/", REMOTE_ADDR="b" * 500)
        self.assertEqual(client_ip(request), "b" * 64)


# --- allow -------------------------------------------------------------------

class AllowTests(CacheClearingTestCase):
    def test_permits_calls_up_to_the_limit_then_refuses(self):
        results = [allow("k", 3, 60) for _ in range(5)]
        self.assertEqual(results, [True, True, True, False, False])

    def test_keys_are_counted_independently(self):
        self.assertTrue(allow("a", 1, 60))
        self.assertFalse(allow("a", 1, 60))
        self.assertTrue(allow("b", 1, 60))

    def test_limit_of_zero_refuses_immediately(self):
        self.assertFalse(allow("zero", 0, 60))

    def test_counter_resets_in_the_next_window(self):
        with mock.patch.object(security.time, "time", return_value=1000.0):
            self.assertTrue(allow("w", 1, 60))
            self.assertFalse(allow("w", 1, 60))
        with mock.patch.object(security.time, "time", return_value=1000.0 + 60):
            self.assertTrue(allow("w", 1, 60))

    def test_same_window_shares_one_counter(self):
        # 960 and 1019 both fall in bucket 16 for a 60 s window.
        with mock.patch.object(security.time, "time", return_value=960.0):
            self.assertTrue(allow("s", 1, 60))
        with mock.patch.object(security.time, "time", return_value=1019.9):
            self.assertFalse(allow("s", 1, 60))

    def test_counter_expires_slightly_after_window(self):
        with mock.patch.object(security.cache, "add", wraps=cache.add) as add:
            allow("ttl", 5, 60)
        add.assert_called_once()
        self.assertEqual(add.call_args.args[2], 65)

    def test_broken_cache_fails_open(self):
        with mock.patch.object(security.cache, "incr", side_effect=RuntimeError("cache down")):
            self.assertTrue(allow("broken", 0, 60))

    def test_cache_add_error_fails_open(self):
        with mock.patch.object(security.cache, "add", side_effect=ConnectionError("no redis")):
            self.assertTrue(allow("broken-add", 0, 60))


# --- throttle ----------------------------------------------------------------

class ThrottleTests(CacheClearingTestCase):
    def anon_request(self, method="get", ip="192.0.2.1"):
        request = getattr(self.factory, method)("/x", REMOTE_ADDR=ip)
        request.user = AnonymousUser()
        return request

    def user_request(self, pk, method="get", ip="192.0.2.1"):
        request = getattr(self.factory, method)("/x", REMOTE_ADDR=ip)
        request.user = FakeUser(pk)
        return request

    def test_passes_through_under_the_limit(self):
        view = throttle("t", limit=2)(ok_view)
        response = view(self.anon_request())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"ok")

    def test_forwards_view_arguments(self):
        seen = {}

        def view(request, *args, **kwargs):
            seen["args"], seen["kwargs"] = args, kwargs
            return HttpResponse("ok")

        throttle("t", limit=5)(view)(self.anon_request(), 1, slug="abc")
        self.assertEqual(seen, {"args": (1,), "kwargs": {"slug": "abc"}})

    def test_preserves_view_name(self):
        self.assertEqual(throttle("t", limit=1)(ok_view).__name__, "ok_view")

    def test_json_kind_returns_429_json(self):
        view = throttle("t", limit=1, kind="json")(ok_view)
        view(self.anon_request())
        response = view(self.anon_request())
        self.assertEqual(response.status_code, 429)
        self.assertEqual(json.loads(response.content), {"error": THROTTLE_MESSAGE})

    def test_page_kind_returns_429_plain_text(self):
        view = throttle("t", limit=1, kind="page")(ok_view)
        view(self.anon_request())
        response = view(self.anon_request())
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response["Content-Type"], "text/plain")
        self.assertEqual(response.content.decode(), THROTTLE_MESSAGE)

    def test_send_kind_returns_200_stop_payload(self):
        view = throttle("t", limit=1, kind="send")(ok_view)
        view(self.anon_request())
        response = view(self.anon_request())
        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.content)
        self.assertIs(payload["stop"], True)
        self.assertEqual(payload["error"], THROTTLE_MESSAGE)
        self.assertEqual(payload["sent"], 0)
        self.assertEqual(payload["remaining"], 1)
        for key in ("failed", "sent_total", "failed_total", "total", "used_24h", "daily_limit"):
            self.assertIn(key, payload)

    def test_view_is_not_called_when_throttled(self):
        inner = mock.Mock(return_value=HttpResponse("ok"))
        view = throttle("t", limit=1)(inner)
        view(self.anon_request())
        view(self.anon_request())
        self.assertEqual(inner.call_count, 1)

    def test_methods_filter_skips_other_methods(self):
        view = throttle("t", limit=1, methods=("POST",))(ok_view)
        for _ in range(5):
            self.assertEqual(view(self.anon_request("get")).status_code, 200)
        self.assertEqual(view(self.anon_request("post")).status_code, 200)
        self.assertEqual(view(self.anon_request("post")).status_code, 429)

    def test_anonymous_visitors_are_limited_per_ip(self):
        view = throttle("t", limit=1)(ok_view)
        self.assertEqual(view(self.anon_request(ip="192.0.2.1")).status_code, 200)
        self.assertEqual(view(self.anon_request(ip="192.0.2.1")).status_code, 429)
        self.assertEqual(view(self.anon_request(ip="192.0.2.2")).status_code, 200)

    def test_signed_in_users_are_limited_per_user_not_ip(self):
        view = throttle("t", limit=1)(ok_view)
        self.assertEqual(view(self.user_request(1, ip="192.0.2.1")).status_code, 200)
        # Same user from a new address is still throttled...
        self.assertEqual(view(self.user_request(1, ip="192.0.2.9")).status_code, 429)
        # ...and another user on the same address is not.
        self.assertEqual(view(self.user_request(2, ip="192.0.2.1")).status_code, 200)

    def test_by_ip_limits_signed_in_users_per_ip(self):
        view = throttle("t", limit=1, by_ip=True)(ok_view)
        self.assertEqual(view(self.user_request(1, ip="192.0.2.1")).status_code, 200)
        self.assertEqual(view(self.user_request(2, ip="192.0.2.1")).status_code, 429)
        self.assertEqual(view(self.user_request(1, ip="192.0.2.2")).status_code, 200)

    def test_scopes_have_separate_counters(self):
        first = throttle("one", limit=1)(ok_view)
        second = throttle("two", limit=1)(ok_view)
        self.assertEqual(first(self.anon_request()).status_code, 200)
        self.assertEqual(second(self.anon_request()).status_code, 200)
        self.assertEqual(first(self.anon_request()).status_code, 429)

    def test_uses_requested_window(self):
        view = throttle("t", limit=4, window=300)(ok_view)
        with mock.patch.object(security, "allow", return_value=True) as allow_mock:
            view(self.anon_request(ip="192.0.2.1"))
        allow_mock.assert_called_once_with("t:ip:192.0.2.1", 4, 300)


# --- ExtraSecurityMiddleware -------------------------------------------------

@override_settings(ADMIN_URL="secret-door/")
class ExtraSecurityMiddlewareTests(CacheClearingTestCase):
    def setUp(self):
        super().setUp()
        self.get_response = mock.Mock(return_value=HttpResponse("page"))
        self.middleware = ExtraSecurityMiddleware(self.get_response)

    def test_adds_security_headers(self):
        response = self.middleware(self.factory.get("/"))
        self.assertEqual(
            response["Content-Security-Policy"],
            "frame-ancestors 'none'; base-uri 'self'; object-src 'none'",
        )
        self.assertEqual(
            response["Permissions-Policy"],
            "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
        )
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")

    def test_keeps_headers_set_by_the_view(self):
        page = HttpResponse("page")
        page["Content-Security-Policy"] = "default-src 'self'"
        self.get_response.return_value = page
        response = self.middleware(self.factory.get("/"))
        self.assertEqual(response["Content-Security-Policy"], "default-src 'self'")

    def test_rejects_oversized_body_with_413(self):
        request = self.factory.post("/upload", CONTENT_LENGTH=str(MAX_BODY_BYTES + 1))
        response = self.middleware(request)
        self.assertEqual(response.status_code, 413)
        self.get_response.assert_not_called()

    def test_allows_body_exactly_at_the_cap(self):
        request = self.factory.post("/upload")
        request.META["CONTENT_LENGTH"] = str(MAX_BODY_BYTES)
        self.assertEqual(self.middleware(request).status_code, 200)

    def test_malformed_content_length_is_treated_as_zero(self):
        request = self.factory.get("/")
        request.META["CONTENT_LENGTH"] = "not-a-number"
        self.assertEqual(self.middleware(request).status_code, 200)

    def test_missing_content_length_is_fine(self):
        request = self.factory.get("/")
        request.META.pop("CONTENT_LENGTH", None)
        self.assertEqual(self.middleware(request).status_code, 200)

    def test_builds_admin_login_path_from_setting(self):
        self.assertEqual(self.middleware.admin_login, "/secret-door/login")

    @override_settings(ADMIN_URL="")
    def test_no_admin_login_path_when_admin_disabled(self):
        self.assertIsNone(ExtraSecurityMiddleware(self.get_response).admin_login)

    def test_throttles_admin_login_posts_after_ten_attempts(self):
        statuses = [
            self.middleware(self.factory.post("/secret-door/login/", REMOTE_ADDR="192.0.2.1")).status_code
            for _ in range(11)
        ]
        self.assertEqual(statuses[:10], [200] * 10)
        self.assertEqual(statuses[10], 429)

    def test_admin_login_throttle_is_per_ip(self):
        for _ in range(10):
            self.middleware(self.factory.post("/secret-door/login/", REMOTE_ADDR="192.0.2.1"))
        response = self.middleware(self.factory.post("/secret-door/login/", REMOTE_ADDR="192.0.2.2"))
        self.assertEqual(response.status_code, 200)

    def test_faked_forwarded_entries_do_not_bypass_admin_login_limit(self):
        # Attacker sends a new made-up first entry each time; Render appends the real address.
        statuses = [
            self.middleware(self.factory.post(
                "/secret-door/login/",
                REMOTE_ADDR="10.0.0.1",
                HTTP_X_FORWARDED_FOR="1.2.3.%d, 203.0.113.9" % i,
            )).status_code
            for i in range(11)
        ]
        self.assertEqual(statuses[:10], [200] * 10)
        self.assertEqual(statuses[10], 429)

    def test_admin_login_gets_are_not_throttled(self):
        for _ in range(15):
            response = self.middleware(self.factory.get("/secret-door/login/", REMOTE_ADDR="192.0.2.1"))
            self.assertEqual(response.status_code, 200)

    def test_other_posts_are_not_throttled(self):
        for _ in range(15):
            response = self.middleware(self.factory.post("/events/new/", REMOTE_ADDR="192.0.2.1"))
            self.assertEqual(response.status_code, 200)


# --- allauth adapters --------------------------------------------------------

class AdapterTests(SimpleTestCase):
    def test_password_signup_is_closed(self):
        request = RequestFactory().get("/accounts/signup/")
        self.assertFalse(NoPasswordSignupAdapter(request).is_open_for_signup(request))

    def test_google_signup_is_open(self):
        request = RequestFactory().get("/accounts/google/login/callback/")
        self.assertTrue(GoogleOnlySocialAdapter(request).is_open_for_signup(request, mock.Mock()))
