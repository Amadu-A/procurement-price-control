# migrations/versions/0015_characteristic_registry.py
"""Справочник свойств, обратимые решения и очередь изменений поисковых представлений."""

from alembic import op

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""CREATE TABLE characteristic_registry(
        singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton),
        revision bigint NOT NULL DEFAULT 0, version integer NOT NULL DEFAULT 0,
        policy integer NOT NULL DEFAULT 0, normalization jsonb NOT NULL DEFAULT '{}',
        digest text, indexed bigint NOT NULL DEFAULT 0, collection text, previous text,
        index_error text, model jsonb, build jsonb
    )""")
    op.execute("INSERT INTO characteristic_registry DEFAULT VALUES")
    common = """id uuid PRIMARY KEY, name text NOT NULL CHECK(btrim(name)<>''), norm text NOT NULL,
        area text NOT NULL DEFAULT '', status text NOT NULL CHECK(status IN ('pending','active','rejected','archived')),
        source text NOT NULL, revision bigint NOT NULL, actor text NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now()"""
    op.execute(f"""CREATE TABLE characteristic_definitions({common},
        spec jsonb NOT NULL, redirect uuid REFERENCES characteristic_definitions(id),
        CHECK (redirect IS NULL OR (status='archived' AND redirect<>id)))""")
    op.execute(f"""CREATE TABLE characteristic_aliases({common},
        definition_id uuid NOT NULL REFERENCES characteristic_definitions(id),
        relation text NOT NULL DEFAULT 'alias' CHECK(relation IN ('alias','general','redirect')),
        role text NOT NULL DEFAULT '', scope text NOT NULL DEFAULT '', method text NOT NULL, score float8, model text,
        CHECK (relation<>'general' OR (role<>'' AND scope<>'')))""")
    for name in ("definitions", "aliases"):
        op.execute(
            f"CREATE UNIQUE INDEX uq_characteristic_{name} ON characteristic_{name}(norm,area) WHERE status='active'"
        )
        op.execute(
            f"CREATE INDEX ix_characteristic_{name}_review ON characteristic_{name}(status,norm)"
        )
    op.execute("CREATE INDEX ix_characteristic_target ON characteristic_aliases(definition_id)")
    op.execute("""CREATE FUNCTION check_characteristic_name() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      PERFORM pg_advisory_xact_lock(hashtextextended('characteristic_registry',7));
      IF TG_TABLE_NAME='characteristic_aliases' THEN
        IF EXISTS(SELECT FROM characteristic_definitions WHERE status='active' AND norm=new.norm
          AND (area='' OR area=new.area)) OR NOT EXISTS(SELECT FROM characteristic_definitions
          WHERE id=new.definition_id AND status='active' AND area IN ('',new.area)) THEN
            RAISE EXCEPTION 'Конфликт определения' USING ERRCODE='23505';
        END IF;
      ELSIF EXISTS(SELECT FROM characteristic_aliases WHERE status='active' AND norm=new.norm
          AND (new.area='' OR area=new.area)) THEN
          RAISE EXCEPTION 'Конфликт алиаса' USING ERRCODE='23505';
      END IF;
      RETURN NEW;
    END $$""")
    for name in ("definitions", "aliases"):
        op.execute(f"""CREATE TRIGGER validate_name BEFORE INSERT OR UPDATE ON characteristic_{name}
            FOR EACH ROW WHEN (NEW.status='active') EXECUTE FUNCTION check_characteristic_name()""")
    op.execute("""CREATE TABLE characteristic_observations(
       id uuid PRIMARY KEY, name text NOT NULL, norm text NOT NULL, area text NOT NULL, role text NOT NULL,
       scope text NOT NULL, family text NOT NULL, principal text NOT NULL,
       hits bigint NOT NULL DEFAULT 0, examples jsonb NOT NULL DEFAULT '[]', decision jsonb NOT NULL DEFAULT '{}',
       state text NOT NULL DEFAULT 'waiting', revision bigint NOT NULL, attempts integer NOT NULL DEFAULT 0,
       retry_at timestamptz DEFAULT now(), created_at timestamptz NOT NULL DEFAULT now(),
       updated_at timestamptz NOT NULL DEFAULT now(), expires_at timestamptz)""")
    op.execute(
        "CREATE INDEX ix_characteristic_waiting ON characteristic_observations(state,retry_at)"
    )
    op.execute("""CREATE TABLE characteristic_events(
        event uuid PRIMARY KEY, observation_id uuid NOT NULL REFERENCES characteristic_observations(id) ON DELETE CASCADE,
        expires_at timestamptz)""")
    op.execute(
        "CREATE INDEX ix_characteristic_expiry ON characteristic_events(expires_at) WHERE expires_at IS NOT NULL"
    )
    op.execute("""CREATE TABLE characteristic_changes(
      revision bigint PRIMARY KEY, actor text NOT NULL, action text NOT NULL, created_at timestamptz DEFAULT now(),
      changes jsonb NOT NULL, names text[] NOT NULL, undo_of bigint, summary text NOT NULL)""")
    op.execute("""CREATE TABLE characteristic_refresh(
        id uuid PRIMARY KEY, revision bigint NOT NULL, selector jsonb NOT NULL, cursor_id uuid,
        stats jsonb NOT NULL DEFAULT '{}', state text NOT NULL DEFAULT 'queued', error text,
        created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now())""")
    op.execute(
        "CREATE UNIQUE INDEX uq_characteristic_refresh ON characteristic_refresh(revision,md5(selector::text)) WHERE state IN ('queued','running')"
    )


def downgrade():
    for name in (
        "refresh",
        "changes",
        "events",
        "observations",
        "aliases",
        "definitions",
        "registry",
    ):
        op.execute(f"DROP TABLE characteristic_{name}")
    op.execute("DROP FUNCTION check_characteristic_name()")
