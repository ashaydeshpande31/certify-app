"""Registration emails: Team IDs are handed out once, in order, and never twice."""

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from certificates.models import UpdateCampaign
from certificates.registration import fill_template, import_teams, teams_from_rows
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
        self.assertEqual(t, [{"team_name": "Aeromind", "name": "", "email": "a@gmail.com"}])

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
