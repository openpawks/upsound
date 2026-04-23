from types import SimpleNamespace

import pytest

import main


class FakeTeleBot:
    def __init__(self, token):
        self.token = token
        self.command_handlers = {}
        self.text_handler = None
        self.replies = []
        self.sent_messages = []

    def message_handler(self, commands=None, content_types=None):
        def decorator(func):
            if commands:
                for cmd in commands:
                    self.command_handlers[cmd] = func
            if content_types and "text" in content_types:
                self.text_handler = func
            return func

        return decorator

    def reply_to(self, message, text):
        self.replies.append((message, text))

    def send_message(self, chat_id, text):
        self.sent_messages.append((chat_id, text))

    def infinity_polling(self, skip_pending=True):
        return None


class InstantThread:
    def __init__(self, target, daemon):
        self.target = target
        self.daemon = daemon

    def start(self):
        self.target()


class FakeAuthManager:
    last_instance = None

    def __init__(self, *_args, **_kwargs):
        self.saved_tokens = []
        self.invalidated = False
        self.verify_called = False
        self.raise_auth = False
        self.raise_yandex = False
        self.result_map = {}
        FakeAuthManager.last_instance = self

    @staticmethod
    def _compute_expires_at(expires_in):
        return 111 if expires_in else None

    def save_tokens(self, tokens):
        self.saved_tokens.append(tokens)

    def invalidate_client(self):
        self.invalidated = True

    def verify_on_startup(self):
        self.verify_called = True

    def call_with_retry(self, operation):
        if self.raise_auth:
            raise main.YandexAuthRequiredError()
        if self.raise_yandex:
            raise main.YandexMusicError("api")
        fake_track = SimpleNamespace(
            title="T",
            artists=[SimpleNamespace(name="A")],
            duration_ms=65_000,
        )
        return operation(SimpleNamespace(tracks=lambda spec: self.result_map.get(spec, [fake_track])))


def _msg(text="", user_id=1, chat_id=9, with_user=True):
    from_user = SimpleNamespace(id=user_id) if with_user else None
    return SimpleNamespace(text=text, from_user=from_user, chat=SimpleNamespace(id=chat_id))


def _setup_bot(monkeypatch, admin_ids="1"):
    monkeypatch.setenv("API_TOKEN", "tg-token")
    monkeypatch.setenv("TELEGRAM_ADMIN_ID", admin_ids)
    monkeypatch.setattr(main.telebot, "TeleBot", FakeTeleBot)
    monkeypatch.setattr(main, "YandexAuthManager", FakeAuthManager)
    return main.create_bot(), FakeAuthManager.last_instance


def test_create_bot_registers_handlers_and_start(monkeypatch):
    bot, auth = _setup_bot(monkeypatch)
    assert auth.verify_called
    assert {"start", "help", "ym_auth"} <= set(bot.command_handlers)

    bot.command_handlers["start"](_msg("/start"))
    assert "Отправьте ссылку" in bot.replies[-1][1]

    bot.command_handlers["help"](_msg("/help"))
    assert "Первый вход" in bot.replies[-1][1]


def test_text_handler_no_text_and_no_link(monkeypatch):
    bot, _ = _setup_bot(monkeypatch)
    bot.text_handler(_msg(text=""))
    assert bot.replies == []

    bot.text_handler(_msg(text="привет"))
    assert "Не найдена ссылка" in bot.replies[-1][1]


def test_text_handler_success_and_track_not_found(monkeypatch):
    bot, auth = _setup_bot(monkeypatch)
    auth.result_map["34:12"] = [SimpleNamespace(title="S", artists=[SimpleNamespace(name="B")], duration_ms=70_000)]

    bot.text_handler(_msg(text="https://music.yandex.ru/album/12/track/34"))
    assert "Название: S" in bot.replies[-1][1]

    auth.result_map["99"] = []
    bot.text_handler(_msg(text="https://music.yandex.ru/track/99"))
    assert "не найден" in bot.replies[-1][1]


