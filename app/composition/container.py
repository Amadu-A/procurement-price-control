# app/composition/container.py
"""Сборка подключений, адаптеров и сценариев проекта."""

from pathlib import Path

from app.application.catalog_enrichment import CatalogEnrichment
from app.application.import_price import ImportPrice
from app.application.mapper_matching import MapperMatching
from app.application.offer_quote import RefreshOfferQuote
from app.application.product_indexing import ProductIndexing
from app.application.source_ports import SourceAccessError
from app.application.specification_name_matching import SpecificationNames
from app.application.specification_online import OnlinePricing
from app.application.specification_pricing import SpecificationPricing
from app.application.specification_review import SpecificationReview
from app.application.supplier_connections import (
    SupplierConnections,
    managed_ldrf_host,
    managed_metallservis_page,
    managed_ridan_page,
)
from app.application.term_resolution import Resolution
from app.domain import valtec
from app.domain.xlsx_profile import (
    ECON_PROFILE,
    EFI_PROFILES,
    EKOMERA_PROFILE,
    GAZOVIK_PROFILE,
    GRANDFAR_PROFILE,
    IMP_PUMPS_PROFILE,
    IMPULS_PROFILE,
    KATVUL_PROFILE,
    KFLEX_PROFILE,
    KPSR_PROFILE,
    KRATS_PROFILE,
    LD_PRIDE_PROFILE,
    RASHWORK_PROFILES,
    VECTOR_PROFILE,
    VZLET_ARMATURA_PROFILE,
    VZLET_TER_PROFILE,
)
from app.infrastructure.database.adl import AdlImport
from app.infrastructure.database.agreements import AgreementRepository
from app.infrastructure.database.catalog import Catalog
from app.infrastructure.database.cnp_import import CnpImport
from app.infrastructure.database.connection import database
from app.infrastructure.database.enrichment_jobs import EnrichmentJobs
from app.infrastructure.database.import_store import ImportStore
from app.infrastructure.database.imports import Publisher
from app.infrastructure.database.jobs import JobRepository
from app.infrastructure.database.kipa_import import KipaImport
from app.infrastructure.database.ldrf_import import LdrfImport
from app.infrastructure.database.listings import Listings
from app.infrastructure.database.metallservis_import import MetallservisImport
from app.infrastructure.database.offer_prices import OfferPrices
from app.infrastructure.database.onec import OneCRepository
from app.infrastructure.database.petrovich_registry import RegistryPublication
from app.infrastructure.database.procurement import ProcurementRepository
from app.infrastructure.database.product_identity import ProductIdentityRepository
from app.infrastructure.database.ridan_import import RidanImport
from app.infrastructure.database.specification import SpecificationCatalog
from app.infrastructure.database.specification_jobs import SpecificationJobs
from app.infrastructure.database.term_observations import Observations
from app.infrastructure.database.term_registry import Registry
from app.infrastructure.database.vi_rate import RequestWindow
from app.infrastructure.database.vi_sync import ProductSync
from app.infrastructure.kimi import KimiClient
from app.infrastructure.mapper import Mapper
from app.infrastructure.source_credentials import CredentialsCipher
from app.infrastructure.sources import petrovich
from app.infrastructure.sources.adl.publication import AdlClient
from app.infrastructure.sources.browser import BrowserPublication
from app.infrastructure.sources.coded_xlsx import LotarParser, ZenonParser
from app.infrastructure.sources.econ import VERSION as ECON_VERSION
from app.infrastructure.sources.econ import parse_econ
from app.infrastructure.sources.efi import VERSION as EFI_VERSION
from app.infrastructure.sources.efi import EfiParser
from app.infrastructure.sources.ekomera import VERSION as EKOMERA_VERSION
from app.infrastructure.sources.ekomera import EkomeraParser
from app.infrastructure.sources.elcom import ElcomParser
from app.infrastructure.sources.electropompa import ElectropompaParser
from app.infrastructure.sources.energy import EnergyParser
from app.infrastructure.sources.fiztech import parser as fiztech
from app.infrastructure.sources.gazovik import VERSION as GAZOVIK_VERSION
from app.infrastructure.sources.gazovik import GazovikParser
from app.infrastructure.sources.generic import WEB_VERSION, XLSX_VERSION, GenericParser, parse_web
from app.infrastructure.sources.grandfar import VERSION as GRANDFAR_VERSION
from app.infrastructure.sources.grandfar import GrandfarParser
from app.infrastructure.sources.http import SupplierHTTP
from app.infrastructure.sources.imp_pumps import VERSION as IMP_PUMPS_VERSION
from app.infrastructure.sources.imp_pumps import ImpPumpsParser
from app.infrastructure.sources.impuls import VERSION as IMPULS_VERSION
from app.infrastructure.sources.impuls import ImpulsParser
from app.infrastructure.sources.katvul import VERSION as KATVUL_VERSION
from app.infrastructure.sources.katvul import KatvulParser
from app.infrastructure.sources.kflex import VERSION as KFLEX_VERSION
from app.infrastructure.sources.kflex import KflexParser
from app.infrastructure.sources.kipa import KipaParser
from app.infrastructure.sources.kipa_web import KipaWeb
from app.infrastructure.sources.kpsr import KpsrParser
from app.infrastructure.sources.krats import VERSION as KRATS_VERSION
from app.infrastructure.sources.krats import KratsParser
from app.infrastructure.sources.ld_pride import VERSION as LD_PRIDE_VERSION
from app.infrastructure.sources.ld_pride import LdPrideParser
from app.infrastructure.sources.metallservis import publication as metallservis_publication
from app.infrastructure.sources.newinex import NewinexParser
from app.infrastructure.sources.price_formats import tabular_price
from app.infrastructure.sources.pumpman import PumpmanParser
from app.infrastructure.sources.rashwork import VERSION as RASHWORK_VERSION
from app.infrastructure.sources.rashwork import RashworkParser
from app.infrastructure.sources.ridan.publication import Client as RidanClient
from app.infrastructure.sources.rosma import RosmaParser
from app.infrastructure.sources.santech.parser import VERSION as SANTECH_VERSION
from app.infrastructure.sources.santech.parser import SantechParser
from app.infrastructure.sources.shimge import ShimgeParser
from app.infrastructure.sources.temper import TemperParser
from app.infrastructure.sources.teplosila import TeplosilaParser
from app.infrastructure.sources.upp import UppParser
from app.infrastructure.sources.vector_boilers import VERSION as VECTOR_VERSION
from app.infrastructure.sources.vector_boilers import parse_vector
from app.infrastructure.sources.veda import VedaParser
from app.infrastructure.sources.volgopromstroi import VolgopromstroiParser
from app.infrastructure.sources.vseinstrumenti.catalog_parser import VERSION as VI_VERSION
from app.infrastructure.sources.vseinstrumenti.catalog_parser import parse_catalog
from app.infrastructure.sources.vseinstrumenti.openapi import OpenAPI
from app.infrastructure.sources.vzlet_armatura import VERSION as VZLET_ARMATURA_VERSION
from app.infrastructure.sources.vzlet_armatura import VzletArmaturaParser
from app.infrastructure.sources.vzlet_ter import VzletTerParser
from app.infrastructure.sources.xotpipe import XotpipeParser
from app.infrastructure.specification_io import SpecificationDocuments
from app.infrastructure.specification_search import ProductVectors, SharedModels
from app.infrastructure.specification_web import OnlineClient
from app.infrastructure.storage import Storage, digest, safe_name
from app.infrastructure.term_index import TermIndex
from app.settings import Settings


