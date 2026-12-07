# app/infrastructure/source_credentials.py
"""Шифрование реквизитов источника с привязкой к его адресу."""

import json

from cryptography.fernet import Fernet, InvalidToken

from app.application.source_ports import SourceAccessError, SourceCredentials
from app.application.supplier_enrichment import supplier_origin


class CredentialsCipher:
    def __init__(self, key: str) -> None:
        self.cipher = Fernet(key) if key else None

    def encrypt(self, url: str, credentials: SourceCredentials) -> str:
        plaintext = json.dumps([supplier_origin(url), credentials.username, credentials.password])
        return self.key().encrypt(plaintext.encode("utf-8")).decode("ascii")

    def decrypt(self, url: str, token: str) -> SourceCredentials:
        cipher = self.key()
        try:
            origin, username, password = json.loads(cipher.decrypt(token))
        except (InvalidToken, ValueError, TypeError):
            raise SourceAccessError("Не удалось прочитать сохранённые учётные данные") from None
        if origin != list(supplier_origin(url)):
            raise SourceAccessError("Для нового адреса введите логин и пароль")
        return SourceCredentials(username, password)

    def key(self) -> Fernet:
        if not self.cipher:
            raise SourceAccessError("Серверный ключ шифрования поставщиков пока не настроен")
        return self.cipher
