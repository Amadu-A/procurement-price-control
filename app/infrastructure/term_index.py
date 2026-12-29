# app/infrastructure/term_index.py
"""Отдельный индекс имён. Журнал ревизий служит очередью доставки с повтором."""

from itertools import batched
from uuid import uuid4

from sqlalchemy import text

from app.application.specification_name_matching import SearchUnavailable
from app.domain.characteristics import dictionary
from app.domain.terms import key
from app.infrastructure.database.term_registry import dump, state
from app.infrastructure.embedding_compatibility import cosine
from app.infrastructure.embedding_reference import modern
from app.infrastructure.specification_search import ProductVectors

FORMAT = 101


def payload(t, d):
    spec = d.definitions[t.name]
    return dict(
        t.metadata(),
        name=t.name,
        spelling=t.spelling,
        role=t.role,
        scope=t.scope,
        units=spec["units"],
        value_type=spec["value_type"],
        revision=d.revision,
    )


class TermIndex(ProductVectors):
    preparation = FORMAT

    def __init__(self, registry, models, settings):
        super().__init__(settings)
        self.alias = settings.characteristic_index_alias
        self.s, self.registry, self.models = settings, registry, models
        self.engine = registry.engine

    def _configured_alias(self):
        return self.settings.characteristic_index_alias

    async def _verify_legacy(self, name: str, size: int) -> dict:
        """Для старого словаря воспроизводим входы из его собственных написаний."""
        rows = await self.call(
            "POST",
            f"/collections/{name}/points/scroll",
            dict(limit=64, with_payload=["spelling"], with_vector=True),
        )
        try:
            points = rows["points"]
            texts = [key(p["payload"]["spelling"]) for p in points]
            if (
                not all(texts)
                or not texts
                or len({p["id"] for p in points}) != len(points)
                or len(points) < 64
                and len(points) != await self.count(name)
            ):
                raise SearchUnavailable("Неполная контрольная выборка справочника")
            vectors = []
            for batch in batched(texts, min(64, self.s.characteristic_batch)):
                vectors.extend(await self.models.embed(list(batch)))
            scores = [
                cosine(p["vector"], vector, size) for p, vector in zip(points, vectors, strict=True)
            ]
            mean = sum(scores) / len(scores)
            if min(scores) < 0.995 or mean < 0.9995:
                raise SearchUnavailable(
                    "Численное расхождение векторов справочника "
                    f"(min={min(scores):.6f}, mean={mean:.6f})"
                )
            hits = await self.lookup(name, vectors[:3])
            for spelling, found in zip(texts[:3], hits, strict=True):
                if not any(
                    key(h["payload"]["spelling"]) == spelling and h["score"] > 0.98 for h in found
                ):
                    raise SearchUnavailable("Не прошла контрольная выдача справочника")
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise SearchUnavailable("Некорректный ответ при проверке справочника") from exc
        return dict(checked=len(scores), minimum=min(scores), mean=mean, queries=len(hits))

    async def lookup(self, name, vectors, limit=15):
        body = dict(searches=[dict(query=v, limit=limit, with_payload=True) for v in vectors])
        rows = await self.call("POST", f"/collections/{name}/points/query/batch", body)
        if len(rows) != len(vectors):
            raise ValueError("Неполная выдача")
        return [r["points"] for r in rows]

    async def nearest(self, names):
        async with self.engine.connect() as conn:
            header = await state(conn)
        name = header["collection"]
        if (
            not name
            or header["build"]
            or header["indexed"] != dictionary().revision
            or await self.alias_target(self.alias) != name
        ):
            raise RuntimeError("Индекс характеристик обновляется")
        if header["model"]["model"] != self.s.spec_embedding_model:
            raise SearchUnavailable("Изменилась модель Embedding справочника")
        if header["model"]["preparation"] != FORMAT:
            raise SearchUnavailable("Изменился формат подготовки справочника")
        identity = dict(
            await self.models.identity(), preparation=FORMAT, revision=header["indexed"]
        )
        await self.verify(name, identity)
        vectors = await self.models.embed(names)
        results = await self.lookup(name, vectors)
        short = [
            i
            for i, hits in enumerate(results)
            if len({h["payload"]["definition_id"] for h in hits}) < 5
        ]
        if short:
            extra = await self.lookup(name, [vectors[i] for i in short], 64)
            for i, hits in zip(short, extra, strict=True):
                results[i] = hits
        return results

    async def save(self, **fields):
        updates = ",".join(
            k + ("=CAST(:" + k + " AS jsonb)" if k in ("build", "model") else "=:" + k)
            for k in fields
        )
        args = {k: dump(v) if isinstance(v, dict) else v for k, v in fields.items()}
        async with self.engine.begin() as conn:
            await conn.execute(text("UPDATE characteristic_registry SET " + updates), args)

    async def check(self, name, identity, d):
        await self.verify(name, identity)
        if await self.count(name) != len(d.index.points):
            raise ValueError("Не сходится число написаний")
        controls = [t for label in ("DN", "Кол-во полюсов", "Ширина рамы") if (t := d.find(label))]
        if not controls:
            controls = list(d.index.points.values())[:3]
        vectors = await self.models.embed([key(t.spelling) for t in controls])
        for t, hits in zip(controls, await self.lookup(name, vectors), strict=True):
            if not any(h["payload"]["definition_id"] == t.id and h["score"] > 0.98 for h in hits):
                raise ValueError(f"Контрольный запрос не прошёл ({t.spelling})")

    async def sync(self, action="sync"):
        async with self.engine.connect() as conn:
            lock = "hashtextextended('procurement.term_index',0)"
            if not await conn.scalar(text(f"SELECT pg_try_advisory_lock({lock})")):
                return dict(busy=True)
            await conn.commit()
            try:
                return await self.update(action)
            except Exception as exc:
                detail = str(exc) if isinstance(exc, SearchUnavailable) else type(exc).__name__
                await self.save(index_error=detail[:500])
                raise
            finally:
                await conn.execute(text(f"SELECT pg_advisory_unlock({lock})"))
                await conn.commit()

    async def update(self, action):
        d = await self.registry.pin()
        points = d.index.points
        async with self.engine.connect() as conn:
            h = await state(conn)
            start = h["indexed"]
            changes = (
                await conn.scalars(
                    text(
                        "SELECT changes FROM characteristic_changes WHERE revision>:start AND revision<=:end"
                    ),
                    dict(start=start, end=d.revision),
                )
            ).all()
        identity = dict(await self.models.identity(), preparation=FORMAT, revision=d.revision)
        old = h["collection"]
        progress = h["build"] or {}
        full = (
            action == "build"
            or bool(progress)
            or not old
            or any(isinstance(c, dict) for c in changes)
        )
        if action == "rollback":
            name = h["previous"]
            if not name or not name.startswith(self.alias + "_"):
                raise ValueError("Нет предыдущего индекса")
            info = await self.call("GET", "/collections/" + name)
            if info["config"]["metadata"]["revision"] != d.revision:
                raise ValueError(
                    "Сначала восстановите решения и пересоберите соответствующую ревизию"
                )
            ids = []
        elif full:
            same = (
                progress.get("revision") == d.revision
                and progress.get("model") == identity["model"]
            )
            name = progress["name"] if same else self.alias + "_" + uuid4().hex
            await self.ensure(name, identity)
            progress = dict(
                revision=d.revision,
                name=name,
                model=identity["model"],
                total=len(points),
                completed=progress["completed"] if same else 0,
            )
            await self.save(build=progress)
            ids = sorted(points)[progress["completed"] :]
        else:
            name = old
            if not name.startswith(self.alias + "_"):
                raise ValueError("Чужая коллекция")
            await self.verify(name, identity)
            changed = {v["id"] for delta in changes for v in delta if v["table"] != "observations"}
            ids = sorted(changed.intersection(points))
            for removed in batched(sorted(changed.difference(points)), 128):
                await self.remove(name, list(removed))
        for batch in batched(ids, self.s.characteristic_batch):
            texts = [key(points[i].spelling) for i in batch]
            vectors = (
                await self.models.embed_checked(texts, identity)
                if modern(identity)
                else await self.models.embed(texts)
            )
            await self.upsert(
                name,
                [
                    dict(id=i, vector=v, payload=payload(points[i], d))
                    for i, v in zip(batch, vectors, strict=True)
                ],
            )
            if full:
                progress["completed"] += len(batch)
                await self.save(build=progress)
        await self.check(name, identity, d)
        async with self.engine.begin() as conn:
            if (await state(conn, True))["revision"] != d.revision:
                raise RuntimeError("За время сборки изменилась ревизия")
            await self.switch(self.alias, name)
            await conn.execute(
                text("""UPDATE characteristic_registry SET collection=:name,previous=:previous,
                  indexed=revision,index_error=NULL,build=NULL,model=CAST(:data AS jsonb)"""),
                dict(
                    name=name,
                    previous=old if name != old else h["previous"],
                    data=dump({k: v for k, v in identity.items() if k != "controls"}),
                ),
            )
        return dict(
            collection=name,
            revision=d.revision,
            points=len(points),
            size=identity["size"],
            uploaded=len(ids),
        )
