"""Per-check fact builders.

One function per check. Each takes what the runner already has — the
provider payload and whatever the existing normaliser extracted — and returns
the fact envelope defined in ``app.domain.facts``.

These are PURE: no network, no session, no settings. That is what makes a
re-parse over stored payloads possible, and what lets every one of them be
tested against a captured response with no credits spent.

Nothing here decides a check's status. The runner already did that, from the
normalised values, before calling any of this. A fact builder that could
change an outcome would be a second scoring engine with no catalog version
behind it.
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timezone
from difflib import SequenceMatcher
from typing import Any

from app.domain import facts as F
# Pure helper. FileSure sends slashed dates as MM/DD/YYYY, and this is
# the one place that knows it.
from app.providers.base import parse_date

# Suffixes that carry no identity. "RELIANCE INDUSTRIES LIMITED" and
# "Reliance Industries Ltd" are the same company; a comparison that says
# otherwise produces a false mismatch flag on every second vendor.
_NOISE = re.compile(
    r"\b(PRIVATE|PVT|PUBLIC|LIMITED|LTD|LLP|COMPANY|CO|CORPORATION|CORP|"
    r"INCORPORATED|INC|AND|THE)\b"
)

#: Below this, two names are treated as different entities.
NAME_MATCH_FLOOR = 0.86

#: Between ``NAME_MATCH_FLOOR`` and this, a search term is close enough to
#: the vendor's name to be a typo rather than a variant. Exact-match
#: registries return nothing for a misspelling, and nothing is the most
#: dangerous possible answer here.
NAME_TYPO_CEILING = 0.995

#: A web presence not captured in this long is evidence about the archive,
#: not about the vendor's site being live.
STALE_CAPTURE_YEARS = 3


def _key(name: Any) -> str:
    """A name reduced to what identifies it."""
    text = _NOISE.sub(" ", str(name or "").upper())
    return re.sub(r"[^A-Z0-9]+", "", text)


def name_similarity(a: Any, b: Any) -> float:
    """0..1. Both blank returns 0 — 'nothing to compare' is not a match."""
    ka, kb = _key(a), _key(b)
    if not ka or not kb:
        return 0.0
    return SequenceMatcher(None, ka, kb).ratio()


def host_covers(cert_name: Any, domain: Any) -> bool:
    """Does a certificate name cover this domain?

    Deliberately NOT ``name_similarity``. That function strips corporate
    noise words, and several of them — CORP, CO, INC — are perfectly normal
    subdomain labels. Run over hostnames it reduces ``corp.ril.com`` to
    ``ril.com`` and reports a certificate for a different host as a match,
    which is exactly the case this flag exists to catch.
    """
    cert = str(cert_name or "").strip().lower().rstrip(".")
    host = str(domain or "").strip().lower().rstrip(".")
    if not cert or not host:
        return False
    if cert.startswith("*."):
        # A wildcard covers one label, not a whole subtree: *.ril.com
        # matches www.ril.com and ril.com, never a.b.ril.com.
        base = cert[2:]
        return host == base or (host.endswith("." + base)
                                and "." not in host[: -len(base) - 1])
    return cert == host


def entity_mismatch(returned: Any, expected: Any, *, source: str) -> list[dict]:
    """The flag that catches a provider answering about a different company.

    A GSTIN typed one digit wrong resolves cleanly and returns a real,
    active, perfectly healthy registration — belonging to somebody else. The
    call succeeded, the status is PASS, and the report is about the wrong
    entity. Nothing else in the pipeline looks for this.
    """
    if not returned or not expected:
        return []
    score = name_similarity(returned, expected)
    if score >= NAME_MATCH_FLOOR:
        return []
    return [F.flag(
        "bad",
        "Does not match the vendor on file",
        f"{source} returned “{returned}”, but this vendor is recorded as "
        f"“{expected}”. The identifier may belong to a different entity — "
        f"confirm it before any of this counts.",
    )]


def _yn(value: Any) -> str | None:
    """MCA's ``"Y"`` / ``"N"`` → ``Yes`` / ``No``.

    Separate from ``F.yes_no``, which takes a real boolean. MCA sends these
    as single-character STRINGS, and every non-empty string is truthy — so
    passing them through ``yes_no`` would render "N" as "Yes", which is the
    worst possible failure for a field like this. Anything unrecognised is
    passed through untouched rather than guessed at.
    """
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return F.yes_no(value)
    text = str(value).strip()
    return {"y": "Yes", "n": "No", "yes": "Yes", "no": "No",
            "true": "Yes", "false": "No"}.get(text.lower(), text)


#: A payload smaller than this said little, so extracting little from it is
#: not suspicious. Roughly the size of a terse "nothing found" response.
THIN_PAYLOAD_FLOOR_BYTES = 1_500

#: Below this share of populated fields, against a substantial payload, the
#: parser is probably reading keys that are no longer there.
THIN_FIELD_RATIO = 0.34

#: Fewer fields than this and the ratio is noise — two of five nulls is not
#: evidence of anything.
THIN_MIN_FIELDS = 5

#: A column empty on EVERY row is the sharpest signal there is that a field
#: name has moved, and it does not survive an average. Four rows of DINs
#: beside three dead columns and two live ones scores 0.40 — comfortably
#: above the ratio floor, and wrong. So whole-blank columns are counted on
#: their own, and it takes a strict majority of the table's columns: two of
#: four is an ordinary pair of optional fields (a charge with no
#: satisfaction date has two), three of five is a parser that has lost its
#: place.
THIN_BLANK_COLUMN_MIN = 2

#: …and never on a single row, where "blank in every row" means "blank
#: once", which is just a quiet record.
THIN_BLANK_COLUMN_MIN_ROWS = 2


def mark_superseded(facts: dict | None, fetched_at: Any) -> dict | None:
    """Flag facts whose payload survived a re-run that returned nothing.

    Keeping the old evidence is right; presenting it as though it were
    today's answer is not. The row's status already says this run failed —
    this puts the same fact next to the data a person is actually reading,
    because nobody cross-references a status line against a table.

    The flag goes FIRST, above every number it qualifies, and is `warn`
    rather than `bad`: stale evidence is a caveat on the reading, not an
    adverse finding about the vendor.
    """
    if not facts:
        return facts
    when = getattr(fetched_at, "strftime", None)
    stamp = fetched_at.strftime("%d %b %Y") if when else str(fetched_at)[:10]

    flag = F.flag(
        "warn", "This is the previous response, not today's",
        f"The latest run of this check reached no answer, so what is shown "
        f"below is the response stored on {stamp}. It was kept rather than "
        f"erased — an audit finding must not lose the evidence it rests on "
        f"because a later call failed. But it is NOT current: re-run the "
        f"check before relying on it.",
    )
    flags = [f for f in (facts.get("flags") or [])
             if f.get("label") != flag["label"]]      # never stack duplicates
    return {**facts, "flags": [flag, *flags]}


def thin_result(payload: Any, facts: dict | None) -> dict | None:
    """Did the provider say a lot while the parser heard almost nothing?

    `ParseGuard` protects about fifteen fields across eight endpoints, each
    one declared by hand. The facts layer reads several times that many. So
    a provider renaming a field nobody thought to guard produces a check
    that still passes, a guard that never fires, and a row quietly reading
    "not returned" — the same silent failure the guards exist to stop, one
    level further out.

    This is the general form of that question, and it needs no list of
    field names to maintain. Two rules, because one was not enough:

    * **Yield** — a 40 KB response that fills two fields out of fourteen,
      or two table cells in six, is not a quiet company. Averaged, and so
      gated on payload size.
    * **Whole-blank columns** — half the table's columns silent on every
      single row. `dresolve` passed the yield rule comfortably (two live
      columns out of five averages 0.40, above the 0.34 floor) while the
      director's company names, the reason anyone opens that check, were
      missing entirely. An average lets one healthy column carry three
      dead ones, so this rule is counted separately and is not averaged.

    Deliberately conservative. It raises a flag for a person, never a
    status, and it stays silent on short field lists, on single rows, and
    — for the yield rule — on small payloads, because a flag that cries
    wolf gets switched off inside a week and is then protecting nothing.
    """
    if not facts or facts.get("shape") in (None, "none", "reference"):
        return None

    try:
        size = len(json.dumps(payload, default=str))
    except (TypeError, ValueError):
        return None

    def _empty(value: Any) -> bool:
        return value in (None, "", "—")

    # --- whole-blank columns -------------------------------------------
    #
    # Tested BEFORE the size floor, and deliberately. The floor exists
    # because extracting little from a terse response is not suspicious —
    # that is an argument about YIELD, and it does not apply here. Rows
    # present with half the columns dead says the payload held records
    # whatever its size, and the real `dresolve` reproduction is 934 bytes:
    # four candidates, three columns of dashes, and the floor would have
    # swallowed it for the second time.
    table = facts.get("table") or {}
    rows, columns = table.get("rows") or [], table.get("columns") or []
    blank_cols = [c for c in columns
                  if all(_empty(r.get(c["key"])) for r in rows)] if rows else []
    blank = [c["label"] for c in blank_cols]

    # --- the sharp version: a blank column the payload could have filled ---
    #
    # Two field-rename defects got past the majority rule below, because two
    # dead columns out of five is not a majority. Counting was the wrong
    # question. The right one is narrower and almost never wrong:
    #
    #   this column is empty on every row — does the payload contain a field
    #   with almost this name, carrying data we did not read?
    #
    # `causelist` rendered a Parties column of dashes while every record
    # carried `party`. That is unambiguous. Contrast a charge with no
    # satisfaction date: the payload HAS `satisfactionDate`, and it is null,
    # which is the source telling us the charge was never satisfied. One is
    # a parser reading the wrong name; the other is a fact. Only the first
    # fires here.
    if rows and columns:
        missed = _renamed_fields(payload, blank_cols)
        if missed:
            return F.flag(
                "warn", "A field was read under the wrong name",
                _join([f"“{label}” is empty on all {len(rows)} rows while the "
                       f"source sends “{key}”" for label, key in missed])
                + ". The data is in the stored response and the parser is "
                  "looking for it under a name the source does not use. "
                  "Treat those columns as unread, not as absent.",
            )

    if (len(columns) >= 3
            and len(rows) >= THIN_BLANK_COLUMN_MIN_ROWS
            and len(blank) >= THIN_BLANK_COLUMN_MIN
            and len(blank) * 2 > len(columns)):
        return F.flag(
            "warn", "Whole columns came back empty",
            f"{_join(blank)} are empty in all {len(rows)} rows. A column "
            f"blank on every single row is the shape of a field name that "
            f"has moved, not a fact the source does not hold — the rows "
            f"below are real, but treat those columns as unread, not as "
            f"absent, until someone has compared them against the stored "
            f"response.",
        )

    if size < THIN_PAYLOAD_FLOOR_BYTES:
        return None

    # --- fields ------------------------------------------------------
    fields = facts.get("fields") or []
    if len(fields) >= THIN_MIN_FIELDS:
        filled = sum(1 for f in fields if not _empty(f.get("value")))
        if filled / len(fields) < THIN_FIELD_RATIO:
            return F.flag(
                "warn", "Most fields came back empty",
                f"The source returned {size:,} bytes but only {filled} of "
                f"{len(fields)} fields could be read from it. That is the "
                f"shape of a renamed or moved field rather than a quiet "
                f"record — treat the blanks below as unverified, not as "
                f"absent, until someone has compared this against the stored "
                f"response.",
            )

    # --- table cells --------------------------------------------------
    #
    # Rows used to be taken as proof the parser knew its way around the
    # payload. They are not — see the blank-column rule above, which is the
    # sharper form of this same question. This one catches the diffuse
    # version: no single column entirely dead, but the table mostly holes.
    if len(columns) >= 3 and rows:
        cells = len(rows) * len(columns)
        filled = sum(1 for r in rows for c in columns if not _empty(r.get(c["key"])))

        if filled / cells < THIN_FIELD_RATIO:
            return F.flag(
                "warn", "Most table cells came back empty",
                f"The source returned {size:,} bytes and {len(rows)} rows, but "
                f"only {filled} of {cells} cells could be read"
                + (f" — {_join(blank)} " +
                   ("is" if len(blank) == 1 else "are") + " empty in every row"
                   if blank else "")
                + ". That is the shape of a renamed or moved field rather "
                  "than a quiet record.",
            )

    return None


def _join(labels: list[str]) -> str:
    """``a``, ``a and b``, ``a, b and c`` — this text is read by auditors."""
    if len(labels) <= 1:
        return "".join(labels)
    return f"{', '.join(labels[:-1])} and {labels[-1]}"


#: How much of two field names must agree before they are "the same field
#: under another name". Four characters: enough that `party`/`parties` and
#: `item`/`itemNumber` match, short enough to stay readable, long enough
#: that `date`/`dateModified` is the only kind of collision it invites —
#: and a collision here costs a flag a person reads, not a status.
_RENAME_PREFIX = 4

#: The walk over an unknown payload is bounded. A response is nested JSON of
#: unknown depth, and a guard that can spend real time on a 500 KB document
#: is a guard someone will switch off.
_RENAME_MAX_RECORDS = 60
_RENAME_MAX_DEPTH = 6


def _normalise_key(key: str) -> str:
    return "".join(ch for ch in str(key).lower() if ch.isalnum())


def _records(value: Any, depth: int = 0) -> list[dict]:
    """Every dict inside the payload that looks like a record."""
    if depth > _RENAME_MAX_DEPTH:
        return []
    found: list[dict] = []
    if isinstance(value, dict):
        found.append(value)
        for inner in value.values():
            found.extend(_records(inner, depth + 1))
    elif isinstance(value, list):
        for inner in value[:_RENAME_MAX_RECORDS]:
            found.extend(_records(inner, depth + 1))
    return found[:_RENAME_MAX_RECORDS]


def _renamed_fields(payload: Any, blank_columns: list[dict]) -> list[tuple[str, str]]:
    """Blank columns the payload could have filled, and the field it sends.

    Returns ``(column label, the key the source actually uses)``. Empty when
    nothing matches — which is the common case and must stay cheap.

    The value test is what keeps this honest. A key that exists and is null
    everywhere is the source saying "there is none of this", and that is a
    fact about the vendor, not a defect in us.
    """
    if not blank_columns:
        return []

    records = _records(payload)
    if not records:
        return []

    #: field name -> does any record carry a real value for it
    populated: dict[str, str] = {}
    for record in records:
        for key, value in record.items():
            if value in (None, "", [], {}):
                continue
            populated.setdefault(_normalise_key(key), str(key))

    out: list[tuple[str, str]] = []
    for column in blank_columns:
        want = _normalise_key(column.get("key", ""))
        if len(want) < _RENAME_PREFIX:
            continue
        for norm, original in populated.items():
            if norm == want:
                continue  # same name, so the parser is not the problem
            if (norm.startswith(want[:_RENAME_PREFIX])
                    or want.startswith(norm[:_RENAME_PREFIX])):
                out.append((column.get("label") or original, original))
                break
    return out


def _today() -> date:
    return datetime.now(timezone.utc).date()


def _iso(value: Any) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


# =====================================================================
# MCA · FileSure
# =====================================================================

def _address(*parts: Any) -> str | None:
    """Join address parts without doubling the separators MCA already sends.

    Registered address line 2 on the live Zepto record is "Saki Vihar
    Road, Andheri East," — trailing comma included. Joined naively that
    renders "Andheri East,, Mumbai", which looks like our defect rather
    than their data entry.
    """
    cleaned = []
    for part in parts:
        text = str(part or "").strip().strip(",").strip()
        if text and text.lower() not in {"na", "n/a", "-"}:
            cleaned.append(text)
    return ", ".join(cleaned) or None


def master(parsed: dict, *, subject: str | None = None) -> dict:
    """Company master — the spine of the whole dossier."""
    status = str(parsed.get("status") or "")
    flags = entity_mismatch(parsed.get("company"), subject, source="MCA")
    if parsed.get("name_history"):
        flags.append(F.flag(
            "warn", "Company has been renamed",
            f"{F.plural(len(parsed['name_history']), 'previous name')} on record. "
            f"Searches run against the current name will not find history "
            f"filed under the old one.",
        ))
    if parsed.get("cin_history"):
        flags.append(F.flag(
            "info", "CIN has changed",
            "The company was re-registered at some point; earlier filings sit "
            "under the previous CIN.",
        ))

    # NO FLAG FOR RECORD AGE.
    #
    # It used to raise a warn panel here. Flags on this screen are read as
    # "something is wrong with this vendor", and record age is nothing of
    # the sort — it is our source's refresh cycle, so an amber box about it
    # made the platform look unreliable while saying nothing about the
    # company. The date is still stated plainly in the field list below,
    # which is where a property of the SOURCE belongs.
    #
    # This applies to record age ONLY. Flags for the vendor's own
    # standing — a renamed company, a changed CIN, a disqualified
    # director — keep their tone, because those are findings.

    # CIRP IS A FINDING, NOT A FIELD. A company in the corporate
    # insolvency resolution process is a materially different
    # counterparty, and MCA tells us in `statusUnderCIRP` — a field this
    # adapter did not read at all until 2 Dec 2026.
    if parsed.get("cirp_status"):
        flags.append(F.flag(
            "bad", "Under insolvency proceedings",
            f"MCA reports this company's status under CIRP as "
            f"{parsed['cirp_status']}. The corporate insolvency resolution "
            f"process displaces the board with a resolution professional; "
            f"who can bind this company is a question for counsel before "
            f"any contract is signed.",
        ))

    fields = [
        F.field("Status", status, tone="good" if status.lower() == "active" else "warn"),
        F.field("Status last changed", F.human_date(parsed.get("status_changed_on")),
                format="date"),
        F.field("CIN", parsed.get("cin"), format="id"),
        F.field("Registered name", parsed.get("company")),
        F.field("Registration number", parsed.get("registration_number"), format="id"),
        F.field("Class", parsed.get("class_of_company")),
        F.field("Company type", parsed.get("company_type")),
        F.field("Category", parsed.get("company_category")),
        F.field("Sub-category", parsed.get("company_sub_category")),
        F.field("Origin", parsed.get("company_origin"),
                note="Whether MCA records the company as Indian or foreign."),
        F.field("Listed", _yn(parsed.get("listed")),
                note="Whether the company's shares are listed on a "
                     "recognised stock exchange."),
        F.field("Small company", _yn(parsed.get("small_company")),
                note="A Companies Act classification based on capital and "
                     "turnover. It carries lighter filing obligations, so "
                     "fewer filings is not itself a compliance gap."),
        F.field("Incorporated", F.human_date(parsed.get("incorporated_on")), format="date"),
        F.field("Paid-up capital", F.crore(parsed.get("paidup_capital")), format="money"),
        F.field("Subscribed capital", F.crore(parsed.get("subscribed_capital")),
                format="money"),
        F.field("Authorised capital", F.crore(parsed.get("authorised_capital")),
                format="money"),
        F.field("Last AGM", F.human_date(parsed.get("last_agm_on")), format="date"),
        F.field("Balance sheet date", F.human_date(parsed.get("balance_sheet_on")),
                format="date"),
        F.field("Directors on record", parsed.get("director_count"), format="count",
                note="MCA's own count. The Directors check lists everyone "
                     "named in the same payload, which can differ — company "
                     "secretaries and officers appear there and are not "
                     "board seats."),
        F.field("Principal activity", parsed.get("nic_division")),
        # The fine-grained NIC line. "Other non-specialised wholesale trade
        # n.e.c." is a usable description of what a company does;
        # "WHOLESALETRADE,EXCEPTOFMOTORVEHICLESANDMOTORCYCLES" is a division
        # heading with the spaces stripped out.
        F.field("NIC activity", " · ".join(str(p) for p in (
            parsed.get("nic_code"), parsed.get("nic_activity"),
        ) if p) or None),
        F.field("Registrar", parsed.get("roc")),
        F.field("Registered address", _address(
            parsed.get("registered_address"),
            parsed.get("registered_address_2"),
            parsed.get("registered_city"),
            # MCA repeats the city as the district on most urban records.
            # Printing "Mumbai, Mumbai" looks like a bug in our code.
            parsed.get("registered_district")
            if parsed.get("registered_district") != parsed.get("registered_city")
            else None,
            parsed.get("registered_state"),
            parsed.get("registered_pincode"),
        )),
    ]

    # Shown only when MCA actually reports them. A holding company CIN is
    # blank on most records, and partner counts are LLP fields that read
    # as a flat 0 on every company — three "not returned" rows on every
    # dossier is how a reader learns to stop reading the field list.
    if parsed.get("holding_company_cin"):
        fields.append(F.field("Holding company CIN",
                              parsed["holding_company_cin"], format="id"))
    if parsed.get("amalgamated_on"):
        fields.append(F.field("Amalgamated",
                              F.human_date(parsed["amalgamated_on"]), format="date"))
    if parsed.get("partner_count") or parsed.get("designated_partner_count"):
        fields.append(F.field("Partners", parsed.get("partner_count"), format="count"))
        fields.append(F.field("Designated partners",
                              parsed.get("designated_partner_count"), format="count"))
    if parsed.get("cirp_status"):
        fields.append(F.field("Status under CIRP", parsed["cirp_status"], tone="bad"))

    # Last, and always present: how old the answer is belongs with the
    # answer. None renders as unknown, never as fresh. No tone — see the
    # note above: the age of our source's copy is not an accusation
    # against the vendor.
    fields.append(F.field(
        "Source record refreshed",
        F.human_date(parsed.get("record_updated_at")),
        format="date",
        note="When the provider last refreshed its copy of this company "
             "from MCA — not when we called it. Everything above, the "
             "status included, describes the company as at that date.",
    ))

    # Previous names and CINs, as a table rather than only a flag.
    #
    # The flags above say a rename happened. They do not say WHAT the
    # company used to be called, which is the part a reviewer needs: an
    # adverse-media or litigation search run against the current name
    # finds nothing filed under the old one, and they cannot search for a
    # name the report never shows them.
    history = [
        {"what": "Name", "was": h.get("oldName"),
         "detected": F.human_date(h.get("detectedAt"))}
        for h in (parsed.get("name_history") or []) if isinstance(h, dict)
    ] + [
        {"what": "CIN", "was": h.get("oldCin"),
         "detected": F.human_date(h.get("detectedAt"))}
        for h in (parsed.get("cin_history") or []) if isinstance(h, dict)
    ]

    return F.build(
        F.DETAIL,
        fields=fields,
        rows=F.table(
            [
                F.column("what", "Changed"),
                F.column("was", "Previously"),
                F.column("detected", "First seen changed", format="date"),
            ],
            history,
            empty_note="No previous name or CIN on record.",
        ) if history else None,
        flags=flags,
    )


def resolve_candidates(candidates: list[dict], *, subject: str | None = None) -> dict:
    """Name → CIN. Which company the rest of the dossier is about.

    Everything downstream inherits whichever CIN is picked here, so this is
    the one place where being wrong is silently and completely wrong. The
    candidates are shown with their scores rather than collapsed to the
    winner.
    """
    strong = [c for c in candidates if (c.get("matchScore") or 0) >= 0.9]
    flags = []
    if len(strong) > 1:
        flags.append(F.flag(
            "warn", f"{len(strong)} companies match this name closely",
            "The ambiguity is surfaced rather than resolved automatically — "
            "auditing the wrong company is worse than auditing none.",
        ))
    elif candidates and subject:
        flags.extend(entity_mismatch(
            candidates[0].get("company"), subject, source="MCA name search",
        ))

    return F.build(
        F.TABLE,
        rows=F.table(
            [
                F.column("company", "Company"),
                F.column("cin", "CIN", format="id"),
                F.column("score", "Match", align="right"),
                F.column("state", "State"),
                F.column("status", "Status"),
            ],
            [
                {
                    "company": c.get("company"),
                    "cin": c.get("cin"),
                    "score": c.get("matchScore"),
                    "state": c.get("state"),
                    "status": c.get("status"),
                }
                for c in candidates
            ],
            empty_note="No MCA registration traced under this name — "
                       "consistent with a proprietorship or partnership firm, "
                       "which are not registered with MCA at all.",
        ),
        flags=flags,
    )


def _approx_age(birth_year: int | None) -> str | None:
    """"~41 (1985)" — approximate, and visibly so.

    The source masks the day and month, so the year is everything we have
    and the age is right to about a year. The tilde and the year in
    brackets are both load-bearing: they say "derived, approximate" and
    they show the raw fact the derivation came from, so a reader can check
    the arithmetic rather than trust it.
    """
    if not birth_year:
        return None
    age = datetime.now(timezone.utc).year - birth_year
    return f"~{age} ({birth_year})"


#: MCA's own flag for whether a role is a BOARD SEAT or an officer post.
#: "Y" on Director, Managing Director, Whole-time director, Nominee
#: Director. "N" on CEO, CFO and Company Secretary — people who appear in
#: the same list and are not on the board.
_BOARD_FLAG = "directorFlag"


def _role_breakdown(roles: list) -> tuple[list[str], list[str], bool | None]:
    """Split a person's roles into the ones they hold and the ones they held.

    WHY THIS EXISTS, 2 DEC 2026
    ---------------------------
    The table used to print every designation a person ever held in one
    alphabetical blob, and a single Ceased date taken from whichever role
    happened to end first. On the live Zepto board that produced rows that
    contradicted themselves: Aadit Palicha showed "Ceased 22 Dec 2025"
    while the same row reported him still serving — both true, of two
    different roles. He stopped being a plain Director and became Managing
    Director on the same day.

    One role ending is not a person leaving, and a reader cannot tell the
    two apart from a flattened list.
    """
    current: list[str] = []
    former: list[str] = []
    board: bool | None = None

    for role in roles or []:
        if not isinstance(role, dict):
            continue
        designation = str(role.get("designation") or "").strip()
        if not designation:
            continue

        flag = str(role.get(_BOARD_FLAG) or "").strip().upper()
        if flag == "Y":
            # Any CURRENT board role makes this a board seat. A ceased one
            # does not, which is why this is only set inside the branch
            # below for roles still held.
            if not str(role.get("cessationDate") or "").strip():
                board = True
            elif board is None:
                board = False
        elif flag == "N" and board is None:
            board = False

        ceased = _role_date(role.get("cessationDate"))
        if ceased:
            former.append(f"{designation} (to {ceased})")
        else:
            start = _role_date(_first_value(role, _FROM_KEYS))
            current.append(f"{designation} (from {start})" if start else designation)

    # Dedupe, keeping first appearance: MCA repeats a designation across
    # entries when only the date changed.
    def _unique(items: list[str]) -> list[str]:
        seen, out = set(), []
        for item in items:
            if item not in seen:
                seen.add(item)
                out.append(item)
        return out

    return _unique(current), _unique(former), board


def directors(rows: list[dict], *, reported_count: Any = None) -> dict:
    """The directors table.

    PAN is in the normalised rows and is deliberately NOT carried through.
    This blob is what a client-facing screen reads; the PAN stays in
    ``raw_response`` behind its own grants.

    ``reported_count`` is MCA's own ``number_of_directors`` from the same
    payload. It is passed in so the two numbers can be compared — they
    disagree routinely, and the reason is worth stating rather than
    leaving a client to spot and distrust.
    """
    # `is True` / `is None`, not truthiness. `disqualified` is a tri-state
    # and None means the response did not carry the field — counting those
    # as "not disqualified" is the one thing this whole layer exists to
    # stop. See filesure._disqualification.
    disqualified = [d for d in rows if d.get("disqualified") is True]
    unreported = [d for d in rows if d.get("disqualified") is None]

    flags = []
    if disqualified:
        flags.append(F.flag(
            "bad", F.plural(len(disqualified), "disqualified director"),
            ", ".join(d.get("name") or d.get("din") or "?" for d in disqualified)
            + ". A disqualification under s.164 bars the person from a board "
              "seat and is not cured by the company's own standing.",
        ))
    if unreported:
        flags.append(F.flag(
            "info", "Disqualification status not reported",
            ("This response carries no disqualification field for "
             + ("any of these directors" if len(unreported) == len(rows)
                else F.plural(len(unreported), "of these directors"))
             + ". The names, DINs and directorships below are what MCA "
               "returned; s.164 standing is a separate register and is "
               "NOT covered by this check. Blank in the Disqualified "
               "column means unreported, not clear."),
        ))

    # MCA's count and this list routinely disagree, because the payload
    # mixes board seats with officer posts — on the live Zepto record MCA
    # says 9 directors and names 11 people, the extra two being a company
    # secretary and a promoter. Unexplained, that gap reads as our parser
    # losing or inventing people.
    breakdowns = {
        str(d.get("din")): _role_breakdown(d.get("roles") or []) for d in rows
    }
    board_seats = sum(1 for b in breakdowns.values() if b[2] is True)
    try:
        mca_count = int(reported_count) if reported_count is not None else None
    except (TypeError, ValueError):
        mca_count = None
    if mca_count is not None and rows and mca_count != len(rows):
        flags.append(F.flag(
            "info", "MCA's director count differs from this list",
            f"MCA reports {F.plural(mca_count, 'director')} while naming "
            f"{len(rows)} people in the same response. The list includes "
            f"officers who are not board members — company secretaries, "
            f"CEOs and CFOs appear here with MCA's own board flag set to "
            f"no. The Board seat column says which is which; "
            f"{board_seats} currently hold one.",
        ))

    if disqualified:
        disq_stat = F.stat("Disqualified", len(disqualified), tone="bad")
    elif unreported:
        # Deliberately not a green zero. A tile reading "0" would be a
        # clearance assembled out of a field nobody read.
        disq_stat = F.stat("Disqualified", None, tone="neutral")
    else:
        disq_stat = F.stat("Disqualified", 0, tone="good")

    return F.build(
        F.TABLE,
        derived_from="master",
        stats=[
            # "On the board" was the row count, which is not the board —
            # it counted the company secretary too. The two numbers are
            # now separate and both stated.
            F.stat("People named", len(rows)),
            F.stat("Hold a board seat", board_seats),
            disq_stat,
            F.stat("Still serving", sum(1 for d in rows if d.get("still_serving"))),
        ],
        rows=F.table(
            [
                F.column("din", "DIN", format="id"),
                F.column("name", "Name"),
                F.column("age", "Age"),
                F.column("board", "Board seat"),
                F.column("current", "Current roles"),
                F.column("former", "Former roles"),
                F.column("appointed", "Appointed", format="date"),
                F.column("standing", "Standing"),
                F.column("disqualified", "Disqualified"),
                F.column("others", "Other boards", align="right", format="count"),
            ],
            [
                {
                    "din": d.get("din"),
                    "name": d.get("name"),
                    "age": _approx_age(d.get("birth_year")),
                    "board": F.yes_no(breakdowns[str(d.get("din"))][2]),
                    "current": "; ".join(breakdowns[str(d.get("din"))][0]) or None,
                    "former": "; ".join(breakdowns[str(d.get("din"))][1]) or None,
                    "appointed": F.human_date(d.get("appointed_on")),
                    # ONE cell for the question a reader actually has.
                    # Previously a Ceased date sat next to a Still-serving
                    # count that disagreed with it, because a person can
                    # end one role and keep another on the same day.
                    "standing": (
                        "Serving" if d.get("still_serving")
                        else f"Left {F.human_date(d.get('ceased_on'))}"
                        if d.get("ceased_on") else "Not serving"
                    ),
                    "disqualified": F.yes_no(d.get("disqualified")),
                    "others": len(d.get("other_companies") or []),
                }
                for d in rows
            ],
            empty_note="MCA lists no directors against this company — unusual "
                       "for an active registration and worth confirming.",
        ),
        flags=flags,
    )


#: Where a director's name hides, in order of preference.
#:
#: ``fullName`` is what the live profile endpoint returns. It was not in
#: this list until 6 Nov 2026, so every row fell through to the DIN and
#: the Director column on a client-facing screen read "10946716" instead
#: of "PARUL AHLAWAT".
_PERSON_KEYS = ("fullName", "name", "directorName", "full_name")

#: Where a directorship's start date hides. ``roleEffectiveDate`` is what
#: the live payload carries; the two documented names never appear in it,
#: so the From column was empty on every real response.
_FROM_KEYS = (
    "appointmentDate", "dateOfAppointment",
    "roleEffectiveDate", "currentDesignationDate",
)

_COMPANY_KEYS = ("nameOfTheCompany", "companyName", "accountName")
_CIN_KEYS = ("cin_LLPIN", "cin", "ucin")


def _first_value(row: dict, keys: tuple[str, ...]) -> Any:
    for key in keys:
        value = row.get(key)
        if value not in (None, ""):
            return value
    return None


def _role_date(value: Any) -> str | None:
    """A directorship date, rendered.

    Through ``parse_date`` FIRST. ``human_date`` only understands ISO and
    passes anything else through untouched, so a raw FileSure date would
    print on an Indian audit report in American order — and this payload
    proves the order is American: ``cessationDate: "05/27/2026"`` cannot
    be day-first, because there is no twenty-seventh month.
    """
    return F.human_date(parse_date(value))


def _directorship_rows(profile: dict, person: str) -> list[dict]:
    """Every directorship on one profile — current AND ended.

    THE SECOND BLOCK IS THE POINT OF THIS CHECK.

    ``companyData`` holds roles the person currently occupies.
    ``mcaSignatoryCessationMasterHistory`` holds the ones they have left,
    with the dates they left on. Reading only the first made `dprof`
    return exactly what the free `dirs` check already gives — a paid call
    that added nothing — and, worse, showed a director with a single
    directorship when the payload in front of it listed three.

    A role someone resigned from, at a company that later failed, is
    precisely what a vendor audit is for. It was in the response the
    whole time and was being dropped on the floor.
    """
    rows: list[dict] = []
    seen: set[tuple] = set()

    current = profile.get("companyData") or profile.get("roles") or []
    history = profile.get("mcaSignatoryCessationMasterHistory") or []

    for source in (current, history):
        for c in source:
            if not isinstance(c, dict):
                continue
            row = {
                "person": person,
                "company": _first_value(c, _COMPANY_KEYS),
                "cin": _first_value(c, _CIN_KEYS),
                "role": c.get("designation") or c.get("role"),
                "from": _role_date(_first_value(c, _FROM_KEYS)),
                "to": _role_date(c.get("cessationDate")),
            }
            # The same role can appear in both blocks. Keyed on all four
            # identifying fields rather than the company alone, because
            # one person genuinely holds two roles at one company over
            # time — Additional Director then Director is the ordinary
            # progression, and collapsing them would hide a real date.
            key = (row["cin"], row["role"], row["from"], row["to"])
            if key in seen:
                continue
            seen.add(key)
            rows.append(row)
    return rows


def director_profiles(profiles: list[dict]) -> dict:
    """Every directorship held, across every profile fetched.

    ``dirs`` and ``dprof`` describe the same concept through different
    envelopes — ``roles``/``companyName``/``cin`` against
    ``companyData``/``nameOfTheCompany``/``cin_LLPIN``, and a third
    spelling again in the cessation history. Reconciling that is this
    function's job; the screen must never see more than one spelling.
    """
    rows: list[dict] = []
    flags: list[dict] = []

    for profile in profiles:
        person = _first_value(profile, _PERSON_KEYS) or profile.get("din") or "—"
        companies = profile.get("companyData") or profile.get("roles") or []
        row_disq = any(
            str(c.get("isDisqualified") or "").upper() == "Y"
            for c in companies if isinstance(c, dict)
        )
        # A top-level flag with nothing under it to support it is a
        # contradiction in the source, not a finding. It gets surfaced as
        # neither clean nor adverse — a person decides.
        if profile.get("disqualified") and not row_disq:
            flags.append(F.flag(
                "warn", f"Contradictory disqualification flag — {person}",
                "The profile header reports this director as disqualified, but "
                "no individual directorship carries the flag. The source "
                "disagrees with itself; confirm against the MCA record before "
                "either reading is used.",
            ))
        rows.extend(_directorship_rows(profile, person))

    # Current roles first, then the ended ones most recent first. An
    # analyst reads the top of a table; what the person does NOW belongs
    # there, and among what they have left, the recent departures matter
    # more than one from fifteen years ago.
    rows.sort(key=lambda r: (bool(r["to"]), r["to"] or "", r["from"] or ""),
              reverse=False)

    active = sum(1 for r in rows if not r["to"])
    ended = len(rows) - active
    return F.build(
        F.TABLE,
        stats=[
            F.stat("Profiles retrieved", len(profiles)),
            F.stat("Directorships", len(rows)),
            F.stat("Currently active", active),
            # Shown even at zero. "Past directorships: 0" is a fact about
            # the person; omitting the tile would make an empty history
            # indistinguishable from one nobody looked for.
            F.stat("Ended", ended),
        ],
        rows=F.table(
            [
                F.column("person", "Director"),
                F.column("company", "Company"),
                F.column("cin", "CIN", format="id"),
                F.column("role", "Role"),
                F.column("from", "From", format="date"),
                F.column("to", "To", format="date"),
            ],
            rows,
            empty_note="No other directorships on record for these individuals.",
        ),
        flags=flags,
    )


def company_names(candidate: dict) -> list[str]:
    """The company names on a director-resolve candidate, whatever shape
    they arrive in.

    `companies` comes back either as plain strings or as objects carrying a
    name and a CIN, depending on the account. Joining the list blind raised
    ``TypeError: expected str instance, dict found`` — and a parser that
    crashes is worse than the blank column it was written to fix, because
    the call has already been paid for and the whole check dies with it.

    Module-level rather than a closure because the runner's summary line
    reads the same list for the same reason, and two copies of a coercion
    is how one of them ends up not fixed.
    """
    out: list[str] = []
    for entry in candidate.get("companies") or []:
        if isinstance(entry, dict):
            entry = (entry.get("name") or entry.get("companyName")
                     or entry.get("cin") or "")
        text = str(entry or "").strip()
        if text:
            out.append(text)
    return out


def director_candidates(
    candidates: list[dict], *, query: str = "", alarm: int = 20,
) -> dict:
    """Name → DIN. Which of the same-named people is actually meant.

    The field names here were wrong and the table rendered as a column of
    DINs beside four columns of dashes — `name`, `fatherName`, `dateOfBirth`
    are not what this endpoint returns. It sends `fullName`, `status`,
    `companies` and `dinAllocationDate`.

    `companies` was the costly omission. A search for "Mukesh Dhirubhai
    Ambani" returns four DINs: three **Lapsed** with no companies, and one
    **Approved** sitting on RELIANCE INDUSTRIES LIMITED, JIO PLATFORMS and
    eight others. The answer is obvious the moment those two columns are on
    screen and impossible without them — and picking the wrong DIN here
    poisons every director check downstream.

    `matchScore` is deliberately NOT shown. This endpoint returns it as
    1736172819525404700 — identical for every candidate, and no more a
    ranking than a row number is.
    """
    def _count(c: dict) -> int:
        return int(c.get("totalDirectorshipCount") or 0)

    def _name(c: dict) -> str:
        return str(c.get("fullName") or c.get("name") or c.get("din") or "?")

    def _active(c: dict) -> bool:
        return str(c.get("status") or "").strip().lower() == "approved"

    _companies = company_names

    flags = []

    # The disambiguation, stated rather than left to the reader. An
    # Approved DIN holding directorships and a Lapsed one holding none are
    # not equally likely to be the person being audited.
    live = [c for c in candidates if _active(c) and _count(c)]
    if len(candidates) > 1 and len(live) == 1:
        winner = live[0]
        flags.append(F.flag(
            "info", f"One candidate is active: DIN {winner.get('din')}",
            f"{_name(winner)} — status {winner.get('status')}, "
            f"{F.plural(_count(winner), 'directorship')}"
            + (f", including {_companies(winner)[0]}" if _companies(winner) else "")
            + f". The other {len(candidates) - 1} are lapsed and hold none. "
              f"Still confirm before the DIN is used downstream — MCA does "
              f"not disambiguate names, and this is an inference from status, "
              f"not an identification.",
        ))
    elif len(candidates) > 1:
        flags.append(F.flag(
            "warn", f"{len(candidates)} people match this name",
            "Director names are not unique and MCA does not disambiguate "
            "them. Nothing in the response separates these candidates, so a "
            "person must pick before the DIN is used anywhere downstream.",
        ))

    loaded = [c for c in candidates if _count(c) >= alarm]
    if loaded:
        flags.append(F.flag(
            "warn", "Unusually high directorship count",
            ", ".join(f"{_name(c)} sits on {_count(c)} boards" for c in loaded)
            + f". At {alarm}+ this is the mass-director pattern — often a "
              f"nominee lending a signature rather than a person exercising "
              f"judgement. Not adverse on its own.",
        ))

    return F.build(
        F.TABLE,
        stats=[
            F.stat("Candidates", len(candidates)),
            F.stat("Active DINs", sum(1 for c in candidates if _active(c)),
                   tone="good" if len(live) == 1 else "warn"),
        ] if candidates else None,
        fields=[F.field("Searched for", query, format="id")] if query else None,
        rows=F.table(
            [
                F.column("din", "DIN", format="id"),
                F.column("name", "Name"),
                F.column("status", "DIN status"),
                F.column("boards", "Boards", align="right", format="count"),
                F.column("companies", "Companies"),
                F.column("allocated", "DIN allocated", format="date"),
            ],
            [
                {
                    "din": c.get("din") or c.get("DIN"),
                    "name": c.get("fullName") or c.get("name"),
                    "status": c.get("status"),
                    "boards": _count(c),
                    # The whole point of this row. Truncated because a
                    # conglomerate director can hold dozens and the count
                    # beside it already says how many there are.
                    "companies": (
                        ", ".join(_companies(c)[:4])
                        + (f" … and {len(_companies(c)) - 4} more"
                           if len(_companies(c)) > 4 else "")
                    ) or None,
                    "allocated": F.human_date(parse_date(c.get("dinAllocationDate"))),
                }
                for c in candidates
            ],
            empty_note="No director on the MCA register matches this name. A "
                       "person can hold no DIN and still be an officer, so "
                       "this is a gap rather than a clearance.",
        ),
        flags=flags,
    )


def _email(value: Any) -> str | None:
    """An email address, in full.

    Masked to ``a***@acme.in`` until now, for the same reason as the PAN
    and with the same flaw: the unredacted value sits in the payload
    panel on this very screen. See ``_pan``.
    """
    text = str(value or "").strip()
    return text or None


def director_contacts(contacts: list[dict]) -> dict:
    """Contact details as filed with MCA, exactly as MCA holds them.

    This used to redact the email in the parser, on the reasoning that a
    value never written cannot leak. The reasoning was sound and the
    premise was not: the payload carrying the same address is rendered on
    the same screen, so nothing was withheld from anyone who could read
    this table. Redaction belongs in a retention rule over
    ``raw_response``, where it would actually remove something.

    The MOBILE arrives masked from MCA and is passed through untouched —
    that is the source's redaction, not ours.
    """
    reachable = sum(1 for c in contacts if c.get("email") or c.get("mobile"))
    return F.build(
        F.TABLE,
        stats=[
            F.stat("Directors looked up", len(contacts)),
            F.stat("Contactable", reachable,
                   tone="good" if reachable else "warn"),
        ],
        rows=F.table(
            [
                F.column("din", "DIN", format="id"),
                F.column("email", "Email"),
                F.column("mobile", "Mobile"),
            ],
            [
                {
                    "din": c.get("din"),
                    "email": _email(c.get("email")),
                    # MCA masks this one AT SOURCE. Passed through
                    # untouched, so what is shown is what MCA holds —
                    # nothing here adds a mask of its own.
                    "mobile": c.get("mobile") or c.get("mobileNumber"),
                }
                for c in contacts
            ],
            empty_note="MCA holds no contact details for these directors — "
                       "common where filings were made through a practitioner.",
        ),
        note="Exactly as MCA holds them. Where a value looks truncated it was "
             "returned that way — MCA masks the mobile at source — and the "
             "stored response says so.",
    )


def refresh_pending(check_id: str, stage: str) -> dict:
    """The unlock landed; the documents behind it have not.

    Rendered as a flag rather than a bare status line because the reader
    needs to know this row will look different in half an hour. Without it,
    "Documents not ready" reads like a permanent property of the vendor.
    """
    return F.build(
        F.NONE,
        flags=[F.flag(
            "info", "Waiting on the provider's document refresh",
            f"Unlocking a company queues a download and extraction that takes "
            f"10–30 minutes (current stage: {stage}). Until it finishes the "
            f"source returns nothing here, so this check is recorded as "
            f"unexamined rather than as an absence. Re-run it shortly — the "
            f"unlock fee is not charged again.",
        )],
        note=f"{check_id} depends on documents the unlock is still preparing.",
    )


def filing_document(
    filing_id: str, size_bytes: int, digest: str, *,
    href: str | None = None, note: str = "",
) -> dict:
    """A filing PDF, with a link to it when it was successfully stored.

    When it was not, the gap is stated rather than implied: a row reading
    "document retrieved" with nothing to open looks like an attachment that
    failed to load, when the truth is that the file was never kept.
    """
    return F.build(
        F.DOCUMENT,
        fields=[
            F.field("Filing ID", filing_id, format="id"),
            F.field("Size", f"{size_bytes:,} bytes", format="count"),
            F.field("SHA-256", digest, format="id",
                    note="The digest is the storage key AND the integrity "
                         "check — a stored file cannot be altered without "
                         "changing its own name."),
        ],
        documents=[F.document(f"Filing {filing_id}", "pdf",
                              size_bytes=size_bytes, href=href)],
        flags=None if href else [F.flag(
            "warn", "Document is identified, not retained",
            (note or "The file itself was not stored.") + " The digest above "
            "proves which document was fetched; it is not a substitute for "
            "the document.",
        )],
    )


def refresh_receipt(data: dict, *, what: str, cached: bool) -> dict:
    """A paid refresh. A receipt, not a finding about the vendor."""
    flags = []
    if cached:
        flags.append(F.flag(
            "warn", "Billed, but nothing was refreshed",
            "The source charged for this call and answered from its own "
            "cache — no fresh pull from MCA happened. The data on file is no "
            "newer than it was before.",
        ))
    return F.build(
        F.REFERENCE,
        fields=[
            F.field("Result", "Served from cache" if cached else "Queued",
                    tone="warn" if cached else "good"),
            F.field("Status", data.get("status")),
            F.field("Cooldown until",
                    F.human_date(data.get("cooldownUntil") or data.get("cooldown_until")),
                    format="date",
                    note="Calling again before this bills again and returns "
                         "the same data."),
        ],
        flags=flags,
        note=f"{what} — an operation on our copy of the record, not a "
             f"finding about the vendor.",
    )


def company_update(
    triggered: dict, state: dict, *, polls: int = 0, done: bool = False,
) -> dict:
    """The ₹150 asynchronous company update."""
    flags = []
    if not done:
        flags.append(F.flag(
            "warn", "Charged and still running",
            "The poll budget ran out, not the job — it continues on the "
            "source's side. Re-run the company master check later rather "
            "than paying for a second update.",
        ))
    return F.build(
        F.REFERENCE,
        fields=[
            F.field("Status", state.get("status"),
                    tone="good" if done else "warn"),
            F.field("Job", triggered.get("jobId") or triggered.get("id"), format="id"),
            F.field("Polls", polls, format="count"),
            F.field("Message", state.get("message") or triggered.get("message")),
            F.field("Cooldown until",
                    F.human_date(triggered.get("cooldownUntil")), format="date"),
        ],
        flags=flags,
        note="A refresh of our copy of the MCA record. Re-run the company "
             "master check to read what changed.",
    )


def charges(parsed: dict) -> dict:
    """Secured lending. The provider pre-splits open and closed; use its split."""
    open_rows = parsed.get("open") or []
    closed_rows = parsed.get("closed") or []
    return F.build(
        F.SUMMARY,
        stats=[
            F.stat("Open charges", len(open_rows),
                   tone="warn" if open_rows else "good"),
            F.stat("Secured amount", F.crore(parsed.get("open_total")) or "₹0",
                   tone="warn" if open_rows else "neutral"),
            F.stat("Satisfied", len(closed_rows)),
            F.stat("Satisfied amount", F.crore(parsed.get("closed_total")) or "₹0"),
        ],
        rows=F.table(
            [
                F.column("holder", "Charge holder"),
                F.column("amount", "Amount", align="right", format="money"),
                F.column("created", "Created", format="date"),
                F.column("satisfied", "Satisfied", format="date"),
                F.column("status", "Status"),
            ],
            [
                {
                    "holder": c.get("holder"),
                    "amount": F.crore(c.get("amount")),
                    "created": F.human_date(c.get("created_on")),
                    "satisfied": F.human_date(c.get("satisfied_on")),
                    "status": c.get("status"),
                }
                for c in [*open_rows, *closed_rows]
            ],
            empty_note="No charges registered against this company — no "
                       "secured borrowing on the MCA record.",
        ),
        derived_from="master",
    )


def filings(rows: list[dict], meta: dict) -> dict:
    """Filing history. Fifty rows out of a few thousand is normal here."""
    return F.build(
        F.TABLE,
        stats=[
            F.stat("Filings on record", meta.get("total") or len(rows)),
            F.stat("Shown", len(rows)),
        ],
        rows=F.table(
            [
                F.column("form", "Form", format="id"),
                F.column("description", "Description"),
                F.column("filed", "Filed on", format="date"),
                F.column("year", "FY", align="right"),
            ],
            [
                {
                    "form": r.get("formId") or r.get("formType"),
                    "description": r.get("formDescription") or r.get("description"),
                    "filed": F.human_date(r.get("dateOfFiling")),
                    "year": r.get("year") or r.get("financialYear"),
                }
                for r in rows
            ],
            total=meta.get("total"),
            empty_note="No filings match this filter. The form ID is spelled "
                       "inconsistently by MCA, so an empty result here has "
                       "already been re-checked unfiltered.",
        ),
    )


def no_financials(form_type: str) -> dict:
    """Nothing was filed — STATED, rather than left to be inferred.

    Without this the check returned a bare PASS line and no facts at all,
    so a reader scanning the report saw "No financials filed" in the same
    green as a company whose accounts had been read and were healthy.
    Worse, the empty result scored +15 for positive net worth — see the
    note at the `fin` branch in `runner._dispatch`.
    """
    return F.build(
        F.SUMMARY,
        stats=[
            F.stat("Accounts filed", None, tone="neutral"),
            F.stat("Net worth", None, tone="neutral"),
        ],
        note=(
            f"MCA holds no {form_type} for this company, so nothing here "
            f"describes its finances. This is a gap in the filing record, "
            f"not a reading of a healthy balance sheet — net worth, revenue "
            f"and profitability are all UNESTABLISHED by this check."
        ),
    )


def financials(parsed: dict) -> dict:
    """Filed accounts, from the XBRL extraction."""
    gaps = parsed.get("year_gaps") or []
    flags = []
    if gaps:
        flags.append(F.flag(
            "warn", "Gaps in the filing record",
            f"No accounts filed for {', '.join(str(g) for g in gaps)}. "
            f"A missing year is a compliance fact, not an absence of data.",
        ))
    if parsed.get("net_worth") is not None and parsed["net_worth"] <= 0:
        flags.append(F.flag(
            "bad", "Negative or nil net worth",
            f"Net worth {F.crore(parsed['net_worth'])} at the close of the "
            f"filed period.",
        ))

    figures = parsed.get("figures") or []
    return F.build(
        F.DETAIL,
        fields=[
            F.field("Scope", parsed.get("scope")),
            F.field("Period", " – ".join(p for p in (
                F.human_date(parsed.get("period_start")),
                F.human_date(parsed.get("period_end")),
            ) if p), format="date"),
            F.field("Filed on", F.human_date(parsed.get("filed_on")), format="date"),
            F.field("Revenue", F.crore(parsed.get("revenue")), format="money"),
            F.field("Net worth", F.crore(parsed.get("net_worth")), format="money",
                    tone="good" if parsed.get("positive_net_worth") else "bad"),
            F.field("Taxonomy", parsed.get("taxonomy"),
                    note="The XBRL prefix differs between filings; a change "
                         "here is the usual cause of a blank figure."),
        ],
        rows=F.table(
            [
                F.column("label", "Line item"),
                F.column("value", "Value", align="right", format="money"),
                F.column("section", "Section"),
            ],
            [
                {
                    "label": f.get("label"),
                    "value": F.crore(f.get("value")),
                    "section": f.get("section"),
                }
                for f in figures
            ],
            empty_note="The filing carried no extractable figures.",
        ) if figures else None,
        flags=flags,
    )


# =====================================================================
# Domain · WhoisXML
# =====================================================================

def whois_current(data: dict) -> dict:
    """The current registration record — age, holder, registrar.

    A DIFFERENT FINDING FROM `whois` ABOVE, and the rendering says so.
    That one shows a history of changes; this one is a snapshot. Giving
    them the same shape would invite a reader to think the snapshot
    carries the history, which is the one misreading that matters here:
    "registrant GCMMF" tells you nothing about whether it was somebody
    else in March.

    Written against a real response, which is where all three of the
    flags below come from. None of them is in the documentation.
    """
    age_days = data.get("age_days")
    years = round(age_days / 365.25, 1) if isinstance(age_days, int) else None

    flags: list[dict] = []

    # SAID BY THE SOURCE, not inferred. The registry redacted the
    # contacts; what is shown came from the registrar's copy. A reader
    # entitled to treat a registrant name as corroboration of the entity
    # is entitled to know it was not registry-verified.
    if data.get("masked"):
        flags.append(F.flag(
            "info", "Contact details are redacted at the registry",
            "The source returned MASKED_WHOIS_DATA. Any registrant shown "
            "below came from the registrar's record, not the registry, so "
            "it is not registry-verified.",
        ))

    # A YOUNG DOMAIN IS NOT ADVERSE, and this flag does not say it is.
    # A company incorporated last year has a domain registered last
    # year. It is worth a human look beside the incorporation date,
    # which is a comparison this check cannot make on its own.
    if isinstance(age_days, int) and age_days < 365:
        flags.append(F.flag(
            "warn", "Registered within the last year",
            f"The domain is {age_days} days old. Worth reading beside the "
            f"incorporation date: the two matching is ordinary, and a long-"
            f"established company on a new domain is not.",
        ))

    if data.get("registered") is False:
        flags.append(F.flag(
            "bad", "The domain is not registered",
            "WHOIS holds no record of it. A vendor quoting a domain that "
            "nobody owns is a finding in itself.",
        ))

    return F.build(
        F.DETAIL,
        lede=(
            "The registration as it stands TODAY. This check does not show "
            "whether the domain changed hands, and an unchanged-looking "
            "record here is not evidence that it never did."
        ),
        stats=[
            # YEARS for the reader, from days for the arithmetic. The
            # source sends `estimatedDomainAge` in DAYS — 11022 on a
            # domain registered in 1996 — and reading it as years is a
            # thirty-fold error in the direction of reassurance.
            F.stat("Domain age",
                   f"{years} yrs" if years is not None else "—",
                   tone="good" if (years or 0) >= 2 else "warn"),
            F.stat("Registrar", data.get("registrar") or "—"),
            F.stat("Name servers", len(data.get("name_servers") or [])),
        ],
        fields=[
            F.field("Domain", data.get("domain"), format="text"),
            F.field("Registered", F.human_date(data.get("created")), format="date"),
            F.field("Expires", F.human_date(data.get("expires")), format="date"),
            F.field("Last changed", F.human_date(data.get("updated")), format="date"),
            F.field("Registrar", data.get("registrar")),
            F.field("Registrant", data.get("registrant_name")
                    or ("redacted" if data.get("masked") else None)),
            F.field("Registrant email", data.get("registrant_email")),
            F.field("Registrant phone", data.get("registrant_phone")),
            # Street included. This read "Mumbai · Maharashtra · India"
            # under a label promising an address, because the normaliser
            # never carried `street1` through.
            F.field("Registrant address", _address(
                data.get("registrant_street"),
                data.get("registrant_city"),
                data.get("registrant_state"),
                data.get("registrant_postal_code"),
                data.get("registrant_country"),
            )),
            F.field("Status", data.get("status")),
            # NOT `domainAvailability`, whose value for a registered
            # domain is the word UNAVAILABLE — which in this product
            # means "we could not examine it". Translated before it can
            # reach a screen and be read as the opposite of the truth.
            F.field("Registered now",
                    "Yes" if data.get("registered") else "No", format="bool"),
        ],
        rows=F.table(
            [F.column("host", "Name server")],
            [{"host": h} for h in (data.get("name_servers") or [])],
            empty_note="No name servers returned — a registered domain "
                       "with none is not resolving.",
        ) if data.get("name_servers") else None,
        flags=flags,
    )


def whois(data: dict) -> dict:
    """Ownership history. The provider already summarises; don't recompute."""
    records = data.get("records") or []
    age = data.get("age_years")
    return F.build(
        F.DETAIL,
        stats=[
            F.stat("Domain age", f"{age} yrs" if age is not None else "—",
                   tone="good" if (age or 0) >= 2 else "warn"),
            F.stat("Registrar changes", data.get("registrar_changes")),
            F.stat("History records", data.get("records_count") or len(records)),
        ],
        fields=[
            F.field("Registered", F.human_date(data.get("created")), format="date"),
            F.field("Expires", F.human_date(data.get("expires")), format="date"),
            F.field("Registrar", data.get("registrar")),
            F.field("Registrant", data.get("registrant") or "privacy-protected"),
            F.field("Registrant email", data.get("registrant_email")),
        ],
        rows=F.table(
            [
                F.column("seen", "Recorded", format="date"),
                F.column("registrar", "Registrar"),
                F.column("registrant", "Registrant"),
            ],
            [
                {
                    "seen": F.human_date(r.get("auditUpdatedDate") or r.get("updated")),
                    "registrar": r.get("registrarName") or r.get("registrar"),
                    "registrant": (r.get("registrant") or {}).get("organization")
                    if isinstance(r.get("registrant"), dict) else r.get("registrant"),
                }
                for r in records
            ],
            empty_note="No ownership history returned for this domain.",
        ) if records else None,
    )


