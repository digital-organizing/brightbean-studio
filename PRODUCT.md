# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Users

The primary users are the campaign and media planners of Digital/Organizing, a
Swiss campaign agency. They plan and run paid and organic campaigns for NGO and
political clients, often around a referendum date, and they work at a desk with
the plan open for long stretches.

Clients are a second audience with a narrower job: they review plans, creatives
and results and approve them. They do not edit plans.

The tool is not being built as a product for other agencies.

## Product Purpose

One place where the agency plans, approves, runs and reports on a client's
campaign across paid and organic.

Success, in the agency's own ranking: approved plans are pushed to Meta, Google
and TikTok and monitored from here, and the native ad managers are rarely
opened. Replacing the Excel media plans and bringing paid and organic together
are steps toward that, not the end state.

## Positioning

A media plan that is also the campaign. The line a planner writes for the client
(publisher, targeting, flight, cost, inside a phase) is the same object that is
approved, pushed to the ad platform and measured against actual spend. Affordable
tools either report on ads or publish organic posts; none plans and sets up
campaigns in the same place.

## Operating Context

- **The media plan** is the central document. Today it is an Excel file per
  campaign: a header (Kunde, Kampagne, Laufzeit, Budget, Ziel), phases such as
  "Phase 1: Teppich legen", section headings within a phase, and lines with Name,
  KPI, Publisher, Position, Targeting, Format, Sujets, Startdatum, Enddatum,
  Volumen, CPM, Kosten, then Total, MwSt and the total including VAT.
- **Phases** are how the agency plans, budgets and reports. They are not a label.
- **Budget variants** are kept as sheets of the same file ("Update 30k",
  "Variante 50k") and decided with the client on specific dates.
- **Line names follow a convention** that encodes publisher, objective, phase,
  audience, format and languages (`fb-ig_awareness-reach_phase1_broad_feedads_dfi`),
  and usually match the campaign name on the ad platform.
- **Publishers** include platforms the tool can reach by API (Meta, Google,
  YouTube, TikTok) and ones it cannot (display networks such as Goldbach and
  Teads, booked directly).
- **Ad accounts** belong to clients or to the agency. The agency reaches them
  through one Meta system user; each client is a workspace.
- **Reporting** compares planned cost with actual cost, impressions, CPM, reach
  and clicks, per line and per phase.
- **Other tools in the workflow:** the native ad managers, and n8n for drafting
  replies to comments and messages.

## Capabilities and Constraints

- **Base:** a fork of BrightBean Studio, an open-source (AGPL-3.0) social media
  tool: Django, HTMX, Alpine, Tailwind, PostgreSQL. It already provides
  workspaces and roles, organic publishing, approvals, a client portal, a media
  library, an inbox, an API and an MCP server. Changes are kept additive so
  upstream stays mergeable.
- **Built in the fork so far:** Meta ad account connection, read-only sync of
  campaigns and daily spend, an ads overview, and the planner (plans, phases,
  lines, Excel import, planned versus actual, spend over time).
- **Planned, not built:** creative review and client approval of plan lines,
  pushing approved lines to Meta as paused campaigns, building campaigns
  completely in the studio, then Google and TikTok. The sequence is in
  `development_specs/ads-module-plan.md`.
- **Money safety is a product constraint:** the tool only touches ad accounts
  assigned to a workspace, creates campaigns paused, and treats writing to an
  ad account as opt-in per account.
- **Language and formats:** the interface is English. Numbers and dates use
  Swiss formats (`140'000.00`, `11.08.2025`). Plan content itself is German and
  stays as the planner wrote it.
- **Currency** is per plan; so far always CHF. Amounts are planned before VAT,
  with the VAT-inclusive total shown.
- **Terminology** follows the media plans: plan, phase, section, line,
  publisher, targeting, flight, volume, CPM, cost.
- **Undecided:** whether the fork keeps the BrightBean Studio name and look or
  is white-labelled for the agency; whether clients ever get more than review
  and approval.

## Brand Commitments

None made binding yet. The interface currently carries upstream's BrightBean
Studio name, logo and orange accent. Upstream ships a white-label style guide
(`development_specs/style-guide-whitelabel.html`); whether to use it is open.

## Evidence on Hand

- Two real media plans with their budget variants, in `reference/` (gitignored
  client documents; not to be committed or quoted outside the team).
- A year of synced Meta campaign and spend data for one client account in the
  local database.
- The investigation and plan: `development_specs/ads-module-investigation.md`,
  `development_specs/ads-module-plan.md`.
- A first design critique of the planner in `.impeccable/critique/`.
- No testimonials, client quotes, benchmarks or pricing exist. Do not invent any.

## Product Principles

1. **The plan is the source of truth.** What the client approved is what runs
   and what is measured. A line should never need retyping in another tool.
2. **Phases first.** Budget, timing and results are read by phase before they
   are read by line.
3. **Nothing spends money by surprise.** Reach is assigned, campaigns start
   paused, and every push is deliberate and traceable.
4. **Meet the planner where the spreadsheet left them.** Same vocabulary, same
   column order, paste and import that work; then offer what a spreadsheet
   cannot, which is the plan next to what actually happened.
5. **Clients see clearly, the agency edits.** Client views are for
   understanding and approving, not for building.
