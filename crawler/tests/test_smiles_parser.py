"""Parse da Smiles usado pela ponte da extensão (smiles_parser.py)."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from worker.smiles_parser import (  # noqa: E402
    AVAILABILITY_URL_FRAGMENT,
    SmilesRejectedError,
    build_url,
    parse_smiles_flights,
)
from worker.utils import cheapest_snapshots, flight_to_snapshot  # noqa: E402

PAYLOAD = {
    "requestedFlightSegmentList": [{
        "flightList": [{
            "uid": "efemero",
            "flightNumber": "6053",
            "cabin": "ECONOMIC",
            "stops": 0,
            "availableSeats": 4,
            "airline": {"code": "G3", "name": "GOL"},
            "departure": {"date": "2026-12-01T09:05:00", "airport": {"code": "SDU"}},
            "arrival": {"date": "2026-12-01T10:10:00", "airport": {"code": "CGH"}},
            "duration": {"hours": 1, "minutes": 5},
            "fareList": [
                {"type": "SMILES", "miles": 17820, "money": 0},
                {"type": "SMILES_CLUB", "miles": 16038, "money": 0},
            ],
        }],
    }],
}


def test_build_url_points_to_search_page():
    url = build_url("SDU", "CGH", "2026-12-01", 1)
    assert url.startswith("https://www.smiles.com.br/mfe/emissao-passagem?")
    assert "originAirport=SDU" in url and "destinationAirport=CGH" in url and "cabin=ALL" in url


def test_capture_fragment_matches_api_url():
    api = ("https://api-air-flightsearch-blue.smiles.com.br/v1/airlines/search?cabin=ALL"
           "&originAirportCode=SDU&destinationAirportCode=CGH&departureDate=2026-12-01")
    assert AVAILABILITY_URL_FRAGMENT in api


def test_parses_flights_into_snapshot():
    flights = parse_smiles_flights(PAYLOAD)
    assert len(flights) == 1
    snapshot = flight_to_snapshot(flights[0], "2026-12-01", "smiles")
    assert snapshot["class"] == "Economy"
    assert snapshot["flight_number"] == "6053"


def test_rejection_raises_instead_of_zero_flights():
    with pytest.raises(SmilesRejectedError, match="Something went wrong"):
        parse_smiles_flights({"message": "Something went wrong", "clientIP": "x", "referenceId": "y"})


def test_empty_flight_list_is_zero_flights():
    assert parse_smiles_flights({"requestedFlightSegmentList": [{"flightList": []}]}) == []


def _with_fares(fares):
    import copy
    payload = copy.deepcopy(PAYLOAD)
    payload["requestedFlightSegmentList"][0]["flightList"][0]["fareList"] = fares
    return payload


def test_tax_comes_from_airline_cost_tax():
    # Formato real da resposta: a taxa vem em "g3": {"costTax": "62.14"} em cada tarifa.
    payload = _with_fares([
        {"type": "SMILES", "miles": 15600, "money": 0, "g3": {"costTax": "62.14", "productClass": "PA"}},
        {"type": "SMILES_CLUB", "miles": 14800, "money": 0, "g3": {"costTax": "62.14", "productClass": "PA"}},
        {"type": "MONEY", "miles": 0, "money": 285.9, "g3": {"costTax": "62.14", "productClass": "SL"}},
    ])
    flight = parse_smiles_flights(payload)[0]
    assert flight["taxes_cents"] == 6214
    assert flight_to_snapshot(flight, "2027-01-28", "smiles")["taxes_cents"] == 6214


def test_missing_tax_is_unknown():
    # Voos de parceiras não trazem costTax na busca: a taxa fica "a confirmar" (None), não 0.
    flight = parse_smiles_flights(PAYLOAD)[0]
    assert flight["taxes_cents"] is None
    assert flight_to_snapshot(flight, "2026-12-01", "smiles")["taxes_cents"] is None


def _flights(*cabins_and_miles):
    import copy
    flight = PAYLOAD["requestedFlightSegmentList"][0]["flightList"][0]
    entries = []
    for cabin, miles in cabins_and_miles:
        entry = copy.deepcopy(flight)
        entry["cabin"] = cabin
        entry["fareList"] = [{"type": "SMILES", "miles": miles, "money": 0}]
        entries.append(entry)
    flights = parse_smiles_flights({"requestedFlightSegmentList": [{"flightList": entries}]})
    return [flight_to_snapshot(f, "2027-03-01", "smiles") for f in flights]


@pytest.mark.parametrize("cabin, expected", [
    ("ECONOMIC", "Economy"),
    ("PREMIUM_ECONOMIC", "PremiumEconomy"),
    ("BUSINESS_AMERICAS", "PremiumEconomy"),  # "Gol Premium" no site
    ("COMFORT", "PremiumEconomy"),
    ("BUSINESS", "Business"),
    ("FIRST_CLASS", "First"),
])
def test_smiles_cabin_names(cabin, expected):
    assert _flights((cabin, 1000))[0]["class"] == expected


def test_gol_premium_does_not_replace_economy_price():
    # A Smiles manda o mesmo voo duas vezes: Econômica e Gol Premium.
    saved = cheapest_snapshots(_flights(("ECONOMIC", 12300), ("BUSINESS_AMERICAS", 33700)))
    assert {s["class"]: s["miles_price"] for s in saved} == {"Economy": 12300, "PremiumEconomy": 33700}


@pytest.mark.parametrize("prices", [(12300, 33700), (33700, 12300), (0, 12300), (12300, 0)])
def test_repeated_flight_keeps_lowest_price(prices):
    saved = cheapest_snapshots(_flights(*[("ECONOMIC", p) for p in prices]))
    assert [s["miles_price"] for s in saved] == [12300]
