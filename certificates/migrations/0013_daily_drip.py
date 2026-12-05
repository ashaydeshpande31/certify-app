from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('certificates', '0012_font_choice'),
    ]

    operations = [
        migrations.AddField(
            model_name='event',
            name='auto_continue',
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name='event',
            name='daily_cap',
            field=models.PositiveIntegerField(default=0, help_text='0 = as fast as the Gmail limit allows.'),
        ),
        migrations.AddField(
            model_name='event',
            name='auto_status',
            field=models.CharField(blank=True, default='', max_length=200),
        ),
        migrations.AddField(
            model_name='updatecampaign',
            name='daily_cap',
            field=models.PositiveIntegerField(default=0, help_text='0 = as fast as the Gmail limit allows.'),
        ),
    ]
