# app/term_cli.py
"""Команды справочника для существующего приложения и worker."""

import json
from pathlib import Path
from uuid import UUID

from app.domain.term_seed import RESOURCE
from app.domain.terms import key
from app.infrastructure.database.term_refresh import resume, schedule


def configure(modes):
    p = modes.add_parser("characteristics", help="Справочник свойств и отдельный индекс")
    p.add_argument(
        "action",
        choices=(
            "init",
            "import",
            "status",
            "export",
            "sync",
            "build",
            "rollback",
            "recalc",
            "resume",
        ),
    )
    p.add_argument("--job", type=UUID)
    p.add_argument("--file", type=Path)
    p.add_argument("--apply", action="store_true")
    p.add_argument("--source", type=UUID)
    p.add_argument("--from-id", type=UUID)
    p.add_argument("--to-id", type=UUID)
    p.add_argument("--name", action="append", default=[])
    p.add_argument("--sample", action="store_true")
    p.add_argument("--batch", type=int, default=100)


async def execute(c, args):
    action = args.action
    if action == "init":
        if (await c.terms.status())["revision"]:
            return {"initialized": True}
        preview = await c.terms.import_file()
        return dict(preview=preview, applied=await c.terms.initialize())
    if action == "import":
        return await c.terms.import_file(not args.apply, args.file or RESOURCE)
    if action == "export":
        if not args.file:
            raise ValueError("Укажите --file (новый файл)")
        data = await c.terms.export()
        with args.file.open("x", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, default=str)
        return dict(revision=data["registry"]["revision"], file=args.file)
    if action == "status":
        return await c.terms.status()
    await c.terms.pin()
    if action == "resume":
        return await resume(c.engine, args.job)
    if action == "recalc":
        return await schedule(
            c.engine,
            dict(
                source=args.source,
                lo=args.from_id,
                hi=args.to_id,
                sample=args.sample,
                names=sorted({key(n) for n in args.name if key(n)}),
                batch=args.batch,
            ),
            args.apply,
        )
    return await c.term_index.sync(action)
