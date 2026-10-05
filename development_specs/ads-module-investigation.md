# Investigation: agency toolkit with ads planning on Brightbean Studio

Date: 2026-10-02
Status: investigation, nothing built or run yet

## 1. Goal

A social media toolkit for our agency and our clients that covers:

- organic and paid, across platforms
- ad campaign planning, setup, monitoring and reporting
- an inbox for comments and DMs
- integration with external tools (n8n, webhooks, API)

Required platforms: Meta (Facebook, Instagram; WhatsApp is nice to have), TikTok,
YouTube (at least ads), Google Search and Display ads. Optional: Snapchat and others.

Two clarifications that shaped the outcome:

- **n8n** is mainly for AI on comments and DMs: drafting replies, sorting, filtering.
- **The ads service is the heart of the product**: an Excel-like grid to plan which
  ads run where, budget management, and uploading, approving and commenting on assets.

Open source is acceptable, including publishing our own changes.

## 2. Market findings

No single product, open source or affordable, covers everything. The gap is always
ad campaign *setup* across Meta, TikTok and Google inside the same tool that does
organic and inbox. Products that claim it (Sprinklr, Smartly, Skai, Hootsuite
Enterprise) are enterprise-priced.

| Layer | Open source | Affordable paid |
|---|---|---|
| Organic publishing, API, n8n | Postiz, Mixpost, Brightbean Studio | Metricool, Vista Social, Sendible |
| Inbox: DMs | Chatwoot, Brightbean Studio | Agorapulse, Vista Social, Metricool |
| Inbox: comments | Brightbean Studio (Chatwoot does not do comments) | Agorapulse, Metricool |
| Ads reporting | Ads MCP servers / API wrappers plus a dashboard | Metricool |
| Ads planning and setup | Nothing mature | Nothing cheap |

Prices and feature claims for the paid tools came from third-party 2026 roundups
and were not checked against vendor pages. Closest paid single product: Metricool
Advanced (roughly $67 to $210 per month for 15 to 50 brands), with campaign setup
left in the native ad managers.

Conclusion: the ads planner is the part worth building; the rest should be reused.

## 3. Why Brightbean Studio

- Covers organic publishing, inbox (comments and DMs), approvals, client portal,
  media library, REST API and MCP server in one codebase.
- Django 5, PostgreSQL, HTMX and Alpine, Tailwind 4, Postgres-backed task queue
  (no Redis).
- AGPL-3.0: commercial use is fine; anyone using our modified version over the
  network must be offered its source. Accepted.
- Active: commits daily up to 2026-09-30, about 600 commits, 2.4k stars, 520 forks.
- Risk: effectively one maintainer (Jan Schmitz wrote about 100 of the last 120
  commits). With a fork we inherit maintenance if upstream stops.
- `development_specs/` contains nothing about ads, so an ads module is outside
  the upstream roadmap.

## 4. Code findings

Based on reading models, `providers/base.py` and the API routers. The application
has not been run.

### Reusable as-is

- **Tenancy:** organisation → workspace scoping (`apps/workspaces`, `OrgScopedManager`),
  roles and RBAC (`apps/members`), client portal with magic links (`apps/client_portal`).
- **Assets:** `MediaAsset`, `MediaFolder`, `MediaAssetVersion` in `apps/media_library`
  are org- and workspace-scoped and not tied to posts.
- **Inbox API supports AI drafting.** `apps/api/routers/inbox.py` lets a
  workspace-scoped API key list messages, create a draft reply, edit it, and send it
  as a separate step with its own permission (`reply_from_inbox`). n8n can draft,
  a human sends.
- **Inbox features:** message types comment, mention, DM, review; sentiment;
  assignment; internal notes; saved replies; SLA config.
- **Inbox coverage by provider** (implements `get_messages` and a reply method):
  Facebook, Instagram (both login variants), YouTube, LinkedIn, Mastodon.
- **Secrets:** `EncryptedJSONField` in `apps/common/encryption`.

### Does not carry over

- **Approvals are hard-wired to posts.** `ApprovalAction`, `PostComment` and
  `ApprovalReminder` (`apps/approvals/models.py`) have a required foreign key to
  `composer.Post`, and `apps/approvals/services.py` transitions post states. Ad
  assets need either an upstream refactor to a generic target or parallel models.
  The workspace setting `approval_workflow_mode` can be reused.
