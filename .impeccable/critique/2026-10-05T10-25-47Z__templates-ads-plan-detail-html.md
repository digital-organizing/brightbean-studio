---
target: the grid planner we just built
total_score: 20
max_score: 40
na_heuristics: 
p0_count: 0
p1_count: 3
target_identity: "file:/home/sandro/work/do/brightbean-studio/templates/ads/plan_detail.html"
target_fingerprint: "sha256:d11c75d4c598aaa1fed29cca91ce0a0d2530dd74118bf42ac86faa5db852dd19"
target_path: /home/sandro/work/do/brightbean-studio/templates/ads/plan_detail.html
timestamp: 2026-10-05T10-25-47Z
slug: templates-ads-plan-detail-html
---
Method: dual-agent (A: independent design review sub-agent · B: detector and browser evidence sub-agent)

# Critique: the ads planner grid

Evidence: live screenshots of the plan page, plan list and import upload step at 1440, 1024 and 390 px wide, measured DOM widths, the source, and the bundled detector run from the CLI and injected into the three pages. Interactions (paste, drag, delete) were judged from `static/js/ads-plan.js`, not re-exercised. The import preview step and the open settings dialog were not seen by either reviewer.

## Design health score

| # | Heuristic | Score | Key issue |
|---|-----------|-------|-----------|
| 1 | Visibility of system status | 2 | Saves are silent, and while lines load the grid says "No lines yet." |
| 2 | Match system / real world | 3 | Columns and terms are the planner's own, but numbers are en-US (`140,000.00`) for a Swiss agency. |
| 3 | User control and freedom | 1 | No undo, while every edit, paste, range clear and delete is stored at once. |
| 4 | Consistency and standards | 2 | Three date formats on one page; three names for unallocated budget. |
| 5 | Error prevention | 2 | The row Delete sits about 3,100 px right of the line's name; free-text sections create near-duplicate groups. |
| 6 | Recognition rather than recall | 2 | Nothing is frozen in a 3,204 px grid, so past "Creative" a row has no name. |
| 7 | Flexibility and efficiency | 2 | Range copy/paste and drag exist; no add-many, bulk delete, hide/freeze, or shortcut for "Add line". |
| 8 | Aesthetic and minimalist design | 2 | Plan total shown four times; empty grey subtotal bands; rows 67 px tall, about 7 on screen. |
| 9 | Error recovery | 2 | One bottom-right toast, gone in 6 s, far from the cell, latest message only. |
| 10 | Help and documentation | 2 | One five-sentence grey paragraph under the grid carries all the help. |
| **Total** | | **20/40** | **Acceptable (bottom of the band)** |

## Design specificity verdict

**Design review:** half authored. What the page knows is specific to a phased media plan: the column order of the agency's sheets, volume tied to CPM and cost, the chart that spreads cost over a flight and hatches unallocated budget, the import that checks itself against the sheet's own total. How the page is composed is generic: a stack of equal white cards (five tiles, a table, a chart, then the grid). The planner's work object comes last; at 1440x900 the grid's header starts at about y=840, so no plan line is visible on arrival.

**Deterministic scan:** CLI found 4 warnings in `templates/ads/`, none in `plan_detail.html`. Injected into the live pages: 13 on the plan page, 9 on the list, 10 on the import page; most belong to the app shell in `templates/base.html`.

- Real, in the planner: help paragraph under the grid about 213 characters per line (`plan_detail.html:127`); "Phase 1: …" and "–" placeholders at 3.3-3.4:1 (target 4.5:1); "Archived" badge (`plan_list.html`) and overview state badge at 10 px.
- Shell: white on brand orange 2.8:1, 10 px "Connect channels" label, skipped heading from the hidden "Create workspace" modal, clipped root container.
- False positives: tight line-height on single-line KPI numbers; "11 px body text" on the import page (table header and meta line).
- Limit: the detector could not read the Tabulator stylesheet through the `{% static %}` tag, so colour checks on the grid are incomplete.

Both reviews independently found the Phases panel overflowing: 1,181 px inside a 316 px card on a phone, last buttons cut off at 1440.

## Overall impression

The data model is right and the layout fights it. Planned against actual, per line and per phase, is the hardest thing to see: below the fold, 1,500 px to the right, with the line's name scrolled away. Biggest opportunity: make the grid the page, with the name frozen and cost next to actual.

## What's working

