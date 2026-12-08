# app/infrastructure/sources/http_auth.py
"""Распознавание входа по стандартной HTML-форме без выполнения скриптов."""

import re
from dataclasses import dataclass, field
from urllib.parse import urldefrag, urljoin

from lxml import etree, html

from app.application.source_ports import SourceAccessError, SourceCredentials, SourceFormatError
from app.application.supplier_enrichment import supplier_origin, supplier_url

_UNSUPPORTED = "Авторизация данного сайта не поддерживается"
_USER_FIELDS = {
    "login",
    "username",
    "user",
    "email",
    "userid",
    "userlogin",
    "account",
    "identifier",
}
_CHALLENGE = re.compile(
    r"captcha|recaptcha|turnstile|one.time.code|\botp\b|\bmfa\b|\b2fa\b|saml|oauth", re.I
)


@dataclass(frozen=True, slots=True)
class LoginForm:
    url: str
    fields: dict[str, str] = field(repr=False)


def document(body: bytes):
    try:
        encoding = None
        if not re.search(rb"<meta[^>]*charset\s*=|<\?xml[^>]*encoding\s*=", body[:8192], re.I):
            try:
                body.decode("utf-8")
                encoding = "utf-8"
            except UnicodeDecodeError:
                encoding = "windows-1251"
        return html.document_fromstring(
            body, parser=html.HTMLParser(no_network=True, encoding=encoding)
        )
    except (etree.LxmlError, ValueError) as error:
        raise SourceFormatError("Не удалось прочитать страницу публикации", 200) from error


def login_present(page) -> bool:
    return bool(page.xpath("//input[translate(@type,'PASSWORD','password')='password']"))


def challenge_present(page) -> bool:
    markers = page.xpath(
        "//input/@autocomplete | //input/@name | //iframe/@src | //script[@src]/@src | "
        "//form/@action | //*[@data-sitekey]/@class | //a[@rel='openid']/@href"
    )
    return any(_CHALLENGE.search(marker) for marker in markers) or bool(
        page.xpath("//*[@data-sitekey]")
    )


def username_control(fields):
    candidates = []
    for node in fields:
        if node.get("type", "text").lower() not in {"text", "email", "tel"}:
            continue
        name = re.sub(r"[^a-z]", "", node.get("name", "").lower())
        if node.get("autocomplete", "").lower() == "username" or name in _USER_FIELDS:
            return node
        candidates.append(node)
    return candidates[0] if len(candidates) == 1 else None


def login_form(page, url: str, credentials: SourceCredentials, rules: dict) -> LoginForm:
    if challenge_present(page):
        raise SourceAccessError(_UNSUPPORTED, 200)
    forms = []
    for form in page.xpath("//form"):
        controls = form.xpath(".//input[@name and not(@disabled)]")
        passwords = [node for node in controls if node.get("type", "").lower() == "password"]
        if rules.get("password_field"):
            passwords = [node for node in passwords if node.get("name") == rules["password_field"]]
        if len(passwords) != 1 or passwords[0].get("autocomplete") == "new-password":
            continue
        username = (
            next((node for node in controls if node.get("name") == rules["username_field"]), None)
            if rules.get("username_field")
            else username_control(controls)
        )
        if username is None or form.get("method", "").lower() != "post":
            continue
        destination = urldefrag(urljoin(url, form.get("action") or url))[0]
        if not supplier_url(destination) or supplier_origin(destination) != supplier_origin(url):
            raise SourceAccessError(_UNSUPPORTED, 200)
        hidden = {
            node.get("name"): node.get("value", "")
            for node in controls
            if node.get("type", "").lower() == "hidden"
        }
        if len(hidden) > 64:
            raise SourceAccessError(_UNSUPPORTED, 200)
        forms.append(
            LoginForm(
                destination,
                {
                    **hidden,
                    username.get("name"): credentials.username,
                    passwords[0].get("name"): credentials.password,
                },
            )
        )
    if len(forms) != 1:
        raise SourceAccessError(_UNSUPPORTED, 200)
    return forms[0]
