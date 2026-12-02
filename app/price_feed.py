import re
import socket
import ssl
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from http.client import HTTPException, HTTPSConnection
from ipaddress import ip_address
from time import monotonic
from urllib.parse import urlsplit
from xml.etree import ElementTree


DEFAULT_FEED_MARKUP = "80"
FEED_INTERVAL_MINUTES = 15
MAX_FEED_SIZE = 16 * 1024 * 1024


class FeedError(Exception):
    pass


@dataclass(frozen=True)
class FeedOffers:
    prices: dict[str, tuple[str, str | None]]
    links: dict[str, str]


def feed_markup_percent(value: str) -> str:
    value = value.strip().replace(",", ".")
    if not re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,2})?", value):
        raise ValueError("Введите наценку в процентах, например 80 или 80,5.")
    return format(Decimal(value).normalize(), "f")


def retail_price(old_price: str | None, markup_percent: str | None) -> str | None:
    if old_price is None or markup_percent is None:
        return None
    factor = 1 + Decimal(markup_percent) / 100
    return format((Decimal(old_price) / factor).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")


class FeedConnection(HTTPSConnection):
    def __init__(self, host: str, address: str, timeout: float) -> None:
        super().__init__(host, timeout=timeout)
        self.address = address
        self.tls = ssl.create_default_context()

    def connect(self) -> None:
        with socket.create_connection((self.address, 443), self.timeout) as connection:
            self.sock = self.tls.wrap_socket(connection, server_hostname=self.host)


def download_feed(url: str) -> bytes:
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        valid = (parsed.scheme == "https" and host and parsed.port in (None, 443)
                 and parsed.username is None and parsed.password is None and not parsed.fragment
                 and not any(character.isspace() for character in url))
    except ValueError:
        valid = False
    if not valid or not host:
        raise FeedError("Введите публичный HTTPS-адрес XML-фида без логина и пароля.")
    try:
        host = host.encode("idna").decode("ascii")
        addresses = list(dict.fromkeys(entry[4][0] for entry in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)))
    except (OSError, UnicodeError):
        raise FeedError("Не удалось найти сервер XML-фида.") from None
    if not addresses or any(not ip_address(address).is_global or ip_address(address).is_multicast for address in addresses):
        raise FeedError("Для XML-фида нужен публичный HTTPS-адрес.")
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    deadline = monotonic() + 20
    for address in addresses:
        remaining = deadline - monotonic()
        if remaining <= 0:
            break
        connection = FeedConnection(host, address, min(5, remaining))
        try:
            connection.request("GET", path, headers={"Accept": "application/xml, text/xml", "Accept-Encoding": "identity"})
            with connection.getresponse() as response:
                if response.status != 200:
                    raise FeedError(f"Сервер фида вернул HTTP {response.status}. Укажите прямой адрес XML.")
                data = bytearray()
                while piece := response.read1(65536):
                    data.extend(piece)
                    if len(data) > MAX_FEED_SIZE:
                        raise FeedError("Размер XML-фида превышает 16 МБ.")
                    if monotonic() > deadline:
                        raise FeedError("Фид загружается слишком долго.")
                return bytes(data)
        except (OSError, HTTPException):
            continue
        except (UnicodeError, ValueError):
            raise FeedError("Не удалось прочитать адрес XML-фида.") from None
        finally:
            connection.close()
    raise FeedError("Не удалось загрузить XML-фид по HTTPS.")


def product_link(value: str) -> str | None:
    value = value.strip()
    if len(value) > 2048 or re.search(r"[\\\s\x00-\x1f\x7f]", value):
        return None
    try:
        parsed = urlsplit(value)
        if (parsed.scheme == "https" and parsed.hostname and parsed.port in (None, 443)
                and parsed.username is None and parsed.password is None):
            return value
    except ValueError:
        pass
    return None


def parse_feed(data: bytes) -> FeedOffers:
    try:
        content = data.decode("utf-8-sig")
        if "<!ENTITY" in content:
            raise FeedError("XML-фид содержит неподдерживаемое объявление сущности.")
        root = ElementTree.fromstring(content)
    except (UnicodeError, ElementTree.ParseError):
        raise FeedError("Сервер вернул некорректный XML в UTF-8.") from None
    if root.tag != "yml_catalog" or root.find("./shop/offers") is None:
        raise FeedError("В фиде не найден раздел yml_catalog / shop / offers.")
    prices = {}
    links = {}
    ambiguous_links = set()
    for offer in root.findall("./shop/offers/offer"):
        identifier = offer.get("id", "")
        if not identifier.strip():
            continue
        link = product_link(offer.findtext("url") or "")
        if link and identifier not in ambiguous_links:
            if identifier in links and links[identifier] != link:
                del links[identifier]
                ambiguous_links.add(identifier)
            else:
                links[identifier] = link
        raw = (offer.findtext("oldprice") or "").strip().replace(",", ".")
        currency = (offer.findtext("currencyId") or "").strip().upper() or None
        if (not re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,2})?", raw)
                or currency is not None and not re.fullmatch(r"[A-Z]{3}", currency)):
            continue
        old_price = Decimal(raw)
        if old_price <= 0:
            continue
        value = format(old_price.normalize(), "f"), currency
        if identifier in prices and prices[identifier] != value:
            raise FeedError("В фиде найдены разные зачёркнутые цены для одного артикула.")
        prices[identifier] = value
    if not prices:
        raise FeedError("В фиде нет предложений с положительной ценой oldprice.")
    return FeedOffers(prices, links)


def fetch_feed(url: str) -> FeedOffers:
    return parse_feed(download_feed(url))
