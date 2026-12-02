"""The eCourts fix list, closed — one test class per item.

WHY THIS FILE EXISTS, 2 DEC 2026
--------------------------------
Three eCourts checks were run against a real vendor and the results read
next to the payloads behind them. One worked and under-reported, one
returned a truthful zero that read as a finding, and one was rejected
outright. `claude/vbc-ecourts-fix-list.md` records what was wrong; this
file is the part of it that is code.

The items that are NOT here are the ones no test can close: confirming
the ₹99 was not charged, making one real live submit, verifying by hand
whether a DRT matter belongs to this company, and re-auditing the
provider's v4.0 documentation against the catalog.
"""

from __future__ import annotations

import httpx
import pytest

from app.config import Settings
from app.providers import factsets as fx
from app.providers.base import NotConfigured, ProviderRejected
from app.providers.ecourts import EcourtsProvider

CIN = "U46909MH2020PLC351339"
SUBJECT = "EXAMPLE LIMITED"


def _labels(facts) -> dict:
    return {f["label"]: f["value"] for f in facts.get("fields", [])}


def _provider(handler, **kw) -> EcourtsProvider:
    base = dict(ecourts_api_key="test-key",
                ecourts_base_url="https://webapi.example.test/api/partner",
                # Every call here is stubbed; the guard would refuse
                # before the transport is reached and the test would
                # pass for the wrong reason.
                allow_paid_calls=True)
    base.update(kw)
    return EcourtsProvider(
        Settings(**base), client=httpx.Client(transport=httpx.MockTransport(handler))
    )


# =====================================================================
# P0.1 · the LegalCheck model
# =====================================================================

class TestTheModelIsASetting:
    """It was `model: str = "eCI-1.2"` in a method signature, and on
    2026-12-02 the provider answered every submit with
    `400 UNKNOWN_MODEL`. Correcting a hardcoded default means a code
    change, a review and a deploy, for one word.

    The FinAGG returns endpoint made the same mistake with its version
    and it cost two months.
    """

    def test_the_setting_exists_with_the_old_value_as_its_default(self):
        assert Settings().ecourts_check_model == "eCI-1.2"

    def test_the_configured_model_is_what_gets_sent(self):
        seen = {}

        def handler(request):
            import json

            seen["body"] = json.loads(request.content)
            return httpx.Response(202, json={"data": {"code": "LC1", "status": "QUEUED"}})

        _provider(handler, ecourts_check_model="eCI-9.9").submit_legal_check(
            subject_name=SUBJECT, idempotency_key="k1", client_ref_no="r1")
        assert seen["body"]["config"]["model"] == "eCI-9.9"

    def test_an_explicit_argument_still_wins(self):
        """The setting is the default, not a lock."""
        seen = {}

        def handler(request):
            import json

            seen["body"] = json.loads(request.content)
            return httpx.Response(202, json={"data": {"code": "LC1"}})

        _provider(handler, ecourts_check_model="eCI-9.9").submit_legal_check(
            subject_name=SUBJECT, idempotency_key="k1", client_ref_no="r1",
            model="eCI-2.0")
        assert seen["body"]["config"]["model"] == "eCI-2.0"

    def test_a_blank_setting_refuses_before_spending(self):
        """₹99 a submit. An empty model would be sent, rejected and the
        reader told nothing useful."""
        def handler(request):  # pragma: no cover - must never be reached
            raise AssertionError("the call left the machine with no model")

        with pytest.raises(NotConfigured) as excinfo:
            _provider(handler, ecourts_check_model="").submit_legal_check(
                subject_name=SUBJECT, idempotency_key="k1", client_ref_no="r1")
        assert "VBC_ECOURTS_CHECK_MODEL" in str(excinfo.value)


