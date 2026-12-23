"""Cross-source duplicate detection.

Measured 18 Aug 2026: SWIC's `us-noaa` slice and a direct NWS fetch overlap
completely (133/133 of SWIC's distinct (event, area_description) pairs also
appear in NWS's 148). NWS is the richer record — 32 source fields against 9.
This module surfaces that overlap so a consumer can choose the richer copy.

It never merges and never drops. `/alerts` keeps returning every record with
provenance intact, per principle 1 (relay, never issue) and D2 (identity is
load-bearing for any future notifier). Merging would mean picking whose
wording a user sees — editorialising hazard content. See DECISIONS.md D13.

A candidate group is only reported when every member comes from a
*different* `provenance.source_id` — a source's own ids are authoritative
about its own event distinctness, so two records from the same source
sharing a key mean the key is too coarse, not that the records are
duplicates. Such a key is split by exact `sent`, and the same rule is applied
to each time. See `summarise_duplicates` and DECISIONS.md D13's addenda.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone

from pydantic import BaseModel

from alertmux.schema import NormalisedAlert

# The set of optional fields counted when ranking how "rich" a record is.
# Deliberately the same fields NormalisedAlert can legitimately omit — i.e.
# everything that is not `id`, `event`, or `provenance`, which are mandatory
# on every alert regardless of source.
_OPTIONAL_FIELDS = (
    "headline",
    "description",
    "instruction",
    "area_description",
    "severity",
    "urgency",
    "certainty",
    "source_severity",
    "source_urgency",
    "source_certainty",
    "sent",
    "onset",
    "expires",
    "geometry",
)


class DuplicateGroup(BaseModel):
    """A set of alert ids believed to describe the same hazard record.

    Purely a report: grouping never changes `AlertsResponse.alerts`.
    """

    key: str
    alert_ids: list[str]
    preferred_id: str
    reason: str


def _normalise(value: str) -> str:
    """Case-fold and collapse whitespace. Nothing more aggressive.

    Case and incidental whitespace differences (a trailing space, a double
    space from source formatting) are safe to treat as identical: they carry
    no hazard-relevant information. Anything beyond that — trimming
    punctuation, reordering words, fuzzy/edit-distance matching — could
    equate two records an authority actually meant to distinguish, which
    principle 2 (false negatives over false positives here) forbids.
    """
    return " ".join(value.casefold().split())


def event_key(alert: NormalisedAlert) -> str | None:
    """The authority-agnostic identity used to group duplicates.

    `event` + `area_description` is what empirically matches across SWIC
    and NWS for the same hazard. Returns None when the record cannot be
    keyed (no `area_description`) so it is excluded from grouping rather
    than being matched to other unkeyable records, which would group
    unrelated alerts on the absence of information rather than on shared
    content.
    """
    if not alert.event or not alert.area_description:
        return None
    event = _normalise(alert.event)
    area = _normalise(alert.area_description)
    if not event or not area:
        return None
    return f"{event}|{area}"


def _richness(alert: NormalisedAlert) -> int:
    """Count of optional schema fields this record has populated.

    The inverse of `unavailable_fields`: how many of the fields a source
    could have supplied actually came back non-None. Used only to pick the
    preferred record within a group that already exact-matched on identity
    — never to decide whether two records match in the first place.
    """
    return sum(
        1 for field in _OPTIONAL_FIELDS if getattr(alert, field) is not None
    )


def _bucket_by_key(
    alerts: list[NormalisedAlert],
) -> dict[str, list[NormalisedAlert]]:
    buckets: dict[str, list[NormalisedAlert]] = defaultdict(list)
    for alert in alerts:
        key = event_key(alert)
        if key is None:
            continue
        buckets[key].append(alert)
    return buckets


def _one_per_source(members: list[NormalisedAlert]) -> bool:
    return len({m.provenance.source_id for m in members}) == len(members)


def _pairs_by_sent(
    key: str, members: list[NormalisedAlert]
) -> dict[str, list[NormalisedAlert]]:
    """Split a key that some source uses more than once by exact `sent`, and
    keep each time that has 2+ records, all from different sources.

    A record with no `sent` is never paired here, and nor is any other
    record from its source: the missing time could equal any of these, so
    that source cannot be shown to have only one record for that time.
    """
    undated = {m.provenance.source_id for m in members if m.sent is None}
    by_sent: dict[datetime, list[NormalisedAlert]] = defaultdict(list)
    for member in members:
        if member.sent is not None:
            by_sent[member.sent].append(member)

    pairs = {}
    for sent, same_time in by_sent.items():
        sources = {m.provenance.source_id for m in same_time}
        if len(same_time) > 1 and _one_per_source(same_time) and not sources & undated:
            stamp = sent.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
            pairs[f"{key}|{stamp}"] = same_time
    return dict(sorted(pairs.items()))


def summarise_duplicates(
    alerts: list[NormalisedAlert],
) -> tuple[list[DuplicateGroup], int]:
    """Group candidates that share an `event_key`, then apply the
    single-record-per-source rule.

    The rule: a group holds at most one record per source, all with the
    same event and area; and if any source has more than one record for
    that event and area, the group's records also share the same exact
    `sent`, and none of its sources has another record there with that
    `sent` or with none.

    A source's own ids are authoritative about its own event distinctness
    (DECISIONS.md D13 addendum). If GDACS assigns two records different
    event ids, GDACS is stating they are different events, and this
    module must never overrule that by collapsing them onto a coarser
    key. Cross-source duplicate detection is only meaningful *across*
    sources — never within one.

    A key candidate group is therefore only reported as a
    `DuplicateGroup` when every member comes from a **different**
    `provenance.source_id`. If any source contributes two or more
    records to a candidate group, the key was too coarse for that
    source (the textbook case: GDACS's `area_description` is
    country-level, so 98 distinct Angola wildfires, each with its own
    `gdacs:eventid`, all keyed to `wildfire|angola`) and only records
    that also agree on `sent` are paired (see `_pairs_by_sent`). Such a
    group's `key` ends in that time, so keys stay unique.

    Leaving a record unpaired is not the same as silently dropping it
    (principle 4): the second element of the returned tuple counts the
    candidate groups that still have an unpaired record, so an operator
    can see that N potential duplicates were found but could not be
    confidently paired across sources.

    Never merges or drops anything from the caller's alert list — the
    accepted groups are purely a report. Grouping requires exact
    agreement on the normalised key; no fuzzy or similarity-based
    matching is used anywhere in this function.
    """
    buckets = _bucket_by_key(alerts)

    groups: list[DuplicateGroup] = []
    ambiguous = 0
    for key in sorted(buckets):
        members = buckets[key]
        if len(members) < 2:
            continue

        accepted = {key: members}
        if not _one_per_source(members):
            # At least one source contributed >1 record under this key,
            # so the source's own ids disagree with our key about
            # distinctness. That source's ids win: the key alone is too
            # coarse to trust, and only an exact `sent` can pair records.
            accepted = _pairs_by_sent(key, members)
            if sum(map(len, accepted.values())) < len(members):
                ambiguous += 1

        for group_key, group in accepted.items():
            # Rank by richness, tie-broken deterministically by id so output
            # is stable across runs regardless of adapter fetch order.
            ranked = sorted(group, key=lambda a: (-_richness(a), a.id))
            preferred = ranked[0]
            preferred_count = _richness(preferred)

            groups.append(
                DuplicateGroup(
                    key=group_key,
                    alert_ids=sorted(a.id for a in group),
                    preferred_id=preferred.id,
                    reason=(
                        f"{preferred_count} of {len(_OPTIONAL_FIELDS)} "
                        "optional fields populated"
                    ),
                )
            )

    return groups, ambiguous


def group_duplicates(alerts: list[NormalisedAlert]) -> list[DuplicateGroup]:
    """Report groups of 2+ alerts that share an `event_key` AND come from
    mutually distinct sources. See `summarise_duplicates` for the full
    rule and its reasoning.
    """
    groups, _ = summarise_duplicates(alerts)
    return groups
