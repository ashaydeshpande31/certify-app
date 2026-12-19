from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import validate_email
import logging
import os
import re
from io import BytesIO

from django.db.models import Count, Max, Q
from django.http import Http404, HttpResponse, JsonResponse
from .sheet_import import SheetError, file_from_sheet_url
from PIL import Image
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.template.loader import render_to_string
from django.views.defaults import server_error as _default_server_error
from django.views.decorators.http import require_POST
from django.utils import timezone

from .forms import EventCreateForm
from .models import TIER_CHOICES, TIER_LABELS, DeletedEntry, Event, EventDesign, Student, UpdateCampaign
from .fonts import FONT_FILES, font_catalog
from .security import throttle
from .guest import BLOCK_MESSAGE, GUEST_MAX_ITEMS, guest_block_json, is_guest
from .email_tools import suggest_email, tidy_name
from .utils import parse_pasted_people
from .utils import (
    get_template_bytes,
    name_needs_shrink,
    parse_excel,
    render_certificate_pdf_bytes,
    send_certificate_batch,
    send_certificate_email,
    store_template_copy,
)
from .name_guess import guess_name_from_email
from .update_utils import chunk_recommended, ensure_check_copy_student, get_check_email, ALLOWED_ATTACHMENT_EXTENSIONS, BATCH_SIZE, DAILY_LIMIT, IMAGE_EXTENSIONS, guess_content_type, rows_from_photo_emails, sent_last_24h


logger = logging.getLogger(__name__)

_DB_DOWN_NAMES = {"OperationalError", "InterfaceError"}


def _is_database_down(exc):
    """True when `exc` (or what caused it) is a database connection failure,
    e.g. the database expired, was deleted, or DATABASE_URL points nowhere."""
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if any(c.__name__ in _DB_DOWN_NAMES for c in type(exc).__mro__):
            return True
        exc = exc.__cause__ or exc.__context__
    return False


def server_error(request):
    """Custom 500 page. If the database can't be reached, show a friendly
    "paused" page (no database needed to draw it) instead of a raw error."""
    import sys

    exc = sys.exc_info()[1]
    if _is_database_down(exc):
        logger.error("DATABASE UNAVAILABLE - check DATABASE_URL / whether the database expired: %r", exc)
        # Rendered without a request on purpose: context processors would
        # touch the database again and fail the same way.
        html = render_to_string("certificates/maintenance.html")
        response = HttpResponse(html, status=503)
        response["Retry-After"] = "600"
        response["Cache-Control"] = "no-store"
        return response
    return _default_server_error(request)


def privacy_policy(request):
    return render(request, "certificates/privacy.html", {"last_updated": timezone.now().strftime("%B %Y")})


def help_page(request):
    return render(request, "certificates/help.html")


def robots_txt(request):
    site = getattr(settings, "SITE_URL", "").rstrip("/")
    body = "User-agent: *\nAllow: /$\nAllow: /privacy/\nAllow: /terms/\nAllow: /help/\nAllow: /sitemap.xml\nDisallow: /\n"
    if site.startswith("https://"):
        body += "\nSitemap: %s/sitemap.xml\n" % site
    return HttpResponse(body, content_type="text/plain")


