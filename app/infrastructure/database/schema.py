# app/infrastructure/database/schema.py
"""Таблицы каталога, очереди, соглашений и подготовленных заказов."""

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    Numeric,
    String,
    Table,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB

metadata = MetaData()
money = Numeric(24, 8)


def pk() -> Column:
    return Column("id", Uuid, primary_key=True)


def fk(name: str, target: str, *, optional: bool = False, index: bool = False) -> Column:
    return Column(name, Uuid, ForeignKey(f"{target}.id"), nullable=optional, index=index)


def created() -> Column:
    return Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now())


def updated() -> Column:
    return Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now())


suppliers = Table(
    "suppliers",
    metadata,
    pk(),
    Column("slug", String(100), nullable=False, unique=True),
    Column("name", Text, nullable=False),
    Column("legal_name", Text),
    Column("inn", String(12)),
    Column("kpp", String(9)),
    Column("onec_guid", Uuid, unique=True),
    Column("website_url", Text),
    Column("email", Text),
    Column("phone", Text),
    Column("contact_name", Text),
    Column("notes", Text),
    Column("archived_at", DateTime(timezone=True)),
    created(),
    updated(),
)
Index(
    "uq_suppliers_tax_identifiers",
    suppliers.c.inn,
    func.coalesce(suppliers.c.kpp, ""),
    unique=True,
    postgresql_where=suppliers.c.inn.is_not(None),
)
sources = Table(
    "supplier_sources",
    metadata,
    pk(),
    fk("supplier_id", "suppliers"),
    Column("code", String(100), nullable=False),
    Column("name", Text, nullable=False),
    Column("adapter", String(20), nullable=False),
    Column("kind", String(16), nullable=False),
    Column("url", Text),
    Column("enabled", Boolean, nullable=False),
    Column("full_catalog", Boolean, nullable=False),
    Column("config", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("last_attempt_at", DateTime(timezone=True)),
    Column("last_checked_at", DateTime(timezone=True)),
    Column("last_error", Text),
    Column("auth_required", Boolean, nullable=False, server_default=text("false")),
    Column("auth_credentials_encrypted", Text),
    Column("connection_checked_at", DateTime(timezone=True)),
    Column("connection_http_status", Integer),
    Column("connection_ok", Boolean),
    Column("connection_error", Text),
    Column("refresh_interval_hours", Integer, nullable=False, server_default="0"),
    Column("refresh_time", String(5), nullable=False, server_default="03:00"),
    Column("refresh_weekday", Integer, nullable=False, server_default="0"),
    Column("next_refresh_at", DateTime(timezone=True)),
    Column("revision", Integer, nullable=False, server_default="1"),
    created(),
    updated(),
    UniqueConstraint("supplier_id", "code"),
    UniqueConstraint("id", "supplier_id"),
    CheckConstraint("kind IN ('xlsx', 'web', 'openapi')", name="ck_source_kind"),
    CheckConstraint(
        "(refresh_interval_hours = 0 AND next_refresh_at IS NULL) OR "
        "(refresh_interval_hours BETWEEN 1 AND 720 AND next_refresh_at IS NOT NULL AND enabled AND url IS NOT NULL)",
        name="ck_source_refresh_schedule",
    ),
)
Index(
    "ix_source_next_refresh",
    sources.c.next_refresh_at,
    postgresql_where=sources.c.next_refresh_at.is_not(None),
)
jobs = Table(
    "processing_jobs",
    metadata,
    pk(),
    fk("source_id", "supplier_sources", index=True, optional=True),
    Column("parameters", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("kind", String(16), nullable=False),
    Column("status", String(16), nullable=False),
    Column("actor", String(50), nullable=False),
    Column("retry_at", DateTime(timezone=True)),
    Column("attempts", Integer, server_default="0", nullable=False),
    fk("offer_id", "supplier_offers", optional=True),
    Column("filename", Text),
    Column("received_at", DateTime(timezone=True)),
    Column("request_sha256", String(64)),
    Column("progress", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("error", Text),
    Column("started_at", DateTime(timezone=True)),
    Column("finished_at", DateTime(timezone=True)),
    Column("lease_until", DateTime(timezone=True)),
    Column("lease_token", Uuid),
    created(),
    updated(),
    CheckConstraint(
        "status IN ('queued', 'running', 'succeeded', 'failed', 'cancelled') OR "
        "(kind='catalog_enrich' AND status='paused')",
        name="ck_job_status",
    ),
    CheckConstraint(
        "(kind IN ('upload','refresh','offer_quote') AND source_id IS NOT NULL) OR "
        "(kind IN ('spec_pricing','product_index','catalog_enrich') AND source_id IS NULL)",
        name="ck_job_kind",
    ),
    CheckConstraint("(kind = 'offer_quote') = (offer_id IS NOT NULL)", name="ck_job_offer"),
)
adl_files = Table(
    "adl_publications",
    metadata,
    pk(),
    fk("source_id", "supplier_sources"),
    fk("job_id", "processing_jobs"),
    Column("series", Text, nullable=False),
    Column("item", JSONB, nullable=False),
    Column("sha256", String(64), nullable=False),
    Column("path", Text),
    Column("records", JSONB),
    Column("received_at", DateTime(timezone=True), nullable=False),
    Column("accepted_at", DateTime(timezone=True)),
    Column("is_current", Boolean, nullable=False, server_default=text("false")),
    created(),
)
Index(
    "uq_adl_active",
    adl_files.c.source_id,
    adl_files.c.series,
    unique=True,
    postgresql_where=adl_files.c.is_current,
)
Index("ix_adl_by_date", adl_files.c.source_id, adl_files.c.series, adl_files.c.accepted_at)
currency_rates = Table(
    "currency_rates",
    metadata,
    Column("source", Text, primary_key=True),
    Column("day", Date, primary_key=True),
    Column("code", Text, primary_key=True),
    Column("effective", Date, nullable=False),
    Column("nominal", Integer),
    Column("raw_value", Numeric),
    Column("unit_rate", Numeric, nullable=False),
    Column("received_at", DateTime(timezone=True), nullable=False),
    Column("url", Text, nullable=False),
    Column("legacy", JSONB),
)
currency_sync = Table(
    "currency_sync",
    metadata,
    Column("day", Date, primary_key=True),
    Column("attempts", Integer, nullable=False, server_default=text("0")),
    Column("retry_at", DateTime(timezone=True), server_default=func.now()),
    Column("last_error", Text),
    Column("checked_at", DateTime(timezone=True)),
    Column("digest", Text),
    Column("bulletin", LargeBinary),
)

listing_pages = Table(
    "listing_pages",
    metadata,
    Column("job_id", Uuid, ForeignKey("processing_jobs.id", ondelete="CASCADE"), primary_key=True),
    Column("category", Text, primary_key=True),
    Column("number", Integer, primary_key=True),
    Column("checkpoint", JSONB, nullable=False),
    Column("records", JSONB, nullable=False),
)

Index("ix_jobs_status_created", jobs.c.status, jobs.c.created_at)
Index(
    "uq_active_source_job",
    jobs.c.source_id,
    unique=True,
    postgresql_where=jobs.c.status.in_(("queued", "running")),
)
Index(
    "uq_active_product_index",
    jobs.c.kind,
    unique=True,
    postgresql_where=text("kind='product_index' AND status IN ('queued','running')"),
)
index_changes = Table(
    "product_index_changes",
    metadata,
    Column("product_id", Uuid, primary_key=True),
    Column(
        "changed_at", DateTime(timezone=True), nullable=False, server_default=func.clock_timestamp()
    ),
    Column("version", Uuid, nullable=False, server_default=func.gen_random_uuid()),
    Column(
        "first_changed_at",
        DateTime(timezone=True),
        nullable=False,
        server_default=func.clock_timestamp(),
    ),
)
Index("ix_index_fifo", index_changes.c.changed_at, index_changes.c.product_id)
index_builds = Table(
    "product_index_builds",
    metadata,
    Column("job_id", Uuid, primary_key=True),
    Column("target", Text, unique=True, nullable=False),
    Column("previous", Text),
    Column("pending", BigInteger, nullable=False),
    Column(
        "started_at", DateTime(timezone=True), nullable=False, server_default=func.clock_timestamp()
    ),
    Column("published_at", DateTime(timezone=True)),
)
index_journal = Table(
    "product_index_journal",
    metadata,
    Column("product_id", Uuid, primary_key=True),
    Column("version", Uuid, nullable=False),
    Column("changed_at", DateTime(timezone=True), nullable=False),
    Column("first_changed_at", DateTime(timezone=True), nullable=False),
    Column("delivered_to", Uuid, ForeignKey("product_index_builds.job_id")),
    Column("delivered_at", DateTime(timezone=True)),
    Column("synced_at", DateTime(timezone=True)),
)
Index(
    "ix_index_journal_delivery",
    index_journal.c.delivered_to,
    index_journal.c.changed_at,
    index_journal.c.product_id,
)

enrichment_items = Table(
    "catalog_enrichment_items",
    metadata,
    Column("job_id", Uuid, ForeignKey("processing_jobs.id"), primary_key=True),
    Column("product_id", Uuid, ForeignKey("products.id"), primary_key=True),
    Column("status", Text, nullable=False, server_default="pending"),
    Column("attempts", Integer, nullable=False, server_default="0"),
    Column("reason", Text),
    Column("partial", JSONB),
    CheckConstraint("status IN ('pending','enriched','empty','skipped','failed')"),
)
Index(
    "uq_enrichment_pending_product",
    enrichment_items.c.product_id,
    unique=True,
    postgresql_where=enrichment_items.c.status == "pending",
)
Index(
    "ix_enrichment_batch",
    enrichment_items.c.job_id,
    enrichment_items.c.attempts.desc(),
    enrichment_items.c.product_id,
    postgresql_where=enrichment_items.c.status == "pending",
)
Index(
    "uq_enrichment_active_mode",
    jobs.c.parameters["mode"].astext,
    unique=True,
    postgresql_where=text("kind='catalog_enrich' AND status IN ('queued','running','paused')"),
)
Index(
    "uq_enrichment_running",
    jobs.c.kind,
    unique=True,
    postgresql_where=text("kind='catalog_enrich' AND status='running'"),
)

outbox = Table(
    "job_outbox",
    metadata,
    Column("job_id", Uuid, ForeignKey("processing_jobs.id"), primary_key=True),
    Column("sent_at", DateTime(timezone=True), index=True),
    created(),
)
price_lists = Table(
    "price_lists",
    metadata,
    pk(),
    fk("source_id", "supplier_sources"),
    fk("job_id", "processing_jobs"),
    Column("sha256", String(64), nullable=False),
    Column("price_date", Date),
    Column("filename", Text, nullable=False),
    Column("path", Text),
    Column("removed_at", DateTime(timezone=True)),
    Column("size", BigInteger, nullable=False),
    Column("source_url", Text),
    Column("validator_url", Text),
    Column("origin", String(16), nullable=False),
    Column("received_at", DateTime(timezone=True), nullable=False),
    Column(
        "accepted_at",
        DateTime(timezone=True),
        nullable=False,
        server_default=func.clock_timestamp(),
    ),
    Column("is_current", Boolean, nullable=False),
    Column("etag", Text),
    Column("last_modified", Text),
    Column("parser_version", String(100), nullable=False),
    Column("summary", JSONB, nullable=False),
    created(),
    UniqueConstraint("job_id", name="uq_price_lists_job"),
    CheckConstraint("origin IN ('website', 'manual', 'archive')", name="ck_price_list_origin"),
)
Index("ix_prices_source_date", price_lists.c.source_id, price_lists.c.price_date)
Index("ix_price_lists_source_sha", price_lists.c.source_id, price_lists.c.sha256)
Index(
    "uq_prices_current",
    price_lists.c.source_id,
    unique=True,
    postgresql_where=price_lists.c.is_current.is_(True),
)
manufacturers = Table(
    "manufacturers",
    metadata,
    pk(),
    Column("name", Text, nullable=False),
    Column("normalized_name", Text, nullable=False, unique=True),
    created(),
)
products = Table(
    "products",
    metadata,
    pk(),
    fk("manufacturer_id", "manufacturers", optional=True, index=True),
    Column("identity_key", String(100), nullable=False, unique=True),
    Column("name", Text, nullable=False),
    Column("normalized_mpn", Text, index=True),
    Column("mpn", Text),
    Column("unit", Text),
    Column("attributes", JSONB, nullable=False),
    Column("archived_at", DateTime(timezone=True)),
    created(),
    updated(),
)
Index("ix_products_maker_mpn", products.c.manufacturer_id, products.c.normalized_mpn)
Index(
    "ix_products_name_trgm",
    products.c.name,
    postgresql_using="gin",
    postgresql_ops={"name": "gin_trgm_ops"},
)
offers = Table(
    "supplier_offers",
    metadata,
    pk(),
    Column("source_id", Uuid, nullable=False),
    Column("supplier_id", Uuid, nullable=False, index=True),
    fk("product_id", "products", index=True),
    Column("source_item_key", Text, nullable=False),
    Column("supplier_article", Text),
    Column("mpn_raw", Text),
    Column("sku", Text),
    Column("ens_number", Text, index=True),
    Column("jde_number", Text, index=True),
    Column("original_name", Text, nullable=False),
    Column("original_manufacturer", Text),
    Column("original_brand", Text),
    Column("source_group_path", Text),
    Column("characteristic_extraction", JSONB),
    Column("product_url", Text),
    Column("current_version_id", Uuid, index=True),
    Column("identity_from_item", BigInteger, nullable=False, server_default="0"),
    Column("is_available_in_source", Boolean, nullable=False, server_default=text("true")),
    Column("vi_state", JSONB(none_as_null=True)),
    Column("source_details", JSONB(none_as_null=True)),
    Column("first_seen_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("last_seen_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    created(),
    updated(),
    UniqueConstraint("source_id", "source_item_key"),
    ForeignKeyConstraint(
        ["source_id", "supplier_id"], ["supplier_sources.id", "supplier_sources.supplier_id"]
    ),
)
versions = Table(
    "offer_versions",
    metadata,
    pk(),
    fk("offer_id", "supplier_offers"),
    Column("price_without_vat", money),
    Column("price_with_vat", money),
    Column("listed_price", money),
    Column("retail_price", money),
    Column("wholesale_price", money),
    Column("vat_rate", Numeric(9, 4)),
    Column("vat_mode", String(12), nullable=False),
    Column("price_status", String(12), nullable=False),
    Column("currency", String(3)),
    Column("price_unit", Text),
    Column("price_quantity", money),
    Column("pack_quantity", money),
    Column("minimum_order_quantity", money),
    Column("order_increment", money),
    Column("available_quantity", money),
    Column("discount_included", Boolean),
    Column("source_terms", JSONB(none_as_null=True)),
    Column("payment_terms", Text),
    Column("delivery_terms", Text),
    Column("lead_time_days", Integer),
    Column("organization_guid", Uuid),
    Column("project_code", Text),
    Column("contract_guid", Uuid),
    Column("valid_from", Date),
    Column("valid_until", Date),
    Column("source_type", String(20), nullable=False),
    Column("value_hash", String(64), nullable=False),
    created(),
    UniqueConstraint("offer_id", "id"),
    CheckConstraint(
        "price_status IN ('numeric','on_request','missing','invalid')", name="ck_price_status"
    ),
    CheckConstraint("vat_mode IN ('included','excluded','no_vat','unknown')", name="ck_vat_mode"),
    CheckConstraint("valid_until >= valid_from", name="ck_version_period"),
)
Index("ix_versions_offer_created", versions.c.offer_id, versions.c.created_at)
offers.append_constraint(
    ForeignKeyConstraint(
        ["id", "current_version_id"],
        ["offer_versions.offer_id", "offer_versions.id"],
        name="fk_current_offer_version",
        use_alter=True,
    )
)
# Связи без действующего предложения и скрытые строки тоже принадлежат редакции.
ridan_documents = Table(
    "ridan_documents",
    metadata,
    Column("price_list_id", Uuid, ForeignKey("price_lists.id"), primary_key=True),
    Column("series", Text, primary_key=True),
    Column("evidence", JSONB, nullable=False),
)

observations = Table(
    "price_list_items",
    metadata,
    Column("id", BigInteger, Identity(), primary_key=True),
    fk("source_id", "supplier_sources"),
    fk("price_list_id", "price_lists", optional=True),
    fk("offer_id", "supplier_offers", index=True),
    Column("offer_version_id", Uuid, nullable=False),
    Column("sheet_name", Text),
    Column("row_number", Integer),
    Column("source_item_key", Text, nullable=False),
    Column("external_id", Text),
    Column("source_url", Text),
    Column("original_payload", JSONB, nullable=False),
    Column("is_primary", Boolean, nullable=False),
    Column("observed_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    ForeignKeyConstraint(
        ["offer_id", "offer_version_id"], ["offer_versions.offer_id", "offer_versions.id"]
    ),
    UniqueConstraint("price_list_id", "sheet_name", "row_number"),
    UniqueConstraint("source_id", "external_id"),
)
Index(
    "ix_items_products_offer",
    observations.c.offer_id,
    observations.c.observed_at.desc(),
    observations.c.id.desc(),
    postgresql_where=text("is_primary AND original_payload ? 'products'"),
)
Index("ix_items_price_list", observations.c.price_list_id)
Index(
    "ix_items_latest_primary_offer",
    observations.c.offer_id,
    observations.c.id.desc(),
    postgresql_where=text("is_primary AND price_list_id IS NOT NULL"),
)
source_conflicts = Table(
    "source_conflicts",
    metadata,
    pk(),
    fk("source_id", "supplier_sources"),
    Column("source_item_key", Text, nullable=False),
    fk("price_list_id", "price_lists"),
    fk("offer_id", "supplier_offers", optional=True),
    fk("product_id", "products", optional=True),
    fk("version_id", "offer_versions", optional=True),
    Column("evidence", JSONB, nullable=False),
    Column("fingerprint", Text, nullable=False),
    Column("revision", Uuid, nullable=False),
    Column("decision", Text),
    Column("actor", Text),
    Column("decided_at", DateTime(timezone=True)),
    Column("selected_row", Integer),
    fk("result_offer_id", "supplier_offers", optional=True),
    created(),
    CheckConstraint(
        "decision IS NULL OR decision IN ('same','different','expired','superseded','applied')"
    ),
    CheckConstraint("(decision IS NULL) = (decided_at IS NULL)"),
)
Index(
    "uq_review_key",
    source_conflicts.c.source_id,
    source_conflicts.c.source_item_key,
    unique=True,
    postgresql_where=source_conflicts.c.decision.is_(None),
)
Index("ix_review_offer", source_conflicts.c.offer_id)
Index("ix_review_price", source_conflicts.c.price_list_id)

agreements = Table(
    "agreements",
    metadata,
    pk(),
    fk("supplier_id", "suppliers", index=True),
    Column("revision", Integer, nullable=False),
    created(),
    updated(),
)
agreement_revisions = Table(
    "agreement_revisions",
    metadata,
    pk(),
    fk("agreement_id", "agreements"),
    Column("revision", Integer, nullable=False),
    Column("name", Text, nullable=False),
    Column("number", Text),
    Column("agreement_type", String(20), nullable=False),
    Column("signed_date", Date),
    Column("valid_from", Date),
    Column("valid_until", Date),
    Column("enabled", Boolean, nullable=False),
    Column("organization_guid", Uuid),
    Column("project_code", Text),
    Column("contract_guid", Uuid),
    Column("notes", Text),
    Column("file_path", Text),
    Column("file_sha256", String(64)),
    created(),
    UniqueConstraint("agreement_id", "revision"),
    CheckConstraint("valid_until >= valid_from", name="ck_agreement_period"),
)
rules = Table(
    "discount_rules",
    metadata,
    pk(),
    fk("revision_id", "agreement_revisions", index=True),
    Column("discount_type", String(20), nullable=False),
    Column("discount_value", money, nullable=False),
    Column("currency", String(3)),
    Column("min_quantity", money),
    Column("min_amount", money),
    Column("amount_basis", String(16)),
    Column("priority", Integer, nullable=False),
    Column("stacking_mode", String(12), nullable=False),
    Column("enabled", Boolean, nullable=False),
    Column("whole_supplier", Boolean, nullable=False),
    CheckConstraint("discount_value >= 0", name="ck_discount_nonnegative"),
    CheckConstraint(
        "discount_type IN ('percentage','fixed_price','fixed_amount')", name="ck_discount_kind"
    ),
)
scopes = Table(
    "discount_rule_scopes",
    metadata,
    pk(),
    fk("rule_id", "discount_rules", index=True),
    fk("manufacturer_id", "manufacturers", optional=True),
    fk("product_id", "products", optional=True),
    fk("source_id", "supplier_sources", optional=True),
    Column("source_group_path", Text),
    Column("organization_guid", Uuid),
    Column("project_code", Text),
    Column("contract_guid", Uuid),
    Column("article", Text),
    Column("retired_at", DateTime(timezone=True)),
)
mappings = Table(
    "product_mappings",
    metadata,
    pk(),
    fk("product_id", "products", index=True),
    Column("onec_guid", Uuid, nullable=False, index=True),
    Column("onec_characteristic_guid", Uuid),
    Column("mapper_catalog_guid", Uuid),
    Column("mapping_method", Text, nullable=False),
    Column("confirmed_by", String(50), nullable=False),
    Column("confirmed_at", DateTime(timezone=True), server_default=func.now()),
    Column("evidence", JSONB, nullable=False),
    Column("revoked_at", DateTime(timezone=True)),
)
Index(
    "uq_mapping_active",
    mappings.c.product_id,
    mappings.c.onec_guid,
    func.coalesce(
        mappings.c.onec_characteristic_guid, text("'00000000-0000-0000-0000-000000000000'::uuid")
    ),
    unique=True,
    postgresql_where=mappings.c.revoked_at.is_(None),
)
sessions = Table(
    "procurement_sessions",
    metadata,
    pk(),
    Column("external_need_id", Text, nullable=False),
    Column("external_revision", Text, nullable=False),
    Column("organization_guid", Uuid),
    Column("project_code", Text),
    Column("comparison_currency", String(3), nullable=False),
    Column("tax_comparison_mode", String(12), nullable=False),
    Column("status", String(16), nullable=False),
    Column("revision", Integer, nullable=False),
    Column("initiated_by", String(50), nullable=False),
    Column("preview", JSONB),
    Column("request_hash", String(64), nullable=False),
    created(),
    updated(),
    UniqueConstraint("external_need_id", "external_revision"),
)
items = Table(
    "procurement_items",
    metadata,
    pk(),
    fk("session_id", "procurement_sessions"),
    Column("external_line_id", Text, nullable=False),
    Column("original_name", Text, nullable=False),
    Column("manufacturer", Text),
    Column("article", Text),
    Column("candidate_article", Text),
    Column("onec_guid", Uuid),
    Column("onec_characteristic_guid", Uuid),
    Column("required_quantity", money, nullable=False),
    Column("already_ordered_quantity", money, nullable=False),
    Column("unit_code", Text),
    Column("required_delivery_date", Date),
    Column("original_payload", JSONB, nullable=False),
    UniqueConstraint("session_id", "external_line_id"),
    CheckConstraint(
        "required_quantity > 0 AND already_ordered_quantity BETWEEN 0 AND required_quantity",
        name="ck_item_quantities",
    ),
)
candidates = Table(
    "procurement_candidates",
    metadata,
    pk(),
    fk("item_id", "procurement_items", index=True),
    fk("product_id", "products"),
    fk("offer_version_id", "offer_versions"),
    Column("match_method", Text, nullable=False),
    Column("match_status", String(16), nullable=False),
    Column("evidence", JSONB, nullable=False),
    UniqueConstraint("item_id", "offer_version_id"),
)
allocations = Table(
    "procurement_allocations",
    metadata,
    pk(),
    fk("item_id", "procurement_items", index=True),
    fk("candidate_id", "procurement_candidates"),
    fk("offer_version_id", "offer_versions"),
    Column("allocated_quantity", money, nullable=False),
    Column("excess_confirmed", Boolean, nullable=False),
    Column("calculation_snapshot", JSONB),
    UniqueConstraint("item_id", "candidate_id"),
    CheckConstraint("allocated_quantity > 0", name="ck_allocated_quantity"),
)
plans = Table(
    "order_plans",
    metadata,
    pk(),
    fk("session_id", "procurement_sessions", index=True),
    fk("supplier_id", "suppliers"),
    Column("calculation_revision", Integer, nullable=False),
    Column("grouping_key", String(64), nullable=False),
    Column("idempotency_key", String(64), nullable=False, unique=True),
    Column("status", String(16), nullable=False),
    Column("external_order_guid", Uuid, unique=True),
    Column("snapshot", JSONB, nullable=False),
    created(),
    UniqueConstraint("session_id", "calculation_revision", "grouping_key"),
)
plan_items = Table(
    "order_plan_items",
    metadata,
    pk(),
    fk("order_plan_id", "order_plans", index=True),
    fk("allocation_id", "procurement_allocations"),
    Column("snapshot", JSONB, nullable=False),
    Column("external_order_line_id", Text),
    UniqueConstraint("order_plan_id", "allocation_id"),
)
reviews = Table(
    "order_price_reviews",
    metadata,
    pk(),
    fk("supplier_id", "suppliers"),
    Column("external_order_guid", Uuid, nullable=False),
    Column("status", String(16), nullable=False),
    Column("snapshot", JSONB, nullable=False),
    created(),
)
operations = Table(
    "operation_log",
    metadata,
    Column("id", BigInteger, Identity(), primary_key=True),
    Column("action", Text, nullable=False),
    Column("actor", Text, nullable=False),
    fk("job_id", "processing_jobs", optional=True, index=True),
    fk("source_id", "supplier_sources", optional=True),
    fk("supplier_id", "suppliers", optional=True),
    Column("object_id", Uuid),
    Column("result", String(16), nullable=False),
    Column("details", JSONB, nullable=False),
    created(),
)
requests = Table(
    "idempotency_records",
    metadata,
    Column("scope", Text, primary_key=True),
    Column("key", Text, primary_key=True),
    Column("request_hash", String(64), nullable=False),
    Column("result_id", Uuid, nullable=False),
    created(),
)
