---
target: the ads planner plan page
total_score: 26
max_score: 40
na_heuristics: 
p0_count: 0
p1_count: 3
target_identity: "file:/home/sandro/work/do/brightbean-studio/templates/ads/plan_detail.html"
target_fingerprint: "sha256:da60c2af5e3f3b9a1c9991ad905a70facd4b4e5f67e4ca4c53b622a743af03a0"
target_path: /home/sandro/work/do/brightbean-studio/templates/ads/plan_detail.html
timestamp: 2026-10-05T11-54-45Z
slug: templates-ads-plan-detail-html
---
Method: dual-agent (A: hands-on design review sub-agent · B: detector and browser evidence sub-agent, run after A finished)

# Critique: the ads planner, second run

Evidence: design reviewer used a disposable copy of the plan in headless Chromium at 1440x900 (editing, pasting, deleting, undo, keyboard-only) and looked at 1024 and 390. Detector ran from the CLI and injected into the plan, list and import pages, plus measurements at three widths. Not exercised: drag reordering, import preview, saving views, read-only role.

## Design health score

| # | Heuristic | Score | Was | Key issue |
|---|-----------|-------|-----|-----------|
| 1 | Visibility of system status | 3 | 2 | "Last change not saved" stays red after a refused edit was reverted and nothing is pending. |
| 2 | Match system / real world | 3 | 3 | Phase budget shows as raw `42000` beside `40’000.00`; phase dates use the browser's format. |
| 3 | User control and freedom | 3 | 1 | Undo does not cover "Add phase" or a phase's name, dates and budget. |
| 4 | Consistency and standards | 2 | 2 | Cell selection and dropdowns are the grid library's blue; settings dialog sits top-left. |
| 5 | Error prevention | 2 | 2 | Typing a date into a phase heading erases the stored date. |
| 6 | Recognition rather than recall | 3 | 2 | Cost is off-screen in the default Planning view; totals row has no label. |
| 7 | Flexibility and efficiency | 2 | 2 | No type-to-edit, Tab does not move to the next cell, no multi-line actions. |
| 8 | Aesthetic and minimalist design | 3 | 2 | With the chart open only five lines show at 1440x900. |
| 9 | Error recovery | 3 | 2 | Identical messages stack; "Line 2: Enter an amount." points at nothing findable. |
| 10 | Help and documentation | 2 | 2 | Keyboard behaviour is discoverable only by accident or tooltip. |
| **Total** | | **26/40** | 20 | **Acceptable, upper half** |

## Design specificity verdict

Structure and vocabulary belong to the product (phase headings edited in the grid, Excel column order, VAT in the summary, hatched unallocated budget, Swiss paste formats). Surface and keyboard are still generic: a stock grid with the vendor's blue selection that does not type like the spreadsheet it replaces.

