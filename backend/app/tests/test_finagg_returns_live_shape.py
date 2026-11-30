"""The returns call, against the shape of its first working response.

WHY THIS FILE EXISTS, 30 NOV 2026
---------------------------------
``commonapi/returns`` had never once succeeded. It was coded in September,
decode-fixed, guard-fixed, input-validated — and inert, because every
request answered with HTTP 500 and a bare 17-byte ``{"status_cd": "0"}``.

Two faults were present at the same time:

  1. the endpoint is on GSP version **v1.0**, while search is on **v1.3**
  2. it requires a third parameter, ``type``, absent from FinAGG's own
     OpenAPI document, which lists no parameters for this endpoint at all

Either alone produces that identical empty 500. So every sweep that varied
one while holding the other wrong came back uniformly negative, which reads
like proof that the varied thing is innocent. Both were guilty. The action,
``RETTRACK``, had been correct from the first attempt and was the one thing
repeatedly doubted.

WHAT THESE TESTS ARE FOR
------------------------
Three of them cover faults that no test could have caught before, because
there was no successful response to be wrong about:

  * ``dof`` is day-first AND hyphenated. `_iso` read any hyphen as ISO and
    passed the string through, so the very first real filing date would
    have been stored as `30-01-2025` — a value that looks like ISO, sorts
    as the year 30, and would have reached the report unflagged.
  * ``type=ALL`` looks like the obvious "give me everything" value. It is
    not a GSTN value, and GSTN answers it with the same `RET13510 No Record
    found` it gives a vendor who filed nothing. A tidy-looking default here
    prints the worst finding C2 can make about a compliant vendor.
  * ``valid`` is missing from one row of the live sample while that row
    still reports ``status: "Filed"``.

FIXTURE VALUES ARE INVENTED
---------------------------
The SHAPE below is the live 2026-11-30 payload exactly. The GSTIN, ARNs and
dates are not: this repository is public, and a real vendor's filing
history is not ours to publish. Shapes are what the adapter reads; values
are what would identify someone.
"""

from __future__ import annotations

import httpx
import pytest

from app.config import Settings
from app.providers import finagg as fa
from app.providers.base import ProviderParseGap

#: Invented, but valid against GSTIN_RE: 27 + PAN + entity + Z + check.
GSTIN = "27AABCT1234A1Z5"

#: The live container and field set, with invented identifiers. Row four
#: omits `valid` on purpose — the live payload does too.
EFILED_ROWS = [
    {"valid": "Y", "mof": "ONLINE", "dof": "30-01-2025",
     "ret_prd": "122024", "rtntype": "GSTR1",
     "arn": "AD270000000001X", "status": "Filed"},
    {"valid": "Y", "mof": "ONLINE", "dof": "30-01-2025",
     "ret_prd": "122024", "rtntype": "GSTR3B",
     "arn": "AD270000000002X", "status": "Filed"},
    {"valid": "Y", "mof": "ONLINE", "dof": "15-04-2025",
     "ret_prd": "032025", "rtntype": "GSTR3B",
     "arn": "AB270000000003X", "status": "Filed"},
    {"mof": "ONLINE", "dof": "09-07-2024",
     "ret_prd": "062024", "rtntype": "GSTR3B",
     "arn": "AA270000000004X", "status": "Filed"},
]


def _settings(**kw) -> Settings:
    base = dict(
        finagg_api_key="test-key",
        finagg_base_url="https://sandbox-gsp.finagg.in/basic/gstn",
        finagg_version="fin-v1",
        finagg_gsp_version="v1.3",
    )
    base.update(kw)
    return Settings(**base)


def _provider(handler, **kw) -> fa.FinaggProvider:
    return fa.FinaggProvider(
        _settings(**kw), client=httpx.Client(transport=httpx.MockTransport(handler))
    )


def _envelope(inner: dict) -> dict:
    import base64
    import json

    return {
        "status_cd": "1",
        "data": base64.b64encode(json.dumps(inner).encode()).decode(),
        "rek": "",
        "hmac": "",
    }


# ---------------------------------------------------------------------
# The date defect
# ---------------------------------------------------------------------

