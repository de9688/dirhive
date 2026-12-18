#!/bin/sh
# SPDX-License-Identifier: AGPL-3.0-only
# Bring the database up to date before the web server starts (only "serve" does this, so
# the API and the worker never migrate at the same time), then run the dirhive command.
set -e
if [ "$1" = "serve" ] && [ "${DIRHIVE_AUTO_MIGRATE:-1}" != "0" ]; then
  dirhive migrate
fi
exec dirhive "$@"