def reputation(data: dict) -> dict:
    score = data.get("score")
    warnings = data.get("warnings") or []
    return F.build(
        F.DETAIL,
        stats=[F.stat("Trust score", score,
                      tone="good" if (score or 0) >= 80 else "warn")],
        fields=[
            F.field("Tests run", data.get("test_count"), format="count"),
            F.field("Warnings", len(warnings), format="count",
                    tone="warn" if warnings else "good"),
        ],
        rows=F.table(
            [F.column("warning", "Warning")],
            [{"warning": w.get("warning")} for w in warnings],
            empty_note="No warnings raised against this domain.",
        ),
    )


def ssl(data: dict, *, domain: str | None = None) -> dict:
    """Certificate. Two flags here that nothing else in the pipeline catches."""
    flags: list[dict] = []
    valid_to = _iso(data.get("valid_to"))
    if valid_to:
        remaining = (valid_to - _today()).days
        if remaining < 0:
            flags.append(F.flag(
                "bad", "Certificate has expired",
                f"Expired {F.human_date(valid_to)}, {abs(remaining)} days ago. "
                f"Visitors to the site see a browser security warning.",
            ))
        elif remaining <= 30:
            flags.append(F.flag(
                "warn", "Certificate expires shortly",
                f"Valid only until {F.human_date(valid_to)} — {remaining} days.",
            ))
    else:
        remaining = None

    common = data.get("common_name")
    names = data.get("dns_names") or []
    if domain and common:
        covered = any(host_covers(n, domain) for n in [common, *names])
        if not covered:
            flags.append(F.flag(
                "warn", "Certificate is for a different host",
                f"Issued to “{common}”, but the domain on file is "
                f"“{domain}”. The certificate belongs to a related host, so "
                f"it says nothing about the site being assessed.",
            ))

    return F.build(
        F.DETAIL,
        fields=[
            F.field("Served", F.yes_no(data.get("present")),
                    tone="good" if data.get("present") else "bad"),
            F.field("Common name", common, format="id"),
            F.field("Issuer", data.get("issuer")),
            F.field("Trusted CA", F.yes_no(data.get("trusted_ca")),
                    tone="good" if data.get("trusted_ca") else "bad"),
            F.field("Valid from", F.human_date(data.get("valid_from")), format="date"),
            F.field("Valid to", F.human_date(data.get("valid_to")), format="date",
                    tone="bad" if (remaining is not None and remaining < 0) else None),
            F.field("Days remaining", remaining, format="count",
                    tone="bad" if (remaining is not None and remaining < 0) else None),
            F.field("Validation", data.get("validation_type")),
            F.field("Key", " ".join(str(p) for p in (
                data.get("key_algorithm"), data.get("key_size")) if p)),
            F.field("Wildcard", F.yes_no(data.get("wildcard"))),
            F.field("Also covers", ", ".join(names[:8]) if names else None),
        ],
        flags=flags,
    )


