# migrations/versions/0026_cbr_rates.py
"""Общий справочник ЦБ. При возврате на 0025 сохраняем снимки всех валют."""

from alembic import op

revision = "0026"
down_revision = "0025"
branch_labels = None
depends_on = None

_EUR = """
    SELECT day, coalesce(legacy, jsonb_build_object(
        'day', day, 'effective', effective, 'eur', unit_rate::text, 'url', url
    )) AS rate, received_at AS created_at
    FROM currency_rates WHERE source = 'CBR' AND code = 'EUR'
"""


def upgrade():
    op.execute("""DO $$ BEGIN
      IF to_regclass('currency_rates_0026_archive') IS NOT NULL THEN
        ALTER TABLE currency_rates_0026_archive RENAME TO currency_rates;
        ALTER TABLE currency_sync_0026_archive RENAME TO currency_sync;
      ELSE
        CREATE TABLE currency_rates (
          source text NOT NULL, day date NOT NULL, code text NOT NULL,
          effective date NOT NULL CHECK (effective <= day),
          nominal integer CHECK (nominal > 0),
          raw_value numeric CHECK (raw_value > 0 AND raw_value < 'Infinity'::numeric),
          unit_rate numeric NOT NULL CHECK (unit_rate > 0 AND unit_rate < 'Infinity'::numeric),
          received_at timestamptz NOT NULL, url text NOT NULL, legacy jsonb,
          PRIMARY KEY (source, day, code),
          CHECK ((nominal IS NOT NULL AND raw_value IS NOT NULL)
             OR (legacy IS NOT NULL AND nominal IS NULL AND raw_value IS NULL))
        );
        CREATE TABLE currency_sync (
          day date PRIMARY KEY, attempts integer NOT NULL DEFAULT 0,
          retry_at timestamptz DEFAULT now(), last_error text,
          checked_at timestamptz, digest text, bulletin bytea
        );
      END IF;
    END $$""")
    op.execute("LOCK TABLE adl_eur_rates IN ACCESS EXCLUSIVE MODE")
    op.execute("""INSERT INTO currency_rates(source,day,code,effective,unit_rate,received_at,url,legacy)
        SELECT 'CBR', day, 'EUR', (rate->>'effective')::date,
               (rate->>'eur')::numeric, created_at, rate->>'url', rate
        FROM adl_eur_rates ON CONFLICT DO NOTHING""")
    op.execute(f"""DO $$ BEGIN
      IF EXISTS(SELECT * FROM adl_eur_rates EXCEPT {_EUR})
        OR EXISTS(SELECT FROM adl_eur_rates WHERE (rate->>'day')::date IS DISTINCT FROM day)
      THEN RAISE EXCEPTION 'Не удалось сверить историю EUR'; END IF;
    END $$""")
    op.drop_table("adl_eur_rates")
    op.execute(f"CREATE VIEW adl_eur_rates AS {_EUR}")


def downgrade():
    op.execute("DROP VIEW adl_eur_rates")
    op.execute("""CREATE TABLE adl_eur_rates (
        day date PRIMARY KEY, rate jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT now())""")
    op.execute(f"INSERT INTO adl_eur_rates {_EUR}")
    op.rename_table("currency_rates", "currency_rates_0026_archive")
    op.rename_table("currency_sync", "currency_sync_0026_archive")
