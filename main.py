"""Telegram-бот: ссылка на трек Яндекс.Музыки -> метаданные трека."""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, TypeVar

import requests
import telebot
from dotenv import load_dotenv
from yandex_music import Client
from yandex_music.exceptions import DeviceAuthError, YandexMusicError

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger(__name__)

T = TypeVar("T")

ENV_PATH = Path(__file__).resolve().parent / ".env"
ENV_TELEGRAM_KEYS = ("API_TOKEN", "TELEGRAM_BOT_TOKEN", "BOT_TOKEN")
ENV_ADMIN_KEYS = ("TELEGRAM_ADMIN_ID", "TELEGRAM_ADMIN_IDS")
ENV_ACCESS_TOKEN = "YANDEX_MUSIC_ACCESS_TOKEN"
ENV_REFRESH_TOKEN = "YANDEX_MUSIC_REFRESH_TOKEN"
ENV_EXPIRES_AT = "YANDEX_MUSIC_TOKEN_EXPIRES_AT"
ENV_LEGACY_ACCESS_KEYS = ("YANDEX_MUSIC_TOKEN", "YM_TOKEN")

YANDEX_TRACK_WITH_ALBUM_PATTERN = re.compile(
    r"https?://music\.yandex\.(?:ru|com|kz|by)/album/(\d+)/track/(\d+)",
    re.IGNORECASE,
)
YANDEX_TRACK_ONLY_PATTERN = re.compile(
    r"https?://music\.yandex\.(?:ru|com|kz|by)/track/(\d+)(?:\?|$|/)",
    re.IGNORECASE,
)

OAUTH_TOKEN_URL = "https://oauth.yandex.ru/token"
OAUTH_CLIENT_ID = "23cabbbdc6cd418abb4b39c32c41195d"
OAUTH_CLIENT_SECRET = "53bc75238f0c4d08a118e51fe9203300"
OAUTH_EXPIRY_SAFETY_SECONDS = 120
HTTP_TIMEOUT_SECONDS = 60


class YandexAuthRequiredError(Exception):
    """Требуется авторизация через /ym_auth."""


@dataclass(frozen=True)
class OAuthTokens:
    access_token: str
    refresh_token: str
    expires_at: Optional[int]


class EnvStore:
    """Утилиты для безопасного чтения и обновления .env."""

    @staticmethod
    def _escape_env_value(value: str) -> str:
        escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
        return f'"{escaped}"'

    @staticmethod
    def _parse_key(line: str) -> Optional[str]:
        match = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)=", line)
        return match.group(1) if match else None

    def upsert(self, path: Path, updates: dict[str, str]) -> None:
        keys = set(updates)
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        seen: set[str] = set()
        output: list[str] = []

        for line in lines:
            key = self._parse_key(line)
            if key and key in keys:
                output.append(f"{key}={self._escape_env_value(updates[key])}")
                seen.add(key)
            else:
                output.append(line)

        for key, value in updates.items():
            if key not in seen:
                output.append(f"{key}={self._escape_env_value(value)}")

        path.write_text("\n".join(output) + "\n", encoding="utf-8")

    def remove_keys(self, path: Path, keys: set[str]) -> None:
        if not path.exists():
            return
        output: list[str] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            key = self._parse_key(line)
            if key and key in keys:
                continue
            output.append(line)
        path.write_text("\n".join(output) + "\n", encoding="utf-8")


