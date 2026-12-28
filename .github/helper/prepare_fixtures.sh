#!/bin/bash
# Builds the exact fixtures directory the CI site gets: this branch's own fixtures, overlaid with
# the ones from the git_action_v16 branch, minus any Custom Field this branch has since made a
# standard field.
#
# The snapshot cache key (.github/actions/setup) hashes this directory, and both setup paths
# install it, so what the key describes and what the site holds cannot drift apart.
#
# Usage: prepare_fixtures.sh <app repo checkout> <git_action_v16 checkout> <output dir>
set -euo pipefail

APP_REPO=$1
FIXTURE_REPO=$2
OUT=$3
PKG="$APP_REPO/jewellery_erpnext"

rm -rf "$OUT"
mkdir -p "$OUT"
if [ -d "$PKG/fixtures" ]; then
	cp -r "$PKG/fixtures/." "$OUT/"
fi
cp -rf "$FIXTURE_REPO/jewellery_erpnext/fixtures/"* "$OUT/"

# git_action_v16 can still carry a Custom Field this branch has made a standard field (e.g.
# Manufacturing Plan estimated_delivery_date); Frappe refuses to insert it and the install
# stops. Drop those, and the field_order setters of the same DocTypes, from the copy.
python3 - "$PKG" "$OUT" <<'PY'
import glob, json, os, sys

app, out = sys.argv[1], sys.argv[2]
standard = {}
for path in glob.glob(os.path.join(app, "**", "doctype", "*", "*.json"), recursive=True):
	try:
		doc = json.load(open(path))
	except Exception:
		continue
	if isinstance(doc, dict) and doc.get("doctype") == "DocType":
		standard[doc["name"]] = {f.get("fieldname") for f in doc.get("fields", [])}

cf_path = os.path.join(out, "custom_field.json")
ps_path = os.path.join(out, "property_setter.json")
moved = set()
if os.path.exists(cf_path):
	fields = json.load(open(cf_path))
	keep = [f for f in fields if f.get("fieldname") not in standard.get(f.get("dt"), ())]
	for f in fields:
		if f not in keep:
			moved.add(f["dt"])
			print(f"Skipping fixture Custom Field {f['name']}: now a standard field")
	json.dump(keep, open(cf_path, "w"), indent=4, ensure_ascii=False)
if moved and os.path.exists(ps_path):
	setters = json.load(open(ps_path))
	keep = [
		s for s in setters
		if not (s.get("doc_type") in moved and s.get("property") == "field_order")
	]
	json.dump(keep, open(ps_path, "w"), indent=1, sort_keys=True, ensure_ascii=False)
PY

ls -la "$OUT"
