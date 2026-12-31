#!/bin/bash

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" >/dev/null 2>&1 && pwd)"

source "${DIR}"/env/bin/activate
cd "${DIR}" || exit 1
export FLASK_APP=bmrbdep
export FLASK_DEBUG=1
flask run --host=127.0.0.1 --port 9000
