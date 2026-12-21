-- app/infrastructure/database/petrovich_deploy.sql
-- Сеанс psql удерживает запрет новых стартов до конца переключения. Разрыв связи снимает его.
SET lock_timeout = '2s';
SET statement_timeout = '8s';
SET idle_session_timeout = '15min';
SET idle_in_transaction_session_timeout = '15min';
SELECT pg_try_advisory_lock(hashtextextended('procurement:listing:deployment:petrovich', 0)) AS acquired \gset
\if :acquired
\else
    \echo busy
    \quit
\endif

BEGIN;
DO $guard$
BEGIN
    IF to_regclass('supplier_sources') IS NOT NULL AND to_regclass('processing_jobs') IS NOT NULL THEN
        -- Сериализуемся с enqueue, control и schedule_due текущей и предыдущей версий.
        PERFORM id FROM supplier_sources WHERE adapter='petrovich' FOR UPDATE NOWAIT;
        IF EXISTS (
            SELECT 1 FROM supplier_sources s JOIN processing_jobs j ON j.source_id=s.id
            WHERE s.adapter='petrovich' AND j.status IN ('queued', 'running')
        ) OR EXISTS (
            SELECT 1 FROM supplier_sources WHERE adapter='petrovich'
            AND NOT pg_try_advisory_xact_lock(hashtextextended('procurement:listing:' || id::text, 0))
        ) THEN
            RAISE EXCEPTION 'Занят обход Петровича или его сеанс';
        END IF;
    END IF;
END;
$guard$;
-- Только при переходе со старых образов без общей блокировки сохраняем строку до
-- замены worker. При штатных обновлениях не препятствуем DDL и запуску других серий.
\if :legacy
\else
    COMMIT;
\endif
\echo guarded
