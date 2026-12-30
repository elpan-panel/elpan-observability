#!/bin/sh

# This file is part of Elpan software.
#
# (c) PT Elpan Solusi Digital <https://elpan.io>
#
# For the full copyright and license information, please view the LICENSE file
# that was distributed with this source code.

# tests/satellite-smoke.sh [ca-bundle]: the satellite protocol end to end on
# the central box, through the public endpoint (tests/satellite_smoke.py says
# what is checked). Runs in the tools container; registers, approves and
# revokes a throwaway satellite, and deletes its series afterwards.
set -eu

cd "$(dirname "$0")/.."
ca=${1:-}
domain=$(sed -n 's/^DOMAIN=//p' .env | tail -n1)
mount=
if [ -n "$ca" ]; then
    mount="-v $(realpath "$ca"):/tmp/ca.pem:ro"
    ca=/tmp/ca.pem
fi
# shellcheck disable=SC2086
exec ./obsctl compose --profile tools run --rm --no-deps -T --user "$(stat -c %u:%g .)" $mount \
    -e DOMAIN="$domain" -e PYTHONPATH=/opt/obstools \
    tools python3 /work/tests/satellite_smoke.py "https://$domain" $ca
