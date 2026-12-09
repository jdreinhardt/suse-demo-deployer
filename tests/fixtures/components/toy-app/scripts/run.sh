#!/bin/sh
# Records each run in $TOY_RECORD and fails while $TOY_FAIL names a file that exists.
set -eu
[ -n "${TOY_RECORD:-}" ] && echo "$SUSE_DEMO_COMPONENT.$SUSE_DEMO_STAGE $*" >> "$TOY_RECORD"
if [ -n "${TOY_FAIL:-}" ] && [ -e "$TOY_FAIL" ]; then
  echo "toy failure requested" >&2
  exit 3
fi
[ "${1:-}" = cleanup ] && exit 0
python="$(command -v python3)"
cat > "$SUSE_DEMO_OUTPUTS" <<JSON
{"seen": "$1",
 "inventory_yaml": "all:\n  hosts:\n    toy:\n      ansible_connection: local\n      ansible_python_interpreter: $python\n      private_ip: 127.0.0.1\n"}
JSON
