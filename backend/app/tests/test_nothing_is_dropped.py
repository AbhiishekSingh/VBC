"""Fields the provider sent and the dossier did not show.

WHY THIS FILE EXISTS, 2 DEC 2026
--------------------------------
A client read a finished dossier and found four screens showing less
than the payload behind them already contained. None of it was a parse
failure — every one of these calls returned 200, every ParseGuard was
satisfied, and the whole suite was green. The data arrived, was paid
for, was stored, and was then dropped on the way to the page.

That is a failure mode the guards cannot see. `ParseGuard` asks "did we
read anything out of a non-empty payload"; it cannot ask "did we read
everything worth reading", because only a person comparing the response
to the screen can answer that. These tests are that comparison, frozen.

WHAT WAS MISSING
----------------
* Archive mentions: the `description` — the only field that says what a
  hit IS. The table showed a title and a slug, and the slug is the title
  again with hyphens. A reviewer judging relevance, which is the single
  purpose of those rows, had nothing to judge on. Two further columns,
  Source and Date, had been on screen since the beginning and were
  always empty, because the provider call never requested the fields
  behind them. A permanently blank column reads as "the archive holds
  nothing here", which is a claim, and a false one.

* Company master: the registrar, registration number, category and
  sub-category, origin, the NIC code and activity, the status change
  date, the second line of the registered address, the pincode — and
  `statusUnderCIRP`, which says whether the company is in insolvency
  proceedings. The previous names were announced in a flag but never
  listed, so a reviewer was told a rename had happened and not told what
  the company used to be called, which is the part they need to search
  on.

* Directors: see the dedicated class below. The table contradicted
  itself.

* WHOIS: a field labelled "Registrant location" rendering city, state
  and country. The street was in the payload under `street1` and was
  never carried through.

* Associated names: listed bare, with the source's own confidence
  rating discarded. On an identity check that rating is most of what
  the row means.
"""

from __future__ import annotations

import pytest

from app.config import Settings
from app.providers import factsets as fx
from app.providers.filesure import normalise_directors, normalise_master

CIN = "U46909MH2020PLC351339"


def _role(designation, flag, ceased="", start="12/05/2020 00:00:00"):
    return {
        "cin": CIN, "ucin": CIN, "companyName": "EXAMPLE LIMITED",
        "role": "Director/Designated Partner", "designation": designation,
        "directorFlag": flag, "cessationDate": ceased,
        "currentDesignationDate": start,
    }