class SourceDownloader:
    """Выбирает клиент по сохранённому способу подключения серии."""

    def __init__(self, websites: SupplierHTTP, vi: OpenAPI):
        self.websites = websites
        self.vi = vi

    def download(self, source, path, previous):
        if source.get("adapter") == "ldrf" or managed_ldrf_host(source.get("url") or ""):
            raise SourceAccessError("Для ТД ЛД разрешён только управляемый экспорт")
        if source.get("adapter") == "metallservis" or managed_metallservis_page(
            source.get("url") or ""
        ):
            raise SourceAccessError("Для МЕТАЛЛСЕРВИС используйте общий архив")
        if source.get("adapter") == "ridan" or managed_ridan_page(source.get("url") or ""):
            raise SourceAccessError("Ридан обновляется только по реестру публикаций")
        client = self.vi if source["kind"] == "openapi" else self.websites
        return client.download(source, path, previous)


PUMP_PARSERS = {
    "pumpman": PumpmanParser,
    "shimge": ShimgeParser,
    "kipa_xlsx": KipaParser,
    "electropompa": ElectropompaParser,
}


class Container:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.engine = database(settings)
        self.jobs = JobRepository(
            self.engine,
            settings.job_timeout_seconds,
            settings.vi_catalog_timeout_seconds,
            settings.supplier_timezone,
        )
        self.catalog = Catalog(
            self.engine,
            settings.catalog_stats_interval_seconds,
            settings.catalog_choices_ttl,
            settings.supplier_timezone,
        )
        self.agreements = AgreementRepository(self.engine)
        self.procurement = ProcurementRepository(self.engine, self.agreements)
        self.onec = OneCRepository(self.engine)
        self.mapper = Mapper(settings)
        self.mapper_matching = MapperMatching(self.procurement, self.mapper)
        self.storage = Storage(settings.data_dir)
        self.identity = ProductIdentityRepository(self.engine, settings.import_batch_size)
        self.import_store = ImportStore(
            self.jobs,
            Publisher(
                settings.import_batch_size,
                self.identity,
            ),
            self.storage,
        )
        santech = SantechParser(settings)
        generic = GenericParser(settings)
        cipher = CredentialsCipher(settings.supplier_credentials_key.get_secret_value())
        self.vi = OpenAPI(
            settings.vi_openapi_token, settings.http_timeout_seconds, window=RequestWindow(settings)
        )
        self.import_store.vi_sync_enabled = settings.vi_products_sync_enabled
        self.vi_sync = ProductSync(self.import_store, self.vi, settings)
        self.offer_prices = OfferPrices(self.import_store)
        self.refresh_offer_quote = RefreshOfferQuote(self.offer_prices, self.vi.quote)
        self.spec_jobs = SpecificationJobs(self.jobs)
        self.spec_documents = SpecificationDocuments(self.storage, settings)
        self.spec_catalog = SpecificationCatalog(self.engine, self.agreements)
        self.vectors = ProductVectors(settings)
        self.models = SharedModels(settings)
        self.terms = Registry(self.engine)
        self.term_index = TermIndex(self.terms, self.models, settings)
        self.resolve_terms = Resolution(
            Observations(self.engine, settings), self.term_index, self.models, settings
        )
        self.enrichment_jobs = EnrichmentJobs(self.engine, settings)
        self.catalog_enrichment = CatalogEnrichment(self.enrichment_jobs, self.models, settings)
        self.indexing = ProductIndexing(
            self.spec_catalog, self.spec_jobs, self.models, self.vectors, settings
        )
        self.spec_names = SpecificationNames(self.models, self.vectors, self.spec_catalog, settings)
        self.kimi = KimiClient(settings, storage=self.storage)
        self.online = OnlinePricing(
            self.spec_jobs,
            self.spec_documents,
            OnlineClient(settings, self.storage),
            self.kimi,
            settings,
            models=self.models,
        )
        self.spec_review = SpecificationReview(
            self.spec_jobs,
            self.spec_documents,
            self.spec_catalog,
            settings,
            self.online,
        )
        self.spec_pricing = SpecificationPricing(
            self.spec_documents,
            self.spec_catalog,
            self.spec_names,
            self.vectors,
            self.spec_jobs,
            settings,
            self.resolve_terms,
        )
        websites = SupplierHTTP(
            settings.http_timeout_seconds,
            settings.upload_max_bytes,
            cipher.decrypt,
            santech.validate_zip,
            renderer=BrowserPublication(settings.supplier_browser_url),
            pdf_pages=settings.price_pdf_max_pages,
            settings=settings,
        )
        self.downloader = SourceDownloader(websites, self.vi)
        self.kipa_web = KipaWeb(websites, settings)
        self.adl = AdlImport(self.import_store, websites, settings)
        self.ldrf = LdrfImport(self.import_store, settings, self.catalog.record_connection)
        checks = Path(".tmp/temp/supplier-connections")
        self.connections = SupplierConnections(
            self.catalog,
            self.downloader,
            cipher,
            checks,
            adl_probe=lambda source: AdlClient(websites, source).probe(self.adl),
            metallservis_probe=lambda source: metallservis_publication.probe(settings, source),
            ridan_probe=lambda: RidanClient(settings, checks).probe(),
            kipa_discover=lambda source: self.kipa_web.discover(source),
        )

        equipment = {
            "teplosila_xls": TeplosilaParser,
            "energotehnomash_xlsx": EnergyParser,
            "rosma_xls": RosmaParser,
            "temper_brass_xlsx": TemperParser,
            "uralprompribor_pdf": UppParser,
            "volgopromstroi_fs_ix_pdf": VolgopromstroiParser,
            "xotpipe_xls": XotpipeParser,
            "newinex_xlsx": NewinexParser,
            "veda_xls": VedaParser,
            "elcom_xlsx": ElcomParser,
            "lotar_xlsx": LotarParser,
            "zenon_xlsx": ZenonParser,
        }

        def parse(path, source, checkpoint):
            if source["adapter"] == "fiztech":
                return fiztech.parse_pdf(path, source, checkpoint, settings)
            if source["kind"] == "openapi":
                return parse_catalog(path, source, checkpoint)
            if source["kind"] == "web":
                return parse_web(path, source["config"])
            if source["config"].get("parser") == ECON_PROFILE:
                return parse_econ(path, source, checkpoint, settings)
            if source["config"].get("parser") == VECTOR_PROFILE:
                return parse_vector(path, source, checkpoint, settings)
            if parser := equipment.get(source["config"].get("parser")):
                config = {
                    **source["config"],
                    "original_filename": source.get("filename") or path.name,
                }
                if parser in (UppParser, VolgopromstroiParser, XotpipeParser, VedaParser):
                    return parser(settings).parse_configured(path, config, checkpoint)
                with tabular_price(path, settings, config, checkpoint) as (table, extension):
                    parsed = parser(settings).parse_configured(table, config, checkpoint)
                    parsed.counts["file_format"] = extension
                    return parsed
            excel_profile = {
                KRATS_PROFILE: KratsParser,
                IMPULS_PROFILE: ImpulsParser,
                IMP_PUMPS_PROFILE: ImpPumpsParser,
                **PUMP_PARSERS,
                GAZOVIK_PROFILE: GazovikParser,
                KFLEX_PROFILE: KflexParser,
                KATVUL_PROFILE: KatvulParser,
                EKOMERA_PROFILE: EkomeraParser,
                GRANDFAR_PROFILE: GrandfarParser,
                VZLET_ARMATURA_PROFILE: VzletArmaturaParser,
                VZLET_TER_PROFILE: VzletTerParser,
                KPSR_PROFILE: KpsrParser,
            }.get(source["config"].get("parser"))
            if excel_profile:
                parsed = excel_profile(settings).parse_configured(
                    path,
                    {**source["config"], "original_filename": source.get("filename") or path.name},
                    checkpoint,
                )
                parsed.counts["file_format"] = "xlsm" if excel_profile is KpsrParser else "xlsx"
                return parsed
            with tabular_price(path, settings, source["config"], checkpoint) as (table, extension):
                if source["adapter"] == "santech":
                    parsed = santech.parse(table, checkpoint)
                elif source["config"].get("parser") == LD_PRIDE_PROFILE:
                    parsed = LdPrideParser(settings).parse_configured(
                        table, source["config"], checkpoint
                    )
                elif source["config"].get("parser") in EFI_PROFILES:
                    parsed = EfiParser(settings).parse_configured(
                        table, source["config"], checkpoint
                    )
                elif source["config"].get("parser") in RASHWORK_PROFILES:
                    parsed = RashworkParser(settings).parse_configured(
                        table, source["config"], checkpoint
                    )
                else:
                    config = source["config"]
                    if valtec.public_source(source):
                        config = dict(config, _valtec_public=True)
                    parsed = generic.parse_configured(table, config, checkpoint)
                parsed.counts["file_format"] = extension
                return parsed

        def algorithm(source: dict) -> str:
            if source["adapter"] == "fiztech":
                return fiztech.VERSION
            if parser := equipment.get(source["config"].get("parser")):
                return parser.version
            if source["kind"] == "openapi":
                return VI_VERSION
            if source["kind"] == "web":
                return WEB_VERSION
            if source["config"].get("parser") == ECON_PROFILE:
                return ECON_VERSION
            if source["config"].get("parser") == VECTOR_PROFILE:
                return VECTOR_VERSION
            if source["config"].get("parser") == LD_PRIDE_PROFILE:
                return LD_PRIDE_VERSION
            if source["config"].get("parser") == VZLET_ARMATURA_PROFILE:
                return VZLET_ARMATURA_VERSION
            if source["config"].get("parser") == VZLET_TER_PROFILE:
                return VzletTerParser.version
            if source["config"].get("parser") == KPSR_PROFILE:
                return KpsrParser.version
            if source["config"].get("parser") == KRATS_PROFILE:
                return KRATS_VERSION
            if source["config"].get("parser") == IMPULS_PROFILE:
                return IMPULS_VERSION
            if source["config"].get("parser") == IMP_PUMPS_PROFILE:
                return IMP_PUMPS_VERSION
            if profile := PUMP_PARSERS.get(source["config"].get("parser")):
                return profile.version
            if source["config"].get("parser") in EFI_PROFILES:
                return EFI_VERSION
            if source["config"].get("parser") == GAZOVIK_PROFILE:
                return GAZOVIK_VERSION
            if source["config"].get("parser") == KFLEX_PROFILE:
                return KFLEX_VERSION
            if source["config"].get("parser") == EKOMERA_PROFILE:
                return EKOMERA_VERSION
            if source["config"].get("parser") == GRANDFAR_PROFILE:
                return GRANDFAR_VERSION
            if source["config"].get("parser") == KATVUL_PROFILE:
                return KATVUL_VERSION
            if source["config"].get("parser") in RASHWORK_PROFILES:
                return RASHWORK_VERSION
            if valtec.public_source(source):
                return valtec.VERSION
            return SANTECH_VERSION if source["adapter"] == "santech" else XLSX_VERSION

        self.listings = Listings(self.jobs)
        self.listing_adapters = {
            petrovich.KEY: petrovich.Petrovich(
                self.listings,
                settings.petrovich_socket,
                settings.http_timeout_seconds,
                settings.petrovich_price_region,
                publication=lambda: RegistryPublication(self.import_store),
            )
        }
        self.jobs.registry = self.listing_adapters[petrovich.KEY]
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
            self.listing_adapters,
            adl=self.adl,
            ldrf=self.ldrf,
            cnp=CnpImport(self.import_store, settings),
            metallservis=MetallservisImport(self.import_store, settings),
            kipa_import=KipaImport(self.import_store, KipaParser(settings), self.kipa_web),
            ridan=RidanImport(self.import_store, settings),
        )