class TestTheUnknownModelErrorSaysWhatToDo:
    @staticmethod
    def _reject():
        def handler(request):
            return httpx.Response(400, json={"error": {
                "code": "UNKNOWN_MODEL",
                "message": "The requested model is not supported",
            }})

        with pytest.raises(ProviderRejected) as excinfo:
            _provider(handler).submit_legal_check(
                subject_name=SUBJECT, idempotency_key="k1", client_ref_no="r1")
        return excinfo.value

    def test_it_names_the_setting(self):
        """The bare message said something was wrong and not one thing
        the reader could do about it."""
        assert "VBC_ECOURTS_CHECK_MODEL" in str(self._reject())

    def test_it_names_the_free_endpoint_that_lists_the_valid_values(self):
        assert "/legal-check/models" in str(self._reject())

    def test_it_says_no_deploy_is_needed(self):
        message = str(self._reject())
        assert "restart" in message and "No deploy" in message

    def test_it_quotes_the_model_that_was_refused(self):
        assert "eCI-1.2" in str(self._reject())

    def test_a_different_rejection_is_not_rewritten(self):
        """Only UNKNOWN_MODEL gets the model advice. Attaching it to
        every 400 would send the reader to the wrong setting."""
        def handler(request):
            return httpx.Response(400, json={"error": {
                "code": "VALIDATION_ERROR", "message": "subject.name required"}})

        with pytest.raises(ProviderRejected) as excinfo:
            _provider(handler).submit_legal_check(
                subject_name=SUBJECT, idempotency_key="k1", client_ref_no="r1")
        assert "VBC_ECOURTS_CHECK_MODEL" not in str(excinfo.value)


# =====================================================================
# P0.3 · a refusal is evidence
# =====================================================================

class TestAProviderRefusalIsKept:
    """The screen read "Provider rejected the call · HTTP 400 —
    UNKNOWN_MODEL" directly above "No stored payload for this check.
    This is a placeholder, not evidence."

    The status line was right. The second line was a loss: the provider
    HAD answered, in writing, and the answer was discarded. An error
    code, a request id and a `details[]` array are what make a rejection
    diagnosable a month later. `ProviderParseGap` has carried its
    payload since September for exactly this reason.
    """

    BODY = {"error": {"code": "UNKNOWN_MODEL", "message": "not supported",
                      "requestId": "abc-123"}}

    def _raise(self):
        def handler(request):
            return httpx.Response(400, json=self.BODY)

        with pytest.raises(ProviderRejected) as excinfo:
            _provider(handler).case_detail("DLHC010001232024")
        return excinfo.value

    def test_the_body_travels_with_the_exception(self):
        assert self._raise().payload == self.BODY

    def test_the_status_travels_too(self):
        """Parsed from the exception, never out of the English."""
        assert self._raise().status == 400

    def test_a_non_json_body_is_still_kept(self):
        """A misconfigured gateway answers with an HTML page. Keeping
        nothing because it was not JSON loses the one clue it carried."""
        def handler(request):
            return httpx.Response(400, text="<html>Bad Request</html>")

        with pytest.raises(ProviderRejected) as excinfo:
            _provider(handler).case_detail("DLHC010001232024")
        assert "Bad Request" in str(excinfo.value.payload)


# =====================================================================
# P1.1 and P1.4 · the court search table
# =====================================================================

SEARCH = {
    "count": 3,
    "total": 282,
    "names": [SUBJECT, "EXAMPLE"],
    "results": [
        {"cnr": "DLHC010000012025", "case_status": "PENDING",
         "case_type": "IP", "filing_date": "2025-07-09",
         "next_hearing_date": "2026-11-25",
         "petitioners": ["EXAMPLE LIMITED"], "respondents": ["SOMEONE"],
         "matched_name": SUBJECT},
        {"cnr": "MHMM190000012019", "case_status": "DISPOSED",
         "case_type": "UNKNOWN", "filing_date": "2019-06-29",
         "petitioners": ["EXEMPLAR TECHNOLOGIES PRIVATE LIMITED"],
         "respondents": ["ANOTHER"], "matched_name": "EXAMPLE"},
        {"cnr": "RJSG020000012026", "case_status": "PENDING",
         "case_type": "COP", "filing_date": "2026-09-02",
         "petitioners": ["SOMEBODY"], "respondents": ["KXAMPLE FINTECH"],
         "matched_name": "EXAMPLE"},
    ],
    "searched": [
        {"name": SUBJECT, "hits": 20, "new": 20, "total": 43},
        {"name": "EXAMPLE", "hits": 20, "new": 16, "total": 282},
    ],
    "unverified_filters": [],
}


