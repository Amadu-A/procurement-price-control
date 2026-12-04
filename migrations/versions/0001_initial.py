# migrations/versions/0001_initial.py
"""Первоначальная схема каталога и закупок."""

from alembic import op
from sqlalchemy import DDL

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        DDL("""
CREATE EXTENSION IF NOT EXISTS pg_trgm
""")
    )
    op.execute(
        DDL("""
CREATE TABLE idempotency_records (
	scope TEXT NOT NULL,
	key TEXT NOT NULL,
	request_hash VARCHAR(64) NOT NULL,
	result_id UUID NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (scope, key)
)
""")
    )
    op.execute(
        DDL("""
CREATE TABLE manufacturers (
	id UUID NOT NULL,
	name TEXT NOT NULL,
	normalized_name TEXT NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	UNIQUE (normalized_name)
)
""")
    )
    op.execute(
        DDL("""
CREATE TABLE procurement_sessions (
	id UUID NOT NULL,
	external_need_id TEXT NOT NULL,
	external_revision TEXT NOT NULL,
	organization_guid UUID,
	project_code TEXT,
	comparison_currency VARCHAR(3) NOT NULL,
	tax_comparison_mode VARCHAR(12) NOT NULL,
	status VARCHAR(16) NOT NULL,
	revision INTEGER NOT NULL,
	initiated_by VARCHAR(50) NOT NULL,
	preview JSONB,
	request_hash VARCHAR(64) NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	UNIQUE (external_need_id, external_revision)
)
""")
    )
    op.execute(
        DDL("""
CREATE TABLE suppliers (
	id UUID NOT NULL,
	slug VARCHAR(100) NOT NULL,
	name TEXT NOT NULL,
	legal_name TEXT,
	inn VARCHAR(12),
	kpp VARCHAR(9),
	onec_guid UUID,
	website_url TEXT,
	email TEXT,
	phone TEXT,
	contact_name TEXT,
	notes TEXT,
	archived_at TIMESTAMP WITH TIME ZONE,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	UNIQUE (slug),
	UNIQUE (onec_guid)
)
""")
    )
    op.execute(
        DDL("""
CREATE UNIQUE INDEX uq_suppliers_tax_identifiers ON suppliers (inn, coalesce(kpp, '')) WHERE inn IS NOT NULL
""")
    )
    op.execute(
        DDL("""
CREATE TABLE agreements (
	id UUID NOT NULL,
	supplier_id UUID NOT NULL,
	revision INTEGER NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(supplier_id) REFERENCES suppliers (id)
)
""")
    )
    op.execute(
        DDL("""
CREATE INDEX ix_agreements_supplier_id ON agreements (supplier_id)
""")
    )
    op.execute(
        DDL("""
CREATE TABLE order_plans (
	id UUID NOT NULL,
	session_id UUID NOT NULL,
	supplier_id UUID NOT NULL,
	calculation_revision INTEGER NOT NULL,
	grouping_key VARCHAR(64) NOT NULL,
	idempotency_key VARCHAR(64) NOT NULL,
	status VARCHAR(16) NOT NULL,
	external_order_guid UUID,
	snapshot JSONB NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	UNIQUE (session_id, calculation_revision, grouping_key),
	FOREIGN KEY(session_id) REFERENCES procurement_sessions (id),
	FOREIGN KEY(supplier_id) REFERENCES suppliers (id),
	UNIQUE (idempotency_key),
	UNIQUE (external_order_guid)
)
""")
    )
    op.execute(
        DDL("""
CREATE INDEX ix_order_plans_session_id ON order_plans (session_id)
""")
    )
    op.execute(
        DDL("""
CREATE TABLE order_price_reviews (
	id UUID NOT NULL,
	supplier_id UUID NOT NULL,
	external_order_guid UUID NOT NULL,
	status VARCHAR(16) NOT NULL,
	snapshot JSONB NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(supplier_id) REFERENCES suppliers (id)
)
""")
    )
    op.execute(
        DDL("""
CREATE TABLE procurement_items (
	id UUID NOT NULL,
	session_id UUID NOT NULL,
	external_line_id TEXT NOT NULL,
	original_name TEXT NOT NULL,
	manufacturer TEXT,
	article TEXT,
	candidate_article TEXT,
	onec_guid UUID,
	onec_characteristic_guid UUID,
	required_quantity NUMERIC(24, 8) NOT NULL,
	already_ordered_quantity NUMERIC(24, 8) NOT NULL,
	unit_code TEXT,
	required_delivery_date DATE,
	original_payload JSONB NOT NULL,
	PRIMARY KEY (id),
	UNIQUE (session_id, external_line_id),
	CONSTRAINT ck_item_quantities CHECK (required_quantity > 0 AND already_ordered_quantity BETWEEN 0 AND required_quantity),
	FOREIGN KEY(session_id) REFERENCES procurement_sessions (id)
)
""")
    )
    op.execute(
        DDL("""
CREATE TABLE products (
	id UUID NOT NULL,
	manufacturer_id UUID,
	identity_key VARCHAR(100) NOT NULL,
	name TEXT NOT NULL,
	normalized_mpn TEXT,
	mpn TEXT,
	unit TEXT,
	attributes JSONB NOT NULL,
	archived_at TIMESTAMP WITH TIME ZONE,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(manufacturer_id) REFERENCES manufacturers (id),
	UNIQUE (identity_key)
)
""")
    )
    op.execute(
        DDL("""
CREATE INDEX ix_products_maker_mpn ON products (manufacturer_id, normalized_mpn)
""")
    )
    op.execute(
        DDL("""
CREATE INDEX ix_products_manufacturer_id ON products (manufacturer_id)
""")
    )
    op.execute(
        DDL("""
CREATE INDEX ix_products_name_trgm ON products USING gin (name gin_trgm_ops)
""")
    )
    op.execute(
        DDL("""
CREATE INDEX ix_products_normalized_mpn ON products (normalized_mpn)
""")
    )
    op.execute(
        DDL("""
CREATE TABLE supplier_sources (
	id UUID NOT NULL,
	supplier_id UUID NOT NULL,
	code VARCHAR(100) NOT NULL,
	name TEXT NOT NULL,
	adapter VARCHAR(20) NOT NULL,
	kind VARCHAR(16) NOT NULL,
	url TEXT,
	enabled BOOLEAN NOT NULL,
	full_catalog BOOLEAN NOT NULL,
	config JSONB DEFAULT '{}'::jsonb NOT NULL,
	last_attempt_at TIMESTAMP WITH TIME ZONE,
	last_checked_at TIMESTAMP WITH TIME ZONE,
	last_error TEXT,
	revision INTEGER DEFAULT '1' NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	UNIQUE (supplier_id, code),
	UNIQUE (id, supplier_id),
	CONSTRAINT ck_source_kind CHECK (kind IN ('xlsx', 'web')),
	FOREIGN KEY(supplier_id) REFERENCES suppliers (id)
)
""")
    )
    op.execute(
        DDL("""
CREATE TABLE agreement_revisions (
	id UUID NOT NULL,
	agreement_id UUID NOT NULL,
	revision INTEGER NOT NULL,
	name TEXT NOT NULL,
	number TEXT,
	agreement_type VARCHAR(20) NOT NULL,
	signed_date DATE,
	valid_from DATE,
	valid_until DATE,
	enabled BOOLEAN NOT NULL,
	organization_guid UUID,
	project_code TEXT,
	contract_guid UUID,
	notes TEXT,
	file_path TEXT,
	file_sha256 VARCHAR(64),
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	UNIQUE (agreement_id, revision),
	CONSTRAINT ck_agreement_period CHECK (valid_until >= valid_from),
	FOREIGN KEY(agreement_id) REFERENCES agreements (id)
)
""")
    )
    op.execute(
        DDL("""
CREATE TABLE processing_jobs (
	id UUID NOT NULL,
	source_id UUID NOT NULL,
	kind VARCHAR(16) NOT NULL,
	status VARCHAR(16) NOT NULL,
	actor VARCHAR(50) NOT NULL,
	attempts INTEGER DEFAULT '0' NOT NULL,
	filename TEXT,
	received_at TIMESTAMP WITH TIME ZONE,
	request_sha256 VARCHAR(64),
	progress JSONB DEFAULT '{}'::jsonb NOT NULL,
	error TEXT,
	started_at TIMESTAMP WITH TIME ZONE,
	finished_at TIMESTAMP WITH TIME ZONE,
	lease_until TIMESTAMP WITH TIME ZONE,
	lease_token UUID,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT ck_job_status CHECK (status IN ('queued', 'running', 'succeeded', 'failed')),
	CONSTRAINT ck_job_kind CHECK (kind IN ('upload', 'refresh')),
	FOREIGN KEY(source_id) REFERENCES supplier_sources (id)
)
""")
    )
    op.execute(
        DDL("""
CREATE INDEX ix_jobs_status_created ON processing_jobs (status, created_at)
""")
    )
    op.execute(
        DDL("""
CREATE INDEX ix_processing_jobs_source_id ON processing_jobs (source_id)
""")
    )
    op.execute(
        DDL("""
CREATE UNIQUE INDEX uq_active_source_job ON processing_jobs (source_id) WHERE status IN ('queued', 'running')
""")
    )
    op.execute(
        DDL("""
CREATE TABLE product_mappings (
	id UUID NOT NULL,
	product_id UUID NOT NULL,
	onec_guid UUID NOT NULL,
	onec_characteristic_guid UUID,
	mapper_catalog_guid UUID,
	mapping_method TEXT NOT NULL,
	confirmed_by VARCHAR(50) NOT NULL,
	confirmed_at TIMESTAMP WITH TIME ZONE DEFAULT now(),
	evidence JSONB NOT NULL,
	revoked_at TIMESTAMP WITH TIME ZONE,
	PRIMARY KEY (id),
	FOREIGN KEY(product_id) REFERENCES products (id)
)
""")
    )
    op.execute(
        DDL("""
CREATE INDEX ix_product_mappings_onec_guid ON product_mappings (onec_guid)
""")
    )
    op.execute(
        DDL("""
CREATE INDEX ix_product_mappings_product_id ON product_mappings (product_id)
""")
    )
    op.execute(
        DDL("""
CREATE UNIQUE INDEX uq_mapping_active ON product_mappings (product_id, onec_guid, coalesce(onec_characteristic_guid, '00000000-0000-0000-0000-000000000000'::uuid)) WHERE revoked_at IS NULL
""")
    )
    op.execute(
        DDL("""
CREATE TABLE supplier_offers (
	id UUID NOT NULL,
	source_id UUID NOT NULL,
	supplier_id UUID NOT NULL,
	product_id UUID NOT NULL,
	source_item_key TEXT NOT NULL,
	supplier_article TEXT,
	mpn_raw TEXT,
	sku TEXT,
	ens_number TEXT,
	jde_number TEXT,
	original_name TEXT NOT NULL,
	original_manufacturer TEXT,
	original_brand TEXT,
	source_group_path TEXT,
	product_url TEXT,
	current_version_id UUID,
	is_available_in_source BOOLEAN DEFAULT true NOT NULL,
	first_seen_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	last_seen_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	UNIQUE (source_id, source_item_key),
	FOREIGN KEY(source_id, supplier_id) REFERENCES supplier_sources (id, supplier_id),
	FOREIGN KEY(product_id) REFERENCES products (id)
)
""")
    )
    op.execute(
        DDL("""
CREATE INDEX ix_supplier_offers_current_version_id ON supplier_offers (current_version_id)
""")
    )
    op.execute(
        DDL("""
CREATE INDEX ix_supplier_offers_ens_number ON supplier_offers (ens_number)
""")
    )
    op.execute(
        DDL("""
CREATE INDEX ix_supplier_offers_jde_number ON supplier_offers (jde_number)
""")
    )
    op.execute(
        DDL("""
CREATE INDEX ix_supplier_offers_product_id ON supplier_offers (product_id)
""")
    )
    op.execute(
        DDL("""
CREATE INDEX ix_supplier_offers_supplier_id ON supplier_offers (supplier_id)
""")
    )
    op.execute(
        DDL("""
CREATE TABLE discount_rules (
	id UUID NOT NULL,
	revision_id UUID NOT NULL,
	discount_type VARCHAR(20) NOT NULL,
	discount_value NUMERIC(24, 8) NOT NULL,
	currency VARCHAR(3),
	min_quantity NUMERIC(24, 8),
	min_amount NUMERIC(24, 8),
	amount_basis VARCHAR(16),
	priority INTEGER NOT NULL,
	stacking_mode VARCHAR(12) NOT NULL,
	enabled BOOLEAN NOT NULL,
	whole_supplier BOOLEAN NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT ck_discount_nonnegative CHECK (discount_value >= 0),
	CONSTRAINT ck_discount_kind CHECK (discount_type IN ('percentage','fixed_price','fixed_amount')),
	FOREIGN KEY(revision_id) REFERENCES agreement_revisions (id)
)
""")
    )
    op.execute(
        DDL("""
CREATE INDEX ix_discount_rules_revision_id ON discount_rules (revision_id)
""")
    )
    op.execute(
        DDL("""
CREATE TABLE job_outbox (
	job_id UUID NOT NULL,
	sent_at TIMESTAMP WITH TIME ZONE,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (job_id),
	FOREIGN KEY(job_id) REFERENCES processing_jobs (id)
)
""")
    )
    op.execute(
        DDL("""
CREATE INDEX ix_job_outbox_sent_at ON job_outbox (sent_at)
""")
    )
    op.execute(
        DDL("""
CREATE TABLE offer_versions (
	id UUID NOT NULL,
	offer_id UUID NOT NULL,
	price_without_vat NUMERIC(24, 8),
	price_with_vat NUMERIC(24, 8),
	listed_price NUMERIC(24, 8),
	vat_rate NUMERIC(9, 4),
	vat_mode VARCHAR(12) NOT NULL,
	price_status VARCHAR(12) NOT NULL,
	currency VARCHAR(3),
	price_unit TEXT,
	price_quantity NUMERIC(24, 8),
	pack_quantity NUMERIC(24, 8),
	minimum_order_quantity NUMERIC(24, 8),
	order_increment NUMERIC(24, 8),
	available_quantity NUMERIC(24, 8),
	discount_included BOOLEAN,
	payment_terms TEXT,
	delivery_terms TEXT,
	lead_time_days INTEGER,
	organization_guid UUID,
	project_code TEXT,
	contract_guid UUID,
	valid_from DATE,
	valid_until DATE,
	source_type VARCHAR(20) NOT NULL,
	value_hash VARCHAR(64) NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	UNIQUE (offer_id, id),
	CONSTRAINT ck_price_status CHECK (price_status IN ('numeric','on_request','missing','invalid')),
	CONSTRAINT ck_vat_mode CHECK (vat_mode IN ('included','excluded','no_vat','unknown')),
	CONSTRAINT ck_version_period CHECK (valid_until >= valid_from),
	FOREIGN KEY(offer_id) REFERENCES supplier_offers (id)
)
""")
    )
    op.execute(
        DDL("""
CREATE INDEX ix_versions_offer_created ON offer_versions (offer_id, created_at)
""")
    )
    op.execute(
        DDL("""
CREATE TABLE operation_log (
	id BIGINT GENERATED BY DEFAULT AS IDENTITY,
	action TEXT NOT NULL,
	actor TEXT NOT NULL,
	job_id UUID,
	source_id UUID,
	supplier_id UUID,
	object_id UUID,
	result VARCHAR(16) NOT NULL,
	details JSONB NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(job_id) REFERENCES processing_jobs (id),
	FOREIGN KEY(source_id) REFERENCES supplier_sources (id),
	FOREIGN KEY(supplier_id) REFERENCES suppliers (id)
)
""")
    )
    op.execute(
        DDL("""
CREATE INDEX ix_operation_log_job_id ON operation_log (job_id)
""")
    )
    op.execute(
        DDL("""
CREATE TABLE price_lists (
	id UUID NOT NULL,
	source_id UUID NOT NULL,
	job_id UUID NOT NULL,
	sha256 VARCHAR(64) NOT NULL,
	price_date DATE,
	filename TEXT NOT NULL,
	path TEXT,
	removed_at TIMESTAMP WITH TIME ZONE,
	size BIGINT NOT NULL,
	source_url TEXT,
	origin VARCHAR(16) NOT NULL,
	received_at TIMESTAMP WITH TIME ZONE NOT NULL,
	is_current BOOLEAN NOT NULL,
	etag TEXT,
	last_modified TEXT,
	parser_version VARCHAR(100) NOT NULL,
	summary JSONB NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	UNIQUE (source_id, sha256),
	CONSTRAINT ck_price_list_origin CHECK (origin IN ('website', 'manual', 'archive')),
	FOREIGN KEY(source_id) REFERENCES supplier_sources (id),
	FOREIGN KEY(job_id) REFERENCES processing_jobs (id)
)
""")
    )
    op.execute(
        DDL("""
CREATE INDEX ix_prices_source_date ON price_lists (source_id, price_date)
""")
    )
    op.execute(
        DDL("""
CREATE UNIQUE INDEX uq_prices_current ON price_lists (source_id) WHERE is_current IS true
""")
    )
    op.execute(
        DDL("""
CREATE TABLE discount_rule_scopes (
	id UUID NOT NULL,
	rule_id UUID NOT NULL,
	manufacturer_id UUID,
	product_id UUID,
	source_id UUID,
	source_group_path TEXT,
	organization_guid UUID,
	project_code TEXT,
	contract_guid UUID,
	article TEXT,
	PRIMARY KEY (id),
	FOREIGN KEY(rule_id) REFERENCES discount_rules (id),
	FOREIGN KEY(manufacturer_id) REFERENCES manufacturers (id),
	FOREIGN KEY(product_id) REFERENCES products (id),
	FOREIGN KEY(source_id) REFERENCES supplier_sources (id)
)
""")
    )
    op.execute(
        DDL("""
CREATE INDEX ix_discount_rule_scopes_rule_id ON discount_rule_scopes (rule_id)
""")
    )
    op.execute(
        DDL("""
CREATE TABLE price_list_items (
	id BIGINT GENERATED BY DEFAULT AS IDENTITY,
	source_id UUID NOT NULL,
	price_list_id UUID,
	offer_id UUID NOT NULL,
	offer_version_id UUID NOT NULL,
	sheet_name TEXT,
	row_number INTEGER,
	source_item_key TEXT NOT NULL,
	external_id TEXT,
	source_url TEXT,
	original_payload JSONB NOT NULL,
	is_primary BOOLEAN NOT NULL,
	observed_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(offer_id, offer_version_id) REFERENCES offer_versions (offer_id, id),
	UNIQUE (price_list_id, sheet_name, row_number),
	UNIQUE (source_id, external_id),
	FOREIGN KEY(source_id) REFERENCES supplier_sources (id),
	FOREIGN KEY(price_list_id) REFERENCES price_lists (id),
	FOREIGN KEY(offer_id) REFERENCES supplier_offers (id)
)
""")
    )
    op.execute(
        DDL("""
CREATE INDEX ix_items_price_list ON price_list_items (price_list_id)
""")
    )
    op.execute(
        DDL("""
CREATE INDEX ix_price_list_items_offer_id ON price_list_items (offer_id)
""")
    )
    op.execute(
        DDL("""
CREATE TABLE procurement_candidates (
	id UUID NOT NULL,
	item_id UUID NOT NULL,
	product_id UUID NOT NULL,
	offer_version_id UUID NOT NULL,
	match_method TEXT NOT NULL,
	match_status VARCHAR(16) NOT NULL,
	evidence JSONB NOT NULL,
	PRIMARY KEY (id),
	UNIQUE (item_id, offer_version_id),
	FOREIGN KEY(item_id) REFERENCES procurement_items (id),
	FOREIGN KEY(product_id) REFERENCES products (id),
	FOREIGN KEY(offer_version_id) REFERENCES offer_versions (id)
)
""")
    )
    op.execute(
        DDL("""
CREATE INDEX ix_procurement_candidates_item_id ON procurement_candidates (item_id)
""")
    )
    op.execute(
        DDL("""
CREATE TABLE procurement_allocations (
	id UUID NOT NULL,
	item_id UUID NOT NULL,
	candidate_id UUID NOT NULL,
	offer_version_id UUID NOT NULL,
	allocated_quantity NUMERIC(24, 8) NOT NULL,
	excess_confirmed BOOLEAN NOT NULL,
	calculation_snapshot JSONB,
	PRIMARY KEY (id),
	UNIQUE (item_id, candidate_id),
	CONSTRAINT ck_allocated_quantity CHECK (allocated_quantity > 0),
	FOREIGN KEY(item_id) REFERENCES procurement_items (id),
	FOREIGN KEY(candidate_id) REFERENCES procurement_candidates (id),
	FOREIGN KEY(offer_version_id) REFERENCES offer_versions (id)
)
""")
    )
    op.execute(
        DDL("""
CREATE INDEX ix_procurement_allocations_item_id ON procurement_allocations (item_id)
""")
    )
    op.execute(
        DDL("""
CREATE TABLE order_plan_items (
	id UUID NOT NULL,
	order_plan_id UUID NOT NULL,
	allocation_id UUID NOT NULL,
	snapshot JSONB NOT NULL,
	external_order_line_id TEXT,
	PRIMARY KEY (id),
	UNIQUE (order_plan_id, allocation_id),
	FOREIGN KEY(order_plan_id) REFERENCES order_plans (id),
	FOREIGN KEY(allocation_id) REFERENCES procurement_allocations (id)
)
""")
    )
    op.execute(
        DDL("""
CREATE INDEX ix_order_plan_items_order_plan_id ON order_plan_items (order_plan_id)
""")
    )
    op.execute(
        DDL("""
ALTER TABLE supplier_offers ADD CONSTRAINT fk_current_offer_version FOREIGN KEY(id, current_version_id) REFERENCES offer_versions (offer_id, id)
""")
    )


def downgrade() -> None:
    raise RuntimeError("Автоматическое удаление исторических данных запрещено")
