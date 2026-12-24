import uuid
from django.conf import settings
from django.db import models


class Event(models.Model):
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="events",
        null=True,
        blank=True,
    )
    name = models.CharField(max_length=200)
    organizer = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    # "Send 50 a day": the people still waiting are sent automatically, at most daily_cap per rolling 24 hours.
    auto_continue = models.BooleanField(default=False)
    daily_cap = models.PositiveIntegerField(default=0, help_text="0 = as fast as the Gmail limit allows.")
    auto_status = models.CharField(max_length=200, blank=True, default="")

    template_image = models.ImageField(upload_to="templates/")
    # A copy of the design image kept in the database. Render's disk is wiped on
    # every deploy, so the file above can disappear; this copy never does.
    template_data = models.BinaryField(null=True, blank=True)
    # optional extra file (poster, guide...) sent together with the certificate to chosen people
    extra_data = models.BinaryField(null=True, blank=True)
    extra_name = models.CharField(max_length=200, blank=True, default="")
    extra_type = models.CharField(max_length=100, blank=True, default="")
    template_type = models.CharField(max_length=60, blank=True, default="")
    excel_file = models.FileField(upload_to="excels/", blank=True, null=True)

    message = models.TextField(
        blank=True,
        help_text='A personal note included in the certificate email, e.g. "Thanks for attending!"',
    )

    name_x_percent = models.FloatField(default=50.0)
    name_y_percent = models.FloatField(default=50.0)
    font_size = models.PositiveIntegerField(default=48)
    font_choice = models.CharField(max_length=40, default="serif")
    font_color = models.CharField(max_length=7, default="#0D0D0D")
    text_align = models.CharField(
        max_length=10, default="center", choices=[("left", "Left"), ("center", "Center"), ("right", "Right")]
    )

    # False: one certificate design for everyone. True: 1st / 2nd / 3rd place (see EventDesign) can have their own.
    multi_design = models.BooleanField(default=False)
    is_configured = models.BooleanField(default=False)
    is_quick_send = models.BooleanField(default=False, help_text="True if this event uses quick-send mode (add one person at a time)")

    def __str__(self):
        return self.name

    @property
    def total_students(self):
        return self.students.count()

    @property
    def sent_count(self):
        return self.students.filter(status="sent").count()


TIER_LABELS = {0: "Participant", 1: "1st place", 2: "2nd place", 3: "3rd place"}
TIER_CHOICES = [(k, v) for k, v in TIER_LABELS.items()]


class Student(models.Model):
    STATUS_CHOICES = [
        ("pending", "Pending"),
        ("generated", "Generated"),
        ("sending", "Sending"),
        ("sent", "Sent"),
        ("failed", "Failed"),
    ]

    event = models.ForeignKey(Event, on_delete=models.CASCADE, related_name="students")
    name = models.CharField(max_length=200)
    email = models.EmailField()
    cert_id = models.UUIDField(default=uuid.uuid4, editable=False, unique=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="pending")
    certificate_file = models.FileField(upload_to="certificates/", blank=True, null=True)
    error_message = models.CharField(max_length=300, blank=True)
    send_extra = models.BooleanField(default=False, help_text="Also attach the event's extra file to this person's email.")
    tier = models.PositiveSmallIntegerField(default=0, choices=TIER_CHOICES, help_text="0 = participant, 1/2/3 = place.")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]
        indexes = [models.Index(fields=["event", "status"], name="cert_stud_event_status_idx")]

    @property
    def tier_label(self):
        return TIER_LABELS.get(self.tier, "Participant")

    def __str__(self):
        return f"{self.name} <{self.email}>"


class EventDesign(models.Model):
    """A separate certificate design (and name layout) for 1st, 2nd or 3rd place.
    People of tier 0, or of a place with no design here, use the event's own design."""

    event = models.ForeignKey(Event, on_delete=models.CASCADE, related_name="designs")
    tier = models.PositiveSmallIntegerField(choices=TIER_CHOICES)
    template_data = models.BinaryField()
    template_type = models.CharField(max_length=60, blank=True, default="")
    name_x_percent = models.FloatField(default=50.0)
    name_y_percent = models.FloatField(default=50.0)
    font_size = models.PositiveIntegerField(default=48)
    font_choice = models.CharField(max_length=40, default="serif")
    font_color = models.CharField(max_length=7, default="#0D0D0D")
    text_align = models.CharField(max_length=10, default="center")

    class Meta:
        unique_together = [("event", "tier")]
        ordering = ["tier"]

    def __str__(self):
        return f"{self.event_id} / {TIER_LABELS.get(self.tier, self.tier)}"


