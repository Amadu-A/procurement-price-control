# tests/conftest.py
"""Изолированные настройки и синтетические книги для проверок."""

from io import BytesIO

import pytest
from cryptography.fernet import Fernet
from openpyxl import Workbook

from app.domain.characteristics import Dictionary, install
from app.domain.term_seed import seed
from app.settings import Settings


def pytest_configure():
    install(Dictionary.from_snapshot(seed()))


TEST_SECRET = "separate-local-test-credential"


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        _env_file=".env.example",
        postgres_password=TEST_SECRET,
        rabbitmq_password=TEST_SECRET,
        operator_password=TEST_SECRET,
        session_secret=TEST_SECRET,
        supplier_credentials_key=Fernet.generate_key().decode("ascii"),
        onec_api_key=TEST_SECRET,
        mapper_base_url="",
        mapper_api_key="",
        postgres_host="127.0.0.1",
        postgres_db="procurement_quality",
        postgres_user="procurement_quality",
        data_dir=tmp_path / "data",
    )


@pytest.fixture
def xlsx():
    def build(rows, *, sheet_name="Прайс"):
        book = Workbook()
        sheet = book.active
        sheet.title = sheet_name
        for row in rows:
            sheet.append(row)
        output = BytesIO()
        book.save(output)
        book.close()
        return output.getvalue()

    return build
