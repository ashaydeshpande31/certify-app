"""Registration confirmations: one email per registered team, each with its own Team ID.

The sheet (a Google Form's responses, a Tally export, any table with a team column and
an email column) is read here. New teams get the next Team ID (VAT-49, VAT-50, ...) the
moment they are first seen. An ID is never reused or changed, and a team that is already
on the list is never given a second one.
"""
import csv
import re
from io import BytesIO, StringIO

from django.db import IntegrityError, transaction
from django.core.exceptions import ValidationError
from django.core.validators import validate_email

from .email_tools import tidy_name
from .models import UpdateCampaign, UpdateRecipient

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
MAX_TEAMS = 2000


class RegistrationError(ValueError):
    """A problem with the sheet or file, worded so the organiser can fix it."""


def rows_from_upload(upload):
    """Return a list of rows (lists of cell text) from a .csv or .xlsx upload."""
    name = (getattr(upload, "name", "") or "").lower()
    upload.seek(0)
    raw = upload.read()
    if name.endswith((".xlsx", ".xlsm")):
        try:
            import openpyxl

            wb = openpyxl.load_workbook(BytesIO(raw), data_only=True, read_only=True)
        except Exception:  # noqa: BLE001
            raise RegistrationError("We couldn't open that spreadsheet. Save it as .xlsx or .csv and try again.")
        ws = wb.worksheets[0]
        return [["" if c is None else str(c).strip() for c in row] for row in ws.iter_rows(values_only=True)]
    if name.endswith((".csv", ".txt")):
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("latin-1")
        try:
            dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t|")
        except csv.Error:
            dialect = csv.excel
        return [[c.strip() for c in row] for row in csv.reader(StringIO(text), dialect)]
    raise RegistrationError("Use a Google Sheet link, an Excel (.xlsx) file or a CSV file for registrations.")


def _find_columns(header):
    """Pick the team, leader-name and email columns from the header row (any order, any wording)."""
    low = [h.lower() for h in header]

    def first(pred):
        for i, h in enumerate(low):
            if pred(h):
                return i
        return None

    team = first(lambda h: "team" in h and "name" in h)
    if team is None:
        team = first(lambda h: h.strip() in ("team", "team name", "teamname"))
    if team is None:
        team = first(lambda h: "team" in h and not any(w in h for w in ("id", "size", "member", "count", "number", "mail", "phone")))
    email = first(lambda h: "mail" in h and "leader" in h)
    if email is None:
        email = first(lambda h: "mail" in h and "member" not in h)
    if email is None:
        email = first(lambda h: "mail" in h)
    name = first(lambda h: "leader" in h and "name" in h)
    if name is None:
        name = first(lambda h: h.strip() in ("name", "full name", "your name", "participant name"))
    return team, name, email


def teams_from_rows(rows):
    """[{'team_name','name','email'}] in sheet order. Rows without a valid email are skipped."""
    table = [r for r in rows if any((c or "").strip() for c in r)]
    if not table:
        return []
    team_col, name_col, email_col = _find_columns(table[0])
    has_header = email_col is not None or team_col is not None
    data = table[1:] if has_header else table
    if email_col is None:     # no header says "email": use the column that holds the most addresses
        width = max(len(r) for r in data) if data else 0
        counts = [sum(1 for r in data if i < len(r) and _EMAIL_RE.search(r[i])) for i in range(width)]
        if not counts or max(counts) == 0:
            return []
        email_col = counts.index(max(counts))
    out = []
    for r in data:
        cell = r[email_col] if email_col < len(r) else ""
        m = _EMAIL_RE.search(cell)
        if not m:
            continue
        email = m.group(0)
        try:
            validate_email(email)
        except ValidationError:
            continue
        team = tidy_team(r[team_col]) if team_col is not None and team_col < len(r) else ""
        leader = tidy_name(r[name_col]) if name_col is not None and name_col < len(r) else ""
        out.append({"team_name": team, "name": leader, "email": email})
    return out


def tidy_team(text):
    return re.sub(r"\s+", " ", (text or "")).strip()[:200]


def _key(email, team):
    return (email.strip().lower(), team.strip().lower())


def import_teams(campaign, teams):
    """Add every team that is not on the list yet and give each the next Team ID.

    Returns (added, skipped). Safe to call again and again with the same sheet: a team is
    recognised by its email + team name, so it never gets a second ID. The campaign row is
    locked while numbers are handed out, so two checks at once can never give the same number.
    """
    added, skipped = [], 0
    try:
        with transaction.atomic():
            c = UpdateCampaign.objects.select_for_update().get(pk=campaign.pk)
            have = {_key(e, t) for e, t in c.recipients.values_list("email", "team_name")}
            removed = {e.lower() for e in c.deleted_entries.values_list("email", flat=True)}
            number = c.next_number
            for t in teams:
                key = _key(t["email"], t["team_name"])
                if key in have or t["email"].lower() in removed:
                    skipped += 1
                    continue
                if c.recipients.count() + len(added) >= MAX_TEAMS:
                    break
                team_id = f"{c.id_prefix}-{number}" if c.id_prefix else str(number)
                added.append(UpdateRecipient(
                    campaign=c, name=t["name"] or t["team_name"] or t["email"].split("@")[0],
                    email=t["email"], team_name=t["team_name"] or t["name"], team_id=team_id,
                ))
                have.add(key)
                number += 1
            if added:
                UpdateRecipient.objects.bulk_create(added)
                c.next_number = number
                c.save(update_fields=["next_number"])
    except IntegrityError:        # another check ran at the same moment; the next one picks up the rest
        return [], 0
    campaign.next_number = number if added else campaign.next_number
    return added, skipped


def sync_from_sheet(campaign):
    """Read the campaign's saved sheet link and add the new teams. Returns (added, skipped)."""
    from .sheet_import import SheetError, file_from_sheet_url

    if not campaign.sheet_url:
        raise RegistrationError("No Google Sheet link is saved for this list.")
    try:
        upload = file_from_sheet_url(campaign.sheet_url, who="reg:%s" % campaign.owner_id)
    except SheetError as exc:
        raise RegistrationError(str(exc))
    teams = teams_from_rows(rows_from_upload(upload))
    if not teams:
        raise RegistrationError("No team with an email address was found in that sheet yet.")
    return import_teams(campaign, teams)


_MD_LINK = re.compile(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)")


def fill_template(text, recipient):
    """Put the team's details into {team_name}, {team_id} and {name}; turn [text](link) into 'text: link'."""
    team = recipient.team_name or recipient.name or "team"
    out = (text or "")
    out = out.replace("{team_name}", team).replace("{team}", team).replace("{team_id}", recipient.team_id)
    out = out.replace("{name}", recipient.name or team)
    return _MD_LINK.sub(lambda m: f"{m.group(1)}: {m.group(2)}", out)
