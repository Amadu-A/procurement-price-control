# migrations/versions/0029_index_delivery.py
"""Версии изменений и независимая доставка в рабочий и строящийся индексы."""

from alembic import op

revision = "0029"
down_revision = "0028"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout='4s'")
    # Очерёдность захвата совпадает с записью каталога. Нельзя принимать
    # изменения между переносом старого хвоста и включением зеркала.
    op.execute("""
        LOCK TABLE manufacturers, suppliers, supplier_sources, products, supplier_offers
        IN SHARE ROW EXCLUSIVE MODE
    """)
    op.execute("""
        ALTER TABLE product_index_changes
            ADD COLUMN version uuid NOT NULL DEFAULT gen_random_uuid(),
            ADD COLUMN first_changed_at timestamptz
    """)
    op.execute("UPDATE product_index_changes SET first_changed_at=changed_at")
    op.execute("""
        ALTER TABLE product_index_changes
            ALTER COLUMN first_changed_at SET DEFAULT clock_timestamp(),
            ALTER COLUMN first_changed_at SET NOT NULL
    """)
    op.execute("CREATE INDEX ix_index_fifo ON product_index_changes(changed_at, product_id)")
    op.execute("""
        CREATE TABLE product_index_builds (
            job_id uuid PRIMARY KEY, target text UNIQUE NOT NULL, previous text, pending bigint NOT NULL,
            started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            published_at timestamptz
        )
    """)
    # Не привязываем журнал к products по FK. Для удалённой карточки
    # остаётся обязательство удалить её точку, в том числе при откате.
    op.execute("""
        CREATE TABLE product_index_journal (
            product_id uuid PRIMARY KEY, version uuid NOT NULL,
            changed_at timestamptz NOT NULL, first_changed_at timestamptz NOT NULL,
            delivered_to uuid REFERENCES product_index_builds(job_id),
            delivered_at timestamptz, synced_at timestamptz
        )
    """)
    op.execute("""
        INSERT INTO product_index_journal(product_id, version, changed_at, first_changed_at)
        SELECT product_id, version, changed_at, first_changed_at FROM product_index_changes
    """)
    op.execute("""
        CREATE INDEX ix_index_journal_delivery
        ON product_index_journal(delivered_to, changed_at, product_id)
    """)
    op.execute("""
        CREATE FUNCTION product_index_version() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP='UPDATE' THEN
                NEW.version := gen_random_uuid();
                NEW.first_changed_at := OLD.first_changed_at;
            ELSE
                NEW.first_changed_at := NEW.changed_at;
            END IF;
            RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER index_stamp BEFORE INSERT OR UPDATE ON product_index_changes
        FOR EACH ROW EXECUTE FUNCTION product_index_version()
    """)
    # Триггер не читает таблицу поколений. Старая транзакция, начатая
    # ещё до регистрации сборки, обязана оставить ту же запись, что и новая.
    op.execute("""
        CREATE FUNCTION product_index_mirror() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            INSERT INTO product_index_journal AS j
                (product_id, version, changed_at, first_changed_at)
            VALUES (NEW.product_id, NEW.version, NEW.changed_at, NEW.first_changed_at)
            ON CONFLICT(product_id) DO UPDATE SET
                version = excluded.version, changed_at = excluded.changed_at,
                first_changed_at = CASE WHEN j.delivered_to IS NULL THEN j.first_changed_at
                                        ELSE excluded.changed_at END,
                delivered_to = NULL, delivered_at = NULL, synced_at = NULL;
            RETURN NULL;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER index_mirror AFTER INSERT OR UPDATE ON product_index_changes
        FOR EACH ROW EXECUTE FUNCTION product_index_mirror()
    """)
    _dependencies()


