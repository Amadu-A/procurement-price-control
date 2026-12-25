# migrations/versions/0027_catalog_stats.py
"""Живой порядок карточек, точные размеры выборок и отдельный снимок шапки."""

from alembic import op

revision = "0027"
down_revision = "0026"
branch_labels = None
depends_on = None

# Новые таблицы не участвуют в импорте исходных цен. Во время заполнения
# триггеры запоминают только ключи, изменённые после установки перехвата.
_TABLES = (
    """CREATE TABLE IF NOT EXISTS catalog_live (
      id uuid PRIMARY KEY, name text NOT NULL, maker uuid,
      sellers uuid[] NOT NULL, sources uuid[] NOT NULL,
      shared boolean NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS catalog_sizes (
      scope text NOT NULL, key uuid NOT NULL, products bigint NOT NULL, offers bigint NOT NULL,
      PRIMARY KEY (scope, key)
    )""",
    """CREATE TABLE IF NOT EXISTS catalog_generation (
      singleton boolean PRIMARY KEY CHECK(singleton), ready boolean NOT NULL DEFAULT false,
      generation bigint NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS catalog_directory (
      singleton boolean PRIMARY KEY CHECK(singleton), revision bigint NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS catalog_dirty (id uuid PRIMARY KEY)""",
    """CREATE TABLE IF NOT EXISTS catalog_stats (
      singleton boolean PRIMARY KEY CHECK(singleton), started_at timestamptz,
      sampled_at timestamptz, published_at timestamptz, checked_at timestamptz,
      revision bigint, generation bigint, products bigint, offers bigint, suppliers bigint,
      per_supplier jsonb, runs bigint NOT NULL DEFAULT 0, skips bigint NOT NULL DEFAULT 0,
      failures bigint NOT NULL DEFAULT 0, last_error text
    )""",
    "INSERT INTO catalog_generation(singleton) VALUES(true) ON CONFLICT DO NOTHING",
    "INSERT INTO catalog_directory(singleton) VALUES(true) ON CONFLICT DO NOTHING",
    "INSERT INTO catalog_stats(singleton) VALUES(true) ON CONFLICT DO NOTHING",
)

# Зафиксированная для этой ревизии семантика active_offers.active_offer_sql().
# Повторы поставщика в массиве нужны для числа предложений, разные юрлица — для галочки.
_VIEW = """
CREATE OR REPLACE VIEW catalog_members AS
SELECT p.id,p.name,p.manufacturer_id AS maker,
       array_agg(o.supplier_id ORDER BY o.supplier_id) AS sellers,
       array_agg(o.source_id ORDER BY o.source_id) AS sources,
       count(DISTINCT o.supplier_id)>1 AS shared
FROM products p
JOIN supplier_offers o ON o.product_id=p.id
JOIN suppliers s ON s.id=o.supplier_id
JOIN supplier_sources src ON src.id=o.source_id AND src.supplier_id=s.id
WHERE p.archived_at IS NULL AND s.archived_at IS NULL
  AND o.current_version_id IS NOT NULL AND o.is_available_in_source IS TRUE
  AND (src.code='vi-xlsx' AND s.inn='7722753969' AND s.kpp='772301001') IS NOT TRUE
GROUP BY p.id
"""

# Один набор поправок на оператор SQL. В массиве одинаковые ключи расположены рядом.
# У нескольких тарифов одного продавца одна карточка, каждое предложение учитывается.
_DELTA = """
CREATE OR REPLACE FUNCTION catalog_delta() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  signum int := CASE TG_OP WHEN 'INSERT' THEN 1 ELSE -1 END;
  zero_id uuid := '00000000-0000-0000-0000-000000000000';
BEGIN
 IF NOT EXISTS (SELECT FROM affected) THEN RETURN NULL; END IF;
 INSERT INTO catalog_sizes AS dest(scope,key,products,offers)
 SELECT scope,key,n*signum,k*signum FROM (
   SELECT 'all' AS scope,zero_id AS key,count(*) AS n,sum(cardinality(sellers)) AS k FROM affected
   UNION ALL
   SELECT 'multi',zero_id,count(*),0 FROM affected WHERE shared
   UNION ALL
   SELECT 'maker',maker,count(*),0 FROM affected WHERE maker IS NOT NULL GROUP BY maker
   UNION ALL
   SELECT 'seller',v,count(*) FILTER (WHERE pos=1 OR sellers[pos-1]<>v),count(*)
     FROM affected CROSS JOIN LATERAL unnest(sellers) WITH ORDINALITY AS u(v,pos) GROUP BY v
   UNION ALL
   SELECT 'source',v,count(*) FILTER (WHERE pos=1 OR sources[pos-1]<>v),count(*)
     FROM affected CROSS JOIN LATERAL unnest(sources) WITH ORDINALITY AS u(v,pos) GROUP BY v
 ) changes ORDER BY scope,key
 ON CONFLICT(scope,key) DO UPDATE SET
  products=dest.products+EXCLUDED.products, offers=dest.offers+EXCLUDED.offers;
 RETURN NULL;
END $$"""

