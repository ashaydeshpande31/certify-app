from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('certificates', '0013_daily_drip'),
    ]

    operations = [
        migrations.AddField(
            model_name='event',
            name='multi_design',
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name='student',
            name='tier',
            field=models.PositiveSmallIntegerField(
                choices=[(0, 'Participant'), (1, '1st place'), (2, '2nd place'), (3, '3rd place')],
                default=0,
                help_text='0 = participant, 1/2/3 = place.',
            ),
        ),
        migrations.CreateModel(
            name='EventDesign',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('tier', models.PositiveSmallIntegerField(
                    choices=[(0, 'Participant'), (1, '1st place'), (2, '2nd place'), (3, '3rd place')])),
                ('template_data', models.BinaryField()),
                ('template_type', models.CharField(blank=True, default='', max_length=60)),
                ('name_x_percent', models.FloatField(default=50.0)),
                ('name_y_percent', models.FloatField(default=50.0)),
                ('font_size', models.PositiveIntegerField(default=48)),
                ('font_choice', models.CharField(default='serif', max_length=40)),
                ('font_color', models.CharField(default='#1B2A4A', max_length=7)),
                ('text_align', models.CharField(default='center', max_length=10)),
                ('event', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='designs', to='certificates.event')),
            ],
            options={
                'ordering': ['tier'],
                'unique_together': {('event', 'tier')},
            },
        ),
    ]
