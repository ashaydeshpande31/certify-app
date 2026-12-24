"""Views for "Registration confirmations": link the registration sheet once, write the
confirmation message once, and every new team gets its email with its own Team ID."""

import hmac
import os
import re
import time
from datetime import timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .guest import is_guest
from .models import UpdateAttachment, UpdateCampaign
from .registration import RegistrationError, import_teams, read_sheet, rows_from_upload, sync_from_sheet
from .security import throttle
from .sheet_import import SheetError, file_from_sheet_url
from .update_utils import (
    ALLOWED_ATTACHMENT_EXTENSIONS,
    AUTO_RESERVE,
    BATCH_SIZE,
    DAILY_LIMIT,
    MAX_ATTACHMENTS,
    MAX_TOTAL_ATTACHMENT_BYTES,
    clean_subject,
    guess_content_type,
    send_update_batch,
    sent_last_24h,
)

DEFAULT_SUBJECT = "You're registered: {team_name} ({team_id})"
DEFAULT_MESSAGE = """Hello {team_name},

Congratulations!

Your team has been successfully registered.

Your Team Details
Team Name: {team_name}
Unique Team ID: {team_id}

Please keep your Team ID safe. It will be used for all future event communication and identification.

Further instructions will be shared shortly.

Regards,
Organizing Team"""


def _context(extra=None):
    ctx = {
        "subject": DEFAULT_SUBJECT, "message": DEFAULT_MESSAGE, "id_prefix": "", "start_number": 1, "start_from": 1, "team_col": "", "email_col": "",
        "max_attachments": MAX_ATTACHMENTS, "max_mb": MAX_TOTAL_ATTACHMENT_BYTES // (1024 * 1024),
    }
    ctx.update(extra or {})
    return ctx


@login_required
@throttle("create-update", 30, 3600, kind="page", methods=("POST",))
def registration_new(request):
    if request.method != "POST":
        return render(request, "certificates/registration_new.html", _context())

    if is_guest(request.user):
        messages.error(request, "Sign in to use registration emails. They aren't available in the demo.")
        return redirect("home")

    subject = clean_subject(request.POST.get("subject", ""))
    message = request.POST.get("message", "").replace("\r\n", "\n").strip()
    prefix = re.sub(r"[^A-Za-z0-9]", "", request.POST.get("id_prefix", ""))[:12].upper()
    try:
        start = max(1, min(int(request.POST.get("start_number") or 1), 999999))
    except ValueError:
        start = 1
    try:
        start_from = max(1, min(int(request.POST.get("start_from") or 1), 100000))
    except ValueError:
        start_from = 1
    team_col = request.POST.get("team_col", "").strip()[:120]
    email_col = request.POST.get("email_col", "").strip()[:120]
    sheet_link = request.POST.get("sheet_url", "").strip()
    list_file = request.FILES.get("list_file")
    attach_files = [f for f in request.FILES.getlist("attachments") if f and f.name]
    ctx = _context({"subject": subject, "message": message, "id_prefix": prefix, "start_number": start, "start_from": start_from, "team_col": team_col, "email_col": email_col, "sheet_url": sheet_link,
                    "auto_sync": request.POST.get("auto_sync") == "on"})

    errors = []
    if not subject:
        errors.append("Please add a subject line.")
    if not message:
        errors.append("Please write the confirmation message.")
    if not sheet_link and not list_file:
        errors.append("Paste the Google Sheet link with your registrations, or upload the Excel/CSV file.")
    if len(attach_files) > MAX_ATTACHMENTS:
        errors.append(f"You can attach at most {MAX_ATTACHMENTS} files.")
    total_bytes = sum(f.size for f in attach_files)
    for f in attach_files:
        if not f.name.lower().endswith(ALLOWED_ATTACHMENT_EXTENSIONS):
            errors.append(f'"{f.name}" isn\'t a supported attachment type.')
    if total_bytes > MAX_TOTAL_ATTACHMENT_BYTES:
        errors.append("Attachments are too big together.")

    teams = []
    if not errors:
        try:
            upload = list_file or file_from_sheet_url(sheet_link, who="reg:%s" % request.user.pk)
            teams, info = read_sheet(rows_from_upload(upload, team_col), team_col, email_col)
        except (SheetError, RegistrationError) as exc:
            errors.append(str(exc))
        except Exception:  # noqa: BLE001
            errors.append("We couldn't read that file. Use a Google Sheet link, an .xlsx file or a .csv file.")
        else:
            if teams and not [t for t in teams if t["row"] >= start_from]:
                errors.append(f"The sheet has {max(t['row'] for t in teams)} registration(s), so nothing is left after number {start_from - 1}. Lower \"Start from registration number\", or wait for new registrations.")
            elif not teams:
                errors.append("No team with an email address was found yet. Check that the sheet has a team column and an email column, with the answers below the header row.")

    if errors:
        for e in errors:
            messages.error(request, e)
        return render(request, "certificates/registration_new.html", ctx)

    campaign = UpdateCampaign.objects.create(
        owner=request.user, subject=subject, message=message, kind="registration",
        sheet_url=sheet_link if not list_file else "", id_prefix=prefix, next_number=start, start_from=start_from, team_col=team_col, email_col=email_col,
        columns_note=('Team name from the column "%s", email from "%s".' % (info["team_col"], info["email_col"]))[:300],
        auto_sync=bool(sheet_link and not list_file and request.POST.get("auto_sync") == "on"),
    )
    for f in attach_files:
        f.seek(0)
        data = f.read()
        filename = os.path.basename(f.name)
        UpdateAttachment.objects.create(campaign=campaign, filename=filename, content_type=guess_content_type(filename), data=data, size=len(data))
    added, skipped = import_teams(campaign, teams)
    first = added[0].team_id if added else ""
    last = added[-1].team_id if added else ""
    first_name = added[0].team_name if added else ""
    messages.success(request, f"Loaded {len(added)} team(s)" + (f", {first} to {last}" if added else "") + f'. Team names are read from the "{info["team_col"]}" column' + (f', the first one is "{first_name}"' if first_name else "") + ". Check the preview below, then press send.")
    return redirect("update_detail", campaign_id=campaign.id)


