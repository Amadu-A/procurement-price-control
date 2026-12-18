# app/infrastructure/database/agreements.py
"""Сохранение неизменяемых ревизий соглашений и правил скидок."""

from datetime import date
from uuid import UUID, uuid4

from sqlalchemy import func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.infrastructure.database.jobs import Conflict, NotFound, log
from app.infrastructure.database.product_identity import canonical_id, catalog_lock
from app.infrastructure.database.schema import (
    agreement_revisions,
    agreements,
    rules,
    scopes,
    suppliers,
)


class AgreementRepository:
    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine

    async def write(
        self,
        details: dict,
        rule_values: list[dict],
        actor: str,
        ident: UUID | None = None,
    ) -> dict:
        async with self.engine.begin() as conn:
            await catalog_lock(conn, shared=True)
            if (
                await conn.scalar(
                    select(suppliers.c.id)
                    .where(
                        suppliers.c.id == details["supplier_id"],
                    )
                    .with_for_update()
                )
                is None
            ):
                raise NotFound("Поставщик не найден")
            if ident is None:
                ident = uuid4()
                revision = 1
                await conn.execute(
                    insert(agreements).values(
                        id=ident, supplier_id=details["supplier_id"], revision=revision
                    )
                )
            else:
                row = (
                    (
                        await conn.execute(
                            select(agreements)
                            .where(
                                agreements.c.id == ident,
                            )
                            .with_for_update()
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
                if not row:
                    raise NotFound("Соглашение не найдено")
                if details["supplier_id"] != row["supplier_id"]:
                    raise Conflict("Поставщика соглашения нельзя изменить")
                revision = row["revision"] + 1
                if "file_path" not in details:
                    previous = (
                        (
                            await conn.execute(
                                select(
                                    agreement_revisions.c.file_path,
                                    agreement_revisions.c.file_sha256,
                                ).where(
                                    agreement_revisions.c.agreement_id == ident,
                                    agreement_revisions.c.revision == row["revision"],
                                )
                            )
                        )
                        .mappings()
                        .one()
                    )
                    details.update(previous)
                await conn.execute(
                    update(agreements)
                    .where(agreements.c.id == ident)
                    .values(
                        revision=revision,
                        updated_at=func.now(),
                    )
                )
            revision_id = uuid4()
            await conn.execute(
                insert(agreement_revisions).values(
                    id=revision_id,
                    agreement_id=ident,
                    revision=revision,
                    **{k: v for k, v in details.items() if k != "supplier_id"},
                )
            )
            for rule in rule_values:
                rule_id = uuid4()
                await conn.execute(
                    insert(rules).values(
                        id=rule_id,
                        revision_id=revision_id,
                        **{k: v for k, v in rule.items() if k != "scopes"},
                    )
                )
                if rule["scopes"]:
                    prepared = []
                    for scope in rule["scopes"]:
                        if pid := scope.get("product_id"):
                            scope = {**scope, "product_id": await canonical_id(conn, pid)}
                        prepared.append({"id": uuid4(), "rule_id": rule_id, **scope})
                    await conn.execute(
                        insert(scopes),
                        prepared,
                    )
            await log(
                conn,
                "agreement_update",
                actor,
                "succeeded",
                object_id=ident,
                supplier_id=details["supplier_id"],
            )
        return {"id": ident, "revision": revision}

    async def list_current(self, supplier_id: UUID | None = None) -> list[dict]:
        fields = [
            c for c in agreement_revisions.c if c.name not in {"id", "file_path", "created_at"}
        ]
        stmt = (
            select(
                agreements.c.id,
                agreements.c.supplier_id,
                suppliers.c.name.label("supplier_name"),
                agreement_revisions.c.id.label("revision_id"),
                agreement_revisions.c.file_path.is_not(None).label("has_document"),
                *fields,
            )
            .join(
                agreements,
                (agreements.c.id == agreement_revisions.c.agreement_id)
                & (agreements.c.revision == agreement_revisions.c.revision),
            )
            .join(suppliers, agreements.c.supplier_id == suppliers.c.id)
        )
        if supplier_id:
            stmt = stmt.where(agreements.c.supplier_id == supplier_id)
        async with self.engine.connect() as conn:
            rows = [
                dict(r)
                for r in (
                    await conn.execute(stmt.order_by(agreements.c.updated_at.desc()).limit(200))
                ).mappings()
            ]
            all_rules = await self.rules_for(conn, [r["revision_id"] for r in rows])
        grouped = {}
        for rule in all_rules:
            grouped.setdefault(rule["revision_id"], []).append(rule)
        today = date.today()
        for row in rows:
            row["rules"] = grouped.get(row["revision_id"], [])
            row["active"] = (
                row["enabled"]
                and (row["valid_from"] is None or row["valid_from"] <= today)
                and (row["valid_until"] is None or row["valid_until"] >= today)
            )
        return rows

    async def file(self, ident: UUID) -> str:
        async with self.engine.connect() as conn:
            path = await conn.scalar(
                select(agreement_revisions.c.file_path)
                .join(
                    agreements,
                    (agreements.c.id == agreement_revisions.c.agreement_id)
                    & (agreements.c.revision == agreement_revisions.c.revision),
                )
                .where(agreements.c.id == ident)
            )
        if not path:
            raise NotFound("Документ не прикреплён")
        return path

    async def effective_rules(self, conn: AsyncConnection, supplier_ids: set) -> dict:
        rows = (
            (
                await conn.execute(
                    select(
                        agreement_revisions,
                        agreements.c.supplier_id,
                    )
                    .join(
                        agreements,
                        (agreements.c.id == agreement_revisions.c.agreement_id)
                        & (agreements.c.revision == agreement_revisions.c.revision),
                    )
                    .where(
                        agreements.c.supplier_id.in_(supplier_ids),
                    )
                )
            )
            .mappings()
            .all()
        )
        parent = {row["id"]: row for row in rows}
        result = {}
        for rule in await self.rules_for(conn, list(parent)):
            rev = parent[rule["revision_id"]]
            for name in (
                "valid_from",
                "valid_until",
                "organization_guid",
                "project_code",
                "contract_guid",
            ):
                rule[name] = rev[name]
            rule["agreement_enabled"] = rev["enabled"]
            rule["agreement_date"] = (
                rev["signed_date"] or rev["valid_from"] or rev["created_at"].date()
            )
            result.setdefault(rev["supplier_id"], []).append(rule)
        return result

    @staticmethod
    async def rules_for(conn: AsyncConnection, revision_ids: list[UUID]) -> list[dict]:
        if not revision_ids:
            return []
        found = [
            dict(r)
            for r in (
                await conn.execute(
                    select(rules)
                    .where(
                        rules.c.revision_id.in_(revision_ids),
                    )
                    .order_by(rules.c.priority.desc())
                )
            ).mappings()
        ]
        links = {}
        for row in (
            await conn.execute(
                select(scopes).where(
                    scopes.c.retired_at.is_(None),
                    scopes.c.rule_id.in_([r["id"] for r in found]),
                )
            )
        ).mappings():
            links.setdefault(row["rule_id"], []).append(
                {k: v for k, v in row.items() if v is not None and k not in {"id", "rule_id"}}
            )
        for rule in found:
            rule["scopes"] = links.get(rule["id"], [])
        return found
