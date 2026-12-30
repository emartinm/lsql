#!/bin/bash
# Runs DES inside a bubblewrap sandbox: no network, no access to the files of the judge and
# limited memory and CPU. It behaves like des_start (input from stdin), so it is enough to set
#   DES_BIN=<base>/app/deploy/des_sandbox.sh
# DES must be in <base>/des, or in the directory given in DES_DIR. Needs the package bubblewrap.
#
# To check that it works on a server, with the user of the judge:
#   sudo -u <user> <base>/app/deploy/des_sandbox.sh --check
set -euo pipefail

APP=$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)
DES_DIR=${DES_DIR:-$APP/../des}
MAX_MEMORY=2000000000 # Bytes
MAX_CPU=30            # Seconds, in case the timeout of the judge (DES_TIMEOUT) does not stop DES

SANDBOX=(
    bwrap --unshare-all --die-with-parent --new-session --cap-drop ALL
    --clearenv --setenv LD_LIBRARY_PATH /des/lib --setenv LANG C.UTF-8 --setenv PATH /usr/bin
    --ro-bind /usr /usr --symlink usr/lib /lib --symlink usr/lib64 /lib64
    --ro-bind /etc/ld.so.cache /etc/ld.so.cache
    --ro-bind "$DES_DIR" /des
    --ro-bind "$APP/lsql/des.cnf" /work/des.cnf # DES reads it from the current directory
    --proc /proc --dev /dev --tmpfs /tmp --chdir /work
    prlimit "--as=$MAX_MEMORY" "--cpu=$MAX_CPU" --core=0
)

if [ "${1:-}" != "--check" ]; then
    exec "${SANDBOX[@]}" /des/des_start
fi

FAILED=0
result() { # result <description> <0 if it is correct>
    if [ "$2" = 0 ]; then echo "OK     $1"; else echo "FALLO  $1"; FAILED=1; fi
}

if ! ERROR=$("${SANDBOX[@]}" true 2>&1); then
    echo "FALLO  bubblewrap no puede crear el sandbox: usuario $(id -un), DES en $DES_DIR: $ERROR"
    exit 1
fi
result "bubblewrap crea el sandbox con el usuario $(id -un)" 0

OUTPUT=$(timeout 10 "$0" 2>&1 <<'SQL' || true
/tapi /version
/tapi CREATE TABLE t (n INT)
/tapi /mparse
SELECT n FROM t WHERE 1=1
$eot
SQL
)
[[ $OUTPUT == *"Tautological condition"* ]] && R=0 || R=1
result "DES analiza una consulta: $(grep -a "^DES version" <<<"$OUTPUT" || echo "versión desconocida")" $R
[ $R = 0 ] || echo "$OUTPUT" | tail -n 5

VISIBLE=$("${SANDBOX[@]}" ls / | tr '\n' ' ')
[ "$VISIBLE" = "des dev etc lib lib64 proc tmp usr work " ] && R=0 || R=1
result "Solo ve DES y el sistema: $VISIBLE" $R

INTERFACES=$("${SANDBOX[@]}" cat /proc/net/dev | tail -n +3 | cut -d: -f1 | tr -d ' ' | tr '\n' ' ')
[ "$INTERFACES" = "lo " ] && R=0 || R=1
result "Sin red: interfaces $INTERFACES" $R

R=0
for DIR in /des /usr; do # Tries to write: "test -w" only considers the permissions in some systems
    ! "${SANDBOX[@]}" touch "$DIR/des_sandbox_check" 2>/dev/null || R=1
done
result "No puede escribir en DES ni en el sistema" $R

exit $FAILED
