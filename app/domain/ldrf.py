# app/domain/ldrf.py
"""Контракт выгрузки прайса и остатков торгового дома ЛД."""

URL = "https://xn--d1an.xn--p1ai/api/v1/external/export/products"
INN = "7447276227"
KPP = "744901001"
CODE = "ldrf_products"
FIELDS = ("id", "productSku", "name", "price", "prices", "properties", "warehouseStocks")