#: The live MCA master shape, with invented identifiers. The repository
#: is public; a real company's record is not ours to publish. Shapes are
#: what the adapter reads, values are what identify someone.
MASTER = {
    "cin": CIN,
    "company": "EXAMPLE LIMITED",
    "nameHistory": [{"oldName": "EXAMPLE PRIVATE LIMITED", "detectedAt": None}],
    "cinHistory": [{"oldCin": "U72900MH2020PTC351339", "detectedAt": "2026-10-10"}],
    "masterData": {
        "commonData": {
            "status": "Active", "company_name": "EXAMPLE LIMITED",
            "city": "Mumbai", "state": "Maharashtra", "district": "Mumbai",
            "pincode": "400072",
            "address_line1": "Example Lighthall A Wing 6 Flr",
            "address_line2": "Example Road, Andheri East,",
            "roc_code": "Registrar of Companies, Maharashtra, Mumbai",
            "registration_number": "351339",
            "company_category": "Company limited by shares",
            "company_sub_category": "Non-government company",
            "company_origin": "Indian",
            "class_of_company": "Public",
            "nic_primary_code": "46909",
            "nic_primary_description": "Other non-specialised wholesale trade n.e.c.",
            "status_change_date": "2020-12-06",
            "holding_company_cin": "",
            "amalgamated_date": None,
            "number_of_directors": 9,
            "number_of_partners": 0,
            "number_of_designated_partners": 0,
            "small_company_flag": "N",
            "paid_up_capital": "63015969430",
            "authorised_capital": "210800000000",
            "date_of_incorporation": "2020-12-05",
        },
        "companyData": {
            "CIN": CIN, "companyType": "Company", "llpStatus": "Active",
            "classOfCompany": "Public", "whetherListedOrNot": "N",
            "statusUnderCIRP": "", "subscribedCapital": "",
            "rocName": "Registrar of Companies, Maharashtra, Mumbai",
            "mainDivision": "46",
            "mainDivisionDescription": "WHOLESALETRADE,EXCEPTOFMOTORVEHICLES",
            "MCAMDSCompanyAddress": [{
                "addressType": "Registered Address",
                "streetAddress": "Example Lighthall A Wing 6 Flr",
                "streetAddress2": "Example Road, Andheri East,",
                "city": "Mumbai", "district": "Mumbai",
                "state": "Maharashtra", "postalCode": "400072",
            }],
        },
        "directorData": [
            # The row that produced the self-contradiction: one role
            # ended on the same day another began.
            {"DIN": "10904332", "FirstName": "AADIT", "MiddleName": "",
             "LastName": "EXAMPLE", "dateOfAppointment": "02/04/2025",
             "MCAUserRole": [
                 _role("CEO", "N", start="12/24/2025 00:00:00"),
                 _role("Managing Director", "Y", start="12/24/2025 00:00:00"),
                 _role("Director", "Y", ceased="12/22/2025",
                       start="04/04/2025 00:00:00"),
             ]},
            # Named in the same list, and not on the board.
            {"DIN": "06557158", "FirstName": "SAMAD", "MiddleName": "",
             "LastName": "EXAMPLE", "dateOfAppointment": "12/27/2024",
             "MCAUserRole": [_role("Company Secretary", "N",
                                   start="12/27/2024 00:00:00")]},
        ],
        "indexChargesData": [],
    },
}


def _master_facts(**overrides):
    payload = MASTER
    if overrides:
        import copy

        payload = copy.deepcopy(MASTER)
        payload["masterData"]["companyData"].update(overrides)
    parsed = normalise_master(
        payload, {"record_updated_at": "2026-11-09T20:52:47.000Z"})
    return parsed, fx.master(parsed, subject="EXAMPLE LIMITED")


def _labelled(facts):
    return {f["label"]: f["value"] for f in facts.get("fields", [])}


# =====================================================================
# Archive mentions
# =====================================================================

class TestArchiveMentionsShowWhatTheHitIs:
    PAYLOAD = {
        "found": 107, "returned": 2,
        "note": "Loose keyword matches across all uploads.",
        "docs": [
            {"title": "A Title", "identifier": "a-title",
             "description": "What this upload actually contains."},
            # The archive index returns the SAME field as a list on some
            # rows, because it stores repeated values as arrays. Passed
            # through, a raw Python list reached the table cell.
            {"title": "B Title", "identifier": "b-title",
             "description": ["First note", "Second note"],
             "creator": ["Someone", "Someone Else"]},
        ],
    }

    def _rows(self):
        return fx.mentions(self.PAYLOAD)["table"]["rows"]

    def test_the_description_column_exists(self):
        """THE REGRESSION. Title and identifier only — and the identifier
        is the title again, hyphenated."""
        labels = [c["label"] for c in fx.mentions(self.PAYLOAD)["table"]["columns"]]
        assert "Description" in labels

    def test_the_description_is_shown(self):
        assert self._rows()[0]["description"] == "What this upload actually contains."

    def test_a_list_valued_field_becomes_one_string(self):
        assert self._rows()[1]["description"] == "First note · Second note"
        assert self._rows()[1]["creator"] == "Someone · Someone Else"

    def test_no_cell_is_a_python_list(self):
        """A list reaching a table cell renders as `['a', 'b']` on the
        client's screen, brackets and quotes included."""
        for row in self._rows():
            for value in row.values():
                assert not isinstance(value, (list, tuple, dict))

    def test_html_in_a_description_is_stripped(self):
        """Uploaders paste markup into these freely."""
        out = fx.mentions({"docs": [{"title": "T", "identifier": "i",
                                     "description": "<p>Hello <b>there</b></p>"}]})
        assert out["table"]["rows"][0]["description"] == "Hello there"

    def test_a_very_long_description_is_truncated_visibly(self):
        out = fx.mentions({"docs": [{"title": "T", "identifier": "i",
                                     "description": "x" * 5000}]})
        text = out["table"]["rows"][0]["description"]
        assert len(text) < 500
        assert text.endswith("…"), "truncation must be visible, not silent"

    def test_the_provider_asks_for_the_columns_the_table_shows(self):
        """Source and Date were on screen from the start and always
        empty, because the search call never requested those fields. A
        column that can never fill is a claim about the archive."""
        import inspect

        from app.providers import archive

        source = inspect.getsource(archive.ArchiveProvider.mentions)
        for field in ("description", "creator", "publicdate"):
            assert f'"{field}"' in source