class TestTheSearchTableShowsWhetherACaseIsLive:
    @staticmethod
    def _facts():
        return fx.case_search(SEARCH, subject=SUBJECT)

    def test_the_status_column_exists(self):
        """THE REGRESSION. A live 2026 matter and one disposed in 2019
        looked identical — same columns, same weight, no way to tell."""
        labels = [c["label"] for c in self._facts()["table"]["columns"]]
        assert "Status" in labels

    def test_each_row_carries_its_status(self):
        rows = self._facts()["table"]["rows"]
        assert {r["status"] for r in rows} == {"PENDING", "DISPOSED"}

    def test_live_matters_are_counted_as_their_own_tile(self):
        stats = {s["label"]: s["value"] for s in self._facts()["stats"]}
        assert stats["Live matters"] == "2"

    def test_the_next_hearing_date_is_shown(self):
        rows = self._facts()["table"]["rows"]
        assert any(r["next_hearing"] == "25 Nov 2026" for r in rows)

    def test_the_search_term_that_matched_is_shown(self):
        """Several spellings are searched. Which one produced a row is
        the quickest way to see that a hit came from the loosest."""
        rows = self._facts()["table"]["rows"]
        assert {r["matched_on"] for r in rows} == {SUBJECT, "EXAMPLE"}


class TestFalsePositivesCanBeSortedRatherThanGuessedAt:
    """A live search for "Zepto" returned Kepto Fintech, Zepo
    Technologies, Zeto Engineers and a person called DEPTO NARAYAN —
    alongside genuine hits and alongside group companies trading under
    the same brand.
    """

    @staticmethod
    def _by_cnr():
        facts = fx.case_search(SEARCH, subject=SUBJECT)
        return {r["cnr"]: r for r in facts["table"]["rows"]}

    def test_an_exact_party_scores_higher_than_a_lookalike(self):
        rows = self._by_cnr()
        exact = int(rows["DLHC010000012025"]["match"].rstrip("%"))
        lookalike = int(rows["RJSG020000012026"]["match"].rstrip("%"))
        assert exact > lookalike

    def test_an_exact_match_is_near_a_hundred(self):
        assert int(self._by_cnr()["DLHC010000012025"]["match"].rstrip("%")) >= 95

    def test_nothing_is_dropped_for_scoring_low(self):
        """A vendor may genuinely litigate under a trade name. Filtering
        on this would hide the case that matters."""
        assert len(self._by_cnr()) == len(SEARCH["results"])

    def test_the_score_reads_the_side_the_vendor_is_actually_on(self):
        """The vendor is petitioner on one row and respondent on
        another; scoring only petitioners would mark half the real hits
        as noise."""
        rows = self._by_cnr()
        assert int(rows["DLHC010000012025"]["match"].rstrip("%")) > 50

    def test_no_match_column_without_a_subject_to_compare_against(self):
        facts = fx.case_search(SEARCH)
        assert all(r["match"] is None for r in facts["table"]["rows"])


# =====================================================================
# P1.3 · coverage
# =====================================================================

class TestTheSearchSaysWhenItIsShowingAPage:
    def test_a_capped_search_is_flagged(self):
        """The live run reported 36 cases out of 282 the provider held,
        20 per search term, and the screen said "36"."""
        facts = fx.case_search(SEARCH, subject=SUBJECT)
        labels = " ".join(f["label"] for f in facts.get("flags") or [])
        assert "capped" in labels.lower()

    def test_the_flag_gives_the_numbers_per_name(self):
        facts = fx.case_search(SEARCH, subject=SUBJECT)
        body = " ".join(f["detail"] for f in facts.get("flags") or [])
        assert "282 found, 20 read" in body
        assert "43 found, 20 read" in body

    def test_it_says_the_rows_are_not_a_count_of_the_litigation(self):
        facts = fx.case_search(SEARCH, subject=SUBJECT)
        body = " ".join(f["detail"] for f in facts.get("flags") or [])
        assert "not a count" in body

    def test_no_flag_when_everything_was_returned(self):
        import copy

        data = copy.deepcopy(SEARCH)
        data["searched"] = [{"name": SUBJECT, "hits": 3, "new": 3, "total": 3}]
        facts = fx.case_search(data, subject=SUBJECT)
        labels = " ".join(f["label"] for f in facts.get("flags") or [])
        assert "capped" not in labels.lower()

    def test_an_older_result_without_the_block_does_not_crash(self):
        """Results stored before the provider sent `searched`."""
        import copy

        data = copy.deepcopy(SEARCH)
        data.pop("searched")
        assert fx.case_search(data, subject=SUBJECT)["table"]["rows"]


# =====================================================================
# P1.2 · former names
# =====================================================================

