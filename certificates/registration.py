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


def _cell_text(c):
    if c is None:
        return ""
    if isinstance(c, float) and c.is_integer():
        return str(int(c))                 # 7.0 -> 7, so a numeric team name is not shown as 7.0
    return str(c).strip()


def rows_from_upload(upload, team_hint=""):
    """Return a list of rows (lists of cell text) from a .csv or .xlsx upload.
    For an Excel file with several sheets, the sheet that has the team name heading is used."""
    name = (getattr(upload, "name", "") or "").lower()
    upload.seek(0)
    raw = upload.read()
    if name.endswith((".xlsx", ".xlsm")):
        try:
            import openpyxl

            wb = openpyxl.load_workbook(BytesIO(raw), data_only=True)
        except Exception:  # noqa: BLE001
            raise RegistrationError("We couldn't open that spreadsheet. Save it as .xlsx or .csv and try again.")
        sheets = [[[_cell_text(c) for c in row] for row in ws.iter_rows(values_only=True)] for ws in wb.worksheets]
        for rows in sheets:
            if _header_index(rows, team_hint) is not None:
                return rows
        return sheets[0] if sheets else []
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


def _norm(text):
    return " ".join(re.sub(r"[^a-z0-9 ]", " ", (text or "").lower()).split())


_TEAM_EXACT = {"team name", "name of team", "name of the team", "team", "teamname", "your team name", "name of your team",
               "group name", "team title", "team name of the team"}
_NOT_THE_TEAM = {"leader", "lead", "member", "members", "captain", "participant", "contact", "college", "email", "mail",
                 "phone", "mobile", "id", "size", "count", "number", "roll", "year", "branch", "department", "whatsapp"}


def _find_columns(header, team_hint="", email_hint=""):
    """Pick the team, leader-name and email columns from the header row (any order, any wording).
    A heading typed by the organiser (a hint) always wins over the automatic guess."""
    low = [_norm(h) for h in header]

    def first(pred):
        for i, h in enumerate(low):
            if h and pred(h):
                return i
        return None

    def by_hint(hint):
        want = _norm(hint)
        if not want:
            return None
        hit = first(lambda h: h == want)
        return hit if hit is not None else first(lambda h: want in h)

    team = by_hint(team_hint)
    if team is None and not _norm(team_hint):
        team = first(lambda h: h in _TEAM_EXACT)
        if team is None:
            team = first(lambda h: "team" in h.split() and "name" in h.split() and not (set(h.split()) & _NOT_THE_TEAM))
        if team is None:
            team = first(lambda h: "team" in h.split() and not (set(h.split()) & _NOT_THE_TEAM))
    email = by_hint(email_hint)
    if email is None and not _norm(email_hint):
        email = first(lambda h: "mail" in h and "leader" in h)
        if email is None:
            email = first(lambda h: "mail" in h and "member" not in h)
        if email is None:
            email = first(lambda h: "mail" in h)
    name = first(lambda h: "leader" in h and "name" in h and "mail" not in h)
    if name is None:
        name = first(lambda h: h in ("name", "full name", "your name", "participant name"))
    return team, name, email


def _header_index(rows, team_hint=""):
    """Index (in the non-empty rows) of the heading row: the first of the top 25 rows that has a team name column.
    This copes with title lines or blank rows above the headings."""
    table = [r for r in rows if any((c or "").strip() for c in r)]
    for i, r in enumerate(table[:25]):
        if _find_columns(r, team_hint)[0] is not None:
            return i
    return None


def read_sheet(rows, team_hint="", email_hint=""):
    """Read the registrations. Returns (teams, info). The team name comes only from the team-name
    column; if that column can't be found this stops with a clear message instead of guessing.
    teams: [{'team_name','name','email','row'}] in sheet order; rows without a valid email are skipped."""
    table = [r for r in rows if any((c or "").strip() for c in r)]
    if not table:
        raise RegistrationError("That sheet is empty.")
    h_i = _header_index(rows, team_hint)
    header = table[h_i if h_i is not None else 0]
    team_col, name_col, email_col = _find_columns(header, team_hint, email_hint)
    shown = ", ".join('"%s"' % h.strip() for h in header if (h or "").strip()) or "(none)"
    if team_col is None:
        if _norm(team_hint):
            raise RegistrationError(f'There is no column headed "{team_hint.strip()}" in the sheet. The headings are: {shown}.')
        raise RegistrationError(
            "Couldn't find the team name column. Its heading should say something like \"Team Name\". "
            f"The headings in the sheet are: {shown}. Rename the heading in the sheet, or type it exactly under "
            "\"Team name column\" (advanced)."
        )
    data = table[(h_i or 0) + 1:]
    if email_col is None:     # no heading says "email": use the column that holds the most addresses
        width = max((len(r) for r in data), default=0)
        counts = [sum(1 for r in data if i < len(r) and _EMAIL_RE.search(r[i])) for i in range(width)]
        if not counts or max(counts) == 0:
            raise RegistrationError(f"Couldn't find an email column. The headings in the sheet are: {shown}.")
        email_col = counts.index(max(counts))
    elif _norm(email_hint) and email_col is None:
        raise RegistrationError(f'There is no column headed "{email_hint.strip()}" in the sheet. The headings are: {shown}.')
    out = []
    for pos, r in enumerate(data, start=1):          # pos 1 = the first registration (row 2 of the sheet)
        cell = r[email_col] if email_col < len(r) else ""
        m = _EMAIL_RE.search(cell)
        if not m:
            continue
        email = m.group(0)
        try:
            validate_email(email)
        except ValidationError:
            continue
        team = tidy_team(r[team_col]) if team_col < len(r) else ""
        if not team:                       # a row with no team name can't get a Team ID that means anything
            continue
        leader = tidy_name(r[name_col]) if name_col is not None and name_col < len(r) else ""
        out.append({"team_name": team, "name": leader, "email": email, "row": pos})
    info = {"team_col": header[team_col].strip(), "email_col": (header[email_col].strip() if email_col < len(header) else "")}
    return out, info


def teams_from_rows(rows, team_hint="", email_hint=""):
    return read_sheet(rows, team_hint, email_hint)[0]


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
                if t.get("row", 0) < c.start_from:          # emailed by hand before: not touched, no number used
                    continue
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
    teams, _ = read_sheet(rows_from_upload(upload, campaign.team_col), campaign.team_col, campaign.email_col)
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