- Excel-shaped entry: same column order as the sheets, range selection, clipboard, volume/CPM/cost coupled.
- An honest chart: one axis, hatching for unallocated budget, a dark line for actual, extra phases folded into grey, a note that says what to fix for undated lines.
- A trustworthy import: preview before saving, sum of lines next to the sheet's own total, "Nothing is stored until you import."

## Priority issues

**[P1] No undo on a grid that saves instantly**
- Why: one wrong paste, or Delete on a selected range, overwrites budget figures with no way back. The only guard is a 3-second "Sure?" on two buttons.
- Fix: enable the grid's edit history, wire Ctrl+Z / Ctrl+Y through the save path. Replace "Sure?" with "Line deleted. Undo". After a multi-cell paste or clear, show "Updated 12 cells. Undo".
- Suggested command: /impeccable harden

**[P1] The grid loses the row's identity and sits below the fold**
- Why: comparing planned with actual per line cannot be done without memorising rows. Delete is armed without seeing which line it belongs to.
- Fix: freeze the handle and Name columns. Group columns into Plan / Delivery / Linking with a toggle that collapses Position, Targeting, Format, Creative so Cost sits beside Actual. Move Delete into a row menu next to the name. Make the chart collapsible or put the grid above it.
- Suggested command: /impeccable layout

**[P1] Pasting from Excel does not create lines**
- Why: a paste only fills lines that already exist; the rest is dropped without a message. Building a plan by paste means clicking "Add line" once per row first.
- Fix: on paste, create the missing lines in the anchor row's phase and report "Pasted 20 lines (17 new)". Open the Name cell for editing after "Add line".
- Suggested command: /impeccable harden

**[P2] The Phases panel is detached from its lines and clipped**
- Why: phase budget, planned and "Add line" live in a table about 500 px above the lines they govern, while the grid's phase heading shows only dates and a count. At 1440 the last buttons are cut off; at 1024 everything from Budget onward is behind an unsignalled scroll.
- Fix: move name, dates, budget, planned, remaining and "Add line" into the grid's phase heading and drop the separate table, or shrink it to a compact summary. At minimum fix the overflow and put the actions in a menu.
- Suggested command: /impeccable distill

**[P2] Silent saves, wrong locale, drifting words**
- Why: money a client will see must be unambiguous, and without a save state the planner cannot trust the tool.
- Fix: one formatter in Swiss style (`140'000.00`, `11.08.2025`) in the grid, the panels and the Django templates. One term per concept ("Not yet planned" / "Not allocated" / "not yet allocated"; "Cost" / "Budget" / "Planned"). Rename "Spent" to "% spent". Add "Saving… / All changes saved / Not saved" next to "Add line".
- Suggested command: /impeccable clarify

## Persona red flags

**Alex (power user):** typing on a selected cell does not start editing; it takes a double-click. A new line does not open for editing. No Ctrl+Z, multi-row delete, fill-down, sort, filter or column hide. "Duplicate plan" is buried in the settings dialog.

**Sam (keyboard and screen reader):** the Phases panel rebuilds after every save, so tabbing from a phase's start date to its end date loses focus. Reordering is drag-only. "Delete" then "Sure?" is a 3-second timed action that is never announced. Over-budget is red and bold only. The chart is a canvas with one label and no data alternative. The grid's Delete is 38x18 px.

**Riley (stress tester):** "Zielgruppen-Kampagne" and "Zielgruppen Kampagne" are two separate sections in the imported plan. The grid claims "No lines yet" while loading. A second error toast overwrites the first. On the import preview, sheets marked "Differs from the sheet" are still ticked by default.

## Minor observations

- Phase and Section columns repeat the group headings on every row, about 2,700 px from the name.
- Number column headers render in the monospace face while text headers do not.
- Cell text is the grid library's default grey, not the app's text colour.
- The grid footer total and the last group's subtotal stack as two grey bands.
- On the plan list, "Import an Excel plan" is a text link under an always-open seven-field form.
- Summary tile values wrap at 1024 and on a phone.
- Unconfirmed: in the headless browser the plan page loaded already scrolled past its title, apparently because the grid takes focus.

## Questions to consider

- If the planner came for planned against actual, why is that the hardest thing on the page to see?
- Does the Phases panel need to exist, or is it the grid's phase heading drawn a second time as an admin table?
- What does the first screen do that the Excel file cannot?
