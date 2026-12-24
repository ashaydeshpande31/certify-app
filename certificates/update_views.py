"""Views for the "Send Updates" section: write one message, upload a
Name/Email list, optionally attach a poster/photos, and mail everyone."""

import hmac
import os
import re
import time
from datetime import timedelta

from django.contrib import messages
from .security import throttle
from .guest import GUEST_MAX_ITEMS, guest_block_json, is_guest
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from .sheet_import import SheetError, file_from_sheet_url
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_POST

from .email_tools import suggest_email, tidy_name
from .name_guess import guess_name_from_email
from .utils import send_certificate_batch
from .models import DeletedEntry, Event, Student, UpdateAttachment, UpdateCampaign, UpdateRecipient
from .update_utils import (
    ensure_check_copy_update,
    IMAGE_EXTENSIONS,
    rows_from_photo_emails,
    ALLOWED_ATTACHMENT_EXTENSIONS,
    MAX_ATTACHMENTS,
    MAX_RECIPIENTS,
    MAX_TOTAL_ATTACHMENT_BYTES,
    clean_subject,
    guess_content_type,
    parse_recipient_file,
    send_update_batch,
    AUTO_RESERVE,
    BATCH_SIZE,
    DAILY_LIMIT,
    notify_owner_finished,
    quota_info,
    sent_last_24h,
    set_outside,
)

LIST_EXTENSIONS = (".xlsx", ".xlsm", ".xls", ".csv", ".txt", ".pdf")


_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")


def _parse_pasted(text):
    """One person per line. Accepts 'email', 'Name, email', 'Name - email',
    'Name email' or 'email, Name'. Several emails on one line also work."""
    rows = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        found = list(_EMAIL_RE.finditer(line))
        if len(found) == 1:
            m = found[0]
            name = (line[: m.start()] + " " + line[m.end():]).strip(" -,;|\t<>()")
            rows.append({"name": re.sub(r"\s{2,}", " ", name), "email": m.group(0)})
        else:
            rows.extend({"name": "", "email": m.group(0)} for m in found)
    return rows


def _clean_recipients(rows):
    """Validate emails, tidy names and drop duplicates (same email twice = one mail).
    Returns (good, bad_rows, duplicate_rows); the last two are short text
    descriptions used for the import report."""
    good, bad, dupes = [], [], []
    seen = set()
    for row in rows:
        name = tidy_name(row.get("name") or "")
        email = (row.get("email") or "").strip()
        shown = (name + " " if name else "") + (email or "(no email)")
        try:
            validate_email(email)
        except DjangoValidationError:
            bad.append(shown)
            continue
        if len(email) > 254:
            bad.append(shown)
            continue
        key = email.lower()
        if key in seen:
            dupes.append(shown)
            continue
        seen.add(key)
        good.append({"name": (name or guess_name_from_email(email))[:200], "email": email})
    return good, bad, dupes


