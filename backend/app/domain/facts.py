"""The facts layer — the renderable tier between a result line and the payload.

A check has always had two tiers: a one-line ``value``/``detail`` string, and
``raw_response``, the exact provider bytes. Nothing sat between them, so a
screen could offer a sentence or twenty kilobytes of JSON and nothing else.

``facts`` is that middle tier. It is DERIVED and DISPOSABLE — every value in
it traces to a field in the payload, and it can be thrown away and rebuilt
from ``raw_response`` at any time. That is the point: when a parse defect is
found (four have been so far), the fix is re-running the parser over stored
payloads, not re-paying the provider.

Two rules this module exists to enforce:

1. **Facts never invent.** Nothing here reads a payload. The builders take
   values a parser already extracted and put them in a shape a screen can
   render. If a parser could not find a field, ``ParseGuard`` has already
   raised and the check is UNAVAILABLE — a fact blob must never paper over
   that.
2. **Formatting happens HERE, once.** ``₹7.69 Cr``, ``02 Feb 2015`` and
   ``Yes`` are produced in Python and travel as strings. The frontend
   applies alignment and tone and nothing else. Two implementations of
   Indian number formatting, one in each language, is exactly the drift
   ``parity.test.ts`` exists to catch for the catalog.

PII: a fact blob MAY carry a PAN and a contact detail, in full. It used not
to, and the rule said so here, on the premise that ``facts`` is the tier a
client-facing screen reads.

That premise is false and the rule went with it. ``CheckFacts`` is rendered
by ``Findings.tsx`` and by nothing else — the internal evidence screen,
which prints ``raw_response`` in a panel directly below the fact blob. A
parser that masked a value the same page displayed in full was a control in
appearance only, and those are worse than none because they get trusted.

What remains true: ``facts`` is DERIVED and disposable, ``raw_response`` is
the evidence, and neither belongs in front of a client — the report builds
from a check's status and value and reads no blob at all. If this data ever
needs withholding, it is withheld from the payload too, as a retention rule
in one place, not cosmetically in a parser. See ``db/README.md``.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Iterable, Literal

#: Bumped whenever a parser's output changes meaning. Stored beside the
#: blob so a re-parse can be told apart from the original.
#:
#: "2" — 6 Nov 2026. The director-profile parser was dropping ENDED
#: directorships: `companyData` holds the roles a person currently
#: occupies, and the ones they have left live in a second block,
#: `mcaSignatoryCessationMasterHistory`, which was never read. One live
#: profile rendered as a single directorship when the payload listed
#: three. The director's name and the appointment date were being missed
#: the same way, and slashed dates were printed unparsed.
#:
#: That is a change of MEANING, not of presentation — a blob saying
#: "1 directorship" and a blob saying "3" cannot both be version 1, or
#: the version stops telling anyone anything. Rebuild historical rows
#: with `python -m scripts.backfill_facts`; it reads stored payloads and
#: costs nothing.
#:
#: "3" — 7 Nov 2026. The digital-footprint parser was written without
#: ever having seen a response from this provider, and every field it
#: looked for was wrong. `data` turned out to be a status envelope, not
#: the payload; the platform list nests two levels further in; and a
#: platform has THREE states, the third being "the source could not
#: check", which the first version had no way to express at all.
#:
#: A blob saying "0 services found" and a blob saying "8 accounts, 5
#: not checked" are not the same finding about the same person, so this
#: is a change of meaning and not of presentation. Every footprint row
#: already paid for rebuilds from its stored payload for nothing.
#: "4" — 7 Nov 2026. The employment-history parser, same story as the
#: footprint one a few hours earlier: written without a response in
#: front of it, and wrong about where the data sits AND what it
#: contains. The provider returns one record carrying
#: `establishment_name`, `date_of_joining` and `service_period` — not a
#: list under `employment_history`, and with NO exit date.
#:
#: The old table had a "To" column, and an empty cell in it read as
#: "still employed". That is a conclusion drawn from a field this
#: provider never sends, which makes it a change of meaning rather than
#: of presentation.
#: "5" — 9 Nov 2026. The person-level parsers stopped masking. PAN,
#: email and mobile were written as `******717N`, `a***@gmail.com` and
#: `9359****89` on the grounds that `facts` is the tier a client-facing
#: screen reads. It is not, and has not been since the report was
#: rewritten: `CheckFacts` is rendered by Findings.tsx alone, which
#: shows the provider's exact payload in a panel directly below the
#: table. The stars hid a value the same page was already displaying in
#: full — a control in appearance only, and those are worse than none
#: because they get trusted.
#:
#: A changed value is a change of meaning by definition: `******717N`
#: and the PAN itself are not the same string. Every row rebuilds, and
#: `scripts/backfill_facts` does it from the stored payloads with no
#: network and no credits.
#: "6" — 2 Dec 2026. Fields we already held and did not show. A client
#: read a dossier with an archive table whose only informative column
#: was missing, a company master that dropped half of what MCA sent —
#: the registrar, the registration number, the NIC activity, the second
#: line of the registered address, and `statusUnderCIRP`, which says
#: whether the company is in insolvency — a WHOIS "address" with no
#: street in it, and associated names stripped of the source's own
#: confidence rating.
#:
#: It also corrects a directors table that contradicted itself: one
#: Ceased date drawn from whichever role ended first, printed beside a
#: Still-serving count that disagreed with it. Roles are now split into
#: held and formerly held, each with its dates, and MCA's own board-seat
#: flag distinguishes directors from the company secretaries and CFOs
#: listed alongside them.
#:
#: A field that was never rendered is not a presentation change — the
#: finding a reader can draw from the row is different. Rebuild.
#: "7" — 2 Dec 2026. Case detail, and the same fault at its worst. The
#: screen reported "Hearings 8" and "Orders 5" — two numbers — and threw
#: away the thirteen rows behind them: every hearing with its date, its
#: purpose and the judges who sat, and five interim orders carrying the
#: court's own text. A matter adjourned six times without being heard
#: and a matter argued over six sittings are both "8".
#:
#: Also added: the stage of the case (`case_status` reads PENDING where
#: `stageOfCase` reads ADJOURN), the last hearing date, the bench, the
#: advocates, and counts of linked cases, caveats and notices.
#: "8" — 2 Dec 2026. Upcoming hearings read `data["results"]`, a key the
#: adapter has never returned, so its table was ALWAYS empty and always
#: said "None of the matched cases are currently listed." On a live run
#: that sentence printed while three criminal listings sat in the
#: payload. Every field it then tried to read is nested inside
#: `nextListing`, so even against the right key it would have produced a
#: column of blanks. Parties, case number, court, judge, listing item,
#: advocates and list type now all appear.
PARSER_VERSION = "8"

Shape = Literal["detail", "summary", "table", "document", "reference", "none"]

DETAIL: Shape = "detail"
SUMMARY: Shape = "summary"
TABLE: Shape = "table"
DOCUMENT: Shape = "document"
REFERENCE: Shape = "reference"
NONE: Shape = "none"

Tone = Literal["neutral", "good", "warn", "bad"]
Level = Literal["info", "warn", "bad"]
Format = Literal["text", "date", "money", "count", "url", "id", "bool"]

_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
           "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


# =====================================================================
# Formatters
# =====================================================================

def human_date(value: Any) -> str | None:
    """``2015-02-02`` → ``02 Feb 2015``. Anything unparseable passes through.

    Providers send five different date formats between them and the parsers
    normalise to ISO. This is the last step: ISO is unambiguous but nobody
    reads a report in it.
    """
    if value in (None, ""):
        return None
    if isinstance(value, (date, datetime)):
        d = value.date() if isinstance(value, datetime) else value
        return f"{d.day:02d} {_MONTHS[d.month - 1]} {d.year}"
    text = str(value).strip()
    try:
        d = date.fromisoformat(text[:10])
    except ValueError:
        return text
    return f"{d.day:02d} {_MONTHS[d.month - 1]} {d.year}"


def tax_period(value: Any) -> str | None:
    """GSTN's ``ret_prd`` → a month a reader recognises: ``062024`` → ``Jun 2024``.

    GSTN sends the tax period as MMYYYY with no separator, and it reached
    the report exactly like that — a column of ``062024``, ``092024``,
    ``122024`` for a client to decode in their head.

    Rendered as ``Jun 2024`` rather than ``06/2024`` on purpose. A slashed
    pair of numbers reads as a date to some people and is ambiguous to the
    rest: ``06/2024`` invites "6 April?" from anyone used to day-first,
    which is everyone this report is written for. A named month cannot be
    misread, and it matches `human_date` above, so the two date-ish columns
    on the same table speak the same language.

    Anything that is not six digits passes through untouched, for the same
    reason `human_date` does: a provider that changes shape should show the
    reader what it actually sent, not a blank or a guess.
    """
    if value in (None, ""):
        return None
    text = str(value).strip()
    if len(text) != 6 or not text.isdigit():
        return text
    month, year = int(text[:2]), int(text[2:])
    if not 1 <= month <= 12:
        return text
    return f"{_MONTHS[month - 1]} {year}"


def crore(rupees: Any) -> str | None:
    """Rupees → ``₹7.69 Cr``. For MCA capital and charge amounts.

    NOT for ``cost_paisa`` — that is paisa and goes through ``paisa()``.
    Mixing the two is a factor-of-100 error in a money figure on a report,
    so they are deliberately two functions with unmistakable names.
    """
    if rupees in (None, ""):
        return None
    try:
        n = float(rupees)
    except (TypeError, ValueError):
        return str(rupees)
    if abs(n) >= 10_000_000:
        return f"₹{n / 10_000_000:,.2f} Cr"
    if abs(n) >= 100_000:
        return f"₹{n / 100_000:,.2f} L"
    return f"₹{n:,.0f}"


def paisa(value: Any) -> str | None:
    """Integer paisa → ``₹1,234.56``. Money is never a float in this system."""
    if value in (None, ""):
        return None
    try:
        return f"₹{int(value) / 100:,.2f}"
    except (TypeError, ValueError):
        return str(value)


def yes_no(value: Any) -> str | None:
    """A real tri-state. ``None`` stays ``None`` — 'the provider said nothing'
    is a different fact from 'no', and collapsing them is how an unexamined
    field starts reading as a clean one."""
    if value is None:
        return None
    return "Yes" if value else "No"


def plural(n: int, singular: str, many: str | None = None) -> str:
    return f"{n} {singular if n == 1 else (many or singular + 's')}"


# =====================================================================
# Builders
# =====================================================================

def field(
    label: str, value: Any, *,
    format: Format = "text", tone: Tone | None = None, note: str | None = None,
) -> dict:
    """One labelled value.

    ``value`` of ``None`` is preserved rather than dropped: the screen renders
    it as "not returned", which is information. A field that silently
    disappears when the provider omits it makes a partial response look
    complete.
    """
    out: dict[str, Any] = {
        "label": label,
        "value": None if value in (None, "") else str(value),
        "format": format,
    }
    if tone:
        out["tone"] = tone
    if note:
        out["note"] = note
    return out


def stat(label: str, value: Any, *, tone: Tone = "neutral") -> dict:
    """One headline number, for the tile row at the top of a result."""
    return {"label": label, "value": "—" if value in (None, "") else str(value), "tone": tone}


def column(key: str, label: str, *, align: str = "left", format: Format = "text") -> dict:
    return {"key": key, "label": label, "align": align, "format": format}


def table(
    columns: list[dict], rows: list[dict], *,
    total: int | None = None, empty_note: str | None = None,
) -> dict:
    """Repeating rows.

    ``total`` is the provider's count, which may exceed ``len(rows)`` — 3209
    filings arrive 50 at a time. The screen says "50 of 3209" rather than
    implying it is showing everything.

    ``empty_note`` says what an empty table means AT THIS CHECK. "No charges
    registered" and "the search returned nothing" are different findings and
    a shared "No rows" would erase the difference.
    """
    shown = len(rows)
    n = shown if total is None else int(total)
    return {
        "columns": columns,
        "rows": rows,
        "totalRows": n,
        "truncated": n > shown,
        **({"emptyNote": empty_note} if empty_note else {}),
    }


def document(
    title: str, kind: str, *,
    size_bytes: int | None = None, href: str | None = None, excerpt: str | None = None,
) -> dict:
    """A file or a long text.

    ``href`` is served from our storage. A base64 blob NEVER goes inline into
    a fact blob — an order PDF is ~50 KB of base64 each and would land in the
    browser as unreadable text inside an already-large response.
    """
    out: dict[str, Any] = {"title": title, "kind": kind}
    if size_bytes is not None:
        out["sizeBytes"] = int(size_bytes)
    if href:
        out["href"] = href
    if excerpt:
        # The cap is the point: a fact blob is loaded with every findings
        # page, and a court order is pages long. The FULL text lives behind
        # `href` as its own stored document.
        out["excerpt"] = excerpt[:400]
        # Stated rather than guessed at by the renderer, which previously
        # appended an ellipsis to every excerpt — including the short ones
        # that were complete, so a one-line note read as a truncation.
        if len(excerpt) > 400:
            out["excerptTruncated"] = True
    return out


def flag(level: Level, label: str, detail: str) -> dict:
    """Something true of the RESPONSE, not of the vendor.

    A mismatch, a staleness, an internal contradiction. Flags never change
    ``status`` — a parser does not get to decide that a vendor is adverse
    because a certificate expired. They surface the problem next to the
    result so a person decides, which is the whole difference between an
    audit tool and a scoreboard.
    """
    return {"level": level, "label": label, "detail": detail}


def build(
    shape: Shape, *,
    stats: Iterable[dict] | None = None,
    fields: Iterable[dict] | None = None,
    rows: dict | None = None,
    documents: Iterable[dict] | None = None,
    flags: Iterable[dict] | None = None,
    derived_from: str | None = None,
    lede: str | None = None,
    note: str | None = None,
) -> dict:
    """Assemble the envelope. Empty sections are omitted, not sent as ``[]``.

    ``derived_from`` names another check when this one made no call of its
    own — the directors list is read out of the company master payload. The
    screen then says where the evidence is instead of showing a "no payload
    stored" placeholder, which would be true of this row and misleading
    about the finding.

    ``lede`` and ``note`` are both standing prose about the result, and the
    difference between them is WHERE THEY RENDER. A ``note`` is a footnote
    under the data. A ``lede`` is printed above it, and exists for the one
    case where that distinction is not cosmetic: the person-level checks
    return a named individual's PAN, date of birth and home address, and
    "this is personal data about a person, not a company record" has to be
    read BEFORE the table, not after it.
    """
    out: dict[str, Any] = {"shape": shape, "parserVersion": PARSER_VERSION}
    if stats:
        out["stats"] = list(stats)
    if fields:
        out["fields"] = list(fields)
    if rows:
        out["table"] = rows
    if documents:
        out["documents"] = list(documents)
    if flags:
        out["flags"] = list(flags)
    if derived_from:
        out["derivedFrom"] = derived_from
    if lede:
        out["lede"] = lede
    if note:
        out["note"] = note
    return out


def reference(summary: str, fields: Iterable[dict] | None = None) -> dict:
    """Operational metadata — a capability list, an enum catalog, a job receipt.

    Ten of the 47 checks are plumbing. They are real calls with real
    responses, but they say nothing about the vendor, and rendering them
    among the findings puts a list of sortable field names in front of a
    client with no explanation of why it is in their report. This shape
    tells the screen to file them under Operational instead.
    """
    return build(REFERENCE, fields=fields, note=summary)


def none(reason: str | None = None) -> dict:
    """No facts were parsed. The screen falls back to the status line alone."""
    return build(NONE, note=reason)