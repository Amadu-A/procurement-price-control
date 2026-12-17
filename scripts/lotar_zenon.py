# scripts/lotar_zenon.py
"""Регистрация ручной серии через штатный API оператора из контейнера procurement-api."""

import argparse
import json
import re
from urllib.parse import urlsplit
from uuid import UUID

import httpx

from app.settings import Settings

SUPPLIERS = {
    "lotar": dict(
        name="Лотар",
        legal_name="ООО «Лотар»",
        inn="7813276914",
        kpp="780501001",
        website_url="https://lotar.ru/",
        email="zakaz@lotar.ru",
        phone="+7 (812) 309-73-89",
    ),
    "zenon": dict(
        name="Зенон",
        legal_name="ООО «Зенон-Регион»",
        inn="7728640200",
        kpp="504001001",
        website_url="https://zenonline.ru/",
        email="los@zenonline.ru",
        phone="+7 (495) 788-9333, +7 (985) 452-8236",
        notes="Филиал Москва — Лосиный остров. Адрес филиала из B1 — 129347, г. Москва, Ярославское шоссе, д. 146, к.1 (м. ВДНХ, Бабушкинская). Телефоны из B4.",
    ),
}
SERIES = {
    "lotar": ("lotar-vzlet-msk", "Лотар — ТОП ПРАЙС ВЗЛЕТ-МСК"),
    "zenon": ("zenon-msk-los", "Зенон — Москва, Лосиный остров — розница"),
}


def host(url):
    return (urlsplit(url or "").hostname or "").removeprefix("www.")


def register(client: httpx.Client, key: str, buyer: UUID | None) -> dict:
    def api(method, path, **kwargs):
        response = client.request(method, "/api/v1" + path, **kwargs)
        response.raise_for_status()
        return response.json()

    desired = SUPPLIERS[key]
    code, label = SERIES[key]
    config = {"parser": f"{key}_xlsx"}
    if key == "lotar":
        if not buyer or not buyer.int:
            raise ValueError("Для активации персональных цен укажите идентификатор ВЗЛЕТ-МСК")
        config["recipient_organization_guid"] = str(buyer)
    else:
        config["price_region"] = "Москва"
    records = api("GET", "/suppliers")
    if len(records) >= 200:
        raise ValueError("Список поставщиков неполный. Проверьте совпадения до создания")
    matches = [
        r
        for r in records
        if r["inn"] == desired["inn"]
        or r["slug"] == key
        or host(r.get("website_url")) == host(desired["website_url"])
        or desired["name"].casefold() in r["name"].casefold()
        or key in r["name"].casefold()
    ]
    if not matches:
        supplier = api(
            "POST", "/suppliers", json=dict(desired, slug=key, create_default_source=False)
        )
    elif (
        len(matches) == 1
        and matches[0]["inn"] == desired["inn"]
        and matches[0].get("kpp") in (None, "", desired["kpp"])
    ):
        supplier = matches[0]
    else:
        raise ValueError("Проверьте реквизиты найденных поставщиков. Карточки не изменены")
    path = f"/suppliers/{supplier['id']}/sources"
    sources = [
        r
        for r in api("GET", path)
        if r["code"] == code or r["name"] == label or r["config"].get("parser") == config["parser"]
    ]
    if not sources:
        source = api(
            "POST",
            path,
            json=dict(
                name=label,
                code=code,
                kind="xlsx",
                full_catalog=True,
                config=config,
                refresh_interval_hours=0,
                auth_required=False,
            ),
        )
    elif len(sources) == 1:
        source = sources[0]
    else:
        raise ValueError("Обнаружены несколько подходящих серий")
    if (
        source["kind"] != "xlsx"
        or source["enabled"]
        or source["url"]
        or source["config"].get("structured_only")
        or source["auth_required"]
        or source["refresh_interval_hours"]
        or not source["full_catalog"]
        or source["name"] != label
        or source["adapter"] != "generic"
        or not config.items() <= source["config"].items()
    ):
        raise ValueError(
            "Проверьте параметры серии и получателя. Существующие настройки не изменены"
        )
    return {"supplier": supplier["id"], "source": source["id"], "name": source["name"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("supplier", choices=SUPPLIERS)
    parser.add_argument("--buyer", type=UUID, help="Идентификатор покупателя ВЗЛЕТ-МСК для Лотара")
    args = parser.parse_args()
    settings = Settings()
    with httpx.Client(
        base_url=f"http://127.0.0.1:{settings.api_port}", trust_env=False, timeout=60
    ) as client:
        response = client.post(
            "/login", data={"password": settings.operator_password.get_secret_value()}
        )
        if response.status_code != 303:
            raise RuntimeError("Вход оператора не выполнен")
        csrf = re.search(r'name="csrf-token" content="([^"]+)"', client.get("/suppliers").text)
        if not csrf:
            raise RuntimeError("Сессия оператора не найдена")
        client.headers["X-CSRF-Token"] = csrf[1]
        print(json.dumps(register(client, args.supplier, args.buyer), ensure_ascii=False))


if __name__ == "__main__":
    main()
