# app/infrastructure/database/term_edits.py
"""Подтверждения и отмена. Журнал и задачи синхронизации фиксируются в той же транзакции."""

from uuid import UUID, uuid4

from sqlalchemy import text

from app.domain.characteristics import Dictionary
from app.domain.terms import key
from app.infrastructure.database.jobs import Conflict, NotFound
from app.infrastructure.database.term_registry import dump, snapshot, state


async def browse(engine, tab, q, kind, page):
    params = dict(term=key(q), kind=kind, offset=page * 25)
    if tab == "history":
        sql = """SELECT revision,actor,action,summary,created_at,undo_of FROM characteristic_changes ORDER BY revision DESC"""
    elif tab == "definitions":
        sql = """SELECT d.*,coalesce((SELECT jsonb_agg(a ORDER BY a.name) FROM characteristic_aliases a
              WHERE a.definition_id=d.id AND a.status='active'),'[]') links
            FROM characteristic_definitions d WHERE d.status='active' AND
            (strpos(d.norm,:term)>0 OR EXISTS(SELECT FROM characteristic_aliases a
             WHERE a.definition_id=d.id AND a.status='active' AND strpos(a.norm,:term)>0))
            ORDER BY d.norm=:term DESC,d.norm,d.area"""
    else:
        sql = """SELECT * FROM (
        SELECT a.id, 'alias' kind,a.name,a.area,a.definition_id,d.name target,
            a.source,a.relation,a.role,a.scope,0 hits,'[]'::jsonb examples,'{}'::jsonb decision,a.norm
        FROM characteristic_aliases a JOIN characteristic_definitions d ON d.id=a.definition_id
        WHERE a.status='pending' AND a.source<>'semantic'
        UNION ALL SELECT d.id,'definition',d.name,d.area,NULL,d.spec->>'proposed_parent',d.source,
            '',d.spec->>'role',d.spec->>'scope',0,'[]','{}',d.norm FROM characteristic_definitions d
            WHERE d.status='pending' AND d.source<>'semantic'
        UNION ALL SELECT o.id,CASE WHEN o.decision->>'decision'='match' THEN 'alias'
                WHEN o.decision->>'decision'='no_match' THEN 'definition' ELSE 'ambiguous' END,
            o.name,o.area,cast(o.decision->>'candidate_id' as uuid),o.decision->>'target',
            'observation','',o.role,o.scope,o.hits,
            CASE WHEN o.principal='1c' OR o.expires_at<now() THEN '[]' ELSE coalesce((SELECT jsonb_agg(v)
              FROM jsonb_array_elements(o.examples) v WHERE v->>'expires' IS NULL OR (v->>'expires')::timestamptz>now()),'[]') END,o.decision,o.norm
        FROM characteristic_observations o WHERE o.state IN ('review','waiting')
          AND (o.expires_at IS NULL OR o.expires_at>now())
          AND NOT EXISTS(SELECT FROM characteristic_aliases a WHERE a.norm=o.norm AND a.area IN ('',o.area) AND a.status='active')
          AND NOT EXISTS(SELECT FROM characteristic_definitions d WHERE d.norm=o.norm AND d.area IN ('',o.area) AND d.status='active')
        ) w WHERE (:kind='' OR kind=:kind) AND (strpos(norm,:term)>0 OR strpos(lower(target),:term)>0)
        ORDER BY hits DESC,norm,id"""
    async with engine.begin() as conn:
        rev = await conn.scalar(text("SELECT revision FROM characteristic_registry FOR SHARE"))
        rows = [
            dict(r)
            for r in (await conn.execute(text(sql + " LIMIT 26 OFFSET :offset"), params)).mappings()
        ]
        duplicates = [
            dict(r)
            for r in (
                await conn.execute(
                    text("""SELECT a.name,a.id,b.name other,b.id other_id
            FROM characteristic_definitions a JOIN characteristic_definitions b
            ON b.norm='число '||substr(a.norm,12) AND b.area=a.area
            WHERE a.status='active' AND b.status='active' AND a.norm LIKE 'количество %'
            ORDER BY length(a.name),a.name LIMIT 50""")
                )
            ).mappings()
        ]
        return dict(revision=rev, rows=rows[:25], more=len(rows) > 25, duplicates=duplicates)


