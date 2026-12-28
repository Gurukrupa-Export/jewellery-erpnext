#!/bin/bash
# Fast path: turns the bench restored from the base branch's snapshot (.github/workflows/ci-snapshot.yml)
# into this run's test site. The snapshot holds every app installed and migrated, with the same
# fixtures this run would load (the cache key includes their hash), so only this branch's own
# code has to be put in and migrated.
#
# Any failure here makes .github/actions/setup fall back to the full install.
#
# Usage: restore_snapshot.sh <prepared fixtures dir>
set -euo pipefail

FIXTURES=$1
cd ~/frappe-bench

# mariadb-client 11.x requires verified TLS by default; the CI mariadb:10.6 service uses a
# self-signed cert (same setting install.sh writes).
printf '[client]\nskip-ssl\n' > ~/.my.cnf

echo "::group::Put this branch's jewellery_erpnext in place"
rm -rf apps/jewellery_erpnext
git clone --quiet --depth 1 "file://$GITHUB_WORKSPACE" apps/jewellery_erpnext
uv pip install --quiet -e apps/jewellery_erpnext --python env/bin/python
rm -rf apps/jewellery_erpnext/jewellery_erpnext/fixtures
cp -r "$FIXTURES" apps/jewellery_erpnext/jewellery_erpnext/fixtures
echo "::endgroup::"

echo "::group::Restore the snapshot database"
read -r DB_NAME DB_USER DB_PASSWORD < <(python3 - <<'PY'
import json
conf = json.load(open("sites/test_site/site_config.json"))
print(conf["db_name"], conf.get("db_user") or conf["db_name"], conf["db_password"])
PY
)
MYSQL=(mariadb --protocol=TCP -h 127.0.0.1 -P 3306 -u root -ptravis)
"${MYSQL[@]}" -e "
	CREATE DATABASE \`$DB_NAME\` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
	CREATE USER IF NOT EXISTS '$DB_USER'@'%' IDENTIFIED BY '$DB_PASSWORD';
	GRANT ALL PRIVILEGES ON \`$DB_NAME\`.* TO '$DB_USER'@'%';
	FLUSH PRIVILEGES;"
"${MYSQL[@]}" "$DB_NAME" < snapshot/database.sql
echo "::endgroup::"

echo "::group::Migrate"
# A fresh install marks every patch completed without running it; do the same for patches this
# branch adds, so both paths behave alike.
bench --site test_site execute frappe.installer.set_all_patches_as_completed --args "['jewellery_erpnext']"

# The snapshot database already holds exactly these fixtures, and re-importing them is ~6 min of
# re-saving ~4,900 unchanged records. Hide them from this migrate only; it still syncs this
# branch's DocTypes and runs every after_migrate hook.
APP=apps/jewellery_erpnext/jewellery_erpnext
mv "$APP/fixtures" "$APP/fixtures_in_snapshot"
PYTHONUNBUFFERED=1 bench --site test_site migrate
mv "$APP/fixtures_in_snapshot" "$APP/fixtures"
echo "::endgroup::"