# =====================================================================
# Company master
# =====================================================================

class TestCompanyMasterShowsWhatMcaSent:
    @pytest.mark.parametrize("label,expected", [
        ("Registrar", "Registrar of Companies, Maharashtra, Mumbai"),
        ("Registration number", "351339"),
        ("Category", "Company limited by shares"),
        ("Sub-category", "Non-government company"),
        ("Origin", "Indian"),
        ("Status last changed", "06 Dec 2020"),
        ("NIC activity", "46909 · Other non-specialised wholesale trade n.e.c."),
    ])
    def test_a_field_mca_sent_is_on_the_dossier(self, label, expected):
        """Each of these was in the payload and on no screen."""
        assert _labelled(_master_facts()[1])[label] == expected

    def test_the_registered_address_has_its_second_line(self):
        """It read "Example Lighthall A Wing 6 Flr, Mumbai, Maharashtra" —
        a building with no street. Notice cannot be served on that."""
        value = _labelled(_master_facts()[1])["Registered address"]
        assert "Example Road, Andheri East" in value
        assert "400072" in value

    def test_the_address_does_not_double_its_separators(self):
        """MCA's line 2 ends with a comma of its own."""
        assert ",," not in _labelled(_master_facts()[1])["Registered address"]

    def test_the_district_is_not_repeated_when_it_equals_the_city(self):
        """"Mumbai, Mumbai" reads as our bug, not their data."""
        assert _labelled(_master_facts()[1])["Registered address"].count("Mumbai") == 1

    def test_previous_names_are_listed_not_merely_announced(self):
        """A flag said the company had been renamed. It did not say what
        the old name was — and an adverse-media search run against the
        current name will not find anything filed under the old one."""
        table = _master_facts()[1]["table"]
        assert "EXAMPLE PRIVATE LIMITED" in [r["was"] for r in table["rows"]]
        assert "U72900MH2020PTC351339" in [r["was"] for r in table["rows"]]

    def test_the_history_table_says_which_changed(self):
        table = _master_facts()[1]["table"]
        assert {r["what"] for r in table["rows"]} == {"Name", "CIN"}

    def test_no_history_means_no_empty_table(self):
        import copy

        payload = copy.deepcopy(MASTER)
        payload["nameHistory"] = []
        payload["cinHistory"] = []
        parsed = normalise_master(payload, {})
        assert fx.master(parsed).get("table") is None


class TestInsolvencyIsNotAFieldItIsAFinding:
    def test_a_solvent_company_shows_no_cirp_row(self):
        """MCA sends `""`, not null. Rendered, an empty string reads as a
        stated fact; the row is simply absent instead."""
        parsed, facts = _master_facts()
        assert parsed["cirp_status"] is None
        assert "Status under CIRP" not in _labelled(facts)

    def test_a_company_under_cirp_raises_a_bad_flag(self):
        """THE FIELD THAT WAS GOING STRAIGHT TO THE FLOOR. A company in
        the insolvency resolution process is a different counterparty,
        and MCA tells us plainly."""
        _, facts = _master_facts(statusUnderCIRP="Under CIRP")
        bad = [f for f in facts["flags"] if f["level"] == "bad"]
        assert bad, "insolvency must not be a quiet field in a list"
        assert "insolvency" in bad[0]["label"].lower()

    def test_it_also_appears_as_a_field(self):
        _, facts = _master_facts(statusUnderCIRP="Under CIRP")
        assert _labelled(facts)["Status under CIRP"] == "Under CIRP"


