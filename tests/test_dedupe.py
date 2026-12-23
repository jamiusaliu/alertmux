from datetime import datetime, timedelta, timezone
from itertools import permutations

from alertmux.dedupe import event_key, group_duplicates, summarise_duplicates
from alertmux.schema import NormalisedAlert, Provenance

NOW = datetime(2026, 8, 18, 12, 0, tzinfo=timezone.utc)


def _alert(
    alert_id: str,
    source_id: str,
    event: str = "Heat Advisory",
    area_description: str | None = "Cook County, IL",
    **extra,
) -> NormalisedAlert:
    return NormalisedAlert(
        id=alert_id,
        event=event,
        area_description=area_description,
        provenance=Provenance(
            authority="us-noaa",
            source_id=source_id,
            source_url="https://example.test",
            retrieved_at=NOW,
        ),
        **extra,
    )


def test_two_records_same_event_and_area_form_one_group():
    a = _alert("swic:1", "wmo-swic")
    b = _alert("nws:1", "nws")
    groups = group_duplicates([a, b])
    assert len(groups) == 1
    assert set(groups[0].alert_ids) == {"swic:1", "nws:1"}


def test_richer_record_is_preferred_and_reason_names_count():
    poor = _alert("swic:1", "wmo-swic")
    rich = _alert(
        "nws:1",
        "nws",
        headline="Heat Advisory issued",
        description="Dangerous heat expected.",
        severity="Moderate",
        urgency="Expected",
        certainty="Likely",
        source_severity="Moderate",
        source_urgency="Expected",
        source_certainty="Likely",
        sent=NOW,
        onset=NOW,
        expires=NOW,
    )
    groups = group_duplicates([poor, rich])
    assert len(groups) == 1
    group = groups[0]
    assert group.preferred_id == "nws:1"
    # 14, not 13: schema.py gained `instruction` (issue #4), which
    # _OPTIONAL_FIELDS counts alongside every other optional field.
    assert "12 of 14" in group.reason


def test_same_event_different_area_not_grouped():
    a = _alert("a:1", "src-a", area_description="Cook County, IL")
    b = _alert("b:1", "src-b", area_description="Lake County, IL")
    assert group_duplicates([a, b]) == []


def test_same_area_different_event_not_grouped():
    a = _alert("a:1", "src-a", event="Heat Advisory")
    b = _alert("b:1", "src-b", event="Flood Warning")
    assert group_duplicates([a, b]) == []


def test_case_and_whitespace_differences_still_group():
    a = _alert("a:1", "src-a", event="Heat Advisory")
    b = _alert("b:1", "src-b", event="heat advisory ")
    groups = group_duplicates([a, b])
    assert len(groups) == 1
    assert set(groups[0].alert_ids) == {"a:1", "b:1"}


def test_missing_area_description_excluded_from_grouping():
    a = _alert("a:1", "src-a", area_description=None)
    assert event_key(a) is None
    b = _alert("b:1", "src-b", area_description=None)
    assert group_duplicates([a, b]) == []


def test_tie_break_is_deterministic_across_runs():
    a = _alert("z:1", "src-a")
    b = _alert("a:1", "src-b")
    first = group_duplicates([a, b])[0].preferred_id
    second = group_duplicates([a, b])[0].preferred_id
    assert first == second == "a:1"


def test_single_record_is_not_a_group():
    a = _alert("a:1", "src-a")
    assert group_duplicates([a]) == []


def test_two_records_same_key_same_source_not_grouped():
    """The 98-Angola-wildfire case: GDACS sets area_description to just
    the country name, so 98 distinct fires (each with its own
    gdacs:eventid) all key to `wildfire|angola`. GDACS's own distinct
    ids are authoritative -- this must never be reported as a group."""
    a = _alert(
        "gdacs:WF:1030038:17",
        "gdacs",
        event="Wildfire",
        area_description="Angola",
    )
    b = _alert(
        "gdacs:WF:1030084:21",
        "gdacs",
        event="Wildfire",
        area_description="Angola",
    )
    assert group_duplicates([a, b]) == []


def test_three_records_two_from_one_source_group_rejected_and_counted():
    a = _alert("gdacs:1", "gdacs", event="Wildfire", area_description="Angola")
    b = _alert("gdacs:2", "gdacs", event="Wildfire", area_description="Angola")
    c = _alert("nws:1", "nws", event="Wildfire", area_description="Angola")
    groups, ambiguous = summarise_duplicates([a, b, c])
    assert groups == []
    assert ambiguous == 1


def test_two_records_same_key_different_sources_still_grouped():
    a = _alert("a:1", "src-a")
    b = _alert("b:1", "src-b")
    groups, ambiguous = summarise_duplicates([a, b])
    assert len(groups) == 1
    assert set(groups[0].alert_ids) == {"a:1", "b:1"}
    assert ambiguous == 0


def test_four_source_group_one_record_each_still_valid():
    members = [
        _alert("a:1", "src-a"),
        _alert("b:1", "src-b"),
        _alert("c:1", "src-c"),
        _alert("d:1", "src-d"),
    ]
    groups, ambiguous = summarise_duplicates(members)
    assert len(groups) == 1
    assert set(groups[0].alert_ids) == {"a:1", "b:1", "c:1", "d:1"}
    assert ambiguous == 0


def test_no_duplicates_yields_empty_list():
    a = _alert("a:1", "src-a", area_description="Cook County, IL")
    b = _alert("b:1", "src-b", area_description="Lake County, IL")
    assert group_duplicates([a, b]) == []


# ---------------------------------------------------------------------------
# A key one source uses more than once is split by exact `sent`
# (DECISIONS.md D13, 23 Dec 2026 addendum)
# ---------------------------------------------------------------------------

