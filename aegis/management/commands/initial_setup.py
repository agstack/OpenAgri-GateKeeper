# aegis/management/commands/initial_setup.py

import os

from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.db import connections, connection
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

    def check_table_exists(self, table_name):
        """Check if a specific table exists (MySQL-specific)."""
        try:
            with connection.cursor() as cursor:
                cursor.execute(f"SHOW TABLES LIKE '{table_name}'")
                return cursor.fetchone() is not None
        except Exception as e:
            self.stdout.write(self.style.ERROR(f'Error checking table existence: {str(e)}'))
            return False

    def check_pending_migrations(self):
        for db_connection in connections.all():
            executor = MigrationExecutor(db_connection)
            targets = executor.loader.graph.leaf_nodes()
            recorder = MigrationRecorder(db_connection)
            applied = recorder.applied_migrations()

            unapplied = [migration for migration in targets if migration not in applied]

            return len(unapplied) > 0

    def seed_services(self):
        """Make sure every service, its actions and its roles exist (adds what is missing, changes nothing)."""
        created = 0
        for code, name in SERVICES:
            service, made = ServiceMaster.objects.get_or_create(service_code=code, defaults={"service_name": name, "status": 1})
            created += int(made)
            perms = {}
            for action in ACTIONS:
                perms[action], _ = PermissionMaster.objects.get_or_create(service=service, action=action, defaults={"status": 1})
            for role_code, actions in ROLES.items():
                role, role_made = ServiceRole.objects.get_or_create(
                    tenant=None, service=service, role_code=role_code,
                    defaults={"role_name": role_code.title(), "description": f"{role_code.title()} role for {name}", "status": 1})
                if role_made:
                    role.permissions.set([perms[a] for a in actions])
        self.stdout.write(self.style.SUCCESS(f'Services: {len(SERVICES)} ({created} created), actions and roles in place.'))

    def handle(self, *args, **options):
        self.stdout.write(self.style.SUCCESS('Checking for migration changes...'))

        # Check if migrations are already applied
        if not self.check_migration_applied():
            self.stdout.write(self.style.WARNING('No migrations found. Running migrations...'))
            call_command('makemigrations')
            call_command('migrate')
        elif self.check_pending_migrations():
            self.stdout.write(self.style.SUCCESS('Pending migrations detected, running migrations...'))
            call_command('migrate')
        else:
            self.stdout.write(self.style.SUCCESS('Migrations already applied. Skipping migration step.'))


        # Check if essential tables exist
        if not self.check_table_exists('auth_user'):
            self.stdout.write(self.style.WARNING('auth_user table not found. Running migrations...'))
            call_command('migrate')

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
