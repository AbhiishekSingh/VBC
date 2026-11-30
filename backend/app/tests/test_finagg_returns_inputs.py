"""The returns call must refuse bad input instead of paying to learn.

WHY THIS FILE EXISTS, 27 NOV 2026
---------------------------------
GST registration and status went live and worked first time. GST return
filing history did not, and working out WHY was unreasonably hard —
because the provider answers three completely different mistakes with one
indistinguishable body:

    {"status_cd": "0"}        and HTTP 500, no error object

You get that for a wrong path, for a wrong action, and for a malformed
financial year. It is byte-identical for a valid GSTIN and a junk one.
So "2024-2025" typed in a form and an action value FinAGG has never
confirmed look exactly the same from the outside, and only one of them is
fixable by the person reading the screen.

`search_gstin` had always validated its own input before spending a call.
`returns_metadata` validated the GSTIN and then sent whatever financial
year it was given. That asymmetry is what this file closes: the year is
now checked against the same kind of rule, with a message that says what
a right one looks like.

WHAT THIS DID NOT FIX — SETTLED 30 NOV 2026
--------------------------------------------
This file was written while the returns ACTION was still the prime
suspect, on the grounds that the GSTN contract had already been wrong once
on this API family (search is `TP`, not the documented `SEARCHGSTIN`).
That suspicion was misplaced: `RETTRACK` was correct from the first
attempt and stayed correct through every sweep that doubted it.

The real faults were the GSP VERSION — returns is on `v1.0` while search
is on `v1.3` — and a missing `type` parameter that FinAGG's own OpenAPI
document does not mention at all. Two faults at once, each producing the
same empty 500, so varying one while the other stayed wrong always came
back uniformly negative.

The year validation below stands unchanged and did its job: a malformed
year no longer masquerades as that problem. The resolution is covered by
`test_finagg_returns_live_shape.py`.
"""

from __future__ import annotations

import pytest

from app.config import Settings
from app.providers.base import Spend
from app.providers.finagg import FinaggProvider, _check_fy, _current_fy

GSTIN = "34AAICK4821A1Z0"


def _provider() -> FinaggProvider:
    """A provider that would raise if anything reached the network."""
    p = FinaggProvider.__new__(FinaggProvider)
    p.settings = Settings(finagg_api_key="fin_test_key")
    p.spend = Spend()
    return p


class TestTheYearIsCheckedBeforeTheCall:
    @pytest.mark.parametrize(
        "bad",
        [
            "2024-2025",   # the spelling everyone reaches for first
            "24-25",       # short form
            "2024",        # a calendar year
            "FY2024-25",   # the prefix the portal shows
            "2024/25",     # slash
            "2024-26",     # well formed, not a financial year
            "2024-24",     # same
            "",            # blank, once a caller has supplied it
            "   ",
        ],
    )
    def test_a_malformed_year_is_refused(self, bad):
        """THE REGRESSION. Each of these used to be sent, charged for, and
        answered with the same empty body a wrong action produces."""
        with pytest.raises(ValueError) as excinfo:
            _check_fy(bad)
        assert "financial year" in str(excinfo.value).lower()

    def test_the_message_shows_what_a_right_one_looks_like(self):
        """A refusal that does not say what to type instead just moves the
        guessing one step earlier."""
        with pytest.raises(ValueError) as excinfo:
            _check_fy("2024-2025")
        message = str(excinfo.value)
        assert "YYYY-YY" in message
        assert _current_fy() in message

    def test_the_message_explains_why_it_is_caught_here(self):
        """So nobody 'helpfully' removes the check on the grounds that the
        provider would have rejected it anyway. It would not — not in any
        way the reader could use."""
        with pytest.raises(ValueError) as excinfo:
            _check_fy("2024")
        assert "same empty body" in str(excinfo.value)

    @pytest.mark.parametrize("good", ["2024-25", "2025-26", "2026-27", "2099-00"])
    def test_a_well_formed_year_passes(self, good):
        _check_fy(good)

    def test_the_year_this_code_derives_is_itself_valid(self):
        """`_current_fy` feeds straight into the same check when no year is
        given, so a disagreement between them would make every default run
        fail — and only in April, when the fallback also fires."""
        _check_fy(_current_fy())

    def test_the_call_refuses_before_reaching_the_network(self):
        """`request` is never stubbed here. If the guard let the year
        through, this test would fail by trying to leave the machine."""
        with pytest.raises(ValueError):
            _provider().returns_metadata(GSTIN, fy="2024-2025")


