from django.contrib.auth import get_user_model
from django.core import signing
from django.utils.crypto import constant_time_compare, salted_hmac


RECOVERY_SALT = "ledger.admin_recovery"
RECOVERY_MAX_AGE = 15 * 60


def password_reset_version(user):
    return salted_hmac("ledger.password_reset", f"{user.pk}:{user.password}", algorithm="sha256").hexdigest()


def issue_admin_recovery(user):
    return signing.dumps({"user": user.pk, "version": password_reset_version(user)}, salt=RECOVERY_SALT)


def recoverable_admin(token):
    try:
        proof = signing.loads(token, salt=RECOVERY_SALT, max_age=RECOVERY_MAX_AGE)
    except signing.BadSignature:
        return None

    admin = get_user_model().objects.filter(pk=proof["user"], is_staff=True, is_active=True).first()
    if admin and constant_time_compare(proof["version"], password_reset_version(admin)):
        return admin
    return None