class Edit:
    def __init__(self, conn, rev, actor):
        self.conn, self.rev, self.actor = conn, rev, actor
        self.changes = []
        self.names = set()

    async def get(self, table, ident):
        row = (
            (
                await self.conn.execute(
                    text(f"SELECT * FROM characteristic_{table} WHERE id=:id FOR UPDATE"),
                    dict(id=UUID(str(ident))),
                )
            )
            .mappings()
            .one_or_none()
        )
        if not row:
            raise NotFound("Запись не найдена")
        return dict(row)

    async def put(self, table, row):
        ident = row["id"]
        prior = (
            (
                await self.conn.execute(
                    text(f"SELECT * FROM characteristic_{table} WHERE id=:id FOR UPDATE"),
                    dict(id=ident),
                )
            )
            .mappings()
            .one_or_none()
        )
        old = dict(prior) if prior else None
        row = dict(row, revision=self.rev, actor=self.actor)
        # В журнале только изменённые строки, без примеров и исходных документов.
        fields = ["name", "norm", "area", "status", "source", "revision", "actor"]
        fields += (
            ["spec", "redirect"]
            if table == "definitions"
            else ["definition_id", "relation", "role", "scope", "method", "score", "model"]
        )
        cols = ",".join(fields)
        changes = ",".join(f"{n}=excluded.{n}" for n in fields)
        await self.conn.execute(
            text(f"""INSERT INTO characteristic_{table}(id,{cols})
          SELECT id,{cols} FROM jsonb_populate_record(NULL::characteristic_{table},CAST(:entry AS jsonb)) WHERE true
          ON CONFLICT(id) DO UPDATE SET {changes},updated_at=now()"""),
            dict(entry=dump(row)),
        )
        self.changes.append(dict(table=table, id=ident, before=old))
        self.names.add(row["norm"])

    async def observation(self, ident, status):
        old = await self.get("observations", ident)
        self.changes.append(dict(table="observations", id=old["id"], before=old["state"]))
        await self.conn.execute(
            text("UPDATE characteristic_observations SET state=:s,revision=:r WHERE id=:i"),
            dict(i=old["id"], s=status, r=self.rev),
        )
        self.names.add(old["norm"])

    async def undo(self, rev):
        entry = (
            await self.conn.execute(
                text("SELECT action,changes FROM characteristic_changes WHERE revision=:r"),
                dict(r=rev),
            )
        ).one_or_none()
        if not entry or entry.action in ("import", "undo"):
            raise Conflict("Ревизия не допускает отмену")
        for change in reversed(entry.changes):
            t = change["table"]
            current = await self.get(t, change["id"])
            if current["revision"] != rev:
                raise Conflict("Сначала отмените более новое решение")
            if t == "observations":
                await self.observation(current["id"], change["before"])
            else:
                prior = change["before"] or dict(current, status="archived")
                prior["id"] = current["id"]
                if (
                    t == "definitions"
                    and prior["status"] != "active"
                    and await self.conn.scalar(
                        text(
                            "SELECT count(*) FROM characteristic_aliases WHERE definition_id=:id AND status='active'"
                        ),
                        dict(id=current["id"]),
                    )
                ):
                    raise Conflict("У характеристики есть более новые алиасы")
                await self.put(t, prior)

    async def alias(self, name, target, area, relation, role, scope, previous=None):
        d = await self.get("definitions", target)
        if d["status"] != "active" or d["area"] not in ("", area):
            raise Conflict("Цель неактивна или не подходит область")
        if not key(name) or key(name) == d["norm"]:
            raise Conflict("Укажите отдельное имя алиаса")
        if relation == "general" and not (role and scope):
            raise Conflict("Для группировки нужны роль и объект")
        await self.put(
            "aliases",
            dict(
                id=previous or uuid4(),
                name=name,
                norm=key(name),
                area=area,
                status="active",
                source="operator",
                method="review",
                definition_id=d["id"],
                relation=relation,
                role=role,
                scope=scope,
            ),
        )

    async def merge(self, ident, target):
        source = await self.get("definitions", ident)
        dest = await self.get("definitions", target)
        if (
            source["id"] == dest["id"]
            or source["area"] != dest["area"]
            or any(r["status"] != "active" or r["redirect"] for r in (source, dest))
        ):
            raise Conflict("Нельзя объединить эти определения")
        a, b = source["spec"], dest["spec"]
        if (
            a.get("role")
            and not a.get("custom_role")
            or a["value_type"] != b["value_type"]
            or not set(a["units"]) <= set(b["units"])
        ):
            raise Conflict("Нельзя потерять роль, тип или единицы при объединении")
        await self.put("definitions", dict(source, status="archived", redirect=dest["id"]))
        links = (
            await self.conn.execute(
                text(
                    "SELECT * FROM characteristic_aliases WHERE definition_id=:id AND status IN ('active','pending') FOR UPDATE"
                ),
                dict(id=source["id"]),
            )
        ).mappings()
        for row in links:
            await self.put("aliases", dict(row, definition_id=dest["id"]))
        await self.alias(source["name"], target, source["area"], "redirect", "", "")

    async def apply(self, data):
        action = data.action
        if action == "undo":
            await self.undo(data.undo_of)
            return
        if action == "merge":
            await self.merge(data.id, data.target)
            return
        if action == "batch":
            for ident in data.ids:
                r = await self.get("aliases", ident)
                if r["status"] != "pending":
                    raise Conflict("Проверьте состав группы заново")
                await self.alias(
                    r["name"],
                    r["definition_id"],
                    r["area"],
                    r["relation"],
                    r["role"],
                    r["scope"],
                    r["id"],
                )
            return
        item = await self.get(data.table, data.id) if data.id else None
        existing = None
        if item and data.table == "observations":
            await self.observation(
                data.id, {"reject": "rejected", "defer": "deferred"}.get(action, "resolved")
            )
            proposal = item["decision"].get("proposal")
            if proposal:
                proposal_row = await self.get(proposal["table"], proposal["id"])
                if proposal_row["status"] == "pending" and (proposal["table"], action) in (
                    ("aliases", "bind"),
                    ("definitions", "create"),
                ):
                    existing = proposal_row["id"]
                elif proposal_row["status"] == "pending" and action != "defer":
                    await self.put(
                        proposal["table"],
                        dict(proposal_row, status="rejected" if action == "reject" else "archived"),
                    )
        if action in ("reject", "disable", "defer"):
            if not item:
                raise Conflict("Не выбрана запись")
            if data.table != "observations":
                if data.table == "definitions" and item["status"] == "active":
                    raise Conflict("Определение используется")
                if item.get("relation") == "redirect":
                    raise Conflict("Отмените решение об объединении")
                await self.put(
                    data.table, dict(item, status="rejected" if action == "reject" else "archived")
                )
            return
        if data.area is None:
            raise Conflict("Явно выберите область действия")
        area = key(data.area)
        name = data.name.strip() or (item or {}).get("name", "")
        if not name:
            raise Conflict("Укажите название")
        if item and data.table != "observations":
            if item["status"] == "active":
                raise Conflict("Сначала отключите прежнее решение")
            if (action == "bind") != (data.table == "aliases"):
                await self.put(data.table, dict(item, status="archived"))
        if action == "bind":
            await self.alias(
                name,
                data.target,
                area,
                data.relation,
                data.role,
                data.scope,
                data.id if data.table == "aliases" else existing,
            )
        elif action == "create":
            if await self.conn.scalar(
                text(
                    "SELECT count(*) FROM characteristic_definitions WHERE norm=:n AND status='active'"
                ),
                dict(n=key(name)),
            ):
                raise Conflict("Каноническое имя уже занято")
            spec = dict(
                value_type=data.value_type,
                units=data.units,
                canonical_unit=data.unit or None,
                role=data.role,
                custom_role=True,
                scope=data.scope,
            )
            ident = data.id if data.table == "definitions" else existing
            await self.put(
                "definitions",
                dict(
                    id=ident or uuid4(),
                    name=name,
                    norm=key(name),
                    area=area,
                    spec=spec,
                    status="active",
                    source="operator",
                ),
            )


