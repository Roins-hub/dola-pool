"""Login environment snapshots contain useful labels and no proxy secrets."""
from dola_pool.network import proxy_store


def test_login_environment_snapshot_tracks_binding_without_secrets(tmp_path, monkeypatch):
    monkeypatch.setattr(proxy_store, "DB_PATH", tmp_path / "pool.db")
    proxy_store._ready_paths.discard(str(proxy_store.DB_PATH))
    first = proxy_store.create_proxy("first", "socks5", "proxy.example", 1080,
                                     username="secret-user", password="secret-pass",
                                     mode="dynamic")
    second = proxy_store.create_proxy("second", "http", "other.example", 8080,
                                      username="other-user", password="other-pass")
    proxy_store.set_account_proxy("acc1", first["id"])
    proxy_store.record_login_environment(
        "acc1", site="dola", method="google", browser="Patchright + Chromium",
        **{f"proxy_{key}": first[key] for key in ("id", "name", "protocol", "mode")},
        proxy_source="bound", logged_in_at=100,
    )

    initial = proxy_store.login_environment_snapshot(["acc1", "old-account"])
    assert initial["acc1"]["login_recorded"] is True
    assert initial["acc1"]["proxy_changed_since_login"] is False
    assert initial["acc1"]["current_proxy_name"] == "first"
    assert initial["old-account"]["login_proxy_source"] == "unknown"
    assert initial["old-account"]["login_recorded"] is False
    assert "secret-user" not in repr(initial) and "secret-pass" not in repr(initial)

    proxy_store.set_account_proxy("acc1", second["id"])
    changed = proxy_store.login_environment_snapshot(["acc1"])["acc1"]
    assert changed["proxy_changed_since_login"] is True
    assert changed["current_proxy_name"] == "second"
    assert changed["current_proxy_changed_at"] > 0

    proxy_store.forget_account("acc1")
    assert proxy_store.login_environment_snapshot(["acc1"])["acc1"]["login_recorded"] is False