class TestTheSearchUsesTheNamesTheCompanyUsedToHave:
    """MCA reports previous names in a payload VBC has already bought.
    Zepto Limited was KIRANAKART TECHNOLOGIES PRIVATE LIMITED until
    2025; a search on the current name cannot find a suit filed against
    the old one, and "no cases found" is the most reassuring sentence
    this product prints.
    """

    MASTER = {"facts": {"name_history": [
        {"oldName": "OLDNAME PRIVATE LIMITED", "detectedAt": None},
        {"oldName": "OLDER NAME LIMITED", "detectedAt": None},
    ]}}

    def test_former_names_are_read_out_of_the_master(self):
        from app.services.runner import _former_names

        assert _former_names(self.MASTER) == [
            "OLDNAME PRIVATE LIMITED", "OLDER NAME LIMITED"]

    def test_no_master_means_no_former_names_and_no_crash(self):
        from app.services.runner import _former_names

        assert _former_names(None) == []
        assert _former_names({}) == []

    def test_the_number_of_paid_calls_is_bounded(self):
        """Each name is a separate ₹0.60 call. A company with a long
        renaming history must not quietly turn one check into six."""
        from app.services.runner import _MAX_FORMER_NAMES

        assert 1 <= _MAX_FORMER_NAMES <= 3

    def test_duplicate_spellings_are_not_searched_twice(self):
        from app.services.runner import _dedupe_names

        assert _dedupe_names(
            ["Example Limited", "EXAMPLE  LIMITED", "Other"]
        ) == ["Example Limited", "Other"]

    def test_the_search_runs_after_the_master(self):
        """Ordering only — the former names are in the master finding,
        so a search dispatched in the same wave would never see them."""
        from app.services.runner import _EXTRA_ORDERING

        assert "master" in _EXTRA_ORDERING.get("courtsearch", ())


# =====================================================================
# P2.1 · the cause list empty state
# =====================================================================

class TestAnEmptyCauseListDoesNotReadAsNoHearings:
    """`count: 0` was true and was rendered "Nothing scheduled under
    this name" — which the court search in the same run disproves,
    listing hearings months out.

    A cause list is one court's list for one day, published a few days
    ahead. A hearing set for next February is on no cause list that
    exists today, so zero is the expected answer and not a finding.
    """

    @staticmethod
    def _note():
        facts = fx.causelist({"query": SUBJECT, "results": [], "count": 0,
                              "limit": 100, "offset": 0, "truncated": False})
        return facts["table"]["emptyNote"]

    def test_it_explains_what_a_cause_list_covers(self):
        note = self._note()
        assert "one day" in note and "few days ahead" in note

    def test_it_does_not_claim_there_are_no_hearings(self):
        assert "no upcoming hearings" not in self._note().lower().replace(
            "not the same as no upcoming hearings", "")

    def test_it_warns_that_the_spelling_must_match(self):
        assert "clerk typed it" in self._note()

    def test_it_points_at_the_check_that_does_answer_the_question(self):
        note = self._note()
        assert "Upcoming hearings" in note and "CNR" in note


# =====================================================================
# Upcoming hearings — the table that was always empty
# =====================================================================

HEARINGS = {
    "checked": 50,
    "listed_count": 2,
    "rows": [
        {"cnr": "JAGMADA000000000", "nextListing": None, "hasCauselist": False},
    ],
    "listed": [
        {"cnr": "MHMM190000012019", "hasCauselist": True, "nextListing": {
            "cnr": "MHMM190000012019", "date": "2026-12-29",
            "judge": ["SHRI Y. P. EXAMPLE"],
            "party": "EXEMPLAR TECHNOLOGIES PRIVATE LIMITED Vs. VERONA EXAMPLE",
            "state": "MH", "district": "Mumbai CMM Courts", "listType": "CRIMINAL",
            "advocates": ["K S EXAMPLE AND ASSOCIATES"],
            "courtName": "Judicial Magistrate (First Class), 48th Court",
            "listingNo": 125, "caseNumber": ["Misc. case/483/2019"],
            "listingFor": "KEEP FOR CONSIDERATION",
            "petitioners": ["EXEMPLAR TECHNOLOGIES PRIVATE LIMITED"],
            "respondents": ["VERONA EXAMPLE"]}},
        {"cnr": "KABC0C0000012024", "hasCauselist": True, "nextListing": {
            "cnr": "KABC0C0000012024", "date": "2026-12-08",
            "judge": ["Sri EXAMPLE Chatni"],
            "party": "A COMPLAINANT Vs. GEDDIT EXAMPLE PRIVATE LIMITED",
            "state": "KA", "district": "BENGALURU", "listType": "CIVIL",
            "advocates": [], "courtName": "XXIX ADDL CJM",
            "listingNo": 110, "caseNumber": ["P.C.R./58336/2024"],
            "listingFor": None,
            "petitioners": ["A COMPLAINANT"],
            "respondents": ["GEDDIT EXAMPLE PRIVATE LIMITED"]}},
    ],
}


