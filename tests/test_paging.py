"""Filters and pages, which the API, the MCP server and the dashboard share."""

from __future__ import annotations

import random
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from alertmux import api
from alertmux.adapters.base import FetchResult
from alertmux.dashboard import app as dashboard
from alertmux.dashboard.collector import DashboardCollector
from alertmux.query import AlertsResponse, select_alerts
from alertmux.schema import NormalisedAlert, Provenance

NOW = datetime(2026, 12, 31, tzinfo=timezone.utc)


def _alert(id, authority="ng-nimet", severity=None, event="Flood"):
    return NormalisedAlert(
        id=id, event=event, severity=severity,
        provenance=Provenance(
            authority=authority, source_id="s", source_url="https://example.test", retrieved_at=NOW,
        ),
    )


def _response(alerts, partial=False):
    return AlertsResponse(alerts=alerts, partial=partial, retrieved_at=NOW)


def _walk(fetch, limit, **filters):
    """Every page until the last, with `fetch()` called again for each one."""
    pages, cursor = [], None
    while True:
        s = select_alerts(fetch(), limit=limit, cursor=cursor, **filters)
        pages.append([a.id for a in s.alerts])
        cursor = s.next_cursor
        if cursor is None:
            return pages
        assert len(pages) < 500


def test_pages_hold_every_alert_once_at_any_size():
    rng = random.Random(1)
    for _ in range(200):
        ids = [f"s:{rng.randrange(1000)}" for _ in range(rng.randrange(40))]
        unique = sorted(set(ids))
        rng.shuffle(unique)
        pages = _walk(lambda: _response([_alert(i) for i in unique]), rng.randrange(1, 45))
        assert [i for p in pages for i in p] == sorted(unique)
        assert all(pages) or pages == [[]]


def test_no_alert_is_skipped_or_repeated_when_the_list_changes_between_pages():
    """The reason for a cursor. A page number fails this."""
    rng = random.Random(2)
    for _ in range(200):
        staying = {f"s:{rng.randrange(10**6):06}" for _ in range(30)}

        def fetch():
            passing = {f"s:{rng.randrange(10**6):06}" for _ in range(rng.randrange(30))}
            alerts = [_alert(i) for i in staying | passing]
            rng.shuffle(alerts)
            return _response(alerts)

        seen = [i for p in _walk(fetch, rng.randrange(1, 12)) for i in p]
        assert staying <= set(seen)
        assert len(seen) == len(set(seen))


def test_alerts_with_the_same_id_are_not_split_between_pages():
    alerts = [_alert(i) for i in ("a", "b", "b", "b", "c")]
    assert _walk(lambda: _response(alerts), 2) == [["a", "b", "b", "b"], ["c"]]
    assert _walk(lambda: _response(alerts[:4]), 2) == [["a", "b", "b", "b"]]


def test_filters_combine_and_the_total_counts_every_page():
    alerts = [
        _alert("1", severity="Severe", event="Flood Warning"),
        _alert("2", severity="Severe", event="FLOOD watch"),
        _alert("3", severity="Minor", event="Flood"),
        _alert("4", authority="us-noaa", severity="Severe", event="Flood"),
        _alert("5", severity="Severe", event="Heat"),
        _alert("6", severity=None, event="Flood"),
    ]
    s = select_alerts(
        _response(alerts), authority="ng-nimet", severity="Severe", event="flood", limit=1
    )
    assert ([a.id for a in s.alerts], s.total_matched, s.next_cursor) == (["1"], 2, "1")
    s = select_alerts(
        _response(alerts), authority="ng-nimet", severity="Severe", event="flood", limit=1, cursor="1"
    )
    assert ([a.id for a in s.alerts], s.total_matched, s.next_cursor) == (["2"], 2, None)


def test_only_an_unknown_authority_names_the_authorities():
    r = _response([_alert("1")], partial=True)
    assert select_alerts(r, authority="typo")[3:] == (["ng-nimet"], True)
    assert select_alerts(r, authority="ng-nimet", severity="Severe")[3:] == (None, None)
    # Past the end is an empty page of a known authority.
    assert select_alerts(r, authority="ng-nimet", limit=1, cursor="zzz")[:4] == ([], 1, None, None)


class _Adapter:
    source_id = "s"
    URL = "https://example.test"

    def fetch(self):
        alerts = [
            _alert(f"s:{i}", severity="Severe" if i % 2 else None, event="Flood" if i < 6 else "Heat")
            for i in range(9)
        ]
        return FetchResult(source_id="s", ok=True, alerts=alerts, retrieved_at=NOW, latency_ms=1)


@pytest.fixture(params=["/alerts", "/api/alerts"])
def get(request):
    mod = api if request.param == "/alerts" else dashboard
    mod.app.dependency_overrides[mod.get_adapters] = lambda: [_Adapter()]
    if mod is dashboard:
        collector = DashboardCollector()
        mod.app.dependency_overrides[mod.get_collector] = lambda: collector
    api.clear_cache()
    yield lambda **params: TestClient(mod.app).get(request.param, params=params)
    mod.app.dependency_overrides.clear()
    api.clear_cache()


def test_both_http_routes_filter_and_page(get):
    whole = get().json()
    assert (len(whole["alerts"]), whole["next_cursor"]) == (9, None)

    first = get(severity="Severe", event="flood", limit=2).json()
    assert [a["id"] for a in first["alerts"]] == ["s:1", "s:3"]
    assert first.get("total_matched", first.get("count")) == 3
    last = get(severity="Severe", event="flood", limit=2, cursor=first["next_cursor"]).json()
    assert [a["id"] for a in last["alerts"]] == ["s:5"]
    assert last["next_cursor"] is None
    # A page is cut from a copy: the next caller still gets everything.
    assert len(get().json()["alerts"]) == 9


@pytest.mark.parametrize(
    "bad", [{"severity": "severe"}, {"severity": "Sever"}, {"limit": 0}, {"limit": -1}, {"limit": "x"}]
)
def test_a_wrong_value_is_an_error_and_not_an_empty_answer(get, bad):
    assert get(**bad).status_code == 422
