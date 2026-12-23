from django.conf import settings


def login_rules(request) -> dict[str, bool]:
    return {"MFA_REQUIRED": settings.MFA_REQUIRED, "GOOGLE_LOGIN_ONLY": settings.GOOGLE_LOGIN_ONLY}
