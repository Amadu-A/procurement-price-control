# app/infrastructure/database/term_observations.py
"""Пакетная очередь уникальных неразрешённых имён. Примеры документа живут не дольше задания."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy import text

from app.domain.characteristics import dictionary
from app.domain.terms import key, stable
from app.infrastructure.database.term_registry import dump, state


def group(f, principal):
    name = (f.get("original_name") or f["name"]).strip()[:250]
    unit = f.get("unit")
    family = dictionary().unit(unit)[1] if unit else ""
    role = key(f.get("role") or "")
    if role == key(name):
        role = ""
    fields = [key(name), key(f.get("area") or ""), role, key(f.get("scope") or ""), family]
    return dict(
        zip(("norm", "area", "role", "scope", "family"), fields, strict=True),
        name=name,
        principal=principal,
        id=stable(principal, *fields),
    )


async def record(conn, events, principal="catalog", expires=None):
    rows = {}
    seen = {}
    refs = {}
    for source, ref, f in events:
        if f.get("definition_id") or f.get("resolution") != "original":
            continue
        r = group(f, principal)
        ident = r["id"]
        refs.setdefault(ident, []).append(f)
        rows[ident] = r
        event = stable(
            ident, source, ref, str(f["value"]), f.get("unit") or "", f.get("operator", "=")
        )
        example = dict(
            expires=expires.isoformat() if expires else None,
            source=source,
            ref=ref,
            value=str(f["value"])[:100],
            unit=f.get("unit"),
            operator=f.get("operator", "="),
            evidence=str(f.get("evidence") or "")[:180],
        )
        seen[event] = dict(id=ident, event=event, example=example)
    if not rows:
        return {}
    args = dict(
        rows=dump(list(rows.values())),
        events=dump(list(seen.values())),
        rev=dictionary().revision,
        expires=expires,
    )
    await conn.execute(
        text("""INSERT INTO characteristic_observations
        (id,name,norm,area,role,scope,family,principal,revision,expires_at)
        SELECT *, :rev,:expires FROM jsonb_to_recordset(CAST(:rows AS jsonb))
        r(id uuid,name text,norm text,area text,role text,scope text,family text,principal text)
        ORDER BY id ON CONFLICT DO NOTHING"""),
        args,
    )
    await conn.execute(
        text("""WITH events AS (
        SELECT * FROM jsonb_to_recordset(CAST(:events AS jsonb)) e(id uuid,event uuid,example jsonb)
        ), fresh AS (INSERT INTO characteristic_events(event,observation_id,expires_at)
        SELECT event,id,:expires FROM events ORDER BY event ON CONFLICT DO NOTHING RETURNING event),
        added AS (SELECT id,count(*) n,jsonb_agg(example ORDER BY event) items FROM events JOIN fresh USING(event) GROUP BY id)
        UPDATE characteristic_observations o SET hits=hits+a.n,updated_at=now(),
        expires_at=greatest(o.expires_at,:expires),
        examples=jsonb_path_query_array(a.items || coalesce((SELECT jsonb_agg(v) FROM jsonb_array_elements(o.examples) v
         WHERE v->>'expires' IS NULL OR (v->>'expires')::timestamptz>now()),'[]'::jsonb),'$[0 to 2]')
        FROM added a WHERE o.id=a.id"""),
        args,
    )
    return refs


class Observations:
    def __init__(self, engine, settings):
        self.engine, self.s = engine, settings

    async def document(self, job, features):
        expiry = (job.get("created_at") or datetime.now(UTC)) + timedelta(
            hours=self.s.spec_retention_hours
        )
        source = "1c" if job.get("actor") == "1c" else "excel"
        events = [
            (source, f"{job['id']}/{row}", f)
            for row, v in features.items()
            for f in v["characteristics"]
        ]
        async with self.engine.begin() as conn:
            return await record(conn, events, source, expiry)

    async def take(self, limit, ids=None):
        opts = dict(
            ids=list(ids or []),
            limit=limit,
            lease=self.s.characteristic_timeout + 20,
            rev=dictionary().revision,
            version=self.s.spec_embedding_model + "/" + self.s.spec_vlm_model + "/1",
        )
        async with self.engine.begin() as conn:
            return [
                dict(r)
                for r in (
                    await conn.execute(
                        text("""WITH batch AS (
                SELECT id FROM characteristic_observations o WHERE
                 ((state='waiting' AND retry_at<=now()) OR (state='review' AND
                 (revision<>:rev OR decision->>'version'<>:version))) AND
                 (expires_at IS NULL OR expires_at>now()) AND
                 (cardinality(CAST(:ids AS uuid[]))=0 OR id=ANY(CAST(:ids AS uuid[])))
                 ORDER BY retry_at,id LIMIT :limit FOR UPDATE SKIP LOCKED)
                 UPDATE characteristic_observations o SET retry_at=now()+:lease*least(16,1+attempts)*interval '1 second',
                    attempts=attempts+1,state='waiting'
                 FROM batch b WHERE o.id=b.id RETURNING o.*"""),
                        opts,
                    )
                ).mappings()
            ]

    async def current(self, ids):
        async with self.engine.connect() as conn:
            return {
                str(r.id): r.decision
                for r in await conn.execute(
                    text("""SELECT id,decision FROM characteristic_observations
              WHERE state='review' AND revision=:rev AND id=ANY(CAST(:ids AS uuid[]))"""),
                    dict(ids=list(ids), rev=dictionary().revision),
                )
            }

    async def complete(self, batch, answers):
        async with self.engine.begin() as conn:
            rev = (await state(conn, True))["revision"]
            if rev != dictionary().revision:
                return
            for row, decision in zip(batch, answers, strict=True):
                args = dict(id=row["id"], attempt=row["attempts"], rev=rev)
                old = await conn.scalar(
                    text("""SELECT decision FROM characteristic_observations
                    WHERE id=:id AND state='waiting' AND attempts=:attempt FOR UPDATE"""),
                    args,
                )
                if old is None:
                    continue
                decision.update(
                    version=self.s.spec_embedding_model + "/" + self.s.spec_vlm_model + "/1"
                )
                if old.get("proposal"):
                    prev = old["proposal"]
                    if prev["table"] in ("aliases", "definitions"):
                        await conn.execute(
                            text(
                                f"UPDATE characteristic_{prev['table']} SET status='archived' WHERE id=:i AND status='pending'"
                            ),
                            dict(i=prev["id"]),
                        )
                choice = decision["decision"]
                if choice in ("match", "no_match"):
                    await proposal(conn, row, decision, rev)
                await conn.execute(
                    text("""UPDATE characteristic_observations SET decision=CAST(:data AS jsonb),
                  state=:state,revision=:rev,attempts=0,updated_at=now() WHERE id=:id"""),
                    dict(
                        args,
                        data=dump(decision),
                        state="resolved" if choice == "exact" else "review",
                    ),
                )

    async def clean(self):
        async with self.engine.begin() as conn:
            await conn.execute(text("DELETE FROM characteristic_events WHERE expires_at<now()"))
            await conn.execute(
                text(
                    "UPDATE characteristic_observations SET examples='[]' WHERE expires_at<now() AND examples<>'[]'"
                )
            )


async def proposal(conn, row, decision, rev):
    args = dict(id=uuid4(), name=row["name"], norm=row["norm"], area=row["area"], rev=rev)
    if decision["decision"] == "match":
        table = "aliases"
        await conn.execute(
            text("""INSERT INTO characteristic_aliases
          (id,name,norm,area,definition_id,status,source,revision,actor,method,score,model)
          VALUES(:id,:name,:norm,:area,:target,'pending','semantic',:rev,'worker',:method,:score,:model)"""),
            dict(
                args,
                target=decision["candidate_id"],
                score=decision["score"],
                model=decision["version"],
                method=decision["method"],
            ),
        )
    else:
        table = "definitions"
        await conn.execute(
            text("""INSERT INTO characteristic_definitions
          (id,name,norm,area,spec,status,source,revision,actor)
          VALUES(:id,:name,:norm,:area,CAST(:spec AS jsonb),'pending','semantic',:rev,'worker')"""),
            dict(
                args,
                spec=dump(
                    dict(
                        value_type="literal",
                        units=[],
                        canonical_unit=None,
                        role=row["role"],
                        scope=row["scope"],
                    )
                ),
            ),
        )
    decision.update(proposal=dict(table=table, id=args["id"]))
