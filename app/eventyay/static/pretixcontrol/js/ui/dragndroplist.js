/* global Sortable */
/*
 * Drag-and-drop reordering for control pages, using the shared six-dot handle
 * (common/includes/drag_handle.html) and Sortable.js.
 *
 * Persisted lists
 *   <tbody data-dnd-url="…" [data-dnd-group="…"]> containing <tr data-dnd-id="…"> rows.
 *   After every drop or keyboard move, the ids of all lists sharing the same URL and group are
 *   POSTed as JSON ({"ids": [...]}). Lists of different groups never exchange rows, and a list
 *   only saves the ids of its own group (e.g. one group per product category).
 *   Saves are serialized: while a request is in flight, further moves are coalesced into one
 *   follow-up request carrying the latest order. If a save fails, every list of the group is
 *   restored to the last order the server confirmed and an error message is shown.
 *
 * Form sets
 *   <div data-formset-body data-dnd-formset> containing [data-formset-form] children.
 *   Moves rewrite the Django formset ORDER inputs (1-based, in DOM order); the order is saved
 *   together with the surrounding form.
 *
 * Keyboard: focus a handle and press ArrowUp/ArrowDown to move by one, Home/End to move to the
 * start/end. Every move is announced through a polite live region.
 */
(function () {
    'use strict'

    const HANDLE = '.dragsort-handle'
    const LIST = '[data-dnd-url]'
    const ROW = '[data-dnd-id]'
    const FORMSET = '[data-dnd-formset]'
    const FORMSET_ROW = '[data-formset-form]'
    const CSRF_COOKIE_NAMES = ['eventyay_csrftoken', 'csrftoken', 'pretix_csrftoken']
    const SAVE_TIMEOUT_MS = 30000

    const translate = (text) => (typeof window.gettext === 'function' ? window.gettext(text) : text)
    const format = (text, values) => text.replace(/%\((\w+)\)s/g, (_, key) => String(values[key]))

    function getCsrfToken() {
        const cookies = `; ${document.cookie || ''}`
        for (const name of CSRF_COOKIE_NAMES) {
            const parts = cookies.split(`; ${name}=`)
            if (parts.length === 2) {
                return decodeURIComponent(parts.pop().split(';').shift())
            }
        }
        const input = document.querySelector('input[name="csrfmiddlewaretoken"]')
        return input ? input.value : ''
    }

    let liveRegion = null
    function announce(message) {
        if (!liveRegion) {
            liveRegion = document.createElement('div')
            liveRegion.className = 'sr-only'
            liveRegion.setAttribute('role', 'status')
            liveRegion.setAttribute('aria-live', 'polite')
            document.body.appendChild(liveRegion)
        }
        liveRegion.textContent = message
    }

    function childRows(container, selector) {
        return Array.from(container.querySelectorAll(selector)).filter((el) => el.parentElement === container)
    }

    /* Rows the user can see: formset rows marked for deletion are hidden but stay in the DOM. */
    function visibleRows(container, selector) {
        return childRows(container, selector).filter((el) => !el.hasAttribute('data-formset-form-deleted'))
    }

    function announcePosition(container, selector, row) {
        const rows = visibleRows(container, selector)
        announce(format(translate('Moved to position %(position)s of %(count)s.'), {
            position: rows.indexOf(row) + 1,
            count: rows.length,
        }))
    }

    /* Put the rows back in the given order, in the slots the rows currently occupy. */
    function restoreRows(container, selector, order) {
        const current = childRows(container, selector)
        if (!order.length || !current.length) return
        if (current[0] !== order[0]) current[0].insertAdjacentElement('beforebegin', order[0])
        for (let i = 1; i < order.length; i++) {
            order[i - 1].insertAdjacentElement('afterend', order[i])
        }
    }

    /* Move a row with the keyboard. Returns true if the row moved. */
    function keyboardMove(event, container, selector) {
        if (!['ArrowUp', 'ArrowDown', 'Home', 'End'].includes(event.key)) return false
        const handle = event.target.closest(HANDLE)
        if (!handle) return false
        const row = handle.closest(selector)
        if (!row || row.parentElement !== container) return false
        event.preventDefault()
        const rows = visibleRows(container, selector)
        const index = rows.indexOf(row)
        let target = null
        let where = 'beforebegin'
        if (event.key === 'ArrowUp' && index > 0) target = rows[index - 1]
        if (event.key === 'ArrowDown' && index < rows.length - 1) {
            target = rows[index + 1]
            where = 'afterend'
        }
        if (event.key === 'Home' && index > 0) target = rows[0]
        if (event.key === 'End' && index < rows.length - 1) {
            target = rows[rows.length - 1]
            where = 'afterend'
        }
        if (!target) return false
        target.insertAdjacentElement(where, row)
        handle.focus()
        announcePosition(container, selector, row)
        return true
    }

    /* Sortable makes the row draggable. A natively draggable handle would drag only the icon. */
    function disableNativeHandleDrag(event) {
        const handle = event.target && event.target.closest ? event.target.closest(HANDLE) : null
        if (handle && handle.closest(`${LIST}, ${FORMSET}`)) handle.draggable = false
    }

    function sortableOptions(selector, onMoved) {
        return {
            handle: HANDLE,
            draggable: selector,
            animation: 150,
            ghostClass: 'dnd-ghost',
            chosenClass: 'dnd-chosen',
            dragClass: 'dnd-drag',
            onUpdate: (evt) => onMoved(evt.item),
        }
    }

    class OrderGroup {
        constructor(url) {
            this.url = url
            this.lists = []
            this.confirmed = null
            this.inFlight = null
            this.dirty = false
            this.errorBox = null
        }

        snapshot() {
            return this.lists.map((list) => childRows(list, ROW))
        }

        requestSave() {
            if (this.inFlight) {
                this.dirty = true
                return this.inFlight
            }
            this.inFlight = this.send().finally(() => {
                this.inFlight = null
                if (this.dirty) {
                    this.dirty = false
                    this.requestSave()
                }
            })
            return this.inFlight
        }

        async send() {
            const sent = this.snapshot()
            const ids = sent.flat().map((row) => row.dataset.dndId)
            try {
                const options = {
                    method: 'POST',
                    credentials: 'same-origin',
                    headers: {
                        'Content-Type': 'application/json',
                        'X-CSRFToken': getCsrfToken(),
                        'X-Requested-With': 'XMLHttpRequest',
                    },
                    body: JSON.stringify({ ids }),
                    redirect: 'error',
                }
                if (typeof AbortSignal !== 'undefined' && typeof AbortSignal.timeout === 'function') {
                    options.signal = AbortSignal.timeout(SAVE_TIMEOUT_MS)
                }
                const response = await fetch(this.url, options)
                let data = null
                if ((response.headers.get('content-type') || '').includes('application/json')) {
                    data = await response.json()
                }
                if (!response.ok || (data && data.ok === false)) {
                    throw new Error((data && data.error) || `HTTP ${response.status}`)
                }
                this.confirmed = sent
                this.clearError()
            } catch (error) {
                console.error('Could not save the new order', error)
                // Later moves were made on top of the failed one: drop them as well.
                this.dirty = false
                this.lists.forEach((list, i) => restoreRows(list, ROW, this.confirmed[i]))
                this.showError()
            }
        }

        showError() {
            const message = translate('The new order could not be saved. The previous order has been restored. Please try again.')
            if (!this.errorBox) {
                const anchor = this.lists[0].closest('table') || this.lists[0]
                this.errorBox = document.createElement('div')
                this.errorBox.className = 'alert alert-danger dnd-save-error'
                this.errorBox.setAttribute('role', 'alert')
                anchor.insertAdjacentElement('beforebegin', this.errorBox)
            }
            this.errorBox.textContent = message
        }

        clearError() {
            if (this.errorBox) {
                this.errorBox.remove()
                this.errorBox = null
            }
        }
    }

    function initOrderLists(root) {
        const groups = new Map()
        for (const list of root.querySelectorAll(LIST)) {
            const key = `${list.dataset.dndUrl}\u0000${list.dataset.dndGroup || ''}`
            if (!groups.has(key)) groups.set(key, new OrderGroup(list.dataset.dndUrl))
            const group = groups.get(key)
            group.lists.push(list)
            for (const handle of list.querySelectorAll(HANDLE)) handle.draggable = false

            Sortable.create(list, sortableOptions(ROW, (row) => {
                announcePosition(list, ROW, row)
                group.requestSave()
            }))
            list.addEventListener('keydown', (event) => {
                if (keyboardMove(event, list, ROW)) group.requestSave()
            })
        }
        for (const group of groups.values()) group.confirmed = group.snapshot()
        return groups
    }

    function renumberFormset(body) {
        childRows(body, FORMSET_ROW).forEach((form, index) => {
            const order = form.querySelector('input[name$="-ORDER"]')
            if (order) order.value = String(index + 1)
        })
    }

    function initFormsets(root) {
        for (const body of root.querySelectorAll(FORMSET)) {
            Sortable.create(body, sortableOptions(FORMSET_ROW, (row) => {
                renumberFormset(body)
                announcePosition(body, FORMSET_ROW, row)
            }))
            body.addEventListener('keydown', (event) => {
                if (keyboardMove(event, body, FORMSET_ROW)) renumberFormset(body)
            })
        }
    }

    function init() {
        // django-compressor strips module deferral in production, so query only after DOM is ready.
        document.addEventListener('mousedown', disableNativeHandleDrag, true)
        document.addEventListener('pointerdown', disableNativeHandleDrag, true)
        document.addEventListener('touchstart', disableNativeHandleDrag, { capture: true, passive: true })
        initOrderLists(document)
        initFormsets(document)
    }

    window.eventyayDragAndDrop = { initOrderLists, initFormsets, renumberFormset, restoreRows, getCsrfToken }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init)
    } else {
        init()
    }
})()
