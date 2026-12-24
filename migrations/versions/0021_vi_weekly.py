# migrations/versions/0021_vi_weekly.py
"""Перевод очереди на единый цикл с сохранением контрольных точек 0020."""

from alembic import op

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None


def upgrade():
    # Сроки остаются только для обратимости предыдущего выпуска. Перенос
    # просроченного остатка не должен разблокировать его без свежего ответа.
    op.execute("""UPDATE supplier_offers SET is_available_in_source=false,
        vi_state=vi_state || jsonb_build_object('status','expired','effective_quantity','0')
        WHERE vi_until<=now() AND is_available_in_source""")
    # Последнее безрезультатное уточнение уже выполнено до переключения.
    op.execute("""UPDATE supplier_offers o SET vi_state=o.vi_state || jsonb_build_object('unconfirmed',true)
      WHERE o.vi_state IS NOT NULL AND o.is_available_in_source AND EXISTS (
       SELECT FROM vi_results r JOIN vi_cycles c ON c.id=r.cycle_id
       WHERE c.source_id=o.source_id AND r.sku=o.source_item_key AND r.sku=r.term
       AND r.observed_at>(o.vi_state->>'checked_at')::timestamptz
       AND r.outcome IN ('unconfirmed','invalid','ambiguous','no_exact','truncated','repeated'))""")
    op.execute("DROP INDEX ix_vi_expiry")
    op.execute("ALTER TABLE supplier_offers RENAME vi_until TO vi_legacy_until")
    op.execute("DROP INDEX ix_vi_next")
    op.execute("ALTER TABLE vi_queries RENAME due TO legacy_due")
    op.execute("""ALTER TABLE vi_queries ALTER legacy_due DROP NOT NULL, ALTER legacy_due DROP DEFAULT,
        ADD plan_id uuid, ADD targets uuid[], ADD carry boolean NOT NULL DEFAULT false,
        ADD requests integer NOT NULL DEFAULT 0""")
    op.execute("""UPDATE vi_queries SET carry=true WHERE origin IN ('lost','control','extra')
                   AND (legacy_due<=now() OR position>0)""")
    op.execute("""CREATE INDEX ix_vi_next ON vi_queries(plan_id,priority,key)
                   WHERE cycle_id IS DISTINCT FROM plan_id""")
    op.execute("CREATE INDEX ix_vi_requests_cycle ON vi_requests(cycle_id,started)")
    op.execute(
        "CREATE INDEX ix_vi_result_card ON vi_results(cycle_id,product_id) WHERE product_id IS NOT NULL"
    )
    op.execute("""CREATE TABLE vi_sections(
        source_id uuid NOT NULL REFERENCES supplier_sources(id), origin text NOT NULL,
        node text, parent text, path text[] NOT NULL, snapshot uuid REFERENCES price_lists(id),
        UNIQUE NULLS NOT DISTINCT(source_id,origin,node,path))""")
    op.execute("""CREATE TABLE vi_page_cache(
        cycle_id uuid REFERENCES vi_cycles(id), term text NOT NULL, position int NOT NULL,
        observed timestamptz NOT NULL, payload jsonb NOT NULL,
        PRIMARY KEY(cycle_id,term,position))""")


def downgrade():
    op.execute("""DO $$ BEGIN
      IF EXISTS(SELECT FROM vi_cycles WHERE status IN ('queued','running')) OR EXISTS(SELECT FROM vi_page_cache)
      OR EXISTS(SELECT FROM supplier_offers WHERE vi_state->>'unconfirmed'='true' AND is_available_in_source)
      THEN RAISE EXCEPTION 'Остановите ВИ, обработайте сохранённые страницы и неподтверждённые котировки';
      END IF;
    END $$""")
    op.drop_table("vi_page_cache")
    op.drop_table("vi_sections")
    op.execute("DROP INDEX ix_vi_result_card")
    op.execute("DROP INDEX ix_vi_requests_cycle")
    op.execute("DROP INDEX ix_vi_next")
    op.execute("ALTER TABLE vi_queries RENAME legacy_due TO due")
    op.execute("UPDATE vi_queries SET due=now() WHERE due IS NULL OR plan_id IS NOT NULL")
    op.execute("""ALTER TABLE vi_queries ALTER due SET DEFAULT now(), ALTER due SET NOT NULL,
      DROP plan_id,DROP targets,DROP carry,DROP requests""")
    op.execute("CREATE INDEX ix_vi_next ON vi_queries(source_id,priority,due,key)")
    op.execute("ALTER TABLE supplier_offers RENAME vi_legacy_until TO vi_until")
    op.execute("""UPDATE supplier_offers SET vi_until=CASE WHEN vi_state IS NOT NULL
       AND is_available_in_source THEN (vi_state->>'checked_at')::timestamptz + interval '9 days' END
       WHERE vi_until IS NOT NULL OR vi_state IS NOT NULL""")
    op.execute("CREATE INDEX ix_vi_expiry ON supplier_offers(vi_until) WHERE vi_until IS NOT NULL")