LATER = NOW + timedelta(minutes=20)


def _ids(groups):
    return [g.alert_ids for g in groups]


def test_two_warnings_for_one_area_pair_by_their_sent_times():
    """Live 23 Dec 2026: two Flash Flood Warnings for the same counties,
    20 minutes apart, each listed by both WMO and NOAA."""
    alerts = [
        _alert("nws:1", "nws", sent=NOW),
        _alert("nws:2", "nws", sent=LATER),
        _alert("swic:1", "wmo-swic", sent=NOW),
        _alert("swic:2", "wmo-swic", sent=LATER),
    ]
    for order in permutations(alerts):
        groups, ambiguous = summarise_duplicates(list(order))
        assert _ids(groups) == [["nws:1", "swic:1"], ["nws:2", "swic:2"]]
        assert ambiguous == 0


def test_keys_of_split_groups_carry_the_time_and_other_keys_do_not_change():
    a, b = _alert("a:1", "src-a", sent=NOW), _alert("b:1", "src-b", sent=NOW)
    assert [g.key for g in group_duplicates([a, b])] == [
        "heat advisory|cook county, il"
    ]
    # The same instant written with another offset gives the same key.
    east = timezone(timedelta(hours=5, minutes=30))
    a2 = _alert("a:2", "src-a", sent=LATER.astimezone(east))
    b2 = _alert("b:2", "src-b", sent=LATER)
    for order in permutations([a, b, a2, b2]):
        assert [g.key for g in group_duplicates(list(order))] == [
            "heat advisory|cook county, il|2026-08-18T12:00:00Z",
            "heat advisory|cook county, il|2026-08-18T12:20:00Z",
        ]


def test_one_second_apart_is_not_the_same_time():
    a1 = _alert("a:1", "src-a", sent=NOW)
    a2 = _alert("a:2", "src-a", sent=LATER)
    b1 = _alert("b:1", "src-b", sent=NOW + timedelta(seconds=1))
    assert summarise_duplicates([a1, a2, b1]) == ([], 1)


def test_a_record_left_without_a_partner_keeps_the_key_counted():
    a1 = _alert("a:1", "src-a", sent=NOW)
    a2 = _alert("a:2", "src-a", sent=LATER)
    b1 = _alert("b:1", "src-b", sent=NOW)
    groups, ambiguous = summarise_duplicates([a1, a2, b1])
    assert _ids(groups) == [["a:1", "b:1"]]
    assert ambiguous == 1


def test_one_source_with_two_records_at_one_time_stays_unpaired():
    """NOAA does issue two different warnings with the same event, area and
    minute, so an equal time cannot say which copy belongs to which."""
    a1, a2 = _alert("a:1", "src-a", sent=NOW), _alert("a:2", "src-a", sent=NOW)
    b1, b2 = _alert("b:1", "src-b", sent=NOW), _alert("b:2", "src-b", sent=NOW)
    assert summarise_duplicates([a1, a2, b1]) == ([], 1)
    assert summarise_duplicates([a1, a2, b1, b2]) == ([], 1)


def test_an_unclear_time_does_not_stop_another_time_from_pairing():
    a1, a2 = _alert("a:1", "src-a", sent=NOW), _alert("a:2", "src-a", sent=NOW)
    b1 = _alert("b:1", "src-b", sent=NOW)
    a3, b3 = _alert("a:3", "src-a", sent=LATER), _alert("b:3", "src-b", sent=LATER)
    groups, ambiguous = summarise_duplicates([a1, a2, b1, a3, b3])
    assert _ids(groups) == [["a:3", "b:3"]]
    assert ambiguous == 1


def test_records_with_no_sent_are_never_paired_by_time():
    a1, a2 = _alert("a:1", "src-a"), _alert("a:2", "src-a", sent=NOW)
    b1 = _alert("b:1", "src-b")
    assert summarise_duplicates([a1, a2, b1]) == ([], 1)


def test_a_source_with_an_undated_record_is_not_paired_by_time():
    """The undated record could have been sent at NOW too, so src-a cannot be
    shown to have only one record for that time."""
    a1, a2 = _alert("a:1", "src-a", sent=NOW), _alert("a:2", "src-a")
    b1 = _alert("b:1", "src-b", sent=NOW)
    assert summarise_duplicates([a1, a2, b1]) == ([], 1)


def test_another_sources_undated_record_does_not_stop_a_pair():
    a1 = _alert("a:1", "src-a", sent=NOW)
    a2 = _alert("a:2", "src-a", sent=LATER)
    b1 = _alert("b:1", "src-b", sent=NOW)
    c1 = _alert("c:1", "src-c")
    groups, ambiguous = summarise_duplicates([a1, a2, b1, c1])
    assert _ids(groups) == [["a:1", "b:1"]]
    assert ambiguous == 1


def test_many_wildfires_in_one_country_stay_unpaired():
    """The Angola case with times: distinct fires, one of them sharing a
    second with another, and no second source."""
    fires = [
        _alert(f"gdacs:{i}", "gdacs", event="Wildfire", area_description="Angola",
               sent=NOW + timedelta(hours=i // 2))
        for i in range(98)
    ]
    assert summarise_duplicates(fires) == ([], 1)


def test_a_clean_group_is_still_paired_when_its_times_differ():
    """The time only decides when a source repeats the key."""
    a, b = _alert("a:1", "src-a", sent=NOW), _alert("b:1", "src-b", sent=LATER)
    c = _alert("c:1", "src-c")
    groups, ambiguous = summarise_duplicates([a, b, c])
    assert _ids(groups) == [["a:1", "b:1", "c:1"]]
    assert ambiguous == 0
