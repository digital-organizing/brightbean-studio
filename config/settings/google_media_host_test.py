"""The test settings with GOOGLE_LOGIN_ONLY and MEDIA_HOST on.

Both decide at boot which apps, middleware and routes there are, so their tests
(tests/google_media_host/) need a run of their own:

    pytest --ds=config.settings.google_media_host_test tests/google_media_host
"""

import os

os.environ.setdefault("SECRET_KEY", "test-secret-key-not-for-production")
os.environ.setdefault("ENCRYPTION_KEY_SALT", "test-salt-not-for-production")
os.environ.update(
    GOOGLE_LOGIN_ONLY="true",
    GOOGLE_AUTH_CLIENT_ID="id",
    GOOGLE_AUTH_CLIENT_SECRET="secret",
    MFA_REQUIRED="false",
    STORAGE_BACKEND="local",
    APP_URL="https://studio.example.org",
    MEDIA_HOST="media.example.org",
)

from . import base  # noqa: E402
from .test import *  # noqa: E402, F403

ACCOUNT_EMAIL_VERIFICATION = base.ACCOUNT_EMAIL_VERIFICATION
ALLOWED_HOSTS = ["studio.example.org", *base.ALLOWED_HOSTS]
MEDIA_HOST = base.MEDIA_HOST
MEDIA_URL = base.MEDIA_URL
CSP_REPORT_ONLY = False
DATABASES["default"]["NAME"] = "brightbean_google_test"  # noqa: F405
