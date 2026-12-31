#!/usr/bin/env bash
# Starts the whole server from its image, as a cloud would, and breaks it: does it start, does it answer, does it come back, does it end?
#
#   docker build -f docker/server.Dockerfile -t dexraflow-server . && docker/test-server.sh dexraflow-server
#   docker/test-server.sh --without-docker <python>       the same steps with plain processes and the PostgreSQL of this computer
#
# <python> needs the versions of docker/server-requirements.txt. What only Docker can show is named as SKIPPED then: the image itself, the file system that cannot be
# written to, the rights of the program, its memory, and the network without a way out.
#
# Everything in it is made up: the keys and passwords are new each time, and the names end in .invalid, which leads nowhere. HubSpot's own name is in the program, and a worker with a
# made-up key would ask the real one. So nothing leaves: with Docker the network has no way out, without it no program here can reach another computer. Both is checked first.
# There is no login service, so nobody can log in. What an admin does in the console (a policy, two connections) is stored with the server's own code instead.
# It works with bash 3.2 too, which is the one of macOS.
set -euo pipefail
exec 3>&1 4>&2           # what this script says, also when it ends in the middle of a command whose output goes into a file

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# The version that deploy uses, 17. Like the image's own base: a tag can be pointed at something else, this number cannot. 17.12-trixie of 22 December 2026, for amd64 and arm64
DATABASE_IMAGE=postgres:17.12-trixie@sha256:00bac32e99d4924150fa2a55aa5ae7ef0cea493b04f9484af55219ca20152a57
START_SECONDS=120        # until a program is healthy. The cloud gives 60 to 300
END_SECONDS=30           # after SIGTERM, when nothing is on its way. That is what a cloud gives when nothing else is said

DOCKER=yes IMAGE=dexraflow-server PYTHON=
case "${1:-}" in
  --without-docker) DOCKER=; PYTHON="${2:?"which python? It needs the versions of docker/server-requirements.txt"}" ;;
  -*) echo "usage: $0 [image] | --without-docker <python>" >&2; exit 2 ;;
  ?*) IMAGE="$1" ;;
esac

RUN="dexraflow-test-$$"                                   # the first part of each name, so that two of these can run at the same time
HERE="$(mktemp -d "${TMPDIR:-/tmp}/$RUN.XXXXXX")"         # answers and logs, and without Docker everything
LIMIT=(perl -e 'alarm shift; exec @ARGV or die' 180)      # for a command that should end by itself: one that does not is ended, and is a failure. macOS has no `timeout`
STEP="the start"
PROGRAMS="egress api worker"
SECRETS=                 # every one that is made below, with a space between. None has a space in it

step() { STEP="$1"; echo; echo "== $1"; }
good() { echo "   ok: $1"; }
only_docker() { echo "   SKIPPED, needs Docker: $1"; }
shown() { SECRETS="$SECRETS" perl -pe 'BEGIN { @all = split " ", $ENV{SECRETS} } for my $one (@all) { s/\Q$one\E/(a secret)/g }'; }       # for what others said: these secrets are worth nothing, but nobody who reads a log knows that
fail() { echo "   NOT OK: $1" | shown >&2; exit 1; }
made_up() { od -An -N16 -tx1 /dev/urandom | tr -d ' \n'; }

# ---------------------------------------------------------------- the end, in any case: the logs when it went wrong, and nothing stays
collect() {      # the log of each program, into a file
  local name
  if [ -n "$DOCKER" ]; then
    for name in database $PROGRAMS; do docker logs "$RUN-$name" > "$HERE/$name.log" 2>&1 || true; done
  fi
}
finish() {
  local code=$? name pid
  exec >&3 2>&4                                           # a function can fail while its output goes into a file, and that file is deleted below
  trap - EXIT
  set +e
  if [ "$code" -ne 0 ]; then
    collect
    echo; echo "FAILED at: $STEP" >&2
    for name in waited daily; do
      if [ -s "$HERE/$name" ]; then echo "---------------- $name"; tail -n 200 "$HERE/$name" | shown; fi
    done
    for name in staff database $PROGRAMS; do
      echo "---------------- the log of: $name"; tail -n 200 "$HERE/$name.log" 2> /dev/null | shown
    done
    if [ -n "$DOCKER" ]; then
      echo "---------------- the containers"; docker ps -a --filter "name=$RUN" --format '{{.Names}}  {{.Status}}'
    fi
  fi
  if [ -n "$DOCKER" ]; then
    for name in $(docker ps -aq --filter "label=$RUN"); do docker rm -f -v "$name"; done > /dev/null 2>&1
    docker network rm "$RUN" > /dev/null 2>&1
    for name in authority database shared private; do docker volume rm "$RUN-$name"; done > /dev/null 2>&1
  else
    for name in $PROGRAMS; do
      pid="$(cat "$HERE/$name.pid" 2> /dev/null)" && [ -n "$pid" ] && { kill -KILL "$pid"; wait "$pid"; } 2> /dev/null
    done
    [ -f "$HERE/data/postmaster.pid" ] && "$PG/pg_ctl" -D "$HERE/data" -m immediate stop > /dev/null 2>&1
  fi
  rm -rf "$HERE"
  exit "$code"
}
trap finish EXIT
trap 'exit 130' INT TERM