class TestDayFirstDatesWithHyphens:
    def test_the_regression(self):
        """THE BUG. `30-01-2025` is the 30th of January 2025.

        `_iso` returned it verbatim because it contained a hyphen and was
        ten characters long. Nothing downstream could detect that: the
        string is well formed ISO, it just means the year 30.
        """
        assert fa._iso("30-01-2025") == "2025-01-30"

    def test_a_real_iso_date_still_passes_through_correctly(self):
        """The old shortcut existed for a reason — don't break that case."""
        assert fa._iso("2025-01-30") == "2025-01-30"

    def test_the_slash_form_search_sends_is_unchanged(self):
        assert fa._iso("24/12/2019") == "2019-12-24"

    @pytest.mark.parametrize("value", ["", None, "  ", "not a date",
                                       "30-01", "2025", "99-99-2025"])
    def test_junk_is_none_not_a_guess(self, value):
        assert fa._iso(value) is None

    def test_the_first_component_decides_not_the_separator(self):
        """The rule, stated as a test so it survives a refactor: four
        digits leading means year-first, anything else means day-first.
        The separator says nothing, and both arrive on this provider."""
        assert fa._iso("2025-03-04") == "2025-03-04"   # 4th March
        assert fa._iso("04-03-2025") == "2025-03-04"   # same day, day-first

    def test_a_filing_date_survives_the_full_parse(self):
        """End to end, because the unit above passing is not the same as
        the value reaching `filed_on` intact."""
        def handler(request):
            return httpx.Response(200, json=_envelope({"EFiledlist": EFILED_ROWS}))

        out = _provider(handler).returns_metadata(GSTIN, fy="2024-25")
        assert all(f["filed_on"][:2] == "20" for f in out["filings"])
        assert {"2025-01-30", "2025-04-15", "2024-07-09"} == {
            f["filed_on"] for f in out["filings"]
        }


# ---------------------------------------------------------------------
# The two endpoints are on different versions
# ---------------------------------------------------------------------

class TestEachEndpointKeepsItsOwnVersion:
    def test_search_is_v1_3_and_returns_is_v1_0(self):
        """THE REGRESSION that cost two months. A single shared version
        setting cannot express this and breaks whichever call it isn't."""
        p = _provider(lambda r: httpx.Response(200, json={}))
        assert "/commonapi/v1.3/search" in p._url("search")
        assert "/commonapi/v1.0/returns" in p._url("returns")

    def test_the_returns_version_is_settable_without_touching_search(self):
        p = _provider(lambda r: httpx.Response(200, json={}),
                      finagg_returns_gsp_version="v2.0")
        assert "/commonapi/v2.0/returns" in p._url("returns")
        assert "/commonapi/v1.3/search" in p._url("search")

    def test_a_blank_returns_version_falls_back_rather_than_building_a_hole(self):
        """An empty .env line must not produce `/commonapi//returns`."""
        p = _provider(lambda r: httpx.Response(200, json={}),
                      finagg_returns_gsp_version="")
        assert "//returns" not in p._url("returns")
        assert "/commonapi/v1.3/returns" in p._url("returns")

    def test_the_request_actually_goes_to_v1_0(self):
        """`_url` being right and the call using it are two things."""
        seen = {}

        def handler(request):
            seen["url"] = str(request.url)
            return httpx.Response(200, json=_envelope({"EFiledlist": []}))

        _provider(handler).returns_metadata(GSTIN, fy="2024-25")
        assert "/commonapi/v1.0/returns" in seen["url"]


# ---------------------------------------------------------------------
# type
# ---------------------------------------------------------------------

class TestTheTypeParameter:
    def test_it_is_sent_and_it_is_empty(self):
        """Present and empty means every return type. Omitting it and
        setting it to `ALL` are both wrong, in different ways."""
        seen = {}

        def handler(request):
            seen["params"] = dict(request.url.params)
            return httpx.Response(200, json=_envelope({"EFiledlist": []}))

        _provider(handler).returns_metadata(GSTIN, fy="2024-25")
        assert "type" in seen["params"], "the parameter must be present"
        assert seen["params"]["type"] == ""

    def test_the_other_three_parameters_are_unchanged(self):
        seen = {}

        def handler(request):
            seen["params"] = dict(request.url.params)
            return httpx.Response(200, json=_envelope({"EFiledlist": []}))

        _provider(handler).returns_metadata(GSTIN, fy="2024-25")
        assert seen["params"]["action"] == "RETTRACK"
        assert seen["params"]["gstin"] == GSTIN
        assert seen["params"]["fy"] == "2024-25"

    def test_a_configured_type_is_honoured(self):
        """`R1` and `R3B` are real GSTN filters. The setting exists so a
        narrower query is possible without a code change."""
        seen = {}

        def handler(request):
            seen["params"] = dict(request.url.params)
            return httpx.Response(200, json=_envelope({"EFiledlist": []}))

        _provider(handler, finagg_returns_type="R1") \
            .returns_metadata(GSTIN, fy="2024-25")
        assert seen["params"]["type"] == "R1"

    def test_the_default_is_empty_in_settings_not_just_in_the_call(self):
        """If the default ever becomes `ALL`, every compliant vendor reads
        as having filed nothing. Pin it where it is defined."""
        assert Settings().finagg_returns_type == ""


# ---------------------------------------------------------------------
# GSTN's own errors
# ---------------------------------------------------------------------

