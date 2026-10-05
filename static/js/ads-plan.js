/* Planning grid for one ad plan (templates/ads/plan_detail.html).
   Every edit is sent to the server on its own; the server's answer is the new
   truth for that line or phase, so fields it fills in (a name from a linked
   campaign, a cost from a volume, actual delivery) appear without a reload. */
(function () {
    'use strict';

    var configEl = document.getElementById('ads-plan-config');
    var gridEl = document.getElementById('ads-plan-grid');
    if (!configEl || !gridEl || typeof Tabulator === 'undefined') return;
    var config = JSON.parse(configEl.textContent);
    var editable = config.canEdit;
    var phases = config.phases;
    var NO_PHASE = '';

    // ------------------------------------------------------------------
    // Helpers
    // ------------------------------------------------------------------

    function csrfToken() {
        var el = document.querySelector('[name=csrfmiddlewaretoken]');
        return el ? el.value : '';
    }

    // ------------------------------------------------------------------
    // Requests. Every failure becomes a sentence the planner can act on:
    // the server's own message when it sent one, otherwise what the status
    // means here. A failed write leaves the page saying "Not saved".
    // ------------------------------------------------------------------

    var STATUS_MESSAGES = {
        0: 'The server could not be reached. Check your connection; this change was not saved.',
        401: 'You are signed out. Reload the page to sign in again; this change was not saved.',
        403: 'You no longer have permission to change this plan. Reload the page to see what you can do.',
        404: 'This no longer exists; someone may have deleted it. The plan has been reloaded.',
        413: 'That is too much at once. Try a smaller part.',
        429: 'Too many changes in a short time. Wait a moment and try again.',
    };

    function ApiError(message, status) {
        this.message = message;
        this.status = status;
    }
    ApiError.prototype = Object.create(Error.prototype);

    var pendingWrites = 0;
    var lastWriteFailed = false;
    var failedTimer = null;
    var statusEl = document.getElementById('ap-status');

    function renderStatus() {
        if (!statusEl || !editable) return;
        var state = pendingWrites ? 'saving' : (lastWriteFailed ? 'failed' : 'saved');
        statusEl.dataset.state = state;
        statusEl.textContent = { saving: 'Saving…', failed: 'Last change not saved', saved: 'All changes saved' }[state];
    }

    function api(method, url, body) {
        var write = method !== 'GET';
        if (write) { pendingWrites += 1; renderStatus(); }
        function done(failed) {
            if (!write) return;
            pendingWrites -= 1;
            lastWriteFailed = failed;
            renderStatus();
            // A refused change is put back, so before long what is on screen is
            // what is stored again and the warning would be untrue.
            clearTimeout(failedTimer);
            if (failed) failedTimer = setTimeout(function () { lastWriteFailed = false; renderStatus(); }, 10000);
        }
        return fetch(url, {
            method: method,
            credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrfToken() },
            body: body === undefined ? undefined : JSON.stringify(body),
        }).then(function (response) {
            var isJson = (response.headers.get('Content-Type') || '').indexOf('application/json') !== -1;
            // A redirect to the login page arrives as a successful HTML answer.
            if (response.redirected || (response.ok && !isJson)) throw new ApiError(STATUS_MESSAGES[401], 401);
            if (!isJson) {
                throw new ApiError(STATUS_MESSAGES[response.status] || 'The server could not do this (error ' + response.status + '). Try again; if it keeps happening, reload the page.', response.status);
            }
            return response.json().then(function (data) {
                if (!response.ok) {
                    var errors = data.errors || {};
                    var text = Object.keys(errors).map(function (k) { return errors[k]; }).join(' ');
                    throw new ApiError(text || STATUS_MESSAGES[response.status] || 'The server could not do this (error ' + response.status + ').', response.status);
                }
                return data;
            });
        }, function () {
            throw new ApiError(STATUS_MESSAGES[0], 0);
        }).then(function (data) { done(false); return data; }, function (error) { done(true); throw error; });
    }

    // Messages stack instead of replacing each other. An error stays until it
    // is dismissed: a refused change must not scroll away unread. A notice
    // with an action (Undo) stays long enough to be used.
    var toastsEl = null;
    function toast(message, options) {
        options = options || {};
        if (!toastsEl) {
            toastsEl = el('div', 'ap-toasts');
            toastsEl.setAttribute('aria-live', 'polite');
            document.body.appendChild(toastsEl);
        }
        var kind = options.kind || 'error';
        // The same message again is the same message: show it once.
        for (var i = 0; i < toastsEl.children.length; i++) {
            var shown = toastsEl.children[i];
            if (shown.dataset.kind === kind && shown.querySelector('.ap-toast-text').textContent === message && !options.action) {
                toastsEl.appendChild(shown);
                return function () { if (shown.parentNode) shown.parentNode.removeChild(shown); };
            }
        }
        var item = el('div', 'ap-toast ' + kind);
        item.dataset.kind = kind;
        item.setAttribute('role', kind === 'error' ? 'alert' : 'status');
        item.appendChild(el('span', 'ap-toast-text', message));
        function close() { if (item.parentNode) item.parentNode.removeChild(item); }
        if (options.action) {
            var act = el('button', 'ap-toast-action', options.action.label);
            act.type = 'button';
            act.addEventListener('click', function () { close(); options.action.run(); });
            item.appendChild(act);
        }
        var dismiss = el('button', 'ap-toast-close');
        dismiss.type = 'button';
        dismiss.setAttribute('aria-label', 'Dismiss');
        dismiss.innerHTML = '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" aria-hidden="true"><path d="m4 4 8 8M12 4l-8 8"/></svg>';
        dismiss.addEventListener('click', close);
        item.appendChild(dismiss);
        toastsEl.appendChild(item);
        while (toastsEl.children.length > 4) toastsEl.removeChild(toastsEl.firstChild);
        if (kind !== 'error') setTimeout(close, options.action ? 12000 : 6000);
        return close;
    }
    function notice(message, action) { return toast(message, { kind: 'notice', action: action }); }

    // After an answer of "gone" or "not allowed", what is on screen is stale.
    function reportFailure(error) {
        toast(error.message);
        if (error.status === 404) loadRows().catch(function () { /* already reported */ });
    }

    function isBlank(value) { return value === null || value === undefined || value === ''; }

    function number(value, digits) {
        if (isBlank(value)) return '';
        // Browsers disagree on the Swiss grouping mark (' or ’); the pages use ’.
        return Number(value).toLocaleString('de-CH', { minimumFractionDigits: digits, maximumFractionDigits: digits }).replace(/['’]/g, '’');
    }
    function money(value) { return number(value, 2); }
    function withCurrency(value) { return isBlank(value) ? '–' : config.currency + ' ' + money(value); }

    function formatDate(value) {
        if (!value) return '';
        var parts = String(value).split('-');
        if (parts.length !== 3) return value;
        var date = new Date(Date.UTC(+parts[0], +parts[1] - 1, +parts[2]));
        return date.toLocaleDateString('de-CH', { day: '2-digit', month: '2-digit', year: 'numeric', timeZone: 'UTC' });
    }

    // What a planner types for a date: 15.09.2025, 15.9.25, 15092025, or just
    // 15.9. for a day in `year`. Returns ISO, '' for nothing, null for no date.
    function parseDate(text, year) {
        text = String(text === null || text === undefined ? '' : text).trim();
        if (!text) return '';
        var d, m, y;
        var iso = /^(\d{4})-(\d{1,2})-(\d{1,2})$/.exec(text);
        var parts = /^(\d{1,2})\s*[.\/\- ]\s*(\d{1,2})(?:\s*[.\/\- ]\s*(\d{2}|\d{4})?)?$/.exec(text);
        var run = /^(\d{2})(\d{2})(\d{2}|\d{4})?$/.exec(text);
        if (iso) { y = +iso[1]; m = +iso[2]; d = +iso[3]; }
        else if (parts || run) {
            var found = parts || run;
            d = +found[1]; m = +found[2];
            y = found[3] ? +found[3] : year;
            if (found[3] && found[3].length === 2) y += 2000;
        } else return null;
        if (!(y >= 1990 && y <= 2100)) return null;
        var date = new Date(Date.UTC(y, m - 1, d));
        // 31.02. rolls over into March: not a date anyone meant.
        if (date.getUTCFullYear() !== y || date.getUTCMonth() !== m - 1 || date.getUTCDate() !== d) return null;
        return y + '-' + (m < 10 ? '0' : '') + m + '-' + (d < 10 ? '0' : '') + d;
    }

    // What makes two section names the same heading: letters and digits,
    // ignoring case ("A-B" and "A B"), as on the server.
    function sectionKey(name) {
        return String(name || '').toLowerCase().replace(/[^\p{L}\p{N}]+/gu, '');
    }

    function escapeHtml(text) {
        var div = document.createElement('div');
        div.textContent = text === null || text === undefined ? '' : String(text);
        return div.innerHTML;
    }

    function el(tag, className, text) {
        var node = document.createElement(tag);
        if (className) node.className = className;
        if (text !== undefined) node.textContent = text;
        return node;
    }

    // One icon vocabulary: 16px, 1.75 stroke, round joins.
    var ICONS = {
        more: '<circle cx="3.5" cy="8" r="1.1" fill="currentColor" stroke="none"/><circle cx="8" cy="8" r="1.1" fill="currentColor" stroke="none"/><circle cx="12.5" cy="8" r="1.1" fill="currentColor" stroke="none"/>',
        plus: '<path d="M8 3.5v9M3.5 8h9"/>',
    };
    function icon(name) {
        var span = el('span', 'ap-icon');
        span.innerHTML = '<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + ICONS[name] + '</svg>';
        return span;
    }

    function phaseById(id) {
        for (var i = 0; i < phases.length; i++) if (phases[i].id === id) return phases[i];
        return null;
    }

    function linkLabel(row) {
        if (!row.link) return '';
        var options = config.linkOptions[row.ad_account] || [];
        for (var i = 0; i < options.length; i++) if (options[i].value === row.link) return options[i].label;
        return row.link;
    }

    function sumCalc(values) {
        var any = false;
        var total = 0;
        values.forEach(function (v) { if (!isBlank(v)) { any = true; total += Number(v); } });
        return any ? total : null;
    }

    function totals(rows) {
        var result = { planned: 0, actual: 0, anyActual: false, lines: rows.length };
        rows.forEach(function (row) {
            result.planned += Number(row.budget || 0);
            if (!isBlank(row.actual)) { result.anyActual = true; result.actual += Number(row.actual); }
        });
        return result;
    }

    // ------------------------------------------------------------------
    // A small menu that opens beside its button. It is a popover, so it is
    // never clipped by the grid's scroll container.
    // ------------------------------------------------------------------

    var menuEl = document.getElementById('ap-menu');

    // Browsers without the popover API get the same element shown and hidden
    // by hand, closed by a click elsewhere or Escape.
    var hasPopover = !!(menuEl && menuEl.showPopover);
    function showLayer(layer) {
        if (hasPopover) { layer.showPopover(); return; }
        layer.removeAttribute('popover');
        layer.hidden = false;
        setTimeout(function () {
            function away(event) {
                if (event.type === 'keydown' ? event.key !== 'Escape' : layer.contains(event.target)) return;
                hideLayer(layer);
                document.removeEventListener('mousedown', away);
                document.removeEventListener('keydown', away);
            }
            document.addEventListener('mousedown', away);
            document.addEventListener('keydown', away);
        }, 0);
    }
    function hideLayer(layer) { if (hasPopover) layer.hidePopover(); else layer.hidden = true; }

    if (menuEl) {
        menuEl.setAttribute('role', 'menu');
        // Up and down move through the items, as in any menu.
        menuEl.addEventListener('keydown', function (event) {
            if (event.key !== 'ArrowDown' && event.key !== 'ArrowUp' && event.key !== 'Home' && event.key !== 'End') return;
            var items = Array.prototype.slice.call(menuEl.querySelectorAll('button:not(:disabled)'));
            if (!items.length) return;
            event.preventDefault();
            var at = items.indexOf(document.activeElement);
            var next = event.key === 'Home' ? 0 : event.key === 'End' ? items.length - 1
                : (at + (event.key === 'ArrowDown' ? 1 : -1) + items.length) % items.length;
            items[next].focus();
        });
        menuEl.addEventListener('toggle', function (event) {
            if (event.newState !== 'closed' || !menuEl.opener) return;
            var opener = menuEl.opener;
            opener.setAttribute('aria-expanded', 'false');
            // A line's menu button is not a place to stay: the keyboard goes
            // back to the cells, unless the planner has gone somewhere else.
            if (!opener.closest('.ap-rowmenu')) return;
            setTimeout(function () {
                var holder = gridEl.querySelector('.tabulator-tableholder');
                var active = document.activeElement;
                if (holder && (active === opener || active === document.body || !active)) holder.focus();
            }, 0);
        });
    }

    function openMenu(anchor, items) {
        if (!menuEl) return;
        menuEl.opener = anchor;
        anchor.setAttribute('aria-haspopup', 'menu');
        anchor.setAttribute('aria-expanded', 'true');
        menuEl.textContent = '';
        items.forEach(function (item) {
            if (item === null) { menuEl.appendChild(el('hr')); return; }
            var button = el('button', item.danger ? 'ap-menu-item danger' : 'ap-menu-item', item.label);
            button.type = 'button';
            button.setAttribute('role', item.checked !== undefined ? 'menuitemradio' : 'menuitem');
            if (item.checked !== undefined) button.setAttribute('aria-checked', item.checked ? 'true' : 'false');
            button.disabled = !!item.disabled;
            button.addEventListener('click', function () {
                hideLayer(menuEl);
                item.run();
                if (document.contains(anchor)) anchor.focus({ preventScroll: true });
            });
            menuEl.appendChild(button);
        });
        showLayer(menuEl);
        var rect = anchor.getBoundingClientRect();
        var width = menuEl.offsetWidth;
        var height = menuEl.offsetHeight;
        var left = Math.min(Math.max(8, rect.left), window.innerWidth - width - 8);
        var below = rect.bottom + 4;
        menuEl.style.left = left + 'px';
        menuEl.style.top = (below + height > window.innerHeight - 8 ? Math.max(8, rect.top - height - 4) : below) + 'px';
        var first = menuEl.querySelector('button:not(:disabled)');
        if (first) first.focus();
    }

    // ------------------------------------------------------------------
    // Columns. The middle follows the agency's spreadsheet plans (Name ... Cost)
    // so a block of cells copied from one pastes straight in starting at "Name".
    // ------------------------------------------------------------------

    function textColumn(title, field, width, extra) {
        return Object.assign({ title: title, field: field, width: width, editor: editable ? 'input' : false }, extra || {});
    }

    // Long text stays on one line in the grid, so rows keep an even height and
    // more lines fit; the whole text shows in the editor and on hover.
    function longTextColumn(title, field, width) {
        return {
            title: title,
            field: field,
            width: width,
            cssClass: 'ap-clip',
            editor: editable ? 'textarea' : false,
            editorParams: { verticalNavigation: 'editor' },
            tooltip: function (event, cell) { return cell.getValue() || ''; },
        };
    }

    function suggestColumn(title, field, values, width) {
        return {
            title: title,
            field: field,
            width: width,
            editor: editable ? 'list' : false,
            editorParams: { values: values, autocomplete: true, freetext: true, listOnEmpty: true, allowEmpty: true },
        };
    }

    // Dates are typed as text, 15.09.2025, the way they are shown. The
    // browser's own date field follows the browser's language (mm/dd/yyyy in
    // an English one) and dropped the first digit typed onto a selected cell.
    var NOT_A_DATE = 'That is not a date. Type it as 15.09.2025.';
    function dateEditor(cell, onRendered, success, cancel) {
        var input = el('input', 'ap-date-edit');
        input.type = 'text';
        input.placeholder = 'dd.mm.yyyy';
        input.autocomplete = 'off';
        input.setAttribute('aria-label', cell.getColumn().getDefinition().title + ' date, as 15.09.2025');
        input.value = formatDate(cell.getValue());
        var row = cell.getRow().getData();
        var phase = phaseById(row.phase) || {};
        // A date typed without a year belongs to the year the line is in.
        var near = cell.getValue() || row.start_date || row.end_date || phase.start_date || phase.end_date;
        var year = near ? +String(near).slice(0, 4) : new Date().getFullYear();
        var done = false;
        var closeNote = null;
        function flag(invalid) {
            if (closeNote) { closeNote(); closeNote = null; }
            if (invalid) { input.setAttribute('aria-invalid', 'true'); closeNote = toast(NOT_A_DATE); }
            else input.removeAttribute('aria-invalid');
        }
        function finish(value) {
            done = true;
            flag(false);
            // Nothing new: leave the cell as it is instead of saving it again.
            if (value === (cell.getValue() || '')) cancel(); else success(value);
        }
        // Asked before the cell is left by Tab or Enter: a mistyped date keeps
        // the editor open, so what was typed can be corrected.
        input.apValid = function () {
            var ok = parseDate(input.value, year) !== null;
            flag(!ok);
            return ok;
        };
        input.addEventListener('input', function () { if (input.hasAttribute('aria-invalid')) flag(false); });
        input.addEventListener('keydown', function (event) {
            if (event.key === 'Enter') {
                if (input.apValid()) finish(parseDate(input.value, year));
            } else if (event.key === 'Escape') {
                done = true;
                flag(false);
                cancel();
            } else if (event.key === 'Home' || event.key === 'End') {
                event.stopPropagation();
            }
        });
        input.addEventListener('blur', function () {
            if (done) return;
            var value = parseDate(input.value, year);
            if (value !== null) { finish(value); return; }
            // Left with the mouse: the cell keeps its date, and says why.
            done = true;
            flag(false);
            cancel();
            toast('“' + input.value.trim() + '” is not a date, so the cell was not changed. Type it as 15.09.2025.');
        });
        onRendered(function () { input.focus({ preventScroll: true }); input.select(); });
        return input;
    }

    function dateColumn(title, field) {
        return {
            title: title,
            field: field,
            width: 118,
            editor: editable ? dateEditor : false,
            formatter: function (cell) { return formatDate(cell.getValue()); },
        };
    }

    function numberColumn(title, field, width, digits, extra) {
        return Object.assign({
            title: title,
            field: field,
            width: width,
            hozAlign: 'right',
            headerHozAlign: 'right',
            cssClass: 'ap-num',
            formatter: function (cell) { return number(cell.getValue(), digits); },
        }, extra || {});
    }

    function plannedColumn(title, field, width, digits, total, help) {
        return numberColumn(title, field, width, digits, {
            headerTooltip: help,
            editor: editable ? 'number' : false,
            editorParams: { min: 0 },
            bottomCalc: total ? sumCalc : undefined,
            bottomCalcFormatter: function (cell) { return number(cell.getValue(), digits); },
        });
    }

    function actualColumn(title, field, width, digits, help) {
        return numberColumn(title, field, width, digits, {
            headerTooltip: help,
            cssClass: 'ap-num ap-readonly',
            bottomCalc: sumCalc,
            bottomCalcFormatter: function (cell) { return number(cell.getValue(), digits); },
        });
    }

    var narrow = gridEl.clientWidth < 640;
    var columns = [];
    if (editable) {
        columns.push({ rowHandle: true, formatter: 'handle', frozen: true, width: 28, minWidth: 28, resizable: false, clipboard: false, cssClass: 'ap-handle' });
        columns.push({
            frozen: true,
            width: 30,
            minWidth: 30,
            resizable: false,
            clipboard: false,
            cssClass: 'ap-rowmenu',
            formatter: function (cell) {
                var button = el('button', 'ap-iconbtn');
                button.type = 'button';
                button.setAttribute('aria-label', 'Line actions');
                // Reached with Shift+F10 from a cell of the line, not with Tab:
                // one stop per line would bury everything after the grid.
                button.tabIndex = -1;
                button.appendChild(icon('more'));
                button.addEventListener('click', function (event) {
                    event.stopPropagation();
                    openRowMenu(cell.getRow());
                });
                return button;
            },
        });
    }
    columns.push(textColumn('Name', 'name', narrow ? 170 : 270, {
        frozen: true,
        cssClass: 'ap-name ap-clip',
        tooltip: function (event, cell) { return cell.getValue() || ''; },
        // Names the totals row, which otherwise is a band of bare numbers.
        bottomCalc: function () { return 'Total'; },
    }));
    columns = columns.concat([
        {
            title: 'Line',
            field: 'group_line',
            columns: [
                suggestColumn('KPI', 'kpi', config.kpis, 84),
                suggestColumn('Publisher', 'publisher', config.publishers, 140),
                textColumn('Position', 'position', 84),
                longTextColumn('Targeting', 'targeting', 170),
                textColumn('Format', 'format', 116),
                textColumn('Creative', 'creative', 128),
            ],
        },
        { title: 'Flight', columns: [dateColumn('Start', 'start_date'), dateColumn('End', 'end_date')] },
        {
            title: 'Planned',
            columns: [
                plannedColumn('Volume', 'volume', 104, 0, true, 'Planned impressions: cost ÷ CPM × 1000. Enter a volume and the cost follows.'),
                plannedColumn('CPM', 'planned_cpm', 72, 2, false, 'Planned price per 1000 impressions.'),
            ],
        },
        {
            title: 'Delivered',
            columns: [
                actualColumn('Cost', 'actual', 110, 2, 'What the platform reports as spent on the linked campaign or ad set.'),
                numberColumn('% of planned', 'spent_share', 104, 0, {
                    headerTooltip: 'Delivered cost as a share of the planned cost.',
                    cssClass: 'ap-num ap-readonly',
                    clipboard: false,
                    formatter: function (cell) {
                        var row = cell.getRow().getData();
                        if (isBlank(row.actual) || !row.budget) return '';
                        var share = Math.round(row.actual / row.budget * 100);
                        return '<span class="' + (share > 100 ? 'ap-over' : '') + '">' + share + '%</span>';
                    },
                }),
                actualColumn('Impressions', 'actual_impressions', 110, 0),
                numberColumn('CPM', 'actual_cpm', 80, 2, {
                    cssClass: 'ap-num ap-readonly',
                    clipboard: false,
                    formatter: function (cell) {
                        var row = cell.getRow().getData();
                        return row.actual_impressions ? number(row.actual / row.actual_impressions * 1000, 2) : '';
                    },
                }),
                actualColumn('Link clicks', 'actual_link_clicks', 100, 0),
            ],
        },
        {
            title: 'Platform',
            columns: [
                {
                    title: 'Ad account',
                    field: 'ad_account',
                    width: 140,
                    editor: editable ? 'list' : false,
                    editorParams: { values: config.accounts, clearable: true },
                    formatter: function (cell) { return escapeHtml(config.accounts[cell.getValue()] || ''); },
                },
                {
                    title: 'Linked to',
                    field: 'link',
                    headerTooltip: 'The campaign or ad set on the platform this line stands for. Delivered figures are read from it.',
                    width: 260,
                    cssClass: 'ap-clip',
                    editor: editable ? 'list' : false,
                    editorParams: {
                        autocomplete: true,
                        clearable: true,
                        listOnEmpty: true,
                        allowEmpty: true,
                        placeholderEmpty: 'Choose an ad account with synced campaigns first',
                        valuesLookup: function (cell) { return config.linkOptions[cell.getRow().getData().ad_account] || []; },
                    },
                    formatter: function (cell) { return escapeHtml(linkLabel(cell.getRow().getData())); },
                },
            ],
        },
        {
            title: 'Organise',
            field: 'group_organise',
            columns: [
                {
                    title: 'Section',
                    field: 'section',
                    width: 150,
                    editor: editable ? 'list' : false,
                    editorParams: {
                        autocomplete: true,
                        freetext: true,
                        listOnEmpty: true,
                        allowEmpty: true,
                        // The sections already in use, each offered once: the line's
                        // own phase first, and two spellings of one name ("A-B",
                        // "A B") count as the same section, as they do on the server.
                        valuesLookup: function (cell) {
                            var phase = cell.getRow().getData().phase || '';
                            var rows = table.getData();
                            var own = rows.filter(function (row) { return (row.phase || '') === phase; });
                            var seen = {};
                            var names = [];
                            own.concat(rows).forEach(function (row) {
                                var key = sectionKey(row.section);
                                if (!key || seen[key]) return;
                                seen[key] = true;
                                names.push(row.section);
                            });
                            return names;
                        },
                    },
                },
                longTextColumn('Notes', 'notes', 220),
            ],
        },
    ]);

    // The planned cost is the figure a plan is read for. It stays in view at
    // the right edge however far the other columns are scrolled.
    columns.push(plannedColumn('Planned cost', 'budget', narrow ? 104 : 118, 2, true, 'Planned cost of the line for its whole flight, before VAT.'));
    columns[columns.length - 1].frozen = !narrow;
    columns[columns.length - 1].cssClass = 'ap-num ap-cost';

    // ------------------------------------------------------------------
    // Phase headings: a phase is edited where its lines are.
    // ------------------------------------------------------------------

    // The grid has its own keyboard handling (Delete clears the selected
    // cells). Keys typed into a heading's inputs must never reach it.
    function shield(node) {
        ['keydown', 'keyup', 'keypress', 'copy', 'cut', 'paste', 'mousedown', 'dblclick'].forEach(function (type) {
            node.addEventListener(type, function (event) { event.stopPropagation(); });
        });
        return node;
    }

    var phaseFigures = {};  // phase id -> { planned, left, actual, lines } text nodes
    var sectionFigures = {};  // phase id + section -> the heading's "3 lines · 30’000.00"

    function field(labelText, input) {
        var label = el('label', 'ap-ph-field');
        label.appendChild(el('span', 'ap-ph-label', labelText));
        label.appendChild(input);
        return label;
    }

    function figure(labelText, key, store) {
        var wrap = el('span', 'ap-ph-figure');
        wrap.appendChild(el('span', 'ap-ph-label', labelText));
        store[key] = el('span', 'ap-ph-value', '–');
        wrap.appendChild(store[key]);
        return wrap;
    }

    function phaseInput(type, value, label, onChange) {
        var input = el('input');
        input.type = type;
        input.value = isBlank(value) ? '' : value;
        input.setAttribute('aria-label', label);
        input.disabled = !editable;
        // A date field reports a change for every part typed (day, month, year),
        // each a "complete" date for a moment. Saving those wiped the stored
        // date, so a date waits until typing has paused or the field is left.
        var timer = null;
        var sent = input.value;
        function commit() {
            clearTimeout(timer);
            if (input.value === sent) return;
            sent = input.value;
            onChange(input.value, function (stored) { sent = isBlank(stored) ? '' : String(stored); });
        }
        if (type === 'date') {
            input.addEventListener('change', function () { clearTimeout(timer); timer = setTimeout(commit, 900); });
            input.addEventListener('keydown', function (event) {
                if (event.key === 'Enter') { commit(); return; }
                // Still typing: wait again. Moving between the day, month and year
                // parts with Tab keeps the field, so a pending save is kept too.
                if (timer) { clearTimeout(timer); timer = setTimeout(commit, 900); }
            });
            input.addEventListener('blur', commit);
        } else {
            input.addEventListener('change', commit);
        }
        return input;
    }

    // What went wrong with a phase's field is said on the phase, next to it.
    function fieldError(input, message) {
        var wrap = input.closest('.ap-ph');
        if (!wrap) return;
        var old = wrap.querySelector('.ap-ph-error');
        if (old) old.parentNode.removeChild(old);
        wrap.querySelectorAll('[aria-invalid]').forEach(function (node) { node.removeAttribute('aria-invalid'); });
        if (!message) return;
        input.setAttribute('aria-invalid', 'true');
        var note = el('span', 'ap-ph-error', message);
        note.setAttribute('role', 'alert');
        wrap.appendChild(note);
    }

    // Exactly as wide as its text, so what follows it fits on one line.
    function fitToText(input, fallback, rulerClass) {
        function fit() {
            var ruler = el('span', rulerClass, input.value || fallback);
            document.body.appendChild(ruler);
            input.style.width = Math.min(Math.max(ruler.offsetWidth + 20, 80), 360) + 'px';
            document.body.removeChild(ruler);
            // A name longer than the field is still readable on hover.
            input.title = input.value;
        }
        fit();
        input.addEventListener('input', fit);
    }

    // The grid builds a heading again whenever it likes (a phase is collapsed
    // or opened, lines are regrouped), and a new heading starts with dashes.
    // Whatever built it, its figures are filled in straight after.
    var figuresTimer = null;
    function scheduleFigures() {
        clearTimeout(figuresTimer);
        figuresTimer = setTimeout(function () { if (loaded) refreshPhaseFigures(); }, 0);
    }

    function phaseHeading(phase, count) {
        var wrap = shield(el('div', 'ap-ph'));
        var store = {};
        scheduleFigures();
        if (!phase) {
            wrap.appendChild(el('span', 'ap-ph-name ap-ph-static', 'No phase'));
            wrap.appendChild(figure('Planned', 'planned', store));
            wrap.appendChild(figure('Delivered', 'actual', store));
            store.lines = el('span', 'ap-ph-count');
            wrap.appendChild(store.lines);
            phaseFigures[NO_PHASE] = store;
            return wrap;
        }

        var name = phaseInput('text', phase.name, 'Phase name', function (v, settle) { sendPhaseChange(phase, { name: v }, name, settle).then(relabel); });
        name.className = 'ap-ph-name';
        name.dataset.phase = phase.id;
        fitToText(name, 'Phase', 'ap-measure');
        wrap.appendChild(name);
        // Buttons named after the phase follow a rename.
        var labelled = [];
        function relabel() { labelled.forEach(function (pair) { pair[0].setAttribute('aria-label', pair[1] + phase.name); }); }

        var start = phaseInput('date', phase.start_date, 'Phase start', function (v, settle) { sendPhaseChange(phase, { start_date: v }, start, settle); });
        var end = phaseInput('date', phase.end_date, 'Phase end', function (v, settle) { sendPhaseChange(phase, { end_date: v }, end, settle); });
        var dates = el('span', 'ap-ph-dates');
        dates.appendChild(start);
        dates.appendChild(document.createTextNode('–'));
        dates.appendChild(end);
        wrap.appendChild(dates);

        var budget = phaseInput('number', phase.budget, 'Phase budget', function (v, settle) { sendPhaseChange(phase, { budget: v }, budget, settle); });
        budget.min = '0';
        budget.step = '0.01';
        budget.placeholder = 'not set';
        budget.className = 'ap-ph-budget';
        wrap.appendChild(field('Budget', budget));

        wrap.appendChild(figure('Planned', 'planned', store));
        wrap.appendChild(figure('Unallocated', 'left', store));
        wrap.appendChild(figure('Delivered', 'actual', store));
        store.lines = el('span', 'ap-ph-count');

        if (editable) {
            var actions = el('span', 'ap-ph-actions');
            var add = el('button', 'ap-btn ap-btn-small');
            add.type = 'button';
            add.appendChild(icon('plus'));
            add.appendChild(document.createTextNode('Line'));
            labelled.push([add, 'Add a line to ']);
            add.addEventListener('click', function () { addRow(phase.id, add); });
            actions.appendChild(add);
            var more = el('button', 'ap-iconbtn');
            more.type = 'button';
            labelled.push([more, 'Phase actions for ']);
            more.appendChild(icon('more'));
            more.addEventListener('click', function () { openMenu(more, phaseMenu(phase)); });
            actions.appendChild(more);
            wrap.appendChild(actions);
        }
        relabel();
        phaseFigures[phase.id] = store;
        return wrap;
    }

    function sectionHeading(value, rows) {
        var wrap = el('div', 'ap-sec');
        var sums = totals(rows);
        if (editable && rows.length) {
            // The name is edited where it stands: a new name renames the
            // section, the name of another section of the phase merges the two.
            shield(wrap);
            var from = value || '';
            var phase = rows[0].phase || '';
            var ids = rows.map(function (row) { return row.id; });
            var name = phaseInput('text', from, 'Section name', function (typed, settle) { renameSection(phase, from, typed, ids, name, settle); });
            name.className = 'ap-sec-name';
            name.placeholder = 'No section';
            name.maxLength = 200;
            name.dataset.phase = phase;
            name.dataset.section = from;
            name.addEventListener('keydown', function (event) {
                // With nothing typed there is no typing to take back: Ctrl+Z
                // and Ctrl+Y are the plan's undo and redo, as on the cells.
                var key = event.key.toLowerCase();
                if ((event.ctrlKey || event.metaKey) && !event.altKey && (key === 'z' || key === 'y') && name.value === from) {
                    event.preventDefault();
                    if (key === 'y' || event.shiftKey) redo(); else undo();
                    return;
                }
                if (event.key !== 'Escape') return;
                name.value = from;
                name.dispatchEvent(new Event('input'));
                name.blur();
            });
            fitToText(name, 'No section', 'ap-measure ap-measure-sec');
            wrap.appendChild(name);
        } else {
            wrap.appendChild(el('span', 'ap-sec-name', value || 'No section'));
        }
        var count = el('span', 'ap-ph-count', rows.length + (rows.length === 1 ? ' line' : ' lines') + ' · ' + money(sums.planned));
        wrap.appendChild(count);
        if (rows.length) sectionFigures[(rows[0].phase || '') + '|' + (value || '')] = count;
        return wrap;
    }

    function groupHeader(value, count, data, group) {
        if (group.getField() === 'section') return sectionHeading(value, data);
        return phaseHeading(phaseById(value), count);
    }

    // The figures are written into headings that already exist, so a save
    // never rebuilds a heading under the planner's cursor.
    function refreshPhaseFigures() {
        var rows = table.getData();
        Object.keys(sectionFigures).forEach(function (key) {
            var own = rows.filter(function (row) { return (row.phase || '') + '|' + (row.section || '') === key; });
            if (own.length) sectionFigures[key].textContent = own.length + (own.length === 1 ? ' line' : ' lines') + ' · ' + money(totals(own).planned);
        });
        Object.keys(phaseFigures).forEach(function (id) {
            var store = phaseFigures[id];
            var phase = phaseById(id);
            var sums = totals(rows.filter(function (row) { return (row.phase || NO_PHASE) === id; }));
            store.planned.textContent = money(sums.planned);
            store.actual.textContent = sums.anyActual ? money(sums.actual) : '–';
            // Shown only once a line of the phase is linked; a row of dashes says nothing.
            store.actual.parentNode.hidden = !sums.anyActual;
            // "Left" needs a budget to be left of.
            if (store.left) store.left.parentNode.hidden = !phase || isBlank(phase.budget);
            store.lines.textContent = sums.lines + (sums.lines === 1 ? ' line' : ' lines');
            if (store.left) {
                var left = phase && !isBlank(phase.budget) ? phase.budget - sums.planned : null;
                store.left.textContent = left === null ? '–' : money(left);
                store.left.classList.toggle('ap-over', left !== null && left < -0.004);
            }
        });
    }

    // Renames a section of one phase. Lines of the same phase whose section is
    // the same name in another spelling come along, so the phase ends up with
    // one heading for it. One step to undo, which gives every line its old
    // section back.
    function sendSections(groups) {
        return groups.reduce(function (chain, group) {
            return chain.then(function () { return api('POST', config.sectionUrl, { rows: group.rows, section: group.section }); });
        }, Promise.resolve());
    }

    function renameSection(phase, from, typed, ids, input, settle) {
        var to = String(typed || '').trim();
        if (to === from) { input.value = from; settle(from); return; }
        var key = sectionKey(to);
        var before = {};  // old section -> its lines
        var merged = false;
        var all = [];
        table.getData().forEach(function (row) {
            var own = ids.indexOf(row.id) !== -1;
            var same = !own && key !== '' && (row.phase || '') === phase && sectionKey(row.section) === key;
            if (same) merged = true;
            if (!own && !(same && row.section !== to)) return;
            var old = row.section || '';
            (before[old] = before[old] || []).push(row.id);
            all.push(row.id);
        });
        var back = Object.keys(before).map(function (old) { return { rows: before[old], section: old }; });
        var forward = [{ rows: all, section: to }];
        var quoted = function (text) { return '“' + (text.length > 34 ? text.slice(0, 33) + '…' : text) + '”'; };
        var label = merged ? 'merge of section ' + (from ? quoted(from) : 'without a name') + ' into ' + quoted(to)
            : !to ? 'removal of section ' + quoted(from)
            : !from ? 'naming of a section ' + quoted(to)
            : 'rename of section ' + quoted(from) + ' to ' + quoted(to);
        sendSections(forward)
            .then(function () {
                record({
                    label: label,
                    undo: function () { return sendSections(back); },
                    redo: function () { return sendSections(forward); },
                });
                return loadRows();
            })
            .then(function () {
                notice(label.charAt(0).toUpperCase() + label.slice(1) + '.', { label: 'Undo', run: undo });
                // The heading was built anew; the keyboard stays on it.
                if (document.activeElement && document.activeElement !== document.body) return;
                var again = Array.prototype.filter.call(gridEl.querySelectorAll('input.ap-sec-name'), function (node) {
                    return node.dataset.phase === phase && node.dataset.section === to;
                })[0];
                if (again) again.focus({ preventScroll: true });
            })
            .catch(function (error) {
                input.value = from;
                input.dispatchEvent(new Event('input'));
                settle(from);
                reportFailure(error);
            });
    }

    function phaseMenu(phase) {
        var index = phases.indexOf(phase);
        return [
            { label: 'Move phase up', disabled: index === 0, run: function () { movePhase(index, -1); } },
            { label: 'Move phase down', disabled: index === phases.length - 1, run: function () { movePhase(index, 1); } },
            null,
            { label: 'Delete phase, keep its lines', danger: true, run: function () { deletePhase(phase); } },
        ];
    }

    // Opened from the line's button or, with Shift+F10, from one of its cells.
    function openRowMenu(row) {
        var button = row.getElement().querySelector('.ap-rowmenu button');
        if (!button) return;
        var selected = activeCell();
        var id = row.getData().id;
        // Not left on the menu's own column, which is not a cell to type in.
        if (!selected || !selected.getField() || selected.getRow().getData().id !== id) selectCell(id, 'name');
        openMenu(button, rowMenu(row));
    }

    function rowMenu(row) {
        var data = row.getData();
        var items = [];
        phases.forEach(function (phase) {
            if (phase.id !== data.phase) {
                items.push({ label: 'Move to ' + phase.name, run: function () { sendRowChange(row, { phase: phase.id }, null, 'move of a line to ' + phase.name).then(loadRows); } });
            }
        });
        if (items.length) items.push(null);
        items.push({
            label: 'Delete line' + (data.name ? ' “' + (data.name.length > 34 ? data.name.slice(0, 33) + '…' : data.name) + '”' : ''),
            danger: true,
            run: function () { deleteRow(row); },
        });
        return items;
    }

    // ------------------------------------------------------------------
    // Table
    // ------------------------------------------------------------------

    // Every phase gets a heading, also one without lines: that is where its
    // first line is added. Lines without a phase only get one when they exist.
    function groupValues(rows) {
        var ids = phases.map(function (phase) { return phase.id; });
        if (rows.some(function (row) { return !row.phase; })) ids.push(NO_PHASE);
        return ids;
    }

    // Sections are optional; only add the second level when the plan uses them.
    function applyGrouping(rows) {
        var usesSections = rows.some(function (row) { return row.section; });
        phaseFigures = {};
        sectionFigures = {};
        table.setGroupValues(usesSections ? [groupValues(rows), false] : [groupValues(rows)]);
        table.setGroupBy(usesSections ? ['phase', 'section'] : ['phase']);
    }

    var table = new Tabulator(gridEl, {
        index: 'id',
        layout: 'fitData',
        // Down to a little above the window's edge, so the plan's figures
        // below the grid show that there is more underneath.
        maxHeight: 'max(280px, calc(100vh - var(--ap-top, 200px) - 88px))',
        rowFormatter: function (row) { singleTabStop(row.getElement()); },
        placeholder: '<span class="ap-placeholder">Loading lines…</span>',
        columnDefaults: { headerSort: false, resizable: 'header' },
        columnHeaderVertAlign: 'bottom',
        columns: columns,
        groupBy: ['phase'],
        groupValues: [groupValues([])],
        groupHeader: groupHeader,
        groupToggleElement: 'arrow',
        columnCalcs: 'table',
        movableRows: editable,
        selectableRange: 1,
        // No cell is selected until the planner picks one: otherwise the grid
        // takes focus on load and scrolls the page to itself.
        selectableRangeInitializeDefault: false,
        selectableRangeAutoFocus: false,
        selectableRangeClearCells: editable,
        editTriggerEvent: 'dblclick',
        clipboard: true,
        clipboardCopyStyled: false,
        clipboardCopyConfig: { rowHeaders: false, columnHeaders: false, columnCalcs: false, rowGroups: false },
        clipboardCopyRowRange: 'range',
        clipboardPasteParser: function (text) { return parseClipboard(text); },
        clipboardPasteAction: function (rows) { return pasteRows(rows); },
    });

    // Headings stick to the left edge; tell them how wide the visible grid is
    // so their content wraps instead of running under the right edge.
    // And how far down the page the grid starts, which sets how tall it may be.
    var gridTop = null;
    function measure() {
        gridEl.style.setProperty('--ap-view', gridEl.clientWidth + 'px');
        var scroller = gridEl.closest('.overflow-y-auto, .overflow-auto') || document.scrollingElement;
        var top = Math.round(gridEl.getBoundingClientRect().top + (scroller ? scroller.scrollTop : 0));
        if (top === gridTop) return;
        gridTop = top;
        gridEl.style.setProperty('--ap-top', top + 'px');
    }
    measure();
    if (window.ResizeObserver) new ResizeObserver(measure).observe(gridEl);

    // The grid focuses its scroll area when a cell is picked. A plain focus()
    // scrolls the page to bring that whole area into view, which moves the
    // cell away from under the pointer between the two clicks of a
    // double-click, so the first attempt to edit after loading did nothing.
    function keepPageStill() {
        var holder = gridEl.querySelector('.tabulator-tableholder');
        if (holder) {
            holder.focus = function () { HTMLElement.prototype.focus.call(holder, { preventScroll: true }); };
        }
    }

    var loaded = false;
    function setPlaceholder(failure) {
        var holder = gridEl.querySelector('.ap-placeholder');
        if (!holder) return;
        holder.textContent = '';
        if (failure) {
            holder.appendChild(document.createTextNode('The plan could not be loaded. ' + failure + ' '));
            var retry = el('button', 'ap-btn', 'Try again');
            retry.type = 'button';
            retry.addEventListener('click', function () { holder.textContent = 'Loading lines…'; start(); });
            holder.appendChild(retry);
            return;
        }
        holder.textContent = phases.length
            ? (editable ? 'No lines yet. Use “Line” on a phase to add the first one.' : 'This plan has no lines yet.')
            : (editable ? 'Use “Add phase” to start. Lines are planned inside phases.' : 'This plan has no phases or lines yet.');
    }

    // What the server last said each line holds. Undo is built from it.
    var known = {};

    // Where the planner is: scroll offsets, the selected cell and whether the
    // grid has the keyboard. A reload puts all three back.
    function place() {
        var holder = gridEl.querySelector('.tabulator-tableholder');
        var range = table.getRanges()[0];
        var cells = range ? range.getStructuredCells() : [];
        var cell = cells.length && cells[0].length ? cells[0][0] : null;
        var closed = {};
        (function walk(groups, path) {
            (groups || []).forEach(function (group) {
                var key = path + '|' + (group.getKey() || '');
                if (!group.isVisible()) closed[key] = true;
                walk(group.getSubGroups(), key);
            });
        })(table.getGroups(), '');
        return {
            closed: closed,
            left: holder ? holder.scrollLeft : 0,
            top: holder ? holder.scrollTop : 0,
            row: cell ? cell.getRow().getData().id : null,
            field: cell ? cell.getField() : null,
            focused: !!holder && (document.activeElement === holder || document.activeElement === document.body),
        };
    }

    function selectCell(rowId, field) {
        var row = rowId && table.getRow(rowId);
        var cell = row && field && row.getCell(field);
        if (!cell) return false;
        var range = table.getRanges()[0];
        if (range) range.setBounds(cell, cell); else table.addRange(cell, cell);
        return true;
    }

    function restorePlace(at) {
        var holder = gridEl.querySelector('.tabulator-tableholder');
        if (!holder) return;
        // What was collapsed stays collapsed.
        (function walk(groups, path) {
            (groups || []).forEach(function (group) {
                var key = path + '|' + (group.getKey() || '');
                walk(group.getSubGroups(), key);
                if (at.closed[key]) group.hide();
            });
        })(table.getGroups(), '');
        holder.scrollLeft = at.left;
        holder.scrollTop = at.top;
        var selected = at.row && selectCell(at.row, at.field);
        // Also when the keyboard was on a heading that the reload built anew.
        if (selected && (at.focused || document.activeElement === document.body)) holder.focus();
    }

    function loadRows() {
        var at = loaded ? place() : null;
        return api('GET', config.rowsUrl).then(function (data) {
            known = {};
            toShow = {};
            heldVolume = {};
            regroupDue = false;
            // Copies: the grid edits the objects it is given in place.
            data.rows.forEach(function (row) { known[row.id] = Object.assign({}, row); });
            applyGrouping(data.rows);
            return table.setData(data.rows);
        }).then(function () {
            loaded = true;
            setPlaceholder();
            refresh();
            if (at) restorePlace(at);
        });
    }

    function refresh() {
        renderSummary();
        refreshPhaseFigures();
        scheduleChart();
    }

    function start() {
        loadRows().catch(function (error) { if (!loaded) setPlaceholder(error.message); else toast(error.message); });
    }

    table.on('tableBuilt', function () {
        keepPageStill();
        setUpKeyboard();
        applyView();
        start();
    });
    table.on('rowDeleted', refresh);

    // Lines in the order they are shown: phase by phase, section by section.
    // For the keyboard, only those the planner can see: not the lines of a
    // collapsed phase or section.
    function displayRows(shownOnly) {
        var out = [];
        function walk(group) {
            if (shownOnly && !group.isVisible()) return;
            var subs = group.getSubGroups();
            if (subs && subs.length) subs.forEach(walk); else out = out.concat(group.getRows());
        }
        var groups = table.getGroups();
        if (groups && groups.length) groups.forEach(walk); else out = table.getRows();
        return out;
    }

    // ------------------------------------------------------------------
    // Undo and redo. Every stored change is remembered as the way back and
    // the way forward again; undoing replays the way back against the server.
    // ------------------------------------------------------------------

    var EDIT_FIELDS = ['phase', 'section', 'name', 'kpi', 'publisher', 'position', 'targeting', 'format', 'creative',
        'start_date', 'end_date', 'planned_cpm', 'budget', 'ad_account', 'link', 'notes'];
    var FIELD_TITLES = {
        phase: 'Phase', section: 'Section', name: 'Name', kpi: 'KPI', publisher: 'Publisher', position: 'Position',
        targeting: 'Targeting', format: 'Format', creative: 'Creative', start_date: 'Start', end_date: 'End',
        planned_cpm: 'CPM', budget: 'Cost', volume: 'Volume', ad_account: 'Ad account', link: 'Linked to', notes: 'Notes',
    };
    var undoStack = [];
    var redoStack = [];
    var undoButton = document.getElementById('ap-undo');
    var redoButton = document.getElementById('ap-redo');
    var historyBusy = false;

    function renderHistory() {
        if (undoButton) { undoButton.disabled = !undoStack.length || historyBusy; undoButton.title = undoStack.length ? 'Undo: ' + undoStack[undoStack.length - 1].label + ' (Ctrl+Z)' : 'Nothing to undo'; }
        if (redoButton) { redoButton.disabled = !redoStack.length || historyBusy; redoButton.title = redoStack.length ? 'Redo: ' + redoStack[redoStack.length - 1].label + ' (Ctrl+Y)' : 'Nothing to redo'; }
    }

    function record(entry) {
        undoStack.push(entry);
        if (undoStack.length > 50) undoStack.shift();
        redoStack = [];
        renderHistory();
    }

    function replay(from, to, direction) {
        if (historyBusy || !from.length) return;
        var entry = from.pop();
        historyBusy = true;
        renderHistory();
        entry[direction]()
            .then(function () { to.push(entry); return loadRows(); })
            .then(function () { notice((direction === 'undo' ? 'Undone: ' : 'Redone: ') + entry.label); })
            .catch(function (error) {
                // The step could not be replayed (the line is gone, or changed by
                // someone else). Show what is true now and drop the step.
                toast('This could not be ' + (direction === 'undo' ? 'undone' : 'redone') + '. ' + error.message);
                return loadRows().catch(function () { /* already reported */ });
            })
            .then(function () { historyBusy = false; renderHistory(); });
    }
    function undo() { replay(undoStack, redoStack, 'undo'); }
    function redo() { replay(redoStack, undoStack, 'redo'); }

    if (undoButton) undoButton.addEventListener('click', undo);
    if (redoButton) redoButton.addEventListener('click', redo);
    document.addEventListener('keydown', function (event) {
        if (!editable || !(event.ctrlKey || event.metaKey) || event.altKey) return;
        var key = event.key.toLowerCase();
        if (key !== 'z' && key !== 'y') return;
        // In a text field the browser's own undo applies to the typing.
        var target = event.target;
        if (target && (target.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(target.tagName))) return;
        if (document.querySelector('dialog[open]')) return;
        event.preventDefault();
        if (key === 'y' || event.shiftKey) redo(); else undo();
    });

    function payload(row) {
        var out = {};
        EDIT_FIELDS.forEach(function (name) { out[name] = isBlank(row[name]) ? '' : row[name]; });
        return out;
    }

    function patchAll(items, side) {
        return items.reduce(function (chain, item) {
            return chain.then(function () { return api('PATCH', config.rowsUrl + item.id + '/', item[side]); });
        }, Promise.resolve());
    }

    // Changes that belong to one action (a paste, a cleared range) are
    // collected for a moment and become one step to undo.
    var batch = null;
    function collect(label) {
        if (!batch) {
            batch = { label: label, changes: [], created: [], timer: null, quiet: false };
        } else if (batch.changes.length + batch.created.length === 0) {
            batch.label = label;
        } else if (label !== batch.label) {
            // Several different edits in one step: let the count describe it.
            batch.label = null;
        }
        clearTimeout(batch.timer);
        batch.timer = setTimeout(commitBatch, 350);
        return batch;
    }

    function commitBatch() {
        var done = batch;
        batch = null;
        if (!done || (!done.changes.length && !done.created.length)) return;
        var cells = done.changes.reduce(function (n, c) { return n + Object.keys(c.after).length; }, 0);
        var lines = {};
        done.changes.forEach(function (c) { lines[c.id] = true; });
        var lineCount = Object.keys(lines).length;
        var label = done.label || ('changes to ' + cells + ' cells in ' + lineCount + (lineCount === 1 ? ' line' : ' lines'));
        var created = done.created;
        record({
            label: label,
            undo: function () {
                return patchAll(done.changes, 'before').then(function () {
                    return created.reduce(function (chain, row) {
                        return chain.then(function () { return api('DELETE', config.rowsUrl + row.id + '/'); });
                    }, Promise.resolve());
                });
            },
            redo: function () {
                return patchAll(done.changes, 'after').then(function () {
                    if (!created.length) return null;
                    return api('POST', config.rowsUrl, { rows: created.map(payload) }).then(function (data) { created = data.rows; });
                });
            },
        });
        // One edited cell needs no announcement; a block of them does.
        if (!done.quiet && (lineCount > 1 || created.length)) {
            notice(label.charAt(0).toUpperCase() + label.slice(1) + '.', { label: 'Undo', run: undo });
        }
    }

    // Edits to the same line are sent one after another: two cells pasted into
    // one line would otherwise race, and the slower answer would overwrite the
    // faster one's result on screen.
    var queues = {};
    var inFlight = {};      // line id -> changes sent and not yet answered
    var toShow = {};        // line id -> the server's latest answer, not yet drawn
    var regroupDue = false;
    var showTimer = null;
    // A volume typed before the line has a CPM. Volume is not stored (cost =
    // volume × CPM ÷ 1000), so it waits here and is sent with the CPM.
    var heldVolume = {};

    // Drawing the server's answer rebuilds the line's cells. A planner who
    // tabs on and types is by then in the next cell of the same line, and a
    // rebuild under the cursor threw the editor and what was typed away. So
    // an answer waits until the line is not being typed in and nothing sent
    // for it is still on its way; regrouping waits until no cell is edited.
    function showAnswers() {
        clearTimeout(showTimer);
        var editing = gridEl.querySelector('.tabulator-cell.tabulator-editing');
        var waiting = false;
        var drawn = false;
        Object.keys(toShow).forEach(function (id) {
            var item = toShow[id];
            if (table.getRow(id) !== item.row) { delete toShow[id]; return; }
            if (inFlight[id] || (editing && item.row.getElement().contains(editing))) { waiting = true; return; }
            delete toShow[id];
            var data = id in heldVolume ? Object.assign({}, item.data, { volume: heldVolume[id] }) : item.data;
            item.row.update(data).catch(function () { /* the line is gone */ });
            item.row.reformat();
            drawn = true;
        });
        if (regroupDue) {
            // A new section moves the line to another group.
            if (editing || waiting) waiting = true;
            else { regroupDue = false; applyGrouping(table.getData()); drawn = true; }
        }
        if (drawn) refresh();
        if (waiting) showTimer = setTimeout(showAnswers, 120);
    }

    function sendRowChange(row, change, onError, label) {
        var id = row.getData().id;
        inFlight[id] = (inFlight[id] || 0) + 1;
        queues[id] = (queues[id] || Promise.resolve()).then(function () {
            return api('PATCH', config.rowsUrl + id + '/', change).then(function (data) {
                inFlight[id] -= 1;
                // Recorded as what actually changed on the server, which can be
                // more than was typed: a volume also sets the cost.
                var before = known[id] || {};
                var was = {};
                var now = {};
                EDIT_FIELDS.forEach(function (name) {
                    var a = isBlank(before[name]) ? '' : before[name];
                    var b = isBlank(data.row[name]) ? '' : data.row[name];
                    if (a !== b) { was[name] = a; now[name] = b; }
                });
                known[id] = Object.assign({}, data.row);
                if (Object.keys(now).length) collect(label).changes.push({ id: id, before: was, after: now });
                toShow[id] = { row: row, data: data.row };
                if ('section' in change) regroupDue = true;
                showAnswers();
            }, function (error) {
                inFlight[id] -= 1;
                if (onError) onError();
                reportFailure(error);
                showAnswers();
            });
        });
        return queues[id];
    }

    table.on('cellEdited', function (cell) {
        var change = {};
        var value = cell.getValue();
        var edited = cell.getField();
        // Delete on a selected figure the platform reports: nothing to store.
        if (NOT_PASTED.indexOf(edited) !== -1) { cell.restoreOldValue(); return; }
        var line = cell.getRow().getData();
        if (edited === 'volume') {
            if (!isBlank(value) && !line.planned_cpm) {
                // Volume comes before CPM in the plan's columns, so it is
                // usually typed first. It is kept and sent with the CPM.
                heldVolume[line.id] = value;
                notice('The volume is kept until this line has a CPM: cost is volume × CPM ÷ 1000.');
                return;
            }
            delete heldVolume[line.id];
        }
        if (edited === 'planned_cpm' && line.id in heldVolume && !isBlank(value)) {
            change.volume = heldVolume[line.id];
            delete heldVolume[line.id];
        }
        change[cell.getField()] = value === undefined ? '' : value;
        // Named after the cell that was typed in, even when the server changes
        // another one with it (a volume also sets the cost).
        sendRowChange(cell.getRow(), change, function () { cell.restoreOldValue(); }, 'change to ' + (FIELD_TITLES[cell.getField()] || 'a cell'));
    });

    // ------------------------------------------------------------------
    // Paste from a spreadsheet
    // ------------------------------------------------------------------

    var MAX_PASTE_ROWS = 300;
    var NOT_PASTED = ['actual', 'actual_impressions', 'actual_cpm', 'actual_link_clicks', 'spent_share'];

    // Tab-separated text as spreadsheets put it on the clipboard: a cell with a
    // line break or a tab in it is wrapped in quotes, and a quote is doubled.
    function parseClipboard(text) {
        var rows = [];
        var row = [];
        var cell = '';
        var quoted = false;
        text = String(text || '').replace(/\r\n?/g, '\n');
        for (var i = 0; i < text.length; i++) {
            var ch = text[i];
            if (quoted) {
                if (ch === '"' && text[i + 1] === '"') { cell += '"'; i += 1; }
                else if (ch === '"') quoted = false;
                else cell += ch;
            } else if (ch === '"' && cell === '') {
                quoted = true;
            } else if (ch === '\t') {
                row.push(cell); cell = '';
            } else if (ch === '\n') {
                row.push(cell); rows.push(row); row = []; cell = '';
            } else {
                cell += ch;
            }
        }
        if (cell !== '' || row.length) { row.push(cell); rows.push(row); }
        // A trailing line break does not make an empty last line.
        while (rows.length && rows[rows.length - 1].every(function (c) { return c === ''; })) rows.pop();
        return rows.length ? rows : false;
    }

    // The order cells are pasted in is the plan's own column order (Name ... CPM,
    // Cost ...), not the order on screen: the planned cost is drawn pinned at
    // the right but still follows CPM, as it does in the spreadsheet.
    function visibleFields() {
        var shown = {};
        function add(column) {
            var subs = column.getSubColumns();
            if (subs && subs.length) { subs.forEach(add); return; }
            if (column.isVisible() && column.getField()) shown[column.getField()] = true;
        }
        table.getColumns(true).forEach(add);
        return ['name'].concat(ALL_COLUMNS).filter(function (name) { return shown[name]; });
    }

    // Fills the lines from the selected cell downwards and, when the block is
    // longer than the plan, adds the missing lines to the same phase and
    // section. The whole block is one request: it is stored completely or not
    // at all, so the message afterwards can be believed.
    function pasteRows(rows) {
        var range = table.getRanges()[0];
        var cells = range ? range.getStructuredCells() : [];
        var anchor = cells.length && cells[0].length ? cells[0][0] : null;
        if (!anchor) { toast('Select the cell to paste into first.'); return []; }
        if (rows.length > MAX_PASTE_ROWS) { toast('That is ' + rows.length + ' rows. Paste at most ' + MAX_PASTE_ROWS + ' at a time.'); return []; }

        var fields = visibleFields();
        var startColumn = fields.indexOf(anchor.getField());
        var ordered = displayRows();
        var startRow = ordered.indexOf(anchor.getRow());
        if (startColumn === -1 || startRow === -1) { toast('Paste into a cell of a line.'); return []; }

        var changes = rows.map(function (values) {
            var change = {};
            values.forEach(function (value, offset) {
                var field = fields[startColumn + offset];
                if (field && NOT_PASTED.indexOf(field) === -1) change[field] = value;
            });
            return change;
        });
        var targets = ordered.slice(startRow, startRow + changes.length);
        var last = (targets[targets.length - 1] || anchor.getRow()).getData();
        var updates = targets.map(function (row, index) { return { id: row.getData().id, change: changes[index] }; });
        // New lines go where the block ends: same phase, same section.
        var creates = changes.slice(targets.length).map(function (change) {
            return Object.assign({ phase: last.phase || '', section: last.section || '' }, change);
        });

        api('POST', config.pasteUrl, { updates: updates, creates: creates })
            .then(function (data) {
                var items = [];
                data.updated.forEach(function (row) {
                    var before = known[row.id] || {};
                    var was = {};
                    var now = {};
                    EDIT_FIELDS.forEach(function (name) {
                        var a = isBlank(before[name]) ? '' : before[name];
                        var b = isBlank(row[name]) ? '' : row[name];
                        if (a !== b) { was[name] = a; now[name] = b; }
                    });
                    if (Object.keys(now).length) items.push({ id: row.id, before: was, after: now });
                });
                var created = data.created;
                var counted = rows.length + (rows.length === 1 ? ' row' : ' rows') + (created.length ? ' (' + created.length + (created.length === 1 ? ' new line)' : ' new lines)') : '');
                record({
                    label: 'paste of ' + counted,
                    undo: function () {
                        return patchAll(items, 'before').then(function () {
                            return created.reduce(function (chain, row) {
                                return chain.then(function () { return api('DELETE', config.rowsUrl + row.id + '/'); });
                            }, Promise.resolve());
                        });
                    },
                    redo: function () {
                        return patchAll(items, 'after').then(function () {
                            if (!created.length) return null;
                            return api('POST', config.rowsUrl, { rows: created.map(payload) }).then(function (again) { created = again.rows; });
                        });
                    },
                });
                return loadRows().then(function () { notice('Pasted ' + counted + '.', { label: 'Undo', run: undo }); });
            })
            .catch(function (error) {
                // Nothing was stored. Say so, with the server's pointer to the cell.
                if (error.status === 400) toast('Nothing was pasted. ' + error.message + ' Correct it in the sheet and paste again.');
                else reportFailure(error);
            });
        return targets;
    }

    // A line dragged under another phase's heading has moved to that phase.
    table.on('rowMoved', function (row) {
        var change = {};
        var group = row.getGroup && row.getGroup();
        while (group) {
            change[group.getField()] = group.getKey() || '';
            group = group.getParentGroup();
        }
        // Always sent: the grid has already rewritten the line's own phase and
        // section to match its new group, so there is nothing to compare against.
        var pending = Object.keys(change).length ? sendRowChange(row, change, loadRows, 'move of a line') : Promise.resolve();
        pending.then(function () {
            var order = displayRows().map(function (r) { return r.getData().id; });
            return api('POST', config.reorderUrl, { order: order });
        }).catch(reportFailure);
    });

    // A button that starts a request cannot start a second one until the
    // first has answered: two quick clicks must not make two phases.
    function once(button, work) {
        if (button.disabled) return;
        button.disabled = true;
        work().then(function () { button.disabled = false; }, function (error) { button.disabled = false; reportFailure(error); });
    }

    function addRow(phaseId, button) {
        function work() {
            return api('POST', config.rowsUrl, phaseId === undefined ? {} : { phase: phaseId }).then(function (data) {
                var step = collect('new line');
                step.quiet = true;
                step.created.push(data.row);
                return loadRows().then(function () {
                    var row = table.getRow(data.row.id);
                    if (!row) return;
                    row.getElement().scrollIntoView({ block: 'nearest' });
                    // Straight into the name: a new line is there to be filled in.
                    var cell = row.getCell('name');
                    if (cell && editable) cell.edit(true);
                });
            });
        }
        if (button) once(button, work); else work().catch(reportFailure);
    }

    function deleteRow(row) {
        var data = known[row.getData().id] || row.getData();
        var index = displayRows().indexOf(row);
        var current = { id: data.id };
        api('DELETE', config.rowsUrl + data.id + '/')
            .then(function () {
                row.delete();
                delete known[data.id];
                record({
                    label: 'deletion of ' + (data.name ? '“' + (data.name.length > 30 ? data.name.slice(0, 29) + '…' : data.name) + '”' : 'a line'),
                    undo: function () {
                        // Back as a new line with the same content, at the same place.
                        return api('POST', config.rowsUrl, { rows: [payload(data)] }).then(function (created) {
                            current.id = created.rows[0].id;
                            var order = displayRows().map(function (r) { return r.getData().id; });
                            order.splice(Math.min(index, order.length), 0, current.id);
                            return api('POST', config.reorderUrl, { order: order });
                        });
                    },
                    redo: function () { return api('DELETE', config.rowsUrl + current.id + '/'); },
                });
                notice('Line deleted.', { label: 'Undo', run: undo });
            })
            .catch(reportFailure);
    }

    // ------------------------------------------------------------------
    // Phases
    // ------------------------------------------------------------------

    function sendPhaseChange(phase, change, input, settle) {
        var field = Object.keys(change)[0];
        return api('PATCH', config.phasesUrl + phase.id + '/', change)
            .then(function (data) {
                Object.assign(phase, data.phase);
                if (input) fieldError(input, '');
                refreshPhaseFigures();
                scheduleChart();
            })
            .catch(function (error) {
                // Put back what is stored and say why, at the field. The heading
                // is not rebuilt, so the planner keeps their place.
                var stored = phase[field];
                if (input) {
                    input.value = isBlank(stored) ? '' : stored;
                    fieldError(input, 'Not saved. ' + error.message);
                }
                if (settle) settle(stored);
                if (!input || error.status !== 400) reportFailure(error);
            });
    }

    function movePhase(index, offset) {
        var order = phases.map(function (phase) { return phase.id; });
        var moved = order.splice(index, 1)[0];
        order.splice(index + offset, 0, moved);
        api('POST', config.phasesUrl, { order: order })
            .then(function (data) { phases = data.phases; return loadRows(); })
            .catch(reportFailure);
    }

    function deletePhase(phase) {
        var index = phases.indexOf(phase);
        var lineIds = table.getData().filter(function (row) { return row.phase === phase.id; }).map(function (row) { return row.id; });
        var current = { id: phase.id };
        function remove() {
            return api('DELETE', config.phasesUrl + current.id + '/').then(function () {
                phases = phases.filter(function (p) { return p.id !== current.id; });
            });
        }
        remove()
            .then(function () {
                record({
                    label: 'deletion of phase “' + phase.name + '”',
                    undo: function () {
                        // The phase comes back with its settings, its lines and its place.
                        return api('POST', config.phasesUrl, { name: phase.name, start_date: phase.start_date, end_date: phase.end_date, budget: isBlank(phase.budget) ? '' : phase.budget })
                            .then(function (data) {
                                current.id = data.phase.id;
                                phases.push(data.phase);
                                return lineIds.reduce(function (chain, id) {
                                    return chain.then(function () { return api('PATCH', config.rowsUrl + id + '/', { phase: current.id }); });
                                }, Promise.resolve());
                            })
                            .then(function () {
                                var order = phases.map(function (p) { return p.id; }).filter(function (id) { return id !== current.id; });
                                order.splice(Math.min(index, order.length), 0, current.id);
                                return api('POST', config.phasesUrl, { order: order });
                            })
                            .then(function (data) { phases = data.phases; });
                    },
                    redo: remove,
                });
                notice('Phase deleted; its lines were kept.', { label: 'Undo', run: undo });
                return loadRows();
            })
            .catch(reportFailure);
    }

    var addPhaseButton = document.getElementById('ap-add-phase');
    if (addPhaseButton) {
        addPhaseButton.addEventListener('click', function () {
            once(addPhaseButton, function () {
                return api('POST', config.phasesUrl, { name: 'New phase' }).then(function (data) {
                    phases.push(data.phase);
                    return loadRows().then(function () {
                        // Named on the spot, where it now sits. Wait for the grid
                        // to finish drawing: it rebuilds its headings once more.
                        setTimeout(function () {
                            var input = gridEl.querySelector('.ap-ph-name[data-phase="' + data.phase.id + '"]');
                            if (!input) return;
                            input.scrollIntoView({ block: 'center' });
                            input.focus({ preventScroll: true });
                            input.select();
                        }, 120);
                    });
                });
            });
        });
    }

    renderStatus();
    renderHistory();

    // ------------------------------------------------------------------
    // Keyboard: the cells are moved through and typed in like a spreadsheet.
    //   - one Tab stop for the cells; arrows move the selected cell
    //   - Tab / Shift+Tab always move sideways, storing a cell being edited
    //   - Enter always stores and moves down (Shift+Enter up); Alt+Enter is
    //     a line break in Targeting and Notes
    //   - typing or F2 starts editing the selected cell
    //   - Escape, then Tab, leaves the cells for the next control
    //   - Shift+F10 opens the line's menu
    // ------------------------------------------------------------------

    function tableHolder() { return gridEl.querySelector('.tabulator-tableholder'); }

    function activeCell() {
        var range = table.getRanges()[0];
        var cells = range ? range.getStructuredCells() : [];
        return cells.length && cells[0].length ? cells[0][0] : null;
    }

    function editableFields() {
        return visibleFields().filter(function (name) { return NOT_PASTED.indexOf(name) === -1; });
    }

    function moveSelection(rowId, field, across, down) {
        var rows = displayRows(true);
        var line = -1;
        rows.forEach(function (row, index) { if (row.getData().id === rowId) line = index; });
        var target = field;
        if (line === -1) {
            // The line is hidden (its phase is collapsed) or gone: stay put.
            rows = [table.getRow(rowId)].filter(Boolean);
            line = 0;
            across = down = 0;
        }
        if (!rows.length) return;
        if (across) {
            // Sideways goes through the cells that can be filled in; someone
            // who can only read the plan goes through all of them.
            var all = visibleFields();
            var fields = editable ? editableFields() : all;
            var column = fields.indexOf(field);
            if (column === -1) {
                // On a figure that is not typed in: carry on from where it sits.
                var at = all.indexOf(field);
                var next = 0;
                while (next < fields.length && all.indexOf(fields[next]) < at) next += 1;
                column = across > 0 ? next - 1 : next;
            }
            column += across;
            var to = line;
            // Past the last cell of a line, carry on at the start of the next one.
            if (column >= fields.length) { column = 0; to += 1; }
            if (column < 0) { column = fields.length - 1; to -= 1; }
            // At either end of the plan there is nowhere further to go.
            if (to >= 0 && to < rows.length && fields.length) { line = to; target = fields[column]; }
        } else if (line + down >= 0 && line + down < rows.length) {
            line += down;
        }
        var id = rows[line].getData().id;
        if (!selectCell(id, target)) return;
        var holder = tableHolder();
        if (holder) holder.focus();
        var shown = table.scrollToRow(id, 'nearest', false);
        if (shown && shown.then) shown.then(function () { revealCell(id, target); }, function () { revealCell(id, target); });
        revealCell(id, target);
    }

    // Scrolls sideways until the cell is clear of the columns pinned at
    // either edge. The grid's own scrolling counts a cell lying under them
    // as visible, so after Tab wrapped to the next line the cell being typed
    // in was hidden behind the name.
    function revealCell(rowId, field) {
        var holder = tableHolder();
        var row = table.getRow(rowId);
        var cell = row && row.getCell(field);
        if (!holder || !cell) return;
        var node = cell.getElement();
        if (!node.offsetParent || node.classList.contains('tabulator-frozen')) return;
        var view = holder.getBoundingClientRect();
        var left = view.left;
        var right = view.left + holder.clientWidth;
        row.getElement().querySelectorAll('.tabulator-frozen').forEach(function (pinned) {
            var box = pinned.getBoundingClientRect();
            if (pinned.classList.contains('tabulator-frozen-left')) left = Math.max(left, box.right);
            else if (pinned.classList.contains('tabulator-frozen-right')) right = Math.min(right, box.left);
        });
        var box = node.getBoundingClientRect();
        if (box.left < left || box.width > right - left) holder.scrollLeft -= left - box.left;
        else if (box.right > right) holder.scrollLeft += box.right - right;
    }

    // Leaving an editor stores its cell. A dropdown ignores being left for a
    // moment after each key typed into it, which left its editor open with
    // the keyboard elsewhere when Tab followed quickly. So a dropdown is
    // first handed the Tab itself, which it stores on at once; anything still
    // open is told again until the cell is stored, and only then does the
    // selection move on.
    var handingOver = false;
    function storeThen(input, cellEl, then) {
        var tries = 0;
        handingOver = true;
        input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab', bubbles: false, cancelable: true }));
        handingOver = false;
        if (cellEl.classList.contains('tabulator-editing') && input.blur) input.blur();
        // Usually stored by now, and then the move is made at once: a key
        // typed in between would open the cell just left a second time.
        (function check() {
            if (!cellEl.classList.contains('tabulator-editing') || tries > 20) { then(); return; }
            if (tries) input.dispatchEvent(new Event('blur'));
            tries += 1;
            setTimeout(check, tries === 1 ? 0 : 12);
        })();
    }

    // Set by Escape on the cells: the next Tab is the browser's own and moves
    // on to the next control. Any other key, or leaving, clears it.
    var leaving = false;

    // Capture phase: the grid library has its own Tab handling on this same
    // element, which closed the editor without moving and dropped what was
    // typed next.
    gridEl.addEventListener('keydown', function (event) {
        var target = event.target;
        if (handingOver || !target.closest || target.closest('.ap-ph, .ap-sec')) return;
        if (target.closest('.ap-rowmenu')) {
            // A line's menu button is not a cell. Tab from it is the browser's
            // own; the grid library would swallow it and hold the keyboard there.
            if (event.key === 'Tab') event.stopPropagation();
            return;
        }
        var editing = gridEl.querySelector('.tabulator-cell.tabulator-editing');

        if (editing) {
            // The line is read from the cell being edited, not from the
            // selection, which a quick double-click may not have moved yet.
            var owner = table.getRows().filter(function (row) { return row.getElement().contains(editing); })[0];
            if (!owner) return;
            var rowId = owner.getData().id;
            var field = editing.getAttribute('tabulator-field');
            // A date that cannot be read keeps its editor open.
            var refused = (event.key === 'Tab' || event.key === 'Enter') && target.apValid && !target.apValid();
            if (event.key === 'Tab') {
                event.preventDefault();
                event.stopPropagation();
                if (refused) return;
                storeThen(target, editing, function () { moveSelection(rowId, field, event.shiftKey ? -1 : 1, 0); });
            } else if (event.key === 'Enter' && refused) {
                event.preventDefault();
                event.stopPropagation();
            } else if (event.key === 'Enter' && target.tagName === 'TEXTAREA') {
                // Targeting and Notes can hold several lines. Enter still
                // stores and moves down; a line break is Alt+Enter.
                event.preventDefault();
                event.stopPropagation();
                if (event.altKey) {
                    target.setRangeText('\n', target.selectionStart, target.selectionEnd, 'end');
                    target.dispatchEvent(new Event('input', { bubbles: true }));
                    return;
                }
                storeThen(target, editing, function () { moveSelection(rowId, field, 0, event.shiftKey ? -1 : 1); });
            } else if (event.key === 'Enter') {
                // Let the editor store the value, then go down like a spreadsheet.
                setTimeout(function () {
                    if (!gridEl.querySelector('.tabulator-cell.tabulator-editing')) moveSelection(rowId, field, 0, event.shiftKey ? -1 : 1);
                }, 0);
            }
            return;
        }

        if (target !== tableHolder()) {
            // A dropdown closed with Escape leaves the keyboard on its cell
            // rather than on the cells as a whole; it is taken back.
            if (!target.classList.contains('tabulator-cell')) return;
            tableHolder().focus();
        }
        // Shift on its way to Shift+Tab is not a key of its own.
        if (event.key === 'Shift' || event.key === 'Control' || event.key === 'Alt' || event.key === 'Meta') return;
        var selected = activeCell();
        if (event.key === 'Escape') { leaving = true; return; }
        var wasLeaving = leaving;
        leaving = false;
        if (event.key === 'Tab') {
            // Kept from the grid library either way. After Escape, or with no
            // line to be on, Tab is the browser's own and moves on.
            event.stopPropagation();
            if (wasLeaving || !selected) return;
            event.preventDefault();
            moveSelection(selected.getRow().getData().id, selected.getField(), event.shiftKey ? -1 : 1, 0);
            return;
        }
        if (!selected) return;
        if (event.key === 'ContextMenu' || (event.key === 'F10' && event.shiftKey)) {
            if (!editable) return;
            event.preventDefault();
            event.stopPropagation();
            openRowMenu(selected.getRow());
            return;
        }
        if (event.ctrlKey || event.metaKey || event.altKey) return;
        if (event.key === 'Enter') {
            event.preventDefault();
            event.stopPropagation();
            // From the handle or the menu column, which hold nothing, go down the names.
            moveSelection(selected.getRow().getData().id, selected.getField() || 'name', 0, event.shiftKey ? -1 : 1);
            return;
        }
        if (!editable || !selected.getField() || NOT_PASTED.indexOf(selected.getField()) !== -1) return;
        var typed = event.key.length === 1;
        if (event.key !== 'F2' && !typed) return;
        event.preventDefault();
        event.stopPropagation();
        selected.edit(true);
        if (!typed) return;
        // Typing replaces the cell's content, starting with the key just pressed.
        var input = selected.getElement().querySelector('input, textarea');
        if (!input) return;
        if (input.type === 'number' && !/[0-9.\-]/.test(event.key)) return;
        if (input.classList.contains('ap-date-edit') && !/[0-9]/.test(event.key)) return;
        input.value = event.key;
        input.dispatchEvent(new Event('input', { bubbles: true }));
        if (input.setSelectionRange && input.type !== 'number') input.setSelectionRange(1, 1);
    }, true);

    // Only the grid itself is a Tab stop; its cells and headers are reached
    // with the arrow keys.
    function singleTabStop(root) {
        root.querySelectorAll('.tabulator-cell[tabindex="0"], .tabulator-col[tabindex="0"], .tabulator-header[tabindex="0"]').forEach(function (node) {
            node.tabIndex = -1;
        });
    }

    function setUpKeyboard() {
        var holder = tableHolder();
        if (!holder) return;
        singleTabStop(gridEl);
        holder.setAttribute('aria-label', editable
            ? 'Plan lines. Arrow keys, Tab and Enter move between cells. Type or press F2 to edit. Escape, then Tab, leaves the cells.'
            : 'Plan lines. Arrow keys, Tab and Enter move between cells. Escape, then Tab, leaves the cells.');
        holder.addEventListener('blur', function () { leaving = false; });
        // Arriving by keyboard with nothing selected: start at the first line's name.
        holder.addEventListener('focus', function () {
            if (activeCell()) return;
            var first = displayRows()[0];
            if (first) selectCell(first.getData().id, 'name');
        });
    }

    // ------------------------------------------------------------------
    // Views: which columns are shown. Built-in views, views the workspace has
    // saved, and a free choice of columns that can be saved as a new view.
    // What is selected is remembered per browser; saved views live on the
    // server so the whole team has them.
    // ------------------------------------------------------------------

    var COLUMN_GROUPS = [
        { title: 'Line', columns: [['kpi', 'KPI'], ['publisher', 'Publisher'], ['position', 'Position'], ['targeting', 'Targeting'], ['format', 'Format'], ['creative', 'Creative']] },
        { title: 'Flight', columns: [['start_date', 'Start'], ['end_date', 'End']] },
        { title: 'Planned', columns: [['volume', 'Volume'], ['planned_cpm', 'CPM'], ['budget', 'Cost']] },
        { title: 'Delivered', columns: [['actual', 'Cost'], ['spent_share', '% of planned'], ['actual_impressions', 'Impressions'], ['actual_cpm', 'CPM'], ['actual_link_clicks', 'Link clicks']] },
        { title: 'Platform', columns: [['ad_account', 'Ad account'], ['link', 'Linked to']] },
        { title: 'Organise', columns: [['section', 'Section'], ['notes', 'Notes']] },
    ];
    var ALL_COLUMNS = [];
    COLUMN_GROUPS.forEach(function (group) { group.columns.forEach(function (c) { ALL_COLUMNS.push(c[0]); }); });
    // A block copied from a spreadsheet plan only lines up when all of these show.
    var SHEET_COLUMNS = ['kpi', 'publisher', 'position', 'targeting', 'format', 'creative', 'start_date', 'end_date', 'volume', 'planned_cpm', 'budget'];

    var savedViews = config.savedViews.slice();
    var VIEW_KEY = 'ads-plan-view:' + config.workspaceId;
    var viewButton = document.getElementById('ap-view');
    var viewLabel = document.getElementById('ap-view-name');
    var columnsButton = document.getElementById('ap-columns-open');
    var columnsEl = document.getElementById('ap-columns');
    var state = { id: 'planning', columns: null };  // columns set = a free choice, not a named view

    function allViews() { return config.builtinViews.concat(savedViews); }
    function findView(id) { return allViews().filter(function (view) { return view.id === id; })[0] || null; }
    function sameColumns(a, b) { return a.length === b.length && a.every(function (c) { return b.indexOf(c) !== -1; }); }

    function shownColumns() {
        if (state.columns) return state.columns;
        var view = findView(state.id) || config.builtinViews[0];
        return view.columns;
    }

    function remember() {
        try { localStorage.setItem(VIEW_KEY, JSON.stringify(state)); } catch (e) { /* private mode */ }
    }

    function restore() {
        try {
            var stored = JSON.parse(localStorage.getItem(VIEW_KEY) || 'null');
            if (stored && Array.isArray(stored.columns)) {
                state = { id: null, columns: stored.columns.filter(function (c) { return ALL_COLUMNS.indexOf(c) !== -1; }) };
            } else if (stored && findView(stored.id)) {
                state = { id: stored.id, columns: null };
            }
        } catch (e) { /* unreadable: keep the default */ }
    }

    function applyView() {
        var shown = shownColumns();
        // One redraw for the whole change, not one per column.
        table.blockRedraw();
        ALL_COLUMNS.forEach(function (name) {
            if (shown.indexOf(name) === -1) table.hideColumn(name); else table.showColumn(name);
        });
        table.restoreRedraw();
        var view = state.columns ? null : findView(state.id);
        if (viewLabel) viewLabel.textContent = view ? view.name : 'Custom';
        var hint = document.getElementById('ap-hint-paste');
        if (hint) hint.hidden = !SHEET_COLUMNS.every(function (c) { return shown.indexOf(c) !== -1; });
    }

    function selectView(id) {
        state = { id: id, columns: null };
        remember();
        applyView();
    }

    function viewMenu() {
        var items = config.builtinViews.map(function (view) {
            return { label: view.name, checked: !state.columns && state.id === view.id, run: function () { selectView(view.id); } };
        });
        if (savedViews.length) {
            items.push(null);
            savedViews.forEach(function (view) {
                items.push({ label: view.name, checked: !state.columns && state.id === view.id, run: function () { selectView(view.id); } });
            });
        }
        return items;
    }

    function renderColumns() {
        columnsEl.textContent = '';
        var shown = shownColumns();
        var grid = el('div', 'ap-cols');
        COLUMN_GROUPS.forEach(function (group) {
            var set = el('fieldset', 'ap-cols-group');
            set.appendChild(el('legend', null, group.title));
            group.columns.forEach(function (column) {
                var label = el('label');
                var box = el('input');
                box.type = 'checkbox';
                box.checked = shown.indexOf(column[0]) !== -1;
                box.addEventListener('change', function () {
                    var next = shownColumns().filter(function (c) { return c !== column[0]; });
                    if (box.checked) next.push(column[0]);
                    next = ALL_COLUMNS.filter(function (c) { return next.indexOf(c) !== -1; });
                    // Ticking boxes back to a named view is that view again.
                    var match = allViews().filter(function (view) { return sameColumns(view.columns, next); })[0];
                    state = match ? { id: match.id, columns: null } : { id: null, columns: next };
                    remember();
                    applyView();
                    renderFooter();
                });
                label.appendChild(box);
                label.appendChild(document.createTextNode(column[1]));
                set.appendChild(label);
            });
            grid.appendChild(set);
        });
        columnsEl.appendChild(grid);
        columnsEl.appendChild(el('div', 'ap-cols-foot'));
        renderFooter();
    }

    function renderFooter() {
        var foot = columnsEl.querySelector('.ap-cols-foot');
        if (!foot) return;
        foot.textContent = '';
        var saved = !state.columns && savedViews.filter(function (view) { return view.id === state.id; })[0];
        if (!config.canSaveViews) {
            foot.appendChild(el('p', 'ap-cols-note', state.columns ? 'This choice is kept in this browser.' : 'Name is always shown.'));
            return;
        }
        if (saved) {
            foot.appendChild(el('p', 'ap-cols-note', '“' + saved.name + '” is a saved view, shared with your workspace.'));
            var remove = el('button', 'ap-btn', 'Delete view');
            remove.type = 'button';
            remove.addEventListener('click', function () {
                api('DELETE', config.viewsUrl + saved.id + '/')
                    .then(function () {
                        savedViews = savedViews.filter(function (view) { return view.id !== saved.id; });
                        // Keep the columns on screen; only the name goes.
                        state = { id: null, columns: saved.columns.slice() };
                        remember();
                        applyView();
                        renderFooter();
                    })
                    .catch(reportFailure);
            });
            foot.appendChild(remove);
            return;
        }
        var form = el('form', 'ap-cols-save');
        var input = el('input');
        input.type = 'text';
        input.required = true;
        input.maxLength = 60;
        input.placeholder = 'Name this view';
        input.setAttribute('aria-label', 'Name for the new view');
        var save = el('button', 'ap-btn', 'Save view');
        save.type = 'submit';
        var message = el('p', 'ap-cols-error');
        message.hidden = true;
        form.appendChild(input);
        form.appendChild(save);
        form.addEventListener('submit', function (event) {
            event.preventDefault();
            api('POST', config.viewsUrl, { name: input.value, columns: shownColumns() })
                .then(function (data) {
                    savedViews = savedViews.filter(function (view) { return view.id !== data.view.id; });
                    savedViews.push(data.view);
                    savedViews.sort(function (a, b) { return a.name.localeCompare(b.name); });
                    selectView(data.view.id);
                    renderFooter();
                })
                .catch(function (error) { message.textContent = error.message; message.hidden = false; });
        });
        foot.appendChild(el('p', 'ap-cols-note', 'Saved views are shared with your workspace.'));
        foot.appendChild(form);
        foot.appendChild(message);
    }

    function placeBelow(popover, anchor) {
        var rect = anchor.getBoundingClientRect();
        popover.style.left = Math.min(Math.max(8, rect.left), window.innerWidth - popover.offsetWidth - 8) + 'px';
        popover.style.top = Math.min(rect.bottom + 4, Math.max(8, window.innerHeight - popover.offsetHeight - 8)) + 'px';
    }

    if (viewButton) viewButton.addEventListener('click', function () { openMenu(viewButton, viewMenu()); });
    if (columnsButton && columnsEl) {
        columnsButton.addEventListener('click', function () {
            renderColumns();
            showLayer(columnsEl);
            placeBelow(columnsEl, columnsButton);
        });
    }
    restore();

    // ------------------------------------------------------------------
    // Summary
    // ------------------------------------------------------------------

    function renderSummary() {
        var all = totals(table.getData());
        document.getElementById('ap-total').textContent = withCurrency(config.totalBudget);
        document.getElementById('ap-planned').textContent = withCurrency(all.planned);
        var unplanned = document.getElementById('ap-unplanned');
        if (config.totalBudget === null) {
            unplanned.textContent = '–';
        } else {
            var rest = config.totalBudget - all.planned;
            unplanned.textContent = withCurrency(rest);
            unplanned.classList.toggle('over', rest < -0.004);
        }
        var vat = document.getElementById('ap-vat');
        if (vat) vat.textContent = withCurrency(all.planned * (1 + config.vatRate / 100));
        document.getElementById('ap-actual').textContent = all.anyActual ? withCurrency(all.actual) : '–';
    }

    // ------------------------------------------------------------------
    // Spend over time: average planned spend per day, stacked by phase.
    // Solid is planned in lines, hatched is budget not yet allocated, the dark
    // line is what was actually spent. One axis: everything is money per day.
    // ------------------------------------------------------------------

    // Categorical hues in fixed order (validated for colour-vision deficiency
    // on adjacent slots). A phase keeps its slot; phases beyond the last slot
    // fold into one grey series instead of getting an invented colour.
    var PHASE_HUES = ['#2a78d6', '#eb6834', '#1baf7a', '#eda100', '#e87ba4', '#008300', '#4a3aa7'];
    var OTHER_HUE = '#8a8a84';
    var INK = '#1c1917';
    var SURFACE = '#ffffff';

    var chartEl = document.getElementById('ap-chart');
    var chart = null;
    var chartTimer = null;

    function hatch(context, hue) {
        var size = 8;
        var tile = document.createElement('canvas');
        tile.width = tile.height = size;
        var c = tile.getContext('2d');
        c.fillStyle = SURFACE;
        c.fillRect(0, 0, size, size);
        c.globalAlpha = 0.16;
        c.fillStyle = hue;
        c.fillRect(0, 0, size, size);
        c.globalAlpha = 1;
        c.strokeStyle = hue;
        c.lineWidth = 1.5;
        c.beginPath();
        c.moveTo(-2, size + 2); c.lineTo(size + 2, -2);
        c.moveTo(-2, 2); c.lineTo(2, -2);
        c.moveTo(size - 2, size + 2); c.lineTo(size + 2, size - 2);
        c.stroke();
        return context.createPattern(tile, 'repeat');
    }

    function hueFor(phaseId) {
        if (!phaseId) return OTHER_HUE;
        for (var i = 0; i < phases.length; i++) if (phases[i].id === phaseId) return i < PHASE_HUES.length ? PHASE_HUES[i] : OTHER_HUE;
        return OTHER_HUE;
    }

    function addInto(target, values) {
        if (!values) return target;
        if (!target) return values.slice();
        return target.map(function (v, i) { return v + values[i]; });
    }

    function area(label, values, fill, hue) {
        return {
            label: label,
            data: values,
            hue: hue,
            backgroundColor: fill,
            // A surface-coloured edge separates touching fills.
            borderColor: SURFACE,
            borderWidth: 2,
            fill: true,
            stepped: 'middle',
            pointRadius: 0,
            pointHoverRadius: 0,
            stack: 'planned',
            order: 2,
        };
    }

    function legendItem(parent, label, hue, kind) {
        var item = document.createElement('span');
        item.className = 'ap-legend-item';
        var swatch = document.createElement('span');
        swatch.className = 'ap-legend-swatch ' + kind;
        swatch.style.setProperty('--hue', hue);
        item.appendChild(swatch);
        item.appendChild(document.createTextNode(label));
        parent.appendChild(item);
    }

    function renderChart(data) {
        var canvas = chartEl.querySelector('canvas');
        var legend = chartEl.querySelector('.ap-legend');
        var note = chartEl.querySelector('.ap-chart-note');
        var empty = chartEl.querySelector('.ap-chart-empty');
        var hasData = data.labels.length > 0;
        chartEl.querySelector('.ap-chart-plot').hidden = !hasData;
        empty.hidden = hasData;
        legend.textContent = '';

        var notes = [];
        if (data.undated) notes.push(data.undated + (data.undated === 1 ? ' amount has' : ' amounts have') + ' no dates, so ' + (data.undated === 1 ? 'it is' : 'they are') + ' not drawn. Give the line, its phase or the plan a start and an end date.');
        if (data.truncated) notes.push('Only the first three years are shown.');
        note.textContent = notes.join(' ');
        note.hidden = notes.length === 0;
        if (chart) { chart.destroy(); chart = null; }
        if (!hasData || typeof Chart === 'undefined') return;

        var context = canvas.getContext('2d');
        var datasets = [];
        var other = { allocated: null, unallocated: null };
        var anyUnallocated = !!data.plan_rest;
        data.phases.forEach(function (phase) {
            var hue = hueFor(phase.id);
            if (phase.unallocated) anyUnallocated = true;
            if (hue === OTHER_HUE && phase.id) {
                other.allocated = addInto(other.allocated, phase.allocated);
                other.unallocated = addInto(other.unallocated, phase.unallocated);
                return;
            }
            datasets.push(area(phase.name, phase.allocated, hue, hue));
            if (phase.unallocated) datasets.push(area(phase.name + ', unallocated', phase.unallocated, hatch(context, hue), hue));
            legendItem(legend, phase.name, hue, 'solid');
        });
        if (other.allocated) {
            datasets.push(area('Other phases', other.allocated, OTHER_HUE, OTHER_HUE));
            if (other.unallocated) datasets.push(area('Other phases, unallocated', other.unallocated, hatch(context, OTHER_HUE), OTHER_HUE));
            legendItem(legend, 'Other phases', OTHER_HUE, 'solid');
        }
        if (data.plan_rest) datasets.push(area('Unallocated plan budget', data.plan_rest, hatch(context, OTHER_HUE), OTHER_HUE));
        if (anyUnallocated) legendItem(legend, 'Hatched: unallocated budget', OTHER_HUE, 'hatched');
        if (data.actual) {
            datasets.push({
                label: 'Delivered',
                data: data.actual,
                hue: INK,
                borderColor: INK,
                backgroundColor: INK,
                borderWidth: 2,
                fill: false,
                stepped: 'middle',
                pointRadius: 0,
                pointHoverRadius: 4,
                stack: 'actual',
                order: 1,
            });
            legendItem(legend, 'Delivered (linked lines)', INK, 'line');
        }

        chart = new Chart(context, {
            type: 'line',
            data: { labels: data.labels, datasets: datasets },
            options: {
                responsive: true,
                maintainAspectRatio: false,
                animation: false,
                interaction: { mode: 'index', intersect: false },
                plugins: {
                    legend: { display: false },
                    tooltip: {
                        // Phases that are not running on the hovered day would only add noise.
                        filter: function (item) { return item.parsed.y > 0.004; },
                        itemSort: function (a, b) { return a.datasetIndex - b.datasetIndex; },
                        callbacks: {
                            title: function (items) { return items.length ? formatDate(items[0].label) : ''; },
                            label: function (item) { return ' ' + item.dataset.label + ': ' + money(item.parsed.y); },
                            labelColor: function (item) { return { borderColor: SURFACE, backgroundColor: item.dataset.hue }; },
                            footer: function (items) {
                                var planned = 0;
                                items.forEach(function (item) { if (item.dataset.stack === 'planned') planned += item.parsed.y; });
                                return 'Planned and unallocated per day: ' + config.currency + ' ' + money(planned);
                            },
                        },
                    },
                },
                scales: {
                    x: {
                        grid: { display: false },
                        ticks: {
                            maxTicksLimit: 10,
                            maxRotation: 0,
                            color: '#78716C',
                            callback: function (value) {
                                var parts = String(this.getLabelForValue(value)).split('-');
                                var date = new Date(Date.UTC(+parts[0], +parts[1] - 1, +parts[2]));
                                var format = { day: '2-digit', month: '2-digit', timeZone: 'UTC' };
                                // A range crossing a year boundary needs the year to be readable.
                                if (data.labels[0].slice(0, 4) !== data.labels[data.labels.length - 1].slice(0, 4)) format.year = '2-digit';
                                return date.toLocaleDateString('de-CH', format);
                            },
                        },
                    },
                    y: {
                        stacked: true,
                        beginAtZero: true,
                        grid: { color: '#F5F5F4' },
                        ticks: { color: '#78716C', callback: function (value) { return number(value, 0); } },
                        title: { display: true, text: config.currency + ' per day', color: '#78716C', font: { size: 11 } },
                    },
                },
            },
        });
    }

    function loadChart() {
        // A canvas inside a closed <details> has no size; draw when it opens.
        if (!chartEl || !chartEl.open) return;
        api('GET', config.chartUrl).then(renderChart).catch(function (error) { toast('The chart could not be loaded. ' + error.message); });
    }

    if (chartEl) {
        try { if (localStorage.getItem('ads-plan-chart') === 'closed') chartEl.open = false; } catch (e) { /* private mode */ }
        chartEl.addEventListener('toggle', function () {
            try { localStorage.setItem('ads-plan-chart', chartEl.open ? 'open' : 'closed'); } catch (e) { /* private mode */ }
            if (chartEl.open) loadChart();
        });
    }

    // Several edits in a row (a paste) should redraw once.
    function scheduleChart() {
        if (!chartEl) return;
        clearTimeout(chartTimer);
        chartTimer = setTimeout(loadChart, 400);
    }

    // ------------------------------------------------------------------
    // Settings dialog
    // ------------------------------------------------------------------

    var dialog = document.getElementById('ap-settings');
    var openButton = document.getElementById('ap-settings-open');
    var closeButton = document.getElementById('ap-settings-close');
    if (dialog && openButton) {
        openButton.addEventListener('click', function () { dialog.showModal(); });
        if (closeButton) closeButton.addEventListener('click', function () { dialog.close(); });
        if (dialog.dataset.open) dialog.showModal();
    }

    window.adsPlanTable = table;
})();