class YandexAuthManager:
    """Управление access/refresh токенами и клиентом yandex-music."""

    def __init__(self, env_path: Path, env_store: EnvStore) -> None:
        self._env_path = env_path
        self._env_store = env_store
        self._lock = threading.Lock()
        self._http = requests.Session()
        self._client: Optional[Client] = None

    def _read_access_token(self) -> Optional[str]:
        for key in (ENV_ACCESS_TOKEN, *ENV_LEGACY_ACCESS_KEYS):
            value = os.getenv(key)
            if value:
                return value
        return None

    @staticmethod
    def _read_refresh_token() -> Optional[str]:
        value = os.getenv(ENV_REFRESH_TOKEN)
        return value if value else None

    @staticmethod
    def _read_expires_at() -> Optional[int]:
        value = os.getenv(ENV_EXPIRES_AT)
        if not value:
            return None
        try:
            return int(value)
        except ValueError:
            return None

    @staticmethod
    def _compute_expires_at(expires_in: object) -> Optional[int]:
        if expires_in is None:
            return None
        try:
            return int(time.time()) + int(expires_in) - OAUTH_EXPIRY_SAFETY_SECONDS
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _is_token_error(exc: BaseException) -> bool:
        text = str(exc).lower()
        return any(
            needle in text
            for needle in (
                "401",
                "403",
                "unauthorized",
                "invalid_token",
                "expired",
                "истёк",
                "oauth",
            )
        )

    def _apply_to_process(self, tokens: OAuthTokens) -> None:
        os.environ[ENV_ACCESS_TOKEN] = tokens.access_token
        os.environ[ENV_REFRESH_TOKEN] = tokens.refresh_token
        if tokens.expires_at is None:
            os.environ.pop(ENV_EXPIRES_AT, None)
        else:
            os.environ[ENV_EXPIRES_AT] = str(tokens.expires_at)

    def save_tokens(self, tokens: OAuthTokens) -> None:
        updates = {
            ENV_ACCESS_TOKEN: tokens.access_token,
            ENV_REFRESH_TOKEN: tokens.refresh_token,
        }
        if tokens.expires_at is None:
            self._env_store.remove_keys(self._env_path, {ENV_EXPIRES_AT})
            os.environ.pop(ENV_EXPIRES_AT, None)
        else:
            updates[ENV_EXPIRES_AT] = str(tokens.expires_at)
        self._env_store.upsert(self._env_path, updates)
        self._apply_to_process(tokens)
        logger.info("Токены Яндекс.Музыки записаны в .env")

    def invalidate_client(self) -> None:
        self._client = None

    def _refresh_via_oauth(self, refresh_token: str) -> OAuthTokens:
        response = self._http.post(
            OAUTH_TOKEN_URL,
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": OAUTH_CLIENT_ID,
                "client_secret": OAUTH_CLIENT_SECRET,
            },
            timeout=HTTP_TIMEOUT_SECONDS,
        )
        try:
            payload = response.json()
        except Exception as exc:
            raise YandexMusicError(f"OAuth refresh вернул не JSON: {exc}") from exc

        if response.status_code != 200 or "error" in payload:
            raise YandexMusicError(f"OAuth refresh error: {payload}")

        access_token = payload.get("access_token")
        if not access_token:
            raise YandexMusicError("OAuth refresh не вернул access_token")

        return OAuthTokens(
            access_token=access_token,
            refresh_token=payload.get("refresh_token") or refresh_token,
            expires_at=self._compute_expires_at(payload.get("expires_in")),
        )

    def try_refresh_tokens(self) -> bool:
        refresh_token = self._read_refresh_token()
        if not refresh_token:
            return False
        try:
            tokens = self._refresh_via_oauth(refresh_token)
        except (requests.RequestException, YandexMusicError) as exc:
            logger.warning("Не удалось обновить refresh-токен: %s", exc)
            return False
        self.save_tokens(tokens)
        self.invalidate_client()
        return True

    def _maybe_refresh_by_expiry(self) -> None:
        expires_at = self._read_expires_at()
        if expires_at is None or time.time() < expires_at:
            return
        logger.info("Access-токен истёк по времени, пробую refresh...")
        if not self.try_refresh_tokens():
            logger.warning("Refresh не удался, может понадобиться /ym_auth")

    def _create_initialized_client(self) -> Client:
        self._maybe_refresh_by_expiry()
        access_token = self._read_access_token()
        if not access_token:
            raise YandexAuthRequiredError

        try:
            return Client(access_token).init()
        except YandexMusicError as exc:
            if self._read_refresh_token() and self._is_token_error(exc):
                logger.info("init() не прошел, пробую refresh и повтор...")
                if self.try_refresh_tokens():
                    renewed_token = self._read_access_token()
                    if renewed_token:
                        return Client(renewed_token).init()
            raise

    def _get_client(self) -> Client:
        if self._client is None:
            self._client = self._create_initialized_client()
        return self._client

    def call_with_retry(self, func: Callable[[Client], T]) -> T:
        with self._lock:
            for attempt in range(2):
                try:
                    return func(self._get_client())
                except YandexAuthRequiredError:
                    raise
                except YandexMusicError as exc:
                    if attempt == 0 and self._is_token_error(exc) and self.try_refresh_tokens():
                        self.invalidate_client()
                        continue
                    raise
        raise RuntimeError("Непредвиденное состояние call_with_retry()")  # pragma: no cover

    def verify_on_startup(self) -> None:
        if not self._read_access_token():
            logger.info("Яндекс.Музыка: токен не задан. Админ может выполнить /ym_auth.")
            return
        try:
            with self._lock:
                self.invalidate_client()
                self._get_client()
            logger.info("Яндекс.Музыка: токен рабочий, проверка при старте пройдена.")
        except YandexAuthRequiredError:
            logger.info("Яндекс.Музыка: нет access-токена.")
        except YandexMusicError as exc:
            logger.warning("Яндекс.Музыка: проверка при старте не удалась: %s", exc)