wait_for() {     # wait_for <seconds> <what> <command...>
  local end=$((SECONDS + $1)) what="$2"
  shift 2
  until "$@" > "$HERE/waited" 2>&1; do
    if [ "$SECONDS" -ge "$end" ]; then fail "$what: not in time"; fi
    sleep 0.5
  done
  rm "$HERE/waited"        # it is over, and says nothing about what goes wrong later
  good "$what"
}

# ---------------------------------------------------------------- made-up secrets, and the settings of each program: only what it needs, as in the cloud
SUPERUSER_PASSWORD="$(made_up)" OWNER_PASSWORD="$(made_up)" API_PASSWORD="$(made_up)" WORKER_PASSWORD="$(made_up)" EGRESS_PASSWORD="$(made_up)" AUDIT_PASSWORD="$(made_up)"
CONSOLE_SECRET="$(made_up)" HUBSPOT_SECRET="$(made_up)" N8N_KEY="$(made_up)" HUBSPOT_KEY="$(made_up)"
SECRETS="$SUPERUSER_PASSWORD $OWNER_PASSWORD $API_PASSWORD $WORKER_PASSWORD $EGRESS_PASSWORD $AUDIT_PASSWORD $CONSOLE_SECRET $HUBSPOT_SECRET $N8N_KEY $HUBSPOT_KEY"
NAME=dexraflow.made-up.invalid
N8N=n8n.made-up.invalid
LOGIN=login.made-up.invalid

free_port() { "$PYTHON" -c "import socket; s = socket.socket(); s.bind(('127.0.0.1', 0)); print(s.getsockname()[1])"; }
if [ -n "$DOCKER" ]; then
  LISTEN=0.0.0.0 API_AT=api PROXY_AT=proxy DB_AT=database WORK=/work
  API_PORT=8710 WORKER_DOOR=8711 API_DOOR=8712 DB_PORT=5432
  AUTHORITY=/authority SHARED=/shared PRIVATE=/private DATABASE=/database
  # Without a way to the internet. So no port of it can be reached from this computer either, and whoever asks the API stands inside: "balancer"
  docker network create --internal "$RUN" > /dev/null
  [ "$(docker network inspect -f '{{.Internal}}' "$RUN")" = true ] || fail "the network has a way to the internet"
  PROXIES="$(docker network inspect -f '{{(index .IPAM.Config 0).Subnet}}' "$RUN")"
else
  # On this computer only: with 0.0.0.0 everybody in the same network could reach it
  LISTEN=127.0.0.1 API_AT=127.0.0.1 PROXY_AT=127.0.0.1 DB_AT=localhost WORK="$HERE/work"
  API_PORT="$(free_port)" WORKER_DOOR="$(free_port)" API_DOOR="$(free_port)" DB_PORT="$(free_port)"
  AUTHORITY="$HERE/authority" SHARED="$HERE/shared" PRIVATE="$HERE/private" DATABASE="$HERE/database"
  PROXIES=127.0.0.1/32
  # Python reads this file at each start. What the network without a way out does with Docker: no name but this computer's is found, and no other computer is reached
  mkdir "$HERE/wall"
  cat > "$HERE/wall/sitecustomize.py" <<'WALL'
import socket
HERE = (None, "", "localhost", "127.0.0.1", "::1")
_look, _connect = socket.getaddrinfo, socket.socket.connect
def look(host, *rest, **more):
    if (host.decode() if isinstance(host, bytes) else host) not in HERE:
        raise socket.gaierror(socket.EAI_NONAME, "there is no way out of this test")
    return _look(host, *rest, **more)
def connect(self, at):
    if isinstance(at, tuple) and at[0] not in HERE:
        raise OSError("there is no way out of this test")
    return _connect(self, at)
