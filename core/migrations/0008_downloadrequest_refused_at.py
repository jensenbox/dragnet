from django.db import migrations, models

# A fake whose clip was large enough to be taken for a film before the Plex server
# compared the clip with the whole download. It is not on Plex.
MISTAKEN_FOR_A_FILM = 110203872


def correct_the_mistake(apps, schema_editor):
    apps.get_model("core", "DownloadRequest").objects.filter(
        putio_transfer_id=MISTAKEN_FOR_A_FILM
    ).exclude(ready_at=None).update(refused_at=models.F("ready_at"), ready_at=None)


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0007_plex_sync"),
    ]

    operations = [
        migrations.AddField(
            model_name="downloadrequest",
            name="refused_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.RunPython(correct_the_mistake, migrations.RunPython.noop),
    ]