def reverse_whois(data: dict) -> dict:
    domains = data.get("domains") or []
    return F.build(
        F.TABLE,
        stats=[F.stat("Domains, same owner", data.get("count"))],
        fields=[F.field("Searched on", data.get("term"), format="id")],
        rows=F.table(
            [F.column("domain", "Domain", format="url")],
            [{"domain": d if isinstance(d, str) else d.get("domainName")} for d in domains],
            total=data.get("count"),
            empty_note="No other domains registered to this owner. Not a "
                       "finding either way — most registrants are private.",
        ),
    )


def screenshot(size_bytes: int, url: str | None = None) -> dict:
    return F.build(
        F.DOCUMENT,
        documents=[F.document(url or "Website screenshot", "image", size_bytes=size_bytes)],
        note="Captured at the time of the run. The image is stored, not "
             "inlined into this response.",
    )


# =====================================================================
# Web presence · archive.org
# =====================================================================

def availability(data: dict) -> dict:
    return F.build(
        F.DETAIL,
        fields=[
            F.field("Archived", F.yes_no(data.get("archived")),
                    tone="good" if data.get("archived") else "bad"),
            F.field("First seen", F.human_date(data.get("first_seen")), format="date"),
            F.field("Last seen", F.human_date(data.get("last_seen")), format="date"),
            F.field("Snapshot", data.get("snapshot_url"), format="url"),
        ],
    )


