#!/bin/bash
set -e

cd ~ || exit

echo "::group::Install Bench"
pip install --upgrade pip
pip install uv frappe-bench
echo "::endgroup::"

echo "::group::Init Bench"
bench init frappe-bench \
    --frappe-branch version-16 \
    --skip-assets \
    --python "$(which python)"

cd frappe-bench || exit
echo "::endgroup::"

echo "::group::Get Apps"

bench get-app erpnext --branch version-16
bench get-app hrms --branch version-16
bench get-app lending --branch version-16-beta

bench get-app https://github.com/resilient-tech/india-compliance.git --branch version-16
bench get-app https://github.com/Gurukrupa-Export/gke_customization.git --branch kggk_prod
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
#
# It can also carry Custom Fields on DocTypes of apps CI does not install (e.g. GoCardless
# Mandate from payments). Frappe's fixture sync catches the DoesNotExistError and silently
# skips the REST of custom_field.json, so every later field (Warehouse department/employee…)
# goes missing and setup fails much later. Drop rows whose DocType is not on this bench.
python3 - "$HOME/frappe-bench/apps/jewellery_erpnext/jewellery_erpnext" "$HOME/frappe-bench/apps" <<'PY'
import glob, json, os, sys

app, bench_apps = sys.argv[1], sys.argv[2]


def doctypes_under(root):
	found = {}
	for path in glob.glob(os.path.join(root, "**", "doctype", "*", "*.json"), recursive=True):
		try:
			doc = json.load(open(path))
		except Exception:
			continue
		if isinstance(doc, dict) and doc.get("doctype") == "DocType":
			found[doc["name"]] = {f.get("fieldname") for f in doc.get("fields", [])}
	return found


standard = doctypes_under(app)
on_bench = set(doctypes_under(bench_apps))
dt_fixture = os.path.join(app, "fixtures", "doctype.json")
if os.path.exists(dt_fixture):
	on_bench |= {d.get("name") for d in json.load(open(dt_fixture))}

cf_path = os.path.join(app, "fixtures", "custom_field.json")
ps_path = os.path.join(app, "fixtures", "property_setter.json")
moved = set()
if os.path.exists(cf_path):
	fields = json.load(open(cf_path))
	keep = []
	for f in fields:
		if f.get("dt") not in on_bench:
			print(f"Skipping fixture Custom Field {f['name']}: DocType {f.get('dt')} is not on this bench")
		elif f.get("fieldname") in standard.get(f.get("dt"), ()):
			moved.add(f["dt"])
			print(f"Skipping fixture Custom Field {f['name']}: now a standard field")
		else:
			keep.append(f)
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

bench --site test_site install-app erpnext
bench --site test_site install-app hrms
bench --site test_site install-app india_compliance
bench --site test_site install-app lending

bench --site test_site install-app jewellery_erpnext
bench --site test_site install-app gke_customization
bench --site test_site install-app gurukrupa_biometric
bench --site test_site install-app gurukrupa_customizations

echo "::endgroup::"
