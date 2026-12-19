from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("certificates", "0014_tiers")]

    operations = [
        migrations.AlterField(model_name="event", name="font_color", field=models.CharField(default="#0D0D0D", max_length=7)),
        migrations.AlterField(model_name="eventdesign", name="font_color", field=models.CharField(default="#0D0D0D", max_length=7)),
    ]
