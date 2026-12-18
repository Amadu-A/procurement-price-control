# app/presentation/onec_kit.py
"""Воспроизводимый комплект интеграции с файлами текущей сборки и фактической схемой."""

import json
import re
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from app.presentation.onec_contract import EXAMPLES
from app.presentation.onec_examples import demonstration

ROOT = Path(__file__).resolve().parents[2]


def build_sha():
    path = ROOT / "BUILD_SHA"
    value = path.read_text("ascii").strip() if path.is_file() else ""
    return value if re.fullmatch("[a-f0-9]{40}", value) else "unversioned"


def encode(value):
    return json.dumps(value, ensure_ascii=False, indent=2).encode("utf-8")


def package(schema, origin):
    """Только разрешённые файлы. Адрес берём из настроек, заголовку Host не доверяем."""
    sha = build_sha()
    version = schema["info"]["version"]
    secure = origin.startswith("https://")
    note = (
        "Для обмена проверьте доверие к сертификату с сервера 1С."
        if secure
        else "Это адрес просмотра в локальной сети. Не передавайте ключ по HTTP. Для обмена настройте HTTPS с доверенным сертификатом и APP_PUBLIC_ORIGIN, затем заново скачайте комплект."
    )
    intro = f"""# Заполнение цен из 1С · API v1

Версия {version}, сборка {sha}

[Панель]({origin}/specification-pricing) · [Swagger]({origin}/docs) · [Схема]({origin}/openapi.json)

База сервиса — {origin}. {note}

1. Прочитайте [инструкцию](ONEC_PRICING.md) и подключите серверные модули из папки bsl. Ключи Mapper и цен хранятся отдельно на сервере 1С.
2. Начните со сценария в [examples](examples/01-request.json). Это демонстрационные данные. Идентификаторы, тарифы и время синтетические. Реальные ID берите из ответов текущего задания.
3. Сравните выдачу с 04-review и 05-automatic. Пройдите шаги 06–10 по порядку, затем 11–14. Файлы terms показывают отдельную ветвь на шаге 12. Не используйте демонстрационный confirmation на сервере.
4. Для переноса используйте только утверждённые цены. При записи без цен сервис расчёта не вызывается. Пример не проводит документы.
"""
    parts = {
        "README.md": intro.encode(),
        "ONEC_PRICING.md": (ROOT / "docs/ONEC_PRICING.md").read_bytes(),
        "openapi.json": encode(schema),
    }
    for name in ("pricing.bsl", "form.bsl", "demo.bsl", "links.bsl"):
        parts["bsl/" + name] = (EXAMPLES / name).read_bytes()
    for name in ("request.json", "automatic.json", "unpriced.json"):
        parts["examples/basic/" + name] = (EXAMPLES / name).read_bytes()
    for name, data in demonstration().items():
        parts["examples/" + name + ".json"] = encode(data)
    parts["manifest.json"] = encode(
        dict(
            version=version,
            git_sha=sha,
            origin=origin,
            sha256={k: sha256(data).hexdigest() for k, data in parts.items()},
        )
    )
    buf = BytesIO()
    with ZipFile(buf, "w") as archive:
        for name, data in parts.items():
            archive.writestr(ZipInfo(name), data, compress_type=ZIP_DEFLATED)
    return buf.getvalue()
