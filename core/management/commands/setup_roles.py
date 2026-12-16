from django.core.management.base import BaseCommand
from core.services.roles import sync_admin_roles


class Command(BaseCommand):
    help = "Create or update RBAC admin groups: Administrator, Event Manager, Check-in Staff."

    def handle(self, *args, **options):
        summary = sync_admin_roles()
        for role_name, perm_count in summary.items():
            self.stdout.write(self.style.SUCCESS(f"{role_name}: {perm_count} permissions synced"))
