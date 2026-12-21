-- scripts/active-catalog.sql
-- Снимок для сверки счётчиков. Столбцы с суффиксами 1 и 2 — до и после исключения прежней серии.
\set ON_ERROR_STOP on
\pset pager off
BEGIN READ ONLY;
SET TRANSACTION ISOLATION LEVEL REPEATABLE READ;
SET LOCAL statement_timeout='100s';
SET LOCAL max_parallel_workers_per_gather=0;
SET LOCAL work_mem='96MB';
SET LOCAL TIME ZONE 'UTC';
\timing on
SELECT revision FROM catalog_cache_revision;
SELECT now(),pg_current_snapshot(),version_num FROM alembic_version;
SELECT count(*),max(accepted_at),md5(string_agg(id::text,',' ORDER BY id)) revision FROM price_lists WHERE is_current;
SELECT count(*),max(accepted_at) FROM price_lists;
SELECT count(*),count(*) FILTER(WHERE archived_at IS NULL) FROM suppliers;
WITH x AS (
 SELECT p.id, o.id oid, o.supplier_id,
 o.is_available_in_source AS available,
 o.is_available_in_source AND s.archived_at IS NULL AS live,
 (src.code='vi-xlsx' AND s.inn='7722753969' AND s.kpp='772301001') IS TRUE AS old,
 (src.code='main' AND s.inn='7722753969' AND s.kpp='772301001') IS TRUE AS vi,
 o.current_version_id IS NOT NULL AS versioned
 FROM products p LEFT JOIN supplier_offers o ON o.product_id=p.id
 LEFT JOIN suppliers s ON s.id=o.supplier_id
 LEFT JOIN supplier_sources src ON src.id=o.source_id AND src.supplier_id=s.id
 WHERE p.archived_at IS NULL
), t AS (
 SELECT id, count(oid) n, count(*) FILTER(WHERE available) avail, count(*) FILTER(WHERE live) orig,
 count(*) FILTER(WHERE live AND NOT old AND versioned) actual,
 count(DISTINCT supplier_id) FILTER(WHERE live) sellers,
 count(DISTINCT supplier_id) FILTER(WHERE live AND NOT old AND versioned) real,
 bool_or(live AND old) legacy,bool_or(live AND vi) main,
 count(*) FILTER(WHERE live AND NOT versioned) noversion
 FROM x GROUP BY id
)
SELECT sellers,real,CASE WHEN n=0 THEN 'empty' WHEN avail=0 THEN 'removed' WHEN orig=0 THEN 'archived' WHEN legacy AND main THEN 'both' WHEN legacy THEN 'legacy' ELSE 'other' END reason,
 count(*) p,sum(avail) available,sum(orig) o1,sum(actual) o2,sum(sellers) u1,sum(real) u2,sum(noversion)
 FROM t GROUP BY GROUPING SETS ((1,2,3),()) ORDER BY 1,2,3;
WITH x AS (
 SELECT o.supplier_id,p.id,count(*) n,count(distinct o.source_id) srcs
 FROM products p JOIN supplier_offers o ON o.product_id=p.id JOIN suppliers s ON s.id=o.supplier_id
 JOIN supplier_sources src ON src.id=o.source_id AND src.supplier_id=s.id
 WHERE p.archived_at IS NULL AND s.archived_at IS NULL AND o.is_available_in_source IS TRUE
 AND o.current_version_id IS NOT NULL
 AND (src.code='vi-xlsx' AND s.inn='7722753969' AND s.kpp='772301001') IS NOT TRUE
 GROUP BY o.supplier_id,p.id
)
SELECT s.name,count(*),sum(n),count(*) FILTER(WHERE n>1),sum(n-1),sum(n*(n-1)/2),max(n),count(*) FILTER(WHERE srcs>1)
 FROM x JOIN suppliers s ON s.id=x.supplier_id GROUP BY GROUPING SETS ((s.name,s.id),()) ORDER BY 5 DESC;
SELECT src.code,count(*),count(*) FILTER(WHERE o.is_available_in_source) FROM supplier_offers o JOIN supplier_sources src ON src.id=o.source_id
 WHERE NOT EXISTS (SELECT 1 FROM price_lists pl WHERE pl.source_id=o.source_id AND is_current) GROUP BY 1;
SELECT id,name FROM products p WHERE p.archived_at IS NULL AND NOT EXISTS(SELECT 1 FROM supplier_offers o WHERE o.product_id=p.id) LIMIT 3;
SELECT p.id,p.name FROM products p JOIN supplier_offers o ON o.product_id=p.id JOIN supplier_sources src ON src.id=o.source_id
 WHERE p.archived_at IS NULL AND src.code='vi-xlsx' AND NOT EXISTS(SELECT 1 FROM supplier_offers o2 WHERE o2.product_id=p.id AND o2.is_available_in_source AND o2.source_id<>o.source_id) LIMIT 3;
-- Сколько снятых предложений объясняют исключение целых карточек.
SELECT s.name,src.code,count(o.id), count(distinct o.product_id)
FROM supplier_offers o JOIN products p ON p.id=o.product_id JOIN suppliers s ON s.id=o.supplier_id
JOIN supplier_sources src ON src.id=o.source_id WHERE p.archived_at IS NULL
AND NOT o.is_available_in_source AND NOT EXISTS (
    SELECT 1 FROM supplier_offers u WHERE u.product_id=p.id AND u.is_available_in_source)
GROUP BY 1,2 ORDER BY 3 DESC;
-- Присутствие неактуальных кодов в индексе артикула до LIMIT.
WITH code AS (
    SELECT o.product_id,o.supplier_article FROM supplier_offers o JOIN supplier_sources src ON src.id=o.source_id
    JOIN products p ON p.id=o.product_id WHERE src.code='vi-xlsx' AND p.archived_at IS NULL
    AND nullif(o.supplier_article,'') IS NOT NULL AND NOT EXISTS(
        SELECT 1 FROM supplier_offers n WHERE n.product_id=o.product_id AND n.source_id<>o.source_id AND n.is_available_in_source)
)
SELECT count(*),count(DISTINCT spec_article(supplier_article)) FROM code;
COMMIT;
