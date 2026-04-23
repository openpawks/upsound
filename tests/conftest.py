import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    keys = [
        "API_TOKEN",
        "TELEGRAM_BOT_TOKEN",
        "BOT_TOKEN",
        "TELEGRAM_ADMIN_ID",
        "TELEGRAM_ADMIN_IDS",
        "YANDEX_MUSIC_ACCESS_TOKEN",
        "YANDEX_MUSIC_REFRESH_TOKEN",
        "YANDEX_MUSIC_TOKEN_EXPIRES_AT",
        "YANDEX_MUSIC_TOKEN",
        "YM_TOKEN",
    ]
    for key in keys:
        monkeypatch.delenv(key, raising=False)
    yield
    for key in keys:
        if key in os.environ:
            del os.environ[key]