class TestFieldsThatWouldBeNoiseAreOmitted:
    """Three "not returned" rows on every dossier is how a reader learns
    to stop reading the field list."""

    @pytest.mark.parametrize("label", [
        "Holding company CIN", "Amalgamated", "Partners", "Designated partners",
    ])
    def test_an_llp_or_group_field_is_absent_on_a_plain_company(self, label):
        assert label not in _labelled(_master_facts()[1])


# =====================================================================
# Directors
# =====================================================================

class TestTheDirectorsTableNoLongerContradictsItself:
    @staticmethod
    def _rows():
        directors = normalise_directors(MASTER)
        facts = fx.directors(directors, reported_count=9)
        return {r["name"]: r for r in facts["table"]["rows"]}, facts

    def test_the_regression_a_serving_director_shows_no_leaving_date(self):
        """THE BUG THE CLIENT WOULD HAVE ASKED ABOUT. The old table put
        "Ceased 22 Dec 2025" beside a Still-serving count that included
        the same person. Both were true — of two different roles. He
        stopped being a plain Director and became Managing Director on
        the same day."""
        rows, _ = self._rows()
        aadit = rows["AADIT EXAMPLE"]
        assert aadit["standing"] == "Serving"
        assert "22 Dec 2025" not in str(aadit["standing"])

    def test_the_role_that_ended_is_still_reported_with_its_date(self):
        """Resolving the contradiction must not lose the fact."""
        rows, _ = self._rows()
        assert "Director (to 22 Dec 2025)" in rows["AADIT EXAMPLE"]["former"]

    def test_current_roles_carry_their_start_dates(self):
        rows, _ = self._rows()
        current = rows["AADIT EXAMPLE"]["current"]
        assert "Managing Director (from 24 Dec 2025)" in current
        assert "CEO (from 24 Dec 2025)" in current

    def test_a_ceased_role_is_not_listed_as_current(self):
        rows, _ = self._rows()
        assert "Director (" not in rows["AADIT EXAMPLE"]["current"].replace(
            "Managing Director (", "")

    def test_an_officer_is_marked_as_not_holding_a_board_seat(self):
        """MCA sends `directorFlag`. A company secretary appears in the
        directors payload and is not a director; the table said nothing
        about the difference."""
        rows, _ = self._rows()
        assert rows["SAMAD EXAMPLE"]["board"] == "No"
        assert rows["AADIT EXAMPLE"]["board"] == "Yes"

    def test_the_stats_separate_people_named_from_board_seats(self):
        _, facts = self._rows()
        stats = {s["label"]: s["value"] for s in facts["stats"]}
        assert stats["People named"] == "2"
        assert stats["Hold a board seat"] == "1"

    def test_the_gap_against_mcas_own_count_is_explained(self):
        """MCA says 9 and names 11 people on the live record. Left
        unexplained, that reads as our parser losing or inventing
        directors, and a client distrusts both numbers."""
        _, facts = self._rows()
        bodies = " ".join(f.get("detail") or "" for f in facts["flags"])
        assert "officers" in bodies.lower()

    def test_no_flag_when_the_counts_agree(self):
        directors = normalise_directors(MASTER)
        facts = fx.directors(directors, reported_count=len(directors))
        labels = " ".join(f["label"] for f in facts["flags"])
        assert "count differs" not in labels

    def test_a_person_who_has_actually_left_says_so_with_the_date(self):
        left = {
            "DIN": "08985160", "FirstName": "SHRUTI", "MiddleName": "",
            "LastName": "EXAMPLE", "dateOfAppointment": "12/05/2020",
            "MCAUserRole": [_role("Director", "Y", ceased="11/15/2021")],
        }
        payload = {"cin": CIN, "masterData": {"directorData": [left]}}
        rows = normalise_directors(payload)
        facts = fx.directors(rows)
        cell = facts["table"]["rows"][0]["standing"]
        assert cell.startswith("Left")
        assert "15 Nov 2021" in cell


