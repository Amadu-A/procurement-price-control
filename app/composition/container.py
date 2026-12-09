# app/composition/container.py
"""Сборка подключений, адаптеров и сценариев проекта."""

from pathlib import Path

from app.application.import_price import ImportPrice
from app.application.mapper_matching import MapperMatching
from app.application.offer_quote import RefreshOfferQuote
from app.application.supplier_connections import SupplierConnections
from app.infrastructure.database.agreements import AgreementRepository
from app.infrastructure.database.catalog import Catalog
from app.infrastructure.database.connection import database
from app.infrastructure.database.import_store import ImportStore
from app.infrastructure.database.imports import Publisher
from app.infrastructure.database.jobs import JobRepository
from app.infrastructure.database.offer_prices import OfferPrices
from app.infrastructure.database.onec import OneCRepository
from app.infrastructure.database.procurement import ProcurementRepository
from app.infrastructure.database.product_identity import ProductIdentityRepository
from app.infrastructure.mapper import Mapper
from app.infrastructure.source_credentials import CredentialsCipher
from app.infrastructure.sources.browser import BrowserPublication
from app.infrastructure.sources.generic import WEB_VERSION, XLSX_VERSION, GenericParser, parse_web
from app.infrastructure.sources.http import SupplierHTTP
from app.infrastructure.sources.price_formats import tabular_price
from app.infrastructure.sources.santech.parser import VERSION as SANTECH_VERSION
from app.infrastructure.sources.santech.parser import SantechParser
from app.infrastructure.sources.vseinstrumenti.catalog_parser import VERSION as VI_VERSION
from app.infrastructure.sources.vseinstrumenti.catalog_parser import parse_catalog
from app.infrastructure.sources.vseinstrumenti.openapi import OpenAPI
from app.infrastructure.storage import Storage, digest, safe_name
from app.settings import Settings


class SourceDownloader:
    """Выбирает клиент по сохранённому способу подключения серии."""

    def __init__(self, websites: SupplierHTTP, vi: OpenAPI):
        self.websites = websites
        self.vi = vi

    def download(self, source, path, previous):
        client = self.vi if source["kind"] == "openapi" else self.websites
        return client.download(source, path, previous)


class Container:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.engine = database(settings)
        self.jobs = JobRepository(
            self.engine, settings.job_timeout_seconds, settings.vi_catalog_timeout_seconds
        )
        self.catalog = Catalog(self.engine)
        self.agreements = AgreementRepository(self.engine)
        self.procurement = ProcurementRepository(self.engine, self.agreements)
        self.onec = OneCRepository(self.engine)
        self.mapper = Mapper(settings)
        self.mapper_matching = MapperMatching(self.procurement, self.mapper)
        self.storage = Storage(settings.data_dir)
        self.identity = ProductIdentityRepository(self.engine, settings.import_batch_size)
        self.import_store = ImportStore(
            self.jobs, Publisher(settings.import_batch_size, self.identity), self.storage
        )
        santech = SantechParser(settings)
        generic = GenericParser(settings)
        cipher = CredentialsCipher(settings.supplier_credentials_key.get_secret_value())
        self.vi = OpenAPI(settings.vi_openapi_token, settings.http_timeout_seconds)
        self.offer_prices = OfferPrices(self.import_store)
        self.refresh_offer_quote = RefreshOfferQuote(self.offer_prices, self.vi.quote)
        websites = SupplierHTTP(
            settings.http_timeout_seconds,
            settings.upload_max_bytes,
            cipher.decrypt,
            santech.validate_zip,
            renderer=BrowserPublication(settings.supplier_browser_url),
            pdf_pages=settings.price_pdf_max_pages,
        )
        self.downloader = SourceDownloader(websites, self.vi)
        self.connections = SupplierConnections(
            self.catalog, self.downloader, cipher, Path(".tmp/temp/supplier-connections")
        )

        def parse(path, source, checkpoint):
            if source["kind"] == "openapi":
                return parse_catalog(path, source, checkpoint)
            if source["kind"] == "web":
                return parse_web(path, source["config"])
            with tabular_price(path, settings, source["config"], checkpoint) as (table, extension):
                if source["adapter"] == "santech":
                    parsed = santech.parse(table, checkpoint)
                else:
                    parsed = generic.parse_configured(table, source["config"], checkpoint)
                parsed.counts["file_format"] = extension
                return parsed

        def algorithm(source: dict) -> str:
            if source["kind"] == "openapi":
                return VI_VERSION
            if source["kind"] == "web":
                return WEB_VERSION
            return SANTECH_VERSION if source["adapter"] == "santech" else XLSX_VERSION

        self.import_price = ImportPrice(
            self.import_store,
            self.downloader,
            parse,
            self.storage.staging,
            digest,
            safe_name,
            settings.job_timeout_seconds,
            algorithm,
            self.catalog.record_connection,
            settings.vi_catalog_timeout_seconds,
        )
