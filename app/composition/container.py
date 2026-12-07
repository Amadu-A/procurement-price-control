# app/composition/container.py
"""Сборка подключений, адаптеров и сценариев проекта."""

from pathlib import Path

from app.application.import_price import ImportPrice
from app.application.mapper_matching import MapperMatching
from app.application.supplier_connections import SupplierConnections
from app.infrastructure.database.agreements import AgreementRepository
from app.infrastructure.database.catalog import Catalog
from app.infrastructure.database.connection import database
from app.infrastructure.database.import_store import ImportStore
from app.infrastructure.database.imports import Publisher
from app.infrastructure.database.jobs import JobRepository
from app.infrastructure.database.onec import OneCRepository
from app.infrastructure.database.procurement import ProcurementRepository
from app.infrastructure.mapper import Mapper
from app.infrastructure.source_credentials import CredentialsCipher
from app.infrastructure.sources.generic import WEB_VERSION, XLSX_VERSION, GenericParser, parse_web
from app.infrastructure.sources.http import SupplierHTTP
from app.infrastructure.sources.santech.parser import VERSION as SANTECH_VERSION
from app.infrastructure.sources.santech.parser import SantechParser
from app.infrastructure.storage import Storage, digest, safe_name
from app.settings import Settings


class Container:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.engine = database(settings)
        self.jobs = JobRepository(self.engine, settings.job_timeout_seconds)
        self.catalog = Catalog(self.engine)
        self.agreements = AgreementRepository(self.engine)
        self.procurement = ProcurementRepository(self.engine, self.agreements)
        self.onec = OneCRepository(self.engine)
        self.mapper = Mapper(settings)
        self.mapper_matching = MapperMatching(self.procurement, self.mapper)
        self.storage = Storage(settings.data_dir)
        self.import_store = ImportStore(
            self.jobs, Publisher(settings.import_batch_size), self.storage
        )
        santech = SantechParser(settings)
        generic = GenericParser(settings)
        cipher = CredentialsCipher(settings.supplier_credentials_key.get_secret_value())
        self.downloader = SupplierHTTP(
            settings.http_timeout_seconds,
            settings.upload_max_bytes,
            cipher.decrypt,
            santech.validate_zip,
        )
        self.connections = SupplierConnections(
            self.catalog, self.downloader, cipher, Path(".tmp/temp/supplier-connections")
        )

        def parse(path, source, checkpoint):
            if source["kind"] == "web":
                return parse_web(path, source["config"])
            if source["adapter"] == "santech":
                return santech.parse(path, checkpoint)
            return generic.parse_configured(path, source["config"], checkpoint)

        def algorithm(source: dict) -> str:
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
        )
