/**
 * Slow network notice for Link fields, on every form and dialog.
 *
 * Frappe checks a picked Link value on the server and only then stores it in the document. On a
 * slow network the value is already on screen in that gap, so a field whose filter depends on it
 * would search with the old (or blank) value and list the wrong records.
 *
 * While a value is being checked:
 * - the user is told that the network is slow, once the check takes longer than NOTICE_AFTER;
 * - the other Link fields of the same form or dialog hold their search until the value is stored
 *   and, on a slow network, until its change handlers have run (they often set the next filter).
 */
(() => {
	const NOTICE_AFTER = 1000;
	const MAX_WAIT = 15000;
	// a change handler may be waiting for the user (a prompt), so do not hold for it for long
	const MAX_HANDLER_WAIT = 5000;

	const link = frappe.ui.form.ControlLink.prototype;
	const validate_link_and_fetch = link.validate_link_and_fetch;
	const validate_and_set_in_model = link.validate_and_set_in_model;
	const on_input = link.on_input;

	const timeout = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

	// form or dialog -> { pending: Map(control -> Promise), version }
	const scopes = new WeakMap();
	// controls whose check has outlasted NOTICE_AFTER
	const slow = new Set();
	let notice = null;

	function get_scope(control) {
		// Filters in list views have neither, and nothing there depends on another field.
		const owner = control.frm || control.layout;
		if (!owner) return null;
		if (!scopes.has(owner)) scopes.set(owner, { pending: new Map(), version: 0 });
		return scopes.get(owner);
	}

	function get_label(control) {
		return frappe.utils.escape_html(__(control.df.label || control.df.fieldname));
	}

	function refresh_notice() {
		// the close button works for both the current and the older alert markup
		notice?.find(".close").trigger("click");
		notice = null;
		if (!slow.size) return;

		const labels = [...new Set([...slow].map(get_label))].join(", ");
		notice = frappe.show_alert(
			{
				message: __("Network is slow. Please wait, {0} is still loading.", [labels]),
				indicator: "orange",
			},
			60
		);
	}

	link.validate_and_set_in_model = function (...args) {
		this.__link_check = null;
		const result = validate_and_set_in_model.apply(this, args);
		// Frappe calls this again on blur, without a new check: leave the running check alone.
		if (this.__link_check && result?.then) {
			// settles once the value is stored and its change handlers have run
			this.__link_check.handlers = result.then(
				() => {},
				() => {}
			);
		}
		return result;
	};

	link.validate_link_and_fetch = function (...args) {
		const result = validate_link_and_fetch.apply(this, args);
		const scope = get_scope(this);
		if (!scope || !result?.then) return result;

		const check = (this.__link_check = { handlers: null });
		const timer = setTimeout(() => {
			slow.add(this);
			refresh_notice();
		}, NOTICE_AFTER);

		const settled = result
			.finally(() => clearTimeout(timer))
			.then(
				() => {},
				() => {
					// Frappe leaves this flag on after a failed request, and then ignores every
					// later pick in the field.
					this.inside_change_event = false;
					frappe.show_alert({
						message: __("{0} could not be loaded. Please pick it again.", [get_label(this)]),
						indicator: "red",
					});
				}
			)
			// The value is stored in the promise callbacks that follow the reply; a timeout runs
			// after all of them.
			.then(() => timeout(0))
			.then(() => {
				if (!slow.has(this) || !check.handlers) return;
				return Promise.race([check.handlers, timeout(MAX_HANDLER_WAIT)]);
			})
			.then(() => {
				// a newer pick in the same field may have replaced this one
				if (scope.pending.get(this) !== settled) return;
				scope.pending.delete(this);
				scope.version++;
				if (slow.delete(this)) refresh_notice();
			});

		scope.pending.set(this, settled);
		return result;
	};

	async function wait_for_others(control, scope) {
		const deadline = Date.now() + MAX_WAIT;
		const others = () => [...scope.pending].filter(([other]) => other !== control);

		// a stored value can start the check of another one, so look again after each wait
		while (others().length) {
			const left = deadline - Date.now();
			if (left <= 0) return false;
			await Promise.race([Promise.all(others().map(([, settled]) => settled)), timeout(left)]);
		}
		return true;
	}

	function search(control, scope, e) {
		// Results kept from before another value was stored may belong to the old filter.
		if (scope && control.__link_scope_version !== scope.version) {
			control.__link_scope_version = scope.version;
			control.$input.cache = {};
		}
		return on_input.call(control, e);
	}

	link.on_input = function (e) {
		const scope = get_scope(this);
		const must_wait = scope && [...scope.pending.keys()].some((other) => other !== this);
		// only the latest search of a field may continue after the wait
		const request = (this.__link_search_request = (this.__link_search_request || 0) + 1);
		if (!must_wait) return search(this, scope, e);

		if (this.awesomplete) this.awesomplete.list = [];

		wait_for_others(this, scope).then((stored) => {
			if (request !== this.__link_search_request || !this.$input.is(":focus")) return;
			if (stored) {
				search(this, scope);
				return;
			}
			frappe.show_alert(
				{
					message: __("Network is too slow. Please wait, then open {0} again.", [get_label(this)]),
					indicator: "red",
				},
				10
			);
		});
	};
})();
