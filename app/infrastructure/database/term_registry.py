# app/infrastructure/database/term_registry.py
"""Ревизия, безопасное начальное наполнение и снимок для обработки документа."""

import asyncio
import hashlib
import json
from collections import Counter

from sqlalchemy import text

from app.domain.characteristics import Dictionary, install
from app.domain.term_seed import RESOURCE, active_data, seed
from app.infrastructure.database.jobs import Conflict


def dump(data):
    return json.dumps(data, ensure_ascii=False, default=str)


async def state(conn, lock=False):
    return dict(
        (
            await conn.execute(
                text("SELECT * FROM characteristic_registry" + (" FOR UPDATE" if lock else ""))
            )
        )
        .mappings()
        .one()
    )


async def snapshot(conn, all_rows=False):
    header = await state(conn)
    for table in ("definitions", "aliases"):
        condition = "" if all_rows else " WHERE status='active'"
        rows = await conn.execute(
            text(f"SELECT * FROM characteristic_{table}{condition} ORDER BY created_at,norm,id")
        )
        header[table] = [dict(r) for r in rows.mappings()]
    return header


class Registry:
    def __init__(self, engine):
        self.engine = engine
        self.cached = None
        self.lock = asyncio.Lock()

    async def pin(self):
        async with self.lock:
            async with self.engine.connect() as conn:
                revision = await conn.scalar(text("SELECT revision FROM characteristic_registry"))
                if not revision:
                    raise RuntimeError("Справочник не загружен")
                if not self.cached or self.cached.revision != revision:
                    await conn.execute(
                        text("SELECT revision FROM characteristic_registry FOR SHARE")
                    )
                    value = await snapshot(conn)
                    self.cached = Dictionary.from_snapshot(value)
            install(self.cached)
            return self.cached

    async def initialize(self):
        async with self.engine.connect() as conn:
            if (await state(conn))["revision"]:
                return
        return await self.import_file(False)

    async def import_file(self, preview=True, path=RESOURCE, *, refresh_source=None):
        data = seed(path)
        Dictionary.from_snapshot(data)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        async with self.engine.begin() as conn:
            header = await state(conn, True)
            rev = header["revision"] + 1
            if data["version"] < header["version"]:
                raise Conflict("Загружаемый файл старше рабочей версии")
            report = dict(
                file_version=data["version"],
                sha256=digest,
                revision=rev - 1,
                raw_aliases=data["spellings"],
                duplicates=data["duplicates"],
                missing=data["missing"],
                conflicts=len(data["conflicts"]),
                preview=preview,
            )
            if digest == header["digest"] and header["policy"] == data["policy"]:
                return dict(report, definitions=0, aliases=0, groups={})
            active_names = {
                r.norm: r
                for r in await conn.execute(
                    text("SELECT norm,id,status,spec FROM characteristic_definitions WHERE area=''")
                )
            }
            occupied = {
                r.norm
                for r in await conn.execute(
                    text("SELECT norm FROM characteristic_aliases WHERE area=''")
                )
            }
            remap = {}
            defs = []
            for d in data["definitions"]:
                n = d["norm"]
                if r := active_names.get(n):
                    if r.status == "active":
                        remap[d["id"]] = str(r.id)
                        if d["spec"] != r.spec:
                            report["conflicts"] += 1
                elif n in occupied:
                    report["conflicts"] += 1
                else:
                    defs.append(d)
                    if d["status"] == "active":
                        remap[d["id"]] = d["id"]
            aliases = []
            for a in data["aliases"]:
                if a["norm"] in occupied:
                    continue
                if a["norm"] in active_names or a["definition_id"] not in remap:
                    report["conflicts"] += 1
                    continue
                aliases.append(dict(a, definition_id=remap[a["definition_id"]]))
            report.update(
                definitions=len(defs),
                aliases=len(aliases),
                groups=Counter(a["source"] for a in aliases),
            )
            if preview or not (defs or aliases) and digest == header["digest"]:
                return report
            if report["conflicts"]:
                raise Conflict(
                    "Конфликт имён или типов. Сначала проверьте предварительный просмотр"
                )
            delta = report
            if refresh_source:
                if (
                    not header["revision"]
                    or aliases
                    or not defs
                    or any(d["status"] != "active" for d in defs)
                    or header["normalization"] != data["normalization"]
                    or header["policy"] != data["policy"]
                ):
                    raise Conflict("Адресный импорт допускает только добавление определений")
                # Формат журнала точечных правок позволяет дослать только новые векторы.
                delta = [dict(table="definitions", id=d["id"], before=None) for d in defs]
            await conn.execute(
                text("""INSERT INTO characteristic_definitions(id,name,norm,area,status,source,spec,revision,actor)
                SELECT *, :rev, 'import' FROM jsonb_to_recordset(CAST(:batch AS jsonb))
                x(id uuid,name text,norm text,area text,status text,source text,spec jsonb)"""),
                dict(batch=dump(defs), rev=rev),
            )
            await conn.execute(
                text("""INSERT INTO characteristic_aliases(id,name,norm,area,status,source,definition_id,relation,role,scope,method,revision,actor)
                SELECT *, :rev, 'import' FROM jsonb_to_recordset(CAST(:batch AS jsonb))
                x(id uuid,name text,norm text,area text,status text,source text,definition_id uuid,relation text,role text,scope text,method text)"""),
                dict(batch=dump(aliases), rev=rev),
            )
            await conn.execute(
                text("""UPDATE characteristic_registry SET version=:v,policy=:policy,normalization=CAST(:data AS jsonb),
                digest=:hash,revision=:rev"""),
                dict(
                    v=data["version"],
                    policy=data["policy"],
                    data=dump(data["normalization"]),
                    hash=digest,
                    rev=rev,
                ),
            )
            await conn.execute(
                text("""INSERT INTO characteristic_changes(revision,actor,action,changes,names,summary)
                VALUES(:rev,'import','import',CAST(:body AS jsonb),'{}',:summary)"""),
                dict(
                    rev=rev,
                    body=dump(delta),
                    summary=f"Импорт v{data['version']}, определений {len(defs)}, связей {len(aliases)}",
                ),
            )
            # Изменённый снимок проходит полную проверку до публикации.
            if header["revision"]:
                Dictionary.from_snapshot(await snapshot(conn))
                names = sorted({e["norm"] for e in defs + aliases if e["status"] == "active"})
                if names:
                    selector = dict(names=names)
                    if refresh_source:
                        selector["source"] = str(refresh_source)
                    await conn.execute(
                        text("""INSERT INTO characteristic_refresh(id,revision,selector)
                        VALUES(gen_random_uuid(),:rev,CAST(:selector AS jsonb))"""),
                        dict(rev=rev, selector=dump(selector)),
                    )
            return dict(report, revision=rev)

    async def export(self):
        async with self.engine.begin() as conn:
            await conn.execute(text("SELECT revision FROM characteristic_registry FOR SHARE"))
            data = await snapshot(conn, True)
            data["history"] = [
                dict(r)
                for r in (
                    await conn.execute(
                        text("SELECT * FROM characteristic_changes ORDER BY revision")
                    )
                ).mappings()
            ]
        return dict(active=active_data(data), registry=data)

    async def status(self):
        async with self.engine.connect() as conn:
            header = await state(conn)
            result = {
                k: header[k]
                for k in (
                    "revision",
                    "version",
                    "digest",
                    "collection",
                    "previous",
                    "indexed",
                    "index_error",
                    "build",
                )
            }
            for t in ("definitions", "aliases", "observations", "refresh"):
                key_col = "status" if t in ("aliases", "definitions") else "state"
                result[t] = dict(
                    (
                        await conn.execute(
                            text(f"SELECT {key_col},count(*) FROM characteristic_{t} GROUP BY 1")
                        )
                    ).all()
                )
            result["recent"] = [
                dict(r)
                for r in (
                    await conn.execute(
                        text(
                            """SELECT id, revision, selector-'ids' AS selector, jsonb_array_length(selector->'ids') AS sample_size,
                               cursor_id,stats,state,error,created_at,updated_at FROM characteristic_refresh ORDER BY created_at DESC LIMIT 5"""
                        )
                    )
                ).mappings()
            ]
            return result
