"""Run python3 tests/regenerate_ldapsearch_fixtures.py to record synthetic LDAP requests."""

import json
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gideon.host.ldap import filter_value, ldapsearch_argv
from tools.acceptance.ldapstandin import LdapStandIn, Session, Tree, User, _read_message

FIXTURE = Path(__file__).parent / "fixtures/acceptance/ldapsearch-requests.json"
ADDRESS = "127.0.0.1"
PASSWORD = "throwaway-fixture-password"
BASE = "DC=example,DC=invalid"
USERS = f"CN=readers,OU=groups,{BASE}"
ADMINS = f"CN=managers,OU=groups,{BASE}"
MIRROR = f"CN=mirror,OU=groups,{BASE}"
PEOPLE = tuple(
    User(f"CN={name},OU=people,{BASE}", name, f"{name}@example.invalid")
    for name in ("fable", "lumen", "quill")
)
TREE = Tree(
    BASE,
    "fixture-reader@example.invalid",
    {
        USERS: tuple(u.dn for u in PEOPLE),
        ADMINS: (PEOPLE[1].dn,),
        MIRROR: (PEOPLE[2].dn,),
    },
    PEOPLE,
)
NAMES = ("sAMAccountName", "userPrincipalName")
GROUP_ATTRIBUTES = ("dn", "member")
GROUPS = {"users": USERS, "admins": ADMINS, "mirror": MIRROR}


def directory() -> LdapStandIn:
    """Session-only directory. The recorder never loads a TLS key."""
    with patch.object(ssl.SSLContext, "load_cert_chain"):
        return LdapStandIn(
            address=ADDRESS,
            port=0,
            certfile="",
            keyfile="",
            tree=TREE,
            password=PASSWORD,
        )


def calls() -> dict[str, tuple[str, str, str, tuple[str, str]]]:
    searches = {
        "membership": (BASE, "sub", f"(memberOf={filter_value(USERS)})", NAMES),
    }
    for name, dn in GROUPS.items():
        searches[f"group-{name}"] = (
            dn,
            "base",
            "(objectClass=group)",
            GROUP_ATTRIBUTES,
        )
        searches[f"reconcile-{name}"] = (
            BASE,
            "sub",
            f"(&(objectClass=user)(memberOf={filter_value(dn)}))",
            NAMES,
        )
    searches["wrong-password"] = searches["group-users"]
    return searches


def record(listener: socket.socket, session: Session) -> list[str]:
    connection, _ = listener.accept()
    requests = []
    with connection, connection.makefile("rb") as stream:
        connection.settimeout(10)
        while (message := _read_message(stream)) is not None:
            requests.append(message.hex())
            response = session.respond(message)
            if response is None:
                break
            if response:
                connection.sendall(response)
    if not requests:
        raise RuntimeError(
            "ldapsearch sent no messages. Fix: check the local LDAP client."
        )
    return requests


def main() -> None:
    if shutil.which("ldapsearch") is None:
        sys.exit("ldapsearch is missing. Fix: install ldap-utils and run the recorder again.")
    standin = directory()
    recordings = {}
    with (
        tempfile.TemporaryDirectory() as temporary,
        socket.socket() as listener,
        ThreadPoolExecutor(max_workers=1) as worker,
    ):
        listener.bind((ADDRESS, 0))
        listener.listen()
        listener.settimeout(10)
        port = listener.getsockname()[1]
        secret = Path(temporary) / "password"
        for name, (base, scope, expression, attributes) in calls().items():
            wrong = name == "wrong-password"
            secret.write_text("deliberately-wrong" if wrong else PASSWORD)
            argv = ldapsearch_argv(
                ADDRESS,
                port,
                TREE.bind_identity,
                base,
                expression,
                attributes,
                scope=scope,
                password_path=secret,
            )
            argv[argv.index("-H") + 1] = f"ldap://{ADDRESS}:{port}"
            pending = worker.submit(record, listener, Session(standin))
            result = subprocess.run(argv, capture_output=True, timeout=15, check=False)
            if result.returncode != (49 if wrong else 0):
                raise RuntimeError(
                    f"{name}: ldapsearch exited {result.returncode}. "
                    "Fix: check the system ldapsearch and loopback listener."
                )
            recordings[name] = pending.result()
    FIXTURE.parent.mkdir(parents=True, exist_ok=True)
    FIXTURE.write_text(json.dumps(recordings, sort_keys=True, indent=2) + "\n")


if __name__ == "__main__":
    main()