def timeline(data: dict) -> dict:
    """Capture history. 301/302 are redirects, not outages — the adapter
    already knows that; this only presents what it decided."""
    outages = data.get("outages") or []
    last = _iso(data.get("last_capture"))
    flags: list[dict] = []
    if last and (_today() - last).days > STALE_CAPTURE_YEARS * 365:
        flags.append(F.flag(
            "warn", "Archive record is stale",
            f"The most recent capture is {F.human_date(last)}. The archive has "
            f"not visited recently, which is a fact about the archive — it is "
            f"not evidence that the site is down.",
        ))

    breakdown = data.get("status_breakdown") or {}
    return F.build(
        F.SUMMARY,
        stats=[
            F.stat("Captures", data.get("captures")),
            F.stat("Successful", data.get("ok_captures"),
                   tone="good" if data.get("ok_captures") else "warn"),
            F.stat("Redirects", data.get("redirects")),
            F.stat("Outages", len(outages), tone="warn" if outages else "good"),
        ],
        fields=[
            F.field("First capture", F.human_date(data.get("first_capture")), format="date"),
            F.field("First successful", F.human_date(data.get("first_ok_capture")),
                    format="date"),
            F.field("Last capture", F.human_date(data.get("last_capture")), format="date"),
            F.field("Continuous", F.yes_no(data.get("continuous")),
                    tone="good" if data.get("continuous") else "warn"),
        ],
        rows=F.table(
            [
                F.column("status", "HTTP status"),
                F.column("from", "From", format="date"),
                F.column("to", "To", format="date"),
            ],
            [
                {
                    "status": o.get("status"),
                    "from": F.human_date(o.get("from")),
                    "to": F.human_date(o.get("to")),
                }
                for o in outages
            ],
            empty_note="No gaps in the capture history.",
        ) if outages else (
            F.table(
                [F.column("code", "HTTP status"),
                 F.column("count", "Captures", align="right", format="count")],
                [{"code": k, "count": v} for k, v in sorted(breakdown.items())],
            ) if breakdown else None
        ),
        flags=flags,
    )


#: Longest description shown in the table. The archive has no limit and
#: some uploads carry a whole page of HTML; a cell that tall buries the
#: rows underneath it. The full text stays in `raw_response`.
_ARCHIVE_TEXT_MAX = 400


def _archive_text(value: Any) -> str | None:
    """One readable string out of an archive.org field.

    These come back as a string on one row and a LIST on the next — the
    same field, same response — because the index stores repeated values
    as arrays. `description` reached the factset as a raw Python list on
    those rows, which is why it could not simply be passed through.
    """
    if value is None:
        return None
    if isinstance(value, (list, tuple)):
        parts = [str(v).strip() for v in value if str(v or "").strip()]
        text = " · ".join(parts)
    else:
        text = str(value).strip()
    if not text:
        return None
    # Uploaders paste HTML into description fields freely.
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > _ARCHIVE_TEXT_MAX:
        text = text[:_ARCHIVE_TEXT_MAX].rstrip() + "…"
    return text or None


