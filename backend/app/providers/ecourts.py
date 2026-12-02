"""eCourtsIndia adapter — litigation exposure, via LegalCheck.

WHY LEGALCHECK AND NOT CASE SEARCH
----------------------------------
eCourtsIndia exposes case-level search across the Supreme Court, 37 High
Courts, District Courts, NCLT and NCLAT. Searching those directly by party
name looks like the obvious integration and is the wrong one.

A name-based court search is noisy in both directions. Common company names
return cases belonging to other companies; a vendor litigating under a
slightly different registered name returns nothing. Applying a fixed
penalty to a fuzzy name match means occasionally condemning the wrong
company, with no way for the analyst to tell that is what happened.

LegalCheck answers the same question and returns something case search
does not: an ``identity_confidence`` alongside the ``risk_band``. That is
the difference between a finding an analyst can defend and a number nobody
can explain. Its own documented example carries
``"purpose": "vendor_onboarding"``, and ``/legal-check/models`` reports
``supported_subject_types: ["individual", "company"]`` — which is what VBC
has, from the MCA legal name and CIN.

So LegalCheck is the SCORED check. Every other documented endpoint is
implemented too — case search, case detail, orders, refresh, cause lists,
enums, court structure — but as evidence an analyst reads, not as points.

Case Search carries one extra protection. Its parameter list was truncated
in the published documentation, so filter names are validated against
``/search/capabilities`` and a search that returns NOTHING while using an
unconfirmed filter is recorded as unexamined, never as "no cases". An empty
result from a malformed query and an empty result from a clean company look
identical from the outside, and only one of them may reach a report as good
news.

NOT IMPLEMENTED: the three Electoral endpoints. Electoral roll data is
personal data about private individuals, collected for another purpose, and
no SCAN parameter or risk rule reads it.

CONFIDENCE GATES SCORING
------------------------
``identity_confidence`` below ``ECI_MIN_IDENTITY_CONFIDENCE`` never produces
a fail. It produces a WARN that names the matched subject and asks for an
analyst. Penalising a vendor for a case belonging to a similarly-named
company is the class of error an audit product cannot defend, and the
provider hands us the number needed to avoid it.

ASYNC, INSIDE A SYNCHRONOUS RUN
-------------------------------
LegalCheck is a queued job — their example completes in about 68 seconds.
VBC has no job queue and nginx cuts the request at 120s, so this polls with
a hard budget and, if the report is not ready in time, records the check as
unavailable WITH THE CHECK CODE. A later run reads that code and fetches the
finished report instead of submitting again. Combined with the idempotency
key, that means a slow check costs money once, not once per attempt.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Iterable

from app.config import Settings
from app.providers.base import (
    HttpProvider,
    NotConfigured,
    ParseGuard,
    ProviderParseGap,
    ProviderRejected,
    ProviderUnavailable,
    Spend,
    dig,
    is_blank,
)

logger = logging.getLogger(__name__)

#: Below this, a match is reported for review and never scored as adverse.
#: 90.0 is the value in the provider's own example of a good match.
MIN_IDENTITY_CONFIDENCE = 75.0

#: Risk bands the provider returns, worst first.
BAND_HIGH = "HIGH"
BAND_MEDIUM = "MEDIUM"
BAND_LOW = "LOW"

#: Terminal job states.
DONE = ("completed", "failed", "error", "cancelled")

#: Name filters, which `/search/capabilities` does not list among its
#: field arrays. It advertises them under `multiValueNameParams` —
#: CAPITALISED, as "Litigants", "Petitioners" and so on. The capitalised
#: spelling does not work. The lowercase one does. Confirmed 13 Nov 2026
#: against production: `litigants=State Bank of India` returned 100,273
#: populated rows; `Litigants=` returned nothing with no error.
#:
#: `litigants` matches EITHER side in one call, which is what a vendor
#: check needs — a company can be respondent in one matter and petitioner
#: in the next.
#:
#: This replaces CONFIRMED_UNLISTED_FILTERS, which whitelisted `parties`
#: on the strength of a 200 seen on 2026-09-07. That behaviour is gone:
#: v1 `/search?parties=` no longer filters and no longer errors. It
#: IGNORES the parameter and returns the first page of all 352 million
#: cases in the index, every row a hollow stub. The whitelist did not
#: merely stop helping — it suppressed the capability check that would
#: have caught the change. Nothing goes in here without a captured
#: response, and a captured response expires.
NAME_FILTERS: frozenset[str] = frozenset({
    "litigants", "petitioners", "respondents", "advocates", "judges",
})

#: Companion to the name filters. Values: all · any · phrase · fuzzy.
#:
#: THE DEFAULT IS `all` — every word must match — and that default is a
#: false-negative machine for this product. VBC searches the MCA legal
#: name by design, so the query is "FLAMINGO INFINITE PRIVATE LIMITED"
#: while the court clerk typed "FLAMINGO INFINITE PVT LTD". Under `all`
#: that is a miss, and a miss prints as "no cases found" — the single
#: most reassuring sentence this product can produce, and the one it
#: must never produce from a query that could not have succeeded.
NAME_MATCH_MODES: frozenset[str] = frozenset({"all", "any", "phrase", "fuzzy"})


class EcourtsProvider(HttpProvider):
    """The full documented surface: cases, orders, cause lists, LegalCheck."""

    name = "ecourts"

    def __init__(self, settings: Settings | None = None, client=None,
                 spend: Spend | None = None):
        super().__init__(settings, client)
        self.spend = spend or Spend()
        #: Cached capability catalog — free to fetch, wasteful to refetch.
        self._capabilities: dict | None = None

    # -----------------------------------------------------------------

    def _require_key(self) -> None:
        if not self.settings.ecourts_configured:
            raise NotConfigured(
                "eCourtsIndia has no API token configured. Set "
                "VBC_ECOURTS_API_KEY. Until then the court check reports "
                "not_configured — which is not the same as a vendor having "
                "no litigation against it."
            )

    def _url(self, path: str) -> str:
        return f"{self.settings.ecourts_base_url.rstrip('/')}/{path.lstrip('/')}"

    def _headers(self, extra: dict | None = None) -> dict:
        headers = {"Authorization": f"Bearer {self.settings.ecourts_api_key}"}
        if extra:
            headers.update(extra)
        return headers


    # -----------------------------------------------------------------
    # Paid calls
    # -----------------------------------------------------------------

    def _paid(self, endpoint: str, paisa: int, method: str, url: str,
              *, units: int = 1, **kwargs):
        """Guard, call, record — in that order, in one place.

        Nothing in this adapter called `guard_paid` until 14 Sep 2026, and
        every price sat at 0. Either alone disarms the guard: it returns
        immediately at `paisa <= 0`, and a guard never invoked cannot fire.
        Together they meant `VBC_ALLOW_PAID_CALLS=false` did not stop a
        single eCourts call, and four paid endpoints — orders, refresh,
        cause list, hearings batch — recorded no spend at all. A run could
        bill real money and report ₹0.00 while claiming paid calls were off.

        This is ONE method rather than a guard-then-record pair on purpose.
        The pair was written first and immediately got half-applied: every
        new endpoint had the guard and none had the record, so the guard
        worked and the ledger stayed empty. A pair that must be used twice
        will eventually be used once.

        Order matters and is the whole contract:

        * the guard runs BEFORE the request — a refusal after the money is
          gone is a log line, not a guard;
        * the spend is recorded AFTER a success — a 500 must not appear in
          the ledger as money spent.

        `units` is for endpoints that bill per item rather than per request:
        the cause-list batch charges per distinct CNR, so ten CNRs is ten
        charges inside one call.
        """
        total = max(paisa, 0) * max(units, 1)
        self.guard_paid(endpoint, total)
        response = self.request(method, url, **kwargs)
        self.spend.record(endpoint, paisa=total)
        return response

    # -----------------------------------------------------------------
    # Free — capability discovery
    # -----------------------------------------------------------------

    def models(self) -> dict:
        """Which LegalCheck models exist and what subjects they accept.

        Free. Worth calling before a company check to confirm the account's
        model still lists ``company`` — a model that quietly dropped it
        would otherwise fail deep inside a paid submit.
        """
        self._require_key()
        response = self.request("GET", self._url("legal-check/models"),
                                headers=self._headers())
        data = (response.payload or {}).get("data") or {}
        models = data.get("models") or []
        return {
            "models": models,
            "supports_company": any(
                "company" in (m.get("supported_subject_types") or [])
                for m in models if isinstance(m, dict)
            ),
        }

    # -----------------------------------------------------------------
    # The check
    # -----------------------------------------------------------------

    def submit_legal_check(
        self,
        *,
        subject_name: str,
        idempotency_key: str,
        client_ref_no: str,
        subject_type: str = "company",
        aliases: list[str] | None = None,
        addresses: list[str] | None = None,
        cin: str | None = None,
        pan: str | None = None,
        directors: list[str] | None = None,
        father_name: str | None = None,
        date_of_birth: str | None = None,
        # None means "whatever VBC_ECOURTS_CHECK_MODEL says". NOT a
        # literal default: a model name hardcoded here needs a deploy to
        # change, and on 2026-12-02 the provider stopped recognising the
        # one that was written in. See config.ecourts_check_model.
        model: str | None = None,
        notes: str = "",
    ) -> dict:
        """Queue a check. Returns the code needed to collect the report.

        The idempotency key is not decoration: this costs money and the
        submit may be retried by the HTTP layer. A stable key — vendor id
        plus attempt — means a retry collects the existing job rather than
        starting a second one.

        THE NAME FIELD DEPENDS ON THE SUBJECT TYPE
        ------------------------------------------
        This is what made every submission fail with `400 VALIDATION_ERROR`
        and an empty `details[]`. The body was otherwise correct, and six
        structurally different attempts all carried the same mistake:

            individual  ->  subject.name
            company     ->  subject.company_name

        `subject.name` on a company submission is not a name the API
        recognises, so it read as a company with no name at all. The empty
        `details[]` is why this cost six attempts to find rather than one.

        IDENTITY IS THE WHOLE POINT OF THIS CHECK
        -----------------------------------------
        LegalCheck returns a risk band beside an `identity_confidence`
        score, and that score is what makes the finding defensible — a name
        match alone occasionally condemns the wrong company. So every
        identifier VBC already holds is sent: the CIN especially, which is
        unique where a name is not.
        """
        self._require_key()
        if is_blank(subject_name):
            raise ValueError(
                "A legal check needs a subject name. For a company use the "
                "MCA legal name, not the trade name — the courts use the "
                "registered one."
            )

        company = str(subject_type).strip().lower() == "company"
        subject: dict = (
            {"company_name": subject_name.strip()} if company
            else {"name": subject_name.strip()}
        )

        if aliases:
            subject["aliases"] = [a for a in aliases if not is_blank(a)]
        if addresses:
            # Same list, different key by subject type — the API separates
            # where a person has lived from where a company is registered.
            key = "registered_addresses" if company else "addresses"
            subject[key] = [a for a in addresses if not is_blank(a)]
        if company:
            if not is_blank(cin):
                subject["cin"] = str(cin).strip().upper()
            if not is_blank(pan):
                subject["pan"] = str(pan).strip().upper()
            if directors:
                subject["directors"] = [d for d in directors if not is_blank(d)]
        else:
            if not is_blank(father_name):
                subject["father_name"] = str(father_name).strip()
            if not is_blank(date_of_birth):
                subject["date_of_birth"] = str(date_of_birth).strip()
        if notes:
            subject["notes"] = notes

        model = (model or self.settings.ecourts_check_model or "").strip()
        if not model:
            raise NotConfigured(
                "No LegalCheck model is configured. Set "
                "VBC_ECOURTS_CHECK_MODEL to a value from "
                "GET /legal-check/models and restart. Until then this "
                "check reports not_configured, which is not the same as "
                "a vendor having no litigation."
            )

        try:
            response = self._paid(
                "ecourts.legal-check", self.settings.ecourts_check_paisa,
                "POST", self._url("legal-check"),
                headers=self._headers({
                    "Content-Type": "application/json",
                    "Idempotency-Key": idempotency_key,
                }),
                json={
                    "subject_type": subject_type,
                    "subject": subject,
                    "config": {
                        "model": model,
                        "purpose": "vendor_onboarding",
                        "client_ref_no": client_ref_no,
                    },
                },
            )
        except ProviderRejected as exc:
            # SAY WHICH SETTING, AND WHERE THE VALUES COME FROM.
            #
            # The bare message was "HTTP 400 — UNKNOWN_MODEL: The
            # requested model is not supported", which tells the reader
            # something is wrong and not one thing they can do. The
            # model is now a setting precisely so the answer is an .env
            # line, and the error should say so rather than leaving it
            # to be discovered in the source.
            if "UNKNOWN_MODEL" in str(exc).upper():
                raise ProviderRejected(
                    f"{exc} · The model is VBC_ECOURTS_CHECK_MODEL, "
                    f"currently {model!r}. List the values this account "
                    f"accepts with GET /legal-check/models — it is free — "
                    f"then set it in .env and restart. No deploy is "
                    f"needed, and nothing was charged for this refusal.",
                    status=getattr(exc, "status", None),
                    payload=getattr(exc, "payload", None),
                ) from exc
            raise

        data = (response.payload or {}).get("data") or {}
        code = data.get("code")
        guard = ParseGuard("ecourts.submit")
        guard.expect("check code", raw=data, parsed=code,
                     hint="data.code · without it the report cannot be collected")
        guard.raise_if_gaps(payload=response.payload)
        return {"code": code, "status": data.get("status"), "raw": data}

    def check_status(self, code: str) -> dict:
        self._require_key()
        response = self.request("GET", self._url(f"legal-check/{code}"),
                                headers=self._headers())
        data = (response.payload or {}).get("data") or {}
        progress = data.get("progress") or {}
        return {
            "code": data.get("code", code),
            "status": str(data.get("status") or "").lower(),
            "stage": data.get("current_stage"),
            "completed": progress.get("completed"),
            "total": progress.get("total"),
            "error": data.get("error"),
        }

    def report(self, code: str, *, min_score: int | None = None,
               verbosity: str = "standard") -> dict:
        """The finished check, normalised.

        ``min_score`` is a match-confidence floor applied by the provider.
        It is recorded in the result because it changes what the report
        contains — a score computed against one floor is not comparable to
        one computed against another, and an audit trail that cannot
        reproduce its own inputs is not one.
        """
        self._require_key()
        params: dict = {"verbosity": verbosity}
        if min_score is not None:
            params["min_score"] = min_score

        response = self.request("GET", self._url(f"legal-check/{code}/report"),
                                headers=self._headers(), params=params)
        data = (response.payload or {}).get("data") or {}

        band = str(data.get("risk_band") or "").upper()
        confidence = _as_float(data.get("identity_confidence"))

        guard = ParseGuard("ecourts.report")
        guard.expect("risk band", raw=data, parsed=band,
                     hint="risk_band · the only field that scores")
        guard.expect_any(
            "identity confidence", raw=data, parsed=[confidence],
            hint="identity_confidence · gates whether the band may score at all",
        )
        guard.raise_if_gaps(payload=response.payload)

        matches = _matches(data)
        return {
            "code": data.get("code", code),
            "schema_version": data.get("schema_version"),
            "model": data.get("model"),
            "engine_version": data.get("engine_version"),
            "status": data.get("status"),
            "requested_at": data.get("requested_at"),
            "completed_at": data.get("completed_at"),
            "client_ref_no": data.get("client_ref_no"),
            "subject": data.get("subject") or {},
            "risk_band": band,
            "identity_confidence": confidence,
            #: The floor this report was produced under. Stored so an old
            #: score can be reproduced against the same inputs.
            "min_score_applied": min_score,
            "matches": matches,
            "match_count": len(matches),
            "confident": (
                confidence is not None and confidence >= MIN_IDENTITY_CONFIDENCE
            ),
        }

    def run_legal_check(
        self,
        *,
        subject_name: str,
        idempotency_key: str,
        client_ref_no: str,
        existing_code: str | None = None,
        subject_type: str = "company",
        aliases: list[str] | None = None,
        addresses: list[str] | None = None,
        cin: str | None = None,
        pan: str | None = None,
        directors: list[str] | None = None,
        min_score: int | None = None,
    ) -> dict:
        """Submit (or resume), poll to a budget, and collect the report.

        ``existing_code`` resumes a check a previous run paid for and did
        not finish. Passing it skips the submit entirely — the alternative
        is paying twice for the same answer because the first attempt ran
        out of wall-clock.
        """
        code = existing_code
        if not code:
            code = self.submit_legal_check(
                subject_name=subject_name,
                idempotency_key=idempotency_key,
                client_ref_no=client_ref_no,
                subject_type=subject_type,
                aliases=aliases,
                addresses=addresses,
                # Forwarded, not dropped. The report's identity_confidence
                # is what makes this check defensible, and a CIN is unique
                # where a company name is not.
                cin=cin,
                pan=pan,
                directors=directors,
            )["code"]

        deadline = time.monotonic() + self.settings.ecourts_poll_budget_seconds
        interval = self.settings.ecourts_poll_interval_seconds
        last: dict = {}

        while True:
            last = self.check_status(code)
            if last["status"] in DONE:
                break
            if time.monotonic() >= deadline:
                # Not a failure — an unfinished job. The code is raised with
                # the error so the runner can store it and resume later.
                raise LegalCheckPending(
                    f"Legal check {code} was still {last['status'] or 'queued'} "
                    f"after {self.settings.ecourts_poll_budget_seconds:.0f}s "
                    f"(stage {last.get('stage') or 'unknown'}, "
                    f"{last.get('completed')}/{last.get('total')} done). "
                    f"The check is paid for and still running — the next run "
                    f"collects the report using this code rather than "
                    f"submitting again.",
                    code=code,
                )
            time.sleep(interval)

        if last["status"] != "completed":
            raise ProviderUnavailable(
                f"Legal check {code} ended as '{last['status']}'"
                + (f" — {last['error']}" if last.get("error") else "")
            )

        result = self.report(code, min_score=min_score)
        result["resumed"] = bool(existing_code)
        return result


    # -----------------------------------------------------------------
    # Cases
    # -----------------------------------------------------------------

    def search_capabilities(self) -> dict:
        """What Case Search actually supports. Free, and cached per instance.

        This is not a nicety. The published Case Search parameter list was
        truncated, so the only trustworthy source for which filters exist is
        the provider itself. Everything ``case_search`` accepts is checked
        against this.
        """
        self._require_key()
        if self._capabilities is not None:
            return self._capabilities
        response = self.request("GET", self._url("search/capabilities"),
                                headers=self._headers())
        data = (response.payload or {}).get("data") or {}
        fields: set[str] = set()
        for key in ("sortableFields", "facetableFields", "projectableFields",
                    "presenceFilterableFields", "filterableFields",
                    "searchableFields", "queryableFields",
                    #: The real catalogue's spelling, captured 13 Nov 2026.
                    #: `presenceFilterableFields` above was a guess at this
                    #: name and has never matched anything.
                    "existsFilterableFields"):
            value = data.get(key)
            if isinstance(value, list):
                fields.update(str(v) for v in value)
        self._capabilities = {
            "raw": data,
            "fields": sorted(fields),
            "name_match_modes": data.get("nameMatchModes") or data.get("name_match_modes"),
            "court_levels": data.get("courtLevels") or data.get("court_levels"),
            "limits": data.get("limits"),
        }
        return self._capabilities

    def case_search(self, **filters) -> dict:
        """Search cases by whatever filters the provider says it supports.

        Filter names are passed through rather than hard-coded, because the
        documentation did not publish the full list. Two protections make
        that safe:

        * every key is checked against ``search_capabilities()`` and an
          unknown one raises immediately, naming the valid fields — instead
          of being silently ignored by the server;
        * a search whose RESULTS DO NOT NAME THE SUBJECT is reported as a
          parse gap, never as "no cases". See `_subject_is_named` — that
          check, not any field in the response, is what proves the filter
          was applied.

        ON `/v2/search`. v1 `/search` is deprecated and, worse, broken for
        this use: it ignores an unknown name filter instead of rejecting
        it, and answers with the first page of all 352 million cases.
        `/search/capabilities` names the correct path itself, under
        `v2Search.searchPath`.
        """
        self._require_key()
        params = {k: v for k, v in filters.items() if not is_blank(v)}
        if not params:
            raise ValueError("case_search needs at least one filter.")

        mode = str(params.pop("nameMatchMode", "")
                   or self.settings.ecourts_name_match_mode or "").strip()
        names = {k: v for k, v in params.items() if k in NAME_FILTERS}
        if names:
            if mode and mode not in NAME_MATCH_MODES:
                raise ValueError(
                    f"nameMatchMode {mode!r} is not one of "
                    f"{sorted(NAME_MATCH_MODES)}."
                )
            if mode:
                params["nameMatchMode"] = mode

        known = set(self.search_capabilities()["fields"]) | NAME_FILTERS
        unverified = sorted(k for k in params
                            if known and k not in known and k != "nameMatchMode")
        if known and unverified and self.settings.ecourts_strict_search:
            raise ValueError(
                f"Case Search filter(s) {unverified} are not in this account's "
                f"capability catalog. Supported: {sorted(known)}. Set "
                f"VBC_ECOURTS_STRICT_SEARCH=false to send them anyway."
            )

        response = self._paid("ecourts.search", self.settings.ecourts_search_paisa,
                              "GET", self._url("v2/search"),
                                headers=self._headers(), params=params)

        data = (response.payload or {}).get("data") or {}
        results = data.get("results")
        if not isinstance(results, list):
            guard = ParseGuard("ecourts.search")
            guard.expect("results", raw=data, parsed=results,
                         hint="data.results[] · the case list")
            guard.raise_if_gaps(payload=response.payload)
            results = []

        rows = [_case_row(r) for r in results if isinstance(r, dict)]

        # THE GUARD THAT HOLDS.
        #
        # Rows came back; do they belong to who we asked about? When
        # `parties` silently stopped filtering, twenty rows arrived naming
        # twenty strangers and nothing noticed. `activeFilters` does not
        # help — a SUCCESSFUL v2 search returns `activeFilters: []` too,
        # because it echoes facet filters only, never name parameters.
        #
        # So the test is the content, which depends on no provider field
        # and therefore survives the next API change: if we searched for a
        # name and not one row on the page names anybody resembling it,
        # the filter was not applied. Unexamined — never "no cases".
        if rows and names and not any(
            _subject_is_named(row, names.values()) for row in rows
        ):
            named = sum(
                1 for row in rows
                if (row.get("petitioners") or row.get("respondents"))
            )
            why = (
                "every row is a bare identifier with no parties at all, "
                "which is what the index returns when it is not filtering"
                if not named else
                "the rows name other parties entirely"
            )
            raise ProviderParseGap(
                f"Case Search returned {len(rows)} row(s) for "
                f"{sorted(names.values())} and {why}. The name filter was "
                f"not applied, so this is NOT a finding about the subject "
                f"and NOT an absence of litigation — it is unexamined. "
                f"Check the parameter names against "
                f"GET /search/capabilities before paying for it again.",
                payload=response.payload,
            )

        if not results and unverified:
            raise ProviderParseGap(
                f"Case Search returned no results for a query using "
                f"unconfirmed filter(s) {unverified}. That is indistinguishable "
                f"from a company with no litigation, so it is recorded as "
                f"unexamined rather than clean. Check "
                f"GET /search/capabilities for the supported field names.",
                payload=response.payload,
            )

        return {
            "query": params,
            "name_match_mode": params.get("nameMatchMode"),
            "unverified_filters": unverified,
            "results": rows,
            "count": len(results),
            #: v2 calls it `totalHits`; the v1 spellings are kept because a
            #: `total` of None read on screen as "unknown" rather than as a
            #: field we were looking for under the wrong name.
            "total": next(
                (data[k] for k in ("totalHits", "total", "totalCount")
                 if data.get(k) is not None),
                None,
            ),
            #: A LOWER BOUND, not a count, when the server truncates. It
            #: says so by setting facetMode to "full" — documented, and the
            #: difference between "about 100,000" and "100,273".
            "total_is_lower_bound": data.get("facetMode") == "full",
        }

    def case_search_names(self, names: list[str], **filters) -> dict:
        """Search SEVERAL spellings of one party, and merge the hits.

        WHY MORE THAN ONE SPELLING.

        Cause-list entries are typed by court clerks, so one company turns
        up as "Meridian Packaging Pvt Ltd", "Meridian Packaging Private
        Limited", "M/s Meridian Packaging" and "Meridian Pkg P Ltd" across
        four courts. Searching a single string finds one of those and
        reports the other three as absent — and "no cases found" is the
        most reassuring sentence this product can print, so it is the one
        that must not be produced by a thin query.

        EACH NAME IS A PAID CALL. Two spellings is two charges, so the
        caller passes the distinct ones and this returns `searched` for
        the screen to show what was bought.

        Deduplicated BY CNR, which is the case's own identifier: the same
        case found under two spellings is one case, and counting it twice
        would overstate exposure in the same breath as the wider search
        was meant to measure it honestly.
        """
        wanted = []
        for name in names:
            cleaned = str(name or "").strip()
            if cleaned and cleaned.casefold() not in {
                w.casefold() for w in wanted
            }:
                wanted.append(cleaned)
        if not wanted:
            raise ValueError("case_search_names needs at least one name.")

        merged: dict[str, dict] = {}
        # A row with no CNR cannot be deduplicated against anything, so it
        # is kept under a key of its own rather than silently dropped or
        # collapsed with its neighbours.
        loose: list[dict] = []
        searched: list[dict] = []
        unverified: list[str] = []

        for name in wanted:
            one = self.case_search(litigants=name, **filters)
            unverified = one.get("unverified_filters") or unverified
            fresh = 0
            for row in one["results"]:
                cnr = str(row.get("cnr") or "").strip()
                if not cnr:
                    loose.append({**row, "matched_name": name})
                    fresh += 1
                elif cnr not in merged:
                    merged[cnr] = {**row, "matched_name": name}
                    fresh += 1
            searched.append({
                "name": name, "hits": one["count"], "new": fresh,
                "total": one.get("total"),
            })

        results = list(merged.values()) + loose
        return {
            "searched": searched,
            "names": wanted,
            "calls": len(wanted),
            "query": {"litigants": wanted, **{k: v for k, v in filters.items() if v}},
            "unverified_filters": unverified,
            "results": results,
            "count": len(results),
            # The provider's own total, from the LAST query only. Summing
            # the per-name totals would double-count the overlap this
            # method exists to remove.
            "total": searched[-1]["total"] if searched else None,
        }

    def case_detail(self, cnr: str) -> dict:
        """Everything about one case, by CNR.

        Rewritten against a real payload. The reference examples were thin
        and three things in the live response would have been read wrongly:

        * ``data.files`` is an OBJECT wrapping the array — ``{"files":
          {"files": [...]}}`` — so treating it as a list silently produced a
          dict where a list was expected.
        * order documents carry no ``filename``; the key is ``orderUrl``,
          holding a bare name like ``order-1.pdf``.
        * ``files[].aiAnalysis`` is present in THIS response. Provider model
          output arrives whether or not the AI endpoint is called — see
          ``provider_model_content`` below.
        """
        self._require_key()
        cnr = _cnr(cnr)
        response = self._paid("ecourts.case", self.settings.ecourts_case_paisa,
                              "GET", self._url(f"case/{cnr}"),
                                headers=self._headers())

        data = (response.payload or {}).get("data") or {}
        primary = data.get("courtCaseData") or {}
        case = _merge_case_blocks(data)
        guard = ParseGuard("ecourts.case_detail")
        guard.expect("case data", raw=data, parsed=case,
                     hint="data.courtCaseData")
        guard.expect_any(
            "case status", raw=case,
            parsed=[case.get("caseStatus"), case.get("disposalType")],
            hint="caseStatus / disposalType · whether the matter is live",
        )
        # DISPOSED WITHOUT A DISPOSAL TYPE IS NOT AN ANSWER.
        #
        # "Disposed" covers a withdrawal and a conviction alike, so the
        # TYPE is the finding and the status alone is close to useless.
        # Until 13 Nov 2026 this field read `courtCaseData.disposalType`,
        # which does not exist — on the captured NCLT response it lives in
        # `tribunalCaseData` — so every disposed case reported its status
        # with no type and nothing noticed, because the guard above was
        # satisfied by `caseStatus`.
        if str(case.get("caseStatus") or "").upper() == "DISPOSED":
            guard.expect_any(
                "disposal type", raw=data,
                parsed=[case.get("disposalType"), case.get("disposalTypeRaw")],
                hint="disposalType · a withdrawal and a conviction are "
                     "both DISPOSED, and only one is good news",
            )
        guard.raise_if_gaps(payload=response.payload)

        files = _files_list(data)
        labels = dig(data, "descriptions", "enumLookup", default={}) or {}

        return {
            "cnr": cnr,
            # ---- what an analyst needs to judge the matter ---------------
            "case_number": case.get("caseNumber"),
            "case_type": case.get("caseType"),
            "case_type_label": _label(labels, "caseType", case.get("caseType")),
            "case_type_sub": _tidy(case.get("caseTypeSub")),
            "case_status": case.get("caseStatus"),
            #: DISPOSED is not the same as cleared. The disposal TYPE is the
            #: fact — "DISMISSED_AS_WITHDRAWN" and a conviction are both
            #: "disposed", and only one of them is good news for a vendor.
            "disposal_type": case.get("disposalType"),
            "disposal_type_raw": case.get("disposalTypeRaw"),
            "contested_status": case.get("contestedStatus"),
            "is_pending": str(case.get("caseStatus") or "").upper() == "PENDING",
            "petitioners": case.get("petitioners") or [],
            "respondents": case.get("respondents") or [],
            "acts_and_sections": case.get("actsAndSections"),
            "case_category": case.get("caseCategoryFacetPath"),
            "has_fir": bool(case.get("firDetails")),
            "police_station": dig(case, "firDetails", "policeStation"),
            # ---- timeline ------------------------------------------------
            "filing_date": case.get("filingDate"),
            "registration_date": case.get("registrationDate"),
            "first_hearing_date": case.get("firstHearingDate"),
            "next_hearing_date": case.get("nextHearingDate"),
            "decision_date": case.get("decisionDate"),
            "case_duration_days": case.get("caseDurationDays"),
            #: EVERY HEARING THE COURT HAS HELD, with its date, its purpose
            #: and the judges who sat. Read from the payload since
            #: 2026-12-02; before that the screen showed `hearing_count` —
            #: the number 8 — and discarded the eight rows behind it. A
            #: case's history IS the hearings: six adjournments in a row
            #: and six substantive hearings are both "8", and they describe
            #: opposite matters.
            "hearing_history": case.get("historyOfCaseHearings") or [],
            "last_hearing_date": case.get("lastDateOfHearing"),
            #: Where the matter actually STANDS, as opposed to whether it
            #: is open. `case_status` says PENDING; this says ADJOURN.
            "stage_of_case": case.get("stageOfCase"),
            "stage_of_case_raw": case.get("stageOfCaseRaw"),
            "filing_to_first_hearing_days": case.get("filingToFirstHearingDays"),
            # ---- who appeared --------------------------------------------
            "petitioner_advocates": case.get("petitionerAdvocates") or [],
            "respondent_advocates": case.get("respondentAdvocates") or [],
            # ---- things attached to the matter ---------------------------
            #: All empty on the consumer complaint captured on 2026-12-02,
            #: and none of them is empty by nature. A linked case or a
            #: caveat changes what the matter is; counting them costs
            #: nothing and their absence is then a stated absence.
            "linked_cases": case.get("linkCases") or [],
            "tagged_matters": case.get("taggedMatters") or [],
            "notices": case.get("notices") or [],
            "caveats": case.get("caveatDetails") or [],
            "filed_documents": case.get("filedDocuments") or [],
            "bench_name": case.get("benchName"),
            # ---- court ---------------------------------------------------
            "court_name": case.get("courtName"),
            "court_code": case.get("courtCode"),
            "court_label": _label(labels, "courtCode", case.get("cnrCourtCode")),
            "state": case.get("state"),
            "district": case.get("district"),
            # ---- documents -----------------------------------------------
            "judgment_orders": case.get("judgmentOrders") or [],
            "interim_orders": case.get("interimOrders") or [],
            "order_count": case.get("orderCount"),
            "judgment_count": case.get("judgmentCount"),
            "hearing_count": case.get("hearingCount"),
            #: Interlocutory applications. NOT a clerical detail: the
            #: captured NCLT matter carries 33 of them, which is the
            #: difference between a dormant file and a live, heavily
            #: contested dispute. Nothing read it before 13 Nov 2026
            #: because it sits in the second block.
            "ia_count": case.get("iaCount"),
            "interlocutory_applications": case.get("interlocutoryApplications") or [],
            "files": files,
            #: True when the response already carries provider MODEL output.
            #: It does so on this endpoint, unasked. Scope decision #1 says
            #: "no LLM anywhere" — that rule needs restating as "VBC runs no
            #: model" or this response violates it on arrival.
            "provider_model_content": any(
                isinstance(f, dict) and f.get("aiAnalysis") for f in files
            ),
            "data_last_modified": dig(data, "entityInfo", "dateModified"),
            #: The provider's own `courtCaseData`, UNMERGED. The evidence
            #: tier must stay what the provider sent — merging is our
            #: reading of it, and the two must not be confused where an
            #: analyst goes to check our working.
            "court_case_data": primary,
            #: The merged view the fields above were read from, so a
            #: disagreement between a field and the raw block can be
            #: traced without re-reading the payload.
            "case_merged": case,
        }

    def order_download(self, cnr: str, filename: str) -> dict:
        """File reference for one order. Returns metadata, not the bytes."""
        self._require_key()
        response = self._paid(
            "ecourts.order", self.settings.ecourts_order_paisa,
            "GET", self._url(f"case/{_cnr(cnr)}/order/{filename}"),
            headers=self._headers(),
        )
        return (response.payload or {}).get("data") or {}

    def order_markdown(self, cnr: str, filename: str, *, signed: bool = True) -> dict:
        """Order as markdown plus a base64 PDF.

        ``signed=True`` returns the watermarked certified true copy. The
        provider's own note is worth heeding: the full order text is already
        in ``case_detail`` under ``files[].markdownContent``, so this is only
        worth paying for when the watermarked PDF is needed for submission.
        """
        self._require_key()
        response = self._paid(
            "ecourts.order-md", self.settings.ecourts_order_paisa,
            "GET", self._url(f"case/{_cnr(cnr)}/order-md/{filename}"),
            headers=self._headers(),
            params=None if signed else {"signed": "false"},
            # DOCUMENTED AT UP TO 300 SECONDS — it renders a watermarked
            # PDF before answering. The default 30s client timeout gave
            # up long before that, and gave up AFTER the charge: eCourts
            # bills on accepting the request, not on our reading the
            # reply. So the money went, the document was discarded, and
            # the run recorded a timeout that read as the provider's
            # fault rather than ours.
            timeout=self.settings.http_slow_timeout_seconds,
        )
        data = (response.payload or {}).get("data") or {}
        return {
            "cnr": cnr,
            "filename": filename,
            "signed": signed,
            # May be null when conversion failed — documented behaviour, and
            # NOT the same as an order with no text.
            "markdown": data.get("markdownContent"),
            "markdown_available": data.get("markdownContent") is not None,
            "pdf_base64": data.get("pdfBase64"),
        }

    def order_ai(self, cnr: str, filename: str) -> dict:
        """Extracted text plus the provider's structured analysis.

        NOTE FOR VBC. Locked scope decision #1 is "no LLM anywhere", and the
        report is deterministic template assembly. The analysis returned here
        is model-generated — on eCourts' side, not ours. That is defensible
        (it is a sourced provider field like any other), but it is a decision
        to make deliberately rather than discover later, which is why this
        method is available and no check calls it by default.
        """
        self._require_key()
        response = self._paid(
            "ecourts.order-ai", self.settings.ecourts_order_paisa,
            "GET", self._url(f"case/{_cnr(cnr)}/order-ai/{filename}"),
            headers=self._headers(),
            # Documented at 10–60 seconds; the model runs before the
            # reply. Same reasoning as order-md above — the top of that
            # range is already over the 30s default.
            timeout=self.settings.http_slow_timeout_seconds,
        )
        data = (response.payload or {}).get("data") or {}
        core = dig(data, "aiAnalysis", "foundational_metadata",
                   "core_case_identifiers", default={}) or {}
        return {
            "cnr": cnr,
            "filename": filename,
            "extracted_text": data.get("extractedText"),
            "case_type": core.get("case_type"),
            "case_sub_type": core.get("case_sub_type"),
            "court_name": core.get("court_name"),
            "case_number_primary": core.get("case_number_primary"),
            "ai_analysis": data.get("aiAnalysis") or {},
            #: Flagged so the report can distinguish provider-model output
            #: from registry fact.
            "provider_model_generated": True,
        }

    def case_refresh(self, cnr: str) -> dict:
        """Ask the provider to re-pull one case. Async — 202, then wait."""
        self._require_key()
        response = self._paid("ecourts.case-refresh", self.settings.ecourts_refresh_paisa,
                              "POST", self._url(f"case/{_cnr(cnr)}/refresh"),
                                headers=self._headers())
        data = (response.payload or {}).get("data") or {}
        return {
            "cnr": cnr,
            "status": data.get("status"),
            "estimated_time": data.get("estimatedTime"),
            "message": data.get("message"),
        }

    def bulk_refresh(self, cnrs: list[str]) -> dict:
        """Re-scrape 2-50 cases in one request. BILLED PER CNR.

        No check reaches this today. Guarded anyway: an unguarded paid
        method sitting in an adapter is one wiring-up away from spending
        money nobody authorised, and that is exactly how every eCourts call
        came to bypass `guard_paid` in the first place.
        """
        self._require_key()
        unique = list(dict.fromkeys(_cnr(c) for c in cnrs if c))
        if not unique:
            return {"refreshed": [], "queued": [], "invalid": []}

        response = self._paid(
            "ecourts.bulk-refresh", self.settings.ecourts_refresh_paisa,
            "POST", self._url("case/bulk-refresh"),
            units=len(unique),
            headers=self._headers({"Content-Type": "application/json"}),
            json={"cnrs": unique},
        )
        data = (response.payload or {}).get("data") or {}
        # Three outcomes, not two — an invalid CNR is neither refreshed nor
        # queued, and dropping that list loses the only sign of a bad input.
        return {
            "refreshed": data.get("refreshed") or [],
            "queued": data.get("queued") or [],
            "invalid": data.get("invalid") or [],
        }

    def bulk_refresh_status(self, cnrs: list[str]) -> dict:
        self._require_key()
        response = self.request(
            "POST", self._url("case/bulk-refresh-status"),
            headers=self._headers({"Content-Type": "application/json"}),
            json={"cnrs": list(cnrs)},
        )
        data = (response.payload or {}).get("data") or {}
        rows = data.get("results") or []
        return {
            "results": [r for r in rows if isinstance(r, dict)],
            "by_cnr": {r.get("cnr"): r.get("status")
                       for r in rows if isinstance(r, dict)},
        }

    def enums(self, types: str = "caseStatus,benchType") -> dict:
        """Live enum reference. Free of charge, but authenticated.

        The docs show this with no Authorization header; the server returns
        401 INVALID_TOKEN without one. Confirmed by direct call.

        The docs also show data.<type>[]; the live shape is
        data.enums.<type>[]. Reading `data` directly counted enumCount and
        generatedAt as enum groups and reported 3 where there were 2.
        """
        self._require_key()
        response = self.request("GET", self._url("enums"),
                                headers=self._headers(), params={"types": types})
        data = (response.payload or {}).get("data") or {}
        return data.get("enums") or {}

    # -----------------------------------------------------------------
    # Cause list
    # -----------------------------------------------------------------

    def court_structure(self, state: str | None = None,
                        district_code: str | None = None) -> list:
        """States, then districts, then complexes. Free of charge, but authenticated.

        The docs describe this as needing no auth; the server returns
        401 INVALID_TOKEN without a bearer token.

        High courts appear AS DISTRICTS (``{"districtCode": "HC"}``) and the
        Supreme Court as a state (``{"state": "SC"}``). Filtering on the
        assumption that a district is a district drops both.
        """
        self._require_key()
        path = "causelist/court-structure/states"
        if state:
            path += f"/{state}/districts"
            if district_code:
                path += f"/{district_code}/complexes"
        response = self.request("GET", self._url(path),
                                headers=self._headers())
        payload = response.payload
        if isinstance(payload, list):
            return payload
        return (payload or {}).get("data") or []

    def causelist_search(self, query: str, *, state: str | None = None,
                         limit: int = 100, offset: int = 0) -> dict:
        """Scheduled hearings naming a party.

        Uses `litigant`, not `q`: `q` is full-text across case numbers,
        parties AND advocates, so it matches a company whose name merely
        resembles an advocate's. `litigant` is still a FUZZY match — a
        search for "RELIANCE INDUSTRIES" returns Reliance Jio, Reliance
        Chemotex, Reliance Infratel and a petrol-pump branch manager — so
        these rows are evidence an analyst reads, never a scored count.

        Pagination is carried through rather than discarded. The provider
        caps `limit` at 200; reporting the page length as the total would
        let a truncated list read as a complete one.
        """
        self._require_key()
        params: dict = {"litigant": query, "limit": limit, "offset": offset}
        if state:
            params["state"] = state
        response = self._paid("ecourts.causelist", self.settings.ecourts_search_paisa,
                              "GET", self._url("causelist/search"),
                                headers=self._headers(), params=params)
        data = (response.payload or {}).get("data") or {}
        rows = data.get("results") or []
        labels = data.get("enumDescriptions") or {}
        page = [_blank_unknown(r) for r in rows if isinstance(r, dict)]
        for row in page:
            # "WBHW01" means nothing in a report. The provider ships the
            # readable name in the same payload; it was being discarded.
            row["courtLabel"] = labels.get(row.get("court")) or row.get("court")
        cap = data.get("limit") or limit
        return {
            # The provider echoes `query` only for `q`, so it comes back
            # empty on a `litigant` search — keep what we actually asked.
            "query": query,
            "results": page,
            "count": len(page),
            "returned_count": data.get("returnedCount"),
            "limit": cap,
            "offset": data.get("offset", offset),
            "truncated": len(page) >= cap,
            "filters_applied": data.get("filters"),
        }
    def cnr_causelist_batch(self, cnrs: list[str]) -> dict:
        """Which of these cases are listed for hearing, and when.

        An upcoming listing says the matter is ACTIVE — a stronger signal
        than a historical case count, which may all be long disposed.

        BILLED PER DISTINCT CNR, not per request. One call with fifty CNRs
        is fifty charges, so the count is deduplicated before it is sent —
        the same CNR twice in the list is the same case, and paying twice
        for it buys nothing.
        """
        self._require_key()
        unique = list(dict.fromkeys(_cnr(c) for c in cnrs if c))
        if not unique:
            return {"rows": [], "listed": [], "listed_count": 0, "checked": 0}

        response = self._paid(
            "ecourts.causelist-batch", self.settings.ecourts_search_paisa,
            "POST", self._url("causelist/cnr/batch"),
            units=len(unique),
            headers=self._headers({"Content-Type": "application/json"}),
            json={"cnrs": unique},
        )
        rows = (response.payload or {}).get("data") or []
        listed = [r for r in rows if isinstance(r, dict) and r.get("hasCauselist")]
        return {
            "rows": [r for r in rows if isinstance(r, dict)],
            "listed": listed,
            "listed_count": len(listed),
            "checked": len(rows),
        }

    def available_dates(self, **filters) -> list:
        """Which dates have cause-list data. Free with auth."""
        self._require_key()
        params = {k: v for k, v in filters.items() if not is_blank(v)}
        response = self.request("GET", self._url("causelist/available-dates"),
                                headers=self._headers(), params=params or None)
        return (response.payload or {}).get("data") or []

    # -----------------------------------------------------------------
    # LegalCheck — listing
    # -----------------------------------------------------------------

    def list_legal_checks(self, *, status: str | None = None,
                          page: int = 1, page_size: int = 20) -> dict:
        self._require_key()
        params: dict = {"page": page, "page_size": page_size}
        if status:
            params["status"] = status
        response = self.request("GET", self._url("legal-check"),
                                headers=self._headers(), params=params)
        data = (response.payload or {}).get("data") or {}
        return {"items": data.get("items") or [], "raw": data}


class LegalCheckPending(ProviderUnavailable):
    """The job is still running. Carries the code so it can be resumed."""

    def __init__(self, message: str, code: str):
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------


def _as_float(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _matches(data) -> list[dict]:
    """The matched cases, under whichever key the report uses.

    Kept tolerant because the report body below `risk_band` was not fully
    published — and an empty list here is NOT treated as "no litigation",
    since ParseGuard has already established the report itself parsed.
    """
    if not isinstance(data, dict):
        return []
    for key in ("matches", "results", "cases", "findings", "hits"):
        rows = data.get(key)
        if isinstance(rows, list):
            return [r for r in rows if isinstance(r, dict)]
    return []


#: Blocks under `data` that describe THE CASE, most authoritative first.
#: Named rather than discovered so that `files`, `entityInfo` and
#: `descriptions` — which are about the response, not the matter — can
#: never leak a same-named key into the merged view.
_CASE_BLOCKS: tuple[str, ...] = (
    "courtCaseData", "tribunalCaseData", "caseData", "districtCaseData",
    "highCourtCaseData", "supremeCourtCaseData",
)


def _merge_case_blocks(data: dict) -> dict:
    """One case, assembled from however many blocks the response splits
    it across.

    WHAT WENT WRONG. `case_detail` read `data.courtCaseData` alone. The
    captured NCLT response puts roughly half the record in a SECOND
    block, `data.tribunalCaseData`: `disposalType`, `caseNumber`,
    `courtName`, `orderCount`, `hearingCount`, `judgmentCount`,
    `caseDurationDays`, `caseCategoryFacetPath`, `district`. Every one of
    those came back None, and the ParseGuard passed, because the two
    things it checked both sat in the block we did read.

    WHY NOT JUST MERGE THE TWO. Because one sample is one sample. That
    response is an NCLT matter, which is why its second block is called
    `tribunalCaseData`; a district or High Court case may name it
    differently or not carry one. Hard-coding two names from a single
    capture is how the `parties` whitelist came to exist.

    So: a named list, earliest wins, absent blocks cost nothing, and an
    unknown block name degrades to today's behaviour rather than to a
    crash. A block whose name is not listed but which carries `cnr` is
    picked up too — recognising the thing by what it holds, which is the
    only approach that has survived contact with these providers.

    EARLIEST WINS, and only over a BLANK. A later block never overwrites
    a value the primary block actually carried, so this can add fields
    but never silently change one.
    """
    if not isinstance(data, dict):
        return {}

    ordered: list[dict] = []
    for key in _CASE_BLOCKS:
        block = data.get(key)
        if isinstance(block, dict) and block:
            ordered.append(block)
    for key, block in data.items():
        if (key not in _CASE_BLOCKS and isinstance(block, dict)
                and block.get("cnr") and block not in ordered):
            ordered.append(block)

    merged: dict = {}
    for block in ordered:
        for key, value in block.items():
            if key not in merged or merged[key] in (None, "", [], {}):
                merged[key] = value
    return merged


#: Words that carry no identifying weight in an Indian company name.
#: "PRIVATE LIMITED" is shared by millions of companies, so a row that
#: matched only on those words has told us nothing about whether the
#: search filtered at all.
_NAME_NOISE: frozenset[str] = frozenset({
    "private", "limited", "ltd", "pvt", "p", "company", "co", "corporation",
    "corp", "inc", "incorporated", "llp", "and", "the", "of", "m", "s",
    "ms", "india", "indian",
})


def _name_tokens(value: str) -> set[str]:
    """The words of a name that actually identify it."""
    cleaned = re.sub(r"[^a-z0-9]+", " ", str(value or "").casefold())
    return {w for w in cleaned.split() if len(w) > 1 and w not in _NAME_NOISE}


#: Shortest prefix two words may share and still count as the same name.
#: Four characters keeps "infinite"/"infinity" and "packaging"/"packagin"
#: together — clerk typos, which a fuzzy search is meant to find and this
#: guard must not then throw away — while keeping "state"/"stationery"
#: apart.
_PREFIX_MATCH = 4


def _subject_is_named(row: dict, wanted: Iterable[str]) -> bool:
    """Does this search hit actually name one of the parties we asked for?

    THE POINT. When a name filter stops being applied — as `parties` did
    — the provider does not say so. It returns a page of somebody else's
    cases with a 200 and a well-formed body. No flag in the response
    distinguishes that from a real result: `activeFilters` is empty on a
    successful name search too.

    What distinguishes them is the content. A row genuinely matched on
    "State Bank of India" names State Bank of India somewhere in its
    parties. A row from an unfiltered corpus dump does not.

    Deliberately GENEROUS, because it has to be. A clerk writes "M/s
    Flamingo Infinite Pvt. Ltd." for "FLAMINGO INFINITE PRIVATE LIMITED",
    and a fuzzy search is SUPPOSED to find that — a guard that rejected
    it would undo the fuzzy matching one layer down. So one distinctive
    word in common is enough, a shared four-character prefix counts, and
    "private limited" counts for nothing because millions of companies
    share it.

    This is NOT identity matching. The analyst still confirms the
    subject. It asks only the cruder question: is this page about our
    subject at all, or about the first twenty rows of the national index?

    A ROW WITH NO PARTY NAMES VOUCHES FOR NOTHING. It returned True here
    at first, reasoning that silence should not count against a thin row.
    That let the exact failure this guard exists for walk straight
    through: every row of the corpus dump is a bare identifier with empty
    `petitioners` and `respondents`, so every row abstained and the page
    passed. A name search whose rows name nobody cannot have matched on a
    name.
    """
    haystack = _name_tokens(" ".join(
        str(v) for key in ("petitioners", "respondents", "parties",
                           "petitioner_advocates", "respondent_advocates")
        for v in (row.get(key) or [])
        if isinstance(v, str)
    ))
    if not haystack:
        return False
    for name in wanted:
        tokens = _name_tokens(name)
        if not tokens:
            # Nothing to compare against. Refusing here would make an
            # unsearchable name look like a provider defect.
            return True
        if tokens & haystack:
            return True
        for token in tokens:
            for other in haystack:
                shared = min(len(token), len(other), _PREFIX_MATCH)
                if shared >= _PREFIX_MATCH and token[:shared] == other[:shared]:
                    return True
    return False


CNR_LEN = 16


def _cnr(value: str) -> str:
    """Validate a CNR before it becomes a URL path segment.

    Shares `CNR_SHAPE` with the runner's pre-charge guard deliberately.
    They disagreed until 13 Nov 2026 — not in their rules, but in having
    two copies of one rule, and a guard that rejects what the validator
    accepts spends money proving the point.
    """
    text = str(value or "").strip().upper()
    if not CNR_SHAPE.match(text):
        raise ValueError(
            f"'{value}' is not a CNR. Expected {CNR_LEN} characters opening "
            f"with a court code, e.g. DLHC010001232024 or NCLTCH0001872024. "
            f"Nothing was sent and nothing was charged. A search hit that "
            f"carries no CNR is an index stub, not a case — look the matter "
            f"up by its case number instead."
        )
    return text


#: Sixteen characters, opening with a court-code prefix of letters.
#:
#: THIS WAS `^[A-Z]{4}\d{12}$` — four letters then twelve digits —
#: written from the district-court examples in the documentation, which
#: all look like `DLHC010001232024`. Tribunals do not:
#:
#:     NCLTCH0001872024   SIX letters, then ten digits   (NCLT Chennai)
#:     DRTM3OA006572016   letters and digits interleaved (DRT Mumbai-3)
#:
#: Both are real. Both were returned by the live search on 13 Nov 2026
#: and both resolve at `/case/{cnr}`. The strict pattern would have
#: refused every NCLT and DRT matter BEFORE the call, reporting a valid
#: case as an index stub — which is worse than the 404 it was written to
#: prevent, because it looks like our considered judgement rather than a
#: gap. Insolvency and debt-recovery matters are also the ones a vendor
#: check most wants to find.
#:
#: What the guard is actually for is rejecting index stubs — `row-9`, a
#: truncated identifier, an internal id — before they become a ₹1.50
#: lookup. Length, character set and a leading alphabetic court code do
#: that without assuming a layout no tribunal follows.
CNR_SHAPE = re.compile(r"^[A-Z]{3}[A-Z0-9]{13}$")


def _cnr_in(row: dict) -> str | None:
    """The CNR in a search hit — BY SHAPE, not only by key name.

    `row["cnr"]` is preferred and is usually right. The fallback exists
    because a case detail lookup costs ₹1.50 and takes whatever string
    we hand it: if the search response ever moves that value under a
    different key, reading only `cnr` sends `None` or an internal row id
    to a paid endpoint and gets CASE_NOT_FOUND back. The charge lands
    anyway, and the failure reads as the provider's.

    So: take the keyed value when it is CNR-shaped, and otherwise look
    for a CNR-shaped string anywhere in the row. This does not guess a
    field NAME — it recognises the thing by what it is, which is the
    only approach that has survived contact with these providers.

    Returns None when the row carries no CNR-shaped value at all. That
    is an index stub, and a stub must not be offered for a paid lookup.
    """
    keyed = str(row.get("cnr") or "").strip().upper()
    if CNR_SHAPE.match(keyed):
        return keyed

    for value in row.values():
        if isinstance(value, str):
            candidate = value.strip().upper()
            if CNR_SHAPE.match(candidate):
                return candidate
    return None


def _case_row(row: dict) -> dict:
    """One search hit, with the two fields the scoring must not lose.

    ``petitioners`` and ``respondents`` are what say WHICH SIDE the vendor
    was on. A company recovering a debt and a company being wound up both
    appear as "a case"; only the parties distinguish them, and a finding
    that drops them cannot be reviewed.
    """
    return {
        "cnr": _cnr_in(row),
        "case_type": row.get("caseType"),
        "case_status": row.get("caseStatus"),
        "filing_date": row.get("filingDate"),
        "next_hearing_date": row.get("nextHearingDate"),
        "judges": row.get("judges") or [],
        "petitioners": row.get("petitioners") or [],
        "respondents": row.get("respondents") or [],
    }


def _blank_unknown(row: dict) -> dict:
    """Turn the provider's literal "UNKNOWN" into None.

    Cause-list rows carry "UNKNOWN" as a real string value. Left alone it
    passes every truthiness test and reaches a report as though it were a
    court name.
    """
    return {
        k: (None if isinstance(v, str) and v.strip().upper() == "UNKNOWN" else v)
        for k, v in row.items()
    }


def _files_list(data) -> list:
    """The order-document array, however it is wrapped.

    Live responses nest it: ``data.files.files``. The reference examples
    showed a bare list. Reading the object as a list is not a crash — it
    yields a dict that iterates over its KEYS, so the failure is silent.
    """
    files = data.get("files") if isinstance(data, dict) else None
    if isinstance(files, dict):
        inner = files.get("files")
        return inner if isinstance(inner, list) else []
    return files if isinstance(files, list) else []


def _label(lookup: dict, field: str, code) -> str | None:
    """Human label for an enum code, from the response's own dictionary."""
    if not isinstance(lookup, dict) or code is None:
        return None
    table = lookup.get(field)
    return table.get(str(code)) if isinstance(table, dict) else None


def _tidy(value) -> str | None:
    """Strip the placeholder tail off values like "Criminal Procedure Code. - ---"."""
    if is_blank(value):
        return None
    text = str(value).strip()
    for junk in (" - ---", " - --", " ---"):
        if text.endswith(junk):
            text = text[: -len(junk)].strip()
    return text.rstrip(".- ").strip() or None