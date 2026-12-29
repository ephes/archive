import tempfile
from copy import deepcopy
from pathlib import Path

from config.settings.base import *  # noqa: F403

DEBUG = True
SECRET_KEY = "test-secret-key"
ALLOWED_HOSTS = ["testserver", "localhost", "127.0.0.1"]
CSRF_TRUSTED_ORIGINS = ["http://testserver"]
ARCHIVE_API_TOKEN = "test-api-token"
# A test whose fake misses the call site must fail, not reach a real service or send a real key.
ARCHIVE_SUMMARY_API_KEY = ""
ARCHIVE_TRANSCRIPTION_API_KEY = ""
ARCHIVE_ARTICLE_AUDIO_API_KEY = ""
ARCHIVE_SUMMARY_API_BASE = "http://api.invalid/v1"
ARCHIVE_TRANSCRIPTION_API_BASE = "http://api.invalid/v1"
ARCHIVE_ARTICLE_AUDIO_API_BASE = "http://api.invalid/v1"
# Slow hashing protects real passwords; here it only cost time in every test with a user.
PASSWORD_HASHERS = [
    "django.contrib.auth.hashers.MD5PasswordHasher",
    "django.contrib.auth.hashers.PBKDF2PasswordHasher",
]
MIDDLEWARE = [  # noqa: F405
    middleware
    for middleware in MIDDLEWARE  # noqa: F405
    if middleware != "whitenoise.middleware.WhiteNoiseMiddleware"
]
STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    },
    "archive_media": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
        "OPTIONS": {
            "location": str(Path(tempfile.gettempdir()) / "archive-test-media"),
        },
    },
    "staticfiles": {
        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
    },
}

# Independent alias for runtime routing/transaction regression tests.
DATABASES["secondary"] = deepcopy(DATABASES["default"])  # noqa: F405
DATABASES["secondary"]["NAME"] = ":memory:"  # noqa: F405