Deterministic scan: CLI clean on the five planner templates (cannot read the grid library's stylesheet). Live injection: 11 / 9 / 10 items, nine per page from the app shell. Real in the planner: `.ap-hint` about 94 characters per line (`plan_detail.html`). Real but app-wide: white on brand orange 2.8:1 on `.btn-brand`. False positives: hatched legend swatch, grid flush in its frame, shell items.

Both reviews found independently: `.ap-ph-value` and `.ap-sec-name` compute to `#666` weight 400 because `.tabulator-row.tabulator-group span{color:#666;margin-left:10px}` in the vendor CSS outranks them. Unresolved: whether the over-budget red (`.ap-ph-value.ap-over`) is also defeated (B infers yes; A reported seeing red).

## Overall impression

From a dashboard with a grid at the bottom to a plan readable by phase. Remaining gap is at the keyboard, plus one data-loss bug on phase dates.

## What's working

- The phase heading is the phase: edited where the lines are, figures recompute in place.
- Undo instead of confirmation, with labelled history; restored lines return to their position.
- Views match jobs; the paste hint hides when columns no longer line up with a spreadsheet block.

## Priority issues

**[P1] Typing a date into a phase heading destroys the date**
- What: `phaseInput` saves on every `change`; a date input fires change per typed segment. Typing an end date sent five PATCHes, raised 2-4 errors, reset the field and left the phase with no end date. Reproduced twice. Mouse picker not tried.
- Fix: save on blur or Enter only, and only when the value differs from the stored one; show the error at the field.
- Suggested command: /impeccable harden

**[P1] The grid cannot be typed in like a spreadsheet**
- What: typing on a selected cell does not start editing, F2 does nothing; Tab commits and closes without opening the next cell (next typed word dropped). Tab into the grid lands on individual cells (~13 stops per line, each tabindex 0) with no visible focus; Enter/arrows then do nothing and Tabulator throws "Cannot read properties of undefined (reading 'clone')" per Tab.
- Fix: grid as one tab stop that selects the first cell on focus; edit on printable key and F2; Tab/Shift+Tab commit and move; orange ring on the active cell.
- Suggested command: /impeccable harden

**[P1] Cost and the totals are out of sight in the default view**
- What: Planning at 1440 ends at Creative; Volume/CPM/Cost need ~900 px of scroll. Totals row is an empty unlabelled grey band. At 1024 only three columns show. Phase figures are the weakest text in the grid (vendor CSS).
- Fix: narrow default widths (Name 300, Targeting 200, Creative 150); pin Cost right or lead Planning with money columns; "Total" in the Name cell of the calc row; override the vendor span rule.
- Suggested command: /impeccable layout

**[P2] Every reload throws the planner's place away**
- What: undo, redo, add line, phase actions and paste-with-new-lines call `loadRows()` -> `setData`. scrollLeft 900 -> 0 after undoing a Cost edit, selection gone, focus to body after menu actions.
- Fix: keep and restore scroll offsets, range and focus around `loadRows`, or update rows in place.
- Suggested command: /impeccable harden

**[P2] A paste with one bad cell reports success and drops good lines**
- What: 3 rows with "abc" as the third row's cost updated row 1, created neither new line, and showed "Pasted 3 lines (2 new)." next to "Line 2: Enter an amount." (Line 2 = clipboard row 3).
- Fix: validate before sending; one message with true counts naming clipboard row and column; all or none, and say which.
- Suggested command: /impeccable harden

## Persona red flags

**Alex:** no type-to-overwrite or Tab-through entry; row menu acts on one line; no multi-line delete/move, duplicate line, fill-down, sort or filter; a phase heading costs 12 tab stops; "Duplicate plan" buried in Plan settings.

**Sam:** cells not editable without a mouse; grid header, scroll area and cells take focus with no indicator; reorder is drag-only, `.ap-handle` unlabelled; `.tabulator-group-toggle` has no role or tabindex; `#ap-menu` has no menu role, arrows do not move in it, `#ap-view` has no aria-expanded; "Add a line to…" labels keep "New phase" after rename. Grey text contrast passes.

**Riley:** phase date typing wipes data; paste misreports partial failure; undo of a Volume edit is labelled "change to Cost"; a 66-character phase name is cut at 360 px without tooltip and wraps the heading.

## Minor observations

- Phase budgets can exceed the plan budget silently; "Unallocated" has two baselines.
- Identical error messages stack; messages cover bottom-right cells.
- `#ap-status` stays failed after a reverted refusal until the next successful write.
- Settings dialog pinned to the top-left corner (computed margin 0).
- "Add phase" appends at the bottom with the name field half under the viewport edge.
- Line date editor clips the year in the 108 px column.
- Back link: SVG chevron on the plan page, "‹" on the import page.
- At 390 a phase heading is ~160 px tall and the grid starts below the first screen.
- List page leads with a seven-field create form.

## Questions to consider

- If the grid cannot be typed into like Excel, why should it look like Excel?
- Is a phase budget a constraint, a target or a note?
- Why is the only trace of budget variants a "Duplicate plan" button inside settings?