class TrackLinkParser:
    """Парсинг ссылок Яндекс.Музыки из пользовательского текста."""

    @staticmethod
    def parse_track_specs(text: str) -> list[str]:
        specs: list[str] = []
        for match in YANDEX_TRACK_WITH_ALBUM_PATTERN.finditer(text):
            album_id, track_id = match.group(1), match.group(2)
            specs.append(f"{track_id}:{album_id}")
        for match in YANDEX_TRACK_ONLY_PATTERN.finditer(text):
            specs.append(match.group(1))
        return specs


class TrackFormatter:
    """Форматирование ответа с метаданными трека."""

    @staticmethod
    def _format_duration(duration_ms: Optional[int]) -> str:
        if not duration_ms or duration_ms <= 0:
            return "неизвестно"
        total_sec = duration_ms // 1000
        minutes, seconds = divmod(total_sec, 60)
        if minutes >= 60:
            hours, minutes = divmod(minutes, 60)
            return f"{hours}:{minutes:02d}:{seconds:02d}"
        return f"{minutes}:{seconds:02d}"

    @classmethod
    def format_track(cls, track) -> str:
        title = track.title or "—"
        artists = track.artists or []
        authors = ", ".join(a.name for a in artists if getattr(a, "name", None)) or "—"
        duration = cls._format_duration(getattr(track, "duration_ms", None))
        return (
            f"Название: {title}\n"
            f"Исполнитель(и): {authors}\n"
            f"Длительность: {duration}"
        )


class TrackService:
    def __init__(self, auth_manager: YandexAuthManager) -> None:
        self._auth_manager = auth_manager

    def get_track_details(self, track_spec: str) -> str:
        def operation(client: Client) -> str:
            tracks = client.tracks(track_spec)
            if not tracks or tracks[0] is None:
                return "По этой ссылке трек не найден."
            return TrackFormatter.format_track(tracks[0])

        return self._auth_manager.call_with_retry(operation)


def _load_telegram_token() -> str:
    for key in ENV_TELEGRAM_KEYS:
        token = os.getenv(key)
        if token:
            return token
    raise SystemExit("Укажите API_TOKEN, TELEGRAM_BOT_TOKEN или BOT_TOKEN в .env")


def _load_admin_ids() -> set[int]:
    raw = ""
    for key in ENV_ADMIN_KEYS:
        value = os.getenv(key)
        if value:
            raw = value
            break
    return {int(item) for item in re.split(r"[\s,;]+", raw.strip()) if item.isdigit()}


def _is_admin(user_id: Optional[int], admin_ids: set[int]) -> bool:
    return user_id is not None and user_id in admin_ids