- **`SocialProvider` does not fit ads.** It requires `publish_post` and `get_profile`
  and is shaped around organic posting. Ads need a separate base class.
- **Credentials have a fixed platform list.** `PlatformCredential.Platform` and
  `REQUIRED_CREDENTIAL_KEYS` (`apps/credentials/models.py`) are hard-coded. Ads
  platforms mean editing that file plus a migration, or a separate credential table.
- **No TikTok inbox.** `providers/tiktok.py` has publishing and analytics only.
- **No WhatsApp.**
- **No outbound webhooks found.** Webhook code handles inbound platform callbacks.
  n8n has to poll the inbox API until we add an outbound event hook.
- **No ads code of any kind.**

### Not verified

- Whether the Meta comment fetch includes comments on ads and dark posts.
- Whether the client portal and approval UI are good enough for clients in practice.

## 5. Proposed approach

Fork, and keep our changes additive so upstream stays mergeable.

1. **`apps/ads/`**, a self-contained Django app with its own models and migrations:
   ad account, plan, plan row, asset review (actions and threaded comments modelled
   on `apps/approvals`), spend snapshot. References `Workspace` and `MediaAsset` by
   foreign key.
2. **`providers/ads/`** with its own base class (create, update, pause, spend report)
   and one client each for Meta, Google Ads and TikTok.
3. **Sync worker:** pushes approved rows to the platforms, always paused, and writes
   platform IDs back. A separate job pulls daily spend for planned versus actual.
4. **Guardrails:** nothing is pushed without approved status; budget caps per
   workspace; audit log of every push.
5. **Grid UI:** one page with an embedded grid component (AG Grid Community,
   Handsontable or Tabulator) fed by a JSON endpoint. HTMX templates are a poor
   fit for a spreadsheet; everything else follows the existing HTMX style.
6. **API:** new routers under `apps/api/routers/` for plans and spend, so n8n and
   MCP can reach them.
7. **Upstream edits** limited to settings, URL includes, sidebar navigation and the
   credentials enum.

Build order: Meta first, then TikTok, then Google. Google Search (keywords,
responsive ads) and Performance Max do not fit the same row shape as a Meta or
TikTok ad set and will need their own row type.

Ask upstream before starting:

- Would they accept a generic approval target (not only `composer.Post`)?
- Would they accept outbound webhooks for inbox events?

Both would shrink the fork.

## 6. Platform access for development

From general knowledge of platform rules, not checked against current docs.

| Platform | Unpublished app, own accounts | Limits |
|---|---|---|
| Meta (FB, Instagram, Marketing API) | Yes, in Development mode for people with a role on the app | Only assets those people control; lower rate limits; webhooks generally only deliver comments and messages from role holders |
| YouTube / Google OAuth | Yes, consent screen in Testing with test users | Refresh tokens expire after 7 days; API uploads forced private until audit; 10,000 quota units per day |
| Google Ads API | No for real accounts: a new developer token only reaches test accounts | Basic access needed, applied for from a manager account |
| TikTok organic | Yes, sandbox with own accounts | Posts restricted to private until audit |
| TikTok Marketing API | Partly: app approval needed for real advertisers; sandbox ad account available | Sandbox campaigns do not deliver |

Consequences:

- Apply for Google Ads Basic access and TikTok Marketing API access now; they are
  the only two that block work on real data.
- Meta App Review can wait until we connect a client asset nobody on the team has
  a role on.
- Test the inbox with a second account that has a tester role on the Meta app.
- Meta Development mode creates real campaigns that spend real money: use a
  separate ad account with a low spend cap and always create paused.

## 7. Open questions

- What is one plan row: a campaign, an ad set, or a single creative placement?
- How much of campaign setup do we push from the tool: launch from templates, or
  full campaign building?
- Do clients log in and edit the plan, or only review and approve?
- Who covers TikTok comments and WhatsApp: us in the fork, or left out for now?

## 8. Next steps

1. Run the Docker setup and connect one real Facebook and Instagram account.
2. Test inbox, draft replies through the API, approvals and the client portal.
3. Check whether ad comments arrive in the inbox.
4. Open the two upstream issues from section 5.
5. Draft the `apps/ads` data model once the plan row question is answered.
