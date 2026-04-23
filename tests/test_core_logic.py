from pathlib import Path
from types import SimpleNamespace

import pytest

import main


def test_env_store_escape_and_parse_key():
    assert main.EnvStore._escape_env_value('a"b\\c\nd') == '"a\\"b\\\\c\\nd"'
    assert main.EnvStore._parse_key("KEY=value") == "KEY"
    assert main.EnvStore._parse_key("# comment") is None


def test_env_store_upsert_and_remove(tmp_path: Path):
    env = tmp_path / ".env"
    env.write_text("A=1\nB=2\n", encoding="utf-8")
    store = main.EnvStore()

    store.upsert(env, {"B": "new", "C": "3"})
    assert env.read_text(encoding="utf-8") == 'A=1\nB="new"\nC="3"\n'

    store.remove_keys(env, {"A"})
    assert env.read_text(encoding="utf-8") == 'B="new"\nC="3"\n'

    missing = tmp_path / "missing.env"
    store.remove_keys(missing, {"X"})  # no exception


def _manager(tmp_path: Path):
    return main.YandexAuthManager(tmp_path / ".env", main.EnvStore())


def test_auth_readers_and_helpers(monkeypatch, tmp_path: Path):
    mgr = _manager(tmp_path)
    monkeypatch.setenv("YANDEX_MUSIC_TOKEN", "legacy")
    assert mgr._read_access_token() == "legacy"

    monkeypatch.setenv("YANDEX_MUSIC_ACCESS_TOKEN", "new")
    assert mgr._read_access_token() == "new"

    monkeypatch.setenv("YANDEX_MUSIC_REFRESH_TOKEN", "")
    assert mgr._read_refresh_token() is None
    monkeypatch.setenv("YANDEX_MUSIC_REFRESH_TOKEN", "ref")
    assert mgr._read_refresh_token() == "ref"

    monkeypatch.setenv("YANDEX_MUSIC_TOKEN_EXPIRES_AT", "bad")
    assert mgr._read_expires_at() is None
    monkeypatch.setenv("YANDEX_MUSIC_TOKEN_EXPIRES_AT", "123")
    assert mgr._read_expires_at() == 123

    assert main.YandexAuthManager._compute_expires_at(None) is None
    assert main.YandexAuthManager._compute_expires_at("x") is None
    assert main.YandexAuthManager._is_token_error(Exception("401 unauthorized"))
    assert not main.YandexAuthManager._is_token_error(Exception("boom"))


def test_apply_and_save_tokens(monkeypatch, tmp_path: Path):
    env = tmp_path / ".env"
    env.write_text('YANDEX_MUSIC_TOKEN_EXPIRES_AT="999"\n', encoding="utf-8")
    mgr = main.YandexAuthManager(env, main.EnvStore())

    tokens = main.OAuthTokens("acc", "ref", None)
    mgr.save_tokens(tokens)
    content = env.read_text(encoding="utf-8")
    assert "YANDEX_MUSIC_ACCESS_TOKEN" in content
    assert "YANDEX_MUSIC_REFRESH_TOKEN" in content
    assert "YANDEX_MUSIC_TOKEN_EXPIRES_AT" not in content
    assert main.ENV_EXPIRES_AT not in main.os.environ

    with_exp = main.OAuthTokens("acc2", "ref2", 77)
    mgr.save_tokens(with_exp)
    assert main.os.environ[main.ENV_EXPIRES_AT] == "77"
    assert "77" in env.read_text(encoding="utf-8")


def test_refresh_via_oauth_success_and_errors(monkeypatch, tmp_path: Path):
    mgr = _manager(tmp_path)

    class Resp:
        def __init__(self, status_code, payload, broken=False):
            self.status_code = status_code
            self._payload = payload
            self._broken = broken

        def json(self):
            if self._broken:
                raise ValueError("bad")
            return self._payload

    mgr._http = SimpleNamespace(
        post=lambda *_args, **_kwargs: Resp(
            200, {"access_token": "a", "refresh_token": "r", "expires_in": 10}
        )
    )
    t = mgr._refresh_via_oauth("old")
    assert t.access_token == "a"
    assert t.refresh_token == "r"
    assert isinstance(t.expires_at, int)

    mgr._http = SimpleNamespace(post=lambda *_args, **_kwargs: Resp(200, {"refresh_token": "r"}))
    with pytest.raises(main.YandexMusicError):
        mgr._refresh_via_oauth("old")

    mgr._http = SimpleNamespace(post=lambda *_args, **_kwargs: Resp(400, {"error": "bad"}))
    with pytest.raises(main.YandexMusicError):
        mgr._refresh_via_oauth("old")

    mgr._http = SimpleNamespace(post=lambda *_args, **_kwargs: Resp(200, {}, broken=True))
    with pytest.raises(main.YandexMusicError):
        mgr._refresh_via_oauth("old")