@login_required
@require_POST
@throttle("reg-preview", 40, 60, kind="page")
def registration_preview(request):
    """Reads the chosen file or sheet link and returns the teams it found, so the organiser can see
    the real data (and where to start) before anything is loaded or sent. Nothing is saved."""
    upload = request.FILES.get("list_file")
    link = request.POST.get("sheet_url", "").strip()
    team_col = request.POST.get("team_col", "").strip()[:120]
    email_col = request.POST.get("email_col", "").strip()[:120]
    try:
        if not upload:
            if not link:
                return JsonResponse({"error": "Choose a file or paste the Google Sheet link."})
            upload = file_from_sheet_url(link, who="reg:%s" % request.user.pk)
        teams, info = read_sheet(rows_from_upload(upload, team_col), team_col, email_col)
    except (SheetError, RegistrationError) as exc:
        return JsonResponse({"error": str(exc)})
    except Exception:  # noqa: BLE001
        return JsonResponse({"error": "We couldn't read that file. Use a Google Sheet link, an .xlsx file or a .csv file."})
    if not teams:
        return JsonResponse({"error": "No team with an email address was found yet."})
    return JsonResponse({
        "info": info, "total": len(teams), "last_row": teams[-1]["row"],
        "teams": [{"row": t["row"], "team": t["team_name"], "leader": t["name"], "email": t["email"]} for t in teams[:2000]],
    })


@login_required
@require_POST
def registration_sync(request, campaign_id):
    campaign = get_object_or_404(UpdateCampaign, id=campaign_id, owner=request.user, kind="registration")
    up = request.FILES.get("list_file")
    try:
        if up:
            teams, info = read_sheet(rows_from_upload(up, campaign.team_col), campaign.team_col, campaign.email_col)
            added, skipped = import_teams(campaign, teams)
        else:
            added, skipped = sync_from_sheet(campaign)
    except RegistrationError as exc:
        messages.error(request, str(exc))
        return redirect("update_detail", campaign_id=campaign.id)
    if added:
        messages.success(request, f"{len(added)} new team(s) added ({added[0].team_id} to {added[-1].team_id}). Press send to email them. Teams already on the list were skipped.")
    else:
        messages.info(request, "No new teams. Everyone in the sheet is already on this list.")
    return redirect("update_detail", campaign_id=campaign.id)