# =====================================================================
# WHOIS and associated names
# =====================================================================

class TestTheRegistrantAddressIsAnAddress:
    def test_the_street_is_shown(self):
        """The field was labelled "Registrant location" and rendered
        city, state and country. The street sat in the payload under
        `street1` and was never carried out of the normaliser."""
        facts = fx.whois_current({
            "registrant_street": "12 Example Road",
            "registrant_city": "Mumbai",
            "registrant_state": "Maharashtra",
            "registrant_postal_code": "400072",
            "registrant_country": "India",
        })
        value = _labelled(facts)["Registrant address"]
        assert value.startswith("12 Example Road")
        assert "400072" in value

    def test_the_normaliser_reads_street1(self):
        import inspect

        from app.providers import whoisxml

        assert "street1" in inspect.getsource(whoisxml)

    def test_a_masked_record_does_not_invent_an_address(self):
        facts = fx.whois_current({"masked": True})
        assert _labelled(facts)["Registrant address"] is None


class TestAssociatedNamesKeepTheirConfidence:
    DATA = {
        "verified_name": "TEST SUBJECT",
        "associated_names": [
            {"name": "TEST SUBJECT", "source": "s17", "confidence_score": "high"},
            {"name": "T SUBJECT", "source": "s04", "confidence_score": "medium"},
            {"name": "TESTY SUBJECT", "source": "s09"},
        ],
    }

    def test_the_sources_own_rating_is_shown(self):
        """A match the source rated "medium" sat on the report looking
        exactly like one it rated "high"."""
        value = _labelled(fx.person_footprint(self.DATA))["Other names seen"]
        assert "T SUBJECT (medium confidence)" in value

    def test_a_name_with_no_rating_is_not_given_one(self):
        value = _labelled(fx.person_footprint(self.DATA))["Other names seen"]
        assert "TESTY SUBJECT," in value + "," and "TESTY SUBJECT (" not in value

    def test_the_verified_name_is_not_repeated_as_an_other_name(self):
        value = _labelled(fx.person_footprint(self.DATA))["Other names seen"]
        assert "TEST SUBJECT (" not in value

    def test_the_rating_is_not_presented_as_a_verification(self):
        """It is the provider's number, on a scale they do not publish."""
        field = next(f for f in fx.person_footprint(self.DATA)["fields"]
                     if f["label"] == "Other names seen")
        assert "never as a verification" in (field.get("note") or "")


# =====================================================================
# Case detail — the worst of them
# =====================================================================