class UpdateCampaign(models.Model):
    """A plain "send an update" mail to a list of people (no certificate).

    Used for things like hackathon announcements: one subject, one message
    exactly as the organiser typed it, an optional poster/photos, and a
    recipient list imported from a file.
    """

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="update_campaigns",
    )
    subject = models.CharField(max_length=200)
    message = models.TextField(help_text="Sent to every recipient exactly as written.")
    created_at = models.DateTimeField(auto_now_add=True)
    auto_continue = models.BooleanField(
        default=False,
        help_text="Keep sending the pending people automatically when the daily Gmail limit allows.",
    )
    auto_status = models.CharField(max_length=200, blank=True, default="")
    daily_cap = models.PositiveIntegerField(default=0, help_text="0 = as fast as the Gmail limit allows.")
    # "Registration confirmations": one email per registered team, each with its own Team ID.
    kind = models.CharField(max_length=12, default="update", choices=[("update", "Update"), ("registration", "Registration")])
    sheet_url = models.CharField(max_length=500, blank=True, default="")
    id_prefix = models.CharField(max_length=20, blank=True, default="")
    next_number = models.PositiveIntegerField(default=1, help_text="The number the next new team gets.")
    team_col = models.CharField(max_length=120, blank=True, default="", help_text="Heading of the team name column. Blank = find it automatically.")
    email_col = models.CharField(max_length=120, blank=True, default="")
    columns_note = models.CharField(max_length=300, blank=True, default="")
    start_from = models.PositiveIntegerField(default=1, help_text="Registrations before this number in the sheet are ignored (already emailed by hand).")
    auto_sync = models.BooleanField(default=False, help_text="Check the sheet by itself and email new teams.")
    sync_status = models.CharField(max_length=200, blank=True, default="")

    def __str__(self):
        return self.subject

    @property
    def total(self):
        return self.recipients.count()

    @property
    def sent_count(self):
        return self.recipients.filter(status="sent").count()

    @property
    def failed_count(self):
        return self.recipients.filter(status="failed").count()

    @property
    def pending_count(self):
        return self.recipients.filter(status__in=["pending", "sending"]).count()


class UpdateRecipient(models.Model):
    STATUS_CHOICES = [
        ("pending", "Pending"),
        ("sending", "Sending"),
        ("sent", "Sent"),
        ("failed", "Failed"),
    ]

    campaign = models.ForeignKey(UpdateCampaign, on_delete=models.CASCADE, related_name="recipients")
    name = models.CharField(max_length=200)
    email = models.EmailField()
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="pending")
    error_message = models.CharField(max_length=300, blank=True)
    team_name = models.CharField(max_length=200, blank=True, default="")
    team_id = models.CharField(max_length=40, blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["id"]
        indexes = [models.Index(fields=["campaign", "status"], name="cert_updrec_camp_status_idx")]
        constraints = [
            models.UniqueConstraint(
                fields=["campaign", "team_id"], condition=~models.Q(team_id=""), name="cert_updrec_unique_team_id",
            )
        ]

    def __str__(self):
        return f"{self.name} <{self.email}>"


class ExternalUsage(models.Model):
    """Emails the organiser says they already sent from Gmail itself today.

    Certify can only count the mails it sent, but Gmail's daily limit counts
    every mail from the account. The organiser tells us how many went out
    elsewhere, and that number counts in the 24-hour window.
    """

    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="external_usage")
    count = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.owner} sent {self.count} outside Certify"


class UpdateAttachment(models.Model):
    """Optional poster / photo / file attached to every mail of a campaign.

    The bytes live in the database (not on disk) so they survive Render
    redeploys, which wipe the local filesystem.
    """

    campaign = models.ForeignKey(UpdateCampaign, on_delete=models.CASCADE, related_name="attachments")
    filename = models.CharField(max_length=255)
    content_type = models.CharField(max_length=100, default="application/octet-stream")
    data = models.BinaryField()
    size = models.PositiveIntegerField(default=0)

    def __str__(self):
        return self.filename


class SenderSetting(models.Model):
    """Per-user settings. `check_email` is the address that quietly gets a copy of every
    certificate / update batch, so the organiser can see the mail really arrived.
    No row = use the Google account's own address; a row with a blank address = switched off."""

    owner = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="sender_setting")
    check_email = models.EmailField(blank=True)
    check_disabled = models.BooleanField(default=False)      # True = no check copy is added at all
    recommend_chunks = models.BooleanField(default=True)     # the "send 50 at a time" advice for big lists

    def __str__(self):
        return f"{self.owner}: {self.check_email or 'account email'}"


class DeletedEntry(models.Model):
    """A person removed from a certificate list (`event`) or an update list (`campaign`).
    Kept here so a mistaken delete can be undone with "Re-add"."""

    event = models.ForeignKey(Event, null=True, blank=True, on_delete=models.CASCADE, related_name="deleted_entries")
    campaign = models.ForeignKey(UpdateCampaign, null=True, blank=True, on_delete=models.CASCADE, related_name="deleted_entries")
    name = models.CharField(max_length=200)
    email = models.EmailField()
    status = models.CharField(max_length=10, default="pending")
    error_message = models.CharField(max_length=300, blank=True)
    send_extra = models.BooleanField(default=False)
    team_name = models.CharField(max_length=200, blank=True, default="")
    team_id = models.CharField(max_length=40, blank=True, default="")
    deleted_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-deleted_at"]

    def __str__(self):
        return f"deleted: {self.name} <{self.email}>"
