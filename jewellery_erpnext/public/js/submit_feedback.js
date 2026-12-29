// Submit / Cancel feedback for every desk form (MAT-STE-130230, kggk-prod, 21 Dec 2026).
//
// A large submit can take one to two minutes. The desk showed only a dark "Submitting"
// screen, so users thought it had hung and tried again; when the request timed out or the
// connection dropped, the screen simply cleared with no message at all. This script:
//
// 1. writes a running timer, and the server's progress text, into that frozen screen
//    (frappe's #freeze sits above dialogs, so a progress dialog would be hidden behind it).
//    The server side is doc_events/submit_progress.py ("jewellery_submit_progress").
// 2. when the Submit / Cancel request ends with no answer (connection dropped, gateway or
//    timeout error), says so and offers to reload the document before anything is retried.
(function () {
	if (window.jewellery_submit_feedback_bound) return;
	window.jewellery_submit_feedback_bound = true;

	const EVENT = "jewellery_submit_progress";
	const SAVEDOCS = "frappe.desk.form.save.savedocs";
	const CANCEL = "frappe.desk.form.save.cancel";
	// Request failures that carry no message from the server.
	const SILENT_FAILURES = [0, 502, 503, 504, 524];
	// After this many seconds the screen also asks the user not to click again.
	const PATIENCE_AFTER = 10;

	let active = null;

	function parse_request(settings) {
		const url = settings.url || "";
		let cmd = null;
		if (url.endsWith(SAVEDOCS)) cmd = SAVEDOCS;
		else if (url.endsWith(CANCEL)) cmd = CANCEL;
		if (!cmd || typeof settings.data !== "string") return null;

		const params = new URLSearchParams(settings.data);
		if (cmd === CANCEL) {
			const doctype = params.get("doctype");
			const name = params.get("name");
			return doctype && name ? { label: __("Cancelling"), doctype, name } : null;
		}
		if (params.get("action") !== "Submit") return null;
		let doc = null;
		try {
			doc = JSON.parse(params.get("doc") || "null");
		} catch (e) {
			return null;
		}
		if (!doc || !doc.doctype) return null;
		return { label: __("Submitting"), doctype: doc.doctype, name: doc.name };
	}

	function seconds() {
		return Math.round((Date.now() - active.started) / 1000);
	}

	function paint() {
		if (!active) return;
		const $lead = $("#freeze .freeze-message .lead");
		if (!$lead.length) return;
		const s = seconds();
		let text = active.message || `${active.label} ${active.name || ""}…`;
		if (active.percent) text += ` (${active.percent}%)`;
		let html = `${frappe.utils.escape_html(text)}<br><small>${__("{0} s", [s])}`;
		if (s >= PATIENCE_AFTER) {
			html += ` · ${__("Still working. Please don't close this page or click again.")}`;
		}
		$lead.html(html + "</small>");
	}

	function stop(xhr) {
		if (!active || active.xhr !== xhr) return null;
		clearInterval(active.timer);
		const done = active;
		active = null;
		return done;
	}

	$(document).on("ajaxSend", (e, xhr, settings) => {
		const req = parse_request(settings);
		if (!req) return;
		if (active) clearInterval(active.timer);
		active = Object.assign(req, { xhr, started: Date.now(), message: null, percent: null });
		active.timer = setInterval(paint, 1000);
	});

	$(document).on("ajaxComplete", (e, xhr) => {
		stop(xhr);
	});

	$(document).on("ajaxError", (e, xhr, settings, error) => {
		const req = stop(xhr) || parse_request(settings);
		if (!req || error === "abort" || !SILENT_FAILURES.includes(xhr.status)) return;
		const waited = req.started ? Math.round((Date.now() - req.started) / 1000) : null;
		// Let frappe finish its own clean-up (unfreeze, its own message) first.
		setTimeout(() => {
			frappe.msgprint({
				title: __("No answer from the server"),
				indicator: "orange",
				message:
					__("The server did not answer the {0} of {1} {2}{3}.", [
						req.label === __("Cancelling") ? __("cancel") : __("submit"),
						__(req.doctype),
						frappe.utils.escape_html(req.name || ""),
						waited ? " " + __("after {0} s", [waited]) : "",
					]) +
					"<br>" +
					__(
						"It may have gone through, or been rolled back. Reload the document to see its status before trying again."
					),
				primary_action: {
					label: __("Reload"),
					action() {
						const frm = window.cur_frm;
						if (frm && frm.doctype === req.doctype && frm.docname === req.name) {
							frappe.hide_msgprint();
							frm.reload_doc();
						} else {
							window.location.reload();
						}
					},
				},
			});
		}, 0);
	});

	// The realtime socket is created when the desk starts, after this file has run, and
	// frappe.realtime.on drops a listener added before then: bind on app_ready.
	$(document).on("app_ready", () => {
		frappe.realtime.on(EVENT, (data) => {
			if (!active || !data || !data.message) return;
			if (data.doctype !== active.doctype || data.name !== active.name) return;
			active.message = data.message;
			active.percent = data.percent || null;
			paint();
		});
	});
})();
