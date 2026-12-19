"""Hotel watch pricing: name matching and rate plan choice (offline)."""

import pytest

from stays.models.google_hotels.detail import RatePlan, RoomType
from stays.models.google_hotels.policy import CancellationPolicy, CancellationPolicyKind
from stays.watch import WatchError, match_score, pick_hotel, pick_rate


class H:
    def __init__(self, name):
        self.name = name


def plan(provider, price, kind=CancellationPolicyKind.NON_REFUNDABLE):
    return RatePlan(provider=provider, price=price, currency="EUR", cancellation=CancellationPolicy(kind=kind))


ROOMS = [
    RoomType(
        name="Standard",
        rates=[plan("Expedia.es", 170), plan("Booking.com", 210, CancellationPolicyKind.FREE_UNTIL_DATE)],
    ),
    RoomType(
        name="Suite",
        rates=[plan("Booking.com", 300), plan("Lisboa Pessoa Hotel", 190, CancellationPolicyKind.FREE_UNTIL_DATE)],
    ),
]


def test_match_ignores_accents_and_noise_words():
    assert match_score("hotel lisboa pessoa", "Lisboa Pessoa Hotel") > 0.9
    assert match_score("Casa Balthazar", "Casa Balthazar") > 0.95
    assert match_score("Hilton Paris", "Lisboa Pessoa Hotel") < 0.3


def test_pick_hotel_best_match_or_clear_error():
    results = [H("Internacional Design Hotel"), H("Hotel Portugal - Portugal Boutique Hotel")]
    assert pick_hotel(results, "Portugal Boutique Hotel").name.startswith("Hotel Portugal")
    with pytest.raises(WatchError) as e:
        pick_hotel(results, "Hilton Madrid")
    assert e.value.status == 404 and "Closest" in str(e.value)


def test_pick_rate_cheapest_overall_by_provider_and_refundable():
    assert pick_rate(ROOMS, None, False)[0].price == 170
    assert pick_rate(ROOMS, "booking", False)[0].price == 210
    rate, room = pick_rate(ROOMS, None, True)
    assert (rate.provider, rate.price, room) == ("Lisboa Pessoa Hotel", 190, "Suite")
    with pytest.raises(WatchError):
        pick_rate(ROOMS, "Agoda", False)


class FakeApi:
    """Stands in for SearchHotels so watch_price runs offline."""

    def __init__(self, results, rooms=None, error=None):
        self.results, self.rooms, self.error = results, rooms or [], error

    def search(self, filters):
        if self.error:
            raise self.error
        return self.results

    def get_details(self, entity_key, dates, location=None, currency=None):
        from types import SimpleNamespace

        return SimpleNamespace(name="Lisboa Pessoa Hotel", rooms=self.rooms, image_urls=["http://img/1"])


def hotel(name, price):
    from types import SimpleNamespace

    return SimpleNamespace(name=name, display_price=price, entity_key="k-" + name, image_urls=["http://img/" + name])


def test_watch_price_hotel_mode_total_is_nightly_times_nights():
    from stays.watch import watch_price

    api = FakeApi([hotel("Lisboa Pessoa Hotel", 60)], ROOMS)
    w = watch_price("Lisbon", "2027-03-12", "2027-03-15", 2, hotel="Lisboa Pessoa", provider="Booking", client=api)
    assert (w.nightly, w.nights, w.price) == (210, 3, 630)
    assert w.title == "Lisboa Pessoa Hotel · Booking.com" and w.image == "http://img/1"


def test_watch_price_market_mode_uses_the_median():
    from stays.watch import watch_price

    api = FakeApi([hotel(f"H{i}", p) for i, p in enumerate([30, 40, 50, 60, 100])])
    w = watch_price("Lisbon", "2027-03-12", "2027-03-14", 2, client=api)
    assert (w.nightly, w.price) == (50, 100)


def test_watch_price_maps_google_errors():
    from stays.search.client import TransientBatchExecuteError
    from stays.watch import watch_price

    with pytest.raises(WatchError) as e:
        watch_price(
            "Lisbon", "2027-03-12", "2027-03-14", 2, client=FakeApi([], error=TransientBatchExecuteError("HTTP 429"))
        )
    assert e.value.status == 429