async def decide(engine, data, actor):
    async with engine.begin() as conn:
        header = await state(conn, True)
        if header["revision"] != data.revision:
            raise Conflict("Справочник изменён. Обновите список")
        edit = Edit(conn, data.revision + 1, actor)
        await edit.apply(data)
        if not edit.changes:
            raise Conflict("Нет изменений")
        Dictionary.from_snapshot(await snapshot(conn))
        if data.preview:
            result = dict(revision=data.revision, names=sorted(edit.names), count=len(edit.changes))
            if data.action == "batch":
                result["names"] = [
                    r[0]
                    for r in await conn.execute(
                        text("""SELECT a.name||' → '||d.name||' · '||
                    coalesce(nullif(a.area,''),'Все изделия') FROM characteristic_aliases a JOIN characteristic_definitions d ON d.id=a.definition_id
                    WHERE a.id=ANY(CAST(:ids AS uuid[])) ORDER BY a.name"""),
                        dict(ids=data.ids),
                    )
                ]
            await conn.rollback()
            return result
        names = sorted(edit.names)
        await conn.execute(
            text("""INSERT INTO characteristic_changes(revision,actor,action,changes,names,summary,undo_of)
            VALUES(:rev,:actor,:action,CAST(:changes AS jsonb),:names,:summary,:undo)"""),
            dict(
                rev=edit.rev,
                actor=actor,
                action=data.action,
                changes=dump(edit.changes),
                names=names,
                summary=", ".join(names)[:300],
                undo=data.undo_of,
            ),
        )
        await conn.execute(text("UPDATE characteristic_registry SET revision=:r"), dict(r=edit.rev))
        if data.action not in ("defer", "reject"):
            await conn.execute(
                text(
                    "INSERT INTO characteristic_refresh(id,revision,selector) VALUES(:i,:r,CAST(:s AS jsonb))"
                ),
                dict(i=uuid4(), r=edit.rev, s=dump({"names": names})),
            )
        return dict(revision=edit.rev, names=names)