@login_required
@require_POST
def registration_settings(request, campaign_id):
    """Save the sheet link and switch the automatic check on or off."""
    campaign = get_object_or_404(UpdateCampaign, id=campaign_id, owner=request.user, kind="registration")
    link = request.POST.get("sheet_url", "").strip()
    try:
        campaign.start_from = max(1, min(int(request.POST.get("start_from") or campaign.start_from), 100000))
    except ValueError:
        pass
    campaign.team_col = request.POST.get("team_col", campaign.team_col).strip()[:120]
    campaign.email_col = request.POST.get("email_col", campaign.email_col).strip()[:120]
    if link and link != campaign.sheet_url:
        try:
            from .sheet_import import export_url

            export_url(link)
        except SheetError as exc:
            messages.error(request, str(exc))
            return redirect("update_detail", campaign_id=campaign.id)
        campaign.sheet_url = link[:500]
    want_auto = request.POST.get("auto_sync") == "on"
    if want_auto and not campaign.sheet_url:
        messages.error(request, "Paste the Google Sheet link first. The automatic check needs it.")
        return redirect("update_detail", campaign_id=campaign.id)
    campaign.auto_sync = want_auto
    campaign.sync_status = "Waiting for the next check." if want_auto else ""
    campaign.save(update_fields=["sheet_url", "auto_sync", "sync_status", "start_from", "team_col", "email_col"])
    if want_auto and not os.environ.get("CRON_SECRET"):
        messages.error(request, "The scheduled link isn't set up yet (CRON_SECRET is missing on the server), so nothing will run by itself.")
    else:
        messages.success(request, "The automatic check is on." if want_auto else "The automatic check is off.")
    return redirect("update_detail", campaign_id=campaign.id)


CRON_BUDGET_SECONDS = 22


@csrf_exempt
@throttle("cron", 30, 60, kind="page", by_ip=True)
def cron_registrations(request):
    """Called every few minutes by cron-job.org with ?key=CRON_SECRET. For every registration
    list with the automatic check on: read its sheet, give new teams their Team ID, email them."""
    secret = os.environ.get("CRON_SECRET", "")
    key = request.GET.get("key", "")
    if not secret or not hmac.compare_digest(key.encode(), secret.encode()):
        return JsonResponse({"error": "forbidden"}, status=403)

    started = time.monotonic()
    results = []
    used_by_owner = {}
    for c in UpdateCampaign.objects.filter(kind="registration", auto_sync=True).select_related("owner").order_by("created_at"):
        if time.monotonic() - started > CRON_BUDGET_SECONDS:
            break
        status, new_n, sent_now = "", 0, 0
        try:
            added, _ = sync_from_sheet(c)
            new_n = len(added)
        except RegistrationError as exc:
            status = str(exc)[:200]
        owner = c.owner
        used = used_by_owner.get(owner.id)
        if used is None:
            used = sent_last_24h(owner)
        allowed = DAILY_LIMIT - AUTO_RESERVE - used
        while allowed > 0 and time.monotonic() - started < CRON_BUDGET_SECONDS:
            r = send_update_batch(c, owner, batch_size=min(BATCH_SIZE, allowed), budget=CRON_BUDGET_SECONDS - (time.monotonic() - started))
            done = r["sent"] + r["failed"]
            allowed -= done
            used += done
            sent_now += r["sent"]
            if r["stop"]:
                status = r["error"][:200]
                break
            if r["remaining"] == 0 or done == 0:
                break
        used_by_owner[owner.id] = used
        remaining = c.recipients.filter(status__in=["pending", "sending"]).count()
        if not status:
            status = f"Checked {timezone.localtime().strftime('%d %b %H:%M')}: {new_n} new, {sent_now} emailed" + (f", {remaining} waiting." if remaining else ".")
        c.sync_status = status[:200]
        c.save(update_fields=["sync_status"])
        results.append({"campaign": c.id, "new": new_n, "sent": sent_now, "remaining": remaining})
    return JsonResponse({"ok": True, "lists": results})
