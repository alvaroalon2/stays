"""Price a hotel for a price watch: one number per stay, per hotel and per booking page.

Fork addition (not in upstream). Two modes:

* **Hotel mode** (``hotel`` given): find that property in the search results, fetch its detail
  page and return the cheapest rate plan, optionally of one provider (the "page": Booking.com,
  Expedia, the hotel's own site...) and optionally only refundable ones.
* **Market mode** (no ``hotel``): median list price of the first results for the place, a
  steadier number than any single hotel.

Rate plan prices are per night (they do not change with the length of the stay), so the
total is the nightly price times the nights. Prices are before taxes and fees when the rate
plan says so (``includes_taxes_and_fees`` is False).
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from statistics import median

from stays.models.google_hotels.base import Currency, DateRange, GuestInfo, Location
from stays.models.google_hotels.detail import RatePlan
from stays.models.google_hotels.hotels import HotelSearchFilters
from stays.models.google_hotels.policy import CancellationPolicyKind
from stays.search.client import BatchExecuteError, TransientBatchExecuteError
from stays.search.hotels import SearchHotels

_NOISE = {"hotel", "hotels", "the", "a", "by", "and", "y", "de", "la", "el", "hostal", "apartamentos", "apartments"}
MIN_MATCH = 0.6
MARKET_SAMPLE = 15


class WatchError(RuntimeError):
    """The watch cannot be priced. ``status`` follows HTTP: 404 not found, 502 no usable data."""

    def __init__(self, message: str, status: int = 502) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class WatchPrice:
    price: float  # total for the stay
    nightly: float
    nights: int
    currency: str
    title: str  # what was priced: hotel name (and provider) or the place
    image: str | None = None
    provider: str | None = None
    detail: str = ""
    candidates: list[str] = field(default_factory=list)


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().casefold()
    return re.sub(r"[^a-z0-9 ]+", " ", text)


def _tokens(text: str) -> set[str]:
    return {t for t in _norm(text).split() if t not in _NOISE}


def match_score(wanted: str, name: str) -> float:
    """0..1: share of the wanted words found in the name, blended with string similarity."""
    want, have = _tokens(wanted), _tokens(name)
    if not want or not have:
        return 0.0
    overlap = len(want & have) / len(want)
    ratio = SequenceMatcher(None, " ".join(sorted(want)), " ".join(sorted(have))).ratio()
    return round(0.7 * overlap + 0.3 * ratio, 3)


def pick_hotel(results, wanted: str):
    scored = sorted(((match_score(wanted, h.name), h) for h in results), key=lambda s: -s[0])
    if not scored or scored[0][0] < MIN_MATCH:
        names = ", ".join(h.name for _, h in scored[:5])
        raise WatchError(f"Hotel '{wanted}' not found in the results. Closest: {names or 'none'}", 404)
    return scored[0][1]


def pick_rate(rooms, provider: str | None, free_cancellation: bool) -> tuple[RatePlan, str]:
    rates = [(r, room.name) for room in rooms for r in room.rates if r.price]
    if provider:
        rates = [x for x in rates if _norm(provider).strip() in _norm(x[0].provider)]
    if free_cancellation:
        rates = [x for x in rates if x[0].cancellation.kind != CancellationPolicyKind.NON_REFUNDABLE]
    if not rates:
        what = " and ".join(
            p
            for p in [f"provider '{provider}'" if provider else "", "free cancellation" if free_cancellation else ""]
            if p
        )
        raise WatchError(f"No rate plan matches {what or 'the dates'} for this hotel", 404)
    return min(rates, key=lambda x: x[0].price)


def watch_price(
    place: str,
    check_in: str,
    check_out: str,
    adults: int = 2,
    hotel: str | None = None,
    provider: str | None = None,
    free_cancellation: bool = False,
    currency: str = "EUR",
    client: SearchHotels | None = None,
) -> WatchPrice:
    try:
        return _watch_price(place, check_in, check_out, adults, hotel, provider, free_cancellation, currency, client)
    except TransientBatchExecuteError as e:  # 429 / captcha / network: back off, do not retry here
        raise WatchError(f"Google is rate limiting or unreachable: {e}", 429) from e
    except BatchExecuteError as e:  # the response shape changed
        raise WatchError(f"Google answered in an unexpected format: {e}", 502) from e


def _watch_price(
    place, check_in, check_out, adults, hotel, provider, free_cancellation, currency, client
) -> WatchPrice:
    api = client or SearchHotels()
    dates = DateRange(check_in=check_in, check_out=check_out)
    nights = max(1, (dates.check_out - dates.check_in).days)
    cur = Currency(currency)
    query = f"{hotel} {place}" if hotel else f"{place} hotels"
    filters = HotelSearchFilters(
        location=Location(query=query), dates=dates, guests=GuestInfo(adults=adults), currency=cur
    )
    results = api.search(filters)
    if not results:
        raise WatchError("Google returned no hotels for that search", 404)

    if not hotel:
        sample = [h.display_price for h in results[:MARKET_SAMPLE] if h.display_price]
        if len(sample) < 3:
            raise WatchError("Too few priced hotels to build a market price")
        nightly = float(median(sample))
        image = next((u for h in results for u in h.image_urls[:1]), None)
        return WatchPrice(
            nightly * nights,
            nightly,
            nights,
            currency,
            f"{place} (median of {len(sample)} hotels)",
            image,
            None,
            f"median {nightly:g} {currency}/night of {len(sample)} hotels",
        )

    chosen = pick_hotel(results, hotel)
    detail = api.get_details(chosen.entity_key, dates, location=filters.location, currency=cur)
    rate, room = pick_rate(detail.rooms, provider, free_cancellation)
    if rate.currency != currency:
        raise WatchError(f"Google priced this hotel in {rate.currency}, not {currency}")
    images = detail.image_urls or chosen.image_urls
    flags = [
        ("refundable" if rate.cancellation.kind != CancellationPolicyKind.NON_REFUNDABLE else "non-refundable"),
        "breakfast" if rate.breakfast_included else "",
    ]
    return WatchPrice(
        price=float(rate.price) * nights,
        nightly=float(rate.price),
        nights=nights,
        currency=currency,
        title=f"{detail.name} · {rate.provider}",
        image=images[0] if images else None,
        provider=rate.provider,
        detail=f"{room}, {', '.join(f for f in flags if f)}, {rate.price} {currency}/night"
        + ("" if rate.includes_taxes_and_fees else " before taxes/fees"),
        candidates=[h.name for h in results[:5]],
    )