def pwa_manifest(request):
    """Lets phones install Certify like an app (Add to Home screen)."""
    from django.templatetags.static import static
    data = {
        "name": "Certify",
        "short_name": "Certify",
        "description": "Send certificates and event updates from your own Gmail.",
        "start_url": "/?source=pwa",
        "scope": "/",
        "display": "standalone",
        "orientation": "portrait",
        "background_color": "#0a1020",
        "theme_color": "#0a1020",
        "icons": [
            {"src": static("certificates/icons/icon-192.png"), "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": static("certificates/icons/icon-512.png"), "sizes": "512x512", "type": "image/png", "purpose": "any"},
            {"src": static("certificates/icons/icon-maskable-512.png"), "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
        ],
    }
    resp = JsonResponse(data, content_type="application/manifest+json")
    resp["Cache-Control"] = "public, max-age=3600"
    return resp


SERVICE_WORKER_JS = """// Certify service worker: makes the app installable. It never stores pages or
// sign-in data; it only shows a small message when the phone is offline.
self.addEventListener('install', function () { self.skipWaiting(); });
self.addEventListener('activate', function (e) { e.waitUntil(self.clients.claim()); });
self.addEventListener('fetch', function (e) {
  if (e.request.mode !== 'navigate') return;
  e.respondWith(fetch(e.request).catch(function () {
    return new Response('<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1"><title>Certify</title>' +
      '<body style="font-family:system-ui;background:#0a1020;color:#e8ecf8;display:grid;place-items:center;min-height:100vh;margin:0;text-align:center">' +
      '<div><h2>You are offline</h2><p>Connect to the internet and open Certify again.</p></div>',
      { headers: { 'Content-Type': 'text/html; charset=utf-8' } });
  }));
});
"""


def service_worker(request):
    resp = HttpResponse(SERVICE_WORKER_JS, content_type="application/javascript")
    resp["Service-Worker-Allowed"] = "/"
    resp["Cache-Control"] = "no-cache"
    return resp


def sitemap_xml(request):
    site = getattr(settings, "SITE_URL", "").rstrip("/")
    urls = "".join("<url><loc>%s%s</loc></url>" % (site, path) for path in ("/", "/help/", "/privacy/", "/terms/"))
    xml = '<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">%s</urlset>' % urls
    return HttpResponse(xml, content_type="application/xml")


def terms_of_service(request):
    return render(request, "certificates/terms.html", {"last_updated": timezone.now().strftime("%B %Y")})


def home(request):
    if request.user.is_authenticated:
        # counts come from the same query (no extra query per card)
        events = (
            Event.objects.filter(owner=request.user)
            .defer("template_data", "extra_data")      # big image blobs are not needed to list events
            .annotate(n_students=Count("students", distinct=True), n_sent=Count("students", filter=Q(students__status="sent"), distinct=True))
            .order_by("-created_at")
        )
        update_campaigns = (
            UpdateCampaign.objects.filter(owner=request.user)
            .annotate(
                n_total=Count("recipients", distinct=True),
                n_sent=Count("recipients", filter=Q(recipients__status="sent"), distinct=True),
                n_pending=Count("recipients", filter=Q(recipients__status__in=["pending", "sending"]), distinct=True),
            )
            .order_by("-created_at")
        )
    else:
        events = Event.objects.none()
        update_campaigns = UpdateCampaign.objects.none()
    return render(
        request,
        "certificates/home.html",
        {
            "events": events,
            "update_campaigns": update_campaigns,
            "check_email": get_check_email(request.user) if request.user.is_authenticated else "",
        },
    )


@login_required
def settings_page(request):
    """Small settings page (gear icon in the top bar): the 50-at-a-time advice and the check copy."""
    from .models import SenderSetting

    row = SenderSetting.objects.filter(owner=request.user).first()
    if request.method == "POST":
        email = (request.POST.get("check_email") or "").strip()
        if email:
            try:
                validate_email(email)
            except DjangoValidationError:
                messages.error(request, "That email address doesn't look right. Check it and save again.")
                return redirect("settings")
        SenderSetting.objects.update_or_create(
            owner=request.user,
            defaults={
                "check_email": email,
                "check_disabled": not email,
                "recommend_chunks": request.POST.get("recommend_chunks") == "on",
            },
        )
        messages.success(request, "Settings saved.")
        return redirect("settings")
    return render(
        request,
        "certificates/settings.html",
        {"check_email": get_check_email(request.user), "recommend_chunks": True if row is None else row.recommend_chunks},
    )


@login_required
@require_POST
def save_check_email(request):
    """Save the address that gets a copy of every send (blank = switch it off)."""
    from .models import SenderSetting

    email = (request.POST.get("check_email") or "").strip()
    if email:
        try:
            validate_email(email)
        except DjangoValidationError:
            messages.error(request, "That email address doesn't look right. Check it and save again.")
            return redirect("home")
    SenderSetting.objects.update_or_create(owner=request.user, defaults={"check_email": email, "check_disabled": not email})   # keeps the other settings as they are
    messages.success(
        request,
        f"Saved. {email} will get a copy of each send." if email else "Saved. No check copy will be added to your sends.",
    )
    return redirect("home")


def _check_first(students, check_email):
    """The list as shown on the page: your own check copy first, everyone else by name."""
    rows = list(students)
    if check_email:
        rows.sort(key=lambda s: (0 if s.email.lower() == check_email.lower() else 1))   # stable: the rest keep name order
    return rows


CHUNK_THRESHOLD = 100   # above this many waiting people, recommend sending in rounds
CHUNK_SIZE = 50          # how many per round


MAX_DESIGN_BYTES = 8 * 1024 * 1024


def _read_design_upload(upload):
    """Check an uploaded certificate design. Returns (bytes, mime) or raises ValueError with a friendly message."""
    if upload.size > MAX_DESIGN_BYTES:
        raise ValueError("That design image is too big. Please keep it under 8 MB.")
    try:
        probe = Image.open(upload)
        if probe.size[0] * probe.size[1] > 30_000_000:
            raise ValueError("That design image has too many pixels. Please use one under about 5000 x 6000.")
        fmt = probe.format
        probe.verify()
    except ValueError:
        raise
    except Exception:  # noqa: BLE001
        raise ValueError("That file isn't a valid image. Please upload a PNG or JPG.")
    upload.seek(0)
    return upload.read(), Image.MIME.get(fmt, "image/png")


def _layout_from(get):
    """Name layout values from a form (get = a function key -> value), cleaned so bad input can't break a certificate."""
    def num(key, default, low, high, cast=float):
        try:
            return min(max(cast(get(key)), low), high)
        except (TypeError, ValueError):
            return default
    picked = get("font_choice") or "serif"
    color = get("font_color") or "#0D0D0D"
    align = get("text_align") or "center"
    return {
        "name_x_percent": num("name_x_percent", 50.0, 0.0, 100.0),
        "name_y_percent": num("name_y_percent", 50.0, 0.0, 100.0),
        "font_size": int(num("font_size", 48, 8, 600, int)),
        "font_choice": picked if picked in FONT_FILES or picked in ("serif", "sans", "script") else "serif",
        "font_color": color if re.fullmatch(r"#[0-9a-fA-F]{6}", color) else "#0D0D0D",
        "text_align": align if align in ("left", "center", "right") else "center",
    }


@login_required
@throttle("create", 30, 3600, kind="page", methods=("POST",))
def create_event(request):
    if request.method == "POST" and is_guest(request.user) and Event.objects.filter(owner=request.user).count() >= GUEST_MAX_ITEMS:
        messages.error(request, "The demo allows %d events. Sign in to create more." % GUEST_MAX_ITEMS)
        return redirect("home")
    if request.method == "POST":
        is_quick_send = request.POST.get("participant-mode") == "quick-send"
        files = request.FILES
        sheet_link = request.POST.get("sheet_url", "").strip()
        if sheet_link and not is_quick_send and not request.FILES.get("excel_file"):
            try:
                files = request.FILES.copy()
                files["excel_file"] = file_from_sheet_url(sheet_link, who="u:%s" % request.user.pk)
            except SheetError as exc:
                messages.error(request, str(exc) + " Your design image wasn't kept, so choose it again.")
                return redirect("create_event")
        form = EventCreateForm(request.POST, files, is_quick_send=is_quick_send)
        if form.is_valid():
            # Read the participant list FIRST (before saving anything), so a photo or an empty file
            # is rejected straight away instead of after the design image has been stored.
            rows = []
            if not is_quick_send:
                try:
                    up = form.cleaned_data["excel_file"]
                    if up and up.size > 5 * 1024 * 1024:
                        messages.error(request, "That list file is over 5 MB. Please upload a smaller file.")
                        return redirect("create_event")
                    if (up.name or "").lower().endswith(IMAGE_EXTENSIONS):
                        rows = rows_from_photo_emails(request.POST.get("photo_emails", ""))   # read from the photo in the browser
                    else:
                        rows = parse_excel(up)
                except ValueError as exc:
                    messages.error(request, str(exc))
                    return redirect("create_event")
                except Exception:  # noqa: BLE001 - unreadable file
                    rows = []
                if not rows:
                    messages.error(request, "No email found in that file. Please upload an Excel, CSV or PDF list with Name and Email columns.")
                    return redirect("create_event")
            place_designs = {}
            if request.POST.get("design_mode") == "tiers":
                try:
                    for t in (1, 2, 3):
                        up_design = request.FILES.get("design_%d" % t)
                        if up_design:
                            place_designs[t] = _read_design_upload(up_design)
                except ValueError as exc:
                    messages.error(request, "%s Choose your designs again." % exc)
                    return redirect("create_event")
                if request.POST.get("reuse_first") and 1 in place_designs:
                    for t in (2, 3):
                        place_designs.setdefault(t, place_designs[1])
                if not place_designs:
                    messages.error(request, "Add at least the 1st place design, or choose \"Same certificate for everyone\". Choose your files again.")
                    return redirect("create_event")
            event = form.save(commit=False)
            event.owner = request.user
            event.is_quick_send = is_quick_send
            event.multi_design = bool(place_designs)
            event.save()
            for t, (blob, mime) in place_designs.items():
                EventDesign.objects.create(event=event, tier=t, template_data=blob, template_type=mime)
            try:
                store_template_copy(event)
            except Exception:  # noqa: BLE001 - the design is re-read from disk on first use
                logger.exception("Could not copy the design image into the database")
            
            # Only parse and import students if NOT in quick-send mode
            if not is_quick_send:
                good, bad, dupes, seen, used_tiers = [], [], [], set(), set()
                for r in rows:
                    name = tidy_name(r["name"])
                    email = r["email"].strip()
                    shown = f"{name} {email}".strip()
                    try:
                        validate_email(email)
                    except DjangoValidationError:
                        bad.append(shown)
                        continue
                    key = (name.lower(), email.lower())
                    if not name or key in seen:
                        (dupes if name else bad).append(shown)
                        continue
                    seen.add(key)
                    tier = (r.get("tier") or 0) if place_designs else 0
                    if tier in used_tiers:
                        tier = 0                      # each place has one holder: the first one in the list keeps it
                    elif tier:
                        used_tiers.add(tier)
                    good.append(Student(event=event, name=name, email=email, tier=tier))
                if not good:
                    event.delete()
                    messages.error(request, "No valid student rows found in that Excel sheet.")
                    return redirect("create_event")
                Student.objects.bulk_create(good)
                ensure_check_copy_student(event, request.user)    # your own address joins the list (delete it there if you don't want it)
                request.session[f"import_report_event_{event.id}"] = {
                    "loaded": len(good),
                    "bad": bad[:50], "bad_n": len(bad),
                    "dupes": dupes[:50], "dupe_n": len(dupes),
                }
                messages.success(request, f"Imported {len(good)} students. Now position the name on your certificate" + (" designs." if place_designs else "."))
            else:
                pasted, bad_n = [], 0
                for person in parse_pasted_people(request.POST.get("pasted_people", ""))[:2000]:
                    try:
                        validate_email(person["email"])
                    except DjangoValidationError:
                        bad_n += 1
                        continue
                    if person["name"]:
                        pasted.append(Student(event=event, name=person["name"][:200], email=person["email"]))
                    else:
                        bad_n += 1
                if pasted:
                    Student.objects.bulk_create(pasted)
                ensure_check_copy_student(event, request.user)
                messages.success(request, (f"Event created with {len(pasted)} people. " if pasted else "Event created! ") + "Now position the name on your certificate.")
            
            return redirect("position_certificate", event_id=event.id)
    else:
        form = EventCreateForm()
    return render(request, "certificates/create_event.html", {"form": form})


def _save_place_designs(request, event):
    """Save the 1st/2nd/3rd place layouts (and any new or replaced design images) from the layout page."""
    import json

    try:
        layouts = json.loads(request.POST.get("designs_json") or "{}")
        if not isinstance(layouts, dict):
            layouts = {}
    except ValueError:
        layouts = {}
    existing = {d.tier: d for d in event.designs.all()}
    for t in (1, 2, 3):
        upload = request.FILES.get("design_file_%d" % t)
        design = existing.get(t)
        if upload:
            blob, mime = _read_design_upload(upload)
            if design is None:
                design = EventDesign(event=event, tier=t)
                existing[t] = design
            design.template_data, design.template_type = blob, mime
        if design is None:
            continue
        values = layouts.get(str(t))
        if isinstance(values, dict):
            for field, value in _layout_from(lambda k: values.get(k)).items():
                setattr(design, field, value)
        design.save()
    if existing and not event.multi_design:
        event.multi_design = True
        event.save(update_fields=["multi_design"])


@login_required
@throttle("position", 120, 3600, kind="page", methods=("POST",))
def position_certificate(request, event_id):
    event = get_object_or_404(Event, id=event_id, owner=request.user)

    if request.method == "POST":
        new_design = request.FILES.get("template_image")
        if new_design:
            if new_design.size > 8 * 1024 * 1024:
                messages.error(request, "That design image is too big. Please keep it under 8 MB.")
                return redirect("position_certificate", event_id=event.id)
            try:
                _probe = Image.open(new_design)
                if _probe.size[0] * _probe.size[1] > 30_000_000:
                    messages.error(request, "That design image has too many pixels. Please use one under about 5000 x 6000.")
                    return redirect("position_certificate", event_id=event.id)
                _probe.verify()
            except Exception:  # noqa: BLE001
                messages.error(request, "That file isn't a valid image. Please upload a PNG or JPG.")
                return redirect("position_certificate", event_id=event.id)
            new_design.seek(0)
            event.template_image = new_design
            event.save()
            store_template_copy(event)
        for field, value in _layout_from(request.POST.get).items():
            setattr(event, field, value)
        event.is_configured = True
        event.save()
        try:
            _save_place_designs(request, event)
        except ValueError as exc:
            messages.error(request, str(exc))
            return redirect("position_certificate", event_id=event.id)
        messages.success(request, "Certificate layout saved.")
        return redirect("student_list", event_id=event.id)

    names = list(event.students.values_list("name", flat=True))
    longest = sorted(names, key=len, reverse=True)[:3]
    try:
        get_template_bytes(event)
        template_missing = False
    except ValueError:
        template_missing = True
    tabs = []
    if event.multi_design:
        def _tab(tier, label, d, url):
            return {"tier": tier, "label": label, "url": url, "name_x_percent": d.name_x_percent, "name_y_percent": d.name_y_percent,
                    "font_size": d.font_size, "font_choice": d.font_choice, "font_color": d.font_color, "text_align": d.text_align}
        base_url = reverse("event_template_image", args=[event.id])
        tabs.append(_tab(0, "Participants", event, base_url))
        for d in event.designs.all():
            tabs.append(_tab(d.tier, TIER_LABELS.get(d.tier, "Place"), d, base_url + "?tier=%d" % d.tier))
    return render(
        request,
        "certificates/position_certificate.html",
        {"event": event, "longest_names": longest, "template_missing": template_missing, "fonts": font_catalog(),
         "design_tabs": tabs, "tier_slots": [(t, TIER_LABELS[t]) for t in (1, 2, 3)]},
    )


@login_required
def student_list(request, event_id):
    event = get_object_or_404(Event.objects.defer("extra_data"), id=event_id, owner=request.user)
    students = list(event.students.all())            # one query; everything below works on this list
    pending_to_send = sum(1 for s in students if s.status != "sent")
    sent_n = sum(1 for s in students if s.status == "sent")
    # big lists: recommend sending CHUNK_SIZE at a time, with a break between rounds, to stay out of spam
    chunk_mode = pending_to_send > CHUNK_THRESHOLD and chunk_recommended(request.user)
    last_sent = max((s.updated_at for s in students if s.status == "sent"), default=None)
    last_sent_min = int((timezone.now() - last_sent).total_seconds() // 60) if last_sent else None
    report = request.session.pop(f"import_report_event_{event.id}", None)
    typos = []
    waiting = [s for s in students if s.status != "sent"]
    for st in waiting:
        fix = suggest_email(st.email)
        if fix:
            typos.append({"id": st.id, "name": st.name, "email": st.email, "fix": fix})
    shrunk = []
    template_missing = False
    try:
        width = Image.open(BytesIO(get_template_bytes(event))).size[0]
        if event.is_configured:
            shrunk = name_needs_shrink(event, width, [st.name for st in waiting])
    except ValueError:
        template_missing = True
    except Exception:  # noqa: BLE001 - unreadable image
        shrunk = []
    shrunk = sorted(shrunk, key=lambda x: x[1])
    return render(
        request,
        "certificates/student_list.html",
        {
            "event": event,
            "students": _check_first(students, get_check_email(request.user)),
            "deleted_entries": list(event.deleted_entries.all()[:200]),
            "pending_to_send": pending_to_send,
            "chunk_mode": chunk_mode,
            "chunk_size": CHUNK_SIZE,
            "chunk_rounds": -(-pending_to_send // CHUNK_SIZE),
            "cron_ready": bool(os.environ.get("CRON_SECRET")),
            "last_sent_min": last_sent_min,
            "extra_count": sum(1 for s in students if s.send_extra) if event.extra_name else 0,
            "show_tiers": event.multi_design,
            "tier_choices": TIER_CHOICES,
            "tier_counts": [{"label": TIER_LABELS[t], "n": sum(1 for s in students if s.tier == t)} for t in (1, 2, 3, 0)] if event.multi_design else [],
            "total_n": len(students),
            "sent_n": sent_n,
            "report": report,
            "typos": typos,
            "template_missing": template_missing,
            "shrunk_n": len(shrunk),
            "shrunk": [{"name": n, "pct": round(sc * 100)} for n, sc in shrunk[:10]],
        },
    )


@login_required
@require_POST
def event_toggle_auto(request, event_id):
    """Turn "send the rest automatically, N a day" on or off for the certificates of one event."""
    event = get_object_or_404(Event, id=event_id, owner=request.user)
    if is_guest(request.user):
        messages.error(request, BLOCK_MESSAGE)
        return redirect("student_list", event_id=event.id)
    waiting = event.students.filter(status__in=["pending", "generated", "sending"]).count()
    turn_on = request.POST.get("auto") == "on" and waiting > 0
    try:
        cap = max(0, min(int(request.POST.get("daily_cap") or 0), 500))
    except ValueError:
        cap = 0
    event.auto_continue = turn_on
    event.daily_cap = cap
    event.auto_status = "Waiting for the next scheduled check." if turn_on else ""
    event.save(update_fields=["auto_continue", "daily_cap", "auto_status"])
    if turn_on:
        messages.success(request, ("Done. The rest go out automatically, at most %d people a day." % cap) if cap else "Done. The rest go out automatically.")
        if not os.environ.get("CRON_SECRET"):
            messages.error(request, "The scheduled link isn't set up yet, so nothing will send on its own. See \"How it works\" under the switch.")
    else:
        messages.success(request, "Automatic sending is off.")
    return redirect("student_list", event_id=event.id)


@login_required
@require_POST
def update_message(request, event_id):
    event = get_object_or_404(Event, id=event_id, owner=request.user)
    event.message = request.POST.get("message", "").strip()
    event.save(update_fields=["message"])
    messages.success(request, "Message updated. It will be included in future emails for this event.")
    return redirect("student_list", event_id=event.id)


@login_required
@require_POST
def add_quick_send_student(request, event_id):
    """Add a single student in quick-send mode"""
    event = get_object_or_404(Event, id=event_id, owner=request.user)
    
    if not event.is_quick_send:
        messages.error(request, "This event is not in quick-send mode.")
        return redirect("student_list", event_id=event.id)

    name = tidy_name(request.POST.get("name", ""))
    email = request.POST.get("email", "").strip()
    if not name:
        name = guess_name_from_email(email)

    if not name:
        messages.error(request, "Name can't be empty.")
        return redirect("student_list", event_id=event.id)

    try:
        validate_email(email)
    except DjangoValidationError:
        messages.error(request, f'"{email}" doesn\'t look like a valid email address.')
        return redirect("student_list", event_id=event.id)

    # Create the student
    try:
        tier = int(request.POST.get("tier") or 0)
    except ValueError:
        tier = 0
    tier = tier if (event.multi_design and tier in (1, 2, 3)) else 0
    ok, error, _demoted = _take_place(event, None, tier)
    if not ok:
        messages.error(request, error)
        return redirect("student_list", event_id=event.id)
    Student.objects.create(event=event, name=name, email=email, tier=tier)
    messages.success(request, f"Added {name}. Click 'Send' to generate and send their certificate.")
    return redirect("student_list", event_id=event.id)


@login_required
@require_POST
def delete_student(request, event_id, student_id):
    event = get_object_or_404(Event, id=event_id, owner=request.user)
    student = get_object_or_404(Student, id=student_id, event=event)
    label = student.email
    DeletedEntry.objects.create(
        event=event, name=student.name, email=student.email, status=student.status,
        error_message=student.error_message, send_extra=student.send_extra,
    )
    student.delete()
    messages.success(request, f"Removed {label}. You can bring them back from the Deleted box below the list.")
    return redirect("student_list", event_id=event.id)


@login_required
@require_POST
def restore_student(request, event_id, entry_id):
    event = get_object_or_404(Event, id=event_id, owner=request.user)
    entry = get_object_or_404(DeletedEntry, id=entry_id, event=event)
    if event.students.filter(email__iexact=entry.email).exists():
        entry.delete()
        messages.info(request, f"{entry.email} is already on the list.")
        return redirect("student_list", event_id=event.id)
    Student.objects.create(
        event=event, name=entry.name, email=entry.email,
        status=("pending" if entry.status in ("sending", "generated") else entry.status),
        error_message=entry.error_message, send_extra=entry.send_extra,
    )
    entry.delete()
    messages.success(request, f"Added {entry.email} back to the list.")
    return redirect("student_list", event_id=event.id)


@login_required
@require_POST
def update_student(request, event_id, student_id):
    event = get_object_or_404(Event, id=event_id, owner=request.user)
    student = get_object_or_404(Student, id=student_id, event=event)

    name = tidy_name(request.POST.get("name", ""))
    email = request.POST.get("email", "").strip()

    if not name:
        messages.error(request, "Name can't be empty.")
        return redirect("student_list", event_id=event.id)

    try:
        validate_email(email)
    except DjangoValidationError:
        messages.error(request, f'"{email}" doesn\'t look like a valid email address — nothing was changed.')
        return redirect("student_list", event_id=event.id)

    changed = student.name != name or student.email != email
    student.name = name
    student.email = email

    if changed and student.status in ("sent", "generated", "failed"):
        # Any existing certificate was rendered with the old name, and if this
        # was already "sent", that email went to the old address — clear it
        # out and mark pending so the corrected version gets regenerated and
        # (re)sent deliberately, instead of silently looking done.
        if student.certificate_file:
            student.certificate_file.delete(save=False)
        student.status = "pending"
        student.error_message = ""

    student.save()
    messages.success(request, f"Updated {student.name}'s details.")
    return redirect("student_list", event_id=event.id)


@login_required
@require_POST
@throttle("send", 120, 60, kind="send")
def send_batch(request, event_id):
    """Send the next few certificates and report progress. The page calls this
    again and again until nothing is left, so no single request runs long."""
    if is_guest(request.user):
        return JsonResponse(guest_block_json())
    event = get_object_or_404(Event, id=event_id, owner=request.user)
    try:
        limit = max(0, min(int(request.POST.get("limit") or 0), 500))   # "send only this many" (the 50-at-a-time button)
    except ValueError:
        limit = 0
    result = send_certificate_batch(
        event, request.user, batch_size=(min(limit, BATCH_SIZE) if limit else None), start=request.POST.get("start") == "1"
    )
    students = event.students
    result["total"] = students.count()
    result["sent_total"] = students.filter(status="sent").count()
    result["failed_total"] = students.filter(status="failed").count()
    result["used_24h"] = sent_last_24h(request.user)
    result["daily_limit"] = DAILY_LIMIT
    return JsonResponse(result)


@login_required
@require_POST
def send_one(request, event_id, student_id):
    if is_guest(request.user):
        messages.error(request, BLOCK_MESSAGE)
        return redirect("student_list", event_id=event_id)
    event = get_object_or_404(Event, id=event_id, owner=request.user)
    student = get_object_or_404(Student, id=student_id, event=event)
    ok, err = send_certificate_email(event, student, sender=request.user)
    if ok:
        messages.success(request, f"Certificate sent to {student.name}.")
    else:
        messages.error(request, f"Failed to send to {student.name}: {err}")
    return redirect("student_list", event_id=event.id)


@login_required
@require_POST
def delete_event(request, event_id):
    event = get_object_or_404(Event, id=event_id, owner=request.user)
    name = event.name
    event.delete()
    messages.success(request, f'"{name}" was deleted.')
    return redirect("home")


def verify_certificate(request, cert_id):
    student = get_object_or_404(Student, cert_id=cert_id)
    return render(request, "certificates/verify.html", {"student": student, "event": student.event})


@login_required
@require_POST
def fix_student_email(request, event_id):
    """Apply the suggested spelling to one student, or to everyone flagged."""
    event = get_object_or_404(Event, id=event_id, owner=request.user)
    only = request.POST.get("student_id")
    qs = event.students.exclude(status="sent")
    if only:
        qs = qs.filter(id=only)
    fixed = 0
    for st in qs:
        fix = suggest_email(st.email)
        if not fix:
            continue
        st.email = fix
        if st.status == "failed":
            st.status = "pending"
            st.error_message = ""
        st.save()
        fixed += 1
    if fixed:
        messages.success(request, f"Fixed {fixed} email address(es).")
    else:
        messages.info(request, "Nothing to fix.")
    return redirect("student_list", event_id=event.id)


MAX_EXTRA_BYTES = 3 * 1024 * 1024  # keeps every email small and fast


@login_required
@require_POST
@throttle("extra", 60, 3600, kind="page")
def event_extra_upload(request, event_id):
    """Attach one extra file (poster, guide...) that goes with the certificate
    to the people you choose."""
    event = get_object_or_404(Event, id=event_id, owner=request.user)
    f = request.FILES.get("extra_file")
    if not f:
        messages.error(request, "Choose a file first.")
        return redirect("student_list", event_id=event.id)
    name = re.sub(r"[^\w .()\-]", "_", f.name.replace("\\", "/").split("/")[-1]).strip()[:120] or "attachment"
    if not name.lower().endswith(ALLOWED_ATTACHMENT_EXTENSIONS):
        messages.error(request, "That file type is not allowed. Use an image, PDF, Word, PowerPoint, Excel or text file.")
        return redirect("student_list", event_id=event.id)
    if f.size > MAX_EXTRA_BYTES:
        messages.error(request, "That file is over 3 MB. Make it smaller so the emails stay fast.")
        return redirect("student_list", event_id=event.id)
    event.extra_data = f.read()
    event.extra_name = name
    event.extra_type = guess_content_type(name)
    event.save(update_fields=["extra_data", "extra_name", "extra_type"])
    event.students.update(send_extra=False)
    messages.success(request, f"Added {name}. Now tick the people who should get it, or press 'Everyone'.")
    return redirect("student_list", event_id=event.id)


@login_required
@require_POST
def event_extra_remove(request, event_id):
    event = get_object_or_404(Event, id=event_id, owner=request.user)
    event.extra_data = None
    event.extra_name = ""
    event.extra_type = ""
    event.save(update_fields=["extra_data", "extra_name", "extra_type"])
    event.students.update(send_extra=False)
    messages.success(request, "Extra file removed.")
    return redirect("student_list", event_id=event.id)


@login_required
@require_POST
def event_extra_assign(request, event_id):
    """Everyone / nobody, for people who have not been sent yet."""
    event = get_object_or_404(Event, id=event_id, owner=request.user)
    if event.extra_name:
        event.students.exclude(status="sent").update(send_extra=(request.POST.get("mode") == "all"))
    return redirect("student_list", event_id=event.id)


@login_required
@require_POST
def student_toggle_extra(request, event_id, student_id):
    event = get_object_or_404(Event, id=event_id, owner=request.user)
    student = get_object_or_404(Student, id=student_id, event=event)
    student.send_extra = request.POST.get("value") == "1"
    student.save(update_fields=["send_extra"])
    return JsonResponse({"ok": True, "send_extra": student.send_extra})


@login_required
@throttle("add-list", 40, 3600, kind="page", methods=("POST",))
@require_POST
def student_add_from_list(request, event_id):
    """Late sign-ups: read a file or Google Sheet link again and add ONLY the people who are not on this event yet.
    Anyone already on the list (sent or not) or removed earlier is skipped, so nobody gets a second certificate."""
    event = get_object_or_404(Event.objects.defer("extra_data"), id=event_id, owner=request.user)
    up = request.FILES.get("list_file")
    link = request.POST.get("sheet_url", "").strip()
    if not up and link:
        try:
            up = file_from_sheet_url(link, who="u:%s" % request.user.pk)
        except SheetError as exc:
            messages.error(request, str(exc))
            return redirect("student_list", event_id=event.id)
    if not up:
        messages.error(request, "Choose a file or paste a Google Sheet link first.")
        return redirect("student_list", event_id=event.id)
    if up.size > 5 * 1024 * 1024:
        messages.error(request, "That list file is over 5 MB. Please upload a smaller file.")
        return redirect("student_list", event_id=event.id)
    if (up.name or "").lower().endswith(IMAGE_EXTENSIONS):
        # a photo or screenshot: the browser already read the emails out of it; names are guessed from the addresses
        rows = rows_from_photo_emails(request.POST.get("photo_emails", ""))
        if not rows:
            messages.error(request, "No email found in that picture. Choose a clearer photo or screenshot, or upload an Excel, CSV or PDF list.")
            return redirect("student_list", event_id=event.id)
    else:
        try:
            rows = parse_excel(up)
        except ValueError as exc:
            messages.error(request, str(exc))
            return redirect("student_list", event_id=event.id)
        except Exception:  # noqa: BLE001 - unreadable file
            rows = []
        if not rows:
            messages.error(request, "No email found in that file. Upload an Excel, CSV or PDF list with Name and Email columns. A scanned PDF can't be read: upload it as a PNG or JPG picture instead.")
            return redirect("student_list", event_id=event.id)

    have = {e.lower() for e in event.students.values_list("email", flat=True)}
    removed = {e.lower() for e in event.deleted_entries.values_list("email", flat=True)}
    used_tiers = set(event.students.filter(tier__gt=0).values_list("tier", flat=True))
    good, bad, already = [], [], []
    for r in rows:
        name = tidy_name(r["name"])
        email = r["email"].strip()
        shown = f"{name} {email}".strip()
        try:
            validate_email(email)
        except DjangoValidationError:
            bad.append(shown)
            continue
        if not name:
            bad.append(shown)
            continue
        key = email.lower()
        if key in have:
            already.append(shown)
            continue
        if key in removed:
            already.append(shown + " (you removed this person earlier)")
            continue
        have.add(key)
        tier = (r.get("tier") or 0) if event.multi_design else 0
        if tier in used_tiers:
            tier = 0
        elif tier:
            used_tiers.add(tier)
        good.append(Student(event=event, name=name, email=email, tier=tier))
    if good:
        Student.objects.bulk_create(good)
    request.session[f"import_report_event_{event.id}"] = {
        "loaded": len(good), "is_add": True,
        "bad": bad[:50], "bad_n": len(bad),
        "dupes": already[:50], "dupe_n": len(already),
    }
    if good:
        messages.success(request, f"Added {len(good)} new {'person' if len(good) == 1 else 'people'}. {len(already)} already on the list {'was' if len(already) == 1 else 'were'} skipped, so nobody gets a second certificate. Press Send to mail only the new people.")
    else:
        messages.info(request, "Nobody new in that file. Everyone in it is already on this list.")
    return redirect("student_list", event_id=event.id)


@login_required
def guess_name(request):
    """Live name suggestion for the add-person forms: ashay.deshpande@... -> Ashay Deshpande."""
    return JsonResponse({"name": guess_name_from_email(request.GET.get("email", "")[:254])})


def _take_place(event, student, tier):
    """Give `student` a place (1-3). Each place has one holder, so the previous holder goes back to Participant.
    Returns (ok, error_text, demoted_list). Someone whose certificate was already sent is never moved."""
    demoted = []
    if tier in (1, 2, 3):
        holders = list(event.students.filter(tier=tier).exclude(pk=getattr(student, "pk", None)))
        for h in holders:
            if h.status == "sent":
                return False, f"{h.name} already received the {TIER_LABELS[tier]} certificate, so that place is taken.", []
        for h in holders:
            h.tier = 0
            h.save(update_fields=["tier"])
            demoted.append({"id": h.id, "name": h.name})
    return True, "", demoted


@login_required
@require_POST
def add_pasted_students(request, event_id):
    """Paste many people at once (one per line); anyone already on the event is skipped."""
    event = get_object_or_404(Event.objects.defer("extra_data"), id=event_id, owner=request.user)
    people = parse_pasted_people(request.POST.get("pasted_people", ""))[:2000]
    if not people:
        messages.error(request, "No email found in what you pasted. Put one person per line, like: Name - email")
        return redirect("student_list", event_id=event.id)
    have = {e.lower() for e in event.students.values_list("email", flat=True)}
    removed = {e.lower() for e in event.deleted_entries.values_list("email", flat=True)}
    new, skipped, bad = [], 0, 0
    for person in people:
        try:
            validate_email(person["email"])
        except DjangoValidationError:
            bad += 1
            continue
        key = person["email"].lower()
        if key in have or key in removed:
            skipped += 1
            continue
        if not person["name"]:
            bad += 1
            continue
        have.add(key)
        new.append(Student(event=event, name=person["name"][:200], email=person["email"]))
    if new:
        Student.objects.bulk_create(new)
    msg = f"Added {len(new)} {'person' if len(new) == 1 else 'people'}."
    if skipped:
        msg += f" {skipped} already on the list."
    if bad:
        msg += f" {bad} couldn't be read (no usable name or email)."
    (messages.success if new else messages.error)(request, msg)
    return redirect("student_list", event_id=event.id)


@login_required
@require_POST
def student_set_tier(request, event_id, student_id):
    """Change one person's place (participant, 1st, 2nd, 3rd) from the list."""
    event = get_object_or_404(Event, id=event_id, owner=request.user)
    student = get_object_or_404(Student, id=student_id, event=event)
    try:
        tier = int(request.POST.get("value", "0"))
    except ValueError:
        tier = -1
    if tier not in (0, 1, 2, 3) or not event.multi_design:
        return JsonResponse({"ok": False, "error": "That place isn't available for this event."}, status=400)
    if student.status == "sent":
        return JsonResponse({"ok": False, "error": "Their certificate was already sent."}, status=400)
    ok, error, demoted = _take_place(event, student, tier)
    if not ok:
        return JsonResponse({"ok": False, "error": error}, status=400)
    student.tier = tier
    student.save(update_fields=["tier"])
    return JsonResponse({"ok": True, "tier": tier, "label": TIER_LABELS[tier], "demoted": demoted, "has_design": tier == 0 or event.designs.filter(tier=tier).exists()})


@login_required
def event_template_image(request, event_id):
    """The design image, served from the database (works after redeploys)."""
    event = get_object_or_404(Event, id=event_id, owner=request.user)
    source = event
    if request.GET.get("tier") in ("1", "2", "3"):
        source = get_object_or_404(EventDesign, event=event, tier=int(request.GET["tier"]))
    try:
        data = get_template_bytes(source)
    except ValueError:
        raise Http404("design image missing")
    response = HttpResponse(data, content_type=source.template_type or "image/png")
    response["Cache-Control"] = "private, max-age=3600"
    return response


@login_required
def student_certificate_pdf(request, event_id, student_id):
    """Preview a person's certificate. It is drawn on the spot, so it always
    matches the current layout and never depends on stored files."""
    event = get_object_or_404(Event, id=event_id, owner=request.user)
    student = get_object_or_404(Student, id=student_id, event=event)
    try:
        pdf = render_certificate_pdf_bytes(event, student.name, student.tier)
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect("position_certificate", event_id=event.id)
    response = HttpResponse(pdf, content_type="application/pdf")
    response["Content-Disposition"] = 'inline; filename="certificate.pdf"'
    response["Cache-Control"] = "private, no-store"
    return response