def test_try_refresh_tokens_paths(monkeypatch, tmp_path: Path):
    mgr = _manager(tmp_path)
    monkeypatch.delenv("YANDEX_MUSIC_REFRESH_TOKEN", raising=False)
    assert not mgr.try_refresh_tokens()

    monkeypatch.setenv("YANDEX_MUSIC_REFRESH_TOKEN", "r1")
    monkeypatch.setattr(mgr, "_refresh_via_oauth", lambda _: main.OAuthTokens("a", "r2", 1))
    called = {"save": 0, "inv": 0}
    monkeypatch.setattr(mgr, "save_tokens", lambda t: called.__setitem__("save", called["save"] + 1))
    monkeypatch.setattr(mgr, "invalidate_client", lambda: called.__setitem__("inv", called["inv"] + 1))
    assert mgr.try_refresh_tokens()
    assert called == {"save": 1, "inv": 1}

    monkeypatch.setattr(mgr, "_refresh_via_oauth", lambda _: (_ for _ in ()).throw(main.YandexMusicError("x")))
    assert not mgr.try_refresh_tokens()


def test_create_initialized_client_and_refresh_retry(monkeypatch, tmp_path: Path):
    mgr = _manager(tmp_path)
    monkeypatch.setenv("YANDEX_MUSIC_REFRESH_TOKEN", "ref")
    monkeypatch.setattr(mgr, "_maybe_refresh_by_expiry", lambda: None)

    class FakeClientObj:
        def __init__(self, token):
            self.token = token

        def init(self):
            if self.token == "token1":
                raise main.YandexMusicError("401")
            return "ok-client"

    monkeypatch.setattr(main, "Client", FakeClientObj)
    monkeypatch.setattr(mgr, "try_refresh_tokens", lambda: True)
    sequence = iter(["token1", "token2"])
    monkeypatch.setattr(mgr, "_read_access_token", lambda: next(sequence, "token2"))
    assert mgr._create_initialized_client() == "ok-client"


def test_create_initialized_client_no_token(tmp_path: Path):
    mgr = _manager(tmp_path)
    with pytest.raises(main.YandexAuthRequiredError):
        mgr._create_initialized_client()


def test_maybe_refresh_by_expiry_and_init_failure_paths(monkeypatch, tmp_path: Path):
    mgr = _manager(tmp_path)
    monkeypatch.setattr(mgr, "_read_expires_at", lambda: 1)
    monkeypatch.setattr(main.time, "time", lambda: 2)
    monkeypatch.setattr(mgr, "try_refresh_tokens", lambda: False)
    mgr._maybe_refresh_by_expiry()

    monkeypatch.setattr(mgr, "_maybe_refresh_by_expiry", lambda: None)
    monkeypatch.setattr(mgr, "_read_access_token", lambda: "token")
    monkeypatch.setattr(mgr, "_read_refresh_token", lambda: "ref")
    monkeypatch.setattr(mgr, "try_refresh_tokens", lambda: False)

    class BrokenClient:
        def __init__(self, _token):
            pass

        def init(self):
            raise main.YandexMusicError("401")

    monkeypatch.setattr(main, "Client", BrokenClient)
    with pytest.raises(main.YandexMusicError):
        mgr._create_initialized_client()


def test_get_client_and_call_with_retry(monkeypatch, tmp_path: Path):
    mgr = _manager(tmp_path)
    calls = {"create": 0}
    monkeypatch.setattr(mgr, "_create_initialized_client", lambda: calls.__setitem__("create", calls["create"] + 1) or "client")
    assert mgr._get_client() == "client"
    assert mgr._get_client() == "client"
    assert calls["create"] == 1

    attempts = {"n": 0, "refresh": 0, "invalidate": 0}
    monkeypatch.setattr(mgr, "_get_client", lambda: "client")
    monkeypatch.setattr(mgr, "try_refresh_tokens", lambda: attempts.__setitem__("refresh", attempts["refresh"] + 1) or True)
    monkeypatch.setattr(mgr, "invalidate_client", lambda: attempts.__setitem__("invalidate", attempts["invalidate"] + 1))

    def fn(_):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise main.YandexMusicError("401 unauthorized")
        return "ok"

    assert mgr.call_with_retry(fn) == "ok"
    assert attempts["refresh"] == 1
    assert attempts["invalidate"] == 1

    with pytest.raises(main.YandexAuthRequiredError):
        mgr.call_with_retry(lambda _: (_ for _ in ()).throw(main.YandexAuthRequiredError()))

    with pytest.raises(main.YandexMusicError):
        mgr.call_with_retry(lambda _: (_ for _ in ()).throw(main.YandexMusicError("fatal")))


