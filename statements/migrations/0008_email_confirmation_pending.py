from django.db import migrations, models


def mark_unconfirmed_registrations(apps, schema_editor):
    """Inactive users are only pending if they registered and never confirmed."""
    User = apps.get_model("auth", "User")
    AuditEvent = apps.get_model("statements", "AuditEvent")
    UserSecuritySettings = apps.get_model("statements", "UserSecuritySettings")
    events = AuditEvent.objects.filter(actor__isnull=False)
    registered = events.filter(event_type="auth.registration.created").values("actor")
    confirmed = events.filter(event_type="auth.registration.confirmed").values("actor")
    for user in User.objects.filter(is_active=False, pk__in=registered).exclude(pk__in=confirmed):
        UserSecuritySettings.objects.update_or_create(
            user=user, defaults={"email_confirmation_pending": True}
        )


class Migration(migrations.Migration):

    dependencies = [("statements", "0007_usersecuritysettings_last_totp_counter")]

    operations = [
        migrations.AddField(
            model_name="usersecuritysettings",
            name="email_confirmation_pending",
            field=models.BooleanField(default=False),
        ),
        migrations.RunPython(mark_unconfirmed_registrations, migrations.RunPython.noop),
    ]