#: The live consumer-complaint shape, 2026-12-02, with invented
#: identifiers. The Marathi is left as the court wrote it, shortened:
#: the point of the test is that it SURVIVES to the screen, and a
#: translated fixture would prove the opposite of what is wanted.
CASE = {
    "cnr": "JAGMADA000000000",
    "case_number": "DC/000/CC/000/2025",
    "case_status": "PENDING",
    "is_pending": True,
    "case_type_label": "Consumer Complaint",
    "court_name": "Mumbai(Suburban)",
    "district": "Additional DCF, Mumbai(Suburban)",
    "bench_name": "Mumbai(Suburban)",
    "petitioners": ["A COMPLAINANT"],
    "respondents": ["EXAMPLE PRIVATE LIMITED"],
    "filing_date": "2025-08-29",
    "first_hearing_date": "2025-08-29",
    "next_hearing_date": "2026-11-06",
    "last_hearing_date": "2025-08-29T00:00:00Z",
    "stage_of_case": "PENDING",
    "stage_of_case_raw": "ADJOURN",
    "filing_to_first_hearing_days": 0,
    "hearing_count": 8,
    "order_count": 5,
    "judgment_count": 0,
    "has_fir": False,
    "petitioner_advocates": [],
    "respondent_advocates": [],
    "linked_cases": [],
    "caveats": [],
    "interlocutory_applications": [],
    "hearing_history": [
        {"hearingDate": "2025-08-29", "purposeOfListing": "Submitted"},
        {"judge": "FIRST MEMBER,SECOND MEMBER",
         "hearingDate": "2025-10-01", "purposeOfListing": "ADJOURN"},
        {"judge": "SECOND MEMBER,FIRST MEMBER",
         "hearingDate": "2026-08-12", "purposeOfListing": "ADJOURN"},
        # Two rows the court records with NO date at all.
        {"purposeOfListing": "REGISTERED"},
        {"purposeOfListing": "Hearing - 0"},
    ],
    "interim_orders": [
        {"orderUrl": "order-1.pdf", "orderDate": "2025-10-01",
         "description": "तक्रारदार व त्यांचे वकील हजर. दाखलकामी ऐकले."},
        {"orderUrl": "order-5.pdf", "orderDate": "2026-08-12",
         "description": "तक्रारदार यांचे वकील हजर. " + "सामनेवाले गैरहजर. " * 40},
    ],
}


class TestTheCaseTimelineIsOnTheScreen:
    """THE BIGGEST OMISSION FOUND SO FAR.

    The dossier showed "Hearings 8" and "Orders 5" — two numbers — and
    discarded the thirteen rows behind them. A matter adjourned six
    times without being heard and a matter argued over six sittings are
    both "8", and they are not the same case.
    """

    @staticmethod
    def _facts():
        return fx.case_detail(CASE)

    def test_there_is_a_timeline_at_all(self):
        assert self._facts().get("table") is not None

    def test_every_hearing_and_every_order_is_a_row(self):
        rows = self._facts()["table"]["rows"]
        assert len(rows) == len(CASE["hearing_history"]) + len(CASE["interim_orders"])

    def test_hearings_and_orders_share_one_chronology(self):
        """They are one sequence in life — the court sits, an order
        follows. Two separate tables would mean reconstructing the order
        by eye, and the envelope carries one table anyway."""
        events = {r["event"] for r in self._facts()["table"]["rows"]}
        assert events == {"Hearing", "Order"}

    def test_newest_first(self):
        dated = [r["date"] for r in self._facts()["table"]["rows"] if r["date"]]
        assert dated[0] == "12 Aug 2026"
        assert dated[-1] == "29 Aug 2025"

    def test_the_judges_are_named(self):
        """Who heard the matter is on the row. It was nowhere."""
        rows = self._facts()["table"]["rows"]
        assert any("FIRST MEMBER" in (r["judge"] or "") for r in rows)

    def test_a_judge_list_is_split_on_the_commas_the_court_used(self):
        rows = self._facts()["table"]["rows"]
        # The court writes the names in a different order on
        # different rows; that order is theirs and is preserved.
        judged = next(r for r in rows if r["judge"])
        assert judged["judge"] == "SECOND MEMBER, FIRST MEMBER"
        assert all(", " in r["judge"] for r in rows if r["judge"])

    def test_undated_entries_are_kept_not_dropped(self):
        """Two live rows carry a purpose and no date. Dropping them would
        silently shorten a case history."""
        rows = self._facts()["table"]["rows"]
        undated = [r for r in rows if not r["date"]]
        assert len(undated) == 2
        assert {r["purpose"] for r in undated} == {"REGISTERED", "Hearing - 0"}

    def test_undated_entries_sort_last_and_are_explained(self):
        facts = self._facts()
        rows = facts["table"]["rows"]
        assert rows[-1]["date"] is None
        assert "no date" in (facts.get("note") or "")


