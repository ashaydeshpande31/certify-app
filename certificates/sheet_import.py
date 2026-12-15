"""Import a participant list straight from a Google Sheet link.

Only docs.google.com sheet links are accepted, and the address that is fetched is
built here from the sheet's ID, so a pasted link can never point the server at
another site. The sheet must be shared as "Anyone with the link can view"."""
import re
import socket
import urllib.error
import urllib.request
from urllib.parse import urlparse

from django.core.files.uploadedfile import SimpleUploadedFile

MAX_BYTES = 5 * 1024 * 1024
TIMEOUT = 15

_SHEET_RE = re.compile(r"^https://docs\.google\.com/spreadsheets/d/([A-Za-z0-9_-]{20,100})(?:[/?#].*)?$")
_GID_RE = re.compile(r"[?&#]gid=(\d{1,12})")

PRIVATE_MESSAGE = (
    "Certify can't open that Google Sheet because it is private. Open the sheet, click Share, set "
    "General access to \"Anyone with the link\" (Viewer), then paste the link again."
)


class SheetError(ValueError):
    """A problem with the sheet link, worded so the person can fix it."""


class _GoogleOnlyRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parts = urlparse(newurl)
        host = (parts.hostname or "").lower()
        ok = parts.scheme == "https" and (host == "google.com" or host.endswith((".google.com", ".googleusercontent.com")))
        if not ok:
            raise SheetError("Google sent us somewhere unexpected, so the sheet was not read.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _normalise(url):
    url = (url or "").strip()
    if url.lower().startswith("docs.google.com/"):
        url = "https://" + url
    if url.lower().startswith("http://docs.google.com/"):
        url = "https://" + url[len("http://"):]
    return url


def export_url(link):
    """Turn a pasted sheet link into the CSV export address (or raise SheetError)."""
    link = _normalise(link)
    match = _SHEET_RE.match(link)
    if not match:
        raise SheetError(
            "That doesn't look like a Google Sheet link. Open your sheet and copy the whole link from "
            "the address bar. It starts with docs.google.com/spreadsheets."
        )
    url = "https://docs.google.com/spreadsheets/d/%s/export?format=csv" % match.group(1)
    gid = _GID_RE.search(link)
    if gid:
        url += "&gid=" + gid.group(1)
    return url


def file_from_sheet_url(link, who=None):
    """Download the sheet as CSV and return it like an uploaded file."""
    url = export_url(link)
    if who:
        from .security import allow

        if not allow("sheet:%s" % who, 10, 60):
            raise SheetError("Too many sheet imports in a minute. Wait a moment and try again.")
    request = urllib.request.Request(url, headers={"User-Agent": "Certify/1.0 (+sheet import)", "Accept": "text/csv"})
    opener = urllib.request.build_opener(_GoogleOnlyRedirects)
    try:
        with opener.open(request, timeout=TIMEOUT) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            data = resp.read(MAX_BYTES + 1)
    except SheetError:
        raise
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise SheetError(PRIVATE_MESSAGE)
        if exc.code == 404:
            raise SheetError("Google couldn't find that sheet. Check the link, and that the sheet wasn't deleted.")
        raise SheetError("Google didn't give us the sheet (error %s). Try again in a minute." % exc.code)
    except (urllib.error.URLError, socket.timeout, TimeoutError, OSError):
        raise SheetError("Couldn't reach Google just now. Wait a moment and try again, or upload the file instead.")

    if len(data) > MAX_BYTES:
        raise SheetError("That sheet is over 5 MB. Remove extra columns or rows, or split it, and try again.")
    head = data[:300].lower().lstrip()
    if "text/html" in ctype or head.startswith((b"<!doctype", b"<html")):
        raise SheetError(PRIVATE_MESSAGE)             # Google answered with a sign-in page
    if not data.strip():
        raise SheetError("That sheet is empty.")
    return SimpleUploadedFile("google-sheet.csv", data, content_type="text/csv")
