# tests/test_vi_connection.py
"""Настройка политики интернет-источника."""

from app.application.supplier_connections import SupplierConnections


def test_general_supplier_policy_is_scoped_and_overridable(tmp_path):
    checks = SupplierConnections(None, None, None, tmp_path)
    cfg = checks.settings(
        None,
        {
            "url": "https://shop.example/price",
            "enabled": True,
            "config": {"allowed_hosts": ["cdn.example"]},
        },
    )
    assert cfg["config"]["robots_exempt_hosts"] == ["cdn.example", "shop.example"]
    narrowed = checks.settings(
        cfg, {"config": {**cfg["config"], "robots_exempt_hosts": ["shop.example"]}}
    )
    assert narrowed["config"]["robots_exempt_hosts"] == ["shop.example"]
    assert cfg["config"]["respect_robots_txt"] is False
    strict = checks.settings(cfg, {"respect_robots_txt": True})
    assert "robots_exempt_hosts" not in strict["config"]
    assert (
        checks.settings(strict, {"config": {"link_text": "Скачать"}})["config"][
            "respect_robots_txt"
        ]
        is True
    )
    changed = checks.settings(cfg, {"url": "https://second.example/latest"})
    assert (
        changed["config"]["respect_robots_txt"] is True
        and "robots_exempt_hosts" not in changed["config"]
    )
