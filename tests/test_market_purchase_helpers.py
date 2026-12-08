from __future__ import annotations

from types import SimpleNamespace

from trade.services import market_service


def test_grant_market_item_locked_delegates_to_inventory_platform(monkeypatch):
    calls: list[tuple[object, str, int, bool]] = []
    buyer = SimpleNamespace(id=11)

    monkeypatch.setattr(
        market_service,
        "add_item_to_inventory_locked",
        lambda locked_manor, item_key, quantity, *, is_bound=True: calls.append(
            (locked_manor, item_key, quantity, is_bound)
        ),
    )

    market_service.grant_market_item_locked(buyer, item_key="equip_qingfeng", quantity=2)

    assert calls == [(buyer, "equip_qingfeng", 2, False)]
