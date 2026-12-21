from django.db import migrations
from django.db.models import Count
from django.db.models.functions import Upper


def refuse_duplicates(apps, schema_editor):
    User = apps.get_model("auth", "User")
    duplicates = (
        User.objects.filter(is_active=True)
        .exclude(email="")
        .annotate(key=Upper("email"))
        .values("key")
        .annotate(total=Count("pk"))
        .filter(total__gt=1)
        .count()
    )
    if duplicates:
        raise RuntimeError(
            f"{duplicates} email address(es) are used by more than one active account. "
            "Deactivate or change the duplicates, then run migrate again."
        )


class Migration(migrations.Migration):

    dependencies = [
        ("statements", "0008_email_confirmation_pending"),
        ("auth", "0012_alter_user_first_name_max_length"),
    ]

    operations = [
        migrations.RunPython(refuse_duplicates, migrations.RunPython.noop),
        # UPPER() matches the expression Django generates for email__iexact.
        migrations.RunSQL(
            sql=(
                "CREATE UNIQUE INDEX statements_unique_active_email "
                "ON auth_user (UPPER(email)) WHERE is_active AND email <> ''"
            ),
            reverse_sql="DROP INDEX statements_unique_active_email",
        ),
    ]
