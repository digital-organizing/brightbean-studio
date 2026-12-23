"""Collected only with the settings these tests are for (config/settings/google_media_host_test.py)."""

from django.conf import settings

if not settings.GOOGLE_LOGIN_ONLY:
    collect_ignore_glob = ["test_*.py"]