class TestTheGstinMessageMatchesSearch:
    def test_it_says_what_a_gstin_looks_like(self):
        """This read "'X' is not a valid GSTIN." and stopped — the analyst
        learned it was wrong but not what right looks like. `search_gstin`
        has always spelled out the 15 characters."""
        with pytest.raises(ValueError) as excinfo:
            _provider().returns_metadata("NOTAGSTIN", fy="2024-25")
        message = str(excinfo.value)
        assert "15 characters" in message
        assert "check digit" in message

    def test_both_calls_give_the_same_explanation(self):
        p = _provider()
        with pytest.raises(ValueError) as search_err:
            p.search_gstin("NOTAGSTIN")
        with pytest.raises(ValueError) as returns_err:
            p.returns_metadata("NOTAGSTIN", fy="2024-25")
        assert str(search_err.value) == str(returns_err.value)

    def test_the_gstin_is_checked_before_the_year(self):
        """Two bad inputs, one message. Reporting the year first would
        send someone to fix the wrong field."""
        with pytest.raises(ValueError) as excinfo:
            _provider().returns_metadata("NOTAGSTIN", fy="2024-2025")
        assert "GSTIN" in str(excinfo.value)


class TestTheProviderRejectionNamesItsLikelyCause:
    """`status_cd: "0"` with no error object has one documented meaning on
    this API, learned on 2026-09-09. It belonged in the error rather than
    in a module docstring."""

    @staticmethod
    def _decode(payload):
        from app.providers.finagg import _decode_envelope

        return _decode_envelope(payload)

    def test_it_says_the_path_version_or_action_is_wrong(self):
        """VERSION joined this list on 2026-11-30, and it was the cause.
        An error that lists only path and action sends the reader back
        round the loop that already failed."""
        from app.providers.base import ProviderParseGap

        with pytest.raises(ProviderParseGap) as excinfo:
            self._decode({"status_cd": "0"})
        message = str(excinfo.value)
        assert "PATH, VERSION or ACTION is wrong" in message

    def test_it_says_the_gstin_is_not_the_problem(self):
        """The reading an analyst reaches for first, and the wrong one."""
        from app.providers.base import ProviderParseGap

        with pytest.raises(ProviderParseGap) as excinfo:
            self._decode({"status_cd": "0"})
        assert "not the GSTIN" in str(excinfo.value)

    def test_it_names_the_settings_that_fix_it(self):
        """Both actions are settings precisely so a correction is an .env
        change and a restart. Saying so turns a deploy into a one-liner."""
        from app.providers.base import ProviderParseGap

        with pytest.raises(ProviderParseGap) as excinfo:
            self._decode({"status_cd": "0"})
        message = str(excinfo.value)
        assert "VBC_FINAGG_RETURNS_ACTION" in message
        assert ".env" in message or "restart" in message

    def test_it_states_the_known_good_values_for_both_endpoints(self):
        """This used to assert the returns action had "never been
        confirmed". It has been, since 2026-11-30, and an error still
        saying so would restart the wrong investigation. What the reader
        needs is both working configurations, side by side, including the
        fact that the versions differ."""
        from app.providers.base import ProviderParseGap

        with pytest.raises(ProviderParseGap) as excinfo:
            self._decode({"status_cd": "0"})
        message = str(excinfo.value)
        assert "action=TP" in message
        assert "action=RETTRACK" in message
        assert "v1.3" in message and "v1.0" in message
        assert "never been confirmed" not in message

    def test_the_payload_still_travels_with_the_error(self):
        """Unchanged, and the reason the whole guard doctrine works: the
        response is kept so the call need not be paid for twice."""
        from app.providers.base import ProviderParseGap

        body = {"status_cd": "0", "data": "", "rek": "", "hmac": ""}
        with pytest.raises(ProviderParseGap) as excinfo:
            self._decode(body)
        assert excinfo.value.payload == body

    def test_a_good_status_still_decodes(self):
        import base64
        import json

        inner = {"EFiledlist": [{"rtntype": "GSTR3B", "ret_prd": "032025"}]}
        blob = base64.b64encode(json.dumps(inner).encode()).decode()
        assert self._decode({"status_cd": "1", "data": blob}) == inner
