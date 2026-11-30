"""FinAGG GSP adapter — GST, via the two consent-free Common APIs.

WHY ONLY TWO ENDPOINTS
----------------------
FinAGG exposes thirteen endpoints across three sections. Eleven of them —
every Taxpayer API and both File Download calls — sit behind
``POST /taxpayerapi/{v}/authenticate``, which authenticates AS THE TAXPAYER
using an OTP sent to their registered mobile number.

That is unusable here, and not for a technical reason. VBC assesses a third
party who has not consented to the audit and will not be forwarding anyone
an OTP. An integration that depends on the subject's cooperation is not due
diligence. So the OTP-gated endpoints are deliberately NOT implemented —
not stubbed, not commented out, absent — and this module carries no auth
token, no ``app_key`` encryption and no session state.

What remains is enough:

  ``GET /fin-v1/commonapi/v1.3/search?action=TP``              → C1, C3, C4, C5
  ``GET /fin-v1/commonapi/v1.0/returns?action=RETTRACK&type=`` → C2

Two calls, no consent, the whole Compliance pillar.

THE TWO ENDPOINTS ARE ON DIFFERENT VERSIONS
-------------------------------------------
Read that pair of URLs again: **v1.3 for search, v1.0 for returns.** That
is not a typo and it is the single most expensive fact in this module.

`fin-v1`, `v1.3` and `action=TP` were supplied by FinAGG support on
2026-09-09 and confirmed with a 200. Returns was then left on `v1.3` for
two months on the reasonable assumption that two endpoints sharing a path
prefix share a version. They do not.

On `v1.3`, returns answered EVERY request — `action=RETTRACK`, `action=TP`,
and no action at all — with HTTP 500 and a bare ``{"status_cd": "0"}``,
17 bytes, identical to the byte. Three structurally different requests, one
response. What eventually broke the deadlock was not another guess at the
action but the response HEADERS: the failure came back in under a second
with no ``x-amzn-ErrorType``, while the working search took ~17 seconds.
A call that fails faster than the network round trip never left their
service. That ruled out GSTN, the GSTIN and the year in one observation.

TWO FAULTS AT ONCE, WHICH IS WHY SWEEPING ONE VARIABLE NEVER HELPED
--------------------------------------------------------------------
FinAGG support pointed at GSTN's own portal page for "View and Track
Returns", which documents BOTH corrections together:

    GET https://<domain>/commonapi/v1.0/returns
    URL Parameters:  gstin={}&fy={}&type={}
    API Action:      RETTRACK

`RETTRACK` had been right all along. Wrong were the version AND a third
parameter, ``type``, that no FinAGG document mentions and we had never
sent. Each alone produced the same opaque 500, so every sweep that varied
one while holding the other wrong came back uniformly negative — which
reads as evidence that the varied thing is not the problem. It was not;
both were. Worth remembering the shape of that trap.

``type`` MUST BE PRESENT AND EMPTY
-----------------------------------
Empty returns every form; `R1` and `R3B` filter to one. ``type=ALL`` is NOT
a GSTN value: it comes back ``RET13510 No Record found for the provided
Inputs`` — the SAME response a vendor who has genuinely filed nothing
produces. A plausible-looking wrong default here would have printed an
adverse compliance finding about a compliant vendor, and nothing in the
response would have flagged it. It is a setting, and the comment in
`config.py` says why it must stay empty.

Note the asymmetry, which is GSTN's and not ours: the REQUEST filter uses
`R1`/`R3B`, the RESPONSE reports `rtntype` as `GSTR1`/`GSTR3B`. Do not
"align" them.

THE ENVELOPE
------------
The GSTN body arrives BASE64-ENCODED as a string::

    {"status_cd": "1", "data": "<base64 JSON>", "rek": "", "hmac": ""}

``rek``/``hmac`` are GSTN's encryption fields and are empty on these two
consent-free endpoints. ``_decode_envelope`` handles this and RAISES on
anything it cannot read, rather than returning an empty dict — ParseGuard
only trips when raw has content and parsed does not, so an empty dict would
pass straight through it and be reported as a vendor with no registration.

FIELD NAMES
-----------
Verified against a live 200 on 2026-09-09: ``sts``, ``dty``, ``ctb``,
``lgnm``, ``tradeNam``, ``rgdt`` (day-first), ``cxdt``, ``stj``, ``ctj``
and the nested ``pradr.addr`` all match the standard GSTN contract. The
response also carries ``nba`` (nature of business as a real array, preferred
over splitting ``pradr.ntr``), ``adadr`` (additional places of business),
``einvoiceStatus`` and ``lstupdt``.

Returns, verified against a live 200 on 2026-11-30. The container is
``EFiledlist``; each row carries ``rtntype`` (`GSTR1`/`GSTR3B`), ``ret_prd``
(MMYYYY), ``dof``, ``arn``, ``status`` (`Filed`), ``mof`` (`ONLINE`) and
``valid``.

TWO TRAPS IN THOSE ROWS
-----------------------
``dof`` is **DD-MM-YYYY with HYPHENS** — `30-01-2025` is the 30th of
January. Search's ``rgdt`` is DD/MM/YYYY with SLASHES. `_iso` used to read
any hyphen as "already ISO" and pass the string through untouched, so a
filing date arrived as `30-01-2025`: a string that looks like ISO, sorts
like ISO, and means the year 30. Nothing downstream could have caught it.

``valid`` is NOT always present — one row in the live sample omits it
entirely while still reporting ``status: "Filed"``. So its absence means
the field was not sent, never that the filing is invalid.

Anything this adapter cannot read becomes ``unavailable`` with the payload
attached, never a clean-looking empty result. That is the same inversion the
rest of this package uses: an adapter that reads nothing out of a non-empty
payload is assumed to be out of date, not to have found nothing.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import re
from datetime import date, datetime, timezone

from app.config import Settings
from app.providers.base import (
    HttpProvider,
    NotConfigured,
    ParseGuard,
    ProviderParseGap,
    Spend,
    dig,
    is_blank,
    unread_keys_matching,
)

logger = logging.getLogger(__name__)

#: Fallback actions, used only when the settings carry none. BOTH are now
#: confirmed against a 200 — search 2026-09-09, returns 2026-11-30.
#:
#: The GSTN contract's `SEARCHGSTIN` was wrong and FinAGG uses `TP`, which
#: is why `ACTION_RETURNS` was distrusted for two months. That distrust was
#: misplaced: `RETTRACK` was correct from the start. The faults were the
#: GSP version and a missing `type` parameter — see the module header.
ACTION_SEARCH = "TP"
ACTION_RETURNS = "RETTRACK"

#: A GSTIN is 15 characters: 2 state code, 10 PAN, 1 entity, 1 Z, 1 check.
GSTIN_RE = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][0-9A-Z]Z[0-9A-Z]$")

#: The Indian financial year as GSTN wants it: ``2024-25``, April to March.
#:
#: CHECKED HERE FOR THE SAME REASON THE GSTIN IS. A malformed year is not
#: refused with a useful message — it comes back as the same bare
#: ``{"status_cd": "0"}`` that a wrong path or action produces, so
#: ``2024-2025`` and an unconfirmed action value look identical from the
#: outside. One is a typo an analyst fixes in the form in two seconds; the
#: other needs FinAGG support. Separating them BEFORE the call is the
#: whole value of validating here, and `search_gstin` has always done it
#: for its own input while this call sent the year unchecked.
FY_RE = re.compile(r"^(20[0-9]{2})-([0-9]{2})$")

#: GSTN registration status values, lowercased for comparison.
STATUS_ACTIVE = "active"
STATUS_SUSPENDED = "suspended"
STATUS_CANCELLED = "cancelled"

#: ``pradr.addr.ntr`` — nature of business at the principal place. Its
#: presence is the only commercial-vs-residential signal GSTN offers, and
#: it is a weak one. When it is absent or unrecognised, C5 is left UNSET
#: for an analyst rather than guessed at.
COMMERCIAL_MARKERS = (
    "office", "factory", "manufactur", "warehouse", "depot", "godown",
    "retail", "wholesale", "shop", "showroom", "supplier", "service",
    "export", "import", "works", "leasing", "recipient",
)


class FinaggProvider(HttpProvider):
    """The two GST endpoints that need no taxpayer consent."""

    name = "finagg"

    def __init__(self, settings: Settings | None = None, client=None,
                 spend: Spend | None = None):
        super().__init__(settings, client)
        self.spend = spend or Spend()

    # -----------------------------------------------------------------

    def _require_key(self) -> None:
        if not self.settings.finagg_configured:
            raise NotConfigured(
                "FinAGG GSP has no API key configured. Set VBC_FINAGG_API_KEY. "
                "Until then GST checks report not_configured — which is not the "
                "same as a vendor having no GST registration."
            )

    def _gsp_version(self, which: str) -> str:
        """The GSP version for ONE endpoint.

        Search and returns are on different versions — `v1.3` and `v1.0`.
        A single shared setting cannot express that, and whichever value it
        held would break the other call. See the module header.
        """
        if which == "returns":
            configured = (self.settings.finagg_returns_gsp_version or "").strip()
            if configured:
                return configured
        return self.settings.finagg_gsp_version

    def _url(self, path: str) -> str:
        return (
            f"{self.settings.finagg_base_url.rstrip('/')}"
            f"/{self.settings.finagg_version}/commonapi"
            f"/{self._gsp_version(path)}/{path}"
        )

    def _headers(self) -> dict:
        return {"x-api-key": self.settings.finagg_api_key}

    def _action(self, which: str) -> str:
        """Endpoint action, from settings, falling back to the constants."""
        configured = getattr(self.settings, f"finagg_{which}_action", "") or ""
        if configured.strip():
            return configured.strip()
        return ACTION_SEARCH if which == "search" else ACTION_RETURNS

    # -----------------------------------------------------------------
    # C1, C3, C4, C5
    # -----------------------------------------------------------------

    def search_gstin(self, gstin: str) -> dict:
        """Registration status, taxpayer type, constitution, address.

        One call, four Compliance parameters. Needs no consent because
        GSTN publishes this data — it is the same record the public GST
        portal search returns.
        """
        self._require_key()
        gstin = (gstin or "").strip().upper()
        if not GSTIN_RE.match(gstin):
            raise ValueError(
                f"'{gstin}' is not a valid GSTIN. Expected 15 characters: "
                f"2-digit state code, PAN, entity number, Z, check digit."
            )

        response = self.request(
            "GET",
            self._url("search"),
            headers=self._headers(),
            params={"action": self._action("search"), "gstin": gstin},
        )
        self.spend.record("finagg.search", paisa=self.settings.finagg_search_paisa)

        payload = response.payload or {}
        data = _decode_envelope(payload)

        status_raw = _first(data, "sts", "status", "gstinStatus")
        taxpayer_type = _first(data, "dty", "taxpayerType", "dealerType")
        address_block = _first(data, "pradr", "principalAddress") or {}
        additional = _additional_places(data)

        guard = ParseGuard("finagg.search")
        guard.expect(
            "registration status", raw=data, parsed=status_raw,
            hint="sts · feeds C1 and C4, and both GST risk rules",
        )
        guard.expect_any(
            "legal name", raw=data,
            parsed=[_first(data, "lgnm", "legalName"),
                    _first(data, "tradeNam", "tradeName")],
            hint="lgnm / tradeNam · identity match against the vendor record",
        )
        guard.raise_if_gaps(payload=payload)

        status = str(status_raw or "").strip().lower()
        address = _flatten_address(address_block)

        return {
            "gstin": gstin,
            "status": status_raw,
            "is_active": status == STATUS_ACTIVE,
            "is_suspended": status == STATUS_SUSPENDED,
            "is_cancelled": status == STATUS_CANCELLED,
            "taxpayer_type": taxpayer_type,
            "is_composition": "compos" in str(taxpayer_type or "").lower(),
            "legal_name": _first(data, "lgnm", "legalName"),
            "trade_name": _first(data, "tradeNam", "tradeName"),
            "constitution": _first(data, "ctb", "constitutionOfBusiness"),
            "registered_on": _iso(_first(data, "rgdt", "registrationDate")),
            "cancelled_on": _iso(_first(data, "cxdt", "cancellationDate")),
            "nature_of_business": _nature(address_block, data),
            "premises_kind": _premises_kind(address_block, data),
            "address": address,
            "state_jurisdiction": _first(data, "stj", "stateJurisdiction"),
            "centre_jurisdiction": _first(data, "ctj", "centreJurisdiction"),
            "state_jurisdiction_code": _first(data, "stjCd"),
            "centre_jurisdiction_code": _first(data, "ctjCd"),
            # Additional places of business. A vendor with warehouses or
            # depots beyond its registered office is materially different
            # from one operating out of a single address, and `pradr` alone
            # does not show that. Recorded as evidence; nothing infers a
            # rating from it yet.
            "additional_places": additional,
            "additional_place_count": len(additional),
            # e-invoicing is mandatory above a turnover threshold, so "Yes"
            # is a scale signal — but the threshold has moved repeatedly and
            # the flag alone does not fix a turnover band. Recorded, not scored.
            "einvoice_status": _first(data, "einvoiceStatus"),
            "record_last_updated": _iso(_first(data, "lstupdt")),
        }

    # -----------------------------------------------------------------
    # C2
    # -----------------------------------------------------------------

    def returns_metadata(self, gstin: str, *, fy: str | None = None) -> dict:
        """Which returns were filed, for which periods, and when.

        This is the public filing-status track — no consent, no OTP. It
        carries filing dates but no invoice data, which is exactly the
        depth C2 needs and no more.
        """
        self._require_key()
        gstin = (gstin or "").strip().upper()
        if not GSTIN_RE.match(gstin):
            # The same message `search_gstin` gives. This read "'X' is not
            # a valid GSTIN." and stopped there, so the analyst learned
            # that it was wrong but not what right looks like.
            raise ValueError(
                f"'{gstin}' is not a valid GSTIN. Expected 15 characters: "
                f"2-digit state code, PAN, entity number, Z, check digit."
            )

        # Whether the year was chosen by the caller or derived here decides
        # if the prior-year fallback below is allowed to fire.
        caller_supplied_fy = bool(fy)
        fy = (fy or _current_fy()).strip()
        _check_fy(fy)

        payload, data, rows = self._fetch_returns(gstin, fy)

        # An empty current year early in the financial year is not a default
        # — nothing is due yet. Without this, every compliant vendor checked
        # in April or May scores C2 red on the strength of a year that has
        # barely started. Only fires for a year we derived ourselves: a
        # caller who named a year gets an answer about that year.
        fallback_fy = None
        if not rows and not caller_supplied_fy and _early_in_fy():
            fallback_fy = _previous_fy(fy)
            payload, data, rows = self._fetch_returns(gstin, fallback_fy)
            if rows:
                fy = fallback_fy

        # NOT "no rows parsed". A GSTIN that has filed NOTHING produces an
        # empty list under a key that is present and perfectly understood,
        # and voiding the check over it buried the most adverse fact this
        # endpoint can report — a non-filing vendor — behind "Response not
        # understood", which reads as our defect rather than their default.
        #
        # The list ARRIVING, empty or not, is what proves the adapter still
        # understands the shape. A payload with no returns key at all, but
        # something else that names returns, is the rename worth catching.
        guard = ParseGuard("finagg.returns")
        if not _returns_key_present(data):
            renamed = sorted(set(
                unread_keys_matching(data, "filed", _RETURNS_KEYS)
                + unread_keys_matching(data, "return", _RETURNS_KEYS)
            ))
            guard.expect(
                "filed returns", raw=renamed or data, parsed=rows,
                hint=(f"the payload carries {', '.join(renamed)}, which this "
                      f"adapter does not read"
                      if renamed else
                      f"no returns list under any of {sorted(_RETURNS_KEYS)} "
                      f"· feeds C2 filing status"),
            )
        guard.raise_if_gaps(payload=payload)

        filings = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            period = _first(row, "ret_prd", "retPrd", "taxp", "period")
            filings.append({
                "return_type": _first(row, "rtntype", "returnType", "ret_type"),
                "period": period,
                "filed_on": _iso(_first(row, "dof", "dateOfFiling", "filedDate")),
                "arn": _first(row, "arn"),
                "status": _first(row, "status", "sts"),
                "mode": _first(row, "mof", "modeOfFiling"),
            })

        filings.sort(key=lambda f: _period_key(f["period"]), reverse=True)
        latest = filings[0] if filings else None
        months_since = _months_since(latest["period"]) if latest else None

        return {
            "gstin": gstin,
            "financial_year": fy,
            "filings": filings,
            "filing_count": len(filings),
            "latest_period": latest["period"] if latest else None,
            "latest_filed_on": latest["filed_on"] if latest else None,
            "months_since_last_filing": months_since,
            "return_types": sorted({
                f["return_type"] for f in filings if f["return_type"]
            }),
            # True when the current financial year was empty this early in
            # April–June and the prior year answered instead. C2 needs to
            # know: "no filings yet this year" and "no filings last year"
            # are not the same finding.
            "fell_back_to_prior_fy": fy == fallback_fy and fallback_fy is not None,
        }

    def _fetch_returns(self, gstin: str, fy: str):
        """One returns call. Returns ``(payload, decoded, rows)``."""
        response = self.request(
            "GET",
            self._url("returns"),
            headers=self._headers(),
            params={
                "action": self._action("returns"),
                "gstin": gstin,
                "fy": fy,
                # PRESENT AND EMPTY ON PURPOSE. Empty means every return
                # type; `ALL` is not a GSTN value and answers RET13510
                # "No Record found", which is the same response a vendor
                # who filed nothing produces. See config.finagg_returns_type.
                "type": (self.settings.finagg_returns_type or "").strip(),
            },
        )
        self.spend.record("finagg.returns",
                          paisa=self.settings.finagg_returns_paisa)
        payload = response.payload or {}
        data = _decode_envelope(payload)
        return payload, data, _return_rows(data)


# ---------------------------------------------------------------------
# Payload helpers
# ---------------------------------------------------------------------


def _decode_envelope(payload):
    """Unwrap FinAGG's envelope, whose ``data`` is a base64 STRING.

    The real shape, confirmed against a 200 on 2026-09-09::

        {"status_cd": "1", "data": "<base64 JSON>", "rek": "", "hmac": ""}

    ``status_cd`` is "1" on success and "0" on failure. ``rek`` and ``hmac``
    are GSTN's encryption fields and arrive EMPTY on these two consent-free
    endpoints — if they are ever populated the body is encrypted and this
    plain decode does not apply, which is why a populated ``rek`` is treated
    as unreadable rather than parsed anyway.

    Every failure path returns ``{}`` on purpose. ParseGuard then reports
    ``unavailable`` with the payload attached, which is the inversion the
    rest of this package uses: an adapter that reads nothing out of a
    non-empty payload is assumed to be out of date, not to have found
    nothing. Returning a half-decoded dict would put a clean-looking empty
    result in front of an analyst instead.
    """
    if not isinstance(payload, dict):
        return {}

    def _unreadable(reason: str):
        # NOT `return {}`. ParseGuard only trips when raw HAS content and
        # parsed does not, so an empty dict would sail through it and be
        # reported as a vendor with no GST registration. A body we could
        # not read has to raise here, with the payload attached, or the
        # whole guard doctrine has a hole in it exactly where the provider
        # changes shape.
        raise ProviderParseGap(
            f"finagg: {reason}. The response is stored with this result — "
            f"open it and send it to whoever maintains the adapter.",
            payload=payload,
        )

    status = str(payload.get("status_cd", "")).strip()

    # GSTN's OWN error, which only started arriving once the returns call
    # reached GSTN at all (2026-11-30). Before that every failure was the
    # bare body handled below, so this branch had nothing to catch.
    error = payload.get("error")
    if status and status != "1" and isinstance(error, dict):
        code = str(error.get("error_cd") or "").strip()
        message = str(error.get("message") or "").strip()

        # RET13510 IS NOT "THIS VENDOR FILED NOTHING".
        #
        # GSTN says the same thing for a vendor with no filings, a year it
        # holds no data for, and a `type` filter that matches nothing — we
        # produced it ourselves with `type=ALL`. Reading it as a compliance
        # failure would print the most adverse finding C2 can make, about a
        # vendor who may be fully compliant, with nothing in the response
        # to contradict it. It stays UNAVAILABLE with GSTN's words shown.
        if code.upper() == "RET13510":
            _unreadable(
                f"GSTN returned {code} {message!r} — no rows for this GSTIN, "
                f"financial year and type together. This is NOT evidence the "
                f"vendor filed nothing: the identical response comes back for "
                f"a year GSTN holds no data for and for a type filter that "
                f"matches nothing. Check the year, and check that "
                f"VBC_FINAGG_RETURNS_TYPE is EMPTY — any other value filters "
                f"and can empty a perfectly compliant result"
            )

        _unreadable(
            f"GSTN returned {code or 'an error'} {message!r}. This came from "
            f"GSTN rather than from the adapter, so the request shape was "
            f"accepted and the inputs were not — read the message above "
            f"before changing any setting"
        )

    if status and status != "1":
        # NAME THE LIKELY CAUSE. This said only "provider reported
        # status_cd='0'", which is the provider's words and tells the
        # reader nothing they can act on.
        #
        # The module header already records what this body means, learned
        # the hard way on 2026-09-09: a bare status_cd 0 with no error
        # object means the PATH or ACTION is wrong, not the GSTIN. It is
        # byte-identical for a valid and a malformed GSTIN, so the one
        # reading an analyst naturally reaches for is the one it is not.
        #
        # That knowledge sat in a docstring nobody reads at 3pm with a
        # client waiting. It belongs in the error.
        _unreadable(
            f"provider reported status_cd={status!r} with NO error object. "
            f"That empty body means the request never reached GSTN — the "
            f"PATH, VERSION or ACTION is wrong, not the GSTIN, and not the "
            f"year. The same 17-byte body comes back for a valid and an "
            f"invalid GSTIN alike. Known-good on 2026-11-30: search is "
            f"commonapi/v1.3 action=TP, returns is commonapi/v1.0 "
            f"action=RETTRACK with type present and EMPTY. The two "
            f"endpoints are on DIFFERENT versions. All of it is settings "
            f"(VBC_FINAGG_GSP_VERSION, VBC_FINAGG_RETURNS_GSP_VERSION, "
            f"VBC_FINAGG_SEARCH_ACTION, VBC_FINAGG_RETURNS_ACTION, "
            f"VBC_FINAGG_RETURNS_TYPE) so a correction is an .env change and "
            f"a restart, not a deploy. Compare response times before "
            f"guessing: a failure in under a second never left their "
            f"service, while a real GSTN round trip takes ~17 seconds"
        )

    if not is_blank(payload.get("rek")) or not is_blank(payload.get("hmac")):
        _unreadable("response carries rek/hmac, so the body is encrypted "
                    "and this adapter's plain base64 decode does not apply")

    blob = payload.get("data")
    if isinstance(blob, str) and blob.strip():
        try:
            # "===" is harmless when the string is already padded and fixes
            # it when the provider strips padding.
            raw = base64.b64decode(blob + "===")
            decoded = json.loads(raw.decode("utf-8"))
        except (ValueError, TypeError, binascii.Error, UnicodeDecodeError):
            _unreadable("`data` could not be base64/JSON decoded")
        if not isinstance(decoded, dict):
            _unreadable("`data` decoded to something other than an object")
        return _unwrap(decoded)

    # No `data` key at all — an older or different envelope. Fall back to
    # the dict-nesting logic rather than failing outright.
    return _unwrap(payload)


def _unwrap(payload):
    """Return the taxpayer object, whatever envelope it arrived in.

    GSPs wrap the GSTN body inconsistently — sometimes bare, sometimes
    under ``data``, sometimes double-wrapped. Trying each is cheaper than
    depending on documentation that does not describe the response at all.
    """
    if not isinstance(payload, dict):
        return {}
    for key in ("data", "result", "response", "taxpayerDetails"):
        inner = payload.get(key)
        if isinstance(inner, dict) and inner:
            # One more level: {"data": {"data": {...}}} happens.
            for nested in ("data", "result"):
                deeper = inner.get(nested)
                if isinstance(deeper, dict) and deeper:
                    return deeper
            return inner
    return payload


def _first(source, *keys, default=None):
    """First key present and non-blank. Case variations are common."""
    if not isinstance(source, dict):
        return default
    for key in keys:
        if key in source and not is_blank(source[key]):
            return source[key]
        # GSPs vary the casing of the same GSTN field.
        for actual, value in source.items():
            if actual.lower() == key.lower() and not is_blank(value):
                return value
    return default


def _nature(address_block, data=None) -> list[str]:
    """Nature of business at the principal place.

    ``nba`` is preferred: it is a top-level ARRAY of the same values, so it
    needs no comma-splitting and cannot be corrupted by a value that itself
    contains a comma — "Office / Sale Office" is one entry there and two if
    split out of ``ntr``. ``pradr.ntr`` remains the fallback.
    """
    if isinstance(data, dict):
        nba = _first(data, "nba", "natureOfBusiness")
        if isinstance(nba, list) and nba:
            return [str(v).strip() for v in nba if not is_blank(v)]

    if not isinstance(address_block, dict):
        return []
    raw = _first(address_block, "ntr", "natureOfBusiness")
    if raw is None:
        raw = dig(address_block, "addr", "ntr")
    if is_blank(raw):
        return []
    if isinstance(raw, list):
        return [str(v).strip() for v in raw if not is_blank(v)]
    return [part.strip() for part in str(raw).split(",") if part.strip()]


def _additional_places(data) -> list[dict]:
    """``adadr`` — additional places of business, each with its own nature."""
    if not isinstance(data, dict):
        return []
    rows = _first(data, "adadr", "additionalAddresses")
    if not isinstance(rows, list):
        return []
    places = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        address = _flatten_address(row)
        natures = _nature(row)
        if address or natures:
            places.append({"address": address, "nature_of_business": natures})
    return places


def _premises_kind(address_block, data=None) -> str | None:
    """Commercial, or unknown. Never 'residential' by inference.

    GSTN has no residential flag. The nature-of-business field is the only
    signal, and its ABSENCE means nothing was recorded — not that the
    premises are a home. So this returns ``"commercial"`` or ``None``, and
    C5 is left for an analyst in every other case. Guessing here would put
    an inferred fact in the sourced-findings half of the report, which is
    the one line this product does not cross.
    """
    natures = _nature(address_block, data)
    if not natures:
        return None
    joined = " ".join(natures).lower()
    if any(marker in joined for marker in COMMERCIAL_MARKERS):
        return "commercial"
    return None


def _flatten_address(address_block) -> str | None:
    """GSTN nests the address under ``pradr.addr`` with abbreviated keys."""
    if not isinstance(address_block, dict):
        return None
    addr = address_block.get("addr")
    if not isinstance(addr, dict):
        addr = address_block
    parts = [
        addr.get(key) for key in
        ("bno", "flno", "bnm", "st", "loc", "city", "dst", "stcd", "pncd")
    ]
    joined = ", ".join(str(p).strip() for p in parts if not is_blank(p))
    return joined or None


#: The keys GSTN has used for the filed-returns array. Named once so the
#: reader and the ParseGuard cannot disagree about what counts as "the
#: list arrived" — they did, and a vendor who had filed nothing was
#: reported as an unreadable response instead of as a defaulter.
_RETURNS_KEYS = ("efiledlist", "returns", "filings", "ret")


def _return_rows(data) -> list:
    """The filed-returns array, under whichever key it arrived."""
    if not isinstance(data, dict):
        return []
    for key in ("EFiledlist", "efiledlist", "returns", "filings", "ret"):
        rows = _first(data, key)
        if isinstance(rows, list):
            return rows
    return []


def _returns_key_present(data) -> bool:
    """Did the returns LIST arrive, empty or not?

    This is the question the guard needs and `_return_rows` cannot answer:
    it returns `[]` both for "filed nothing" and for "the key is gone",
    and those demand opposite responses — report the vendor, or void the
    check.
    """
    if not isinstance(data, dict):
        return False
    return any(
        isinstance(value, list)
        for key, value in data.items()
        if str(key).lower() in _RETURNS_KEYS
    )


def _iso(value) -> str | None:
    """GSTN dates, day-first, in two different separators.

    Search sends ``rgdt`` as `24/12/2019`. Returns sends ``dof`` as
    `30-01-2025` — day-first too, but HYPHENATED.

    This used to treat any hyphen as proof the string was already ISO and
    return it verbatim, which was safe for as long as returns never worked.
    The first live returns payload would have stored `30-01-2025` as the
    filing date: a value that passes for ISO everywhere downstream, sorts
    as the year 30, and makes `months_since_last_filing` nonsense. The
    separator does not tell you the order. The FIRST COMPONENT does — four
    digits is a year, anything else is a day.
    """
    if is_blank(value):
        return None
    text = str(value).strip().split(" ")[0]

    for sep in ("-", "/"):
        if sep not in text:
            continue
        parts = text.split(sep)
        if len(parts) != 3:
            return None
        # `2025-01-30` (ISO) vs `30-01-2025` (GSTN). Only the width of the
        # first field separates them, and both arrive on this endpoint.
        if len(parts[0]) == 4:
            year, month, day = parts
        else:
            day, month, year = parts
        try:
            day, month, year = int(day), int(month), int(year)
        except ValueError:
            return None
        if year < 100 or not (1 <= month <= 12 and 1 <= day <= 31):
            return None
        return f"{year:04d}-{month:02d}-{day:02d}"

    return None


def _period_key(period) -> tuple[int, int]:
    """``ret_prd`` is MMYYYY. Sorting it as text puts December before July."""
    text = str(period or "").strip()
    if len(text) != 6 or not text.isdigit():
        return (0, 0)
    return (int(text[2:]), int(text[:2]))


def _months_since(period) -> int | None:
    year, month = _period_key(period)
    if not year:
        return None
    today = datetime.now(timezone.utc).date()
    return (today.year - year) * 12 + (today.month - month)


def _check_fy(fy: str) -> None:
    """Refuse a malformed financial year before it costs a call.

    GSTN wants ``2024-25``. The spellings people reach for — ``2024-2025``,
    ``24-25``, ``2024``, ``FY2024-25`` — all come back as the same bare
    ``{"status_cd": "0"}`` the provider returns for a wrong path or action,
    with no error object to tell them apart. Catching it here turns an
    afternoon with FinAGG support into a corrected form field.

    The second half must be the first year plus one: ``2024-26`` is well
    formed and still not a financial year.
    """
    match = FY_RE.match(str(fy or "").strip())
    if match:
        start, end = int(match.group(1)), int(match.group(2))
        if (start + 1) % 100 == end:
            return
    raise ValueError(
        f"'{fy}' is not a financial year GSTN accepts. Use YYYY-YY for the "
        f"April-to-March year, with the second half one greater than the "
        f"first — for example {_current_fy()}. Note the provider answers a "
        f"malformed year with the same empty body it uses for a wrong "
        f"endpoint, so this is refused here rather than sent."
    )


def _current_fy(today: date | None = None) -> str:
    """Indian financial year, April to March, as ``2025-26``."""
    today = today or datetime.now(timezone.utc).date()
    start = today.year if today.month >= 4 else today.year - 1
    return f"{start}-{str(start + 1)[-2:]}"


def _previous_fy(fy: str) -> str:
    """``2026-27`` → ``2025-26``."""
    try:
        start = int(str(fy).split("-")[0]) - 1
    except (ValueError, IndexError):
        return fy
    return f"{start}-{str(start + 1)[-2:]}"


def _early_in_fy(today: date | None = None) -> bool:
    """April, May or June — too early for the year to evidence anything.

    GSTR-1 and 3B for the first month of a financial year are not due until
    well into the second, so a query in this window can legitimately return
    nothing for a fully compliant vendor.
    """
    today = today or datetime.now(timezone.utc).date()
    return today.month in (4, 5, 6)
