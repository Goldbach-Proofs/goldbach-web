#!/bin/sh
set -eu
export PUBLIC_ORIGIN=https://www.goldbach.tech
cd "$(dirname "$0")/.."
python3 -m compileall -q deploy tools ops
python3 tools/build_assets.py --check
for script in deploy/*.js deploy/src/js/*.mjs; do node --check "$script"; done
node --test deploy/tests/theme.test.cjs deploy/tests/task-detail.test.cjs deploy/tests/site-modules.test.mjs deploy/tests/research-map.test.cjs deploy/tests/share-card.test.cjs
python3 -m unittest discover -s tests
python3 -m unittest deploy.test_proofmesh_distributions deploy.test_desk deploy.test_github_identity deploy.test_task_listing deploy.test_qr deploy.test_presence deploy.test_review_tool deploy.test_share_card deploy.test_zhihu deploy.test_rankings deploy.test_credit_points deploy.test_agent_attribution deploy.test_donations