_REPLACE = """
CREATE OR REPLACE FUNCTION catalog_replace(keys uuid[]) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
 IF cardinality(keys) > 0 THEN
   DELETE FROM catalog_live WHERE id=ANY(keys);
   INSERT INTO catalog_live SELECT * FROM catalog_members WHERE id=ANY(keys);
   UPDATE catalog_generation SET generation=generation+1 WHERE singleton;
 END IF;
END $$"""

_CAPTURE = """
CREATE OR REPLACE FUNCTION catalog_capture() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
 keys uuid[];
 built boolean;
BEGIN
 IF TG_TABLE_NAME='supplier_offers' THEN
  IF TG_OP='INSERT' THEN
   SELECT array_agg(DISTINCT product_id) INTO keys FROM fresh
   WHERE current_version_id IS NOT NULL AND is_available_in_source;
  ELSIF TG_OP='DELETE' THEN
   SELECT array_agg(DISTINCT product_id) INTO keys FROM prior
   WHERE current_version_id IS NOT NULL AND is_available_in_source;
  ELSE
   WITH pairs AS (
    SELECT a.product_id x,b.product_id y FROM prior a FULL JOIN fresh b USING(id)
    WHERE (a.product_id,a.source_id,a.supplier_id,
           a.is_available_in_source AND a.current_version_id IS NOT NULL)
       IS DISTINCT FROM
          (b.product_id,b.source_id,b.supplier_id,
           b.is_available_in_source AND b.current_version_id IS NOT NULL)
   )
   SELECT array_agg(pid) INTO keys FROM (
      SELECT x pid FROM pairs UNION SELECT y FROM pairs
   ) q WHERE pid IS NOT NULL;
  END IF;
 ELSIF TG_TABLE_NAME='products' THEN
  SELECT array_agg(b.id) INTO keys FROM prior a JOIN fresh b USING(id)
   WHERE (a.name,a.archived_at,a.manufacturer_id)
      IS DISTINCT FROM (b.name,b.archived_at,b.manufacturer_id);
 ELSIF TG_TABLE_NAME='suppliers' THEN
  SELECT array_agg(DISTINCT o.product_id) INTO keys
   FROM (SELECT b.id FROM prior a JOIN fresh b USING(id)
      WHERE (a.archived_at,a.inn,a.kpp) IS DISTINCT FROM (b.archived_at,b.inn,b.kpp)) s
   JOIN supplier_offers o ON o.supplier_id=s.id AND o.is_available_in_source IS TRUE;
 ELSE
  SELECT array_agg(DISTINCT o.product_id) INTO keys
   FROM (SELECT b.id FROM prior a JOIN fresh b USING(id)
      WHERE (a.code,a.supplier_id) IS DISTINCT FROM (b.code,b.supplier_id)) s
   JOIN supplier_offers o ON o.source_id=s.id AND o.is_available_in_source IS TRUE;
 END IF;
 IF keys IS NULL THEN RETURN NULL; END IF;
 SELECT ready INTO built FROM catalog_generation WHERE singleton FOR UPDATE;
 IF built THEN
  PERFORM catalog_replace(keys);
 ELSE
  INSERT INTO catalog_dirty SELECT unnest(keys) ON CONFLICT DO NOTHING;
 END IF;
 RETURN NULL;
END $$"""

