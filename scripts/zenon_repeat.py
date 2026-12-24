# scripts/zenon_repeat.py
"""Операторский запуск с хоста через stdin в контейнере приложения. См. SUPPLIER_SOURCES.md."""

import argparse
import asyncio
import gzip
import json
from pathlib import Path
from uuid import UUID

from app.composition.container import Container
from app.infrastructure.database.zenon_repeat import apply, prepare
from app.settings import Settings


async def run():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("action", choices=("preview", "apply", "undo"))
    cli.add_argument("source", type=UUID)
    cli.add_argument("folder", type=Path)
    cli.add_argument("--answers", type=Path, nargs="+")
    cli.add_argument("--sha256")
    args = cli.parse_args()
    app = Container(Settings())
    try:
        await app.terms.pin()
        if args.action == "preview":
            answers = {}
            for path in args.answers or ():
                with gzip.open(path, "rt", encoding="utf-8") as stream:
                    batch = json.load(stream)
                if answers.keys() & batch.keys():
                    cli.error("Повтор ответа по коду")
                answers.update(batch)
            stats = await prepare(
                app.engine, args.source, args.folder, answers, app.settings.spec_vlm_model
            )
        else:
            if not args.sha256 or args.answers:
                cli.error(
                    "Для записи необходим проверенный план с --sha256 без дополнительных ответов"
                )
            stats = await apply(
                app.engine,
                args.source,
                args.folder,
                args.sha256,
                undo=args.action == "undo",
                progress=lambda item: print(json.dumps(item), flush=True),
            )
        print(json.dumps(stats, ensure_ascii=False))
    finally:
        await app.engine.dispose()


if __name__ == "__main__":
    asyncio.run(run())
