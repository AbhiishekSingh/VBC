"""The check catalog: all 47 checks, including the 8 that have no live provider.

The unconfigured checks are NOT omitted. They are seeded with
``state=NOT_CONFIGURED`` so that a gap in coverage is a visible row rather
than an absence — in an audit product, silence must never look like a clean
result. Enabling GST later is an adapter plus a state flag, not a migration.

Cost units are never summed together: rupees (FileSure), credits (WhoisXML)
and screenshot credits are three separate budgets.
"""

from __future__ import annotations

from app.domain.types import (
    CheckDefinition,
    CheckParam,
    CheckState,
    Provider,
)

ACTIVE = CheckState.ACTIVE
HOOK = CheckState.NOT_CONFIGURED

FS, WX, FA, EC, AR, IH, GL, NONE = (
    Provider.FILESURE,
    Provider.WHOISXML,
    Provider.FINAGG,
    Provider.ECOURTS,
    Provider.ARCHIVE,
    Provider.IN_HOUSE,
    Provider.GRIDLINES,
    Provider.NONE,
)


class CheckGroup:
    MCA = "mca"
    DOMAIN = "domain"
    WEB = "web"
    INTERNAL = "internal"
    ADMIN = "admin"
    TAX = "tax"
    SANCTIONS = "sanctions"
    REP = "rep"
    #: Person-level checks on the vendor's own contact number. Kept as its
    #: OWN group, not folded into Identity & Tax, because these read a
    #: named individual's records rather than a company's and the screen
    #: has to make that visible before an analyst ticks one.
    PERSON = "person"


#: ORDER IS THE SCREEN ORDER, everywhere: Step 2, the findings page and
#: the "run more checks" dialog all read this tuple top to bottom.
#:
#: Re-ordered 9 Nov 2026 on the product owner's instruction — person
#: records first, then the website checks, then MCA, then the rest. It
#: follows the order the work is actually done in: a director list comes
#: out of MCA, their numbers come out of the person checks, and those
#: numbers then drive more person checks. The group an analyst returns
#: to most often should not be at the bottom of a list of nine.
CHECK_GROUPS: tuple[dict, ...] = (
    {"id": CheckGroup.PERSON, "name": "Contact Person — personal records", "source": "Gridlines · consent required", "mark": "P", "configured": True},
    {"id": CheckGroup.DOMAIN, "name": "Website & Domain Ownership", "source": "WhoisXML", "mark": "D", "configured": True},
    {"id": CheckGroup.WEB, "name": "Web Presence History", "source": "archive.org · free", "mark": "W", "configured": True},
    {"id": CheckGroup.MCA, "name": "Company Registry — MCA", "source": "FileSure", "mark": "M", "configured": True},
    {"id": CheckGroup.TAX, "name": "Identity & Tax", "source": "FinAGG GSP · GST", "mark": "G", "configured": True},
    {"id": CheckGroup.REP, "name": "Litigation & Reputation", "source": "eCourtsIndia · LegalCheck", "mark": "L", "configured": True},
    {"id": CheckGroup.INTERNAL, "name": "Internal Checks", "source": "our database · free", "mark": "I", "configured": True},
    {"id": CheckGroup.ADMIN, "name": "Account & Data Freshness", "source": "FileSure · admin", "mark": "A", "configured": True},
    {"id": CheckGroup.SANCTIONS, "name": "Sanctions & Watchlists", "source": "not configured", "mark": "—", "configured": False},
)


def _p(key: str, label: str, **kw) -> CheckParam:
    return CheckParam(key=key, label=label, **kw)


