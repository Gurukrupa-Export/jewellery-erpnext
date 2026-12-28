#!/bin/bash
set -e

# Run by .github/actions/setup, which installs the bench CLI (pip install uv frappe-bench) and
# prepares the fixtures into $CI_FIXTURES before calling this.
: "${CI_FIXTURES:?CI_FIXTURES is not set: run this through .github/actions/setup}"

cd ~ || exit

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
bench get-app payments --branch version-16
bench get-app lending --branch version-16-beta
bench get-app wiki --branch version-3
bench get-app helpdesk --branch main
bench get-app telephony --branch develop

bench get-app https://github.com/resilient-tech/india-compliance.git --branch version-16
bench get-app https://github.com/Gurukrupa-Export/gke_customization.git --branch gurukrupa-uat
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

echo "::group::Copy prepared fixtures"
# This branch's fixtures overlaid with git_action_v16's, filtered by
# .github/helper/prepare_fixtures.sh.
rm -rf apps/jewellery_erpnext/jewellery_erpnext/fixtures
cp -r "$CI_FIXTURES" apps/jewellery_erpnext/jewellery_erpnext/fixtures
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