@login_required
@throttle("create-update", 30, 3600, kind="page", methods=("POST",))
def update_create(request):
    context = {
        "subject": "",
        "message": "",
        "max_attachments": MAX_ATTACHMENTS,
        "max_mb": MAX_TOTAL_ATTACHMENT_BYTES // (1024 * 1024),
    }

    if request.method == "POST" and is_guest(request.user) and UpdateCampaign.objects.filter(owner=request.user).count() >= GUEST_MAX_ITEMS:
        messages.error(request, "The demo allows %d updates. Sign in to create more." % GUEST_MAX_ITEMS)
        return redirect("home")

    if request.method != "POST":
        return render(request, "certificates/update_create.html", context)

    subject = clean_subject(request.POST.get("subject", ""))
    message = request.POST.get("message", "").replace("\r\n", "\n").strip()
    list_file = request.FILES.get("recipients_file")
    sheet_link = request.POST.get("sheet_url", "").strip()
    sheet_error = ""
    if not list_file and sheet_link:
        try:
            list_file = file_from_sheet_url(sheet_link, who="u:%s" % request.user.pk)
        except SheetError as exc:
            sheet_error = str(exc)
    context["sheet_url"] = sheet_link
    if list_file and list_file.size > 5 * 1024 * 1024:
        messages.error(request, "That list file is over 5 MB. Please upload a smaller file.")
        return render(request, "certificates/update_create.html", context)
    pasted_text = request.POST.get("pasted_emails", "")
    attach_files = [f for f in request.FILES.getlist("attachments") if f and f.name]
    context.update({"subject": subject, "message": message, "pasted_emails": pasted_text})

    errors = []
    if not subject:
        errors.append("Please add a subject line.")
    elif len(subject) > 200:
        errors.append("The subject is too long — keep it under 200 characters.")
    if not message:
        errors.append("Please write the message you want people to receive.")
    if sheet_error:
        errors.append(sheet_error)
    elif not list_file and not pasted_text.strip():
        errors.append("Please upload a recipient file, paste a Google Sheet link, or type at least one email address.")


    if len(attach_files) > MAX_ATTACHMENTS:
        errors.append(f"You can attach at most {MAX_ATTACHMENTS} files.")
    total_bytes = 0
    for f in attach_files:
        if not f.name.lower().endswith(ALLOWED_ATTACHMENT_EXTENSIONS):
            errors.append(f'"{f.name}" isn\'t a supported attachment type (images, PDF, Word, PowerPoint, Excel or text).')
        total_bytes += f.size
    if total_bytes > MAX_TOTAL_ATTACHMENT_BYTES:
        errors.append(f"Attachments are too big together — keep them under {context['max_mb']} MB in total.")

    rows = []
    if list_file and not errors:
        try:
            if list_file.name.lower().endswith(IMAGE_EXTENSIONS):
                rows = rows_from_photo_emails(request.POST.get("photo_emails", ""))   # read from the photo in the browser
            else:
                rows = parse_recipient_file(list_file)
        except ValueError as exc:
            errors.append(str(exc))
        except Exception:  # noqa: BLE001 - corrupt / unreadable file
            errors.append("No email found in that file. Please upload an Excel, CSV, TXT or PDF list, or type the emails in the box.")

    if not errors:
        rows = rows + _parse_pasted(pasted_text)
    recipients, bad_rows, dupe_rows = _clean_recipients(rows)
    if not errors:
        if not recipients:
            errors.append("No email found in that file (or in the typed emails). Upload an Excel, CSV, TXT or PDF list, or type the emails in the box.")
        elif len(recipients) > MAX_RECIPIENTS:
            errors.append(f"That list has {len(recipients)} people — the limit per update is {MAX_RECIPIENTS}.")

    if errors:
        for e in errors:
            messages.error(request, e)
        if list_file or attach_files:
            messages.error(request, "Your subject and message were kept, but please choose your files again.")
        return render(request, "certificates/update_create.html", context)

    with transaction.atomic():
        campaign = UpdateCampaign.objects.create(owner=request.user, subject=subject, message=message)
        UpdateRecipient.objects.bulk_create(
            [UpdateRecipient(campaign=campaign, name=r["name"], email=r["email"]) for r in recipients]
        )
        ensure_check_copy_update(campaign, request.user)     # your own address gets a copy, so you can check it arrived
        for f in attach_files:
            f.seek(0)
            data = f.read()
            filename = os.path.basename(f.name)
            UpdateAttachment.objects.create(
                campaign=campaign,
                filename=filename,
                content_type=guess_content_type(filename),
                data=data,
                size=len(data),
            )

    request.session[f"import_report_{campaign.id}"] = {
        "bad": bad_rows[:50], "bad_n": len(bad_rows),
        "dupes": dupe_rows[:50], "dupe_n": len(dupe_rows),
        "loaded": len(recipients),
    }
    messages.success(request, f"Loaded {len(recipients)} recipient(s). Check the summary below, then send.")
    return redirect("update_detail", campaign_id=campaign.id)


