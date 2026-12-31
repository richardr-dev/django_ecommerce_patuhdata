"""Turn off two-step sign-in for one account whose phone and recovery codes are both lost. Run on the server only:
the next sign-in asks a platform admin to set it up again."""
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from apps.shops import two_factor


class Command(BaseCommand):
    help = "Turn off two-step sign-in for one account that lost its phone and recovery codes"

    def add_arguments(self, parser):
        parser.add_argument("username")

    def handle(self, *args, username, **options):
        user = get_user_model().objects.filter(username=username).first()
        if user is None:
            raise CommandError("No account with that username.")
        two_factor.turn_off(user)
        self.stdout.write("Two-step sign-in is off for this account.")