socket.getaddrinfo, socket.socket.connect = look, connect
WALL = True
WALL
  PG="$(dirname "$(command -v initdb || ls -d /usr/lib/postgresql/*/bin/initdb | tail -n 1)")"
fi
dsn() { echo "host=$DB_AT port=$DB_PORT dbname=dexraflow user=$1 sslmode=verify-full sslrootcert=$AUTHORITY/ca.pem"; }

ALL=(DEXRAFLOW_ENVIRONMENT=test "DEXRAFLOW_TEST_ACCOUNTS=hubspot:4242,n8n:$N8N")
EGRESS=("${ALL[@]}" "DEXRAFLOW_LISTEN=$LISTEN" "DEXRAFLOW_EGRESS_DSN=$(dsn dexraflow_egress)" "DEXRAFLOW_EGRESS_PASSWORD=$EGRESS_PASSWORD" "DEXRAFLOW_LOGIN_HOSTS=$LOGIN")
API=("${ALL[@]}" "DEXRAFLOW_LISTEN=$LISTEN" "DEXRAFLOW_PUBLIC_URL=https://$NAME" "DEXRAFLOW_PROXIES=$PROXIES" "DEXRAFLOW_EGRESS=http://$PROXY_AT:$API_DOOR"
     "DEXRAFLOW_API_DSN=$(dsn dexraflow_api)" "DEXRAFLOW_API_PASSWORD=$API_PASSWORD" "DEXRAFLOW_WORKER_PUB=$SHARED/worker.pub" "DEXRAFLOW_JOURNAL=$SHARED/journal"
     "DEXRAFLOW_LOGIN_ISSUER=https://$LOGIN/" DEXRAFLOW_LOGIN_AUDIENCE=made-up-api DEXRAFLOW_LOGIN_CLIENT_ID=made-up-cli DEXRAFLOW_LOGIN_CLIENTS=made-up-cli,made-up-console
     DEXRAFLOW_CONSOLE_CLIENT_ID=made-up-console "DEXRAFLOW_CONSOLE_CLIENT_SECRET=$CONSOLE_SECRET" DEXRAFLOW_HUBSPOT_CLIENT_ID=made-up-app "DEXRAFLOW_HUBSPOT_CLIENT_SECRET=$HUBSPOT_SECRET")
WORKER=("${ALL[@]}" "DEXRAFLOW_EGRESS=http://$PROXY_AT:$WORKER_DOOR" "DEXRAFLOW_WORKER_DSN=$(dsn dexraflow_worker)" "DEXRAFLOW_WORKER_PASSWORD=$WORKER_PASSWORD"
        "DEXRAFLOW_WORKER_KEY=$PRIVATE/worker.key" "DEXRAFLOW_APPROVERS=$PRIVATE/approvers.json" "DEXRAFLOW_JOURNAL=$SHARED/journal"
        DEXRAFLOW_HUBSPOT_CLIENT_ID=made-up-app "DEXRAFLOW_HUBSPOT_CLIENT_SECRET=$HUBSPOT_SECRET" "DEXRAFLOW_HEARTBEAT=$WORK/heartbeat")
STAFF=("${ALL[@]}" "DEXRAFLOW_STAFF=Sam Sample" "DEXRAFLOW_OWNER_DSN=$(dsn dexraflow_owner)" "DEXRAFLOW_OWNER_PASSWORD=$OWNER_PASSWORD" "DEXRAFLOW_API_PASSWORD=$API_PASSWORD"
       "DEXRAFLOW_WORKER_DSN=$(dsn dexraflow_worker)" "DEXRAFLOW_WORKER_PASSWORD=$WORKER_PASSWORD" "DEXRAFLOW_EGRESS_PASSWORD=$EGRESS_PASSWORD" "DEXRAFLOW_AUDIT_DSN=$(dsn dexraflow_audit)"
       "DEXRAFLOW_AUDIT_PASSWORD=$AUDIT_PASSWORD" "DEXRAFLOW_WORKER_PUB=$SHARED/worker.pub" "DEXRAFLOW_JOURNAL=$SHARED/journal" "DEXRAFLOW_APPROVERS=$PRIVATE/approvers.json" "DEXRAFLOW_AUDIT_COPY=$SHARED/audit")

# ---------------------------------------------------------------- one program, with Docker or without. Each of these has both ways, and the steps below do not know which one it is
settle() {       # settle <settings> : into SET (its settings), WHERE (what Docker mounts) and SIZE (what the cloud gives it)
  WHERE=(-v "$RUN-authority:$AUTHORITY:ro")
  SIZE=(--memory 512m --memory-swap 512m --cpus 0.25)
  case "$1" in
    egress) SET=("${EGRESS[@]}") ;;
    api) SET=("${API[@]}"); WHERE+=(-v "$RUN-shared:$SHARED") ;;                                  # it never sees worker.key
    worker) SET=("${WORKER[@]}"); WHERE+=(-v "$RUN-shared:$SHARED" -v "$RUN-private:$PRIVATE:ro"); SIZE=(--memory 1024m --memory-swap 1024m --cpus 0.5) ;;
    staff) SET=("${STAFF[@]}"); WHERE+=(-v "$RUN-shared:$SHARED" -v "$RUN-private:$PRIVATE") ;;
  esac
}
prepare() {      # prepare <settings> <how to start it, for Docker> : into LINE, everything that stands before the arguments of the program
  local x name="$1"
  shift
  settle "$name"
  if [ -n "$DOCKER" ]; then
    # /work gets an owner here: Docker gives a tmpfs the mode of the folder under it, 700, but not its owner, and then only root could write there
    LINE=(docker run "$@" --label "$RUN" --network "$RUN" --init --user 10001:10001 --read-only --tmpfs /work:rw,noexec,nosuid,size=64m,uid=10001,gid=10001,mode=700
          --cap-drop ALL --security-opt no-new-privileges "${SIZE[@]}" "${WHERE[@]}")
    for x in "${SET[@]}"; do LINE+=(-e "$x"); done
  else
    LINE=(env -i "PATH=$PATH" "PYTHONPATH=$HERE/wall:$ROOT" PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 DEXRAFLOW_LOG=off "HOME=$WORK" "TMPDIR=$WORK" "${SET[@]}" "$PYTHON")
  fi
}
once() {         # once <settings> <arguments...> : a command that ends by itself, `dexraflow-server <arguments>`
  local name="$1"
  shift
  prepare "$name" --rm
  if [ -n "$DOCKER" ]; then "${LIMIT[@]}" "${LINE[@]}" "$IMAGE" "$@"; else (cd "$WORK" && "${LIMIT[@]}" "${LINE[@]}" -m dexraflow.server.admin "$@"); fi
}
python_once() {  # python_once <settings> <arguments of python...>
  local name="$1"
  shift
  prepare "$name" --rm --entrypoint python
  if [ -n "$DOCKER" ]; then "${LIMIT[@]}" "${LINE[@]}" "$IMAGE" "$@"; else (cd "$WORK" && "${LIMIT[@]}" "${LINE[@]}" "$@"); fi
}
staff() { echo "\$ dexraflow-server $1" >> "$HERE/staff.log"; once staff "$@" 2>> "$HERE/staff.log"; }
start() {        # start <egress|api|worker> <arguments...>
  local name="$1" as="$1"
  shift
  if [ "$name" = egress ]; then as=proxy; fi
  prepare "$name" -d --name "$RUN-$name" --network-alias "$as"
  if [ -n "$DOCKER" ]; then
    "${LINE[@]}" "$IMAGE" "$name" "$@" > /dev/null
  else
    (cd "$WORK" && exec "${LINE[@]}" -m dexraflow.server.admin "$name" "$@") > "$HERE/$name.log" 2>&1 &
    echo "$!" > "$HERE/$name.pid"
  fi
}
inside() {       # inside <program> <arguments of python...> : next to a program that runs, with its settings
  local name="$1"
  shift
  if [ -n "$DOCKER" ]; then docker exec "$RUN-$name" python "$@"; else prepare "$name"; (cd "$WORK" && "${LINE[@]}" "$@"); fi
}
born() {         # which run of the program this is: another answer means that it was started again
  if [ -n "$DOCKER" ]; then docker inspect -f '{{.State.Running}} {{.State.StartedAt}} {{.RestartCount}}' "$RUN-$1"
  elif kill -0 "$(cat "$HERE/$1.pid")" 2> /dev/null; then echo "true $(cat "$HERE/$1.pid")"
  else echo false; fi
}
health() {       # what the cloud asks, letter by letter. 0 or 1
  case "$1" in
    api) inside api -m dexraflow.server.health api --port "$API_PORT" ;;
    egress) inside egress -m dexraflow.server.health egress --port "$WORKER_DOOR" --api-port "$API_DOOR" ;;
    worker) inside worker -m dexraflow.server.health worker ;;
  esac
}
healthy() {      # a program that is not there any more will never be: no need to wait
  case "$(born "$1")" in true*) health "$1" ;; *) fail "$1 ended by itself" ;; esac
}
end() {          # SIGTERM, and how it ended: into CODE and TOOK
  local from=$SECONDS pid
  CODE=0
  if [ -n "$DOCKER" ]; then
    docker stop -t "$END_SECONDS" "$RUN-$1" > /dev/null                 # after that time it is killed, and the code is 137
    CODE="$(docker inspect -f '{{.State.ExitCode}}' "$RUN-$1")"
  else
    pid="$(cat "$HERE/$1.pid")"
    kill -TERM "$pid"
    while kill -0 "$pid" 2> /dev/null && [ $((SECONDS - from)) -lt "$END_SECONDS" ]; do sleep 0.2; done
    kill -KILL "$pid" 2> /dev/null || true
    wait "$pid" || CODE=$?
    : > "$HERE/$1.pid"
  fi
  TOOK=$((SECONDS - from))
}

# ---------------------------------------------------------------- a request, as the load balancer passes it on
ASK='
import hashlib, http.client, sys
at, port, method, path, body, *headers = sys.argv[1:]
c = http.client.HTTPConnection(at, int(port), timeout=30)
c.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
for h in headers:
    c.putheader(*h.split(": ", 1))
if body:
    c.putheader("Content-Type", "application/json")
    c.putheader("Content-Length", str(len(body)))
c.endheaders(body.encode() or None)
r = c.getresponse()
said = r.read()
print(r.status, r.getheader("content-type"), hashlib.sha256(said).hexdigest())
print(said.decode("utf-8", "replace"))'
ask() {          # ask <host> <method> <path> <body or ""> <headers...> : into STATUS, KIND, SUM and SAID
  local host="$1" method="$2" path="$3" body="$4"
  shift 4
  set -- -c "$ASK" "$API_AT" "$API_PORT" "$method" "$path" "$body" "Host: $host" "X-Forwarded-For: 192.0.2.7" "X-Forwarded-Proto: https" "X-Forwarded-Port: 443" "$@"
  if [ -n "$DOCKER" ]; then docker exec "$RUN-balancer" python "$@"; else "$PYTHON" "$@"; fi > "$HERE/answer" 2> "$HERE/answer.why" || { echo "000 none none" > "$HERE/answer"; cat "$HERE/answer.why" >> "$HERE/answer"; }
  read -r STATUS KIND SUM < "$HERE/answer"
  SUM="${SUM##* }"                             # the kind can have a space in it
  SAID="$(tail -n +2 "$HERE/answer")"
}
expect() {       # expect <status> <a part of the answer> <what this shows>
  if [ "$STATUS" != "$1" ]; then fail "$3: the answer was $STATUS and not $1: $SAID"; fi
  case "$SAID" in *"$2"*) good "$3" ;; *) fail "$3: \"$2\" is not in the answer: $SAID" ;; esac
}
with_key() { local method="$1" path="$2" body="${3:-}"; ask "$NAME" "$method" "$path" "$body" "Authorization: Bearer $KEY" "Idempotency-Key: $RUN-$RANDOM-$RANDOM"; }
answers() { with_key GET /v1/me; [ "$STATUS" = 200 ]; }
job_is_over() { with_key GET "/v1/jobs/$JOB"; case "$SAID" in *'"status":"finished"'* | *'"status":"failed"'*) return 0 ;; *) echo "$SAID"; return 1 ;; esac; }
look_at() {      # look_at <execution> : a request that needs the API, the database, the worker, and the worker's way out. Into JOB
  with_key POST /v1/recovery/inspect "{\"policy\":\"recover_lead_batch\",\"execution\":\"$1\"}"
  expect 202 '"kind":"inspect"' "a program asks to look at execution $1, and gets a job"
  JOB="${SAID#'{"id":'}"
  JOB="${JOB%%,*}"
}

# ================================================================ the steps
step "What is in the image"
VERSIONS='
import re, sys
from importlib.metadata import distributions
name = lambda x: re.sub(r"[-_.]+", "-", x).lower()
wanted = dict(x.split("==") for x in sys.argv[2].split())
has = {name(d.metadata["Name"]): d.version for d in distributions()}
wrong = [f"{n} is {has.get(n)}, not {v}" for n, v in wanted.items() if has.get(n) != v] + [f"{n} is not on the list" for n in has if n not in wanted and sys.argv[1] == "exactly"]
print(f"   {len(wanted)} packages, Python {sys.version.split()[0]}", *wrong, sep="\n   ")
raise SystemExit(bool(wrong))'
PINNED="$(grep -E '^[a-z0-9.-]+==' "$ROOT/docker/server-requirements.txt" | grep -v "sys_platform == 'win32'" | cut -d' ' -f1 | tr -d '\r')"
test "$(echo "$PINNED" | wc -l)" -gt 20
if [ -n "$DOCKER" ]; then
  docker run --rm --network none --entrypoint python "$IMAGE" -c "$VERSIONS" exactly "$PINNED"
  good "exactly the versions of docker/server-requirements.txt, and nothing else"
else
  "$PYTHON" -c "$VERSIONS" "at least" "$PINNED"
  good "the versions of docker/server-requirements.txt"
  only_docker "that nothing else is installed"
fi

step "A database, as the cloud has it: another computer, with a certificate"
if [ -n "$DOCKER" ]; then
  # A new volume belongs to root, and the server is nobody special. 700: `init` refuses a folder that others can open
  docker run --rm --network none --user 0 --entrypoint sh -v "$RUN-authority:/authority" -v "$RUN-database:/database" -v "$RUN-shared:/shared" -v "$RUN-private:/private" "$IMAGE" \
    -c 'mkdir /shared/audit && chown -R 10001:10001 /authority /database /shared /private && chmod 755 /authority && chmod 700 /database /shared /private'
else
  mkdir -m 700 "$WORK" "$AUTHORITY" "$DATABASE" "$SHARED" "$PRIVATE" "$SHARED/audit"
fi
CERTIFICATE='
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization as S
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
authority, database, host = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
now, named = datetime.now(timezone.utc), lambda n: x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, n)])
ca, key = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
def certificate(subject, public, is_ca, *more):
    c = (x509.CertificateBuilder().subject_name(named(subject)).issuer_name(named("a made-up authority")).public_key(public).serial_number(x509.random_serial_number())
         .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=2)).add_extension(x509.BasicConstraints(is_ca, None), True))
    for m in more:
        c = c.add_extension(m, False)
    return c.sign(ca, hashes.SHA256()).public_bytes(S.Encoding.PEM)
(authority / "ca.pem").write_bytes(certificate("a made-up authority", ca.public_key(), True))
(database / "server.crt").write_bytes(certificate("the database", key.public_key(), False, x509.SubjectAlternativeName([x509.DNSName(host)])))
(database / "server.key").touch(0o600)
(database / "server.key").write_bytes(key.private_bytes(S.Encoding.PEM, S.PrivateFormat.PKCS8, S.NoEncryption()))'
# The owner of the tables is no superuser, as with a database of Amazon
OWNER="create role dexraflow_owner login createrole password '$OWNER_PASSWORD'; create database dexraflow owner dexraflow_owner;"
if [ -n "$DOCKER" ]; then
  docker run --rm --network none --entrypoint python -v "$RUN-authority:/authority" -v "$RUN-database:/database" "$IMAGE" -c "$CERTIFICATE" /authority /database "$DB_AT"
  # PostgreSQL wants its key to belong to its own user, whose number is another one: so root copies it before it becomes that user
  docker run -d --name "$RUN-database" --label "$RUN" --network "$RUN" --network-alias database --memory 512m -e "POSTGRES_PASSWORD=$SUPERUSER_PASSWORD" -v "$RUN-database:/tls:ro" --entrypoint bash "$DATABASE_IMAGE" -c \
    'install -o postgres -g postgres -m 600 /tls/server.key /tls/server.crt /var/lib/postgresql/ && exec docker-entrypoint.sh postgres -c ssl=on -c ssl_cert_file=/var/lib/postgresql/server.crt -c ssl_key_file=/var/lib/postgresql/server.key' > /dev/null
  database_is_ready() { docker exec "$RUN-database" pg_isready -q -h 127.0.0.1; }        # over TCP: while it is being made it only listens on its socket
  stop_database() { docker stop -t 30 "$RUN-database" > /dev/null; }
  start_database() { docker start "$RUN-database" > /dev/null; }
  wait_for 90 "PostgreSQL runs" database_is_ready
  docker exec -i "$RUN-database" psql -q -U postgres -v ON_ERROR_STOP=1 <<< "$OWNER" 2>&1 | shown        # an error of psql repeats the line, and that has a password in it
else
  "$PYTHON" -c "$CERTIFICATE" "$AUTHORITY" "$DATABASE" "$DB_AT"
  "$PG/initdb" -D "$HERE/data" -U postgres -A scram-sha-256 --pwfile=<(echo "$SUPERUSER_PASSWORD") -E UTF8 --no-sync > /dev/null
  echo "hostssl all all 127.0.0.1/32 scram-sha-256" > "$HERE/data/pg_hba.conf"
  printf '%s\n' "listen_addresses = '127.0.0.1'" "port = $DB_PORT" "unix_socket_directories = ''" "ssl = on" "ssl_cert_file = '$DATABASE/server.crt'" "ssl_key_file = '$DATABASE/server.key'" >> "$HERE/data/postgresql.conf"
  database_is_ready() { "$PG/pg_isready" -q -h 127.0.0.1 -p "$DB_PORT"; }
  stop_database() { "$PG/pg_ctl" -D "$HERE/data" -m fast -w stop > /dev/null; }
  start_database() { "$PG/pg_ctl" -D "$HERE/data" -l "$HERE/database.log" -w start > /dev/null; }
  start_database
  wait_for 30 "PostgreSQL runs" database_is_ready
  as_superuser() { PGPASSWORD="$SUPERUSER_PASSWORD" "$PG/psql" -q -v ON_ERROR_STOP=1 "host=$DB_AT port=$DB_PORT user=postgres dbname=$1 sslmode=verify-full sslrootcert=$AUTHORITY/ca.pem"; }
  as_superuser postgres <<< "$OWNER" 2>&1 | shown
  as_superuser dexraflow <<< "alter schema public owner to dexraflow_owner; revoke create on schema public from public;"        # as it is from PostgreSQL 15 on. The server refuses the way of 14
fi

if [ -z "$DOCKER" ]; then
  for name in staff $PROGRAMS; do python_once "$name" -c 'import sitecustomize; assert sitecustomize.WALL' || fail "$name could reach another computer"; done
  good "no program can reach another computer"
fi

step "The staff's commands: users, tables, keys, a customer, two people, a key for a program"
staff users
staff init "$SHARED"
python_once staff -c 'import shutil, sys; [shutil.move(f"{sys.argv[1]}/{x}", sys.argv[2]) for x in ("worker.key", "approvers.json")]' "$SHARED" "$PRIVATE"        # for the worker alone
python_once staff -c 'import subprocess, sys; subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", sys.argv[1]], check=True)' "$SHARED/sam"
test "$(staff customer "A made-up customer")" = "Customer 1"
staff person 1 "Sam Sample" --issuer "https://$LOGIN/" --subject 1234 --role viewer --role approver --signing-key "$SHARED/sam.pub" > /dev/null
staff approver 1 1 --signing-key "$SHARED/sam.pub"
staff person 1 "Jo Placeholder" --issuer "https://$LOGIN/" --subject 5678 --role viewer --role operator --role admin
KEY="$(staff key 1 2 "a made-up program" --role viewer --role operator)"
SECRETS="$SECRETS $KEY"
case "$KEY" in dxk_1_*) good "the key of the program has the form of one" ;; *) fail "that is no key" ;; esac
WORKER_KEY="$(python_once staff -c 'import base64, sys; k = open(sys.argv[1], "rb").read(); print(k.hex(), base64.b64encode(k).decode())' "$PRIVATE/worker.key")"
SECRETS="$SECRETS $WORKER_KEY"
# What an admin does in the console: a policy and two connections. As the API's user of the database, with the API's own code, and with keys that only the worker can open
python_once api -c '
import os, sys
from pathlib import Path
from dexraflow.server.admin import _need
from dexraflow.server.capabilities import account_of
from dexraflow.server.db import Connection
from dexraflow.server.store import Store
from dexraflow.server.vault import Sealer
s, seal = Store(lambda: Connection(_need("DEXRAFLOW_API_DSN"), 1)), Sealer(Path(os.environ["DEXRAFLOW_WORKER_PUB"]).read_bytes()).seal
for service, address, key in (("n8n", f"https://{sys.argv[1]}/api/v1", sys.argv[2]), ("hubspot", "4242", sys.argv[3])):
    s.connect_service(service, address, account_of(service, address), seal(1, service, address, {"key": key}), "p2")
print("stored the policy", s.add_policy(sys.argv[4], "p2")["name"])' "$N8N" "$N8N_KEY" "$HUBSPOT_KEY" "$(cat "$ROOT/examples/recovery/batch-handoff.yaml")"

step "The three programs start"
start egress --port "$WORKER_DOOR" --api-port "$API_DOOR"
start api --port "$API_PORT"
start worker
for name in $PROGRAMS; do wait_for "$START_SECONDS" "$name says that it is alive" healthy "$name"; done
if [ -n "$DOCKER" ]; then
  # Whoever asks from the front: in the same network, and so one of the addresses whose word about a sender counts
  docker run -d --name "$RUN-balancer" --label "$RUN" --network "$RUN" --init --read-only --cap-drop ALL --security-opt no-new-privileges --entrypoint sleep "$IMAGE" 3600 > /dev/null
  WALLS='
import os
mine = str(os.getpid())
def field(n, k):
    return next(x.split(":", 1)[1].split() for x in open(f"/proc/{n}/status") if x.startswith(k + ":"))
n, = [p for p in os.listdir("/proc") if p.isdigit() and p not in ("1", mine) and b"dexraflow.server.admin" in open(f"/proc/{p}/cmdline", "rb").read()]
assert set(field(n, "Uid")) == {"10001"}, "it runs as somebody else"
assert int(field(n, "CapEff")[0], 16) == int(field(n, "CapBnd")[0], 16) == 0 and field(n, "NoNewPrivs") == ["1"], "it has rights that it should not have"
for place in ("/opt/dexraflow/x", "/etc/x", "/tmp/x", "/x"):
    try:
        open(place, "w").close()
    except OSError:
        continue
    raise SystemExit(f"it can write to {place}")
open("/work/x", "w").close()
assert not [x for x in open("/proc/net/route") if x.split()[1] == "00000000"], "it has a way to the internet"'
  for name in $PROGRAMS; do docker exec "$RUN-$name" python -c "$WALLS"; done
  good "each is user 10001 without a right, cannot write into the image, and has no way to the internet"
  docker exec "$RUN-api" sh -c '[ -e /shared/worker.pub ] && [ ! -e /shared/worker.key ] && [ ! -e /private ]' || fail "the API can see the key of the worker"
  good "the API cannot see the key of the worker"
else
  only_docker "that each is user 10001 without a right, cannot write into the image, has no way to the internet, and lives with the memory of the cloud"
fi

step "Requests from the front"
ask "10.0.0.9:$API_PORT" GET /healthz ""
expect 200 '{"ok":true}' "/healthz answers whoever asks by number, as a load balancer does"
ask "$NAME" GET /v1/me ""
expect 401 '"status":401' "without a key nobody gets in"
ask evil.example.com GET /v1/me "" "Authorization: Bearer $KEY"
expect 421 other_host "under another name nobody gets in, with a key neither"
ask "$NAME" GET /v1/me "" "Authorization: Bearer ${KEY}x"
expect 401 '"status":401' "a wrong key does not count"
with_key GET /v1/me
expect 200 '"environment":"test"' "the key counts"
with_key GET /v1/audit
expect 403 role_missing "the key of a program does not do what an admin does"
for file in "/console/ dexraflow/server/console/index.html text/html" "/console/app.js dexraflow/server/console/app.js text/javascript" "/console/style.css dexraflow/server/console/style.css text/css" \
            "/console/mark.svg dexraflow/assets/dexraflow-mark.svg image/svg+xml" "/console/mark-reversed.svg dexraflow/assets/dexraflow-mark-reversed.svg image/svg+xml"; do
  read -r path from kind <<< "$file"
  ask "$NAME" GET "$path" ""
  if [ "$STATUS" != 200 ] || [ "$SUM" != "$(shasum -a 256 "$ROOT/$from" | cut -d' ' -f1)" ]; then fail "$path is not $from ($STATUS)"; fi
  case "$KIND" in "$kind"*) ;; *) fail "$path is said to be $KIND" ;; esac
done
good "the console and its four files are served as they are in the repository"
ask "$NAME" GET /auth/login "" "Accept: application/json"
expect 503 '"status":503' "a login asks the login service through the way out, which finds no such name, and says so"

step "A job goes through everything: API, database, worker, the way out, and back"
look_at 8812
wait_for 180 "the worker did it" job_is_over
expect 200 '"status":"failed"' "it ended with an error that is known, because no service can be reached from here:"
case "$SAID" in *'"code":"DX901"'*) fail "that is a problem of Dexraflow's own" ;; *'"code":"DX'*) echo "       ${SAID#*'"result":'}" ;; *) fail "without a code" ;; esac
AUDIT='
from dexraflow.server.admin import _need
from dexraflow.server.db import Connection
for row in Connection(_need("DEXRAFLOW_AUDIT_DSN"), 1).execute("select who, what, about from audit_log order by id").fetchall():
    print(*row, sep=" | ")'
python_once staff -c "$AUDIT" > "$HERE/audit"
for line in "staff Sam Sample | customer_new" "job_inspect | job $JOB"; do grep -qF "$line" "$HERE/audit" || { shown < "$HERE/audit"; fail "\"$line\" is not in the audit log"; }; done
good "the audit log says who asked for it: $(grep -F "job_inspect | job $JOB" "$HERE/audit")"
staff daily > "$HERE/daily"
good "the daily work ends with 0"

step "The database goes away, and comes back"
for name in $PROGRAMS; do born "$name" > "$HERE/$name.born"; done
stop_database
with_key GET /v1/me
expect 503 '"retryable":true' "a request is refused, and can be sent again"
sleep 5
for name in $PROGRAMS; do health "$name" > /dev/null || fail "$name says that it does not work"; done
good "all three still say that they are alive, on purpose: to start them again would not bring the database back"
start_database
wait_for 60 "a request is answered again" answers
look_at 8813
wait_for 180 "the worker works again" job_is_over
for name in $PROGRAMS; do [ "$(born "$name")" = "$(cat "$HERE/$name.born")" ] || fail "$name was started again"; done
good "without a new start of any program"

step "The worker hangs"
# `docker pause` would do the same to the program, but then nobody can ask in this container any more. So it gets the signal that stops it
FIND='
import os, signal, sys
for p in os.listdir("/proc"):
    if p.isdigit() and p not in ("1", str(os.getpid())) and b"dexraflow.server.admin" in open(f"/proc/{p}/cmdline", "rb").read():
        os.kill(int(p), getattr(signal, sys.argv[1]))'
to_worker() { if [ -n "$DOCKER" ]; then inside worker -c "$FIND" "SIG$1"; else kill "-$1" "$(cat "$HERE/worker.pid")"; fi; }
SIGN='import os; print(os.stat(os.environ["DEXRAFLOW_HEARTBEAT"]).st_mtime)'
to_worker STOP
before="$(inside worker -c "$SIGN")"
look_at 8814
sleep 8                                        # it gives a sign every 5 seconds, and looks for work every 2
[ "$(inside worker -c "$SIGN")" = "$before" ] || fail "it still gives a sign"
if job_is_over > /dev/null; then fail "it still works"; fi
good "it gives no sign and does no work"
# Only 15 minutes without one count. Nobody waits for that here: the last sign gets the age that it would have
inside worker -c 'import os, time; t = time.time() - 16 * 60; os.utime(os.environ["DEXRAFLOW_HEARTBEAT"], (t, t))'
code=0; said="$(health worker 2>&1)" || code=$?
[ "$code" -eq 1 ] || fail "it is said to be alive"
good "after a quarter of an hour the cloud would start it again: $said"
to_worker CONT
wait_for 30 "it goes on, and says so" healthy worker
wait_for 180 "and does what waited" job_is_over

step "They are told to end"
if [ -n "$DOCKER" ]; then
  for name in $PROGRAMS; do echo "   $name used at most $(($(docker exec "$RUN-$name" cat /sys/fs/cgroup/memory.peak 2> /dev/null || echo 0) / 1048576)) MB"; done
fi
for name in worker api egress; do
  end "$name"
  [ "$CODE" -eq 0 ] || fail "$name ended with $CODE after $TOOK seconds"
  good "$name ended with 0 after $TOOK seconds"
done
if [ -n "$DOCKER" ]; then
  for name in database $PROGRAMS; do [ "$(docker inspect -f '{{.State.OOMKilled}}' "$RUN-$name")" = false ] || fail "$name had not enough memory"; done
  good "none had too little memory"
fi

step "No secret is in a log"
collect
for name in database $PROGRAMS; do [ -s "$HERE/$name.log" ] || fail "the log of $name is empty, so this would show nothing"; done
grep -q "the worker is at work" "$HERE/worker.log" || fail "the line that an alarm waits for is not in the log of the worker"
n=0
for secret in $SECRETS; do
  n=$((n + 1))
  [ "${#secret}" -ge 32 ] || fail "secret $n is too short to look for"
  for name in database $PROGRAMS staff daily audit; do
    file="$HERE/$name.log"; [ -f "$file" ] || file="$HERE/$name"
    if grep -qF -e "$secret" "$file"; then fail "secret $n is in the log of $name"; fi
  done
done
[ "$n" -eq 13 ] || fail "these are $n secrets and not 13, so one was not made"
good "$n secrets, and none is in a log, in what the commands said, or in the audit log"
if grep -h "Traceback" "$HERE"/*.log; then fail "a program broke off"; fi

step "A wrong setting"
refused() {      # refused <words> <settings> <arguments...> : it ends with 2 and says why. The last setting of a name counts
  local words="$1" code=0
  shift
  once "$@" > "$HERE/refused" 2>&1 || code=$?
  if [ "$code" -ne 2 ] || ! grep -qF -e "$words" "$HERE/refused" || grep -q Traceback "$HERE/refused"; then shown < "$HERE/refused"; fail "it ended with $code, and does not say: $words"; fi
  good "2, and: $(head -n 1 "$HERE/refused" | shown)"
}
KEEP=("${API[@]}")
API+=(DEXRAFLOW_LISTEN=0.0.0.0 DEXRAFLOW_PROXIES=); refused "DEXRAFLOW_PROXIES is not set" api api; API=("${KEEP[@]}")
API+=(DEXRAFLOW_ENVIRONMENT=production); refused "must not have it" api api; API=("${KEEP[@]}")
API+=("DEXRAFLOW_WORKER_KEY=$PRIVATE/worker.key"); refused "must not have the worker's key" api api; API=("${KEEP[@]}")
API+=(DEXRAFLOW_API_PASSWORD=not-the-password); refused "database" api api; API=("${KEEP[@]}")
KEEP=("${WORKER[@]}")
WORKER+=(DEXRAFLOW_EGRESS=); refused "DEXRAFLOW_EGRESS is not set" worker worker; WORKER=("${KEEP[@]}")
WORKER+=(DEXRAFLOW_TEST_ACCOUNTS=); refused "needs DEXRAFLOW_TEST_ACCOUNTS" worker worker; WORKER=("${KEEP[@]}")
KEEP=("${EGRESS[@]}")
EGRESS+=(DEXRAFLOW_LISTEN=everywhere); refused "DEXRAFLOW_LISTEN must be an address" egress egress --api-port "$API_DOOR"; EGRESS=("${KEEP[@]}")
if [ -n "$DOCKER" ]; then
  KEEP=("${API[@]}")
  API+=("DEXRAFLOW_API_DSN=$(dsn dexraflow_api) sslrootcert=/etc/ssl/rds-global-bundle.pem"); refused "database" api api; API=("${KEEP[@]}")
  good "a database whose certificate is not from Amazon is not believed when Amazon's list is given"
else
  only_docker "that Amazon's list of authorities in the image does not take this database for one of Amazon's"
fi

echo; echo "All of it works${PYTHON:+, as far as it can be seen without Docker}. It took $SECONDS seconds."