@login_required
def update_detail(request, campaign_id):
    campaign = get_object_or_404(UpdateCampaign, id=campaign_id, owner=request.user)
    used = sent_last_24h(request.user)
    left = max(DAILY_LIMIT - used, 0)
    report = request.session.pop(f"import_report_{campaign.id}", None)
    typos = []
    rows = list(campaign.recipients.all())               # one query, reused below
    for r in (x for x in rows if x.status != "sent"):
        fix = suggest_email(r.email)
        if fix:
            typos.append({"id": r.id, "name": r.name, "email": r.email, "fix": fix})
    plan = None
    pending_n = sum(1 for x in rows if x.status in ("pending", "sending"))
    if campaign.auto_continue and pending_n:
        since = timezone.now() - timedelta(hours=24)
        recent = sorted(x.updated_at for x in rows if x.status == "sent" and x.updated_at >= since)
        cap = campaign.daily_cap
        per_day = cap or max(DAILY_LIMIT - AUTO_RESERVE, 1)
        today_sent = len(recent)
        room_now = max(per_day - today_sent, 0)
        next_at = (recent[0] + timedelta(hours=24)) if (recent and room_now == 0) else None
        if recent and room_now > 0 and cap:
            next_at = None                              # still sending today's batch
        first_free = next_at or timezone.now()
        left_after_now = max(pending_n - room_now, 0)
        extra_days = -(-left_after_now // per_day) if left_after_now else 0
        plan = {
            "cap": cap, "per_day": per_day, "today_sent": today_sent, "room_now": room_now,
            "pending": pending_n, "next_at": next_at, "next_count": min(per_day, pending_n),
            "days_left": extra_days + (1 if room_now else 0),
            "finish_at": first_free + timedelta(hours=24 * max(extra_days - (1 if next_at else 0), 0)),
        }
    preview = {}
    if campaign.kind == "registration":
        from .update_utils import build_subject, build_update_body

        sample = next((x for x in rows if x.team_id), None) or UpdateRecipient(
            campaign=campaign, name="Aeromind", team_name="Aeromind",
            team_id=(campaign.id_prefix + "-" if campaign.id_prefix else "") + str(campaign.next_number),
        )
        cron_url = request.build_absolute_uri(reverse("cron_registrations"))
        if cron_url.startswith("http://") and not any(h in cron_url for h in ("127.0.0.1", "localhost")):
            cron_url = "https://" + cron_url[len("http://"):]          # behind Render's proxy the address is always https
        preview = {"cron_url": cron_url, "preview_team": sample.team_name or sample.name, "preview_subject": build_subject(campaign, sample),
                   "preview_body": build_update_body(campaign, sample)}
    return render(
        request,
        "certificates/update_detail.html",
        {
            **preview,
            "plan": plan,
            "report": report,
            "typos": typos,
            "used_24h": used,
            "daily_limit": DAILY_LIMIT,
            "quota_left": left,
            "quota_pct": min(100, round(used * 100 / DAILY_LIMIT)) if DAILY_LIMIT else 0,
            "over_quota": sum(1 for x in rows if x.status in ("pending", "sending")) > left,
            "cron_ready": bool(os.environ.get("CRON_SECRET")),
            "campaign": campaign,
            "recipients": rows,
            "deleted_entries": list(campaign.deleted_entries.all()[:200]),
            "attachments": campaign.attachments.defer("data"),      # file bytes are not needed to list names
            "total": len(rows),
            "sent_count": sum(1 for x in rows if x.status == "sent"),
            "failed_count": sum(1 for x in rows if x.status == "failed"),
            "pending_count": sum(1 for x in rows if x.status in ("pending", "sending")),
        },
    )


@login_required
@require_POST
def update_edit(request, campaign_id):
    campaign = get_object_or_404(UpdateCampaign, id=campaign_id, owner=request.user)
    subject = clean_subject(request.POST.get("subject", ""))
    message = request.POST.get("message", "").replace("\r\n", "\n").strip()
    if not subject or not message or len(subject) > 200:
        messages.error(request, "Subject and message can't be empty, and the subject must be under 200 characters — nothing was changed.")
        return redirect("update_detail", campaign_id=campaign.id)
    campaign.subject = subject
    campaign.message = message
    campaign.save(update_fields=["subject", "message"])
    messages.success(request, "Saved. People who haven't received it yet will get this version.")
    return redirect("update_detail", campaign_id=campaign.id)


@login_required
@require_POST
def update_add_recipient(request, campaign_id):
    campaign = get_object_or_404(UpdateCampaign, id=campaign_id, owner=request.user)
    name = tidy_name(request.POST.get("name", ""))
    email = request.POST.get("email", "").strip()
    try:
        validate_email(email)
    except DjangoValidationError:
        messages.error(request, f'"{email}" doesn\'t look like a valid email address.')
        return redirect("update_detail", campaign_id=campaign.id)
    if campaign.recipients.filter(email__iexact=email).exists():
        messages.error(request, f"{email} is already on this list.")
        return redirect("update_detail", campaign_id=campaign.id)
    if len(email) > 254:
        messages.error(request, "That email address is too long.")
        return redirect("update_detail", campaign_id=campaign.id)
    UpdateRecipient.objects.create(campaign=campaign, name=(name or guess_name_from_email(email))[:200], email=email)
    messages.success(request, f"Added {email}. Use the send button to mail the pending people.")
    return redirect("update_detail", campaign_id=campaign.id)


@login_required
@require_POST
def update_add_from_list(request, campaign_id):
    """Late sign-ups: read a file or Google Sheet link again and add ONLY people who are not on this update yet."""
    campaign = get_object_or_404(UpdateCampaign, id=campaign_id, owner=request.user)
    up = request.FILES.get("list_file")
    link = request.POST.get("sheet_url", "").strip()
    if not up and link:
        try:
            up = file_from_sheet_url(link, who="u:%s" % request.user.pk)
        except SheetError as exc:
            messages.error(request, str(exc))
            return redirect("update_detail", campaign_id=campaign.id)
    if not up:
        messages.error(request, "Choose a file or paste a Google Sheet link first.")
        return redirect("update_detail", campaign_id=campaign.id)
    if up.size > 5 * 1024 * 1024:
        messages.error(request, "That list file is over 5 MB. Please upload a smaller file.")
        return redirect("update_detail", campaign_id=campaign.id)
    if up.name.lower().endswith(IMAGE_EXTENSIONS):
        rows = rows_from_photo_emails(request.POST.get("photo_emails", ""))   # read from the picture in the browser
        if not rows:
            messages.error(request, "No email found in that picture. Choose a clearer photo or screenshot, or upload an Excel, CSV, TXT or PDF list.")
            return redirect("update_detail", campaign_id=campaign.id)
    else:
        try:
            rows = parse_recipient_file(up)
        except ValueError as exc:
            messages.error(request, str(exc))
            return redirect("update_detail", campaign_id=campaign.id)
        except Exception:  # noqa: BLE001
            rows = []
        if not rows:
            messages.error(request, "No email found in that file. A scanned PDF can't be read: upload it as a PNG or JPG picture instead.")
            return redirect("update_detail", campaign_id=campaign.id)

    clean, bad, dupes = _clean_recipients(rows)
    have = {e.lower() for e in campaign.recipients.values_list("email", flat=True)}
    removed = {e.lower() for e in campaign.deleted_entries.values_list("email", flat=True)}
    fresh, already = [], []
    for r in clean:
        key = r["email"].lower()
        if key in have:
            already.append(f"{r['name']} {r['email']}")
        elif key in removed:
            already.append(f"{r['name']} {r['email']} (you removed this person earlier)")
        else:
            fresh.append(r)
    if len(have) + len(fresh) > MAX_RECIPIENTS:
        messages.error(request, f"That would go over the limit of {MAX_RECIPIENTS} people per update.")
        return redirect("update_detail", campaign_id=campaign.id)
    if fresh:
        UpdateRecipient.objects.bulk_create([UpdateRecipient(campaign=campaign, name=r["name"], email=r["email"]) for r in fresh])
    request.session[f"import_report_{campaign.id}"] = {
        "loaded": len(fresh), "is_add": True,
        "bad": bad[:50], "bad_n": len(bad),
        "dupes": (already + dupes)[:50], "dupe_n": len(already) + len(dupes),
    }
    if fresh:
        messages.success(request, f"Added {len(fresh)} new {'person' if len(fresh) == 1 else 'people'}. Everyone already on the list was skipped. Use the send button to mail only the new people.")
    else:
        messages.info(request, "Nobody new in that file. Everyone in it is already on this list.")
    return redirect("update_detail", campaign_id=campaign.id)


@login_required
@require_POST
@throttle("send", 120, 60, kind="send")
def update_send_batch(request, campaign_id):
    """Sends one small batch and reports progress as JSON. The page calls this
    repeatedly until nothing is left — keeps every request short so Render
    never times out, even for 300+ people."""
    if is_guest(request.user):
        return JsonResponse(guest_block_json())
    campaign = get_object_or_404(UpdateCampaign, id=campaign_id, owner=request.user)
    result = send_update_batch(campaign, sender=request.user)
    result["sent_total"] = campaign.sent_count
    result["failed_total"] = campaign.failed_count
    result["total"] = campaign.total
    result["used_24h"] = sent_last_24h(request.user)
    result["daily_limit"] = DAILY_LIMIT
    return JsonResponse(result)


@login_required
@require_POST
def update_edit_recipient(request, campaign_id, recipient_id):
    campaign = get_object_or_404(UpdateCampaign, id=campaign_id, owner=request.user)
    r = get_object_or_404(UpdateRecipient, id=recipient_id, campaign=campaign)
    name = tidy_name(request.POST.get("name", ""))[:200]
    email = request.POST.get("email", "").strip()
    try:
        validate_email(email)
    except DjangoValidationError:
        messages.error(request, f'"{email}" doesn\'t look like a valid email address — nothing was changed.')
        return redirect("update_detail", campaign_id=campaign.id)
    if not name:
        name = guess_name_from_email(email)[:200]
    if UpdateRecipient.objects.filter(campaign=campaign, email__iexact=email).exclude(id=r.id).exists():
        messages.error(request, f"{email} is already on this list — nothing was changed.")
        return redirect("update_detail", campaign_id=campaign.id)
    email_changed = r.email.lower() != email.lower()
    r.name, r.email = name, email
    if email_changed and r.status in ("sent", "failed"):
        r.status, r.error_message = "pending", ""      # a new address has not had the mail yet
    r.save()
    messages.success(request, f"Updated {r.name}." + (" They are waiting to be sent again." if email_changed and r.status == "pending" else ""))
    return redirect("update_detail", campaign_id=campaign.id)


@login_required
@require_POST
def update_delete_recipient(request, campaign_id, recipient_id):
    campaign = get_object_or_404(UpdateCampaign, id=campaign_id, owner=request.user)
    r = get_object_or_404(UpdateRecipient, id=recipient_id, campaign=campaign)
    label = r.email
    DeletedEntry.objects.create(
        campaign=campaign, name=r.name, email=r.email, status=r.status, error_message=r.error_message,
        team_name=r.team_name, team_id=r.team_id,
    )
    r.delete()
    messages.success(request, f"Removed {label}. You can bring them back from the Deleted box below the list.")
    return redirect("update_detail", campaign_id=campaign.id)


@login_required
@require_POST
def update_restore_recipient(request, campaign_id, entry_id):
    campaign = get_object_or_404(UpdateCampaign, id=campaign_id, owner=request.user)
    entry = get_object_or_404(DeletedEntry, id=entry_id, campaign=campaign)
    if campaign.recipients.filter(email__iexact=entry.email).exists():
        entry.delete()
        messages.info(request, f"{entry.email} is already on the list.")
        return redirect("update_detail", campaign_id=campaign.id)
    UpdateRecipient.objects.create(
        campaign=campaign, name=entry.name, email=entry.email,
        status=("pending" if entry.status == "sending" else entry.status), error_message=entry.error_message,
        team_name=entry.team_name, team_id=entry.team_id,
    )
    entry.delete()
    messages.success(request, f"Added {entry.email} back to the list.")
    return redirect("update_detail", campaign_id=campaign.id)


@login_required
@require_POST
def update_toggle_auto(request, campaign_id):
    campaign = get_object_or_404(UpdateCampaign, id=campaign_id, owner=request.user)
    if is_guest(request.user):
        messages.error(request, "Sign in required. Automatic sending isn't available in the demo.")
        return redirect("update_detail", campaign_id=campaign.id)
    turn_on = request.POST.get("auto") == "on" and campaign.pending_count > 0
    try:
        cap = max(0, min(int(request.POST.get("daily_cap") or 0), 500))
    except ValueError:
        cap = 0
    campaign.auto_continue = turn_on
    campaign.daily_cap = cap
    campaign.auto_status = "Waiting for the next scheduled check." if turn_on else ""
    campaign.save(update_fields=["auto_continue", "auto_status", "daily_cap"])
    if turn_on:
        messages.success(request, ("Auto-continue is on: sending the first %d now, then %d more every 24 hours." % (cap, cap)) if cap else "Auto-continue is on. The people still waiting are being sent now, as far as your Gmail limit allows.")
        if not os.environ.get("CRON_SECRET"):
            messages.error(request, "The scheduled link isn't set up yet, so the later days won't send on their own. See \"How auto-continue works\" below.")
        return redirect(reverse("update_detail", args=[campaign.id]) + "?autostart=1")
    messages.success(request, "Auto-continue is off.")
    return redirect("update_detail", campaign_id=campaign.id)


@login_required
@require_POST
@throttle("send", 120, 60)
def update_auto_kick(request, campaign_id):
    """Sends the first batch right away when auto-continue is switched on:
    one small batch per call, never past the daily cap or the Gmail limit.
    The page keeps calling this until it says done."""
    if is_guest(request.user):
        return JsonResponse(guest_block_json())
    c = get_object_or_404(UpdateCampaign, id=campaign_id, owner=request.user)
    if not c.auto_continue:
        return JsonResponse({"done": True, "message": "Auto-continue is off."})
    allowed = DAILY_LIMIT - AUTO_RESERVE - sent_last_24h(request.user)
    if c.daily_cap:
        since = timezone.now() - timedelta(hours=24)
        allowed = min(allowed, c.daily_cap - c.recipients.filter(status="sent", updated_at__gte=since).count())
    remaining = c.recipients.filter(status__in=["pending", "sending"]).count()
    if remaining == 0 or allowed <= 0:
        when = ""
        oldest = c.recipients.filter(status="sent", updated_at__gte=timezone.now() - timedelta(hours=24)).order_by("updated_at").first()
        if oldest:
            when = timezone.localtime(oldest.updated_at + timedelta(hours=24)).strftime("%d %b, %I:%M %p").lstrip("0")
        if remaining == 0:
            msg = "Everyone has been sent."
        elif c.daily_cap:
            msg = "The next %d go out by themselves%s. %d are still waiting." % (min(c.daily_cap, remaining), (" from " + when) if when else " after 24 hours", remaining)
        else:
            msg = "The rest continue by themselves as your Gmail limit frees up. %d are still waiting." % remaining
        return JsonResponse({"done": True, "message": msg, "sent_total": c.sent_count, "failed_total": c.failed_count, "remaining": remaining})
    r = send_update_batch(c, request.user, batch_size=min(BATCH_SIZE, allowed))
    remaining = c.recipients.filter(status__in=["pending", "sending"]).count()
    done = bool(r["stop"]) or remaining == 0 or (r["sent"] + r["failed"]) == 0
    return JsonResponse({"done": done, "sent": r["sent"], "failed": r["failed"], "remaining": remaining,
                         "sent_total": c.sent_count, "failed_total": c.failed_count, "stopped": bool(r["stop"]),
                         "message": r.get("error", "") if r["stop"] else ""})


CRON_BUDGET_SECONDS = 22


@csrf_exempt
@throttle("cron", 30, 60, kind="page", by_ip=True)
def cron_continue(request):
    """Called every minute by cron-job.org. Sends waiting people for every
    update that has auto-continue on, never going past the daily Gmail limit
    (minus a small reserve). Protected by the CRON_SECRET environment
    variable; with no secret set, it does nothing."""
    secret = os.environ.get("CRON_SECRET", "")
    key = request.GET.get("key", "")
    if not secret or not hmac.compare_digest(key.encode(), secret.encode()):
        return JsonResponse({"error": "forbidden"}, status=403)

    # Automatic sending has been removed: switch off anything still left on and stop here.
    off = UpdateCampaign.objects.filter(auto_continue=True).update(auto_continue=False, auto_status="")
    off += Event.objects.filter(auto_continue=True).update(auto_continue=False, auto_status="")
    return JsonResponse({"ok": True, "message": "Automatic sending is turned off.", "switched_off": off})

    started = time.monotonic()
    results = []
    used_by_owner = {}
    since = timezone.now() - timedelta(hours=24)
    jobs = [("update", c) for c in UpdateCampaign.objects.filter(auto_continue=True).select_related("owner")]
    jobs += [("event", e) for e in Event.objects.filter(auto_continue=True).select_related("owner")]
    jobs.sort(key=lambda j: j[1].created_at)

    for kind, c in jobs:
        if time.monotonic() - started > CRON_BUDGET_SECONDS:
            break
        owner = c.owner
        used = used_by_owner.get(owner.id)
        if used is None:
            used = sent_last_24h(owner)
        allowed = DAILY_LIMIT - AUTO_RESERVE - used
        capped = False
        if c.daily_cap:
            if kind == "update":
                sent_24 = c.recipients.filter(status="sent", updated_at__gte=since).count()
            else:
                sent_24 = c.students.filter(status="sent", updated_at__gte=since).count()
            room = c.daily_cap - sent_24
            if room < allowed:
                allowed, capped = room, True
        sent_now = 0
        status = ""

        while allowed > 0 and time.monotonic() - started < CRON_BUDGET_SECONDS:
            time_left = CRON_BUDGET_SECONDS - (time.monotonic() - started)
            size = min(BATCH_SIZE, allowed)
            if kind == "update":
                r = send_update_batch(c, owner, batch_size=size, budget=time_left)
            else:
                r = send_certificate_batch(c, owner, batch_size=size, budget=time_left)
            done = r["sent"] + r["failed"]
            allowed -= done
            used += done
            sent_now += r["sent"]
            if r["stop"]:
                status = r["error"]
                break
            if r["remaining"] == 0 or done == 0:
                break
        used_by_owner[owner.id] = used

        if kind == "update":
            remaining = c.recipients.filter(status__in=["pending", "sending"]).count()
        else:
            remaining = c.students.filter(status__in=["pending", "generated", "sending"]).count()
        if remaining == 0:
            c.auto_continue = False
            c.auto_status = "Finished. Everyone has been sent this " + ("update." if kind == "update" else "certificate.")
            if kind == "update" and sent_now and notify_owner_finished(c):
                c.auto_status += " A short email was sent to you."
        elif status:
            c.auto_status = status[:200]
        elif allowed <= 0 and capped:
            c.auto_status = (
                f"Paused: {c.daily_cap} sent in the last 24 hours. "
                f"The next {c.daily_cap} go out by themselves when 24 hours have passed. {remaining} still waiting."
            )[:200]
        elif allowed <= 0:
            c.auto_status = (
                f"Paused: about {used} emails sent in the last 24 hours. "
                "It continues by itself as your Gmail limit frees up."
            )[:200]
        else:
            c.auto_status = f"Sending automatically. {remaining} left."
        c.save(update_fields=["auto_continue", "auto_status"])
        results.append({kind: c.id, "sent": sent_now, "remaining": remaining, "status": c.auto_status})

    return JsonResponse({"ok": True, "campaigns": results})


@login_required
@require_POST
def update_reset_failed(request, campaign_id):
    """Put failed (and any stuck 'sending') people back to pending so they get
    another try."""
    campaign = get_object_or_404(UpdateCampaign, id=campaign_id, owner=request.user)
    count = campaign.recipients.filter(status__in=["failed", "sending"]).update(status="pending", error_message="")
    return JsonResponse({"reset": count, "remaining": campaign.recipients.filter(status="pending").count()})


@login_required
@require_POST
def update_delete(request, campaign_id):
    campaign = get_object_or_404(UpdateCampaign, id=campaign_id, owner=request.user)
    subject = campaign.subject
    campaign.delete()
    messages.success(request, f'"{subject}" was deleted.')
    return redirect("home")


@login_required
@throttle("search", 90, 60)
def delivery_search(request):
    """Powers the "Check delivery" side panel.

    Without a scope it searches everything the user ever sent (newest first).
    With ?kind=update|certificate&id=N it only looks inside that one update or
    event, and with no search text it lists the people who did NOT get it
    first (failed, then waiting), then the rest.
    """
    q = request.GET.get("q", "").strip()
    kind = request.GET.get("kind", "")
    try:
        scope_id = int(request.GET.get("id", ""))
    except ValueError:
        scope_id = None
    scoped = kind in ("update", "certificate") and scope_id is not None

    def match(qs):
        return qs.filter(Q(email__icontains=q) | Q(name__icontains=q)) if q else qs

    if not scoped and len(q) < 2:
        return JsonResponse({"results": []})

    rows = []
    scope_title = None
    counts = None
    if not scoped or kind == "update":
        base = UpdateRecipient.objects.filter(campaign__owner=request.user)
        if scoped:
            base = base.filter(campaign_id=scope_id)
        for r in match(base).select_related("campaign").order_by("-updated_at")[:200 if scoped else 30]:
            scope_title = r.campaign.subject
            rows.append({
                "kind": "update", "name": r.name, "email": r.email, "title": r.campaign.subject,
                "status": r.status, "error": r.error_message, "stamp": r.updated_at,
                "url": reverse("update_detail", args=[r.campaign_id]),
            })
        if scoped:
            camp = UpdateCampaign.objects.filter(id=scope_id, owner=request.user).first()
            if camp:
                scope_title = camp.subject
                counts = {"total": camp.total, "sent": camp.sent_count, "failed": camp.failed_count, "pending": camp.pending_count}
    if not scoped or kind == "certificate":
        base = Student.objects.filter(event__owner=request.user)
        if scoped:
            base = base.filter(event_id=scope_id)
        for st in match(base).select_related("event").order_by("-updated_at")[:200 if scoped else 30]:
            scope_title = st.event.name
            rows.append({
                "kind": "certificate", "name": st.name, "email": st.email, "title": st.event.name,
                "status": st.status, "error": st.error_message, "stamp": st.updated_at,
                "url": reverse("student_list", args=[st.event_id]),
            })
        if scoped:
            ev = Event.objects.filter(id=scope_id, owner=request.user).first()
            if ev:
                scope_title = ev.name
                total = ev.students.count()
                sent = ev.students.filter(status="sent").count()
                failed = ev.students.filter(status="failed").count()
                counts = {"total": total, "sent": sent, "failed": failed, "pending": total - sent - failed}

    if scoped and not q:
        # people who did not get it come first
        order = {"failed": 0, "pending": 1, "sending": 1, "generated": 1, "sent": 2}
        rows.sort(key=lambda x: (order.get(x["status"], 3), x["name"].lower()))
    else:
        rows.sort(key=lambda x: x["stamp"], reverse=True)
    rows = rows[:60 if scoped else 40]
    for x in rows:
        stamp = x.pop("stamp")
        # pending rows were never mailed, so their time means nothing
        x["when"] = stamp.isoformat() if x["status"] in ("sent", "failed", "generated") else None
    out = {"results": rows}
    if scoped:
        out["scope"] = {"title": scope_title, "counts": counts}
    return JsonResponse(out)


@login_required
@ensure_csrf_cookie
@throttle("quota", 60, 60)
def quota_status(request):
    """Small JSON used by the quota pill in the top bar."""
    return JsonResponse(quota_info(request.user))


@login_required
@require_POST
@throttle("quota-out", 30, 60)
def quota_outside(request):
    """Save how many mails the organiser already sent from Gmail itself today."""
    try:
        n = int((request.POST.get("count") or "0").strip() or 0)
    except ValueError:
        return JsonResponse({"error": "Enter a whole number."}, status=400)
    set_outside(request.user, n)
    return JsonResponse(quota_info(request.user))


@login_required
@require_POST
def update_fix_email(request, campaign_id):
    """Apply the suggested spelling to one person, or to everyone flagged."""
    campaign = get_object_or_404(UpdateCampaign, id=campaign_id, owner=request.user)
    only = request.POST.get("recipient_id")
    qs = campaign.recipients.exclude(status="sent")
    if only:
        qs = qs.filter(id=only)
    fixed = removed = 0
    for r in qs:
        fix = suggest_email(r.email)
        if not fix:
            continue
        if campaign.recipients.filter(email__iexact=fix).exclude(id=r.id).exists():
            r.delete()  # the corrected address is already on the list
            removed += 1
            continue
        r.email = fix
        r.status = "pending"
        r.error_message = ""
        r.save(update_fields=["email", "status", "error_message", "updated_at"])
        fixed += 1
    if fixed or removed:
        note = f"Fixed {fixed} email address(es)."
        if removed:
            note += f" {removed} duplicate(s) removed because the corrected address was already listed."
        messages.success(request, note)
    else:
        messages.info(request, "Nothing to fix.")
    return redirect("update_detail", campaign_id=campaign.id)