def test_create_initialized_client_refresh_without_renewed_token(monkeypatch, tmp_path: Path):
    mgr = _manager(tmp_path)
    monkeypatch.setattr(mgr, "_maybe_refresh_by_expiry", lambda: None)
    monkeypatch.setattr(mgr, "_read_refresh_token", lambda: "ref")
    monkeypatch.setattr(mgr, "try_refresh_tokens", lambda: True)

    class BrokenClient:
        def __init__(self, _token):
            pass

        def init(self):
            raise main.YandexMusicError("401")

    monkeypatch.setattr(main, "Client", BrokenClient)
    seq = iter(["token", None])
    monkeypatch.setattr(mgr, "_read_access_token", lambda: next(seq, None))
    with pytest.raises(main.YandexMusicError):
        mgr._create_initialized_client()


def test_verify_on_startup_paths(monkeypatch, tmp_path: Path):
    mgr = _manager(tmp_path)
    monkeypatch.setattr(mgr, "_read_access_token", lambda: None)
    mgr.verify_on_startup()

    monkeypatch.setattr(mgr, "_read_access_token", lambda: "t")
    monkeypatch.setattr(mgr, "_get_client", lambda: (_ for _ in ()).throw(main.YandexAuthRequiredError()))
    mgr.verify_on_startup()

    monkeypatch.setattr(mgr, "_get_client", lambda: (_ for _ in ()).throw(main.YandexMusicError("bad")))
    mgr.verify_on_startup()

    monkeypatch.setattr(mgr, "_get_client", lambda: "ok")
    mgr.verify_on_startup()


def test_track_parser_formatter_and_service(monkeypatch, tmp_path: Path):
    specs = main.TrackLinkParser.parse_track_specs(
        "x https://music.yandex.ru/album/12/track/34 and https://music.yandex.ru/track/56?q=1"
    )
    assert specs == ["34:12", "56"]

    assert main.TrackFormatter._format_duration(None) == "неизвестно"
    assert main.TrackFormatter._format_duration(61_000) == "1:01"
    assert main.TrackFormatter._format_duration(3_661_000) == "1:01:01"

    track = SimpleNamespace(
        title="Song",
        artists=[SimpleNamespace(name="A"), SimpleNamespace(name=None)],
        duration_ms=120_000,
    )
    formatted = main.TrackFormatter.format_track(track)
    assert "Название: Song" in formatted
    assert "Исполнитель(и): A" in formatted

    mgr = _manager(tmp_path)
    service = main.TrackService(mgr)

    def ok_call(op):
        return op(SimpleNamespace(tracks=lambda _: [track]))

    monkeypatch.setattr(mgr, "call_with_retry", ok_call)
    assert "Song" in service.get_track_details("1")

    monkeypatch.setattr(mgr, "call_with_retry", lambda op: op(SimpleNamespace(tracks=lambda _: [])))
    assert service.get_track_details("1") == "По этой ссылке трек не найден."


def test_loaders_and_main(monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", "tt")
    assert main._load_telegram_token() == "tt"

    monkeypatch.delenv("BOT_TOKEN", raising=False)
    with pytest.raises(SystemExit):
        main._load_telegram_token()

    monkeypatch.setenv("TELEGRAM_ADMIN_IDS", "1, 2; a 3")
    assert main._load_admin_ids() == {1, 2, 3}
    assert main._is_admin(1, {1})
    assert not main._is_admin(None, {1})

    class FakeBot:
        def __init__(self):
            self.polled = False

        def infinity_polling(self, skip_pending):
            assert skip_pending is True
            self.polled = True

    fake_bot = FakeBot()
    monkeypatch.setattr(main, "create_bot", lambda: fake_bot)
    main.main()
    assert fake_bot.polled
