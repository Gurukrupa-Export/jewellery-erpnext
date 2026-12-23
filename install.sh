#!/bin/bash
set -e

cd ~ || exit

echo "::group::Install Bench"
pip install --upgrade pip
pip install uv frappe-bench
echo "::endgroup::"

echo "::group::Init Bench"
# Pinned one release back: v16.68.0 made Tag.color a standard field, and helpdesk main
# still adds it as a custom field, so `install-app helpdesk` fails with
# "A field with the name color already exists in Tag". Return to version-16 once
# helpdesk main drops its Tag custom fields (helpdesk develop already has).
bench init frappe-bench \
    --frappe-branch v16.67.1 \
    --skip-assets \
    --python "$(which python)"

cd frappe-bench || exit
echo "::endgroup::"

echo "::group::Get Apps"

bench get-app erpnext --branch version-16
bench get-app hrms --branch version-16
bench get-app payments --branch version-16
bench get-app lending --branch version-16-beta
bench get-app wiki --branch version-3
bench get-app helpdesk --branch main --skip-assets
bench get-app telephony --branch develop

bench get-app https://github.com/resilient-tech/india-compliance.git --branch version-16
bench get-app https://github.com/Gurukrupa-Export/gke_customization.git --branch kggk_uat
bench get-app https://github.com/Gurukrupa-Export/gurukrupa_biometric.git --branch master
bench get-app https://github.com/Gurukrupa-Export/gurukrupa_customizations.git --branch main

echo "::endgroup::"

echo "::group::Install PR Branch App"
bench get-app file://$GITHUB_WORKSPACE
echo "::endgroup::"

echo "::group::Verify Apps"
bench list-apps
ls -la apps/
echo "::endgroup::"

echo "::group::Configure Redis"

bench set-config -g redis_cache redis://127.0.0.1:6379
bench set-config -g redis_queue redis://127.0.0.1:6379
bench set-config -g redis_socketio redis://127.0.0.1:6379

echo "::endgroup::"

echo "::group::Create Site"

# mariadb-client 11.x (Ubuntu 26.04) requires verified TLS by default; the CI
# mariadb:10.6 service uses a self-signed cert, so the restore step fails.
printf '[client]\nskip-ssl\n' > ~/.my.cnf

bench new-site test_site \
    --admin-password admin \
    --db-root-password travis \
    --mariadb-root-username root \
    --mariadb-user-host-login-scope='%'

echo "::endgroup::"

echo "::group::Enable Server Scripts"

bench set-config -g server_script_enabled true
bench --site test_site set-config server_script_enabled 1

echo "::endgroup::"

echo "::group::Copying fixtures from git_action_v16..."
echo "Workspace = $GITHUB_WORKSPACE"
ls -la "$GITHUB_WORKSPACE/fixture_source"

ls -la "$GITHUB_WORKSPACE/fixture_source/jewellery_erpnext"

find "$GITHUB_WORKSPACE/fixture_source" -type d -name fixtures

cp -rf \
"$GITHUB_WORKSPACE/fixture_source/jewellery_erpnext/fixtures/"* \
"$HOME/frappe-bench/apps/jewellery_erpnext/jewellery_erpnext/fixtures/"

# git_action_v16 can still carry a Custom Field this branch has made a standard field (e.g.
# Manufacturing Plan estimated_delivery_date); Frappe refuses to insert it and the install
# stops. Drop those, and the field_order setters of the same DocTypes, from the copy.
python3 - "$HOME/frappe-bench/apps/jewellery_erpnext/jewellery_erpnext" <<'PY'
import glob, json, os, sys

app = sys.argv[1]
standard = {}
for path in glob.glob(os.path.join(app, "**", "doctype", "*", "*.json"), recursive=True):
	try:
		doc = json.load(open(path))
	except Exception:
		continue
	if isinstance(doc, dict) and doc.get("doctype") == "DocType":
		standard[doc["name"]] = {f.get("fieldname") for f in doc.get("fields", [])}

cf_path = os.path.join(app, "fixtures", "custom_field.json")
ps_path = os.path.join(app, "fixtures", "property_setter.json")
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
echo "::endgroup::"

echo "::group::Install Apps"

echo "Disabling gke_customization fixtures..."

mv \
    apps/gke_customization/gke_customization/fixtures \
    apps/gke_customization/gke_customization/fixtures_disabled

# Frappe version-16 gave the Tag DocType a native "color" field (2026-12-16), while helpdesk
# `main` still adds its own Custom Field "color" to Tag, so `install-app helpdesk` stops with
# "A field with the name color already exists in Tag". Drop helpdesk's copy when Frappe already
# has the field; on a Frappe without it the helpdesk field is left alone.
python3 - <<'PY'
import json
import re

tag_json = "apps/frappe/frappe/desk/doctype/tag/tag.json"
install_py = "apps/helpdesk/helpdesk/setup/install.py"

native = any(f.get("fieldname") == "color" for f in json.load(open(tag_json)).get("fields", []))
src = open(install_py).read()
pattern = re.compile(r'\n[ \t]*\{\s*"fieldname": "color",.*?"insert_after": "app",\s*\},', re.S)
if native and pattern.search(src):
    open(install_py, "w").write(pattern.sub("", src, count=1))
    print("Removed helpdesk's Tag 'color' Custom Field: Frappe's Tag already has it")
else:
    print("helpdesk Tag 'color' Custom Field left as is (native=%s)" % native)
PY

bench --site test_site install-app erpnext
bench --site test_site install-app hrms
bench --site test_site install-app payments
bench --site test_site install-app india_compliance
bench --site test_site install-app lending
bench --site test_site install-app wiki
bench --site test_site install-app telephony
bench --site test_site install-app helpdesk

bench --site test_site install-app jewellery_erpnext
bench --site test_site install-app gke_customization
bench --site test_site install-app gurukrupa_biometric
bench --site test_site install-app gurukrupa_customizations

echo "::endgroup::"
