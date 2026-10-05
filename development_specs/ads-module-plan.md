# Ads module: implementation plan

Date: 2026-10-05
Status: Meta connection, read-only sync, overview page and planner grid built (section 9)
Follows: `ads-module-investigation.md`

## 1. Decisions

Answers to the open questions in section 7 of the investigation, confirmed on
2026-10-05.

- **Plan line:** one line is what the agency's spreadsheet plans call a line: a
  publisher, a targeting, a format, a flight and a cost. On Meta that is usually
  a campaign and sometimes an ad set, so a line can be linked to either. The
  publisher is free text, because plans include publishers the studio will never
  reach through an API (display networks booked directly).
- **Phases:** a plan is divided into phases ("Phase 2: Persuasion"), which the
  agency plans, budgets and reports by. A phase is its own record with dates and
  an order. Within a phase, lines can sit under a section heading.
- **Creatives** are a text column on the line for now; in phase 4 they become
  children of a line, each with its own review status.
- **Push scope, for now:** the tool creates campaign, ad set and ad from an
  approved row, always paused. Detailed targeting is finished in the native ad
  manager.
- **Push scope, later:** build the campaign completely in the studio, with no
  step left for the native ad manager. The planner must not block this: a row
  stores its platform settings (objective, audience, placements, bid, schedule)
  as structured data per platform from the start, even while the form only
  exposes a few of them, so adding fields later is not a data migration from
  free text.
- **Clients:** review, comment and approve through the client portal. They do not
  edit the grid.
- **TikTok comments and WhatsApp:** out of scope for this plan.

## 2. Changes from the investigation

- **Order is Meta, then Google, then TikTok.** Meta and Google access is being set
  up now, and Google reporting does not depend on the row-shape problem.
- **No ads entries in `PlatformCredential.Platform`.** That enum feeds the connect
  page, the sidebar, the composer and onboarding (`PlatformVisibility.visible_choices`),
  so an ads entry would appear as a connectable social account. Meta ads reuse the
  `facebook` app credentials. Google Ads reuses the Google OAuth client and adds a
  developer token in env.
- **Ads get their own connection model.** Organic Meta accounts store Page tokens,
  which cannot call the Marketing API. `AdConnection` holds a user or system-user
  token carrying `ads_read` and `ads_management`. It is organization-scoped, and
  each `AdAccount` it reaches is assigned to a workspace.
- **Grid library is Tabulator.** The app has no JS build step and a CSP limited to
  self-hosted scripts and jsdelivr. Tabulator is one MIT-licensed file that can be
  vendored into `static/js/vendor`. Handsontable's licence is non-commercial.

## 3. Phases

| # | Deliverable | Main pieces |
|---|---|---|
| 1 | Skeleton behind `ADS_ENABLED` | `apps/ads`, URL include, sidebar entry, permission keys `view_ads`, `manage_ad_plans`, `approve_ads`, `push_ads` |
| 2 | Connect ad accounts, read-only sync | `AdConnection`, `AdAccount`; `providers/ads/` clients on httpx; recurring tasks pulling campaigns and daily spend into `SpendSnapshot` |
| 3 | Planner grid | `AdPlan`, `AdPlanRow`, `AdCreative`; JSON endpoints; Tabulator page; planned versus actual per row and per plan |
| 4 | Creative review | `AdReviewAction`, `AdComment` modelled on `apps/approvals`; internal and external visibility; portal queue for ads; notifications |
| 5 | Push to Meta | Worker creates paused campaign, ad set and ad for approved rows and writes platform IDs back; `AdPushLog`; budget cap per workspace; dry-run mode |
| 6 | API and MCP | `apps/api/routers/ads.py` for plans, rows and spend; matching MCP tools |
| 6b | Platform options in the grid (Meta first) | Sync saved and custom audiences per assigned ad account; an "Audience" pick on the line beside the free targeting text; Position and KPI as picks from Meta's fixed lists; see section 10 |
| 7 | Full campaign building in the studio | Audience, placement and bidding editors per platform; targeting search against the platform; validation before push |
| 8 | Google push and TikTok | Separate row types for Search and Performance Max; TikTok client once Marketing API access is approved |