class TestGstnErrorsAreNotMistakenForFacts:
    def test_no_record_found_is_never_read_as_filed_nothing(self):
        """THE DANGEROUS ONE.

        RET13510 is returned for a vendor with no filings, for a year GSTN
        holds nothing for, and for a `type` filter that matches nothing —
        we produced it ourselves with `type=ALL`. Scoring it as a default
        would print the most adverse finding C2 can make about a vendor who
        may be entirely compliant.
        """
        body = {"status_cd": "0",
                "error": {"message": "No Record found for the provided Inputs",
                          "error_cd": "RET13510"}}
        with pytest.raises(ProviderParseGap) as excinfo:
            fa._decode_envelope(body)
        message = str(excinfo.value)
        assert "RET13510" in message
        assert "NOT evidence" in message

    def test_it_points_at_the_type_setting(self):
        """Because a non-empty type is the one cause the reader controls."""
        body = {"status_cd": "0",
                "error": {"message": "No Record found for the provided Inputs",
                          "error_cd": "RET13510"}}
        with pytest.raises(ProviderParseGap) as excinfo:
            fa._decode_envelope(body)
        assert "VBC_FINAGG_RETURNS_TYPE" in str(excinfo.value)

    def test_an_invalid_year_is_reported_as_gstns_words(self):
        """RTN_22, seen live. A different cause from RET13510 and it must
        not collapse into the same message."""
        body = {"status_cd": "0",
                "error": {"message": "Please select a valid financial year",
                          "error_cd": "RTN_22"}}
        with pytest.raises(ProviderParseGap) as excinfo:
            fa._decode_envelope(body)
        message = str(excinfo.value)
        assert "RTN_22" in message
        assert "valid financial year" in message
        assert "RET13510" not in message

    def test_a_structured_error_is_distinguished_from_the_empty_body(self):
        """An error object means the request REACHED GSTN. A bare body
        means it never did. Sending someone to check the version when GSTN
        has answered them is what the last two months looked like."""
        with pytest.raises(ProviderParseGap) as structured:
            fa._decode_envelope({"status_cd": "0",
                                 "error": {"error_cd": "RTN_22",
                                           "message": "bad year"}})
        with pytest.raises(ProviderParseGap) as bare:
            fa._decode_envelope({"status_cd": "0"})
        assert "VERSION" not in str(structured.value)
        assert "VERSION" in str(bare.value)

    def test_the_bare_body_names_both_versions(self):
        """The fact that cost the time belongs in the error, not in a
        docstring nobody opens at 3pm with a client waiting."""
        with pytest.raises(ProviderParseGap) as excinfo:
            fa._decode_envelope({"status_cd": "0"})
        message = str(excinfo.value)
        assert "v1.3" in message and "v1.0" in message
        assert "DIFFERENT versions" in message

    def test_the_payload_still_travels_with_every_one_of_them(self):
        body = {"status_cd": "0",
                "error": {"error_cd": "RET13510", "message": "No Record found"}}
        with pytest.raises(ProviderParseGap) as excinfo:
            fa._decode_envelope(body)
        assert excinfo.value.payload == body


# ---------------------------------------------------------------------
# The rows themselves
# ---------------------------------------------------------------------

class TestTheLiveRowShape:
    @staticmethod
    def _out():
        def handler(request):
            return httpx.Response(200, json=_envelope({"EFiledlist": EFILED_ROWS}))

        return _provider(handler).returns_metadata(GSTIN, fy="2024-25")

    def test_every_row_is_read(self):
        assert self._out()["filing_count"] == len(EFILED_ROWS)

    def test_the_response_spelling_of_the_return_type_is_kept(self):
        """GSTN asks for `R1` and answers `GSTR1`. The asymmetry is theirs.
        Anyone "aligning" the two breaks one end or the other."""
        assert self._out()["return_types"] == ["GSTR1", "GSTR3B"]

    def test_the_latest_period_is_chosen_by_date_not_by_text(self):
        """`032025` sorts before `122024` as a string and after it in
        time. MMYYYY is a trap for exactly this."""
        assert self._out()["latest_period"] == "032025"

    def test_a_row_without_valid_is_still_a_filing(self):
        """One live row omits `valid` while reporting `status: Filed`.
        Absence means the field was not sent, not that it is false."""
        out = self._out()
        assert any(f["period"] == "062024" for f in out["filings"])
        assert out["filing_count"] == 4

    def test_arn_status_and_mode_all_survive(self):
        first = self._out()["filings"][0]
        assert first["status"] == "Filed"
        assert first["mode"] == "ONLINE"
        assert first["arn"]

    def test_an_empty_list_is_a_fact_not_a_gap(self):
        """Unchanged behaviour, re-pinned here because the whole point of
        getting this endpoint working is to be able to report a vendor who
        filed nothing — and that must not come out as "not understood"."""
        def handler(request):
            return httpx.Response(200, json=_envelope({"EFiledlist": []}))

        out = _provider(handler).returns_metadata(GSTIN, fy="2024-25")
        assert out["filing_count"] == 0
        assert out["latest_period"] is None