def create_bot() -> telebot.TeleBot:
    token = _load_telegram_token()
    bot = telebot.TeleBot(token)
    env_store = EnvStore()
    auth_manager = YandexAuthManager(ENV_PATH, env_store)
    track_service = TrackService(auth_manager)
    parser = TrackLinkParser()
    admin_ids = _load_admin_ids()

    @bot.message_handler(commands=["start", "help"])
    def on_start(message: telebot.types.Message) -> None:
        bot.reply_to(
            message,
            "Отправьте ссылку на трек Яндекс.Музыки "
            "(например, music.yandex.ru/album/…/track/… или …/track/…).\n\n"
            "Первый вход: администратор выполняет /ym_auth "
            "(в .env нужен TELEGRAM_ADMIN_ID или TELEGRAM_ADMIN_IDS).",
        )

    @bot.message_handler(commands=["ym_auth"])
    def on_auth(message: telebot.types.Message) -> None:
        user_id = message.from_user.id if message.from_user else None
        if not _is_admin(user_id, admin_ids):
            bot.reply_to(
                message,
                "Команда только для администратора. Задайте TELEGRAM_ADMIN_ID в .env.",
            )
            return

        chat_id = message.chat.id

        def on_code(code) -> None:
            bot.send_message(
                chat_id,
                "Подтвердите вход в Яндекс:\n"
                f"Откройте: {code.verification_url}\n"
                f"Код: {code.user_code}",
            )

        def run_device_auth_flow() -> None:
            try:
                temp_client = Client()
                if not hasattr(temp_client, "device_auth"):
                    bot.send_message(
                        chat_id,
                        'Версия yandex-music без device_auth. Обновите пакет до новой версии.',
                    )
                    return

                oauth = temp_client.device_auth(on_code=on_code)
                tokens = OAuthTokens(
                    access_token=oauth.access_token,
                    refresh_token=oauth.refresh_token or "",
                    expires_at=YandexAuthManager._compute_expires_at(
                        getattr(oauth, "expires_in", None)
                    ),
                )
                auth_manager.save_tokens(tokens)
                auth_manager.invalidate_client()
                bot.send_message(chat_id, "Готово: токены получены и записаны в .env.")
            except DeviceAuthError as exc:
                bot.send_message(chat_id, f"Ошибка device auth: {exc}")
            except Exception as exc:
                logger.exception("Ошибка в device_auth")
                bot.send_message(chat_id, f"Неожиданная ошибка: {exc}")

        bot.reply_to(message, "Запрашиваю код устройства... Сейчас пришлю ссылку и код.")
        threading.Thread(target=run_device_auth_flow, daemon=True).start()

    @bot.message_handler(content_types=["text"])
    def on_text(message: telebot.types.Message) -> None:
        text = (message.text or "").strip()
        if not text:
            return

        track_specs = parser.parse_track_specs(text)
        if not track_specs:
            bot.reply_to(
                message,
                "Не найдена ссылка на трек Яндекс.Музыки. Пример:\n"
                "https://music.yandex.ru/album/123/track/456",
            )
            return

        try:
            lines = [track_service.get_track_details(spec) for spec in track_specs]
            bot.reply_to(message, "\n\n".join(lines))
        except YandexAuthRequiredError:
            bot.reply_to(
                message,
                "Яндекс.Музыка не подключена. Администратору нужно выполнить /ym_auth.",
            )
        except YandexMusicError as exc:
            logger.warning("Ошибка API Яндекс.Музыки: %s", exc)
            bot.reply_to(
                message,
                "Не удалось получить данные трека. "
                "Если токены устарели и refresh не помог, выполните /ym_auth.",
            )
        except Exception as exc:
            logger.exception("Неожиданная ошибка обработчика текста")
            bot.reply_to(message, f"Сбой: {exc}")

    auth_manager.verify_on_startup()
    return bot


def main() -> None:
    bot = create_bot()
    logger.info("Бот запущен, ожидание сообщений...")
    bot.infinity_polling(skip_pending=True)


if __name__ == "__main__":  # pragma: no cover
    main()