_DIRECTORY = """
CREATE OR REPLACE FUNCTION catalog_directory_changed() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 UPDATE catalog_directory SET revision=revision+1 WHERE singleton;
 RETURN NULL;
END $$"""

_CAPTURE_TABLES = ("products", "supplier_offers", "suppliers", "supplier_sources")
_DIRECTORY_EVENTS = {
    "suppliers": "INSERT OR DELETE OR UPDATE OF name,archived_at",
    "supplier_sources": "INSERT OR DELETE OR UPDATE OF name,supplier_id,kind,url,enabled,config",
    "manufacturers": "INSERT OR DELETE OR UPDATE OF name",
}


def _install():
    for sql in (*_TABLES, _VIEW, _DELTA, _REPLACE, _CAPTURE, _DIRECTORY):
        op.execute(sql)
    for action, ref in (("insert", "NEW"), ("delete", "OLD")):
        op.execute(f"""CREATE OR REPLACE TRIGGER count_live_{action} AFTER {action} ON catalog_live
        REFERENCING {ref} TABLE AS affected FOR EACH STATEMENT EXECUTE FUNCTION catalog_delta()""")
    for table in _CAPTURE_TABLES:
        op.execute(f"""CREATE OR REPLACE TRIGGER track_catalog_update AFTER UPDATE ON {table}
        REFERENCING OLD TABLE AS prior NEW TABLE AS fresh FOR EACH STATEMENT EXECUTE FUNCTION catalog_capture()""")
    for action, ref in (("insert", "NEW TABLE AS fresh"), ("delete", "OLD TABLE AS prior")):
        op.execute(f"""CREATE OR REPLACE TRIGGER track_catalog_{action} AFTER {action} ON supplier_offers
        REFERENCING {ref} FOR EACH STATEMENT EXECUTE FUNCTION catalog_capture()""")
    for table, events in _DIRECTORY_EVENTS.items():
        op.execute(f"""CREATE OR REPLACE TRIGGER track_directory AFTER {events} ON {table}
        FOR EACH STATEMENT EXECUTE FUNCTION catalog_directory_changed()""")


def upgrade():
    op.execute("SET LOCAL lock_timeout='4s'")
    _install()
    # Снимаем блокировки DDL исходных таблиц до чтения каталога. При прерывании
    # перехват остаётся в режиме накопления, повтор миграции безопасен.
    with op.get_context().autocommit_block():
        pass
    op.execute("SET LOCAL work_mem='96MB'")
    op.execute("INSERT INTO catalog_live SELECT * FROM catalog_members")
    for name, keys in (
        ("sort", "(name,id)"),
        ("shared", "(name,id) WHERE shared"),
        ("maker", "(maker,name,id) WHERE maker IS NOT NULL"),
        ("sellers", "USING gin(sellers)"),
        ("sources", "USING gin(sources)"),
    ):
        op.execute(f"CREATE INDEX ix_catalog_live_{name} ON catalog_live {keys}")
    op.execute("ANALYZE catalog_live")
    op.execute("SELECT ready FROM catalog_generation WHERE singleton FOR UPDATE")
    op.execute("SELECT catalog_replace(array_agg(id)) FROM catalog_dirty")
    op.execute("DELETE FROM catalog_dirty")
    op.execute("UPDATE catalog_generation SET ready=true,generation=generation+1")
    op.execute("ANALYZE catalog_sizes")


def downgrade():
    op.execute("SET LOCAL lock_timeout='4s'")
    for table in _DIRECTORY_EVENTS:
        op.execute(f"DROP TRIGGER IF EXISTS track_directory ON {table}")
    for table in _CAPTURE_TABLES:
        op.execute(f"DROP TRIGGER IF EXISTS track_catalog_update ON {table}")
    for action in ("insert", "delete"):
        op.execute(f"DROP TRIGGER IF EXISTS track_catalog_{action} ON supplier_offers")
    op.execute("DROP VIEW IF EXISTS catalog_members")
    for table in ("stats", "dirty", "directory", "generation", "sizes", "live"):
        op.execute(f"DROP TABLE IF EXISTS catalog_{table}")
    for signature in (
        "catalog_capture()",
        "catalog_replace(uuid[])",
        "catalog_delta()",
        "catalog_directory_changed()",
    ):
        op.execute(f"DROP FUNCTION IF EXISTS {signature}")
