"""Security helpers: rate limiting, request size cap, extra response headers, allauth adapters."""

import time

from django.conf import settings
from django.core.cache import cache
from django.http import HttpResponse, JsonResponse
from functools import wraps

MAX_BODY_BYTES = 30 * 1024 * 1024        # nothing legitimate in Certify is bigger than this
THROTTLE_MESSAGE = "Too many requests. Please wait a minute and try again."


def client_ip(request):
    """The visitor's address behind Render's proxy.

    Each proxy appends the address it received the request from, so only the
    rightmost TRUSTED_PROXY_COUNT entries of X-Forwarded-For were written by
    proxies we trust; anything to their left came from the visitor and can be
    faked. We take the entry the outermost trusted proxy added.
    """
    depth = getattr(settings, "TRUSTED_PROXY_COUNT", 1)
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if depth > 0 and forwarded:
        entries = [part.strip() for part in forwarded.split(",") if part.strip()]
        if entries:
            # Fewer entries than proxies: the leftmost is still proxy-written.
            return entries[-min(depth, len(entries))][:64]
    return request.META.get("REMOTE_ADDR", "unknown")[:64]


def allow(key, limit, window):
    """True while `key` has made no more than `limit` calls in the current `window` seconds."""
    bucket = int(time.time() // window)
    name = "rl:%s:%d" % (key, bucket)
    try:
        cache.add(name, 0, window + 5)
        return cache.incr(name) <= limit
    except Exception:  # noqa: BLE001 - a broken cache must never lock everybody out
        return True


def throttle(scope, limit, window=60, kind="json", methods=None, by_ip=False):
    """Decorator. kind: "send" (200 + stop payload the send loop understands),
    "json" (429 JSON) or "page" (429 text). `methods` limits it to e.g. ("POST",)."""

    def deco(view):
        @wraps(view)
        def wrapper(request, *args, **kwargs):
            if methods is None or request.method in methods:
                who = "ip:" + client_ip(request) if (by_ip or not request.user.is_authenticated) else "u:%s" % request.user.pk
                if not allow("%s:%s" % (scope, who), limit, window):
                    if kind == "send":
                        return JsonResponse({
                            "stop": True, "error": THROTTLE_MESSAGE, "sent": 0, "failed": 0, "remaining": 1,
                            "sent_total": 0, "failed_total": 0, "total": 0, "used_24h": 0, "daily_limit": 0,
                        })
                    if kind == "json":
                        return JsonResponse({"error": THROTTLE_MESSAGE}, status=429)
                    return HttpResponse(THROTTLE_MESSAGE, status=429, content_type="text/plain")
            return view(request, *args, **kwargs)

        return wrapper

    return deco


class ExtraSecurityMiddleware:
    """Caps request size, slows down admin-login guessing and adds browser security headers."""

    def __init__(self, get_response):
        self.get_response = get_response
        admin_url = getattr(settings, "ADMIN_URL", "")
        self.admin_login = ("/" + admin_url.strip("/") + "/login") if admin_url else None

    def __call__(self, request):
        try:
            length = int(request.META.get("CONTENT_LENGTH") or 0)
        except ValueError:
            length = 0
        if length > MAX_BODY_BYTES:
            return HttpResponse("That upload is too large.", status=413, content_type="text/plain")
        if self.admin_login and request.method == "POST" and request.path.startswith(self.admin_login):
            if not allow("admin-login:" + client_ip(request), 10, 600):
                return HttpResponse(THROTTLE_MESSAGE, status=429, content_type="text/plain")

        response = self.get_response(request)
        # Only directives that cannot break the pages: no framing, no <base> tricks, no plugins.
        response.setdefault("Content-Security-Policy", "frame-ancestors 'none'; base-uri 'self'; object-src 'none'")
        response.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=(), usb=()")
        response.setdefault("X-Content-Type-Options", "nosniff")
        return response


# --- django-allauth: Google sign-in only -------------------------------------
from allauth.account.adapter import DefaultAccountAdapter                      # noqa: E402
from allauth.socialaccount.adapter import DefaultSocialAccountAdapter          # noqa: E402


class NoPasswordSignupAdapter(DefaultAccountAdapter):
    """Nobody can create an account with an email and password. Accounts come from Google only."""

    def is_open_for_signup(self, request):
        return False


class GoogleOnlySocialAdapter(DefaultSocialAccountAdapter):
    def is_open_for_signup(self, request, sociallogin):
        return True
