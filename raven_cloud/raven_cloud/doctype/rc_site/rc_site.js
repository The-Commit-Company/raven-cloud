// Copyright (c) 2025, The Commit Company (Algocode Technologies Private Limited) and contributors
// For license information, please see license.txt

frappe.ui.form.on("RC Site", {
	refresh(frm) {
		if (!frm.doc.frappe_cloud_team || !frappe.user.has_role("System Manager")) {
			return;
		}

		frm.add_custom_button(__("Disable Frappe Cloud Team"), () => {
			frappe.confirm(
				__("Every site of this Frappe Cloud team stops sending push notifications. Continue?"),
				() =>
					frm.call("disable_frappe_cloud_team").then(() => {
						frappe.show_alert({ message: __("Team disabled"), indicator: "red" });
						frm.reload_doc();
					})
			);
		});
	},
});