def _dependencies() -> None:
    # Дополняет 0009/0010. Смена суммы меняет UUID версии, но не
    # присутствие предложения в выборке и не содержимое точки.
    op.execute("""
        CREATE TRIGGER index_offer_presence
        AFTER UPDATE OF current_version_id, source_id, supplier_id, id ON supplier_offers
        FOR EACH ROW WHEN (
            (NEW.current_version_id IS NULL) <> (OLD.current_version_id IS NULL)
            OR NEW.source_id IS DISTINCT FROM OLD.source_id
            OR NEW.supplier_id IS DISTINCT FROM OLD.supplier_id
            OR NEW.id IS DISTINCT FROM OLD.id
        ) EXECUTE FUNCTION record_product_index_change()
    """)
    # При добавлении дочерней строки FK держит KEY SHARE. При переносе
    # предложения FK продавца и источника не меняются, берём их явно.
    # UPDATE справочника либо дождётся дочерней транзакции и учтёт её строки,
    # либо завершится раньше неё. Иначе можно пропустить новую карточку при
    # одновременном переименовании производителя или архивировании продавца.
    op.execute("""
        CREATE FUNCTION product_index_transfer() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM 1 FROM supplier_sources WHERE id=NEW.source_id FOR KEY SHARE;
            RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER index_transfer BEFORE UPDATE OF product_id ON supplier_offers
        FOR EACH ROW WHEN (OLD.product_id IS DISTINCT FROM NEW.product_id)
        EXECUTE FUNCTION product_index_transfer()
    """)
    op.execute("""
        CREATE FUNCTION product_index_dependencies() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_TABLE_NAME='manufacturers' THEN
                PERFORM 1 FROM manufacturers WHERE id=NEW.id FOR UPDATE;
                INSERT INTO product_index_changes(product_id)
                SELECT id FROM products WHERE manufacturer_id=NEW.id ORDER BY id
                ON CONFLICT(product_id) DO UPDATE SET changed_at=excluded.changed_at;
            ELSIF TG_TABLE_NAME='suppliers' THEN
                PERFORM 1 FROM suppliers WHERE id=NEW.id FOR UPDATE;
                -- У предложения составной FK к источнику, прямого FK к продавцу нет.
                PERFORM 1 FROM supplier_sources WHERE supplier_id=NEW.id ORDER BY id FOR UPDATE;
                INSERT INTO product_index_changes(product_id)
                SELECT DISTINCT product_id FROM supplier_offers
                WHERE supplier_id=NEW.id ORDER BY product_id
                ON CONFLICT(product_id) DO UPDATE SET changed_at=excluded.changed_at;
            ELSIF TG_TABLE_NAME='supplier_sources' THEN
                PERFORM 1 FROM supplier_sources WHERE id=NEW.id FOR UPDATE;
                INSERT INTO product_index_changes(product_id)
                SELECT DISTINCT product_id FROM supplier_offers
                WHERE source_id=NEW.id ORDER BY product_id
                ON CONFLICT(product_id) DO UPDATE SET changed_at=excluded.changed_at;
            ELSE
                INSERT INTO product_index_changes(product_id) VALUES (OLD.id), (NEW.id)
                ON CONFLICT(product_id) DO UPDATE SET changed_at=excluded.changed_at;
            END IF;
            RETURN NULL;
        END $$
    """)
    for table, columns in (
        ("manufacturers", ("name",)),
        ("suppliers", ("archived_at", "inn", "kpp")),
        ("supplier_sources", ("code", "supplier_id")),
        ("products", ("id",)),
    ):
        changed = " OR ".join(f"NEW.{c} IS DISTINCT FROM OLD.{c}" for c in columns)
        op.execute(f"""
            CREATE TRIGGER index_dependencies AFTER UPDATE OF {",".join(columns)} ON {table}
            FOR EACH ROW WHEN ({changed}) EXECUTE FUNCTION product_index_dependencies()
        """)


def downgrade() -> None:
    # Сохранить очередь при возврате на старый код. Не снимать с неё
    # записи заранее и не разрешать потерю истории выпущенной сборки.
    op.execute("SET LOCAL lock_timeout='4s'")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM product_index_builds) THEN
                RAISE EXCEPTION 'Сохраните журнал поколений. Для отката используйте алиас';
            END IF;
        END $$
    """)
    for table in ("manufacturers", "suppliers", "supplier_sources", "products"):
        op.execute(f"DROP TRIGGER index_dependencies ON {table}")
    op.execute("DROP FUNCTION product_index_dependencies()")
    op.execute("DROP TRIGGER index_transfer ON supplier_offers")
    op.execute("DROP FUNCTION product_index_transfer()")
    op.execute("DROP TRIGGER index_offer_presence ON supplier_offers")
    op.execute("DROP TRIGGER index_mirror ON product_index_changes")
    op.execute("DROP FUNCTION product_index_mirror()")
    op.execute("DROP TRIGGER index_stamp ON product_index_changes")
    op.execute("DROP FUNCTION product_index_version()")
    op.execute("DROP TABLE product_index_journal")
    op.execute("DROP TABLE product_index_builds")
    op.execute("DROP INDEX ix_index_fifo")
    op.execute(
        "ALTER TABLE product_index_changes DROP COLUMN version, DROP COLUMN first_changed_at"
    )
