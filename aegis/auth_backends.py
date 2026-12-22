"""Sign-in by username or email: finding the account, checking the password and the Django backend."""

from django.contrib.auth import get_user_model
from django.contrib.auth.backends import ModelBackend
from django.db.models import Q


def _match_rank(user, identifier):
    """Lower is better: a username match beats an email match, an exact match a case-insensitive one."""
    folded = identifier.casefold()
    if user.username == identifier:
        return 0
    if (user.username or "").casefold() == folded:
        return 1
    if user.email == identifier:
        return 2
    if (user.email or "").casefold() == folded:
        return 3
    # Matched by the database's own case rules (e.g. a MySQL collation that ignores accents).
    return 4


def sign_in_accounts():
    """The accounts the API sign-in chooses from: those not deleted (status 1)."""
    return get_user_model().objects.filter(status=1)


def find_sign_in_account(identifier, queryset=None):
    """The one account a sign-in name (username or email) refers to, or None.

    One person's username can equal another person's email (older accounts, or an email-shaped
    username). Picking a single account by a fixed preference, rather than refusing when two rows
    match, keeps both people able to sign in: the username wins, so the email's owner can still sign
    in with their own username.
    """
    if not isinstance(identifier, str):
        return None
    identifier = identifier.strip()
    if not identifier:
        return None
    if queryset is None:
        queryset = get_user_model()._default_manager.all()
    candidates = list(
        queryset.filter(Q(username__iexact=identifier) | Q(email__iexact=identifier)).order_by("pk")
    )
    if not candidates:
        return None
    return min(candidates, key=lambda user: (_match_rank(user, identifier), user.pk))


def check_sign_in(user, password):
    """The user if the password is theirs and the account may sign in, otherwise None.

    Hashes the password exactly once whatever the outcome, so an unknown or disabled account is
    refused in the same time as a wrong password and the timing does not reveal which accounts exist.
    """
    if user is None:
        get_user_model()().set_password(password or "")
        return None
    password_ok = user.check_password(password or "")
    is_active = getattr(user, "is_active", None)
    if password_ok and (is_active or is_active is None):
        return user
    return None


class EmailOrUsernameModelBackend(ModelBackend):
    """Authenticate against either the username field or the email field.

    This keeps Django admin and the site login consistent with GK's API login.
    """

    def authenticate(self, request, username=None, password=None, **kwargs):
        """The user signed in by username or email and password, or None if that fails."""
        UserModel = get_user_model()
        identifier = username if username is not None else kwargs.get(UserModel.USERNAME_FIELD)
        if identifier is None or password is None:
            return None
        # The same accounts as the API sign-in: an account set to Inactive or Deleted is refused here too.
        return check_sign_in(find_sign_in_account(identifier, sign_in_accounts()), password)