class TestTheOrdersSayWhatTheySay:
    def test_each_interim_order_is_a_document(self):
        """`order_count: 5` was the entire report of five court orders
        whose text was sitting in the payload."""
        docs = fx.case_detail(CASE).get("documents") or []
        assert len(docs) == len(CASE["interim_orders"])

    def test_the_order_text_is_shown(self):
        docs = fx.case_detail(CASE)["documents"]
        assert any("तक्रारदार" in (d.get("excerpt") or "") for d in docs)

    def test_the_court_language_is_not_translated(self):
        """Translating a judge's words on an audit file puts our wording
        in their mouth. It is shown as the court wrote it."""
        docs = fx.case_detail(CASE)["documents"]
        assert docs[-1]["excerpt"].startswith("तक्रारदार")

    def test_each_order_is_titled_with_its_date(self):
        titles = [d["title"] for d in fx.case_detail(CASE)["documents"]]
        assert "Interim order · 12 Aug 2026" in titles

    def test_a_long_order_is_marked_as_shortened(self):
        """The cap is deliberate — a fact blob loads with the whole page.
        What must not happen is a silent cut."""
        docs = fx.case_detail(CASE)["documents"]
        long_one = max(docs, key=lambda d: len(d.get("excerpt") or ""))
        assert long_one["excerptTruncated"] is True

    def test_no_order_pretends_to_be_a_link(self):
        """The provider gives a bare file name, `order-1.pdf`, which is
        not a URL this application serves. Rendering it as an href would
        produce a page of broken links."""
        for doc in fx.case_detail(CASE)["documents"]:
            assert "href" not in doc


class TestTheCaseFieldsThatWereMissing:
    def test_the_stage_is_shown(self):
        """`case_status` says PENDING on a matter adjourned six times
        running. `stageOfCase` says ADJOURN, and was not read."""
        assert _labelled(fx.case_detail(CASE))["Stage"] == "ADJOURN"

    @pytest.mark.parametrize("label,expected", [
        ("Last hearing", "29 Aug 2025"),
        ("Bench", "Mumbai(Suburban)"),
        ("Filing to first hearing", "0"),
    ])
    def test_a_field_the_payload_carried(self, label, expected):
        assert _labelled(fx.case_detail(CASE))[label] == expected

    def test_empty_lists_do_not_each_become_a_row(self):
        """Linked cases, caveats and advocates are all empty here. Six
        "not returned" rows is how a reader learns to stop reading."""
        labels = _labelled(fx.case_detail(CASE))
        for absent in ("Linked cases", "Caveats", "Notices",
                       "Petitioner advocates", "Interlocutory applications"):
            assert absent not in labels

    def test_but_they_appear_once_the_court_reports_one(self):
        import copy

        case = copy.deepcopy(CASE)
        case["linked_cases"] = [{"cnr": "X"}, {"cnr": "Y"}]
        case["caveats"] = [{"by": "someone"}]
        labels = _labelled(fx.case_detail(case))
        assert labels["Linked cases"] == "2"
        assert labels["Caveats"] == "1"

    def test_the_normaliser_reads_the_hearing_history(self):
        """The factset can only show what the parser carried out of the
        payload, and `historyOfCaseHearings` was never read."""
        import inspect

        from app.providers import ecourts

        source = inspect.getsource(ecourts)
        assert "historyOfCaseHearings" in source
        assert "stageOfCaseRaw" in source

    def test_a_case_with_no_history_gets_no_empty_timeline(self):
        import copy

        bare = copy.deepcopy(CASE)
        bare["hearing_history"] = []
        bare["interim_orders"] = []
        facts = fx.case_detail(bare)
        assert facts.get("table") is None
        assert facts.get("documents") is None


# =====================================================================
# The rule, not the instances
# =====================================================================

def test_the_parser_version_was_bumped():
    """Every one of the above changes what a reader can conclude from a
    stored row, so every stored row has to rebuild. A fix that does not
    bump this reaches new checks only, and the dossier a client already
    has stays wrong."""
    from app.domain.facts import PARSER_VERSION

    assert int(PARSER_VERSION) >= 8
