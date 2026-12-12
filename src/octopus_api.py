import logging
import time
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, urlsplit

import requests
from requests.auth import HTTPBasicAuth

from .secrets_manager import get_api_key

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_SECONDS = 10
OCTOPUS_API_HOST = "api.octopus.energy"


class OctopusApiError(Exception):
    """Raised when the tariff API returns an error response."""

    def __init__(self, message: str, *, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


def _validate_authenticated_url(url: str) -> None:
    """Prevent API credentials being sent to an API-supplied pagination host."""
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except (AttributeError, TypeError, ValueError) as exc:
        raise OctopusApiError("Refusing to send account credentials to an invalid API URL.") from exc
    if (
        parsed.scheme != "https"
        or parsed.hostname != OCTOPUS_API_HOST
        or port not in (None, 443)
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise OctopusApiError("Refusing to send account credentials to an untrusted API URL.")


def _build_auth(api_key: str | None):
    if api_key is None:
        api_key = get_api_key()
    if not api_key:
        raise OctopusApiError("Missing API key.")

    return HTTPBasicAuth(api_key, "")


def _request_type(url: str) -> str:
    # Path components can contain account and meter identifiers. Return only
    # known route names, including for requests to API-provided pagination URLs.
    match urlsplit(url).path.strip("/").split("/"):
        case ["v1", "accounts", _]:
            return "account"
        case ["v1", "electricity-meter-points", _, "meters", _, "consumption"]:
            return "consumption"
        case ["v1", "products"]:
            return "product-list"
        case ["v1", "products", _]:
            return "product-details"
        case ["v1", "products", _, "electricity-tariffs", _, endpoint] if endpoint in {
            "standard-unit-rates", "day-unit-rates", "night-unit-rates", "standing-charges",
        }:
            return endpoint
        case _:
            return "unknown"


_refresh = ContextVar("account_refresh", default=None)


@contextmanager
def account_refresh(api_key, current):
    """Share connections and one immutable credential within this worker only."""
    with requests.Session() as session:
        token = _refresh.set((session, api_key, current))
        try:
            yield
        finally:
            _refresh.reset(token)


def page_session():
    scope = _refresh.get()
    return nullcontext(scope[0]) if scope else requests.Session()


def get_json(
    url: str,
    *,
    use_api_key: bool = False,
    api_key: str | None = None,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    """
    Fetches JSON data from a tariff API endpoint.

    Raises:
        OctopusApiError: If authentication is missing or response is not successful.
        requests.exceptions.RequestException: For network-level failures.
    """
    scope = _refresh.get()
    if scope and use_api_key:
        session, api_key, current = scope
        if not current():
            raise OctopusApiError("Account changed.")
    auth = None
    if use_api_key or api_key is not None:
        _validate_authenticated_url(url)
        auth = _build_auth(api_key)

    request_client = session or requests
    response = request_client.get(url, timeout=timeout, auth=auth)

    if response.status_code == 401:
        logger.warning("Octopus API authentication failed")
        raise OctopusApiError("Authentication failed for the API.", status_code=401)

    try:
        response.raise_for_status()
    except requests.exceptions.HTTPError as exc:
        logger.error("Octopus API HTTP error: status=%s request=%s", response.status_code, _request_type(url))
        detail = _extract_error_detail(response)
        message = f"API request failed with status {response.status_code}."
        if detail:
            message = f"{message} {detail}"
        raise OctopusApiError(message, status_code=response.status_code) from exc

    try:
        payload = response.json()
    except ValueError as exc:
        raise OctopusApiError("The API returned invalid JSON.") from exc

    if not isinstance(payload, dict):
        raise OctopusApiError("The API returned an unexpected response shape.")
    return payload


def _extract_error_detail(response):
    try:
        payload = response.json()
    except ValueError:
        return ""

    if not isinstance(payload, dict):
        return ""
    detail = payload.get("detail")
    return detail if isinstance(detail, str) else ""


def fetch_pages(url, *, api_key=None, session=None, limit=20):
    seen = set()
    while url:
        if url in seen or len(seen) >= limit:
            raise OctopusApiError("Invalid or excessive API pagination.")
        _validate_authenticated_url(url)
        seen.add(url)
        page = get_json(url, api_key=api_key, session=session)
        records = page.get("results")
        if not isinstance(records, list) or any(not isinstance(item, dict) for item in records):
            raise OctopusApiError("Invalid rate or product catalogue.")
        yield from records
        url = page.get("next")
        if url is not None and not isinstance(url, str):
            raise OctopusApiError("Invalid API pagination.")


def load_tariff_catalogue(cache, tariff_type, regions, api_key=None):
    from .price_logic import active_product, build_region_to_tariffs_map

    if tariff_type == "DUAL":
        # A dual-register agreement comes from account detection, not a guessed product.
        return {}
    base = "https://api.octopus.energy/v1/products/"
    products, stamp = cache.get("octopus_products_paged")
    if not isinstance(products, list) or not stamp or time.time() - stamp >= 86400:
        with requests.Session() as session:
            products = list(fetch_pages(base, session=session))
        cache.set("octopus_products_paged", products)
    target = active_product(products, tariff_type, datetime.now(UTC))
    if not target:
        raise OctopusApiError("No unambiguous active import tariff found.")
    code = target["code"]
    key = f"octopus_product_{code}"
    details, stamp = cache.get(key)
    if api_key or not isinstance(details, dict) or not stamp or time.time() - stamp >= 86400:
        details = get_json(base + quote(code, safe="-") + "/", use_api_key=tariff_type == "INTELLIGENT", api_key=api_key)
        cache.set(key, details)
    return build_region_to_tariffs_map(details, regions)
