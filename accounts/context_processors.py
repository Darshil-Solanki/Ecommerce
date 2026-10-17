from .services import is_email_verified


def account(request):
    """`email_unverified` lets the base template show a banner. It is a callable, so the
    database is only asked when the template reads it, and only once per request."""

    def email_unverified():
        if not request.user.is_authenticated:
            return False
        if not hasattr(request, "_email_verified"):
            request._email_verified = is_email_verified(request.user)
        return not request._email_verified

    return {"email_unverified": email_unverified}
