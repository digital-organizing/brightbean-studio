---
target: the ads planner plan page
total_score: 27
max_score: 40
na_heuristics: 
p0_count: 0
p1_count: 4
target_identity: "file:/home/sandro/work/do/brightbean-studio/templates/ads/plan_detail.html"
target_fingerprint: "sha256:15abac0668f07d6c0f3a95a87333c62a67dd2ee039002087e6a7d4ef2c064b9e"
target_path: /home/sandro/work/do/brightbean-studio/templates/ads/plan_detail.html
timestamp: 2026-10-05T12-29-50Z
slug: templates-ads-plan-detail-html
---
Method: dual-agent (A: hands-on design review sub-agent · B: detector, measurements and independent re-tests, run after A finished)

# Critique: the ads planner, third run

Evidence: reviewer A worked on a disposable copy in headless Chromium (spreadsheet-style entry, phase dates and budgets, good and bad pastes, delete and undo, keyboard-only task). Reviewer B ran the detector, measured at 1440/1024/390 and re-tested three of A's findings. Not exercised: drag reordering, import preview, saved views, a real screen reader, a Swiss-locale browser.

## Design health score

| # | Heuristic | Score | Last | Key issue |
|---|-----------|-------|------|-----------|
| 1 | Visibility of system status | 3 | 3 | Collapsing any phase turns every phase's figures into dashes until reload. |
| 2 | Match system / real world | 3 | 3 | Phase budget shows as raw `42000` beside `40’000.00`. |
| 3 | User control and freedom | 3 | 3 | Undo skips "Add phase" and phase name/date/budget edits. |
| 4 | Consistency and standards | 2 | 2 | Tab moves right after an edit but leaves the cells on a selected cell; Enter does not commit in Targeting/Notes. |
| 5 | Error prevention | 2 | 2 | A date typed onto a selected date cell loses its first digit and saves a different valid date. |
| 6 | Recognition rather than recall | 3 | 3 | "Duplicate plan" hidden in Plan settings; keyboard model only in an aria-label. |
| 7 | Flexibility and efficiency | 3 | 2 | No multi-line delete/move, duplicate line, sort or filter. |
| 8 | Aesthetic and minimalist design | 3 | 3 | Chart open: five lines fit at 1440x900, none at 1024x768. |
| 9 | Error recovery | 3 | 3 | Messages sit over the planned cost column; a failed edit discards what was typed. |
| 10 | Help and documentation | 2 | 2 | Hint says only "Double-click a cell to edit"; grid label says "Tab leaves the grid", which is false. |
| **Total** | | **27/40** | 26 | **Acceptable, upper end** |

## Design specificity verdict

Composition and vocabulary are the product's own; visual language is the inherited shell. It promises spreadsheet behaviour and breaks it at Tab-to-skip, typed dates and Enter in Targeting.

Deterministic scan: CLI clean on the five templates (grid stylesheet not readable). Live: 9 / 9 / 10 items, all but two from the app shell. Planner: `.btn-brand` white on orange 2.8:1 (shared style); `plan_import.html` help paragraph ~134 chars per line. Nothing flagged in grid, toolbar, summary or chart.

Both reviewers independently: collapse blanks all `.ap-ph-value` to "–" and they do not return (`figure()` creates "–", `refreshPhaseFigures()` not re-run after Tabulator rebuilds headings); Tab stuck on the first `.ap-rowmenu` "Line actions" button (handler returns early for `.ap-ph, .ap-sec, .ap-rowmenu` before the Tab pass-through); 22 of 52 `.ap-clip` cells overflow with no ellipsis (cells are `display: inline-flex`).

Disagreement resolved by the parent: A typed 15092025 onto a date cell and 05.09 was stored; B typed 09152025 and 15.09 was stored. Both fit the type-to-edit handler swallowing the first digit for `input.type === 'date'` (preventDefault then early return). Counted as confirmed.

## Overall impression

One point up. The last pass fixed its five targets; three of today's top four issues are in the keyboard and phase-heading code written in that pass or the one before. Bulk input and undo are solid; cell-by-cell entry still breaks the promise.

## What's working

- Phase editing where the lines are, with errors at the field.
- Trustworthy bulk input: Swiss formats, all or nothing, names row and column, one undo step.
- Undo as the safety model: labelled history, save status, Undo on the message.

## Priority issues

**[P1] A date typed onto a selected date cell saves the wrong date**
- What: first digit swallowed; on a Swiss-locale browser 15.09.2025 would store 05.09.2025 silently.
- Fix: forward the first key into the date editor, or a text editor in date cells that reads dd.mm.yyyy.
- Suggested command: /impeccable harden

**[P1] Collapsing a phase blanks every phase's figures**
- What: one click on a phase toggle turns Planned/Unallocated into "–" on all phases until reload.
- Fix: fill figures whenever the grid rebuilds a heading; keep them on a collapsed heading.
- Suggested command: /impeccable harden

**[P1] Keyboard trap on the "Line actions" button**
- What: Tab from the toolbar crosses the first phase heading, lands on the first line's menu button and never leaves (47 further presses).
- Fix: take line and heading buttons out of the tab order; open the line menu from the selected cell with a key; do not let the grid consume Tab on those buttons.
- Suggested command: /impeccable harden

**[P1] Tab on a selected cell leaves the cells; Enter does not commit in Targeting and Notes**
- What: a second Tab to skip a cell throws focus to the first phase's name and scrolls to the top; Enter in Targeting/Notes adds a line break.
- Fix: inside the grid Tab/Shift+Tab always move the selection, leave with Escape; Enter commits everywhere, Alt+Enter adds a line break; rewrite hint and aria-label.
- Suggested command: /impeccable harden

**[P2] The grid gets too little of the screen**
- What: grid top at 469/900 (1440) and 629/768 (1024, no line visible); pinned columns take 446 of 664 px at 1024; Planning needs 1950 px in 1080; no ellipsis on clipped text.
- Fix: chart closed by default in Planning, open in Reporting; summary on one line; hint behind a "?"; let Name shrink below ~1200 px; restore ellipsis.
- Suggested command: /impeccable layout

## Persona red flags

**Alex:** Tab-skip ejects to the top; Enter in Targeting does not commit; typed date loses a digit; no multi-line delete/move, duplicate line or find; a phase heading costs 12 Tabs; `CHF 1'500.00` pasted is refused as not an amount.

**Sam:** the trap; collapse arrows mouse-only; reorder drag-only; cell editors unnamed; focus falls to body after delete and undo. Over-budget not colour-only; grey text contrast passes.

**Riley:** an old message's Undo undoes the newest action; a phase's inline error stays after later edits succeed; typing -5 into planned cost stores 5; near-duplicate sections and publishers possible.

## Minor observations

- Phase budget field reads as a label.
- Three figure treatments on one page (sans, mono, raw).
- Pinned "Planned cost" sits outside the "Planned" header group; chooser calls it "Planned › Cost".
- Reporting with no linked lines: five empty grey columns, nothing pointing to Linking.
- Messages stack over the money column.
- Plan settings shows the budget as `140000.00`.
- A new line in a plan with sections lands under "No section".
- List page: seven-field create form outranks the plans.

## Questions to consider

- If phases come first, why is a phase a strip of inputs inside a grid row?
- Does spend per day earn 240 px by default while planning?
- Is this grid Excel or a form?
