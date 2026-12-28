from django.core.management.base import BaseCommand
from django.db.models import Case, Value, When

from statements.models import BankStatement
from statements.usage import file_sha256


class Command(BaseCommand):
    help = (
        'Stores the checksum of statements uploaded before duplicates were recognized. '
        'Run once after the update, in a container that has the media volume.'
    )

    def handle(self, *args, **options):
        hashed = duplicates = missing = 0
        # Of several copies the best one is recognized later: a completed one,
        # and of those the oldest.
        statements = BankStatement.objects.filter(file_sha256__isnull=True).order_by(
            Case(When(processing_status='completed', then=Value(0)), default=Value(1)), 'pk'
        )
        for statement in statements:
            try:
                with statement.file.open('rb') as stored_file:
                    digest = file_sha256(stored_file)
            except (OSError, ValueError):
                missing += 1
                continue
            if BankStatement.objects.filter(user=statement.user_id, file_sha256=digest).exists():
                duplicates += 1
                continue
            BankStatement.objects.filter(pk=statement.pk).update(file_sha256=digest)
            hashed += 1
        self.stdout.write(self.style.SUCCESS(
            f'{hashed} statement(s) updated, {duplicates} existing duplicate(s) left as they are, '
            f'{missing} without a readable file.'
        ))