def test_text_handler_auth_and_api_errors(monkeypatch):
    bot, auth = _setup_bot(monkeypatch)
    auth.raise_auth = True
    bot.text_handler(_msg(text="https://music.yandex.ru/track/1"))
    assert "не подключена" in bot.replies[-1][1]

    auth.raise_auth = False
    auth.raise_yandex = True
    bot.text_handler(_msg(text="https://music.yandex.ru/track/2"))
    assert "Не удалось получить данные трека" in bot.replies[-1][1]


def test_text_handler_unexpected_error(monkeypatch):
    bot, _ = _setup_bot(monkeypatch)

    class BrokenParser:
        @staticmethod
        def parse_track_specs(_):
            return ["1"]

    class BrokenService:
        def __init__(self, *_):
            pass

        def get_track_details(self, _):
            raise RuntimeError("boom")

    monkeypatch.setattr(main, "TrackLinkParser", BrokenParser)
    monkeypatch.setattr(main, "TrackService", BrokenService)
    bot = main.create_bot()
    bot.text_handler(_msg(text="https://music.yandex.ru/track/1"))
    assert "Сбой: boom" in bot.replies[-1][1]


def test_auth_command_non_admin(monkeypatch):
    bot, _ = _setup_bot(monkeypatch, admin_ids="10")
    bot.command_handlers["ym_auth"](_msg("/ym_auth", user_id=1))
    assert "только для администратора" in bot.replies[-1][1]


def test_auth_command_client_without_device_auth(monkeypatch):
    bot, _ = _setup_bot(monkeypatch)
    monkeypatch.setattr(main.threading, "Thread", InstantThread)

    class NoDeviceClient:
        pass

    monkeypatch.setattr(main, "Client", NoDeviceClient)
    bot.command_handlers["ym_auth"](_msg("/ym_auth", user_id=1))
    assert "Запрашиваю код устройства" in bot.replies[-1][1]
    assert "без device_auth" in bot.sent_messages[-1][1]


def test_auth_command_success(monkeypatch):
    bot, auth = _setup_bot(monkeypatch)
    monkeypatch.setattr(main.threading, "Thread", InstantThread)

    class DeviceClient:
        def device_auth(self, on_code):
            on_code(SimpleNamespace(verification_url="https://oauth", user_code="ABCD"))
            return SimpleNamespace(access_token="a", refresh_token="r", expires_in=10)

    monkeypatch.setattr(main, "Client", DeviceClient)
    bot.command_handlers["ym_auth"](_msg("/ym_auth", user_id=1))
    assert any("Код: ABCD" in text for _, text in bot.sent_messages)
    assert any("Готово: токены получены" in text for _, text in bot.sent_messages)
    assert auth.saved_tokens and auth.saved_tokens[0].access_token == "a"
    assert auth.invalidated


def test_auth_command_device_auth_error(monkeypatch):
    bot, _ = _setup_bot(monkeypatch)
    monkeypatch.setattr(main.threading, "Thread", InstantThread)

    class DeviceClient:
        def device_auth(self, on_code=None):
            raise main.DeviceAuthError("denied")

    monkeypatch.setattr(main, "Client", DeviceClient)
    bot.command_handlers["ym_auth"](_msg("/ym_auth", user_id=1))
    assert "Ошибка device auth" in bot.sent_messages[-1][1]


def test_auth_command_generic_error_and_missing_user(monkeypatch):
    bot, _ = _setup_bot(monkeypatch)
    monkeypatch.setattr(main.threading, "Thread", InstantThread)

    class DeviceClient:
        def device_auth(self, on_code=None):
            raise RuntimeError("oops")

    monkeypatch.setattr(main, "Client", DeviceClient)
    bot.command_handlers["ym_auth"](_msg("/ym_auth", user_id=1))
    assert "Неожиданная ошибка: oops" in bot.sent_messages[-1][1]

    # from_user = None must fail admin check
    bot.command_handlers["ym_auth"](_msg("/ym_auth", with_user=False))
    assert "только для администратора" in bot.replies[-1][1]
