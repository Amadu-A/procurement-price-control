# app/presentation/schemas.py
"""Входные контракты HTTP API."""

from datetime import date
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SecretStr, StringConstraints, model_validator

from app.application.supplier_enrichment import supplier_url
from app.domain.xlsx_profile import IMP_PUMPS_PROFILE, IMPULS_PROFILE, KPSR_PROFILE, header_key

Code = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9_-]{0,99}$")]
Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=240)]
Currency = Annotated[str, StringConstraints(pattern=r"^[A-Z]{3}$")]
Quantity = Annotated[Decimal, Field(gt=0, max_digits=24, decimal_places=8)]
Nonnegative = Annotated[Decimal, Field(ge=0, max_digits=24, decimal_places=8)]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ConnectionInput(Input):
    respect_robots_txt: bool | None = None
    refresh_time: str | None = Field(default=None, pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$")
    refresh_weekday: int | None = Field(default=None, ge=0, le=6)
    refresh_interval_hours: int | None = Field(default=None, ge=0, le=720)
    url: str | None = Field(default=None, max_length=1500)
    auth_required: bool | None = None
    auth_username: SecretStr | None = Field(default=None, min_length=1, max_length=256)
    auth_password: SecretStr | None = Field(default=None, min_length=1, max_length=512)

    def settings(self, *, exclude: set[str] | None = None) -> dict:
        result = self.model_dump(mode="json", exclude_unset=True, exclude=exclude)
        for name in ("auth_username", "auth_password"):
            if secret := getattr(self, name):
                result[name] = secret.get_secret_value()
        return {key: value for key, value in result.items() if value is not None or key == "url"}


class ConnectionCheck(ConnectionInput):
    source_id: UUID | None = None


class SupplierFields(Input):
    legal_name: str | None = None
    inn: Annotated[str, StringConstraints(pattern=r"^(?:\d{10}|\d{12})$")] | None = None
    kpp: Annotated[str, StringConstraints(pattern=r"^\d{9}$")] | None = None
    onec_guid: UUID | None = None
    website_url: str | None = None
    email: str | None = None
    phone: str | None = None
    contact_name: str | None = None
    notes: str | None = None
    connection: ConnectionInput | None = None

    @model_validator(mode="after")
    def url_ok(self):
        if self.website_url and not supplier_url(self.website_url):
            raise ValueError("Укажите корректный адрес сайта")
        return self


class SupplierCreate(SupplierFields):
    create_default_source: bool = True
    slug: Code | None = None
    name: Label


class SupplierPatch(SupplierFields):
    name: Label | None = None


class Commercial(Input):
    currency: Currency | None = None
    vat_mode: Literal["included", "excluded", "no_vat", "unknown"] | None = None
    vat_rate: Nonnegative | None = None
    unit: str | None = None
    price_unit: str | None = None
    price_quantity: Quantity | None = None
    pack_quantity: Quantity | None = None
    minimum_order_quantity: Quantity | None = None
    order_increment: Quantity | None = None
    available_quantity: Nonnegative | None = None
    discount_included: bool | None = None
    payment_terms: str | None = None
    delivery_terms: str | None = None
    lead_time_days: int | None = Field(default=None, ge=0, le=3660)


ColumnLetter = Annotated[str, StringConstraints(to_upper=True, pattern=r"^[A-Za-z]{1,3}$")]

ColumnName = Literal[
    "name",
    "article",
    "ens_number",
    "jde_number",
    "sku",
    "mpn",
    "manufacturer",
    "unit",
    "brand",
    "model",
    "series",
    "technical_characteristics",
    "item_code",
    "listed_price",
    "price_without_vat",
    "price_with_vat",
    "retail_price",
    "wholesale_price",
    "purchase_price",
    "category",
    "subcategory",
    "category_level",
    "category_1",
    "category_2",
    "category_3",
    "category_4",
    "category_5",
    "category_6",
    "category_7",
    "category_8",
    "mark",
    "info",
    "pack_quantity",
    "minimum_order_quantity",
    "order_increment",
    "available_quantity",
    "lead_time_days",
    "info_url",
    "currency",
    "vat_mode",
    "vat_rate",
    "price_unit",
    "price_quantity",
]


class GroupRowRule(Input):
    required_fields: list[ColumnName] = Field(min_length=1, max_length=20)
    empty_fields: list[ColumnName] = Field(min_length=1, max_length=20)

    @model_validator(mode="after")
    def disjoint(self):
        if set(self.required_fields) & set(self.empty_fields):
            raise ValueError("Одно поле не может одновременно быть обязательным и пустым")
        return self


class CategoryConfig(Input):
    mode: Literal["none", "columns", "hierarchical_rows"]
    name_field: ColumnName = "name"
    code_field: ColumnName | None = None
    level_method: Literal["indent", "column", "outline"] = "indent"
    indent_step: int = Field(default=1, ge=1, le=20)
    level_field: ColumnName = "category_level"
    skip_category_only: bool = False
    columns: list[ColumnName] = Field(default_factory=list, max_length=16)
    group_row_rule: GroupRowRule | None = None

    @model_validator(mode="after")
    def category_rules(self):
        if len(set(self.columns)) != len(self.columns):
            raise ValueError("Колонки категорий должны быть уникальны")
        if self.mode == "hierarchical_rows":
            if (
                self.columns
                or not self.group_row_rule
                or self.name_field not in self.group_row_rule.required_fields
            ):
                raise ValueError("Задайте правило строк категорий с обязательным названием")
        elif self.group_row_rule or (self.mode == "none" and self.columns):
            raise ValueError("Настройки категорий противоречат выбранному режиму")
        return self


class PriceTax(Input):
    vat_mode: Literal["included", "excluded", "no_vat", "unknown"]
    vat_rate: Nonnegative | None = None


class PricingConfig(Input):
    vat_by_field: dict[
        Literal[
            "retail_price", "wholesale_price", "listed_price", "purchase_price", "contract_price"
        ],
        PriceTax,
    ] = Field(default_factory=dict)
    purchase_price_field: (
        Literal[
            "listed_price",
            "price_with_vat",
            "price_without_vat",
            "retail_price",
            "wholesale_price",
            "purchase_price",
        ]
        | None
    ) = None


class AuthFormConfig(Input):
    login_path: str | None = Field(default=None, min_length=1, max_length=1000)
    username_field: Label | None = None
    password_field: Label | None = None

    @model_validator(mode="after")
    def local_login_path(self):
        if self.login_path and (
            not self.login_path.startswith("/") or self.login_path.startswith("//")
        ):
            raise ValueError("Укажите путь к форме входа на том же сайте")
        return self


class KpsrDiscounts(Input):
    """Индивидуальные условия для полной цены изделия без НДС."""

    standard: Decimal = Field(ge=0, lt=100, decimal_places=4)
    regada: Decimal = Field(ge=0, lt=100, decimal_places=4)
    basis: Label


class SourceConfig(Input):
    parser: (
        Literal[
            "rashwork_comparison",
            "rashwork_catalog",
            "econ_pdf",
            "krats_membrane_tanks",
            "impuls_personal_price",
            "imp_pumps",
            "pumpman",
            "shimge",
            "kipa_xlsx",
            "electropompa",
            "efi_balancing",
            "efi_special",
            "efi_standard",
            "efi_personal",
            "gazovik_xlsx",
            "kflex_xlsx",
            "katvul_xlsx",
            "ekomera_xlsx",
            "vector_boilers_doc",
            "ld_pride_xls",
            "vzlet_armatura_xlsx",
            "vzlet_ter",
            "kpsr_price",
            "teplosila_xls",
            "energotehnomash_xlsx",
            "rosma_xls",
            "temper_brass_xlsx",
            "uralprompribor_pdf",
            "volgopromstroi_fs_ix_pdf",
            "xotpipe_xls",
            "newinex_xlsx",
            "veda_xls",
            "elcom_xlsx",
            "lotar_xlsx",
            "zenon_xlsx",
            "grandfar_xlsx",
        ]
        | None
    ) = None
    recipient_organization_guid: UUID | None = None
    kpsr_discounts: KpsrDiscounts | None = None
    kit_price_role: Literal["unconfirmed", "purchase", "internal_sale"] | None = None
    structured_only: bool = False
    region_id: UUID | None = None
    quote_skus: list[Annotated[str, StringConstraints(pattern=r"^[0-9]{1,18}$")]] | None = Field(
        default=None, max_length=20
    )
    allowed_hosts: list[str] = Field(default_factory=list, max_length=15)
    respect_robots_txt: bool = False
    robots_exempt_hosts: list[str] | None = Field(default=None, max_length=15)
    link_text: str = Field(default="", max_length=200)
    sheet: str | None = Field(default=None, max_length=31)
    sheets: list[Annotated[str, StringConstraints(min_length=1, max_length=31)]] | None = Field(
        default=None, min_length=1, max_length=32
    )
    header_row: int | None = Field(default=None, ge=1, le=128)
    header_end_row: int | None = Field(default=None, ge=1, le=128)
    date_cell: (
        Annotated[
            str,
            StringConstraints(pattern=r"^[A-Za-z]{1,3}(?:[1-9]|[1-9][0-9]|1[01][0-9]|12[0-8])$"),
        ]
        | None
    ) = None
    columns: dict[ColumnName, Label] = Field(default_factory=dict)
    column_positions: dict[ColumnName, ColumnLetter] = Field(default_factory=dict)
    ignored_columns: list[ColumnLetter] = Field(default_factory=list, max_length=128)
    notes_sheet: Label | None = None
    price_region: Label | None = None
    key_field: ColumnName | None = None
    categories: CategoryConfig | None = None
    pricing: PricingConfig | None = None
    auth_form: AuthFormConfig | None = None
    min_catalog_ratio: Decimal = Field(default=Decimal("0.75"), gt=0, le=1)
    page_fields: dict[ColumnName, str] = Field(default_factory=dict)
    commercial: Commercial = Field(default_factory=Commercial)

    @model_validator(mode="after")
    def workbook_layout(self):
        if self.recipient_organization_guid is not None and (
            self.parser != "lotar_xlsx" or not self.recipient_organization_guid.int
        ):
            raise ValueError("Укажите действующий идентификатор покупателя для прайса Лотара")
        if (self.parser == KPSR_PROFILE) != bool(self.kpsr_discounts):
            raise ValueError("Для прайса КПСР задайте обе скидки и основание условий")
        if self.kit_price_role and self.parser != "vzlet_armatura_xlsx":
            raise ValueError("Назначение цены калькуляции относится только к комплектам ВЗЛЕТ")
        if self.kit_price_role == "purchase" and not self.commercial.currency:
            raise ValueError("Подтвердите валюту цены поставки")
        if self.parser and self.parser not in {
            IMPULS_PROFILE,
            IMP_PUMPS_PROFILE,
            "pumpman",
            "shimge",
            "electropompa",
            "ekomera_xlsx",
            "gazovik_xlsx",
            "efi_standard",
            "efi_special",
            "lotar_xlsx",
            "zenon_xlsx",
        }:
            self.structured_only = True
        if self.header_end_row is not None and (
            self.header_row is None or self.header_end_row < self.header_row
        ):
            raise ValueError("Конец шапки не может предшествовать её началу")
        if self.sheet and self.sheets:
            raise ValueError("Укажите sheet или sheets")
        if self.sheets and len(set(self.sheets)) != len(self.sheets):
            raise ValueError("Названия листов должны быть уникальны")
        positions = list(self.column_positions.values()) + self.ignored_columns
        if (
            len(positions) != len(set(positions))
            or self.column_positions.keys() - self.columns.keys()
        ):
            raise ValueError("Позиции должны быть уникальны и иметь ожидаемые заголовки")
        if self.notes_sheet and self.notes_sheet in (self.sheets or [self.sheet]):
            raise ValueError("Лист пояснений не может быть товарным")
        labels = [
            header_key(label) for k, label in self.columns.items() if k not in self.column_positions
        ]
        if any(not header_key(v) for v in self.columns.values()):
            raise ValueError("Заголовок не может быть пустым")
        if "" in labels or len(set(labels)) != len(labels):
            raise ValueError("Явные заголовки должны иметь разные непустые названия")
        return self


class SourceSettings(ConnectionInput):
    name: Label | None = None
    enabled: bool | None = None
    full_catalog: bool | None = None
    config: SourceConfig | None = None


class SourceCreate(SourceSettings):
    code: Code | None = None
    adapter: Literal["generic", "vi_openapi"] = "generic"
    kind: Literal["xlsx", "web", "openapi"] = "xlsx"

    @model_validator(mode="after")
    def adapter_kind(self):
        if (self.kind == "openapi") != (self.adapter == "vi_openapi"):
            raise ValueError("Способ подключения не соответствует типу источника")
        return self


class JobAccepted(BaseModel):
    id: UUID
    status_url: str


class Scope(Input):
    manufacturer_id: UUID | None = None
    product_id: UUID | None = None
    source_id: UUID | None = None
    source_group_path: str | None = None
    organization_guid: UUID | None = None
    project_code: str | None = None
    contract_guid: UUID | None = None
    article: str | None = None

    @model_validator(mode="after")
    def nonempty(self):
        if not any(self.model_dump().values()):
            raise ValueError("Область скидки должна содержать ограничения")
        return self


class Rule(Input):
    discount_type: Literal["percentage", "fixed_price", "fixed_amount"]
    discount_value: Nonnegative
    currency: Currency | None = None
    min_quantity: Quantity | None = None
    min_amount: Nonnegative | None = None
    amount_basis: Literal["goods_total", "supplier_total"] | None = None
    priority: int = 0
    stacking_mode: Literal["exclusive", "stackable"] = "exclusive"
    enabled: bool = True
    whole_supplier: bool = False
    scopes: list[Scope] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def rule_consistent(self):
        if self.discount_type == "percentage" and self.discount_value > 100:
            raise ValueError("Процент скидки должен быть от 0 до 100")
        if (
            self.discount_type != "percentage" or self.min_amount is not None
        ) and not self.currency:
            raise ValueError("Укажите валюту денежной скидки или порога")
        if self.min_amount is not None and not self.amount_basis:
            raise ValueError("Укажите базу порога суммы")
        if not self.whole_supplier and not self.scopes:
            raise ValueError("Определите область действия скидки")
        return self


class AgreementInput(Input):
    supplier_id: UUID
    name: Label
    number: str | None = None
    agreement_type: Literal["contract", "project", "volume"] = "contract"
    signed_date: date | None = None
    valid_from: date | None = None
    valid_until: date | None = None
    enabled: bool = True
    organization_guid: UUID | None = None
    project_code: str | None = None
    contract_guid: UUID | None = None
    notes: str | None = None
    rules: list[Rule] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def period(self):
        if self.valid_from and self.valid_until and self.valid_until < self.valid_from:
            raise ValueError("Период действия указан неверно")
        if self.agreement_type == "project" and not self.project_code:
            raise ValueError("Укажите шифр проекта")
        return self


class NeedLine(Input):
    external_line_id: Label
    name: Label
    manufacturer: str | None = None
    article: str | None = None
    candidate_article: str | None = None
    onec_guid: UUID | None = None
    onec_characteristic_guid: UUID | None = None
    quantity: Quantity
    already_ordered_quantity: Nonnegative = Decimal(0)
    unit: str | None = None
    required_delivery_date: date | None = None

    @model_validator(mode="after")
    def remaining(self):
        if self.already_ordered_quantity > self.quantity:
            raise ValueError("Заказанное количество превышает потребность")
        return self


class Need(Input):
    external_need_id: Label
    external_revision: Label
    organization_guid: UUID | None = None
    project_code: str | None = None
    comparison_currency: Currency = "RUB"
    tax_comparison_mode: Literal["with_vat", "without_vat"] = "with_vat"
    items: list[NeedLine] = Field(min_length=1, max_length=300)

    @model_validator(mode="after")
    def unique_lines(self):
        if len({r.external_line_id for r in self.items}) != len(self.items):
            raise ValueError("Идентификаторы строк должны быть уникальными")
        return self


class Allocation(Input):
    candidate_id: UUID
    quantity: Quantity
    excess_confirmed: bool = False


class AllocationInput(Input):
    revision: int = Field(ge=1)
    items: list[Allocation] = Field(min_length=1, max_length=500)


class Rate(Input):
    value: Quantity
    date: date


class Comparison(Input):
    revision: int = Field(ge=1)
    contract_guid: UUID | None = None
    rates: dict[Currency, Rate] = Field(default_factory=dict)
    delivery: dict[UUID, Nonnegative] = Field(default_factory=dict)
    delivery_rule: Literal["proportional_goods"] | None = None


class Confirm(Input):
    revision: int = Field(ge=1)
    preview_hash: str = Field(pattern=r"^[0-9a-f]{64}$")


class Acknowledge(Input):
    idempotency_key: str = Field(pattern=r"^[0-9a-f]{64}$")
    external_order_guid: UUID
    lines: dict[UUID, Label] = Field(default_factory=dict)


class MappingInput(Input):
    product_id: UUID
    onec_guid: UUID
    onec_characteristic_guid: UUID | None = None
    mapper_catalog_guid: UUID | None = None
    evidence: Label
