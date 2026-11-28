"""A tiny fixed demo world so a fresh stack has something to inspect.

Real worlds come from the seeded generator (lab/synth, milestone 30) through the test-control API
(`POST /control/seed`), which uses the same code. Every name is synthetic.
"""

from django.core.management.base import BaseCommand

from control.world import DEMO_WORLD, seed
from ledger.models import Party

DEMO_KEY = DEMO_WORLD["merchants"][0]["api_key"]


class Command(BaseCommand):
    help = "Seed a small synthetic demo world (only into an empty database)."

    def handle(self, *args, **options):
        if Party.objects.exists():
            self.stdout.write("database not empty; demo world not seeded")
            return
        seed(DEMO_WORLD)
        self.stdout.write(f"demo world seeded; merchant API key {DEMO_KEY}")
