#!/bin/bash
# Dumps the freshly installed and migrated test site into the bench, so the whole bench can be
# saved to the Actions cache as one snapshot (.github/workflows/ci-snapshot.yml). Runs before
# create_test_data: every PR creates its test data from its own code.
set -euo pipefail

cd ~/frappe-bench
DB_NAME=$(python3 -c 'import json; print(json.load(open("sites/test_site/site_config.json"))["db_name"])')

mkdir -p snapshot
# Plain SQL: the cache compresses it with zstd, which does better than a gzip inside it.
mariadb-dump --protocol=TCP -h 127.0.0.1 -P 3306 -u root -ptravis \
	--single-transaction --quick --routines --triggers --events \
	"$DB_NAME" > snapshot/database.sql

rm -rf logs/*.log
echo "Snapshot sizes (before compression):"
du -sh env apps sites snapshot . || true