CHECKS: tuple[CheckDefinition, ...] = (
    # ================= Group M · Company Registry (FileSure) ==============
    CheckDefinition(
        id="master",
        group=CheckGroup.MCA,
        name="Company master",
        endpoint="GET /v1/companies/{id}",
        provider=FS,
        note=("Status, incorporation date, capital, registered address. "
              "Accepts a CIN, an LLPIN or an FCIN — the source detects which."),
        cost_paisa=500,    # ₹5.00  companies.master
        feeds=("S1", "S2"),
        params=(
            _p("cin", "CIN / LLPIN / FCIN", required=True, from_vendor="cin",
               placeholder="U21029MH2013PTC245119 · ACK-2998"),
            # NO "Auto-detect" OPTION, and the default is NOT a fixed
            # "cin". The form sets this from the identifier that was
            # actually typed — `domain.validation.detect_id_type` — so the
            # control always shows a real value and an LLPIN selects
            # "llpin" by itself.
            #
            # That distinction is the whole point. This was once a
            # cin/name select: "name" is not a value the API accepts, and
            # the adapter pinned "cin" regardless, which made every LLP
            # un-auditable because the provider then applied CIN
            # validation to an LLPIN and answered 400. Pinning "cin" as a
            # literal default would reintroduce exactly that. Deriving it
            # from the input does not.
            _p("idType", "Identifier type", type="select",
               options=("cin", "llpin", "fcin"),
               default="cin"),
        ),
    ),
    CheckDefinition(
        id="resolve",
        group=CheckGroup.MCA,
        name="Resolve company name → CIN",
        endpoint="GET /v1/companies/resolve?q={name}",
        provider=FS,
        note="Only needed when the client submits a name rather than a CIN",
        cost_paisa=500,    # ₹5.00  companies.resolve
        params=(
            _p("q", "Company name to search", required=True, from_vendor="name",
               placeholder="e.g. Meridian Packaging"),
            _p("state", "State", placeholder="Maharashtra"),
            _p("city", "City", placeholder="Mumbai"),
            _p("limit", "Max results", type="number", default="10"),
        ),
    ),
    CheckDefinition(
        id="dirs",
        group=CheckGroup.MCA,
        name="Directors list",
        endpoint="included in company master",
        provider=FS,
        note="DIN, name, appointment date, other directorships",
        requires=("master",),
    ),
    CheckDefinition(
        id="dresolve",
        group=CheckGroup.MCA,
        name="Resolve director name → DIN",
        endpoint="GET /v1/directors/resolve?q={name}",
        provider=FS,
        note=(
            "Needed when a client gives a director's name rather than a DIN. "
            "totalDirectorshipCount is a free red-flag metric — an unusually "
            "high count is the classic mass-director pattern."
        ),
        cost_paisa=500,    # ₹5.00  directors.resolve
        params=(
            _p("q", "Director name to search", required=True,
               placeholder="e.g. Amit Sharma"),
            _p("limit", "Max results", type="number", default="10"),
        ),
    ),
    CheckDefinition(
        id="dprof",
        group=CheckGroup.MCA,
        name="Director full profile",
        endpoint="GET /v1/directors/{din}",
        provider=FS,
        note="Full directorship history including cessation dates",
        cost_paisa=500,    # ₹5.00  directors.profile
        requires=("dirs",),
        params=(
            _p("din", "DIN", from_result="dirs",
               placeholder="blank = every director found on the company"),
        ),
    ),
    CheckDefinition(
        id="dcontact",
        group=CheckGroup.MCA,
        name="Director contact details",
        endpoint="GET /v1/directors/{din}/contact",
        provider=FS,
        note="Mobile and email as filed with MCA — number is returned masked",
        cost_paisa=5,      # ₹0.05  directors.contact (needs the ₹50 unlock)
        needs_director_unlock=True,
        requires=("dirs",),
        params=(
            _p("din", "DIN", from_result="dirs",
               placeholder="blank = every director found on the company"),
        ),
    ),
    CheckDefinition(
        id="charges",
        group=CheckGroup.MCA,
        name="Charges and secured loans",
        endpoint="included in company master",
        provider=FS,
        note="Open and satisfied charges, lender, amount",
        requires=("master",),
    ),
    CheckDefinition(
        id="filings",
        group=CheckGroup.MCA,
        name="Filing history",
        endpoint="GET /v1/companies/{cin}/filings",
        provider=FS,
        note="Filtered to AOC-4, MGT-7, CHG and ADT-1 forms",
        cost_paisa=500,    # ₹5.00  companies.filings.list
        requires=("master",),
        params=(
            _p("formId", "Form type", type="select",
               options=("All forms", "AOC-4", "MGT-7", "CHG-9", "CHG-4", "ADT-1"),
               default="All forms"),
            _p("year", "Year", type="number", placeholder="2024"),
            # 200 is the provider's maximum and one call costs ₹5 whatever
            # the limit, so 50 was paying full price for a quarter of the
            # data. A company can hold thousands of filings — Reliance has
            # 3,209 — and page 1 of 50 was all anyone ever saw.
            _p("limit", "Results per page", type="number", default="200"),
            _p("page", "Page", type="number", default="1"),
        ),
    ),
    CheckDefinition(
        id="download",
        group=CheckGroup.MCA,
        name="Filing document download",
        endpoint="GET /v1/companies/{cin}/filings/{filingId}/download",
        provider=FS,
        note="Source PDFs attached to the report as evidence",
        cost_paisa=5,      # ₹0.05  companies.filings.download
        needs_company_unlock=True,
        requires=("filings",),
        params=(
            _p("filingId", "Filing ID", required=True, from_result="filings",
               placeholder="flg_Ui2a1vIty…"),
        ),
    ),
    CheckDefinition(
        id="frefresh",
        group=CheckGroup.MCA,
        name="Refresh filings from MCA",
        endpoint="POST /v1/companies/{cin}/filings/refresh",
        provider=FS,
        note=(
            "₹5 filings-only refresh, distinct from the ₹150 full update. Has "
            "its own ~6h cooldown and can return fromCache:true — billing you "
            "for cached data with no fresh MCA pull. Check cooldownUntil first."
        ),
        cost_paisa=500,    # ₹5.00  companies.filings.refresh
        requires=("master",),
        params=(
            _p("cin", "CIN", required=True, from_vendor="cin",
               placeholder="U21029MH2013PTC245119"),
        ),
    ),
    CheckDefinition(
        id="fin",
        group=CheckGroup.MCA,
        name="Filed financial statements",
        endpoint="GET /v1/companies/{cin}/extractions/{form}/{year}",
        provider=FS,
        note=(
            "Government-filed XBRL — revenue, profit, net worth, cash flow. "
            "Reaching it is a THREE-step drill-down: available form types, "
            "then available years, then the filing itself. Year gaps in step 2 "
            "are a compliance signal, not an error."
        ),
        cost_paisa=5,      # ₹0.05  companies.extractions.data
        needs_company_unlock=True,
        requires=("master",),
        # NO feeds. This said ("N3",) from when N3 meant "Turnover of the
        # Vendor" — this codebase's own addition to the client's model. The
        # October migration retired it: N3 now means Conflict of Interest,
        # and `_write_auto_ratings` writes nothing from this check. The
        # declaration was left behind, so the catalog claimed a filed
        # balance sheet scored the conflict parameter.
        feeds=(),
        params=(
            _p("formType", "Form", type="select",
               options=("AOC-4", "MGT-7", "PAS-3", "CHARGES"), default="AOC-4"),
            _p("year", "Year", type="number", placeholder="blank = latest filed"),
            _p("scope", "Scope", type="select",
               options=("standalone", "consolidated"), default="standalone"),
        ),
    ),
    # ================= Group D · Domain (WhoisXML) =========================
    CheckDefinition(
        id="whois",
        group=CheckGroup.DOMAIN,
        name="Domain ownership history",
        endpoint="GET /whois-history/api/v1",
        provider=WX,
        note="Registrant, registrar and nameserver changes over time",
        credits=50,
        feeds=("S3",),
        params=(
            _p("domainName", "Domain", required=True, from_vendor="domain",
               placeholder="example.com"),
            _p("mode", "Mode", type="select",
               options=("purchase — full records (50 credits)", "preview — count only"),
               default="purchase — full records (50 credits)"),
        ),
    ),
    CheckDefinition(
        id="dwhois",
        group=CheckGroup.DOMAIN,
        name="Domain registration & age",
        endpoint="GET /whoisserver/WhoisService",
        provider=WX,
        note="Who holds the domain now, how old it is, and when it "
             "expires. A snapshot — NOT a history of ownership changes.",
        # ONE credit, against Domain ownership history's fifty. A
        # different WhoisXML product billed from a different pool, which
        # is why it answered 200 on 11 Nov 2026 while the Domain
        # Research Suite ones were returning 403 for insufficient
        # credits on the same key in the same minute.
        credits=1,
        # DELIBERATELY FEEDS NOTHING. S3 is fed by `whois`, and two
        # checks writing one SCAN parameter is a race whose winner
        # depends on dispatch order — the kind of thing that moves a
        # client-facing number for no reason anybody can reconstruct.
        # Domain age reaches the score through `whois` or not at all,
        # until somebody decides which source is authoritative.
        feeds=(),
        params=(
            _p("domainName", "Domain", required=True, from_vendor="domain",
               placeholder="example.com"),
        ),
    ),
    CheckDefinition(
        id="reput",
        group=CheckGroup.DOMAIN,
        name="Domain trust score",
        endpoint="GET /domain-reputation/api/v2",
        provider=WX,
        note="0–100 reputation with WHOIS and SSL sanity checks",
        credits=1,
        params=(
            _p("domainName", "Domain", required=True, from_vendor="domain",
               placeholder="example.com"),
            _p("mode", "Depth", type="select", options=("fast", "full"), default="fast"),
        ),
    ),
    CheckDefinition(
        id="ssl",
        group=CheckGroup.DOMAIN,
        name="SSL certificate",
        endpoint="GET /ssl-certificates/api/v1",
        provider=WX,
        note="Issuer, validity window, wildcard coverage — current certificate only",
        credits=1,
        params=(
            _p("domainName", "Domain", required=True, from_vendor="domain",
               placeholder="example.com"),
        ),
    ),
    CheckDefinition(
        id="rwhois",
        group=CheckGroup.DOMAIN,
        name="Other domains by the same owner",
        endpoint="POST /reverse-whois/api/v2",
        provider=WX,
        note="Portfolio check — needs a registrant value from ownership history",
        credits=1,
        requires=("whois",),
        params=(
            _p("searchTerm", "Registrant email / name / organisation",
               from_result="whois",
               placeholder="blank = taken from the ownership history result"),
            _p("searchType", "Search", type="select",
               options=("current", "historic"), default="current"),
        ),
    ),
    CheckDefinition(
        id="shot",
        group=CheckGroup.DOMAIN,
        name="Website screenshot",
        endpoint="GET /website-screenshot/api/v1",
        provider=WX,
        note="Live dated image embedded in the report",
        screenshots=1,
        params=(
            _p("url", "Full website URL", required=True, from_vendor="website",
               placeholder="https://example.com"),
            _p("imageOutputFormat", "Image format", type="select",
               options=("JPG", "PNG"), default="JPG"),
        ),
    ),
    # ================= Group W · Web presence (archive.org, free) =========
    CheckDefinition(
        id="avail",
        group=CheckGroup.WEB,
        name="Website existence check",
        endpoint="GET /wayback/available?url={domain}",
        provider=AR,
        note="Has the site ever been archived, and when was it last captured",
        params=(
            _p("url", "Domain", required=True, from_vendor="domain",
               placeholder="example.com"),
            _p("timestamp", "Closest to date", type="date"),
        ),
    ),
    CheckDefinition(
        id="cdx",
        group=CheckGroup.WEB,
        name="Full web presence timeline",
        endpoint="GET /cdx/search/cdx",
        provider=AR,
        note="When the site went live, outage periods, content-change events",
        feeds=("S3",),
        params=(
            _p("url", "Domain", required=True, from_vendor="domain",
               placeholder="example.com"),
            _p("matchType", "Scope", type="select",
               options=("domain — all pages", "prefix", "exact — homepage only"),
               default="domain — all pages"),
            _p("limit", "Max snapshots", type="number", default="50"),
            _p("from", "From date", type="date"),
            _p("to", "To date", type="date"),
        ),
    ),
    CheckDefinition(
        id="mentions",
        group=CheckGroup.WEB,
        name="Additional archive mentions",
        endpoint="GET /advancedsearch.php",
        provider=AR,
        note="Usually empty for smaller companies — every hit needs relevance review",
        params=(
            _p("q", "Search term", required=True, from_vendor="name",
               placeholder="company name"),
            _p("rows", "Max results", type="number", default="50"),
        ),
    ),
    # ================= Group I · Internal (in-house, free) ================
    CheckDefinition(
        id="dup",
        group=CheckGroup.INTERNAL,
        name="Duplicate vendor",
        endpoint="in-house",
        provider=IH,
        note="Matching GST, PAN or address already in the vendor master",
    ),
    CheckDefinition(
        id="rp",
        group=CheckGroup.INTERNAL,
        name="Related party",
        endpoint="in-house, over MCA director data",
        provider=IH,
        note="Shared directors or addresses with an existing vendor",
        requires=("dirs",),
    ),
    CheckDefinition(
        id="conflict",
        group=CheckGroup.INTERNAL,
        name="Director conflict of interest",
        endpoint="in-house, over MCA director data",
        provider=IH,
        note="Overlap between vendor directors and employee records",
        requires=("dirs",),
        # N3, not A3. A3 is "Risk Taking", one of the four psychometric
        # dimensions, and nothing automatic can fill it. The runner has
        # written N3 since the migration; this declaration did not follow.
        feeds=("N3",),
    ),
    # ================= Group A · Admin (FileSure housekeeping) ============
    CheckDefinition(
        id="ustatus",
        group=CheckGroup.ADMIN,
        name="Unlock status check",
        endpoint="GET /v1/companies/{cin}/unlock",
        provider=FS,
        note="Free. The unlock lifecycle runs this before any paid unlock "
             "whether or not it is ticked; tick it to see the result on the "
             "findings page",
        # NOT always=True, and NOT preselected. Nothing in this catalog is
        # selected on the analyst's behalf.
        #
        # It was forced on to protect against a duplicate ₹330 unlock. That
        # protection does not actually live here: CheckRunner._ensure_unlock
        # calls the free GET through FileSureProvider.ensure_unlocked() at
        # STEP 2, before any paid POST, regardless of what was selected. So
        # forcing the checkbox bought no safety — it only guaranteed a row
        # on the findings page, at the cost of the analyst not choosing it.
        #
        # If this is ever made deselectable-but-load-bearing again, check
        # _ensure_unlock first: THAT is the cost control.
        admin=True,
        params=(
            _p("cin", "CIN", required=True, from_vendor="cin",
               placeholder="U21029MH2013PTC245119"),
        ),
    ),
    CheckDefinition(
        id="refresh",
        group=CheckGroup.ADMIN,
        name="Refresh company data from MCA",
        endpoint="POST /v1/companies/{cin}/update",
        provider=FS,
        note="Async job, ~15 seconds. 48-hour cooldown before it can run again",
        cost_paisa=15000,  # ₹150   companies.update
        admin=True,
        params=(
            _p("cin", "CIN", required=True, from_vendor="cin",
               placeholder="U21029MH2013PTC245119"),
        ),
    ),
    CheckDefinition(
        id="usage",
        group=CheckGroup.ADMIN,
        name="Wallet balance and usage",
        endpoint="GET /v1/account/usage",
        provider=FS,
        note="Spend by endpoint over the last 30 days",
        admin=True,
    ),
    # ================= Group G · GST (FinAGG GSP) =========================
    #
    # Two calls, both on the Common APIs, both needing no taxpayer consent.
    #
    # FinAGG's other eleven endpoints — every Taxpayer API and both File
    # Download calls — authenticate AS THE TAXPAYER with an OTP sent to
    # their registered mobile. A vendor under assessment does not forward
    # an OTP, so those endpoints are not in this catalog and not in the
    # adapter. Composition status in particular is read from search.dty
    # rather than from the OTP-gated /returns/cmp endpoint, which would
    # otherwise be the obvious source for C3.
    CheckDefinition(
        id="gst",
        group=CheckGroup.TAX,
        name="GST registration and status",
        endpoint="GET /commonapi/{v}/search?action=TP",
        provider=FA,
        note="Registration status, taxpayer type, constitution, principal address",
        feeds=("C1", "C3", "C4", "C5"),
        params=(
            _p("gstin", "GSTIN", required=True, from_vendor="gst",
               placeholder="27AAACX1234C1ZV"),
        ),
    ),
    CheckDefinition(
        id="gstret",
        group=CheckGroup.TAX,
        name="GST return filing history",
        endpoint="GET /commonapi/{v}/returns?action=RETTRACK",
        provider=FA,
        note="Filed periods and dates — no invoice data, no consent needed",
        requires=("gst",),
        feeds=("C2",),
        params=(
            _p("gstin", "GSTIN", required=True, from_vendor="gst",
               placeholder="27AAACX1234C1ZV"),
            _p("fy", "Financial year", placeholder="2025-26"),
        ),
    ),
    CheckDefinition(
        id="courtsearch",
        group=CheckGroup.REP,
        name="Court case search",
        # v2 since 13 Nov 2026. v1 did not reject the old `parties`
        # filter — it ignored it and answered with the first page of all
        # 352 million cases in the index.
        endpoint="GET /v2/search",
        provider=EC,
        # PRICED, at last. Every eCourts check carried no `cost_paisa`,
        # so the catalogue said "free" on the screen while `config.py`
        # held ₹1.50 and ₹99 for the spend guard — two numbers for one
        # thing, and the one the analyst saw was the wrong one.
        #
        # Worse than cosmetic: with the price at zero the History ledger
        # totals zero, which is how three provider accounts ran dry in
        # the same week with nothing on any screen counting down.
        #
        # ₹0.60 search and ₹99 legal check are published. ₹1.50 for a
        # case detail came from a 402 we were shown, not from the docs.
        cost_paisa=60,     # ₹0.60 PAYG — ₹0.20 on subscription
        note="Cases naming this party, with petitioner/respondent so the side is visible",
        params=(
            _p("parties", "Party name", required=True, from_vendor="legal_name",
               placeholder="MERIDIAN PACKAGING PRIVATE LIMITED"),
            _p("courtCodes", "Court codes", placeholder="DLHC01"),
            _p("filingDateFrom", "Filed since", type="date"),
        ),
    ),
    CheckDefinition(
        id="courthearing",
        group=CheckGroup.REP,
        name="Upcoming hearings",
        endpoint="POST /causelist/cnr/batch",
        provider=EC,
        cost_paisa=60,   # ₹0.60 per distinct CNR
        note="Which matched cases are listed for hearing — active, not merely historical",
        requires=("courtsearch",),
    ),
    CheckDefinition(
        id="casedetail",
        group=CheckGroup.REP,
        name="Case detail",
        endpoint="GET /case/{cnr}",
        provider=EC,
        cost_paisa=150,   # ₹1.50 — from a 402, not published
        note="Full record for one case, including its order list",
        params=(
            _p("cnr", "CNR", required=True, from_result="courtsearch",
               placeholder="DLHC010001232024"),
        ),
    ),
    CheckDefinition(
        id="courtorders",
        group=CheckGroup.REP,
        name="Order text",
        endpoint="GET /case/{cnr}/order-md/{file}",
        provider=EC,
        cost_paisa=150,   # ₹1.50 — same family as case detail
        note="What the orders actually say — capped by VBC_ECOURTS_MAX_ORDERS",
        requires=("casedetail",),
    ),
    CheckDefinition(
        id="courtorderai",
        group=CheckGroup.REP,
        name="Order analysis (provider model)",
        endpoint="GET /case/{cnr}/order-ai/{file}",
        provider=EC,
        cost_paisa=150,   # ₹1.50 — same family as case detail
        note="PROVIDER-GENERATED analysis, not registry fact. See scope decision 1.",
        requires=("casedetail",),
    ),
    CheckDefinition(
        id="causelist",
        group=CheckGroup.REP,
        name="Cause list search",
        endpoint="GET /causelist/search",
        provider=EC,
        cost_paisa=60,   # ₹0.60 — the search family
        note="Scheduled hearings naming this party — fuzzy match, analyst confirms identity",
        params=(
            _p("litigant", "Party name", required=True, from_vendor="legal_name"),
            _p("state", "State code", placeholder="MH"),
            _p("limit", "Max rows", type="number", default="100"),
            _p("offset", "Skip rows", type="number", default="0"),
        ),
    ),
    # ---- Admin · reference data and freshness ---------------------------
    #
    # FIVE eCOURTS REFERENCE CHECKS WERE REMOVED HERE ON 2026-12-02:
    # `courtcaps`, `courtenums`, `courtstructure`, `courtdates` and
    # `courtchecks`. They described the API, never the vendor, and they
    # were rendering on client-facing dossiers under "Account & Data
    # Freshness" — a block whose best row said "45 searchable field(s)"
    # and whose worst said "Provider rejected the call".
    #
    # `courtdates` was also simply broken: it sent no filters and the
    # provider answered `400 MISSING_FILTER: At least one filter
    # parameter must be provided`. Every run of it was a guaranteed
    # failure printed on a report.
    #
    # NOTHING ELSE DEPENDED ON THEM. Each was referenced in exactly two
    # places — here and one dispatch branch in the runner. No `requires`,
    # no `feeds`, no risk rule, no SCAN parameter.
    #
    # THE ADAPTER METHODS STAY, and that is deliberate rather than
    # untidy. `search_capabilities()` is still called INTERNALLY by case
    # search to validate filter names, cached on the provider, and
    # removing it would disable that guard. The others follow the
    # pattern already set by `order/{file}` and `bulk-refresh`: coded,
    # tested, reachable from a REPL for debugging, exposed to nobody.
    #
    # The stored `vendor_checks` rows were deliberately NOT deleted —
    # `check_definitions` is a foreign-key parent and an audit file does
    # not get rewritten. They simply stop rendering, because Findings
    # builds its rows from the catalog rather than from stored results.
    CheckDefinition(
        id="caserefresh",
        group=CheckGroup.ADMIN,
        name="Refresh a case from source",
        endpoint="POST /case/{cnr}/refresh",
        provider=EC,
        cost_paisa=75,   # 0.75 credits per CNR, charged every request
        note="Async — queues a re-pull; the provider quotes 5-10 minutes",
        admin=True,
        params=(_p("cnr", "CNR", required=True, from_result="courtsearch"),),
    ),
    # ================= Hooks · defined, no provider wired up ==============
    CheckDefinition(
        id="pan", group=CheckGroup.TAX, name="PAN verification",
        endpoint="provider not selected", provider=NONE, state=HOOK,
        note="Identity substantiation",
    ),
    CheckDefinition(
        id="ofac", group=CheckGroup.SANCTIONS, name="OFAC / UN consolidated lists",
        endpoint="provider not selected", provider=NONE, state=HOOK,
    ),
    CheckDefinition(
        id="eusanc", group=CheckGroup.SANCTIONS, name="EU consolidated sanctions",
        endpoint="provider not selected", provider=NONE, state=HOOK,
    ),
    CheckDefinition(
        id="rbi", group=CheckGroup.SANCTIONS, name="RBI defaulter list",
        endpoint="provider not selected", provider=NONE, state=HOOK,
    ),
    CheckDefinition(
        id="news", group=CheckGroup.REP, name="Adverse news scan",
        endpoint="provider not selected", provider=NONE, state=HOOK,
    ),
    # ---- Litigation · eCourtsIndia LegalCheck ------------------------
    #
    # NOT case search. A name-based court search is noisy in both
    # directions, and a fixed penalty on a fuzzy name match occasionally
    # condemns the wrong company with nothing to show the analyst that is
    # what happened. LegalCheck returns identity_confidence beside the
    # risk band, which is what makes the finding defensible.
    #
    # Covers Supreme Court, 37 High Courts, District Courts, NCLT, NCLAT.
    CheckDefinition(
        id="court",
        group=CheckGroup.REP,
        name="Litigation exposure",
        endpoint="POST /legal-check → GET /legal-check/{code}/report",
        provider=EC,
        cost_paisa=9900,   # ₹99 PAYG — ₹33 on subscription
        state=ACTIVE,
        note=("Risk band with an identity-confidence score — the only court "
              "check that produces a SCORED result rather than rows for an "
              "analyst. ₹99 a submit; reads afterwards are free, and an "
              "unfinished job resumes on the next run rather than paying "
              "twice.\n\n"
              "Was NOT CONFIGURED until 14 Sep 2026: six submits returned "
              "400 VALIDATION_ERROR with an empty details[]. The cause was "
              "one field — a company subject takes subject.company_name, "
              "not subject.name, which is individual-only. The body now "
              "matches the published schema and carries the CIN and board "
              "as well, because identity_confidence is what decides whether "
              "a match is scored at all."),
        params=(
            _p("subjectName", "Legal name to search", required=True,
               from_vendor="legal_name",
               placeholder="MERIDIAN PACKAGING PRIVATE LIMITED"),
            _p("subjectType", "Subject", type="select",
               options=("company", "individual"), default="company"),
        ),
    ),
    CheckDefinition(
        id="reviews", group=CheckGroup.REP, name="Online reviews",
        endpoint="provider not selected", provider=NONE, state=HOOK,
    ),
    CheckDefinition(
        id="dirlist", group=CheckGroup.REP, name="Business directory presence",
        endpoint="provider not selected", provider=NONE, state=HOOK,
    ),

    # ---- P · Contact person — PERSONAL records · Gridlines -------------
    #
    # These five differ in kind from everything above. Every other check
    # reads a REGISTRY about a company. These take a mobile number and
    # return a NAMED INDIVIDUAL's PAN, date of birth, home address,
    # digital footprint and EPFO employment history — and even a company's
    # own number resolves to whoever holds the SIM.
    #
    # THE `consentRef` FIELD WAS REMOVED FROM ALL FIVE ON 2026-12-02,
    # at the client's instruction, and what it did is worth recording.
    #
    # It was never a Gridlines parameter — no request carried it. It was
    # OUR audit field: an analyst typed a reference to the signed
    # consent, and the runner wrote it to the audit log beside the call.
    # Left blank, the runner logged "run with NO consent reference" and
    # named who proceeded anyway.
    #
    # Removing the input does NOT remove the logging. `_person_consent`
    # is unchanged and still records the attestation — it now simply
    # never receives one, so every person check from here on is logged
    # as run without a cited consent. The gap is recorded rather than
    # the consent, which is the honest result of taking the field away.
    #
    # If this needs reversing, the parameter is one `_p(...)` line per
    # check and `_person_consent` already reads `consentRef`.
    #
    # None of them feeds a SCAN parameter. No parameter among the eighteen
    # means "the contact person's home address", and mapping one would be
    # a versioned scoring migration, not a catalog edit.
    CheckDefinition(
        id="prefill", group=CheckGroup.PERSON,
        name="Contact person — identity",
        endpoint="POST /profile-api/mobile/prefill",
        provider=GL,
        # ₹5 a call, every Gridlines endpoint, charged ONCE PER PERSON.
        #
        # These four carried no `cost_paisa` at all, so they defaulted to
        # zero — which made `guard_paid()` inert over them and had the
        # screen label a real, billable call "free". A spend guard that
        # waves a provider through is not a guard, and a price of zero is
        # a claim about money that was simply untrue.
        #
        # Flat ₹5 is an interim set by the client until the admin screen
        # that owns prices exists. The per-person part is not a detail:
        # one tick against a board of five directors is five calls and
        # ₹25.
        cost_paisa=500,
        note="Name, PAN, date of birth and address behind the contact "
             "number. Personal data about an individual, not a company record.",
        params=(
            _p("mobile", "Contact mobile", required=True,
               from_vendor="contact_mobile", placeholder="9876543210"),
            _p("firstName", "First name", placeholder="narrows the match"),
            _p("lastName", "Last name", placeholder="narrows the match"),
        ),
    ),
    CheckDefinition(
        id="footprint", group=CheckGroup.PERSON,
        name="Contact person — digital footprint",
        endpoint="POST /profile-api/mobile/digital-footprint",
        provider=GL,
        cost_paisa=500,   # ₹5, per person — see `prefill`
        note="Which online services this number and email appear against.",
        params=(
            _p("mobile", "Contact mobile", required=True,
               from_vendor="contact_mobile", placeholder="9876543210"),
            _p("email", "Email", placeholder="optional, narrows the match"),
        ),
    ),
    # REMOVED 7 Nov 2026 — "Contact person — address on record",
    # POST /profile-api/mobile/address-lookup.
    #
    # Gridlines refuses it: `FORBIDDEN_ACCESS: Credential does not have
    # access to this product`, and it fails the same way in the Mobile
    # Intelligence Suite against the same key. The account is not
    # entitled to that product, so this was never a check anybody could
    # run — only one that reported Unavailable on every run forever.
    #
    # Deleted from the CATALOG only. Deliberately still present:
    #   * `GridlinesProvider.address_lookup` — the endpoint, its body
    #     and its headers, verified against the live integration;
    #   * `factsets.person_addresses` and its `backfill_facts` entry —
    #     rows already exist on the server, and they must stay
    #     rebuildable and readable rather than becoming unparseable
    #     history.
    # So if the entitlement is ever bought, this is one CheckDefinition
    # away from working, with nothing to re-derive.
    #
    # The seeder only upserts, so the `check_definitions` row survives
    # and existing `vendor_checks` keep their foreign key.

    CheckDefinition(
        id="epfomember", group=CheckGroup.PERSON,
        name="Contact person — EPFO membership",
        endpoint="POST /epfo-api/fetch-uan",
        provider=GL,
        cost_paisa=500,   # ₹5, per person — see `prefill`
        note="The UAN behind the contact number. The person's own PAN "
             "narrows the match — optional, and NOT the company's.",
        params=(
            _p("mobile", "Contact mobile", required=True,
               from_vendor="contact_mobile", placeholder="9876543210"),
            # NO `from_vendor="pan"`. It used to prefill the VENDOR'S
            # PAN — the company's — into a field that narrows a lookup
            # for a PERSON. Two different entities, and a PAN is the
            # most specific identifier either of them has, so sending
            # the wrong one is not a near-miss: it asks EPFO to match a
            # company's tax number against an individual's membership.
            # Seen live on 7 Nov 2026, KXAPS7720G arriving by itself in
            # a box the analyst had not typed in.
            #
            # If the contact person's own PAN is known it can be typed.
            # Nothing fills it automatically, because nothing on the
            # vendor record holds it.
            _p("pan", "PAN of the person", placeholder="ABCDE1234F"),
        ),
    ),
    CheckDefinition(
        id="emphistory", group=CheckGroup.PERSON,
        name="Contact person — employment history",
        endpoint="POST /epfo-api/employment-history/fetch-by-uan",
        provider=GL,
        cost_paisa=500,   # ₹5, per person — see `prefill`
        note="Employers and dates against a UAN. Give the UAN directly — "
             "this check stands on its own.",
        # NO `requires`. It used to chain off `epfomember`, so the only
        # way to run it was to run that check first and hope it yielded
        # a UAN — which made one endpoint's parse failure take a second,
        # working endpoint down with it. The provider's own API has no
        # such dependency: fetch-by-uan wants a UAN and nothing else.
        params=(
            # REQUIRED. There is no fallback to another check's result
            # any more, so a blank here is a missing input and the run
            # says so plainly rather than calling with nothing.
            _p("uan", "UAN", required=True, placeholder="100123456789"),
        ),
    ),
)

