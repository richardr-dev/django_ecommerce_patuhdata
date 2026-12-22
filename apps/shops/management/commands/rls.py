"""``manage.py rls status|enable|ensure|disable|test``: row-level security between companies (apps/shops/rls.py)."""
from django.core.management.base import BaseCommand, CommandError

from apps.shops import rls


class Command(BaseCommand):
    help = "Row-level security between companies: status, enable, disable, test."

    def add_arguments(self, parser):
        parser.add_argument("action", choices=["status", "enable", "ensure", "disable", "test"])

    def handle(self, *args, action, **options):
        try:
            if action == "test":
                results = rls.self_test()
                for row in results:
                    self.stdout.write(f"{row['table']}: {'ok' if row['ok'] else 'FAILED ' + row['problem']}"
                        f"{'' if row['tried'] else ' (empty table)'}")
                if not all(row["ok"] for row in results):
                    raise CommandError("One company can reach another's rows.")
                return
            if action != "status":
                getattr(rls, action)()
        except rls.RowSecurityError as error:
            raise CommandError(str(error)) from error
        state = rls.status()
        for table in state["tables"]:
            self.stdout.write(f"{table.table}: {'protected' if table.protected else 'NOT protected'}")
        self.stdout.write(f"role {'ok' if state['role_ok'] else 'missing or too strong'}; RLS_ENABLED="
            f"{int(state['switched_on'])}; {state['unprotected']} other company tables without a policy")
