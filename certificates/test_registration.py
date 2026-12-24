"""Registration emails: Team IDs are handed out once, in order, and never twice."""

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from certificates.models import UpdateCampaign
from certificates.registration import RegistrationError, fill_template, import_teams, read_sheet, teams_from_rows
from certificates.update_utils import build_subject, build_update_body

HEADER = ["Timestamp", "Team Name", "Team Leader Name", "Team Leader Email", "College", "Phone"]


def row(team, leader, email):
    return ["24/12/2026", team, leader, email, "Sipna", "99"]


@override_settings(STORAGES={
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
})
class RegistrationTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_user("org", "org@example.com", "x")
        self.client.force_login(self.user)
        self.c = UpdateCampaign.objects.create(
            owner=self.user, subject="You're registered: {team_name} ({team_id})", kind="registration",
            message="Hello {team_name},\nTeam ID: {team_id}\n[Submit](https://tally.so/r/x)", id_prefix="VAT", next_number=49,
        )

    def teams(self, *rows):
        return teams_from_rows([HEADER, *rows])

    def test_header_columns_found_in_any_order(self):
        t = teams_from_rows([["Email", "Phone", "Team name"], ["a@gmail.com", "1", "Aeromind"]])
        self.assertEqual(t, [{"team_name": "Aeromind", "name": "", "email": "a@gmail.com", "row": 1}])

    def test_leader_name_column_before_team_name_is_not_mistaken_for_the_team(self):
        t = teams_from_rows([["Timestamp", "Team Leader Name", "Team Name *", "Team Leader Email"], ["1", "Asha Rao", "Aeromind", "a@gmail.com"]])
        self.assertEqual((t[0]["team_name"], t[0]["name"]), ("Aeromind", "Asha Rao"))

    def test_team_name_is_kept_exactly_as_typed(self):
        t = teams_from_rows([["Team Name", "Email"], ["  Code   Ninjas_07 ", "a@gmail.com"]])
        self.assertEqual(t[0]["team_name"], "Code Ninjas_07")

    def test_heading_typed_by_the_organiser_wins(self):
        rows = [["Team Name", "Name of your project", "Email"], ["Alpha", "Zebra", "a@gmail.com"]]
        t, info = read_sheet(rows, team_hint="Name of your project")
        self.assertEqual((t[0]["team_name"], info["team_col"]), ("Zebra", "Name of your project"))

    def test_no_team_column_stops_with_the_headings_listed(self):
        with self.assertRaises(RegistrationError) as ctx:
            read_sheet([["Full name", "Email"], ["Asha", "a@gmail.com"]])
        self.assertIn('"Full name"', str(ctx.exception))

    def test_rows_without_a_team_name_are_skipped(self):
        self.assertEqual(teams_from_rows([["Team Name", "Email"], ["", "a@gmail.com"]]), [])

    def test_title_lines_above_the_headings_are_skipped(self):
        rows = [["Vibe-a-thon registrations", "", ""], [], ["Sr", "Team Name", "Email"], ["1", "Aeromind", "a@gmail.com"], ["2", "Zed", "z@gmail.com"]]
        t, info = read_sheet(rows)
        self.assertEqual([(x["team_name"], x["row"]) for x in t], [("Aeromind", 1), ("Zed", 2)])
        self.assertEqual(info["team_col"], "Team Name")

    def test_excel_file_uses_the_sheet_with_the_team_column_and_plain_numbers(self):
        import io
        import openpyxl
        from django.core.files.uploadedfile import SimpleUploadedFile
        wb = openpyxl.Workbook()
        wb.active.title = "Notes"
        wb.active.append(["nothing useful here"])
        ws = wb.create_sheet("Form responses 1")
        ws.append(["Timestamp", "Team Name", "Email Address"])
        ws.append(["x", 7.0, "a@gmail.com"])
        ws.append(["y", "Aeromind", "b@gmail.com"])
        buf = io.BytesIO(); wb.save(buf)
        from certificates.registration import rows_from_upload
        up = SimpleUploadedFile("reg.xlsx", buf.getvalue())
        t, _ = read_sheet(rows_from_upload(up))
        self.assertEqual([x["team_name"] for x in t], ["7", "Aeromind"])

    def test_new_teams_get_consecutive_ids_from_the_start_number(self):
        added, _ = import_teams(self.c, self.teams(row("Aeromind", "Asha", "a@gmail.com"), row("Byte Bandits", "Bhav", "b@gmail.com")))
        self.assertEqual([r.team_id for r in added], ["VAT-49", "VAT-50"])
        self.c.refresh_from_db()
        self.assertEqual(self.c.next_number, 51)

    def test_checking_the_same_sheet_again_adds_nobody_and_wastes_no_number(self):
        sheet = self.teams(row("Aeromind", "Asha", "a@gmail.com"))
        import_teams(self.c, sheet)
        added, skipped = import_teams(self.c, sheet)
        self.assertEqual((len(added), skipped), (0, 1))
        self.c.refresh_from_db()
        self.assertEqual(self.c.next_number, 50)

    def test_late_team_gets_the_next_number(self):
        import_teams(self.c, self.teams(row("Aeromind", "Asha", "a@gmail.com")))
        added, _ = import_teams(self.c, self.teams(row("Aeromind", "Asha", "a@gmail.com"), row("Zed", "Zoya", "z@gmail.com")))
        self.assertEqual([r.team_id for r in added], ["VAT-50"])

    def test_same_row_twice_in_one_sheet_is_one_team(self):
        added, skipped = import_teams(self.c, self.teams(row("Aeromind", "A", "a@gmail.com"), row("aeromind", "A", "A@gmail.com")))
        self.assertEqual(len(added), 1)
        self.assertEqual(skipped, 1)

    def test_removed_team_keeps_its_number_retired(self):
        added, _ = import_teams(self.c, self.teams(row("Aeromind", "A", "a@gmail.com")))
        from certificates.models import DeletedEntry
        r = added[0]
        DeletedEntry.objects.create(campaign=self.c, name=r.name, email=r.email, team_name=r.team_name, team_id=r.team_id)
        r.delete()
        added, _ = import_teams(self.c, self.teams(row("Aeromind", "A", "a@gmail.com"), row("Zed", "Z", "z@gmail.com")))
        self.assertEqual([x.team_id for x in added], ["VAT-50"])       # 49 is never handed out again

    def test_message_and_subject_are_filled_per_team(self):
        added, _ = import_teams(self.c, self.teams(row("Aeromind", "Asha", "a@gmail.com")))
        r = added[0]
        self.assertEqual(build_subject(self.c, r), "You're registered: Aeromind (VAT-49)")
        body = build_update_body(self.c, r)
        self.assertEqual(body, "Hello Aeromind,\nTeam ID: VAT-49\nSubmit: https://tally.so/r/x")

    def test_rows_without_a_valid_email_are_skipped(self):
        self.assertEqual(self.teams(row("NoMail", "N", "not-an-email")), [])

    def test_teams_before_the_start_number_are_skipped_and_use_no_id(self):
        self.c.start_from = 3          # registrations 1 and 2 were emailed by hand
        self.c.save()
        sheet = self.teams(row("One", "a", "a@gmail.com"), row("Two", "b", "b@gmail.com"), row("Three", "c", "c@gmail.com"), row("Four", "d", "d@gmail.com"))
        added, _ = import_teams(self.c, sheet)
        self.assertEqual([(r.team_name, r.team_id) for r in added], [("Three", "VAT-49"), ("Four", "VAT-50")])

    def test_create_page_start_from_skips_earlier_rows(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        csv_data = "Team Name,Leader,Email\nOne,A,a@gmail.com\nTwo,B,b@gmail.com\nThree,C,c@gmail.com\n".encode()
        r = self.client.post(reverse("registration_new"), {
            "subject": "Hi {team_name}", "message": "ID {team_id}", "id_prefix": "vat", "start_number": "49", "start_from": "3",
            "list_file": SimpleUploadedFile("reg.csv", csv_data, content_type="text/csv"),
        })
        self.assertEqual(r.status_code, 302)
        c = UpdateCampaign.objects.exclude(pk=self.c.pk).get()
        self.assertEqual([(x.team_name, x.team_id) for x in c.recipients.all()], [("Three", "VAT-49")])

    def test_create_page_loads_teams_from_a_csv_upload(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        csv_data = "Team Name,Leader,Email\nAeromind,Asha,a@gmail.com\nZed,Zoya,z@gmail.com\n".encode()
        r = self.client.post(reverse("registration_new"), {
            "subject": "Hi {team_name}", "message": "ID {team_id}", "id_prefix": "vat", "start_number": "48",
            "list_file": SimpleUploadedFile("reg.csv", csv_data, content_type="text/csv"),
        })
        self.assertEqual(r.status_code, 302)
        c = UpdateCampaign.objects.exclude(pk=self.c.pk).get()
        self.assertEqual(list(c.recipients.values_list("team_id", flat=True)), ["VAT-48", "VAT-49"])
        self.assertEqual(self.client.get(r["Location"]).status_code, 200)

    def test_preview_returns_the_real_rows_without_saving_anything(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        csv_data = "Sr,Team Name,Email\n1,Aeromind,a@gmail.com\n2,Zed,z@gmail.com\n".encode()
        before = UpdateCampaign.objects.count()
        r = self.client.post(reverse("registration_preview"), {"list_file": SimpleUploadedFile("reg.csv", csv_data)})
        j = r.json()
        self.assertEqual([(t["row"], t["team"]) for t in j["teams"]], [(1, "Aeromind"), (2, "Zed")])
        self.assertEqual(j["info"]["team_col"], "Team Name")
        self.assertEqual(UpdateCampaign.objects.count(), before)

    def test_preview_explains_a_missing_team_column(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        r = self.client.post(reverse("registration_preview"), {"list_file": SimpleUploadedFile("reg.csv", b"Name,Email\nA,a@gmail.com\n")})
        self.assertIn("team name", r.json()["error"].lower())

    def test_instant_call_checks_the_sheet_and_sends(self):
        import os
        from unittest import mock
        self.c.auto_sync = True
        self.c.sheet_url = "https://docs.google.com/spreadsheets/d/" + "a" * 30
        self.c.save()
        with mock.patch.dict(os.environ, {"CRON_SECRET": "s3cret"}), \
             mock.patch("certificates.registration_views.sync_from_sheet", return_value=([object()], 0)) as sync, \
             mock.patch("certificates.registration_views.send_update_batch", return_value={"sent": 1, "failed": 0, "remaining": 0, "stop": False, "error": ""}) as send:
            ok = self.client.post(reverse("cron_registrations") + "?key=s3cret")      # a webhook such as Tally's sends POST
            bad = self.client.get(reverse("cron_registrations") + "?key=wrong")
        self.assertEqual(bad.status_code, 403)
        self.assertEqual(ok.json()["lists"][0]["new"], 1)
        self.assertEqual(ok.json()["lists"][0]["sent"], 1)
        sync.assert_called_once()
        send.assert_called_once()
