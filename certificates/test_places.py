"""Only one person can be 1st, 2nd or 3rd place in an event."""

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from certificates.models import Event, Student
from certificates.views import _one_per_place, _place_owners


@override_settings(STORAGES={
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
})
class OnePerPlaceTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_user("org", "org@example.com", "x")
        self.client.force_login(self.user)
        self.event = Event.objects.create(owner=self.user, name="Hack", template_image="t.png", multi_design=True, is_quick_send=True)

    def add(self, name, email, tier):
        return self.client.post(reverse("add_quick_send_student", args=[self.event.id]), {"name": name, "email": email, "tier": tier})

    def test_second_first_place_is_refused_with_a_clear_message(self):
        self.add("Asha", "asha@example.com", 1)
        r = self.add("Bhavna", "bhavna@example.com", 1)
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.event.students.filter(tier=1).count(), 1)
        self.assertFalse(self.event.students.filter(email="bhavna@example.com").exists())
        msgs = [str(m) for m in r.wsgi_request._messages]
        self.assertTrue(any("1st place already belongs to Asha" in m for m in msgs))

    def test_other_places_and_participants_still_work(self):
        self.add("Asha", "asha@example.com", 1)
        self.add("Bhavna", "bhavna@example.com", 2)
        self.add("Chetan", "chetan@example.com", 0)
        self.add("Deepa", "deepa@example.com", 0)
        self.assertEqual(sorted(self.event.students.values_list("tier", flat=True)), [0, 0, 1, 2])

    def test_changing_a_row_to_a_taken_place_is_refused_but_own_place_is_fine(self):
        a = Student.objects.create(event=self.event, name="Asha", email="a@example.com", tier=1)
        b = Student.objects.create(event=self.event, name="Bhavna", email="b@example.com", tier=0)
        url = lambda s: reverse("student_set_tier", args=[self.event.id, s.id])
        r = self.client.post(url(b), {"value": "1"})
        self.assertEqual(r.status_code, 409)
        self.assertIn("Asha", r.json()["error"])
        b.refresh_from_db(); self.assertEqual(b.tier, 0)
        self.assertEqual(self.client.post(url(a), {"value": "1"}).status_code, 200)   # keeping their own place
        self.assertEqual(self.client.post(url(a), {"value": "0"}).status_code, 200)   # give it up
        self.assertEqual(self.client.post(url(b), {"value": "1"}).status_code, 200)   # now it is free

    def test_deleting_the_winner_frees_the_place(self):
        a = Student.objects.create(event=self.event, name="Asha", email="a@example.com", tier=1)
        a.delete()
        self.assertEqual(_place_owners(self.event), {})
        self.assertEqual(self.add("Bhavna", "b@example.com", 1).status_code, 302)
        self.assertEqual(self.event.students.get(email="b@example.com").tier, 1)

    def test_page_lists_who_owns_each_place(self):
        Student.objects.create(event=self.event, name="Asha", email="a@example.com", tier=1)
        r = self.client.get(reverse("student_list", args=[self.event.id]))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.context["tier_owners"]["1"]["name"], "Asha")
        self.assertContains(r, 'id="tier-owners"')

    def test_file_imports_keep_the_first_and_make_the_rest_participants(self):
        rows = [Student(event=self.event, name="A", email="a@x.com", tier=1), Student(event=self.event, name="B", email="b@x.com", tier=1),
                Student(event=self.event, name="C", email="c@x.com", tier=2), Student(event=self.event, name="D", email="d@x.com", tier=3)]
        self.assertEqual(_one_per_place(rows, {3}), 2)          # B repeats 1st, D asks for 3rd which is already taken
        self.assertEqual([r.tier for r in rows], [1, 0, 2, 0])