Phase 2 comes before the planner because it exercises platform access, gives
reporting immediately, and cannot spend money.

## 4. Upstream files touched

Everything else is new files.

- `config/settings/base.py`, `config/urls.py`, `.env.example`: app, flag, env vars, URL include.
- `templates/base.html`: sidebar entry.
- `apps/members/models.py`: the new permission keys. API keys draw from the same
  list (`apps/api_keys`), so the keys cannot live in `apps/ads`.
- `apps/client_portal`: an ads queue next to the post queue.
- `apps/api/api.py`, `apps/mcp/handlers.py`: router and tool registration.

## 5. Meta Marketing API

Checked against Meta's developer docs on 2026-10-05.

### Version

- Marketing API is at **v25.0** (released 2026-02-18). Graph API is at v26.0.
- The organic providers already call `graph.facebook.com/v25.0`, so ads and organic
  share one version. Marketing API versions retire faster than Graph versions;
  v25.0 has no expiry date published yet.

### Permissions and access tier

- `ads_read` for reporting, `ads_management` for creating and changing ads.
  `business_management` is already requested by `FacebookProvider`.
- The access tier was renamed on 2026-05-04: "Standard" is now **Limited access**,
  "Advanced" is now **Full access**. The rate-limit docs still call the lower tier
  "development".
- Limited access is granted when the Marketing API is added to the app. It is
  enough to manage our own ad accounts. Managing other businesses' ads needs
  Full access through App Review.
- Full access also requires 500 Marketing API calls in the last 15 days with an
  error rate under 15%. Phase 2 sync traffic will produce those calls.
- Checked on 2026-10-05 with a personal user token: insights reads succeed on
  client-owned ad accounts under Limited access (Meta reports the tier as
  `development_access`). Whether writes to client-owned accounts also work on
  this tier is not tested.

### Rate limits

Per ad account, per hour:

| | Limited access | Full access |
|---|---|---|
| Ads management | 300 + 40 × active ads | 100,000 + 40 × active ads |
| Ads insights | 600 + 400 × active ads | 190,000 + 400 × active ads |

- Usage comes back in `X-Ad-Account-Usage`, `X-Business-Use-Case-Usage` and
  `X-FB-Ads-Insights-Throttle`. The first and last include `ads_api_access_tier`.
- Throttling arrives as Graph error codes 4, 17, 613 and 80000 to 80014, not as
  HTTP 429. The client maps these to `RateLimitError`.
- Under Limited access the sync must stay small: one insights call per account per
  cycle, daily granularity, no per-ad fan-out.

### Tokens

Two ways to get a token; `AdConnection` supports both.

| | System user token | User token (OAuth) |
|---|---|---|
| Who it acts as | A system user in our Business Manager | The person who logged in |
| Expiry | Never, or 60 days if created with `set_token_expires_in_60_days` | About 60 days, then the person logs in again |
| Sees | Ad accounts assigned to the system user | Ad accounts the person can access |
| Requirement | App owned by the same Business Manager | Person has a role on the app while it is unpublished |
| Limit | Limited access allows 1 system user and 1 admin system user | None |

The system user token is the default for agency-owned access: it does not depend
on one employee's login and does not expire. OAuth stays available for clients who
will not share an ad account with our Business Manager.

Calls are signed with `appsecret_proof` (HMAC-SHA256 of the token with the app
secret), so the app can have "Require app secret" turned on.

### Endpoints used in phase 2

- `GET /debug_token`: token type, validity, expiry, scopes.
- `GET /me/adaccounts`: ad accounts the token can reach.
- `GET /act_<id>/campaigns`, `GET /act_<id>/adsets`: structure.
- `GET /act_<id>/insights` with `level`, `time_range`, `time_increment=1`: daily spend.

## 6. Meta credential setup

What has to exist before phase 2 can run against real data.

1. **Meta app.** Reuse the app behind `PLATFORM_FACEBOOK_APP_ID`. It must be owned
   by our Business Manager, or system users cannot use it.
