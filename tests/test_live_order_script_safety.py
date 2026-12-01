import builtins

from scripts.test_live_order import main
from scripts.test_trade_lifecycle import main as lifecycle_main


def test_legacy_live_order_script_exits_without_importing_exchange(monkeypatch, capsys):
    original_import = builtins.__import__

    def deny_exchange_import(name, *args, **kwargs):
        if name.startswith("app.exchange"):
            raise AssertionError("the disabled diagnostic must not import exchange code")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", deny_exchange_import)

    assert main() == 2
    assert "cannot access an exchange or submit orders" in capsys.readouterr().err


def test_legacy_trade_lifecycle_script_exits_without_app_or_network_dependencies(monkeypatch, capsys):
    original_import = builtins.__import__

    def deny_trading_imports(name, *args, **kwargs):
        if name.startswith(("app.config", "app.exchange", "app.storage", "app.trading")):
            raise AssertionError("the disabled diagnostic must not load trading code")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", deny_trading_imports)

    assert lifecycle_main() == 2
    assert "could modify shared paper state" in capsys.readouterr().err
