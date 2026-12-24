import json

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from ledger.invitations import new_link, registration_path
from ledger.models import Person, Seat


class Command(BaseCommand):
    help = "Issue short-lived one-use registration invitation links for the site owner."

    def add_arguments(self, parser):
        parser.add_argument("--count", type=int, default=5)

    @transaction.atomic
    def handle(self, *args, **options):
        count = options["count"]
        actor = Person.objects.filter(username=Person.SITE_OWNER_USERNAME, role="manager", is_active=True).first()
        if not actor or not Seat.objects.filter(holder=actor).exists() or not 1 <= count <= 10:
            raise CommandError("Current site owner and a count from 1 to 10 are required.")
        if not settings.ZHIZHI_PUBLIC_HOST or settings.ZHIZHI_PUBLIC_HOST not in settings.ALLOWED_HOSTS or settings.PREVIEW:
            raise CommandError("Issue delivery links on the formal site.")
        rows = []
        for _ in range(count):
            item, code = new_link(actor)
            rows.append({"url": "https://" + settings.ZHIZHI_PUBLIC_HOST + registration_path(code), "expires": item.expires.isoformat()})
        self.stdout.write(json.dumps(rows))