CHECKS_BY_ID: dict[str, CheckDefinition] = {c.id: c for c in CHECKS}

#: One-time unlock prices, in paisa, from the account's own pricing
#: table effective 24 Aug 2026.
#:
#: These were 22_000 and 1_000, and the comment that stood here asserted
#: the evaluation report's ₹330 "is wrong". The report was right. The
#: figures here had been inferred from a SANDBOX usage response, where
#: nothing real is charged — so the estimate shown to an analyst before
#: a run understated a company unlock by ₹110 and a director unlock by
#: 5x. See app/providers/filesure.py for the full price table.
COMPANY_UNLOCK_PAISA = 33_000  # ₹330
DIRECTOR_UNLOCK_PAISA = 5_000  # ₹50


def check(check_id: str) -> CheckDefinition:
    try:
        return CHECKS_BY_ID[check_id]
    except KeyError:
        raise KeyError(f"Unknown check: {check_id!r}") from None


def resolve_dependencies(check_id: str) -> list[str]:
    """``check_id`` plus every prerequisite it needs, transitively.

    Ticking a check auto-enables what it depends on: ``fin`` cannot run
    without ``master``, because it needs the CIN that master resolves.
    """
    out: list[str] = [check_id]
    for req in check(check_id).requires:
        for dep in resolve_dependencies(req):
            if dep not in out:
                out.append(dep)
    return out


