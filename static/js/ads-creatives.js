/* One creative (templates/ads/creative_detail.html). The page is a plain form;
   this only opens the media library dialog and warns before unsaved text is
   left behind. Files are added and removed by htmx, in place. */
(function () {
    'use strict';

    var form = document.getElementById('cr-form');
    var dialog = document.getElementById('cr-library');
    var body = document.getElementById('cr-library-body');
    if (!form) return;

    // Text typed and not saved: say so before the page is left. Sending the
    // form saves it, so that is not leaving.
    var dirty = false;
    form.addEventListener('input', function (event) { if (event.target.type !== 'file') dirty = true; });
    form.addEventListener('submit', function () { dirty = false; });
    window.addEventListener('beforeunload', function (event) { if (dirty) event.preventDefault(); });

    // Deleting the creative or a language throws text away, so it is asked
    // once, and the answer sends the same button of the form.
    var confirmEl = document.getElementById('cr-confirm');
    var confirmGo = document.getElementById('cr-confirm-go');
    var confirmed = null;
    form.addEventListener('click', function (event) {
        var button = event.target.closest('[data-cr-confirm]');
        if (!button || !confirmEl || button === confirmed) return;
        event.preventDefault();
        document.getElementById('cr-confirm-text').textContent = button.getAttribute('data-cr-confirm');
        confirmGo.textContent = button.getAttribute('data-cr-confirm-label');
        confirmGo.onclick = function () {
            confirmEl.close();
            confirmed = button;
            dirty = false;
            form.requestSubmit(button);
        };
        confirmEl.showModal();
    });

    // The files area is built anew after a file is added; the keyboard goes
    // back to the button the library was opened from.
    var libraryFor = null;
    if (dialog) {
        dialog.addEventListener('close', function () {
            setTimeout(function () {
                var again = libraryFor && document.querySelector('[data-cr-library="' + libraryFor + '"]');
                if (again && (document.activeElement === document.body || !document.activeElement)) again.focus();
            }, 150);
        });
    }

    document.addEventListener('click', function (event) {
        var opener = event.target.closest('[data-cr-library]');
        if (opener && dialog && window.htmx) {
            libraryFor = opener.getAttribute('data-cr-library');
            body.textContent = '';
            dialog.showModal();
            window.htmx.ajax('GET', opener.getAttribute('data-cr-library'), { target: body, swap: 'innerHTML' });
            return;
        }
        var closer = event.target.closest('[data-cr-close]');
        if (closer && closer.closest('dialog')) closer.closest('dialog').close();
    });

    var sendOpen = document.getElementById('cr-send-open');
    var sendEl = document.getElementById('cr-send');
    // What can be sent is judged from the page as it is now, not as it was
    // loaded: text typed since, files added since, and a language whose
    // approval a change has just ended all count, because sending saves first.
    function column(id) { return form.querySelector('.cr-version[data-version="' + id + '"]'); }
    function changed(section) {
        return Array.prototype.some.call(section.querySelectorAll('input.cr-input, textarea.cr-input'), function (field) {
            return field.value !== field.defaultValue;
        });
    }
    function whyNot(section) {
        var status = changed(section) ? 'draft' : section.dataset.status;
        if (status === 'in_review') return 'is already with the client';
        if (status === 'approved') return 'is already approved';
        var filled = section.querySelector('.cr-tile') || Array.prototype.some.call(
            section.querySelectorAll('[name$="primary_text"], [name$="headline"]'), function (field) { return field.value.trim(); });
        return filled ? '' : 'has no text and no files yet';
    }
    function refreshSend() {
        var any = false;
        form.querySelectorAll('#cr-send [name=send_versions]').forEach(function (box) {
            var section = column(box.value);
            if (!section) return;
            var reason = whyNot(section);
            var was = box.disabled;
            box.disabled = !!reason;
            if (reason) box.checked = false; else if (was) box.checked = true;
            box.closest('label').querySelector('.cr-send-why').textContent = reason;
            if (!reason) any = true;
        });
        return any;
    }
    if (sendOpen && sendEl) {
        sendOpen.disabled = false;
        sendOpen.removeAttribute('title');
        sendOpen.addEventListener('click', function () {
            var any = refreshSend();
            var go = sendEl.querySelector('button[name=then]');
            if (go) go.disabled = !any;
            sendEl.showModal();
        });
    }

    // A file added or removed has already ended an approval or a round with
    // the client on the server. The column says so at once.
    document.body.addEventListener('htmx:afterSwap', function (event) {
        var section = event.target.closest && event.target.closest('.cr-version');
        if (!section) return;
        var strip = section.querySelector('.cr-review');
        var chip = section.querySelector('.cr-version-head .cr-chip');
        var was = section.dataset.status;
        if (was === 'in_review' || was === 'approved') {
            section.dataset.status = 'draft';
            if (chip) { chip.textContent = 'Draft'; chip.className = 'cr-chip'; }
            if (strip) strip.textContent = 'The files changed, so this is a draft again and must be sent to the client anew.';
        } else if (strip && was === 'draft') {
            strip.textContent = whyNot(section) ? 'Not ready to send: it ' + whyNot(section) + '.' : 'Not sent to the client yet.';
        }
    });

    // The same file chosen twice in a row would not report a change.
    document.body.addEventListener('htmx:afterRequest', function (event) {
        if (event.target && event.target.matches && event.target.matches('.cr-file')) event.target.value = '';
    });
})();