def mentions(data: dict) -> dict:
    """Loose archive hits. Fuzzy by construction — say so, loudly."""
    docs = data.get("docs") or []
    flags = []
    if data.get("note"):
        flags.append(F.flag(
            "info", "Matching is approximate",
            str(data["note"]) + " Rows here are candidates for a person to "
            "read, not findings.",
        ))
    return F.build(
        F.TABLE,
        stats=[F.stat("Loose hits", data.get("found"))],
        fields=[F.field("Searched for", data.get("q"), format="id")],
        rows=F.table(
            [
                F.column("title", "Title"),
                # The one column that says what the hit IS. It was not here,
                # so a reviewer judging relevance — the only thing these rows
                # are for — had nothing but a title and a slug to judge on,
                # and the slug is just the title again with hyphens.
                F.column("description", "Description"),
                F.column("creator", "Source"),
                F.column("date", "Date", format="date"),
                F.column("identifier", "Identifier", format="id"),
            ],
            [
                {
                    "title": d.get("title"),
                    "description": _archive_text(d.get("description")),
                    "creator": _archive_text(d.get("creator")) or d.get("mediatype"),
                    "date": F.human_date(d.get("publicdate") or d.get("date")),
                    "identifier": d.get("identifier"),
                }
                for d in docs
            ],
            total=data.get("found"),
            empty_note="Nothing in the archive mentions this name.",
        ),
        flags=flags,
    )


# =====================================================================
# GST · FinAGG
# =====================================================================

def gst(data: dict, *, subject: str | None = None) -> dict:
    """Registration and status. Where a mistyped GSTIN gets caught."""
    status = str(data.get("status") or "")
    tone = "good" if data.get("is_active") else "bad"
    flags = entity_mismatch(
        data.get("legal_name") or data.get("trade_name"), subject, source="GSTN",
    )
    places = data.get("additional_places") or []

    return F.build(
        F.DETAIL,
        fields=[
            F.field("GSTIN", data.get("gstin"), format="id"),
            F.field("Status", status, tone=tone),
            F.field("Legal name", data.get("legal_name")),
            F.field("Trade name", data.get("trade_name")),
            F.field("Constitution", data.get("constitution")),
            F.field("Taxpayer type", data.get("taxpayer_type")),
            F.field("Composition scheme", F.yes_no(data.get("is_composition"))),
            F.field("Registered on", F.human_date(data.get("registered_on")), format="date"),
            F.field("Cancelled on", F.human_date(data.get("cancelled_on")), format="date",
                    tone="bad" if data.get("cancelled_on") else None),
            F.field("Nature of business", ", ".join(data.get("nature_of_business") or [])
                    if isinstance(data.get("nature_of_business"), list)
                    else data.get("nature_of_business")),
            F.field("Premises", data.get("premises_kind")),
            F.field("Principal address", data.get("address")),
            F.field("State jurisdiction", data.get("state_jurisdiction")),
            F.field("Centre jurisdiction", data.get("centre_jurisdiction")),
            F.field("e-Invoicing", data.get("einvoice_status")),
            F.field("Record last updated", F.human_date(data.get("record_last_updated")),
                    format="date"),
        ],
        rows=F.table(
            [F.column("address", "Additional place of business")],
            [{"address": p if isinstance(p, str) else p.get("address")} for p in places],
            total=data.get("additional_place_count"),
            empty_note="One place of business only.",
        ) if places else None,
        flags=flags,
    )


def gst_returns(data: dict) -> dict:
    rows = data.get("filings") or []
    months = data.get("months_since_last_filing")
    flags = []
    if data.get("fell_back_to_prior_fy"):
        flags.append(F.flag(
            "info", f"Read from FY {data.get('financial_year')}",
            "The current financial year has no filings due yet, so the count "
            "below is last year's — not this year's.",
        ))
    return F.build(
        F.SUMMARY,
        stats=[
            F.stat("Returns filed", data.get("filing_count"),
                   tone="good" if data.get("filing_count") else "bad"),
            F.stat("Months since last", months,
                   tone="bad" if (months or 0) > 3 else
                        "warn" if (months or 0) > 1 else "good"),
            F.stat("Financial year", data.get("financial_year")),
        ],
        fields=[
            F.field("Latest period", F.tax_period(data.get("latest_period"))),
            F.field("Latest filed on", F.human_date(data.get("latest_filed_on")),
                    format="date"),
            F.field("Return types", ", ".join(data.get("return_types") or [])),
        ],
        rows=F.table(
            [
                F.column("period", "Period"),
                F.column("type", "Return"),
                F.column("filed", "Filed on", format="date"),
                F.column("status", "Status"),
                F.column("arn", "ARN", format="id"),
            ],
            [
                {
                    # MMYYYY as GSTN sends it is not a thing to put on a
                    # client's report. `032025` also sorts before `122024`
                    # as text, so anyone eyeballing the raw column reads
                    # the compliance gap wrong as well as slowly.
                    "period": F.tax_period(r.get("period")),
                    "type": r.get("return_type"),
                    "filed": F.human_date(r.get("filed_on")),
                    "status": r.get("status"),
                    "arn": r.get("arn"),
                }
                for r in rows
            ],
            empty_note="No returns filed in the year examined.",
        ),
        flags=flags,
    )


# =====================================================================
# Litigation · eCourts
# =====================================================================

def _hollow(row: dict) -> bool:
    """A result with a CNR and nothing else.

    The search index returns a stub when it matched on the CNR alone. Twenty
    stubs render as twenty cases found, which is the single most misleading
    thing this product could put in front of a client.
    """
    populated = [
        row.get("case_type") not in (None, "", "UNKNOWN"),
        bool(row.get("petitioners")),
        bool(row.get("respondents")),
        bool(row.get("filing_date")),
    ]
    return not any(populated)


def _searched_names(data: dict) -> list[str]:
    """The party names a case search actually sent.

    THREE SHAPES, and the spread between them is the defect itself.

    The provider returns ``query`` as a DICT of filters. The tests were
    written against a LIST. So `" ".join(... data["query"] ...)` joined
    list items under test and dict KEYS in production — meaning every
    live search compared the literal string "parties" to the vendor's
    legal name and raised "Search term differs" every single time, while
    a green suite said the flag worked.

    A flag that always fires is worse than none: the one search that had
    really drifted looked exactly like the forty that had not.

    All three are read here. `names` is current; the other two are rows
    already on file, and a stored result must not start flagging the day
    its renderer changes.
    """
    names = data.get("names")
    if not names:
        query = data.get("query")
        if isinstance(query, dict):
            #: `litigants` since the v2 migration on 13 Nov 2026;
            #: `parties` on every result stored before it. Both are read,
            #: because a result already on file must not start flagging
            #: the day the wire parameter was renamed underneath it.
            names = query.get("litigants") or query.get("parties")
        elif isinstance(query, list):
            names = query
        else:
            names = [query] if query else []
    if isinstance(names, str):
        names = [names]
    return [str(n).strip() for n in (names or []) if n and str(n).strip()]


def case_search(data: dict, *, subject: str | None = None) -> dict:
    rows = data.get("results") or []
    flags: list[dict] = []

    """
    WHAT WAS ACTUALLY SEARCHED.

    This read `" ".join(... data["query"] ...)`, and `query` is a DICT —
    so iterating it yielded the KEYS. Every search compared the literal
    string "parties" against the vendor's legal name, scored near zero,
    and raised "Search term differs from the vendor's legal name" on
    every single run. A flag that fires every time is a flag nobody
    reads, which is worse than not having it: the one search that really
    had drifted looked exactly like the forty that had not.

    `names` is the list of spellings actually sent. Older payloads
    predate it and still carry the string under `query["parties"]`.
    """
    searched = _searched_names(data)

    # THE BEST MATCH DECIDES. Several spellings are searched on purpose,
    # and one of them being a loose variant is the point of the exercise
    # — it is only worth flagging when NONE of them is close to the name
    # on file.
    query = ", ".join(searched)
    if subject and searched:
        score = max(name_similarity(n, subject) for n in searched)
        # Two different problems, and the NEAR miss is the worse one. A
        # query nothing like the vendor's name is usually deliberate — a
        # trading name, a subsidiary. A query one or two characters off is a
        # typo, and court records match on exact party names, so it searched
        # for a company that does not exist and found nothing. "No cases"
        # then reaches the report as good news.
        if score < NAME_MATCH_FLOOR:
            flags.append(F.flag(
                "warn", "Search term differs from the vendor's legal name",
                f"Searched “{query}”, vendor on file is “{subject}”. Court "
                f"records match on exact party names — a difference this "
                f"large means the search may have missed the vendor entirely, "
                f"or found somebody else.",
            ))
        elif score < NAME_TYPO_CEILING:
            flags.append(F.flag(
                "bad", "Search term looks like a misspelling",
                f"Searched “{query}”, vendor on file is “{subject}”. These are "
                f"nearly the same string, which usually means a typo rather "
                f"than a deliberate variant. An exact-match registry returns "
                f"nothing for a misspelled party, and nothing must not be read "
                f"as no litigation — re-run against the exact legal name.",
            ))

    hollow = [r for r in rows if _hollow(r)]
    if hollow and len(hollow) == len(rows) and rows:
        flags.append(F.flag(
            "warn", f"All {len(rows)} results are empty records",
            "Every row carries a CNR and no case type, no parties and no "
            "filing date. These are index stubs, not matters — they must not "
            "be read as cases found against this vendor until each is looked "
            "up individually.",
        ))
    elif hollow:
        flags.append(F.flag(
            "info", f"{len(hollow)} of {len(rows)} results are empty records",
            "Those rows carry a CNR only. Look each up before counting it.",
        ))

    if data.get("unverified_filters"):
        flags.append(F.flag(
            "warn", "Query used unconfirmed filters",
            f"{', '.join(data['unverified_filters'])} are not in this "
            f"account's capability catalog, so the server may have ignored them.",
        ))

    coverage = _search_coverage(data)
    if coverage:
        flags.append(coverage)

    pending = sum(1 for r in rows
                  if str(r.get("case_status") or "").upper() == "PENDING")

    return F.build(
        F.TABLE,
        stats=[
            F.stat("Cases matched", data.get("count"),
                   tone="warn" if data.get("count") else "good"),
            # PENDING IS THE FACT THAT MATTERS. A live matter is a current
            # exposure; one disposed in 2019 is history. The table showed
            # neither — every row looked the same.
            F.stat("Live matters", pending, tone="warn" if pending else "good"),
            F.stat("Complete records", len(rows) - len(hollow)),
            F.stat("Index stubs", len(hollow), tone="warn" if hollow else "neutral"),
        ],
        fields=[F.field("Searched for", query, format="id")],
        rows=F.table(
            [
                F.column("cnr", "CNR", format="id"),
                # Three columns the payload carried and the table did not
                # show, added 2026-12-02.
                F.column("status", "Status"),
                F.column("next_hearing", "Next hearing", format="date"),
                F.column("case_type", "Type"),
                F.column("court", "Court"),
                F.column("filed", "Filed", format="date"),
                F.column("petitioners", "Petitioners"),
                F.column("respondents", "Respondents"),
                F.column("match", "Match", align="right"),
                F.column("matched_on", "Matched on"),
            ],
            [
                {
                    "cnr": r.get("cnr"),
                    "status": r.get("case_status"),
                    "next_hearing": F.human_date(r.get("next_hearing_date")),
                    "case_type": None if str(r.get("case_type") or "").upper() == "UNKNOWN"
                    else r.get("case_type"),
                    "court": r.get("court_name") or r.get("court"),
                    "filed": F.human_date(r.get("filing_date")),
                    "petitioners": ", ".join(r.get("petitioners") or []) or None,
                    "respondents": ", ".join(r.get("respondents") or []) or None,
                    "match": _party_match(r, subject),
                    # WHICH search term produced this row. With several
                    # spellings searched, it is the quickest way to see
                    # that a hit came from the loosest one.
                    "matched_on": r.get("matched_name"),
                }
                for r in rows
            ],
            total=data.get("total") or data.get("count"),
            empty_note="No court records name this party. Note this is a "
                       "search of the connected registries only.",
        ),
        flags=flags,
    )


def _party_match(row: dict, subject: str | None) -> str | None:
    """How close this row's parties are to the vendor on file, as a %.

    NOT A FILTER. The provider's matching is fuzzy and a live search for
    "Zepto" returned Kepto Fintech, Zepo Technologies, Zeto Engineers and
    a person called DEPTO NARAYAN — alongside genuine hits and alongside
    group companies trading under the same brand. Dropping the low
    scorers would also drop a vendor litigating under a trade name, so
    every row stays and the reviewer gets something to sort by.

    Scored against the BEST of the petitioners and respondents, because
    the vendor may be on either side.
    """
    if not subject:
        return None
    names = [str(n) for n in
             (row.get("petitioners") or []) + (row.get("respondents") or []) if n]
    if not names:
        return None
    best = max(name_similarity(n, subject) for n in names)
    return f"{round(best * 100)}%"


def _search_coverage(data: dict) -> dict | None:
    """Say when the result is a PAGE rather than a total.

    The live Zepto search reported 36 cases. The provider held 282 and
    returned 20 per name — the `searched` block said so and the screen
    did not. "36 cases" read as the complete litigation picture of a
    company with up to 282 candidate matches against it.
    """
    searched = [s for s in (data.get("searched") or []) if isinstance(s, dict)]
    if not searched:
        return None

    capped = [s for s in searched
              if isinstance(s.get("total"), int) and isinstance(s.get("hits"), int)
              and s["total"] > s["hits"]]
    if not capped:
        return None

    lines = "; ".join(
        f"“{s.get('name')}” — {s['total']} found, {s['hits']} read"
        for s in capped
    )
    return F.flag(
        "warn", "Results are capped — this is not the whole list",
        f"{lines}. The provider returns a fixed page per search term, so "
        f"the rows below are a sample of what it holds, not a count of "
        f"this vendor's litigation. Narrow by court or filing date, or "
        f"treat the total as the number to explain.",
    )


def case_detail(data: dict) -> dict:
    """One matter.

    The payload carries every field twice — flattened at the top level and
    again inside ``court_case_data`` under camelCase names. Only the
    flattened set is read; the duplicate never reaches a screen.
    """
    parties = " v ".join(p for p in (
        ", ".join(data.get("petitioners") or []) or None,
        ", ".join(data.get("respondents") or []) or None,
    ) if p)

    flags = []
    if data.get("is_pending"):
        flags.append(F.flag(
            "warn", "Matter is live",
            "A pending case is a current exposure, not history.",
        ))

    timeline, timeline_note = _case_timeline(data)

    return F.build(
        F.DETAIL,
        stats=[
            F.stat("Status", data.get("case_status"),
                   tone="warn" if data.get("is_pending") else "neutral"),
            F.stat("Hearings", data.get("hearing_count")),
            F.stat("Orders", data.get("order_count")),
            F.stat("Judgments", data.get("judgment_count")),
        ],
        fields=[
            F.field("CNR", data.get("cnr"), format="id"),
            F.field("Case number", data.get("case_number"), format="id"),
            F.field("Parties", parties),
            F.field("Type", data.get("case_type_sub") or data.get("case_type_label")
                    or data.get("case_type")),
            F.field("Category", data.get("case_category")),
            F.field("Acts and sections", data.get("acts_and_sections")),
            F.field("Court", data.get("court_name") or data.get("court_label")),
            F.field("District", data.get("district")),
            F.field("State", data.get("state")),
            F.field("Filed", F.human_date(data.get("filing_date")), format="date"),
            F.field("Registered", F.human_date(data.get("registration_date")), format="date"),
            F.field("First hearing", F.human_date(data.get("first_hearing_date")),
                    format="date"),
            F.field("Next hearing", F.human_date(data.get("next_hearing_date")),
                    format="date"),
            F.field("Decided", F.human_date(data.get("decision_date")), format="date"),
            F.field("Disposal", data.get("disposal_type_raw") or data.get("disposal_type"),
                    note="“Disposed” alone says nothing — a withdrawal and a "
                         "conviction are both disposals."),
            F.field("Duration", data.get("case_duration_days"), format="count"),
            F.field("FIR on record", F.yes_no(data.get("has_fir"))),
            F.field("Police station", data.get("police_station")),
            F.field("Source last modified", F.human_date(data.get("data_last_modified")),
                    format="date"),
        ] + _case_extra_fields(data),
        rows=timeline,
        documents=_case_order_documents(data),
        note=timeline_note,
        flags=flags,
    )


def _people(names) -> str | None:
    """Advocate names, deduplicated, in the order the court listed them."""
    out: list[str] = []
    for n in names or []:
        text = str(n.get("name") if isinstance(n, dict) else n or "").strip()
        if text and text not in out:
            out.append(text)
    return ", ".join(out) or None