def dependents(check_id: str) -> list[str]:
    """Checks that would be orphaned if ``check_id`` were deselected."""
    return [c.id for c in CHECKS if check_id in c.requires]


def expand_selection(selected: list[str]) -> list[str]:
    """A selection with every transitive prerequisite folded in.

    IDS NO LONGER IN THE CATALOG ARE SKIPPED, not raised on. A vendor's
    `selected` array is stored, so it can name a check that has since
    been retired — five eCourts reference checks were removed on
    2026-12-02 and their ids sit in the selections of every vendor run
    before that date. `resolve_dependencies` raises KeyError on an
    unknown id, so without this a historical vendor could not be re-run
    at all: the retired check would take the whole run down with it.
    """
    out: list[str] = []
    for cid in selected:
        if cid not in CHECKS_BY_ID:
            continue
        for dep in resolve_dependencies(cid):
            if dep not in out:
                out.append(dep)
    return out


#: 51 = 44 live + 7 hooks. History, because the count has been misquoted
#: in three project docs: 32 originally; 34 after the FileSure additions
#: (`dresolve`, `frefresh`); 35 when the FinAGG integration replaced the
#: single `gst` hook with two live checks — `gst` (search) and `gstret`
#: (returns metadata), the two facts coming from two endpoints; 47 when
#: the twelve live eCourts checks landed; 52 when the five Gridlines
#: person-level checks landed on 2026-11-06; and 51 on 2026-11-07 when
#: `personaddr` was removed — Gridlines refuses that product for this
#: account, in the Mobile Intelligence Suite as well as here, so it was
#: never a check anybody could run. 47 on 2026-12-02: the five eCourts
#: reference checks were removed — they described the API rather than the
#: vendor and were printing on client dossiers, one of them (`courtdates`)
#: failing every single time because it sent no filter parameter.
assert len(CHECKS) == 47, f"expected 47 checks, got {len(CHECKS)}"
#: 7, down from 8 on 2026-09-14: `court` came back from hook to ACTIVE.
#: It had been demoted on 2026-09-08 when LegalCheck submit rejected every
#: body shape tried — the cause turned out to be a single field, a company
#: subject taking `subject.company_name` where `subject.name` is
#: individual-only.
#:
#: It is the only eCourts check that produces a SCORED result, so this
#: assertion moving is the moment litigation stopped being evidence an
#: analyst reads and started being something the ledger can count. If it
#: goes back to 8, the scored band is gone again and r13 is inert — check
#: why before assuming the number is simply stale.
assert sum(1 for c in CHECKS if not c.is_configured) == 7