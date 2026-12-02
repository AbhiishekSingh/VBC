"""Runtime configuration, from the environment.

CREDENTIALS ARE NEVER IN CODE OR IN THE DATABASE. They come from the
environment, and the application refuses to make a paid call without one
rather than failing halfway through a run.

A provider with no key configured is not an error — it is a check that
reports ``not_configured``, exactly like the nine hooks. That distinction
runs through the whole product: something that was not examined must never
look like something that came back clean.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

#: The backend package root — app/config.py -> app -> backend.
#: .env is anchored here rather than to the current working directory,
#: because "env_file='.env'" resolves relative to wherever the process was
#: launched from. Running uvicorn from a different folder would otherwise
#: silently miss the file and fall back to defaults, which looks exactly
#: like a configuration that was never applied.
BACKEND_ROOT = Path(__file__).resolve().parents[1]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="VBC_",
        env_file=(BACKEND_ROOT / ".env", ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- database ------------------------------------------------------
    #: Override with VBC_DATABASE_URL in .env. The default assumes a local
    #: PostgreSQL on the standard port — adjust user, password and host.
    database_url: str = "postgresql+psycopg://postgres@localhost:5432/vbc"

    # --- FileSure ------------------------------------------------------
    #: Header is `x-api-key`. Test keys are fsk_test_…, live keys fsk_live_…
    #: A test key returns SANDBOX_ONLY for real DINs, and unlock responses
    #: come back with sandbox:true and null timestamps — so a green run
    #: against a test key is not evidence the live path works.
    filesure_api_key: str = ""
    filesure_base_url: str = "https://api.filesure.in"
    #: The ₹150 company update is asynchronous — it returns `pending` and the
    #: data is NOT fresh when it does. Polling has to fit inside the same
    #: synchronous request as every other check, and nginx cuts at 120s.
    filesure_update_poll_budget_seconds: float = 45.0
    filesure_update_poll_interval_seconds: float = 3.0
    #: Cooldowns the PROVIDER enforces. Held here so a second call inside the
    #: window can be refused BEFORE it is made: both endpoints bill on
    #: request and serve the cache when they are still cooling down, so
    #: discovering the cooldown from the response means discovering it after
    #: paying. ₹150 and ₹5 respectively.
    filesure_update_cooldown_hours: float = 48.0
    filesure_filings_refresh_cooldown_hours: float = 6.0
    #: Ceiling on director contact lookups when no DIN is given and the whole
    #: board is resolved. Each one needs a ₹50 unlock plus the ₹0.05 read, so
    #: a 25-director board is ₹1,250 from one ticked box — the same trap
    #: `ecourts_max_orders` exists for. (₹50 per DIRECTOR_UNLOCK_PAISA; the
    #: docstring on `director_contact` still says ₹10 and is stale.)
    filesure_max_director_contacts: int = 5
    #: A director on this many boards is the classic mass-director pattern.
    #: Not adverse on its own, so it raises a flag and never a status.
    filesure_directorship_alarm: int = 20

    # --- document store -------------------------------------------------
    #: Where filing and order PDFs are kept. MUST stay outside
    #: `frontend/dist`, which nginx serves directly — documents are reached
    #: through the authenticated API, never by guessing a URL.
    document_root: str = str(BACKEND_ROOT / "storage" / "documents")
    #: Per-file ceiling. A filing PDF is normally well under this; anything
    #: larger is more likely a wrong endpoint than a real document.
    document_max_bytes: int = 25 * 1024 * 1024        # 25 MB
    #: Refuse to write when this little would be left. This box is SHARED —
    #: Frappe, gridlines, diacare, abgip and steelx live on the same volume,
    #: at ~86% used. A missing PDF is a nuisance; a full disk is six other
    #: people's sites going down.
    document_min_free_bytes: int = 5 * 1024 * 1024 * 1024   # 5 GB

    # --- Google Cloud Vision (OCR) -------------------------------------
    #: Reads text off a SCANNED order, for the two orders in three where
    #: eCourts returns `markdown: null` because the order was filed as an
    #: image. A plain API key, restricted to the Vision API in the Google
    #: console — it is sent as a query parameter, so a key with wider scope
    #: is a key in an access log.
    google_vision_api_key: str = ""

    #: How far into one document to read. Google's synchronous endpoint
    #: stops at 5 pages regardless; this exists so the DEFAULT can be lower
    #: than the ceiling. Most orders are 1-3 pages, and the useful part of a
    #: long one is almost always at the front.
    vision_max_pages_per_document: int = 5

    #: OCR every scanned order automatically as it is fetched. Off by
    #: default: it is a real external call that costs real money, and an
    #: audit tool should not start spending because a dependency appeared.
    #: Turn it on deliberately, or run the backfill with `--ocr`.
    vision_ocr_orders: bool = False

    # --- WhoisXML ------------------------------------------------------
    #: One key across all products, but credits are per-product POOLS, not
    #: one balance. The screenshot pool is the tightest at 10.
    whoisxml_api_key: str = ""

    # --- FinAGG GSP (GST) ----------------------------------------------
    #: Header is `x-api-key`, obtained from gsp@finagg.in.
    #:
    #: Only the two Common APIs are used — search and returns metadata.
    #: The Taxpayer APIs and File Download endpoints authenticate AS THE
    #: TAXPAYER via an OTP to their registered mobile, which a vendor being
    #: assessed will not supply. They are not implemented, so no auth token
    #: or app_key encryption setting appears here.
    finagg_api_key: str = ""
    #: Sandbox serves LIVE GSTN data, not a fixture set — verified 2026-09-09
    #: against a real vendor. So the sandbox host is a working default, not a
    #: placeholder, and production access is not a prerequisite for testing.
    finagg_base_url: str = "https://sandbox-gsp.finagg.in/basic/gstn"
    #: Path segments FinAGG's docs leave unspecified. These are the values
    #: FinAGG support supplied on 2026-09-09 in a working curl, confirmed
    #: with a 200. They are NOT the ones the portal implies: `v1` / `v1.2`
    #: returns 500 with an empty `status_cd: "0"` body and no error object,
    #: which reads like a server fault rather than a wrong path.
    finagg_version: str = "fin-v1"
    #: SEARCH ONLY. The two Common APIs are on DIFFERENT GSP versions, which
    #: cost two months to discover: search is `v1.3`, returns is `v1.0`.
    #: Confirmed 2026-11-30 against 200s on both. One setting for both would
    #: be simpler and would break one of them whichever value it held.
    finagg_gsp_version: str = "v1.3"
    #: RETURNS ONLY. FinAGG support pointed at GSTN's own portal page for
    #: "View and Track Returns", which documents `commonapi/v1.0/returns`.
    #: On `v1.3` this endpoint answered every request — including one with
    #: no parameters at all — with HTTP 500 and a bare `{"status_cd": "0"}`
    #: in under a second, never reaching GSTN.
    finagg_returns_gsp_version: str = "v1.0"
    #: Endpoint actions, both CONFIRMED against a 200: search on 2026-09-09,
    #: returns on 2026-11-30. `RETTRACK` was right from the start — what was
    #: wrong was the version above and the missing `type` below, two faults
    #: at once, which is why varying the action alone never helped. Settings
    #: rather than constants so a correction is an .env change, not a deploy.
    finagg_search_action: str = "TP"
    finagg_returns_action: str = "RETTRACK"
    #: GSTN's `type` filter on returns. EMPTY MEANS EVERY RETURN TYPE, and
    #: that is what C2 needs — a vendor's compliance is not one form.
    #:
    #: Do not "fix" this to a value that looks tidier. The parameter must be
    #: PRESENT and empty. `type=ALL` is not a GSTN value and comes back
    #: `RET13510 No Record found`, which is indistinguishable from a vendor
    #: who genuinely filed nothing — a wrong default here would read as an
    #: adverse finding about the wrong party. The real codes are GSTN's
    #: short forms (`R1`, `R3B`, `R4`), note NOT the `GSTR1`/`GSTR3B` spelling
    #: the response itself uses for `rtntype`.
    finagg_returns_type: str = ""
    #: Per-call price in paisa. Zero until FinAGG quotes one: a call priced
    #: at zero is waved through the spend guard, so leaving these at 0 while
    #: the real contract bills would under-report the cost of a run. Set
    #: them the day pricing is agreed.
    finagg_search_paisa: int = 0
    finagg_returns_paisa: int = 0

    # --- eCourtsIndia (litigation) --------------------------------------
    #: Header is `Authorization: Bearer eci_live_…`.
    #:
    #: Only LegalCheck is used. Case Search is not implemented: its
    #: parameter list was truncated in the published documentation, and an
    #: adapter built on a guessed query shape returns 200 with zero results
    #: and reads as "nothing found".
    ecourts_api_key: str = ""
    ecourts_base_url: str = "https://webapi.ecourtsindia.com/api/partner"
    #: LegalCheck is a queued job — the provider's own example takes ~68s.
    #: VBC runs checks synchronously and nginx cuts at 120s, so the poll
    #: budget must leave room for the other checks in the same request.
    ecourts_poll_budget_seconds: float = 75.0
    ecourts_poll_interval_seconds: float = 3.0
    #: Match-confidence floor passed to the report. Recorded with the
    #: finding, because a score computed against one floor is not
    #: comparable to one computed against another.
    ecourts_min_score: int = 40
    # --- eCourts prices, in paisa -------------------------------------
    #
    # These were ALL 0 until 14 Sep 2026, and zero is not a neutral
    # placeholder: `guard_paid()` returns immediately at `paisa <= 0`, so
    # every eCourts call skipped the spend guard entirely and every run
    # reported ₹0.00 for work that billed. The guard was off and the log
    # was wrong, quietly, in the same direction.
    #
    # Two of the three are now known from the provider's own mouth. The
    # third is inferred and marked as such — and `ProviderOutOfCredits`
    # logs the real figure whenever a 402 quotes one, so the guess gets
    # corrected by use rather than by hoping someone remembers.

    #: LegalCheck submit. ₹99 pay-as-you-go per the published pricing;
    #: ₹33 on a subscription. Set to the PAYG figure deliberately — an
    #: account on the cheaper plan over-reports its spend, which is the
    #: harmless direction. Drop to 3300 once a subscription is confirmed.
    ecourts_check_paisa: int = 9_900

    #: Case Search. NOT confirmed. Case detail is ₹1.50 and the docs price
    #: both as "credits per request", so this assumes parity. A wrong-but-
    #: close number keeps the guard armed; 0 disarmed it completely.
    #:
    #: PUBLISHED 12 Nov 2026 and corrected from 150: the docs give ₹0.60
    #: pay-as-you-go, ₹0.20 on a subscription. The provider's own 402
    #: agrees — "Required: ₹0.60, Available: ₹0.50". The old guess was
    #: 2.5x over, which is the safer direction for a guard and the wrong
    #: direction for a quote the analyst reads before pressing Run.
    ecourts_search_paisa: int = 60

    #: Case detail. CONFIRMED 14 Sep 2026 by a 402 from the provider:
    #: "INSUFFICIENT_CREDITS: Required: ₹1.50, Available: ₹1.10".
    ecourts_case_paisa: int = 150

    #: Order fetch — `order-md`, `order-ai` and the plain PDF. Also
    #: unconfirmed, also assumed at parity with case detail. Each order is
    #: a separate billed call, which is what `ecourts_max_orders` caps.
    ecourts_order_paisa: int = 150

    #: Which LegalCheck MODEL to submit against.
    #:
    #: A SETTING SINCE 2026-12-02, and it was overdue. `eCI-1.2` was a
    #: default argument buried in the adapter's method signature, and on
    #: 2 Dec the provider answered every submit with
    #: `400 UNKNOWN_MODEL: The requested model is not supported` — the
    #: name had been renamed, retired, or was never on this account.
    #: Correcting a hardcoded default means a code change, a review and
    #: a deploy for what is one word.
    #:
    #: The valid values come from the provider, free and unauthenticated
    #: by nothing more than the usual bearer token:
    #:
    #:     GET /api/partner/legal-check/models
    #:
    #: Same reasoning as the two FinAGG actions. That endpoint's version
    #: was NOT a setting and the correction took two months.
    ecourts_check_model: str = "eCI-1.2"

    #: Case re-scrape. PUBLISHED at 0.75 credits per CNR, charged on every
    #: request. It read `ecourts_case_paisa` until 13 Nov 2026, so the
    #: guard reserved ₹1.50 for a ₹0.75 call while the catalogue quoted
    #: ₹0.75 — two numbers for one thing, and on a thin balance the larger
    #: one refuses a call the account could afford.
    ecourts_refresh_paisa: int = 75

    #: How a party name is matched. The provider's own default is `all` —
    #: EVERY word must match — which is close to guaranteeing a miss here,
    #: because VBC searches the MCA legal name and courts record what the
    #: clerk typed. "FLAMINGO INFINITE PRIVATE LIMITED" does not match
    #: "FLAMINGO INFINITE PVT LTD" under `all`, and the miss prints as
    #: "no cases found".
    #:
    #: `fuzzy` is therefore the default here and the difference is not
    #: cosmetic: it is whether a litigation check can find litigation.
    #: Narrow it per run when a name is distinctive enough to need no help.
    ecourts_name_match_mode: str = "fuzzy"

    #: Refuse a Case Search filter the capability catalog does not list.
    #: On by default: the published parameter list was truncated, and a
    #: filter the server silently ignores produces a WIDER result set than
    #: intended, or an empty one — neither is visible in the response.
    ecourts_strict_search: bool = True
    #: Ceiling on order documents fetched per case. Each one is a paid call
    #: and a case can carry dozens, so an uncapped fetch turns one ticked
    #: box into an unbounded bill.
    ecourts_max_orders: int = 3

    # --- archive.org ---------------------------------------------------
    #: No key, no account. Free.
    archive_base_url: str = "https://archive.org"
    wayback_base_url: str = "https://web.archive.org"

    # --- HTTP behaviour ------------------------------------------------
    http_timeout_seconds: float = 30.0

    #: A LONGER CEILING FOR THE CALLS THAT ARE DOCUMENTED AS SLOW.
    #:
    #: eCourts publishes the figures: `order-ai` takes 10–60 seconds and
    #: `order-md` up to 300, because both render a document before they
    #: answer. Thirty seconds is right for an ordinary lookup and wrong
    #: for those two — and wrong in the worst direction, because the
    #: charge lands when the provider accepts the request, not when we
    #: finish reading the reply. Giving up at thirty seconds spends the
    #: money, discards the document and records a timeout that reads as
    #: the provider's fault.
    #:
    #: 310 rather than 300: the published figure is how long the work
    #: can take, and a client that expires at exactly the limit turns
    #: the slowest successful call into a failure.
    http_slow_timeout_seconds: float = 310.0
    http_max_retries: int = 3
    http_backoff_base_seconds: float = 0.5

    # --- spend guards --------------------------------------------------
    #: Refuse to start a run whose estimated FileSure spend exceeds this.
    #: A company unlock is 33000 paisa (₹330), so the default allows one
    #: unlock plus a normal set of ₹5 reads and nothing wilder.
    #:
    #: These two defaults were 30000 and 25000, sized against a company
    #: unlock believed to cost ₹220. The real price is ₹330. Left as they
    #: were, every unlock would now be refused — and worse, the cap was
    #: being compared against the wrong constant, so it waved the ₹330
    #: charge through while appearing to guard against it.
    max_run_spend_paisa: int = 50_000
    #: Hard stop. Never trigger a company unlock automatically above this.
    #: Deliberately just above the ₹330 real price: a price RISE should
    #: stop a run and require a human to raise this, not be paid silently.
    company_unlock_paisa_cap: int = 35_000
    #: Set true to permit real paid calls. Left false, paid endpoints are
    #: refused — so a misconfigured staging box cannot spend real money.
    allow_paid_calls: bool = False

    # --- Gridlines (person-level checks on the vendor's own number) -----
    #
    # Header auth, two headers, both required:
    #     X-API-Key: <key>
    #     X-Auth-Type: API-Key
    #
    #: Separate key from the Mobile Intelligence Suite's, so VBC's spend is
    #: attributable. Without it the five Gridlines checks report
    #: not_configured — which is NOT the same as a vendor having no record.
    gridlines_api_key: str = ""
    gridlines_base_url: str = "https://api.gridlines.io"

    #: Per-call price. ALL ZERO UNTIL THE RATE CARD IS KNOWN, and that is a
    #: live hazard, not a placeholder: `guard_paid()` returns immediately at
    #: `paisa <= 0`, so while these stay 0, VBC_ALLOW_PAID_CALLS=false does
    #: NOT stop a Gridlines call and every run reports Rs0.00 for it. Same
    #: defect already open on eCourts and FinAGG. Set these the day the
    #: rate card arrives.
    gridlines_prefill_paisa: int = 0
    gridlines_footprint_paisa: int = 0
    gridlines_address_paisa: int = 0
    gridlines_epfo_member_paisa: int = 0
    gridlines_employment_paisa: int = 0

    #: Soft consent gate. True means the analyst is WARNED and may proceed;
    #: proceeding records who attested, and that attestation is what the
    #: `consent` value on the wire is drawn from. Set false to make it a
    #: hard gate — the check then refuses without an attestation.
    gridlines_consent_soft_gate: bool = True

    # --- prepaid balance watch ------------------------------------------
    #
    # Checked nightly against FileSure's FREE /v1/account/usage endpoint,
    # so the platform finds an empty wallet before an analyst does.
    #
    #: Below this, FileSure is marked unavailable for everybody. ₹5 is the
    #: price of the ordinary reads — master, resolve, filings, director
    #: profile — so under it almost nothing can run, and a part-finished
    #: run is worse than one that never started: half a vendor file looks
    #: like a complete one unless somebody reads every status.
    filesure_balance_floor_paisa: int = 500
    #: Below this the nightly job writes a warning to the audit log and
    #: changes nothing else. ₹500 is about two unlocks plus a day of reads
    #: — enough warning to pay an invoice during working hours instead of
    #: at the moment a client is waiting.
    filesure_balance_low_paisa: int = 50_000

    # --- app -----------------------------------------------------------
    cors_origins: str = "http://localhost:5173"

    # --- auth ----------------------------------------------------------
    #: Send the session cookie only over HTTPS. MUST be true in production.
    #: Left false so local http://localhost development works; a deployment
    #: that forgets to flip it transmits session tokens in the clear.
    cookie_secure: bool = False

    @property
    def filesure_configured(self) -> bool:
        return bool(self.filesure_api_key)

    @property
    def whoisxml_configured(self) -> bool:
        return bool(self.whoisxml_api_key)

    @property
    def vision_configured(self) -> bool:
        return bool(self.google_vision_api_key)

    @property
    def ecourts_configured(self) -> bool:
        return bool(self.ecourts_api_key)

    @property
    def gridlines_configured(self) -> bool:
        return bool(self.gridlines_api_key)

    @property
    def finagg_configured(self) -> bool:
        return bool(self.finagg_api_key)

    @property
    def finagg_is_sandbox(self) -> bool:
        """A green sandbox run is not evidence the live path works."""
        return "sandbox" in self.finagg_base_url.lower()

    @property
    def filesure_is_sandbox(self) -> bool:
        return self.filesure_api_key.startswith("fsk_test_")

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()