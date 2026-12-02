import pytest

from common import config


def test_returns_the_value(monkeypatch):
    monkeypatch.setenv("ORDERS_TABLE", "orders")

    assert config.require_env("ORDERS_TABLE") == "orders"


@pytest.mark.parametrize("value", [None, "", "   "])
def test_missing_or_blank_fails_loudly(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("ORDERS_TABLE", raising=False)
    else:
        monkeypatch.setenv("ORDERS_TABLE", value)

    with pytest.raises(config.MissingSettingError, match="ORDERS_TABLE"):
        config.require_env("ORDERS_TABLE")