class TestUpcomingHearingsReadsTheRightKey:
    """THE WORST KIND OF DEFECT IN THIS CODEBASE.

    The factset read `data["results"]`. The adapter has only ever
    returned `rows` and `listed`. So the table was ALWAYS empty and
    always rendered "None of the matched cases are currently listed" —
    on a live run that printed that sentence while three criminal
    listings sat in the payload.

    Nothing raised, nothing was flagged, the suite was green. A table
    that reads the wrong key renders as an empty table, and an empty
    table on this check reads as a clean finding.
    """

    @staticmethod
    def _facts():
        return fx.hearings(HEARINGS)

    def test_the_rows_are_not_empty(self):
        assert self._facts()["table"]["rows"]

    def test_every_listed_case_is_a_row(self):
        assert len(self._facts()["table"]["rows"]) == len(HEARINGS["listed"])

    def test_an_old_payload_shape_is_not_resurrected(self):
        """`results` never existed. If someone 'restores' it as a
        fallback, this fails rather than the screen quietly emptying.

        Checked against the compiled constants rather than the source,
        because the docstring explaining the defect names the key."""
        consts = [c for c in fx.hearings.__code__.co_consts
                  if isinstance(c, str)][1:]
        assert "results" not in consts
        assert "rows" in consts and "listed" in consts

    def test_the_fields_come_out_of_nextListing(self):
        """Every one of them is nested. Read off the row they are all
        None, which is how a column of blanks happens."""
        row = next(r for r in self._facts()["table"]["rows"]
                   if r["cnr"] == "MHMM190000012019")
        assert row["judge"] == "SHRI Y. P. EXAMPLE"
        assert row["court"] == "Judicial Magistrate (First Class), 48th Court"
        assert row["case_no"] == "Misc. case/483/2019"
        assert row["item"] == 125
        assert row["listed_for"] == "KEEP FOR CONSIDERATION"
        assert row["advocates"] == "K S EXAMPLE AND ASSOCIATES"
        assert row["place"] == "Mumbai CMM Courts, MH"

    def test_soonest_first(self):
        """These are UPCOMING dates. Newest-first would bury next
        week's hearing under one in March."""
        dates = [r["date"] for r in self._facts()["table"]["rows"]]
        assert dates == ["08 Dec 2026", "29 Dec 2026"]

    def test_the_parties_are_shown(self):
        """These CNRs come from a fuzzy name search, so a listing may
        belong to a company that merely resembles the vendor. The party
        column is the only way to see that at a glance."""
        parties = [r["party"] for r in self._facts()["table"]["rows"]]
        assert any("EXEMPLAR TECHNOLOGIES" in p for p in parties)

    def test_a_criminal_listing_is_flagged(self):
        facts = self._facts()
        labels = " ".join(f["label"] for f in facts["flags"])
        assert "criminal listing" in labels

    def test_the_criminal_flag_does_not_say_who_is_accused(self):
        facts = self._facts()
        detail = " ".join(f["detail"] for f in facts["flags"])
        assert "may be the complainant" in detail

    def test_only_the_criminal_one_is_counted(self):
        stats = {s["label"]: s["value"] for s in self._facts()["stats"]}
        assert stats["Criminal"] == "1"
        assert stats["Listed for hearing"] == "2"
        assert stats["Cases checked"] == "50"

    def test_the_reader_is_told_to_check_the_parties(self):
        detail = " ".join(f["detail"] for f in self._facts()["flags"])
        assert "matches names" in detail

    def test_an_empty_result_explains_the_publishing_window(self):
        """Nothing listed is the ORDINARY answer — courts publish cause
        lists a few days ahead — and must not read as "no hearings"."""
        facts = fx.hearings({"rows": [], "listed": [], "listed_count": 0,
                             "checked": 50})
        note = facts["table"]["emptyNote"]
        assert "few days ahead" in note
        assert "50 cases checked" in note