def _case_extra_fields(data: dict) -> list[dict]:
    """Fields the payload carried and the dossier did not show.

    Added 2026-12-02 after a live consumer-complaint payload was read
    next to the screen rendering it. Only the ones that say something
    are appended — a row of "not returned" for every empty list teaches
    a reader to stop reading the list.
    """
    out: list[dict] = []

    # Where the matter STANDS, which is not whether it is open. Status
    # reads PENDING on a case that has been adjourned six times running.
    stage = data.get("stage_of_case_raw") or data.get("stage_of_case")
    if stage:
        out.append(F.field(
            "Stage", stage,
            note="The court's own stage code for the last hearing. "
                 "ADJOURN six times running and a matter being argued "
                 "are both 'PENDING'.",
        ))
    if data.get("last_hearing_date"):
        out.append(F.field("Last hearing",
                           F.human_date(data["last_hearing_date"]), format="date"))
    if data.get("bench_name"):
        out.append(F.field("Bench", data["bench_name"]))

    gap = data.get("filing_to_first_hearing_days")
    if isinstance(gap, int):
        out.append(F.field("Filing to first hearing", gap, format="count",
                           note="Days. Zero means the court listed it the "
                                "day it was filed."))

    for label, key in (("Petitioner advocates", "petitioner_advocates"),
                       ("Respondent advocates", "respondent_advocates")):
        people = _people(data.get(key))
        if people:
            out.append(F.field(label, people))

    # Counts, and ONLY when non-zero. Each of these changes what the
    # matter is; none of them was on the screen.
    for label, key, note in (
        ("Linked cases", "linked_cases",
         "Matters the court has connected to this one."),
        ("Tagged matters", "tagged_matters", None),
        ("Notices", "notices", None),
        ("Caveats", "caveats",
         "A caveat means somebody asked to be heard before any order."),
        ("Documents filed", "filed_documents", None),
        ("Interlocutory applications", "interlocutory_applications",
         "Interim applications within the case. A high count marks a "
         "heavily contested matter rather than a dormant file."),
    ):
        rows = data.get(key) or []
        if rows:
            out.append(F.field(label, len(rows), format="count", note=note))

    return out


def _case_timeline(data: dict) -> tuple[dict | None, str | None]:
    """Every hearing and every order, one list, newest first.

    WHY THIS EXISTS, 2 DEC 2026
    ---------------------------
    The screen showed "Hearings 8" and "Orders 5" as two numbers and
    threw away the thirteen rows behind them. A matter adjourned six
    times without being heard and a matter argued over six sittings are
    both "8", and they are not the same case.

    Hearings and orders are merged rather than tabled separately
    because the facts envelope carries one table, and because they are
    one sequence in life: the court sits, and an order follows. Reading
    them apart means reconstructing the order by eye.
    """
    hearings = data.get("hearing_history") or []
    orders = data.get("interim_orders") or []
    if not hearings and not orders:
        return None, None

    rows: list[dict] = []
    for h in hearings:
        if not isinstance(h, dict):
            continue
        rows.append({
            "date": h.get("hearingDate") or h.get("businessOnDate"),
            "event": "Hearing",
            "purpose": h.get("purposeOfListing"),
            # The court writes several names into one string, comma
            # separated, in a different order on different rows.
            "judge": ", ".join(
                p.strip() for p in str(h.get("judge") or "").split(",") if p.strip()
            ) or None,
        })
    for o in orders:
        if not isinstance(o, dict):
            continue
        rows.append({
            "date": o.get("orderDate"),
            "event": "Order",
            # The file name is the only identifier the provider gives an
            # interim order. The text itself is below, under Documents.
            "purpose": o.get("orderUrl"),
            "judge": None,
        })

    # Newest first, and rows the court gave NO date to go last rather
    # than being dropped. Two such rows arrived in the live payload —
    # "REGISTERED" and "Hearing - 0" — and they are real entries.
    rows.sort(key=lambda r: str(r.get("date") or ""), reverse=True)
    undated = sum(1 for r in rows if not r.get("date"))

    return F.table(
        [
            F.column("date", "Date", format="date"),
            F.column("event", "Event"),
            F.column("purpose", "Purpose / file"),
            F.column("judge", "Before"),
        ],
        [
            {
                "date": F.human_date(r["date"]) if r.get("date") else None,
                "event": r["event"],
                "purpose": r.get("purpose"),
                "judge": r.get("judge"),
            }
            for r in rows
        ],
        total=len(rows),
        empty_note="The court recorded no hearings or orders on this matter.",
    ), (
        # NOT F.plural — it appends an "s" and gives "2 entrys".
        f"{undated} timeline {'entry' if undated == 1 else 'entries'} "
        f"carried no date from the court and "
        f"{'is' if undated == 1 else 'are'} listed last. The court records "
        f"them without one; they are shown rather than dropped."
        if undated else None
    )


def _case_order_documents(data: dict) -> list[dict] | None:
    """Interim orders, with what each one actually says.

    The screen reported `order_count: 5`. The five orders were in the
    payload, each with its date and the court's own text, and none of it
    was shown — on a consumer complaint where the orders are the only
    record of what happened at each sitting.

    NO ``href``. The provider gives a bare file name, `order-1.pdf`,
    which is not a URL this application serves; rendering it as a link
    would produce five broken links. The order PDF is fetched by the
    separate `courtorders` check, which pays for it.
    """
    orders = [o for o in (data.get("interim_orders") or []) if isinstance(o, dict)]
    if not orders:
        return None

    orders.sort(key=lambda o: str(o.get("orderDate") or ""), reverse=True)
    out = []
    for o in orders:
        when = F.human_date(o.get("orderDate")) or "Date not given"
        out.append(F.document(
            f"Interim order · {when}",
            "order",
            # Court orders arrive in the language of the court. This one
            # is Marathi. It is shown as the court wrote it — translating
            # it here would put our words in a judge's mouth on an audit
            # file.
            excerpt=str(o.get("description") or "").strip() or None,
        ))
    return out


def hearings(data: dict) -> dict:
    """Which of the matched cases are listed for hearing, and when.

    TWO DEFECTS, BOTH FIXED 2026-12-02, AND THE FIRST IS THE WORSE.

    This read ``data["results"]``. The adapter returns ``rows`` and
    ``listed`` — there has never been a ``results`` key — so the table
    was ALWAYS empty and always rendered "None of the matched cases are
    currently listed." On the live run that sentence sat on the screen
    while three criminal listings sat in the payload.

    A table that reads the wrong key renders as an empty table, which
    here reads as a clean finding. Nothing failed, nothing was flagged
    and the suite was green.

    Second: every field it then tried to read — ``hearing_date``,
    ``purpose``, ``court_name`` — is nested inside ``nextListing``, not
    on the row. So even against the right key it would have produced a
    column of blanks.
    """
    all_rows = [r for r in (data.get("rows") or []) if isinstance(r, dict)]
    listed_rows = [r for r in (data.get("listed") or all_rows)
                   if isinstance(r, dict) and r.get("nextListing")]

    flat = []
    for row in listed_rows:
        listing = row.get("nextListing") or {}
        flat.append({
            # Sorted on below, so the ISO value is kept here and
            # formatted at the end — sorting "08 Dec 2026" as text puts
            # April before December.
            "date": listing.get("date"),
            "cnr": row.get("cnr") or listing.get("cnr"),
            "case_no": ", ".join(str(c) for c in (listing.get("caseNumber") or []))
            or listing.get("internalCaseNo"),
            "party": listing.get("party") or " v ".join(p for p in (
                ", ".join(listing.get("petitioners") or []) or None,
                ", ".join(listing.get("respondents") or []) or None,
            ) if p),
            "type": listing.get("listType"),
            "court": listing.get("courtName") or listing.get("court"),
            "place": ", ".join(p for p in (listing.get("district"),
                                           listing.get("state")) if p) or None,
            "judge": ", ".join(str(j) for j in (listing.get("judge") or [])) or None,
            "item": listing.get("listingNo"),
            "listed_for": listing.get("listingFor"),
            "advocates": ", ".join(str(a) for a in (listing.get("advocates") or []))
            or None,
        })
    # Soonest first. These are UPCOMING dates — the one next week matters
    # more than the one in March, and the opposite order buries it.
    flat.sort(key=lambda r: str(r.get("date") or "9999"))
    for r in flat:
        r["date"] = F.human_date(r["date"])

    listed = data.get("listed_count")
    flags = []

    criminal = [r for r in flat if str(r.get("type") or "").upper() == "CRIMINAL"]
    if criminal:
        # Same reasoning as the cause-list check: a criminal listing is
        # worth separating out, and says NOTHING about who is accused.
        flags.append(F.flag(
            "warn", F.plural(len(criminal), "criminal listing"),
            # `date` is already rendered by the loop above.
            ", ".join(f"{c['case_no'] or c['cnr']} on {c['date']}"
                      for c in criminal[:4])
            + ". Listed as CRIMINAL by the court, which does not say who is "
              "accused — the vendor may be the complainant. Read the parties "
              "before this counts either way.",
        ))

    if flat:
        # THE PARTIES ARE THE POINT. These CNRs come from a fuzzy name
        # search, so a listing here may belong to a company that merely
        # resembles the vendor. The column is there to be read.
        flags.append(F.flag(
            "info", "Check the parties on each listing",
            "These cases come from the court search, which matches names "
            "loosely. A listing against a similarly-named company is not "
            "this vendor's hearing — confirm the party before it counts.",
        ))

    return F.build(
        F.SUMMARY,
        stats=[
            F.stat("Cases checked", data.get("checked")),
            F.stat("Listed for hearing", listed, tone="warn" if listed else "good"),
            F.stat("Criminal", len(criminal), tone="bad" if criminal else "good"),
        ],
        rows=F.table(
            [
                F.column("date", "Listed on", format="date"),
                F.column("case_no", "Case no", format="id"),
                F.column("party", "Parties"),
                F.column("type", "Type"),
                F.column("court", "Court"),
                F.column("place", "Where"),
                F.column("judge", "Before"),
                F.column("listed_for", "Listed for"),
                F.column("item", "Item", align="right", format="count"),
                F.column("advocates", "Advocates"),
                F.column("cnr", "CNR", format="id"),
            ],
            flat,
            total=listed,
            empty_note=(
                f"None of the {data.get('checked') or 0} cases checked has a "
                f"published listing. Courts publish cause lists only a few "
                f"days ahead, so a hearing set further out will not appear "
                f"here yet — the next hearing date on each case detail is "
                f"the longer view."
            ),
        ),
        flags=flags,
    )


def _stem(filename: str) -> str:
    """``order-1.pdf`` → ``order-1``. The extension is already the badge."""
    return filename.rsplit(".", 1)[0] if "." in filename else filename


