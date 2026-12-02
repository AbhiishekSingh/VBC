"""FileSure (MCA) adapter.

Base: https://api.filesure.in    Header: x-api-key

Every gotcha catalogued in the API reference is handled here, in one place,
so no caller has to remember them:

  * Success wraps in ``data``, errors in ``error``. ``/update/status`` has
    NO ``meta`` object — never assume one exists.
  * Key casing is inconsistent WITHIN a single response: ``directorData``
    is PascalCase (DIN, PAN, FirstName), everything else camelCase, and
    extractions alone are snake_case.
  * Booleans are STRINGS. ``"DirectorDisqualified": "false"`` is truthy in
    Python. Always via ``as_bool``.
  * ``dateOfSatisfaction: null`` means the charge is OPEN — the headline
    audit fact, and the one most likely to be read backwards.
  * Filings ``data`` is a BARE ARRAY, unlike every other endpoint, with
    pagination in ``meta`` — and the sample returns limit 20 when 50 was
    asked for, so read ``meta.limit`` back.
  * Financials are XBRL ``{qname, value, unit}`` triples, not named fields,
    and reaching them is a THREE-step drill-down, not one call.
  * ``unlock`` is GET and POST on one path. GET is free. Always GET first —
    skipping it risks a duplicate ₹330 charge.
  * ``/update`` is async, charges ₹150 at trigger, and must be polled.
  * ``filings/refresh`` can charge ₹5 and return ``fromCache: true``,
    meaning no fresh MCA pull happened.
  * Director update routes are STUBS returning ``{stub: true}`` with 200 OK.
  * A test key returns SANDBOX_ONLY for real DINs and ``sandbox: true`` on
    unlocks — a green sandbox run is not evidence the live path works.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from app.config import Settings
from app.providers.base import (
    HttpProvider,
    NotConfigured,
    ProviderResponse,
    SandboxLimitation,
    Spend,
    ParseGuard,
    as_bool,
    as_int,
    dig,
    is_blank,
    parse_date,
    unread_keys_matching,
)

logger = logging.getLogger(__name__)

# UNIT PRICES, in paisa (₹1 = 100). Source: the account's own pricing
# table, effective 24 Aug 2026. Re-check against /v1/account/usage (free);
# the table has no end date.
#
#   ₹0.05  extractions (list/years/data), filings.download, directors.contact
#   ₹5     companies.{resolve,master,filings.list,filings.refresh}
#          directors.{resolve,profile}
#   ₹50    directors.unlock
#   ₹150   companies.update          (charged at trigger, async)
#   ₹330   companies.unlock          (once per company per year)
#
# The three extraction steps together cost ₹0.15 while one master read
# costs ₹5. Cost work belongs on the ₹5 reads, not the extractions.

CHEAP_PAISA = 5           # ₹0.05  extractions (all 3), filing download, director contact
READ_PAISA = 500          # ₹5     master, resolve (company + director), filings list, director profile
FILINGS_REFRESH_PAISA = 500     # ₹5     own ~6h cooldown
DIRECTOR_UNLOCK_PAISA = 5_000   # ₹50
COMPANY_UPDATE_PAISA = 15_000   # ₹150   async, charged at trigger
COMPANY_UNLOCK_PAISA = 33_000   # ₹330   once per company per year

#: Back-compat alias; not a distinct tier.
DOWNLOAD_PAISA = CHEAP_PAISA

#: directors.update costs ₹150 and returns {"stub": true} with HTTP 200.
#: Never called. Recorded only so the number is written down.
DIRECTOR_UPDATE_STUB_PAISA = 15_000


@dataclass
class UnlockStatus:
    unlocked: bool
    unlocked_at: str | None
    expires_at: str | None
    unlock_price_paisa: int | None
    sandbox: bool = False
    #: Bulk document ZIPs exposed by the unlock job — a cheaper alternative
    #: to per-filing downloads when many documents are needed.
    zip_urls: list[str] = None  # type: ignore[assignment]

    #: ``processingStages.documentDownloadV3.status`` — the provider's own
    #: primary progress signal, documented as
    #: ``pending`` → ``in_progress`` → ``success`` over ~10–30 MINUTES after
    #: the unlock POST. ``None`` when no job is attached (never unlocked, a
    #: sandbox response, or an unlock old enough that the job record is gone).
    download_status: str | None = None
    #: Every stage the job reports, for the evidence panel.
    stages: dict[str, str] = None  # type: ignore[assignment]

    def __post_init__(self):
        if self.zip_urls is None:
            self.zip_urls = []
        if self.stages is None:
            self.stages = {}

    @property
    def refresh_running(self) -> bool:
        """Is the background download/extraction still in flight?

        THE reason this property exists: unlocking is asynchronous. The POST
        returns 202 in milliseconds, but filings and extractions do not
        become queryable for ten to thirty minutes — until then the provider
        answers them with ``unlocked: false`` or ``404 DOC_NOT_AVAILABLE``.

        A run that unlocks a company and immediately reads its filings
        therefore gets nothing, and "no filings on record" is a finding
        ABOUT THE VENDOR. It is the exact failure this product exists to
        prevent: a gap wearing the clothes of a clean result. Checks that
        depend on the refresh consult this and record UNAVAILABLE instead.
        """
        return self.download_status in ("pending", "in_progress", "queued", "running")

    @property
    def documents_ready(self) -> bool:
        """Safe to read filings and extractions.

        ``None`` counts as ready on purpose. A company unlocked last month
        carries no live job, and treating "no job" as "not ready" would
        block every returning vendor. Only an explicitly in-flight job
        blocks; the uncertain case keeps today's behaviour.
        """
        return self.unlocked and not self.refresh_running


class FileSureProvider(HttpProvider):
    name = "filesure"

    def __init__(self, settings: Settings | None = None, client=None, spend: Spend | None = None):
        super().__init__(settings, client)
        self.spend = spend or Spend()

    # -----------------------------------------------------------------

    def _require_key(self) -> None:
        if not self.settings.filesure_configured:
            raise NotConfigured(
                "FileSure has no API key configured. Set VBC_FILESURE_API_KEY. "
                "Until then MCA checks report not_configured rather than failing."
            )

    def _call(
        self, method: str, path: str, *, paisa: int = 0, binary: bool = False, **kwargs
    ) -> ProviderResponse:
        self._require_key()
        if paisa:
            self.guard_paid(path, paisa)

        response = self.request(
            method,
            f"{self.settings.filesure_base_url}{path}",
            headers={"x-api-key": self.settings.filesure_api_key},
            binary=binary,
            **kwargs,
        )

        # FileSure reports what it actually charged, and the wallet balance
        # after — cheaper and more accurate than assuming the rate card.
        charged = dig(response.payload, "meta", "priceChargedPaisa", default=None)
        wallet = dig(response.payload, "meta", "walletBalanceAfterPaisa", default=None)
        actual = int(charged) if isinstance(charged, (int, float)) else paisa
        response.paisa_charged = actual
        response.wallet_after = wallet
        if actual or wallet is not None:
            self.spend.record(path, paisa=actual, wallet_after=wallet)
        return response

    @staticmethod
    def _record_meta(response: ProviderResponse) -> dict:
        """Provenance from the envelope's ``meta``, which ``_data`` drops.

        ``meta`` is a SIBLING of ``data``, so unwrapping the envelope throws
        it away — and it carries the only evidence of how old the record is.
        FileSure serves a cached snapshot at the SAME ₹5 as a live read, so
        an ``Active`` status can be an answer about the company as it stood
        two years ago. Nothing in this product could see that until now.
        """
        payload = response.payload
        meta = payload.get("meta") or {} if isinstance(payload, dict) else {}
        return {
            "record_created_at": meta.get("createdAt"),
            "record_updated_at": meta.get("updatedAt"),
            "request_id": meta.get("requestId"),
        }

    @staticmethod
    def _data(response: ProviderResponse) -> Any:
        """Unwrap the ``data`` envelope. Errors wrap in ``error`` instead."""
        payload = response.payload
        if isinstance(payload, dict):
            if "error" in payload and "data" not in payload:
                error = payload["error"]
                message = (
                    f"{error.get('code')}: {error.get('message')}"
                    if isinstance(error, dict)
                    else str(error)
                )
                raise SandboxLimitation(message) if "SANDBOX" in message.upper() else \
                    RuntimeError(f"FileSure error — {message}")
            return payload.get("data", payload)
        return payload

    # =================================================================
    # Companies
    # =================================================================

    def resolve_company(
        self, query: str, *, state: str = "", city: str = "", limit: int = 10
    ) -> tuple[list[dict], dict]:
        """Name → CIN. Ranked by ``matchScore``.

        Most candidate fields come back NULL — this returns identity and a
        score, nothing more, so master data still has to be fetched. When
        more than one candidate scores high the AMBIGUITY IS THE FINDING:
        the caller surfaces it rather than auto-picking, because picking the
        wrong company silently audits the wrong business.

        Returns ``(candidates, payload)``. The payload is handed back — not
        thrown away as it used to be — because it is the evidence the
        finding was computed from. Storing only the extracted candidates
        meant a defect in this method could never be diagnosed afterwards:
        the bytes it misread were gone, and re-fetching them costs ₹5 and
        returns whatever MCA says TODAY, not what it said then.
        """
        params: dict[str, Any] = {"q": query, "limit": limit}
        if state:
            params["state"] = state
        if city:
            params["city"] = city
        response = self._call("GET", "/v1/companies/resolve", paisa=READ_PAISA, params=params)
        payload = response.payload if isinstance(response.payload, dict) else {}
        return (self._data(response).get("candidates", []) or []), payload

    #: The identifier types MCA issues, and the provider accepts. Not just
    #: CIN: an LLP has an LLPIN (``ACK-2998``) and a foreign company an
    #: FCIN, and both are perfectly ordinary vendors to audit.
    ID_TYPES = ("cin", "fcin", "llpin")

    def company_master_with_meta(
        self, identifier: str, id_type: str | None = None
    ) -> tuple[dict, dict]:
        """Master data: status, capital, address, directors, charges — one call.

        Returns ``(payload, record_meta)``. The meta is returned SEPARATELY
        rather than merged into the payload on purpose: the payload is
        persisted and shown to the analyst as "the exact bytes this result
        was computed from", and adding our own key would make that false.

        ``idType`` is OMITTED by default, which is what makes LLPs and
        foreign companies work at all.

        It used to be pinned to ``"cin"``. The provider then applied CIN
        validation to whatever was sent, so an LLPIN — a perfectly valid
        identifier the same endpoint accepts — came back
        ``400 INVALID_CIN``, and an LLP simply could not be audited. The
        provider's own documentation says of this parameter: *"Optional.
        Tighter validation when set; auto-detect when omitted."* Omitting
        it is both more permissive and the documented default.

        Pass ``id_type`` only to opt INTO the stricter check, when the
        caller genuinely knows which kind of identifier it holds.
        """
        params: dict[str, Any] = {}
        if id_type:
            wanted = str(id_type).strip().lower()
            if wanted not in self.ID_TYPES:
                # Refused here rather than sent: the provider answers
                # `400 INVALID_ID_TYPE`, which costs a call to learn.
                raise ValueError(
                    f"'{id_type}' is not an identifier type this API accepts. "
                    f"Use one of {', '.join(self.ID_TYPES)}, or leave it blank "
                    f"to let the source detect it."
                )
            params["idType"] = wanted

        response = self._call(
            "GET", f"/v1/companies/{identifier}", paisa=READ_PAISA,
            params=params or None,
        )
        return self._data(response), self._record_meta(response)

    def company_master(self, identifier: str, id_type: str | None = None) -> dict:
        """``company_master_with_meta`` without the provenance.

        Kept so existing callers and fixtures are unaffected. Prefer the
        ``_with_meta`` form: a record's age is not optional context when the
        fact being read is a company's CURRENT status.
        """
        return self.company_master_with_meta(identifier, id_type)[0]

    def filings(
        self, cin: str, *, form_id: str = "", year: int | None = None,
        limit: int = 50, page: int = 1,
    ) -> tuple[list[dict], dict, dict]:
        """Filing history. Returns (rows, pagination, payload).

        The payload is returned so the caller can store the provider's own
        response rather than only this method's reading of it. Keeping just
        `rows` meant a parse defect here left nothing to diagnose it with.

        ``data`` is a BARE ARRAY here — unlike every other endpoint — and
        pagination lives in ``meta``. The server may cap ``limit`` below what
        was asked, so the caller gets ``meta`` back to read the real value
        rather than assuming its own request was honoured.
        """
        params: dict[str, Any] = {"limit": limit, "page": page}
        if form_id and form_id != "All forms":
            params["formId"] = form_id
        if year:
            params["year"] = year
        response = self._call(
            "GET", f"/v1/companies/{cin}/filings", paisa=READ_PAISA, params=params
        )
        payload = response.payload
        rows = payload.get("data", []) if isinstance(payload, dict) else []
        meta = payload.get("meta", {}) if isinstance(payload, dict) else {}
        rows = rows if isinstance(rows, list) else []

        # Form IDs come back spelled "ADT - 1", not "ADT-1", so an empty
        # filtered result is ambiguous: never filed, or spelling mismatch?
        # Those differ by a compliance finding, so refetch unfiltered
        # (₹5) and filter locally rather than reporting the ambiguity.
        if form_id and form_id != "All forms":
            wanted = normalise_form_id(form_id)
            if not rows:
                logger.info(
                    "%s: formId=%r returned no rows; refetching unfiltered to "
                    "distinguish 'never filed' from a spelling mismatch",
                    cin, form_id,
                )
                retry = self._call(
                    "GET", f"/v1/companies/{cin}/filings", paisa=READ_PAISA,
                    params={"limit": limit, "page": page},
                )
                payload = retry.payload
                rows = payload.get("data", []) if isinstance(payload, dict) else []
                rows = rows if isinstance(rows, list) else []
                meta = payload.get("meta", meta) if isinstance(payload, dict) else meta
            rows = [
                r for r in rows
                if isinstance(r, dict)
                and normalise_form_id(r.get("formId") or r.get("formType")) == wanted
            ]
        return rows, meta, (payload if isinstance(payload, dict) else {})

    def download_filing(self, cin: str, filing_id: str) -> bytes:
        """Raw document bytes. Not JSON. Company must be unlocked."""
        response = self._call(
            "GET",
            f"/v1/companies/{cin}/filings/{filing_id}/download",
            paisa=CHEAP_PAISA,
            binary=True,
        )
        return response.content or b""

    def refresh_filings(self, cin: str) -> dict:
        """₹5 filings-only refresh, with its own ~6h cooldown.

        ``fromCache: true`` means you were billed and served the cache — no
        fresh MCA pull happened. The caller must check ``cooldownUntil``
        before calling rather than discovering this after paying.
        """
        response = self._call(
            "POST", f"/v1/companies/{cin}/filings/refresh", paisa=FILINGS_REFRESH_PAISA
        )
        return self._data(response)

    # --- extractions: a THREE-step drill-down ------------------------

    def extraction_form_types(self, cin: str) -> list[str]:
        """Step 1. Absence of AOC-4 means no financials exist at all.

        That is a coverage gap to report, not an error to raise. Note the
        ``?formType=`` query parameter has NO effect — the drill-down is by
        path segment only.
        """
        response = self._call("GET", f"/v1/companies/{cin}/extractions", paisa=CHEAP_PAISA)
        return self._data(response).get("availableFormTypes", []) or []

    def extraction_years(self, cin: str, form_type: str) -> list[int]:
        """Step 2. Years come back DESCENDING, and gaps are a real signal.

        A missing year is a compliance finding — diff against the
        incorporation year rather than taking the max.
        """
        response = self._call(
            "GET", f"/v1/companies/{cin}/extractions/{form_type}", paisa=CHEAP_PAISA
        )
        return self._data(response).get("availableYears", []) or []

    def extraction(
        self, cin: str, form_type: str, year: int, *, scope: str = "standalone"
    ) -> dict:
        """Step 3. XBRL triples. Company must be unlocked.

        ``scope`` materially changes the numbers, so it travels with the
        result and is stated in the report.
        """
        response = self._call(
            "GET",
            f"/v1/companies/{cin}/extractions/{form_type}/{year}",
            paisa=CHEAP_PAISA,
            params={"scope": scope},
        )
        return self._data(response)

    def latest_financials(
        self, cin: str, *, form_type: str = "AOC-4", year: int | None = None,
        scope: str = "standalone",
    ) -> dict | None:
        """Walk all three extraction steps and return the newest filing.

        Returns None when the form type is not available at all — which is a
        gap to report, not a failure.
        """
        available = self.extraction_form_types(cin)
        if form_type not in available:
            logger.info("%s: %s not among available form types %s", cin, form_type, available)
            return None

        years = self.extraction_years(cin, form_type)
        if not years:
            return None

        target = year if year in years else max(years)
        data = self.extraction(cin, form_type, target, scope=scope)
        data["_requested_year"] = year
        data["_resolved_year"] = target
        data["_available_years"] = years
        data["_year_gaps"] = self.year_gaps(years)
        return data

    @staticmethod
    def year_gaps(years: list[int]) -> list[int]:
        """Missing years between the earliest and latest filed.

        A gap is a compliance signal, not an error — a company that filed in
        2022 and 2024 but not 2023 has a story worth asking about.
        """
        if len(years) < 2:
            return []
        ordered = sorted(years)
        return [y for y in range(ordered[0], ordered[-1] + 1) if y not in set(ordered)]

    # --- unlock: GET is free, POST costs ₹220 ------------------------

    def unlock_status(self, cin: str) -> UnlockStatus:
        """FREE status check. ALWAYS call this before POSTing an unlock."""
        response = self._call("GET", f"/v1/companies/{cin}/unlock")
        data = self._data(response)

        zips: list[str] = []
        stages = dig(data, "job", "processingStages", default={}) or {}
        stage_states: dict[str, str] = {}
        for name, stage in (stages.items() if isinstance(stages, dict) else []):
            if not isinstance(stage, dict):
                continue
            state = stage.get("status") or stage.get("state")
            if state:
                stage_states[str(name)] = str(state)
            for zf in stage.get("zipFiles", []) or []:
                if isinstance(zf, dict) and zf.get("blob_url"):
                    zips.append(zf["blob_url"])

        # documentDownloadV3 is named in the provider's docs as THE progress
        # signal. Named explicitly rather than "whichever stage looks like a
        # download", because a rename here must fail loudly (the guard
        # below), not silently start reporting every refresh as finished.
        download_status = stage_states.get("documentDownloadV3")

        # A job exists and reports stages, but not the one we steer on. That
        # is a renamed field, which is how four adapter defects have already
        # reached production — every one of them read as "clean".
        guard = ParseGuard("filesure.unlock")
        if stage_states:
            guard.expect(
                "documentDownloadV3 stage", raw=stages, parsed=download_status,
                hint="job.processingStages.documentDownloadV3.status · "
                     "pending → in_progress → success · gates filings and "
                     "extractions",
            )
            guard.raise_if_gaps(payload=data)

        return UnlockStatus(
            unlocked=as_bool(data.get("unlocked")),
            unlocked_at=data.get("unlockedAt"),
            expires_at=data.get("expiresAt"),
            unlock_price_paisa=data.get("unlockPrice"),
            sandbox=as_bool(data.get("sandbox")),
            zip_urls=zips,
            download_status=download_status,
            stages=stage_states,
        )

    def unlock_company(self, cin: str) -> UnlockStatus:
        """₹330, once per company per year. Never call without the GET first.

        A ``sandbox: true`` response has null timestamps and no job — the
        call succeeded but nothing was really unlocked. Treated as a sandbox
        limitation rather than a success, so test runs cannot be mistaken
        for proof the live path works.
        """
        response = self._call(
            "POST", f"/v1/companies/{cin}/unlock", paisa=COMPANY_UNLOCK_PAISA
        )
        data = self._data(response)
        status = UnlockStatus(
            unlocked=as_bool(data.get("unlocked")),
            unlocked_at=data.get("unlockedAt"),
            expires_at=data.get("expiresAt"),
            unlock_price_paisa=data.get("unlockPrice"),
            sandbox=as_bool(data.get("sandbox")),
        )
        if status.sandbox:
            logger.warning(
                "%s: unlock returned sandbox:true — no real unlock occurred", cin
            )
        return status

    def ensure_unlocked(self, cin: str) -> tuple[UnlockStatus, bool]:
        """GET first; only POST when genuinely needed. Returns (status, paid).

        The cap is compared against the price the API QUOTES (unlockPrice
        in the free status response), not against COMPANY_UNLOCK_PAISA.
        A local constant can go stale — this one did, at 22000 against a
        real 33000, so a ₹250 cap waved a ₹330 charge through.
        """
        status = self.unlock_status(cin)
        if status.unlocked and status.expires_at:
            return status, False

        quoted = status.unlock_price_paisa
        price = int(quoted) if isinstance(quoted, (int, float)) and quoted > 0 else COMPANY_UNLOCK_PAISA
        source = "quoted by the API" if price == quoted else "from the local price table"

        if price > self.settings.company_unlock_paisa_cap:
            raise RuntimeError(
                f"Company unlock costs {price} paisa ({source}), above the "
                f"configured cap of {self.settings.company_unlock_paisa_cap}. "
                f"Raise VBC_COMPANY_UNLOCK_PAISA_CAP deliberately if this is "
                f"expected — the cap exists so a price rise cannot be paid "
                f"silently."
            )
        if price != COMPANY_UNLOCK_PAISA:
            logger.warning(
                "%s: unlock quoted at %d paisa but the local price table says "
                "%d — the rate card has changed; update the constants.",
                cin, price, COMPANY_UNLOCK_PAISA,
            )
        return self.unlock_company(cin), True

    # --- async company update ---------------------------------------

    def trigger_update(self, cin: str) -> dict:
        """₹150, charged at trigger. Returns immediately with status pending.

        The data is NOT fresh when this returns. Poll before reading master
        data, or you read the stale values you just paid to replace.
        """
        response = self._call(
            "POST", f"/v1/companies/{cin}/update", paisa=COMPANY_UPDATE_PAISA
        )
        return self._data(response)

    def update_status(self, cin: str) -> dict:
        """Free to poll. NOTE: this response has no ``meta`` object."""
        response = self._call("GET", f"/v1/companies/{cin}/update/status")
        return self._data(response)

    # =================================================================
    # Directors
    # =================================================================

    def resolve_director(self, query: str, *, limit: int = 10) -> list[dict]:
        """Name → DIN.

        ``totalDirectorshipCount`` is a free red-flag metric: an unusually
        high count is the classic mass-director / dummy-director pattern.
        """
        response = self._call(
            "GET", "/v1/directors/resolve", paisa=READ_PAISA,
            params={"q": query, "limit": limit},
        )
        return self._data(response).get("candidates", []) or []

    def director_profile(self, din: str) -> dict:
        """Full directorship history. ``cessationDate: null`` = still serving.

        Dates here are ISO while company master uses DD/MM/YYYY. Also
        returns gender, nationality and qualification — decide deliberately
        whether those belong in a client-facing report.
        """
        response = self._call("GET", f"/v1/directors/{din}", paisa=READ_PAISA)
        return self._data(response)

    def director_contact(self, din: str) -> dict:
        """Mobile is returned MASKED. Requires a ₹50 director unlock.

        Said ₹10 here until 12 Sep 2026. DIRECTOR_UNLOCK_PAISA and the
        pricing table both say 5_000 paisa, and test_pricing pins it — so
        the number in this docstring was the only wrong one."""
        response = self._call("GET", f"/v1/directors/{din}/contact", paisa=CHEAP_PAISA)
        return self._data(response)

    def director_unlock_status(self, din: str) -> dict:
        response = self._call("GET", f"/v1/directors/{din}/unlock")
        return self._data(response)

    def ensure_director_unlocked(self, din: str) -> tuple[dict, bool]:
        status = self.director_unlock_status(din)
        if as_bool(status.get("unlocked")):
            return status, False
        response = self._call(
            "POST", f"/v1/directors/{din}/unlock", paisa=DIRECTOR_UNLOCK_PAISA
        )
        return self._data(response), True

    # NOTE: director update endpoints are deliberately NOT wrapped. Both
    # return {"stub": true} with HTTP 200, so any wrapper would report a
    # successful no-op. Refresh director data via the company update.

    # =================================================================
    # Account
    # =================================================================

    def account_usage(self) -> dict:
        """Wallet balance and 30-day spend by endpoint. Free.

        The only place real unit prices can be derived — divide spendPaisa
        by calls per endpoint.
        """
        response = self._call("GET", "/v1/account/usage")
        return self._data(response)


# =====================================================================
# Normalisers — payload to finding
# =====================================================================


def normalise_form_id(value: Any) -> str:
    """"ADT - 1", "ADT-1", "adt 1" all compare equal.

    The MCA form ID is spelled differently by different endpoints and the
    difference is pure whitespace and punctuation, never meaning.
    """
    return "".join(ch for ch in str(value or "").upper() if ch.isalnum())


#: A master record older than this is reported stale. Six months is the
#: outer edge of useful for a status that changes on strike-off: MCA
#: proceedings routinely complete inside a year, so a record older than
#: this can say "Active" about a company that no longer is.
STALE_RECORD_DAYS = 180


def _blank_none(value: Any) -> Any:
    """``""`` → None, so a field MCA left empty renders as unreported.

    MCA sends an empty string for a field it holds nothing for —
    ``statusUnderCIRP`` is `""` on a solvent company. Passed through, the
    facts layer renders `""` as a present-but-blank value, which on a
    dossier reads as a fact rather than an absence. None renders as "not
    returned", which is what actually happened.
    """
    if value is None:
        return None
    text = str(value).strip()
    return value if text else None


def _record_age_days(timestamp: str | None) -> int | None:
    """Whole days between ``timestamp`` and now, or None if unparseable."""
    if not timestamp:
        return None
    try:
        # FileSure sends "2024-08-14T04:24:23.336Z".
        when = datetime.fromisoformat(str(timestamp).replace("Z", "+00:00"))
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None
    return max(0, (datetime.now(timezone.utc) - when).days)


def normalise_master(data: dict, meta: dict | None = None) -> dict:
    """Flatten master data into the facts the scoring engine needs.

    ``meta`` is optional so existing callers and fixtures keep working. When
    it is absent the provenance facts are None, which reads as "age
    unknown" — never as "fresh".
    """
    meta = meta or {}
    company = dig(data, "masterData", "companyData", default={}) or {}
    # commonData is a second, cleaner projection of the same company in the
    # same response: ISO dates, real booleans, and the status. Preferred.
    common = dig(data, "masterData", "commonData", default={}) or {}

    record_updated_at = meta.get("record_updated_at")
    record_age_days = _record_age_days(record_updated_at)

    addresses = company.get("MCAMDSCompanyAddress", []) or []
    registered = next(
        (a for a in addresses if a.get("addressType") == "Registered Address"),
        addresses[0] if addresses else {},
    )
    result = {
        "cin": data.get("cin") or company.get("CIN"),
        "company": data.get("company") or common.get("company_name"),
        # No "companyStatus" in companyData — it is commonData.status.
        #
        # THIRD FALLBACK, 22 Oct 2026. FileSure returns "commonData": null
        # on some cached records — seen live on U93090MH2011PTC215361, a
        # paid ₹5 read. With commonData gone the status was unreadable, the
        # ParseGuard refused the whole check, and a payload that also held
        # four directors and the charges index was discarded with it.
        #
        # companyData carries it as "llpStatus". The name is misleading,
        # not LLP-specific: it reads "Active" on a private limited company
        # whose genuinely LLP-only siblings (numberOfPartners,
        # numberOfDesignatedPartners) are all blank.
        #
        # LAST in the chain deliberately, so commonData.status stays
        # preferred wherever it exists and a well-formed response is
        # completely unaffected by this.
        "status": (
            common.get("status")
            or company.get("companyStatus")
            or company.get("llpStatus")
        ),
        "class_of_company": company.get("classOfCompany") or common.get("class_of_company"),
        "company_type": company.get("companyType") or common.get("company_type"),
        "listed": company.get("whetherListedOrNot"),
        # ISO from commonData when present; the slashed form is MM/DD/YYYY.
        "incorporated_on": (
            parse_date(common.get("date_of_incorporation"))
            or parse_date(company.get("dateOfIncorporation"))
        ),
        # paidUpCapital, capital U. Both capitals are STRINGS.
        "authorised_capital": as_int(
            company.get("authorisedCapital") or common.get("authorised_capital")
        ),
        "paidup_capital": as_int(
            company.get("paidUpCapital")
            or company.get("paidupCapital")
            or common.get("paid_up_capital")
        ),
        "last_agm_on": parse_date(common.get("agm_date") or company.get("dateOfLastAGM")),
        "balance_sheet_on": parse_date(
            common.get("balance_sheet_date") or company.get("balanceSheetDate")
        ),
        "active_compliance": company.get("activeCompliance"),
        "registered_address": registered.get("streetAddress") or common.get("address_line1"),
        # ADDRESS LINE 2 WAS DROPPED. On the live Zepto payload line 1 is
        # "Hiranandani Lighthall A Wing 6 Flr" and line 2 is "Saki Vihar
        # Road, Andheri East," — so the report showed a building with no
        # street, which is not an address anyone can serve notice at.
        "registered_address_2": _blank_none(
            registered.get("streetAddress2") or common.get("address_line2")),
        "registered_city": registered.get("city") or common.get("city"),
        "registered_district": _blank_none(
            registered.get("district") or common.get("district")),
        "registered_state": registered.get("state") or common.get("state"),
        "registered_pincode": _blank_none(
            registered.get("postalCode") or common.get("pincode")),
        # --- identity and standing, all previously unread ----------------
        #
        # Every one of these is in the payload we already pay for. They
        # were not parsed, so they could not be shown, so a client reading
        # the dossier saw less than MCA had actually told us.
        #
        # `statusUnderCIRP` is the one that matters most: a company in
        # the corporate insolvency resolution process is a materially
        # different counterparty, and this field was going straight to
        # the floor. It flags in the factset when it is populated.
        "cirp_status": _blank_none(company.get("statusUnderCIRP")),
        "roc": _blank_none(company.get("rocName") or common.get("roc_code")),
        "registration_number": _blank_none(
            company.get("registrationNumber") or common.get("registration_number")),
        "company_category": _blank_none(
            company.get("companyCategory") or common.get("company_category")),
        "company_sub_category": _blank_none(
            company.get("companySubcategory") or common.get("company_sub_category")),
        "company_origin": _blank_none(
            company.get("companyOrigin") or common.get("company_origin")),
        "holding_company_cin": _blank_none(common.get("holding_company_cin")),
        "subscribed_capital": as_int(company.get("subscribedCapital")),
        "status_changed_on": parse_date(common.get("status_change_date")),
        "amalgamated_on": parse_date(common.get("amalgamated_date")),
        # NIC: the code and the fine-grained activity, alongside the broad
        # division already read below. "46909 · Other non-specialised
        # wholesale trade n.e.c." says considerably more than
        # "WHOLESALETRADE,EXCEPTOFMOTORVEHICLESANDMOTORCYCLES".
        "nic_code": _blank_none(
            common.get("nic_primary_code") or company.get("mainDivision")),
        "nic_activity": _blank_none(common.get("nic_primary_description")),
        # LLP-only. Zero on a company, and the factset hides them there
        # rather than printing two meaningless zeroes on every dossier.
        "partner_count": common.get("number_of_partners"),
        "designated_partner_count": common.get("number_of_designated_partners"),
        # mainDivisionDescription lives in companyData, NOT commonData.
        # commonData carries the finer-grained NIC description instead.
        "nic_division": (
            company.get("mainDivisionDescription")
            or common.get("nic_primary_description")
        ),
        "director_count": common.get("number_of_directors"),
        "small_company": as_bool(common.get("small_company_flag") or company.get("smallCompanyFlag")),
        # A non-empty history means the company was renamed or re-registered
        # — a finding in itself, not noise.
        "cin_history": data.get("cinHistory", []) or [],
        "name_history": data.get("nameHistory", []) or [],
        # --- provenance ------------------------------------------------
        # How old the RECORD is, which is not how old the CALL is. A cached
        # snapshot and a fresh read cost the same and are indistinguishable
        # without these three.
        "record_updated_at": record_updated_at,
        "record_age_days": record_age_days,
        "record_is_stale": (
            None if record_age_days is None
            else record_age_days > STALE_RECORD_DAYS
        ),
    }

    # Drive SCAN S1, SCAN S2 and risk rule r1.
    guard = ParseGuard("filesure.master")
    guard.expect("status", raw=company or common, parsed=result["status"],
                 hint="commonData.status (NOT companyData.companyStatus) · risk rule r1")
    # NOT "we parsed no class". `classOfCompany` is a Companies Act field
    # and this check accepts an LLPIN and an FCIN as readily as a CIN — an
    # entity outside the Companies Act has no class of company to report,
    # and voiding the master over it would be the directors bug with a far
    # bigger blast radius: `dirs`, `charges`, `filings` and `fin` are all
    # read out of this payload and all SKIP when it is unavailable.
    #
    # `_set_scan_ratings` already leaves S1 unrated when the class is
    # absent, which is the honest outcome — a human decides it.
    #
    # So this is a gap only when the payload NAMES a class under a
    # spelling this adapter does not read.
    class_renamed = unread_keys_matching(
        data, "class", ("classofcompany", "class_of_company"))
    guard.expect(
        "class_of_company", raw=class_renamed, parsed=None,
        hint=f"the payload carries {', '.join(class_renamed)}, which this "
             f"adapter does not read — it knows companyData.classOfCompany "
             f"and commonData.class_of_company · SCAN S1",
    )
    guard.expect_any("incorporated_on",
                     raw=company.get("dateOfIncorporation") or common.get("date_of_incorporation"),
                     parsed=[result["incorporated_on"]],
                     hint="commonData.date_of_incorporation (ISO) or "
                          "companyData.dateOfIncorporation (MM/DD/YYYY) · SCAN S2 vintage")
    guard.raise_if_gaps(payload=data)
    return result


def _birth_year(roles: list[dict], row: dict) -> int | None:
    """The year out of a masked date of birth, or None.

    FileSure masks the day and month — "*****/1985" — so the year is all
    there is, and an age derived from it is accurate to about a year. That
    is why the column renders "~41 (1985)" and never a bare number: an
    exact-looking age built from a masked field is the kind of figure that
    gets quoted back at you.

    Tolerant by design: it takes any plausible 4-digit year out of whatever
    the field holds, because the masking pattern is not documented and has
    already been seen in more than one shape.
    """
    this_year = datetime.now(timezone.utc).year
    for candidate in [r.get("dob") for r in roles] + [row.get("dob"), row.get("DOB")]:
        if not candidate:
            continue
        for match in re.findall(r"\d{4}", str(candidate)):
            year = int(match)
            # A director is an adult and not 130. Anything outside that is
            # part of the mask, not a birth year.
            if this_year - 100 <= year <= this_year - 18:
                return year
    return None


#: The two field names that carry disqualification, lower-cased.
#: ``DirectorDisqualified`` is the documented one and sits on the row;
#: ``isDisqualified`` is the one the live API actually sends and sits
#: inside ``MCAUserRole[]``. Both are strings.
_DISQ_FIELDS = ("isdisqualified", "directordisqualified")


def _disqualification(row: dict, roles: list[dict]) -> bool | None:
    """True, False, or None — and None means "this source did not say".

    WHY A THIRD STATE, 18 Nov 2026
    ------------------------------
    A ZEPTO LIMITED company-master response came back with 11 directors,
    each carrying DIN, name, appointment date and a full MCAUserRole[] of
    directorships — and no disqualification field anywhere in it, under
    any name. MCA's company master does not always report s.164 standing;
    that is a separate register.

    The adapter previously had two answers available: ``False``, which
    would have put "No" against 11 directors and a green zero on the tile
    for a field nobody read, and a parse gap, which threw all 11 away and
    reported the check as unexamined. Both are wrong, in opposite
    directions, and the second is what shipped.

    ``None`` is the honest answer, and ``F.yes_no`` already carries it
    through to the screen as blank rather than "No".

    Disqualified on ANY directorship disqualifies the person, so every
    role is read before the row-level flag. Empty strings count as
    unsaid: the API sends ``""`` as freely as it sends ``"N"``.
    """
    stated = [
        value
        for value in (
            [r.get("isDisqualified") for r in roles]
            + [row.get("isDisqualified"), row.get("DirectorDisqualified")]
        )
        if value is not None and str(value).strip() != ""
    ]
    if not stated:
        return None
    # as_bool, not truthiness: "false" and "N" are both truthy strings.
    return any(as_bool(value) for value in stated)


def _unread_disqualification_fields(rows: list[dict]) -> list[str]:
    """Keys that NAME a disqualification but are not ones this adapter reads.

    This is what is left of the old guard, and it is the only part that
    was ever sound. "The field is absent" and "the field was renamed" look
    identical if you only test the names you know — so the test is the
    payload's own vocabulary. A key with "disqualif" in it that we are not
    reading is proof the fact IS there under a name we do not have, and
    that is a genuine adapter gap worth voiding the check for.

    A payload with no such key anywhere, like ZEPTO's, is not a gap. It
    is a source that does not carry the fact, and it parses.
    """
    found: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        roles = [r for r in (row.get("MCAUserRole") or []) if isinstance(r, dict)]
        for obj in [row, *roles]:
            for key in obj:
                lowered = str(key).lower()
                if "disqualif" in lowered and lowered not in _DISQ_FIELDS:
                    found.add(str(key))
    return sorted(found)


def normalise_directors(data: dict) -> list[dict]:
    """directorData is PascalCase and its booleans are strings."""
    rows = dig(data, "masterData", "directorData", default=[]) or []
    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue

        first = (row.get("FirstName") or "").strip()
        middle = (row.get("MiddleName") or "").strip()
        last = (row.get("LastName") or "").strip()
        name = " ".join(p for p in (first, middle, last) if p and p != ".")
        din = (row.get("DIN") or "").strip()

        # Placeholder rows: DIN "", names ".", appointment 01/01/1900,
        # rows whose "DIN" is a PAN, and the company itself as an "FO User".
        # A live payload had 15 rows for a board of 6. Dropped, not counted.
        if not name or not din or len(din) != 8 or not din.isdigit():
            continue

        roles = row.get("MCAUserRole", []) or []
        roles = [r for r in roles if isinstance(r, dict)]

        # cessationDate and isDisqualified live INSIDE MCAUserRole, one
        # entry per directorship — not on the director row. The row carries
        # only the older "DirectorDisqualified".
        # Company master nests these in MCAUserRole; the director profile
        # endpoint puts them on the row. Both shapes are live.
        cessations = [r.get("cessationDate") for r in roles]
        if "cessationDate" in row:
            cessations.append(row.get("cessationDate"))
        still_serving = (not cessations) or any(is_blank(c) for c in cessations)
        ceased = next((parse_date(c) for c in cessations if not is_blank(c)), None)

        out.append(
            {
                "din": din,
                "pan": row.get("PAN"),
                "name": name,
                "designations": sorted({
                    str(r.get("designation")) for r in roles if r.get("designation")
                }),
                "other_companies": sorted({
                    str(r.get("companyName")) for r in roles
                    if r.get("companyName") and r.get("cin") != data.get("cin")
                }),
                "appointed_on": parse_date(row.get("dateOfAppointment")),
                # TRI-STATE. None = this response did not carry the fact,
                # which is not the same as "not disqualified". See
                # `_disqualification`.
                "disqualified": _disqualification(row, roles),
                "ceased_on": ceased,
                "still_serving": still_serving,
                # Year only — the source masks day and month. Age is derived
                # at render time so a stored row never goes stale.
                "birth_year": _birth_year(roles, row),
                "roles": roles,
            }
        )


    guard = ParseGuard("filesure.directors")
    # Compared against rows that LOOK like real people, so a payload of
    # nothing but MCA placeholder rows is reported as "no directors on
    # file" rather than as a parse failure.
    real_rows = [
        r for r in rows
        if isinstance(r, dict)
        and (r.get("FirstName") or r.get("LastName") or "").strip() not in ("", ".")
    ]
    guard.expect("din", raw=real_rows, parsed=[d["din"] for d in out if d["din"]],
                 hint="masterData.directorData[].DIN (8 digits)")
    guard.expect("name", raw=real_rows, parsed=[d["name"] for d in out if d["name"]],
                 hint="masterData.directorData[].FirstName / .MiddleName / .LastName")
    # NOT "neither field name is present". That voided a payload of 11
    # real directors because MCA's company master does not report s.164
    # standing at all — see `_disqualification`. The gap is only a gap
    # when the payload itself names the fact under something we do not
    # read, which `_unread_disqualification_fields` tests for.
    unread = _unread_disqualification_fields(rows)
    guard.expect(
        "disqualification flag",
        raw=unread,
        parsed=None,
        hint=f"the payload carries {', '.join(unread)}, which this adapter "
             f"does not read — the names it knows are DirectorDisqualified "
             f"on the row and isDisqualified inside MCAUserRole[]",
    )
    guard.raise_if_gaps(payload=data)
    return out


def normalise_charges(data: dict) -> dict:
    """dateOfSatisfaction is null for an OPEN charge — the headline fact."""
    rows = dig(data, "masterData", "indexChargesData", default=[]) or []
    open_charges, closed_charges = [], []
    for row in rows:
        if not isinstance(row, dict):
            continue
        satisfied_on = parse_date(row.get("dateOfSatisfaction"))
        status = str(row.get("chargeStatus") or "").strip().lower()
        charge = {
            "charge_id": row.get("chargeId"),
            "srn": row.get("SRN"),
            # "chargeAmount" does not exist. The field is "amount", and it
            # is a STRING.
            "amount": as_int(row.get("amount") or row.get("chargeAmount")),
            "holder": row.get("chName") or row.get("chargeHolderName"),
            "created_on": parse_date(row.get("dateOfCreation")),
            "modified_on": parse_date(row.get("dateOfModification")),
            "satisfied_on": satisfied_on,
            "status": row.get("chargeStatus"),
        }

        # An OPEN charge carries dateOfSatisfaction "" — an empty string,
        # not null. Classifying on `is None` filed every open charge as
        # satisfied: on the company that revealed this, nine live charges
        # worth ~₹730 Cr would have read as cleared. chargeStatus states it
        # outright, so that wins and the date is only a fallback.
        if status == "open":
            is_open = True
        elif status == "closed":
            is_open = False
        else:
            is_open = satisfied_on is None
        (open_charges if is_open else closed_charges).append(charge)
    result = {
        "open": open_charges,
        "closed": closed_charges,
        # as_int above means this adds rather than concatenating.
        "open_total": sum(c["amount"] or 0 for c in open_charges),
        "closed_total": sum(c["amount"] or 0 for c in closed_charges),
    }

    # No charges is a clean result and passes (raw block is empty too).
    # Rows present but unparsed amounts is the failure worth catching.
    guard = ParseGuard("filesure.charges")
    all_charges = open_charges + closed_charges
    guard.expect("charge_id", raw=rows,
                 parsed=[c["charge_id"] for c in all_charges if c["charge_id"]],
                 hint="masterData.indexChargesData[].chargeId")
    # NOT "no amount parsed from any row". A charge can be registered
    # without a disclosed amount — a modification entry, or a charge whose
    # value MCA does not publish — and one such row would have voided the
    # whole check, open charges and all. An open charge is the single most
    # material fact on this payload; discarding it because a figure was
    # absent is the worst available trade.
    #
    # Rows carrying an amount under a name this adapter does not read IS
    # the drift worth catching, so that is what is tested.
    amount_renamed = unread_keys_matching(rows, "amount", ("amount", "chargeamount"))
    guard.expect(
        "amount", raw=amount_renamed, parsed=None,
        hint=f"the charge rows carry {', '.join(amount_renamed)}, which this "
             f"adapter does not read — it knows "
             f"masterData.indexChargesData[].amount (a STRING)",
    )
    guard.raise_if_gaps(payload=data)
    return result


#: XBRL PREFIXES SEEN IN THE WILD.
#:
#: The reference document showed ``in-ca:``. A real AOC-4 extraction returns
#: ``ind-as:`` (taxonomy_id "ind-as-2017") — Ind AS filers, which is most of
#: the corporate universe. Reading only "in-ca:" gave revenue=None and
#: net_worth=None on a company that had filed perfectly good financials:
#: SCAN N3 could never rate, and risk rule r3 could never fire.
#:
#: So every lookup here is by LOCAL NAME, prefix stripped. Both taxonomies
#: use the same local names for the figures we need.
XBRL_PREFIXES = ("ind-as:", "in-ca:", "in-bse:")


def local_name(qname: str) -> str:
    """Strip the taxonomy prefix: "ind-as:Equity" -> "Equity"."""
    text = str(qname or "")
    return text.split(":", 1)[1] if ":" in text else text


#: LOCAL NAME → human label. Never assume a name is present.
XBRL_LABELS: dict[str, str] = {
    "RevenueFromOperations": "Revenue from operations",
    "OtherIncome": "Other income",
    "ProfitBeforeTax": "Profit before tax",
    "ProfitLossForPeriod": "Profit for the period",
    "Equity": "Equity / net worth",
    "NetWorthOfCompany": "Net worth (as reported)",
    "Assets": "Total assets",
    "Liabilities": "Total liabilities",
    "CashFlowsFromUsedInOperatingActivities": "Operating cash flow",
    "CashFlowsFromUsedInInvestingActivities": "Investing cash flow",
    "CashFlowsFromUsedInFinancingActivities": "Financing cash flow",
}

#: Net worth, in order of preference. A real payload carries BOTH
#: ``ind-as:Equity`` and ``in-ca:NetWorthOfCompany`` with the same value;
#: Equity is the computed statutory figure, so it wins.
NET_WORTH_NAMES = ("Equity", "NetWorthOfCompany")
REVENUE_NAMES = ("RevenueFromOperations",)


def normalise_financials(data: dict) -> dict:
    """XBRL triples into named figures. Values are raw rupees.

    This endpoint alone uses snake_case. A qname that is not present is
    simply absent from the result — never defaulted to zero, which would
    turn missing data into a reported figure of nil.
    """
    figures: dict[str, dict] = {}
    #: local name -> the figure, so lookups do not depend on the taxonomy.
    by_name: dict[str, dict] = {}
    for section in ("balance_sheet", "profit_and_loss", "cash_flow"):
        for triple in data.get(section, []) or []:
            if not isinstance(triple, dict):
                continue
            qname = triple.get("qname")
            if not qname:
                continue
            name = local_name(qname)
            figure = {
                "label": XBRL_LABELS.get(name, name),
                "value": triple.get("value"),
                "unit": triple.get("unit", "INR"),
                "section": section,
                # The qname is kept verbatim so a report can cite exactly
                # which taxonomy element the number came from.
                "qname": qname,
            }
            figures[qname] = figure
            # First prefix wins; both taxonomies carry the same value when
            # a figure appears twice, and XBRL_PREFIXES states the order.
            by_name.setdefault(name, figure)

    def _first(names: tuple[str, ...]):
        for name in names:
            value = dig(by_name, name, "value")
            if value is not None:
                return value
        return None

    revenue = _first(REVENUE_NAMES)
    equity = _first(NET_WORTH_NAMES)

    # Triples came back and were paid for. Neither figure parsing means an
    # unknown taxonomy, not a company that reported nothing.
    guard = ParseGuard("filesure.financials")
    guard.expect_any(
        "revenue / net worth",
        raw=figures,
        parsed=[revenue, equity],
        hint=f"looked for {REVENUE_NAMES + NET_WORTH_NAMES} under any prefix; "
             f"saw {sorted(by_name)[:8]}",
    )
    guard.raise_if_gaps(payload=data)
    return {
        # scope is stated because standalone vs consolidated changes the
        # numbers materially.
        "scope": data.get("filing_scope"),
        "period_start": data.get("period_start"),
        "period_end": data.get("period_end"),
        "taxonomy": data.get("taxonomy_id"),
        # metadata.source carries "filingDate" (ISO) in a real response, not
        # the documented "dateOfFiling". Both are read so this works either
        # way; parse_ddmmyyyy passes ISO through untouched.
        "filed_on": parse_date(
            dig(data, "metadata", "source", "filingDate")
            or dig(data, "metadata", "source", "dateOfFiling")
        ),
        "year": data.get("_resolved_year") or dig(data, "metadata", "source", "year"),
        "available_years": data.get("_available_years", []),
        "year_gaps": data.get("_year_gaps", []),
        "figures": figures,
        "revenue": revenue,
        "net_worth": equity,
        "positive_net_worth": (equity is not None and equity > 0),
    }
