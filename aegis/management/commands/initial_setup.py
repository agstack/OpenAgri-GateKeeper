# aegis/management/commands/initial_setup.py
"""Management command initial_setup: prepares the database, static files, services and admin accounts."""

import os

from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.db import connections
from django.db.utils import OperationalError
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.recorder import MigrationRecorder
from django.contrib.auth import get_user_model

from aegis.models import PermissionMaster, ServiceMaster, ServiceRole

# The OpenAgri services, their actions and the three standard roles. Created once in every database;
# platform admins' rights are derived from these rows, so without them no one can use anything.
SERVICES = [("FC", "Farm Calendar"), ("PDM", "Pest & Disease Management"), ("WD", "Weather Data"),
            ("IRM", "Irrigation Management"), ("RP", "Reporting")]
ACTIONS = ("view", "add", "edit", "delete")
ROLES = {"viewer": ["view"], "moderator": ["view", "add", "edit"], "admin": ["view", "add", "edit", "delete"]}


# Make sure migrations folder inside backend app contains an empty __init__.py file


class Command(BaseCommand):
    """Prepares a GateKeeper installation: database, cache tables, static files, services and accounts."""
    help = "Initial setup command"

    def check_migration_applied(self):
        """Check if migrations have been applied to the database."""
        try:
            recorder = MigrationRecorder(connections['default'])
            applied_migrations = recorder.applied_migrations()
            return len(applied_migrations) > 0
        except OperationalError:
            # Handle cases where the database isn't initialised yet
            self.stdout.write(self.style.WARNING('Database not initialised. No migrations applied yet.'))
            return False

    def check_pending_migrations(self):
        """True if a latest (leaf) migration is not applied yet; only the first database is checked."""
        for db_connection in connections.all():
            executor = MigrationExecutor(db_connection)
            targets = executor.loader.graph.leaf_nodes()
            recorder = MigrationRecorder(db_connection)
            applied = recorder.applied_migrations()

            unapplied = [migration for migration in targets if migration not in applied]

            return len(unapplied) > 0

    def seed_services(self):
        """Make sure every service, its actions and its roles exist (adds what is missing, changes nothing).

        Reads what is there once per table and creates what is missing in bulk; a new role gets its actions, an existing
        one is left as it is. Bulk inserts don't return ids on MySQL, so new rows are read back by their keys.
        """
        codes = [code for code, _ in SERVICES]
        names = dict(SERVICES)
        known = set(ServiceMaster.objects.filter(service_code__in=codes).values_list("service_code", flat=True))
        new_services = [ServiceMaster(service_code=code, service_name=name, status=1) for code, name in SERVICES
                        if code not in known]
        ServiceMaster.objects.bulk_create(new_services)
        services = {service.service_code: service for service in ServiceMaster.objects.filter(service_code__in=codes)}

        have = set(PermissionMaster.objects.filter(service__in=services.values()).values_list("service_id", "action"))
        PermissionMaster.objects.bulk_create([
            PermissionMaster(service=services[code], action=action, status=1)
            for code in codes for action in ACTIONS if (services[code].id, action) not in have
        ])
        perms = {(perm.service_id, perm.action): perm
                 for perm in PermissionMaster.objects.filter(service__in=services.values(), action__in=ACTIONS)}

        roles = ServiceRole.objects.filter(tenant__isnull=True, service__in=services.values())
        have_roles = set(roles.values_list("service_id", "role_code"))
        new_role_keys = {(services[code].id, role_code) for code in codes for role_code in ROLES
                         if (services[code].id, role_code) not in have_roles}
        ServiceRole.objects.bulk_create([
            ServiceRole(tenant=None, service=services[code], role_code=role_code, role_name=role_code.title(),
                        description=f"{role_code.title()} role for {names[code]}", status=1)
            for code in codes for role_code in ROLES if (services[code].id, role_code) in new_role_keys
        ])
        link = ServiceRole.permissions.through
        link.objects.bulk_create([
            link(servicerole_id=role.id, permissionmaster_id=perms[(role.service_id, action)].id)
            for role in roles.filter(role_code__in=list(ROLES)) if (role.service_id, role.role_code) in new_role_keys
            for action in ROLES[role.role_code]
        ])
        self.stdout.write(self.style.SUCCESS(
            f'Services: {len(SERVICES)} ({len(new_services)} created), actions and roles in place.'))

    def handle(self, *args, **options):
        """Migrates if needed, creates the cache tables, collects static files and seeds the services.

        Then creates the superuser (SUPERUSER_*) and, if configured, the service account (SERVICE_ACCOUNT_*) when they
        do not exist.
        """
        self.stdout.write(self.style.SUCCESS('Checking for migration changes...'))

        # Check if migrations are already applied
        if not self.check_migration_applied():
            self.stdout.write(self.style.WARNING('No migrations found. Running migrations...'))
            call_command('migrate')
        elif self.check_pending_migrations():
            self.stdout.write(self.style.SUCCESS('Pending migrations detected, running migrations...'))
            call_command('migrate')
        else:
            self.stdout.write(self.style.SUCCESS('Migrations already applied. Skipping migration step.'))


        # Database cache tables (e.g. the sign-in lockout counts); does nothing if they exist.
        self.stdout.write(self.style.SUCCESS('Ensuring cache tables exist...'))
        call_command('createcachetable')

        # Refresh collected assets on every startup so a persisted Docker
        # volume cannot keep stale files after an application update.
        self.stdout.write(self.style.SUCCESS('Collecting static files...'))
        call_command('collectstatic', '--noinput')

        self.seed_services()

        self.stdout.write(self.style.SUCCESS('Checking for superuser...'))
        user = get_user_model()

        superuser_username = os.getenv('SUPERUSER_USERNAME')
        superuser_email = os.getenv('SUPERUSER_EMAIL')
        superuser_password = os.getenv('SUPERUSER_PASSWORD')

        if not user.objects.filter(username=superuser_username).exists():
            self.stdout.write(self.style.WARNING('Superuser does not exist. Creating one...'))
            user.objects.create_superuser(
                username=superuser_username,
                email=superuser_email,
                password=superuser_password
            )
            self.stdout.write(self.style.SUCCESS('Superuser successfully created.'))
        else:
            self.stdout.write(self.style.SUCCESS('Superuser already exists.'))

        # Optional second account for the services (registering their endpoints, provisioning): with it,
        # the services never hold a person's password. Created once; a changed password is not applied.
        service_username = os.getenv('SERVICE_ACCOUNT_USERNAME')
        service_password = os.getenv('SERVICE_ACCOUNT_PASSWORD')
        # E-mail addresses are unique per account, so the service account gets a non-routable one of its own.
        service_email = os.getenv('SERVICE_ACCOUNT_EMAIL') or f'{service_username}@service.invalid'
        if service_username and service_password:
            if not user.objects.filter(username=service_username).exists():
                self.stdout.write(self.style.WARNING('Service account does not exist. Creating it...'))
                user.objects.create_superuser(username=service_username, email=service_email, password=service_password)
                self.stdout.write(self.style.SUCCESS('Service account successfully created.'))
            else:
                self.stdout.write(self.style.SUCCESS('Service account already exists.'))