def orders(cnr: str, fetched: list[dict], *, generated: bool = False) -> dict:
    """Order text and PDFs.

    Every order arrives as a ~50 KB base64 blob plus its markdown. Neither
    goes into the fact blob: the PDF is stored and linked, and only the first
    lines of the text travel as an excerpt.
    """
    docs = []
    for order in fetched:
        # `courtorderai` files its text as `extracted_text`, not `markdown`.
        text = (order.get("markdown") or order.get("extracted_text")
                or order.get("content") or "")
        name = str(order.get("filename") or order.get("order") or "Order")

        if order.get("pdf_base64") or order.get("href"):
            docs.append(F.document(
                name, "pdf",
                size_bytes=(len(order["pdf_base64"]) * 3 // 4)
                if order.get("pdf_base64") else order.get("bytes"),
                # Set once the PDF has been decoded out of its base64 and
                # written to the store. Without it the row named a document
                # nobody could open.
                href=order.get("href"),
            ))

        # The readable half, and the one most people actually want. The PDF
        # is a signed scan of a court order; this is the same order as text
        # a person can read without downloading anything. It gets its own
        # entry rather than riding along as an excerpt because an excerpt is
        # capped at 400 characters and a court order is not 400 characters —
        # truncating it to a paragraph with a trailing ellipsis and calling
        # that "the order" is how a finding ends up looking answered when it
        # has only been sampled.
        if text:
            # "as filed" and "read off a scan by OCR" are NOT the same
            # claim, and the difference has to survive all the way to the
            # screen. A misread digit in an amount or a misread name in a
            # party puts something in an audit report that no court wrote.
            machine_read = order.get("text_source") == "ocr"
            docs.append(F.document(
                f"{_stem(name)} — "
                + ("text read from the scan (OCR)" if machine_read
                   else "readable text"),
                "text",
                size_bytes=len(text),
                excerpt=text,
                href=order.get("text_href"),
            ))
        elif order.get("pdf_base64") or order.get("href"):
            docs.append(F.document(
                f"{_stem(name)} — no text available", "text",
                excerpt=str(order.get("ocr_note") or
                            "This order came back as a scanned PDF the "
                            "provider could not convert to text. Open the "
                            "PDF above to read it."),
            ))
    return F.build(
        F.DOCUMENT,
        fields=[F.field("CNR", cnr, format="id")],
        documents=docs,
        note=("Analysis is produced by the PROVIDER's model, not by VBC. It is "
              "a sourced finding, not registry fact." if generated else
              "Order text as filed. PDFs are stored and linked, never inlined."),
        flags=_order_flags(fetched),
    )


def _order_flags(fetched: list[dict]) -> list[dict] | None:
    """What is true of these order documents, as opposed to of the case."""
    flags = []

    scanned = [o for o in fetched if o.get("text_source") == "ocr"]
    if scanned:
        languages = sorted({str(o.get("ocr_language")) for o in scanned
                            if o.get("ocr_language")})
        flags.append(F.flag(
            "warn",
            f"{F.plural(len(scanned), 'order')} read by OCR, not as filed",
            f"{_join([_stem(str(o.get('filename') or 'order')) for o in scanned])} "
            f"came back as scanned images, so the text shown is a MACHINE'S "
            f"READING of the page"
            + (f" (detected {', '.join(languages)})" if languages else "")
            + ". OCR misreads digits and names. The PDF is the document; "
              "quote the PDF, not this, and check any figure or party name "
              "against it before it goes in a report.",
        ))

    cut = [o for o in scanned if o.get("ocr_truncated")]
    if cut:
        flags.append(F.flag(
            "warn", "Only the first pages were read",
            f"{_join([_stem(str(o.get('filename') or 'order')) for o in cut])} "
            f"ran to the page limit, so the text below stops partway through "
            f"the order. The full document is in the PDF.",
        ))

    if any(o.get("store_note") for o in fetched):
        flags.append(F.flag(
            "warn", "Some orders were not retained",
            "; ".join(sorted({str(o["store_note"]) for o in fetched
                              if o.get("store_note")}))))

    return flags or None


def causelist(data: dict, *, subject: str | None = None) -> dict:
    """Who is listed in court this week, and for what.

    The field names here were wrong and two columns rendered as dashes on
    every row. This endpoint sends `listingNo`, not `item_number`, and
    `party` — singular — not `parties`. Losing them cost the two things
    this check exists to show: WHICH case, and WHO is on each side of it.

    `court` is the registry code (`MHSO07`). `courtLabel` is the court a
    person would recognise ("Civil Court Junior Division, Pandhurpur,
    Solapur"). The label leads; the code is not worth a column of its own.
    """
    rows = [r for r in (data.get("results") or data.get("items") or [])
            if isinstance(r, dict)]

    def _party(r: dict) -> str | None:
        """The provider pre-joins this as "A Vs. B". Where it hasn't, the
        two sides are still there as lists and can be joined here."""
        if r.get("party"):
            return str(r["party"])
        left = ", ".join(str(p) for p in (r.get("petitioners") or []) if p)
        right = ", ".join(str(p) for p in (r.get("respondents") or []) if p)
        if left and right:
            return f"{left} Vs. {right}"
        return left or right or r.get("parties") or r.get("litigant")

    def _case(r: dict) -> str | None:
        numbers = r.get("caseNumber") or r.get("case_number")
        if isinstance(numbers, list):
            return ", ".join(str(n) for n in numbers if n) or None
        return str(numbers) if numbers else r.get("internalCaseNo") or None

    flags = [F.flag(
        "info", "Name matching is fuzzy",
        "This list includes any party whose name CONTAINS the search term. "
        "For a group name that returns unrelated companies. An analyst must "
        "confirm which rows are this vendor before any of it counts.",
    )] if data.get("count") else []

    # Worth stating separately. A motor-accident claim against an insurer is
    # ordinary trading; a criminal listing is not, and an auditor should not
    # have to read thirteen rows to find out one of them is.
    criminal = [r for r in rows
                if str(r.get("listType") or "").strip().upper() == "CRIMINAL"]
    if criminal:
        flags.append(F.flag(
            "warn", f"{F.plural(len(criminal), 'criminal listing')}",
            ", ".join(f"{_case(r) or r.get('cnr')} at "
                      f"{r.get('courtLabel') or r.get('court')}"
                      for r in criminal[:4])
            + ". Listed as CRIMINAL by the court, which says nothing about "
              "who is accused — the vendor may be the complainant. Read the "
              "parties before this counts either way.",
        ))

    if data.get("truncated"):
        flags.append(F.flag(
            "warn", "Results were capped",
            f"Showing the first {data.get('limit')} — there are more.",
        ))

    return F.build(
        F.TABLE,
        stats=[
            F.stat("Listings", f"{data.get('count')}"
                   f"{'+' if data.get('truncated') else ''}",
                   tone="warn" if data.get("count") else "good"),
            F.stat("Criminal", len(criminal),
                   tone="bad" if criminal else "good"),
        ] if rows else None,
        rows=F.table(
            [
                F.column("date", "Listed on", format="date"),
                F.column("court", "Court"),
                F.column("case", "Case no"),
                F.column("parties", "Parties"),
                F.column("listed", "Listed for"),
                F.column("item", "Item", align="right", format="count"),
                F.column("cnr", "CNR", format="id"),
            ],
            [
                {
                    "date": F.human_date(r.get("date") or r.get("causelist_date")),
                    "court": r.get("courtLabel") or r.get("court_name")
                    or r.get("court"),
                    "case": _case(r),
                    "parties": _party(r),
                    # Null on a third of the live rows — the court simply has
                    # not said yet. A dash there is the truth, not a gap.
                    "listed": r.get("listingFor") or r.get("purpose"),
                    "item": r.get("listingNo") or r.get("item_number")
                    or r.get("serial"),
                    "cnr": r.get("cnr"),
                }
                for r in rows
            ],
            total=data.get("count"),
            # "Nothing scheduled under this name" was accurate and was
            # read as "this vendor has no hearings" — which the court
            # search in the same run disproves, listing hearings months
            # out. A cause list is the DAILY list a court publishes a few
            # days ahead; a hearing set for next February is on no cause
            # list that exists today. Zero here is the expected answer,
            # not a finding, and the empty state has to say so.
            empty_note=(
                "Nothing matched this name on the cause lists published "
                "so far. That is NOT the same as no upcoming hearings: a "
                "cause list is one court's list for one day, published a "
                "few days ahead, so a hearing listed for next month "
                "cannot appear here yet. Courts also record the party as "
                "the clerk typed it, so a different spelling will not "
                "match. For hearings further out, use Upcoming hearings, "
                "which looks each case up by its CNR and cannot be "
                "defeated by a spelling."
            ),
        ),
        flags=flags,
    )


def legal_check(data: dict) -> dict:
    """The scored LegalCheck product, as opposed to a raw registry search."""
    confident = bool(data.get("confident"))
    flags = [] if confident else [F.flag(
        "warn", "Identity confidence below the scoring threshold",
        f"Matched at {data.get('identity_confidence')}% confidence. Matches "
        f"may belong to a similarly-named party, so this is NOT scored — a "
        f"person confirms the subject before it counts.",
    )]
    return F.build(
        F.DETAIL,
        stats=[
            F.stat("Risk band", data.get("risk_band") or "UNKNOWN",
                   tone="bad" if data.get("risk_band") in ("HIGH", "MEDIUM") else "good"),
            F.stat("Matters matched", data.get("match_count")),
            F.stat("Identity confidence", f"{data.get('identity_confidence')}%",
                   tone="good" if confident else "warn"),
        ],
        fields=[
            F.field("Scored", F.yes_no(confident),
                    tone="good" if confident else "warn"),
            F.field("Model", data.get("model")),
            F.field("Score floor applied", data.get("min_score_applied")),
        ],
        flags=flags,
    )


# =====================================================================
# Internal
# =====================================================================

def inhouse(data: dict, *, kind: str) -> dict:
    """Duplicate, related-party and conflict checks.

    The count compared against is the finding when nothing matched. "No
    duplicate" means nothing without it; "no duplicate across 0 vendors" is
    a coverage gap wearing a pass.
    """
    matches = data.get("matches") or []
    compared = data.get("compared_against") or 0
    flags = []
    if not compared:
        flags.append(F.flag(
            "warn", "Nothing was compared",
            "No records were available to compare against, so this is a "
            "coverage gap rather than a clean result.",
        ))
    return F.build(
        F.TABLE,
        stats=[
            F.stat("Compared against", compared,
                   tone="warn" if not compared else "neutral"),
            F.stat("Matches", len(matches),
                   tone="bad" if matches else "good"),
        ],
        rows=F.table(
            [
                F.column("vendor", "Record", format="id"),
                F.column("rule", "Matched on"),
                F.column("confidence", "Confidence"),
                F.column("detail", "Detail"),
            ],
            [
                {
                    "vendor": m.get("vendorId") or m.get("employee"),
                    "rule": m.get("rule"),
                    "confidence": m.get("confidence"),
                    "detail": m.get("detail"),
                }
                for m in matches
            ],
            empty_note=f"No {kind} found across {compared} records compared.",
        ),
        flags=flags,
    )


# =====================================================================
# Account & reference
# =====================================================================

def usage(data: dict) -> dict:
    wallet = data.get("wallet") or {}
    return F.build(
        F.DETAIL,
        stats=[F.stat("Wallet balance", F.paisa(wallet.get("balancePaisa")))],
        fields=[
            F.field("Spent this period", F.paisa(wallet.get("spentPaisa")), format="money"),
            F.field("Credits remaining", wallet.get("credits"), format="count"),
            F.field("Calls this period", data.get("callCount"), format="count"),
        ],
    )


def unlock_status(status: Any) -> dict:
    data = status if isinstance(status, dict) else getattr(status, "__dict__", {})
    return F.reference(
        "Whether this company is unlocked for paid reads on the provider account.",
        fields=[
            F.field("Unlocked", F.yes_no(data.get("unlocked"))),
            F.field("Expires", F.human_date(data.get("expires_at")), format="date"),
        ],
    )


def job_receipt(data: dict, *, what: str) -> dict:
    """A refresh was queued. A receipt, not a finding about the vendor."""
    return F.reference(
        f"{what} was queued with the source. Re-run the dependent check "
        f"afterwards to see refreshed data.",
        fields=[
            F.field("Status", data.get("status")),
            F.field("Message", data.get("message")),
            F.field("Estimated time", data.get("estimated_time")),
        ],
    )


def catalog(summary: str, items: list[str]) -> dict:
    """Capability lists, enum codes, court structures, available dates."""
    return F.reference(
        summary,
        fields=[F.field("Values", ", ".join(str(i) for i in items[:40])
                        + (f" … and {len(items) - 40} more" if len(items) > 40 else ""))],
    )

# =====================================================================
# Contact person — PERSONAL records (Gridlines)
# =====================================================================
#
# These five render a named individual's records, not a company's. Every
# builder therefore leads with that fact rather than burying it, and none
# of them infers anything: an address that differs from the registered
# office is shown, never flagged, because for a proprietor it is the
# ordinary case.
#
# The response shape is not yet known — the Mobile Intelligence Suite
# calls these endpoints but renders whatever arrives generically, so it
# records no field names, and this project has been wrong three times
# about what a provider's documentation says it returns. The adapter
# therefore extracts across several spellings and keeps `_raw_keys`, the
# literal top-level keys of the payload. When the first real response
# lands, `_raw_keys` says exactly what to parse, and
# `scripts/backfill_facts` rebuilds every historical row from the stored
# payload for nothing.

def _unknown_shape(data: dict) -> list[dict]:
    """A flag naming the payload's real keys, while the shape is unproven.

    Deliberately a flag and not a silent omission. A screen that shows
    three empty rows looks like a person with no records; a screen that
    says "the response carried these nine keys and this adapter reads
    none of them" looks like what it is.
    """
    keys = data.get("_raw_keys") or []
    body = {k: v for k, v in data.items() if k != "_raw_keys"}
    if any(v not in (None, "", [], {}) for v in body.values()) or not keys:
        return []
    return [F.flag(
        "warn", "Response shape not yet mapped",
        "The provider answered and this adapter read nothing from it. The "
        "payload's top-level fields were: " + ", ".join(map(str, keys)) +
        ". The full response is stored with this result — the parser can be "
        "corrected and every past result rebuilt without paying again.",
    )]


def _pan(value: Any) -> str | None:
    """A PAN, in full.

    THIS USED TO MASK, and the masking is gone deliberately.

    It wrote ``******717N`` on the grounds that ``facts`` is read by a
    client-facing screen. That has not been true since the report was
    rewritten: ``CheckFacts`` is rendered by ``Findings.tsx`` and by
    nothing else, and Findings is the internal evidence screen — the one
    that shows the provider's exact payload in a panel directly below
    this table. So the whole value was always two clicks away on the same
    screen, and the stars only cost the analyst the one thing they do
    with this field, which is read it.

    Masking a value the same page already displays in full is not a
    control; it is a thing that looks like one, and those are worse than
    nothing because they are trusted. If this data ever does need
    withholding, it has to be withheld from the PAYLOAD too, and that is
    a retention decision made in one place rather than a cosmetic one
    made in a parser.
    """
    text = str(value or "").strip().upper()
    return text or None


def _mobile(value: Any) -> str | None:
    """A phone number, in full. See ``_pan`` for why nothing is hidden.

    This one had a second job: the number is the ROW KEY of a table with
    one row per director, so a masked form had to stay distinguishable
    between people. Unmasked it simply is distinguishable, and it is also
    the value an analyst copies to run the next check against.
    """
    digits = "".join(ch for ch in str(value or "") if ch.isdigit())
    if digits:
        return digits
    text = str(value or "").strip()
    return text or None


#: Said once, next to any blob that carries a person's records.
_PERSON_NOTE = (
    "Personal data about a named individual — the holder of this number — "
    "not a company record. Shown in full, exactly as the provider "
    "returned it; the response itself is stored with this result."
)


def person_identity(data: dict) -> dict:
    """Who holds this number — name, PAN, date of birth, addresses.

    REWRITTEN against the real response, 7 Nov 2026. The first version
    read `pan`, `email` and `alternate_phone` as plain strings. The
    provider wraps every repeatable field as
    ``[{"serial_number": "1", "value": …}]``, so those lookups returned
    the whole LIST — and the PAN mask then ran over a stringified dict
    and printed rubbish where a PAN belonged.

    Addresses are a TABLE, not one flattened line. Each carries a
    `date_of_reporting`, and when an address was last seen is the part
    that matters: one reported last week and one reported two years ago
    are different facts about where somebody lives.

    EVERYTHING THE RESPONSE CARRIES IS SHOWN, in full.

    This blob used to mask the PAN, the email and the alternate numbers,
    and to drop the income band entirely, on the reasoning that `facts`
    is read by a client-facing screen. It is not: `CheckFacts` reaches
    `Findings.tsx` and nowhere else, and Findings prints the provider's
    exact payload in a panel below this table. Everything being hidden
    here was visible two clicks away on the same page, so the hiding
    bought nothing and cost the analyst the values they came to read.

    The income band is shown for the same reason, and labelled as the
    band it is. It is an individual's earnings and it says nothing about
    the vendor company — but what belongs in the CLIENT'S REPORT is
    decided by the report, which builds from the check's status and
    value and does not read this blob at all.
    """
    rows = [
        {"field": "Name", "value": data.get("name")},
        {"field": "PAN", "value": _pan(data.get("pan"))},
        {"field": "Date of birth",
         "value": F.human_date(parse_date(data.get("dob"))) or data.get("dob")},
        {"field": "Age", "value": data.get("age")},
        {"field": "Gender", "value": data.get("gender")},
        {"field": "Email", "value": _email(data.get("email"))},
        {"field": "Other numbers on this identity",
         "value": ", ".join(_mobile(p) or "" for p in
                            (data.get("alt_phones") or [])) or None},
        # The provider's own band, verbatim, named as a band so nobody
        # reads it as a figure the vendor reported.
        {"field": "Income band (reported by the source)",
         "value": str(data.get("income") or "") or None},
    ]
    extra_pans = [p for p in (data.get("all_pans") or [])
                  if p != data.get("pan")]
    if extra_pans:
        # More than one PAN against one person is worth a human look,
        # and dropping the second would hide it.
        rows.append({"field": "Other PANs",
                     "value": ", ".join(_pan(p) or "" for p in extra_pans)})

    addresses = [a for a in (data.get("addresses") or []) if a]
    address_rows = []
    for a in addresses:
        if not isinstance(a, dict):
            address_rows.append({"address": str(a), "state": None,
                                 "pincode": None, "reported": None})
            continue
        address_rows.append({
            "address": _first_value(a, ("detailed_address", "address",
                                        "full_address", "line1")),
            "state": _first_value(a, ("state", "state_code")),
            "pincode": _first_value(a, ("pincode", "pin_code", "zip")),
            "reported": F.human_date(parse_date(_first_value(
                a, ("date_of_reporting", "reported_on", "date")))),
        })

    return F.build(
        F.TABLE,
        stats=[
            F.stat("Identity returned", "Yes" if data.get("name") else "No"),
            F.stat("Addresses on record", len(address_rows)),
            F.stat("Numbers on this identity",
                   1 + len(data.get("alt_phones") or [])),
        ],
        fields=[F.field(r["field"], r["value"],
                        format="id" if r["field"].endswith("PAN")
                        or r["field"] == "Other PANs" else "text")
                for r in rows if r["value"] not in (None, "", [], {})],
        rows=F.table(
            [F.column("address", "Address"), F.column("state", "State"),
             F.column("pincode", "PIN"),
             F.column("reported", "Last reported", format="date")],
            address_rows,
            empty_note="No address was returned against this number.",
        ),
        flags=_unknown_shape(data),
        lede=_PERSON_NOTE,
    )

#: Gridlines' platform constants, as they arrive. Tidied for a report
#: that a client reads; anything not listed is title-cased, so an
#: unrecognised platform still renders sensibly rather than SHOUTING.
_PLATFORM_NAMES = {
    "TIMES_PRIME": "Times Prime", "SHAADI": "Shaadi.com",
    "AMAZON": "Amazon", "FLIPKART": "Flipkart", "SNAPDEAL": "Snapdeal",
    "HOUSING": "Housing.com", "FACEBOOK": "Facebook",
    "INSTAGRAM": "Instagram", "SKYPE": "Skype", "MICROSOFT": "Microsoft",
    "TWITTER": "X (Twitter)", "WHATSAPP": "WhatsApp",
    "JEEVANSATHI": "Jeevansathi", "TOI": "Times of India",
    "INDIANEXPRESS": "Indian Express", "GAANA": "Gaana",
    "ALTBALAJI": "ALTBalaji", "ZOHO": "Zoho", "DIGILOCKER": "DigiLocker",
    "POLICYBAZAR": "Policybazaar", "NOBROKER": "NoBroker",
    "SAMSUNG": "Samsung", "OYOROOMS": "OYO Rooms", "IRCTC": "IRCTC",
    "SWIGGY": "Swiggy", "PHONEPE": "PhonePe",
}


def _platform_name(code: Any) -> str:
    text = str(code or "").strip()
    return _PLATFORM_NAMES.get(text.upper(), text.replace("_", " ").title())


def person_footprint(data: dict) -> dict:
    """Where this number appears online, and who it is registered to.

    REWRITTEN against a real response. The first version looked for a
    list of named services under `platforms`; the provider returns
    something quite different, and the three things worth a reader's
    attention are not the platform list at all:

      - the BANK-VERIFIED NAME on the number, which says who the SIM
        belongs to independently of what the vendor told us;
      - the DIGITAL AGE — a number first seen last year, behind a
        company claiming a decade of trading, is worth a human look;
      - which platforms could NOT be checked, because four silent
        platforms among twenty-six is not the same as four absences.

    Nothing here is judged. The provider's own phone-risk score is shown
    as the provider's number and never folded into SCAN — importing
    somebody else's model under our catalog version is how a score stops
    meaning what the methodology says it means.
    """
    found = [p for p in (data.get("platforms") or []) if isinstance(p, dict)]
    present = [p for p in found if p.get("present") is True]
    absent = [p for p in found if p.get("present") is False]
    unchecked = [p for p in found if p.get("present") is None]

    rows = [
        {
            "platform": _platform_name(p.get("platform")),
            "present": ("Yes" if p.get("present") is True
                        else "No" if p.get("present") is False
                        else "Not checked"),
        }
        for p in found
    ]

    fields = [
        # FIRST, because it is the one field here that corroborates
        # identity rather than describing activity.
        F.field("Name on the number", data.get("verified_name"),
                note="As verified against bank records by the source. "
                     "Compare with the contact person named on the vendor "
                     "record — this is not our conclusion, it is theirs."),
        F.field("Digital age", data.get("digital_age")),
        F.field("Profiles the source counted", data.get("profile_count"),
                format="count"),
        F.field("Fintech accounts", data.get("fintech_count"), format="count"),
        F.field(
            "Phone risk score",
            None if data.get("risk_score") is None
            else f"{float(data['risk_score']):.3f} of 1.00",
            note="The SOURCE'S score, on their scale, shown as they sent "
                 "it. It feeds no SCAN parameter and no risk rule.",
        ),
    ]
    # WITH THE SOURCE'S CONFIDENCE. The names were listed bare, so a
    # match the source itself rated "medium" sat on the report looking
    # exactly like one it rated "high" — and on an identity check that
    # rating is most of what the row means.
    seen: dict[str, str | None] = {}
    for n in (data.get("associated_names") or []):
        if not isinstance(n, dict) or not n.get("name"):
            continue
        name = str(n["name"])
        if name == str(data.get("verified_name") or ""):
            continue
        confidence = str(n.get("confidence_score") or "").strip() or None
        seen.setdefault(name, confidence)
    if seen:
        fields.append(F.field(
            "Other names seen",
            ", ".join(f"{n} ({c} confidence)" if c else n
                      for n, c in sorted(seen.items())),
            note="Names the source associates with this subject, with the "
                 "source's own confidence rating. The rating is theirs and "
                 "they do not publish what it means — treat it as a "
                 "prompt to verify, never as a verification.",
        ))

    flags = list(_unknown_shape(data))
    if unchecked:
        # NOT a silent omission, and not folded into "No". A platform the
        # source could not reach is a gap, and the row says so rather
        # than letting it read as an absence.
        flags.append(F.flag(
            "info", f"{F.plural(len(unchecked), 'platform')} could not be checked",
            "The source returned an error for "
            + ", ".join(_platform_name(p.get("platform")) for p in unchecked)
            + ". Those are gaps, not absences — nothing is known either "
              "way about an account on them.",
        ))
    if data.get("message") and not found:
        flags.append(F.flag(
            "info", "The source returned no platform data",
            f"Its own words: “{data['message']}”. That is an "
            f"answer, not a failure — but it is not a clearance either.",
        ))

    return F.build(
        F.TABLE,
        stats=[
            F.stat("Accounts found", len(present),
                   tone="neutral"),
            F.stat("Platforms checked", len(present) + len(absent)),
            F.stat("Could not check", len(unchecked),
                   tone="warn" if unchecked else "neutral"),
        ],
        fields=[f for f in fields if f["value"] is not None],
        rows=F.table(
            [F.column("platform", "Platform"), F.column("present", "Account")],
            rows,
            empty_note="The source returned no platform list for this number.",
        ),
        flags=flags,
        lede=_PERSON_NOTE,
    )


def person_addresses(data: dict) -> dict:
    """Addresses on record against a contact number.

    KEPT THOUGH THE CHECK IS GONE. `personaddr` was removed from the
    catalog on 7 Nov 2026 — Gridlines refuses that product for this
    account — but rows already exist on the server, and
    `backfill_facts` must still be able to rebuild them. History that
    cannot be re-parsed is history that quietly rots.

    Shown, never judged. An address that differs from the registered
    office is the ordinary case for a proprietor, and a flag here would
    read as an adverse finding where there is none.
    """
    found = data.get("addresses") or []
    if isinstance(found, (dict, str)):
        found = [found]
    rows = [{"address": _flat(a)} for a in found if a not in (None, "", {})]
    return F.build(
        F.TABLE,
        stats=[F.stat("Addresses on record", len(rows))],
        rows=F.table(
            [F.column("address", "Address")],
            rows,
            empty_note="No address was returned for this number.",
        ),
        flags=_unknown_shape(data),
        lede=_PERSON_NOTE,
    )


def person_epfo(data: dict) -> dict:
    """The UAN behind a contact number."""
    rows = [
        {"field": "UAN", "value": data.get("uan")},
        {"field": "Name", "value": data.get("name")},
        {"field": "Status", "value": data.get("status")},
    ]
    return F.build(
        F.TABLE,
        stats=[F.stat("UAN found", "Yes" if data.get("uan") else "No")],
        rows=F.table(
            [F.column("field", "Field"), F.column("value", "Value")],
            [r for r in rows if r["value"] not in (None, "", [], {})],
            empty_note="No EPFO membership was returned for this number.",
        ),
        flags=_unknown_shape(data),
        lede=_PERSON_NOTE,
    )


def person_employment(data: dict) -> dict:
    """Employers and dates against a UAN.

    REWRITTEN against the real response, 7 Nov 2026. The first version
    looked for `employment_history` / `history` and read `employer_name`
    and `date_of_exit` out of it. What the provider actually returns is
    a record carrying `establishment_name`, `date_of_joining`,
    `service_period`, `member_id`, `name` and `guardian_name` — and no
    exit date at all.

    That last absence matters. The old table had a "To" column, and an
    empty one was read as "still employed" — a conclusion drawn from a
    field the provider never sends. `service_period` is what it gives
    instead, and it is shown as what it is.
    """
    rows = []
    for e in (data.get("employments") or []):
        if not isinstance(e, dict):
            rows.append({"employer": str(e), "from": None, "period": None})
            continue
        rows.append({
            "employer": _first_value(e, ("establishment_name",
                                         "employer_name", "establishment",
                                         "employer", "company_name",
                                         "company")),
            "from": F.human_date(parse_date(_first_value(
                e, ("date_of_joining", "doj", "joining_date",
                    "from_date", "from")))),
            # NOT an exit date. The provider sends a duration, and
            # printing it in a "To" column would turn "3 yrs 2 mos" into
            # a date nobody stated.
            "period": _first_value(e, ("service_period", "period",
                                       "duration")),
        })

    first = next((e for e in (data.get("employments") or [])
                  if isinstance(e, dict)), {})
    fields = [
        F.field("Name on the EPFO record",
                data.get("name") or _first_value(first, ("name",)),
                note="The name EPFO holds against this UAN. Compare it "
                     "with the person this file is about — it is the "
                     "source's record, not our conclusion."),
        F.field("Parent or guardian name",
                _first_value(first, ("guardian_name", "father_name",
                                     "fathers_name"))),
        F.field("Member ID", _first_value(first, ("member_id", "memberId")),
                format="id"),
        F.field("UAN", data.get("uan"), format="id"),
    ]

    return F.build(
        F.TABLE,
        stats=[
            F.stat("Employers on record", len(rows)),
            # NOT "currently employed". There is no exit date in this
            # response, so there is nothing from which to conclude that
            # a job is still running.
            F.stat("Most recent",
                   next((r["from"] for r in rows if r["from"]), None) or "—"),
        ],
        fields=[f for f in fields if f["value"] is not None],
        rows=F.table(
            [F.column("employer", "Employer"),
             F.column("from", "Joined", format="date"),
             F.column("period", "Service period")],
            rows,
            empty_note="No employment history was returned for this UAN.",
        ),
        flags=_unknown_shape(data),
        lede=_PERSON_NOTE,
    )

# =====================================================================
# ONE CHECK, MANY PEOPLE
# =====================================================================

#: The single-subject builder for each person check, so the one-number
#: case renders exactly as it did before this was a list.
#:
#: FOUR, not five: `personaddr` left the catalog on 7 Nov 2026 because
#: Gridlines refuses that product for this account. `person_addresses`
#: is still defined above so `backfill_facts` can rebuild the rows that
#: already exist, but nothing routes to it any more.
_PERSON_ONE = {
    "prefill": person_identity,
    "footprint": person_footprint,
    "epfomember": person_epfo,
    "emphistory": person_employment,
}

#: What the first column of the per-subject table is. `emphistory` keys
#: on a UAN; the rest key on a mobile number.
_SUBJECT_COLUMN = {"emphistory": "UAN"}


def _subject_label(check_id: str, row: dict) -> str:
    """How one subject is named in the table.

    For employment history the row carries BOTH — the UAN it was called
    with and the number that UAN was found against — and both are printed,
    because "UAN 100123456789" on its own does not tell an analyst which
    of five directors they are reading.
    """
    subject = row.get("subject")
    uan = row.get("uan")
    if check_id == "emphistory":
        if uan and subject and str(uan) != str(subject):
            return f"{uan} ({_mobile(subject)})"
        return str(uan or subject or "—")
    return str(_mobile(subject) or "—")


def _not_examined(check_id: str, failed: list[dict]) -> list[dict]:
    """One flag per subject that did not return.

    The rule this product turns on: a person who was not examined must
    never read as a person who came back clean. A failed lookup is
    therefore named here, with the provider's own error, rather than
    quietly leaving that person out of a table of four successes.
    """
    out = []
    for row in failed:
        detail = (f"This lookup did not return, so nothing is known about "
                  f"this person from this check — it is a gap, not a "
                  f"clearance. {row.get('error') or 'No reason was recorded.'}")
        # NAME THE KEYS WE COULD NOT READ. When the provider answered and
        # this adapter could not parse it, the payload is stored — and
        # its top-level keys are the entire map to fixing the parser.
        # Printing them here means the fix starts from the screen rather
        # than from a database session, and the call is never bought
        # twice to find out the same thing.
        unread = row.get("unreadable_payload")
        keys = _payload_keys(unread)
        if keys:
            detail += (" The response carried these fields: "
                       + ", ".join(keys)
                       + ". The parser can be corrected and every past "
                         "result rebuilt without paying again.")
        out.append(F.flag(
            "warn", f"Not examined: {_subject_label(check_id, row)}", detail))
    return out


def _payload_keys(payload: Any) -> list[str]:
    """The top-level field names of a response, however it is wrapped.

    Walks the one envelope this provider is known to use — ``data`` then
    the single ``*_data`` key — so the names reported are the payload's
    own and not ``["data"]``, which tells nobody anything.
    """
    node = payload
    for _ in range(3):
        if not isinstance(node, dict):
            break
        inner = node.get("data")
        if isinstance(inner, dict):
            node = inner
            continue
        nested = [v for k, v in node.items() if k.endswith("_data")]
        if len(nested) == 1 and isinstance(nested[0], (dict, list)):
            node = nested[0]
            continue
        break
    if isinstance(node, list):
        node = next((r for r in node if isinstance(r, dict)), {})
    return sorted(node) if isinstance(node, dict) else []


def _subject_rows(check_id: str, ok: list[dict]) -> tuple[list[dict], list[dict]]:
    """Columns and rows for the per-subject table.

    One row per subject for the three checks that return a single record,
    and one row per ADDRESS or EMPLOYER for the two that return lists —
    with the subject repeated down the first column. The alternative, a
    count per subject with the detail collapsed into one cell, is the
    shape that made the director profile unreadable.
    """
    first = F.column("subject", _SUBJECT_COLUMN.get(check_id, "Number"))

    if check_id == "prefill":
        cols = [first, F.column("name", "Name"),
                F.column("pan", "PAN", format="id"),
                F.column("dob", "Date of birth", format="date"),
                F.column("address", "Address")]
        rows = [{
            "subject": _subject_label(check_id, r),
            "name": (r.get("data") or {}).get("name"),
            "pan": _pan((r.get("data") or {}).get("pan")),
            "dob": (F.human_date(parse_date((r.get("data") or {}).get("dob")))
                    or (r.get("data") or {}).get("dob")),
            "address": _flat((r.get("data") or {}).get("address")),
        } for r in ok]
        return cols, rows

    if check_id == "epfomember":
        cols = [first, F.column("uan", "UAN", format="id"),
                F.column("name", "Name"), F.column("status", "Status")]
        rows = [{
            "subject": _subject_label(check_id, r),
            "uan": (r.get("data") or {}).get("uan"),
            "name": (r.get("data") or {}).get("name"),
            "status": (r.get("data") or {}).get("status"),
        } for r in ok]
        return cols, rows

    if check_id == "footprint":
        cols = [first, F.column("service", "Service"), F.column("detail", "Detail")]
        rows = []
        for r in ok:
            found = (r.get("data") or {}).get("platforms") or []
            if isinstance(found, dict):
                found = [found]
            label = _subject_label(check_id, r)
            for p in found:
                if p in (None, "", {}):
                    continue
                rows.append({"subject": label, "service": _label_of(p),
                             "detail": _flat(p)})
        return cols, rows

    if check_id == "personaddr":
        cols = [first, F.column("address", "Address")]
        rows = []
        for r in ok:
            found = (r.get("data") or {}).get("addresses") or []
            if isinstance(found, (dict, str)):
                found = [found]
            label = _subject_label(check_id, r)
            for a in found:
                if a in (None, "", {}):
                    continue
                rows.append({"subject": label, "address": _flat(a)})
        return cols, rows

    cols = [first, F.column("employer", "Employer"),
            F.column("from", "From", format="date"),
            F.column("to", "To", format="date")]
    rows = []
    for r in ok:
        label = _subject_label(check_id, r)
        for e in ((r.get("data") or {}).get("employments") or []):
            if not isinstance(e, dict):
                rows.append({"subject": label, "employer": str(e),
                             "from": None, "to": None})
                continue
            rows.append({
                "subject": label,
                "employer": _first_value(e, ("establishment_name",
                                             "employer_name", "company",
                                             "name")),
                "from": F.human_date(parse_date(_first_value(
                    e, ("date_of_joining", "doj", "from", "start_date")))),
                "to": F.human_date(parse_date(_first_value(
                    e, ("date_of_exit", "doe", "to", "end_date")))),
            })
    return cols, rows


_SUBJECT_EMPTY = {
    "prefill": "No identity was returned for any of these numbers.",
    "footprint": "No online services were returned for any of these numbers.",
    "personaddr": "No address was returned for any of these numbers.",
    "epfomember": "No EPFO membership was returned for any of these numbers.",
    "emphistory": "No employment history was returned for any of these UANs.",
}


def person_subjects(check_id: str, raw: dict) -> dict:
    """The facts for a person check run against one OR MANY subjects.

    A company with five directors is five lookups on ONE check row —
    ``raw_response`` holds
    ``{"subjects": [{"subject", "ok", "data"|"error"}], "subject_count": n}``
    — so this is the builder the runner calls for all five person checks.

    One subject delegates to the single-record builder, so the ordinary
    case renders exactly as every other check does: a Field/Value panel,
    not a one-row table. More than one gets a table keyed on the number,
    which is the only shape in which five people's records stay legible.

    An empty or unrecognised ``raw`` returns ``none()`` rather than an
    empty table: "nothing was parsed" and "nobody has any records" are
    different findings and this layer may not conflate them.
    """
    rows = raw.get("subjects") if isinstance(raw, dict) else None
    if not isinstance(rows, list) or not rows:
        return F.none("No per-subject results were stored for this check.")

    ok = [r for r in rows if isinstance(r, dict) and r.get("ok")]
    failed = [r for r in rows if isinstance(r, dict) and not r.get("ok")]
    total = int(raw.get("subject_count") or len(rows))
    flags = _not_examined(check_id, failed)

    if total <= 1 and len(ok) == 1 and check_id in _PERSON_ONE:
        out = _PERSON_ONE[check_id](ok[0].get("data") or {})
        out["fields"] = [
            F.field(_SUBJECT_COLUMN.get(check_id, "Number"),
                    _subject_label(check_id, ok[0]))
        ] + list(out.get("fields") or [])
        if flags:
            out["flags"] = list(out.get("flags") or []) + flags
        return out

    cols, table_rows = _subject_rows(check_id, ok)
    # Deduplicated: five numbers against an unmapped response shape is ONE
    # defect in this adapter, not five separate findings.
    shape_gaps = [f for r in ok for f in _unknown_shape(r.get("data") or {})]
    return F.build(
        F.TABLE,
        stats=[
            F.stat("People looked up", total),
            F.stat("Returned", len(ok),
                   tone="good" if len(ok) == total else "warn"),
            F.stat("Not examined", len(failed),
                   tone="bad" if failed else "neutral"),
        ],
        rows=F.table(cols, table_rows,
                     empty_note=_SUBJECT_EMPTY.get(
                         check_id, "Nothing was returned.")),
        flags=flags + shape_gaps[:1],
        lede=_PERSON_NOTE,
    )


def _flat(value) -> str | None:
    """A nested address or record as one readable line."""
    if value in (None, "", [], {}):
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        parts = [str(v) for v in value.values()
                 if v not in (None, "", [], {}) and not isinstance(v, (dict, list))]
        return ", ".join(parts) or None
    if isinstance(value, list):
        return "; ".join(filter(None, (_flat(v) for v in value))) or None
    return str(value)


def _label_of(value) -> str | None:
    if isinstance(value, dict):
        return _first_value(value, ("name", "platform", "service",
                                    "provider", "type"))
    return str(value) if value not in (None, "", [], {}) else None