2. **Marketing API.** Add the Marketing API product (use case "Create and manage
   ads") to the app. This grants Limited access to `ads_read` and `ads_management`.
3. **Development ad account.** Create a separate ad account in the Business
   Manager with a low account spending limit. Campaigns created in development
   mode are real and spend real money.
4. **System user.** Business settings → Users → System users → add one. Assign it
   the development ad account with "Manage campaigns", and assign the app.
5. **Token.** Generate a token for the system user on our app with `ads_read`,
   `ads_management` and `business_management`.
6. **Check.** Run:

   ```
   META_ADS_TOKEN=<token> python manage.py diagnose_meta_ads
   ```

   It reports token type, expiry, missing permissions, the ad accounts the token
   reaches, and the access tier Meta reports for each.
7. **Store.** Once the check passes:

   ```
   META_ADS_TOKEN=<token> python manage.py diagnose_meta_ads --save \
       --label "Agency system user" --assign <ad-account-id>=<workspace-uuid>
   ```

   The connection is stored per organization, because one agency token reaches
   many clients' ad accounts. `--assign` maps an ad account to a workspace; only
   assigned accounts will be synced. Running the command without a token
   re-checks the stored connections.

For the OAuth path, added with the connect page in phase 2: if
`PLATFORM_FACEBOOK_CONFIG_ID` is set, Facebook Login for Business takes the
permission list from that configuration, so ads needs its own configuration
(`PLATFORM_FACEBOOK_ADS_CONFIG_ID`) that includes the ads permissions. The ads
callback URL must be added to the app's valid OAuth redirect URIs.

### Limiting what a token can do

A personal user token reaches every ad account that person can access. The
first check returned 30 accounts, most of them live client accounts without a
spending limit, all writable through `ads_management`.

- **Phases 2 to 4 use a read-only token.** Generate it with `ads_read` only. The
  diagnose command accepts it and reports the connection as read-only.
- **Prefer a system user over a personal token.** A system user reaches only the
  ad accounts assigned to it, so the reach is chosen rather than inherited.
- **Only assigned accounts are touched.** Sync and push act on `AdAccount` rows
  with a workspace; the other accounts a token reaches are listed and nothing more.
- **Writes are opt-in per account.** Phase 5 adds a `writes_enabled` flag on
  `AdAccount`, off by default, checked before every create or update call.
  During development it is on for the sandbox account only.

## 7. Google Ads access

From the investigation, not yet checked against current docs.

- Apply for Basic access on the developer token from the manager account. A new
  token only reaches test accounts.
- Add the `adwords` scope to the existing Google OAuth client.
- Create a test manager account so the client can be built before Basic access
  is granted.
- While the consent screen is in Testing, refresh tokens expire after 7 days.

## 8. Still open

- Ask upstream about a generic approval target and outbound webhooks
  (investigation, section 5).
- Whether the Meta comment fetch covers comments on ads and dark posts.

## 9. Built so far

- **Connection:** `AdConnection` (per organization) and `AdAccount` (assigned to a
  workspace), filled by `diagnose_meta_ads --save`. A system user token for the
  development ad account is stored locally.
- **Sync:** `apps/ads/sync.py` mirrors campaigns into `AdCampaign` and daily
  ad set-level delivery into `SpendSnapshot`, for assigned accounts only. The first
  sync reads 90 days; later ones re-read the last 7, because Meta restates recent
  days. It runs hourly as `run_ads_sync_cycle` and on demand with
  `python manage.py sync_ads`.
- **Cost:** two API calls per assigned account per cycle.
- **Verified against real data:** a client account with a year of history synced
  cleanly. Budgets are in hundredths of the currency (a CHF 15,000 lifetime
  budget arrives as 1500000), except for zero-decimal currencies.
- **Overview page:** `/workspace/<id>/ads/`, behind `ADS_ENABLED` and the new
  `view_ads` permission (same roles as `view_analytics`). Shows spend,
  impressions, link clicks, click rate and cost per click for 7, 30, 90 or 365
  days, a daily spend chart, and campaigns with their ad sets.
- **Campaign state is derived, not read.** Meta keeps a campaign `ACTIVE` after
  its ad sets end, so the page shows "delivering" only when there was spend
  today or yesterday, and otherwise ended, paused, scheduled or inactive.
- **Clicks:** both Meta's all-clicks count and link clicks are stored; the page
  reports link clicks.
- **Planner:** `/workspace/<id>/ads/plans/`. A plan has a goal, a budget, a VAT
  rate, phases and lines. The grid's columns follow the agency's spreadsheet
  plans (Name, KPI, Publisher, Position, Targeting, Format, Creative, Start, End,
  Volume, CPM, Cost), so a block of cells copied from one pastes in starting at
  Name. Volume is derived: cost = volume × CPM / 1000.
- **Planned versus actual:** a line with an ad account can be linked to a synced
  campaign or ad set and then shows actual cost, impressions, CPM and link
  clicks, with subtotals per phase and section.
- **Plan variants:** a plan can be duplicated with its phases and lines, which
  is how the spreadsheet's "Update 30k" / "Variante 50k" sheets are covered.
- **Editing rights:** the new `manage_ad_plans` permission (owner, manager,
  editor). Roles with only `view_ads` see plans read-only.
- **Excel import:** `apps/ads/plan_import.py` reads the agency's `.xlsx` plans.
  Columns are found by header text and the structure by shape: a heading
  directly above a table is a section, any other heading a phase. Each sheet
  becomes a plan, since sheets are budget variants. The upload is previewed
  first, with the sum of the lines read next to the sheet's own total; nothing
  is stored until confirmed. Both reference files (9 sheets) import with every
  total matching.
- **Import choices:** a "Sprache" column is appended to the targeting text;
  a unit price that is not a CPM (a "CPC" column) goes to the notes; unlabelled
  remarks beside a table go to the notes; the reporting block beside a plan is
  not imported, because actual delivery comes from the platform.
- **Phase budgets and the spend chart:** a phase can carry a budget. The plan
  page charts average planned spend per day, stacked by phase: a line's cost is
  spread evenly over its flight, a phase's unused budget over the phase's dates
  (hatched), and plan budget beyond all phases over the plan's dates. Actual
  daily spend of linked lines is drawn as a line on the same axis.
- **Plan page layout:** the grid leads, directly under the title and toolbar,
  and is as tall as the window allows. The plan figures, the collapsible spend
  chart and the keyboard notes follow below it. Each phase is edited on its
  own heading inside the grid (name,
  dates, budget, planned, left, delivered, add line), and every phase has a
  heading even without lines. The line's name is pinned while columns scroll.
  Long text stays on one line and ends in an ellipsis when clipped. Line and
  phase actions are in menus next to the name.
- **Sections:** a section's name is edited on its heading. A new name renames
  the section for its lines in that phase; the name of another section of the
  phase merges the two, also when it only differs in spelling ("A-B", "A B").
  Emptying the name removes the section from its lines. A line moved to
  another phase from its menu joins that phase's spelling of its section.
- **Views:** which columns show is a view. Built in: Planning (the spreadsheet
  columns), Reporting (planned cost beside what was delivered), Linking, All
  columns. Any choice of columns can be saved under a name; saved views belong
  to the workspace and are the same on every plan. The view in use is
  remembered per browser.
- **Undo and redo:** cell edits, pastes, cleared ranges, deleted lines,
  deleted phases and section renames and merges can be undone and redone (Ctrl+Z, Ctrl+Y, toolbar buttons, and
  an Undo button on the message after a delete or paste). A paste or a cleared
  range is one step. History is per browser session and holds 50 steps. A step
  that can no longer be replayed (the line was deleted by someone else) is
  dropped with a message and the plan is reloaded.
- **Paste:** a block pasted from a spreadsheet fills the lines from the selected
  cell down and creates the lines it lacks in the same phase and section, all
  or none, up to 300 at once. Cells with line breaks are read correctly.
- **Save and error states:** the toolbar shows Saving, All changes saved or
  Last change not saved. Failures are worded by cause (offline, signed out,
  permission lost, deleted elsewhere) and stay until dismissed. A plan that
  fails to load offers Try again.
- **Formats:** amounts are shown as 140’000.00 and dates as 11.08.2025 on all
  ads pages. Date cells in the grid are typed as text (15.09.2025, 15.9.25,
  15092025, or 15.9. for the line's year); what is not a date keeps the editor
  open instead of being stored. The phase headings and the plan settings still
  use native date inputs, which follow the browser's own locale.
- **Keyboard entry:** as in a spreadsheet. The cells are one Tab stop. Arrows
  move the selected cell, typing or F2 starts an edit. Tab and Shift+Tab
  always move sideways (wrapping to the next line), storing a cell being
  edited. Enter always stores and moves down, Shift+Enter up; Alt+Enter is a
  line break in Targeting and Notes. Escape, then Tab, leaves the cells: Tab
  goes on to the phase and section headings and then past the grid, Shift+Tab
  back to the toolbar. Shift+F10 opens the line's menu; the per-line menu
  buttons are not Tab stops.
- **Typing ahead of the server:** a save's answer is drawn only once the line
  is not being typed in, so tabbing on and typing while earlier cells are
  still being saved loses nothing (checked at 150 and 400 ms latency). A
  volume typed before the line has a CPM is held in the page and sent with
  the CPM. Collapsed phases and sections stay collapsed through undo and
  other reloads, and section subtotals follow edits.
- **Planned cost** is pinned at the right edge of the grid and the totals row
  is labelled. Pasting follows the plan's column order, in which cost comes
  after CPM, wherever the column is drawn.
- **Paste is all or nothing:** one request stores the whole block. A refusal
  names the clipboard row and the column ("Row 3, Cost: Enter an amount.").
- **Phase dates** are saved once typing has paused or the field is left, and a
  refused value is explained at the field.
- **A reload keeps the planner's place:** scroll position, selected cell and
  keyboard focus survive undo, redo, adding a line and phase actions.
- **Planner gaps:** undo does not cover reordering, moving a line by drag,
  adding a phase, or edits to a phase's name, dates and budget; lines can only
  be acted on one at a time (no multi-line delete or move, no fill-down, no
  sort or filter); reordering within a phase is drag-only; two people editing
  the same cell overwrite each other silently; no export back to `.xlsx`.
- **Not built:** connecting and assigning accounts in the UI (still the
  `diagnose_meta_ads` command), the OAuth connect path, the other three
  permission keys, API and MCP access.

## 10. Later: platform options in the grid

Requested on 2026-10-05; not built. The specifics below are from general
knowledge of the platform APIs and are not checked against current docs.

Targeting, and some other columns, are free text today. For lines on a
connected platform they can offer what the platform actually has.

- **Depends on the line's ad account, not on the Publisher text.** The list
  appears once an ad account is chosen, the same dependency "Linked to" has.
- **Meta first.** An ad account's saved audiences and custom audiences
  (including lookalikes) can be read with `ads_read` and synced per assigned
  ad account, like campaigns are now.
- **Google, YouTube, TikTok:** the same idea once those connections exist.
- **Directly booked publishers (Goldbach, Teads):** stay free text; there is
  nothing to read from.
- **Add a pick, keep the text.** Targeting cells describe the audience for the
  client and often carry a language split of the budget ("DE: 70% / FR: 30%"),
  which a saved audience does not express. The audience reference is stored in
  the line's `settings` beside the text, so it needs no migration.
- **Other columns:** Position can be a multi-select of Meta's placements and
  KPI a pick of objective and optimisation goal, both fixed lists that need no
  sync. Format is partly constrained by placement. Creative belongs to the
  media library and the creative review phase, not a dropdown.
- **Payoff:** the picked audience, placements and objective are what the push
  step uses when it creates the ad set, so this is groundwork for phases 5
  and 7.
- **Limits:** only audiences that already exist in the ad account can be
  picked; building a new audience in the studio is phase 7. On client-owned
  accounts the list is whatever the system user may see.
