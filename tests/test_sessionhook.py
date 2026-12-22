"""Contracts for the session fence and its PreToolUse blocking exit."""

import ast
import io
import json
import posixpath
import re
import socket
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from functools import partial
from pathlib import Path, PurePosixPath
from unittest.mock import patch

from test_render_ci import inputs as ci_inputs
from test_render_ci import mapping

from gideon.host import agentsession, backupset, keptturns, secrets, sessionhook, stores
from gideon.host.render import ARTIFACTS, ci, compose, drill, parse
from gideon.host.render.api import (
    EXTRACTION_SECRET_NAME,
    TURN_READER_SECRET_NAME,
    UPLOAD_SECRET_NAME,
)
from gideon.host.render.command import _RENDERED_DIR
from gideon.host.render.services import all_service_names
from gideon.host.render.services.open_webui import OpenWebuiService
from gideon.host.render.services.postgres import PostgresService
from gideon.host.render.worker import METRICS_SECRET_NAME
from gideon.host.steps import command as command_step
from gideon.host.steps import devwrappers, services, site_dirs
from gideon.improvement import candidatesfile, packet, review

SOURCE = Path(sessionhook.__file__)
CWD = "/fictitious-workspace"
SESSION_ID = "fixture-session"
MONTH = "2099-12"
POSTGRES = PostgresService.name
FRONTEND = OpenWebuiService.name

COUNT_AND_SUMMARIZE = """wc -l fictitious-samples/README.md fictitious-guides/README.md eval/sets/eval-v1/research-qa/*.jsonl eval/sets/eval-v1/research-qa/*.ids eval/sets/eval-v1/slices/research-qa-*/*; python3 - <<'EOF'
import json,glob
for p in sorted(glob.glob('eval/sets/eval-v1/research-qa/synthetic-*.jsonl')):
    with open(p) as f:
        c=json.loads(f.readline())
    d={k:(v if k in('id','category','suite','origin','template','expected','review','cluster_id','closed_book','supersedes') else (f'<{type(v).__name__} len {len(v)}>' if hasattr(v,'__len__') else v)) for k,v in c.items()}
    if isinstance(d.get('expected'),dict):
        d['expected']={k:(v if k!='answer' else '<answer>') for k,v in d['expected'].items()}
    print(p.split('/')[-1], json.dumps(d)[:900])
    if 'gold' in c: print('   gold[0] keys', list(c['gold'][0].keys()), 'n', len(c['gold']))
EOF
grep -c . fictitious-samples/harvest.jsonl; python3 - <<'EOF'
import json,collections
c=collections.Counter()
for l in open('eval/sets/eval-v1/research-qa/harvest.jsonl'):
    d=json.loads(l); c[d['category']]+=1
print(c)
EOF"""
FIND_PART_REFERENCES = (
    r'grep -rn "part (a)\|part (b)\|part (c)\|parts (a)\|(a)/(b)" --include=*.md '
    r'fictitious-issues fictitious-reviews fictitious-briefs/brief.md fictitious-decisions '
    r'CONTEXT.md fictitious-proposals 2>/dev/null | grep -i "treatment\|good law" '
    r'| cut -c1-700 | head -20'
)
COUNT_REFERENCES = f"cd {CWD}\n" + r"""for s in ask-matt code-review codebase-design diagnosing-bugs domain-modeling grill-me grill-with-docs grilling handoff implement improve-codebase-architecture prototype research setup-matt-pocock-skills tdd teach to-questionnaire to-spec to-tickets triage wait-what wayfinder wizard writing-for-agents; do
  n=$(grep -rlE "(/|\`)$s(\`|\b)" .claude/skills/TRIP-* .claude/skills/codex-* fictitious-bootstrap CLAUDE.md fictitious-guides fictitious-bin fictitious-tools fictitious-agents 2>/dev/null | wc -l)
  echo "$s $n"
done"""
EXTRACT_MARKDOWN_LIST = (
    r"""awk 'NR>=587 && NR<=620 && /^- \*\*/ {print NR": "substr($0,1,200)}' """
    "fictitious-docs/box-ledger.md | tail -3; echo ----; sed -n 20,40p "
    "fictitious-reports/19-the-pair-proof-with-gideon-transcribe.md | cut -c1-400"
)
APPEND_STATUS = (
    r"""O=/tmp/fictitious-status; printf -- '- %s C: slice-4-2 01 plan asks the developer how to read after the session hook refused a grep (the ticket'"'"'s own bug)\n' "$(date '+%m-%d %H:%M')" >> $O/queue.md; $O/watch.sh $O"""
)
FIND_SEARCH_SYNTAX = (
    f"cd {CWD}; "
    r'grep -n "grep\|rg \|<<\|\*/\*\|def test" fictitious-tests/test_sessionhook.py | head -80'
)
FIND_DOCUMENT_REFERENCES = (
    'ls fictitious-docs/ | head -50; ls fictitious-decisions 2>/dev/null | grep -i 0081; '
    'grep -rln "E25" docs/*.md docs/**/ 2>/dev/null | head'
)
FIND_STATUS_REFERENCES = (
    'grep -rln -i "wontfix" .claude/skills/TRIP-*/ fictitious-guides/ | head; '
    'grep -rn -i -E "wontfix" fictitious-commands/ fictitious-guides/worktrees.md '
    '| cut -c1-300 | head -10'
)


def call(tool: str, tool_input: object, cwd: str = CWD) -> dict[str, object]:
    return {"session_id": SESSION_ID, "tool_name": tool, "cwd": cwd, "tool_input": tool_input}


def command(text: str, cwd: str = CWD, *, tool: str = "Bash") -> dict[str, object]:
    return call(tool, {"command": text}, cwd)


def read(path: str, cwd: str = CWD) -> dict[str, object]:
    return call("Read", {"file_path": path}, cwd)


def resolve(path: str) -> str:
    """Resolve one fictitious symlink and otherwise return the lexical spelling."""

    path = posixpath.normpath(path)
    alias = f"{CWD}/fixture-record"
    if path == alias or path.startswith(alias + "/"):
        return backupset.FRONTEND_UPLOADS + path.removeprefix(alias)
    return path


class DecisionTests(unittest.TestCase):
    def check_rule(
        self, rule: str, *, refused: list[dict[str, object]], allowed: list[dict[str, object]],
    ) -> None:
        for expected, cases in ((rule, refused), (None, allowed)):
            for payload in cases:
                with self.subTest(expected=expected, payload=payload):
                    self.assertEqual(sessionhook.decide(payload, resolve=resolve), expected)

    def test_search_patterns_and_glob_tails(self) -> None:
        drill_root = sessionhook.DRILL_ROOT
        data_root = posixpath.dirname(drill_root)
        search_root = posixpath.dirname(sessionhook.DATA_PATHS[0])
        arity_cases = ("grep -r -T x", "grep -r -j x", "rg -T rust x", "rg -j 2 x")
        self.check_rule("data-path", refused=[
            command("ls /*/*"),
            command("grep -r x /*"),
            command("cd / && grep -r x"),
            command(f"grep -r '{drill_root}' docs"),
            command(f"grep -r '{data_root}/[a-z-]+' docs"),
            command(f"grep -r {data_root} -e x"),
            command(f"grep -r {data_root} 2>/dev/null -e x"),
            # Under POSIXLY_CORRECT the first operand is the pattern and the later -e words files.
            command(f"grep -r x -e {search_root}"),
            command(f"POSIXLY_CORRECT=1 grep -r x -e {search_root}"),
            command('grep -r --fictitious "(a)/(b)" docs'),
            *(command(f"{search} {search_root}") for search in arity_cases),
            command(f"ls x*{drill_root}"),
        ], allowed=[
            *(command(text) for text in (
                COUNT_AND_SUMMARIZE, FIND_PART_REFERENCES, COUNT_REFERENCES, EXTRACT_MARKDOWN_LIST,
                APPEND_STATUS, FIND_SEARCH_SYNTAX, FIND_DOCUMENT_REFERENCES, FIND_STATUS_REFERENCES,
            )),
            command('grep -rn "(a)/(b)" docs'),
            command("ls docs/*/* *.md"),
            command('grep -rn "^/" docs'),
            command("which grep"),
            command('grep -rn -e "(a)/(b)" docs'),
            command('grep -rn --regexp="(a)/(b)" docs'),
            command("grep -rn -ekey=^/ docs"),
            command('rg "(a)/(b)" docs'),
            command('grep -rn "(a)/(b)" docs 2>/dev/null'),
            command("grep -rn x docs/*/"),
            command(r"awk '/^ *\*/ {print}' docs/*.md"),
            command("grep -rn 'look for grep' docs"),
            command(r"printf '%s\n' 'look for grep'"),
            *(command(f"{search} {CWD}") for search in arity_cases),
        ])

    def test_container_mount_after_glob_character(self) -> None:
        worker = compose.container_name(ci.WorkerService.name)
        mount = sessionhook.CONTAINER_SECRETS_DIR
        self.check_rule("secret", refused=[
            command(f"docker exec {worker} stat x*{mount}/fictitious_key"),
        ], allowed=[])

    def test_refusal_word_and_directory(self) -> None:
        drill_root = sessionhook.DRILL_ROOT
        drill_parent, drill_name = posixpath.split(drill_root)
        search_root = posixpath.dirname(sessionhook.DATA_PATHS[0])
        search_parent, search_name = posixpath.split(search_root)
        search_cd = f"./{search_name}"
        rendered = sessionhook.RENDERED_ROOT
        frontend = sessionhook.FRONTEND_SERVICE
        rendered_frontend = posixpath.join(rendered, frontend)
        raw_path = f"{drill_root}/./fictitious"
        brace_path = f"{drill_name}/{{fictitious,other}}"
        home_path = f"~/{posixpath.basename(sessionhook.PACKET_HOME)}/./fictitious"
        link_path = "fixture-record/./fictitious"
        page = sessionhook.PACKET_PAGE.format(month=MONTH)
        writer = " ".join(sessionhook.PACKET_COMMAND)
        worker = compose.container_name(ci.WorkerService.name, project=sessionhook.PRODUCTION_PROJECT)
        postgres = compose.container_name(sessionhook.POSTGRES_SERVICE, project=sessionhook.PRODUCTION_PROJECT)
        mount = f"{sessionhook.CONTAINER_SECRETS_DIR}/{{fictitious,other}}"
        settings_dir, settings_name = posixpath.split(sessionhook.HOOK_SETTINGS)
        pattern_prefix = f"../{drill_name}/."
        arity_cases = ("grep -r -T x", "grep -r -j x", "rg -T rust x", "rg -j 2 x")
        cases: list[tuple[object, str, str | None, str | None]] = [
            (command(f"stat {raw_path}"), "data-path", raw_path, None),
            (command(f"find {search_root}"), "data-path", search_root, None),
            (command("stat env", rendered_frontend), "rendered-secret", "env", rendered_frontend),
            (command(f"cd {frontend} && stat env", rendered), "rendered-secret", "env", rendered_frontend),
            (command(f"grep -C {rendered_frontend} -f env fictitious"),
             "rendered-secret", "env", rendered_frontend),
            (command("grep -r x", search_root), "data-path", None, search_root),
            (command(f"cd {search_cd} && grep -r x", search_parent), "data-path", search_cd, search_parent),
            (command(f"stat {brace_path}", drill_parent), "data-path", brace_path, drill_parent),
            (command(f"stat {home_path}"), "packet", home_path, None),
            (command(f"stat {link_path}"), "data-path", link_path, CWD),
            (command(f"printf '%s' '{page}'"), "packet", page, None),
            (command(f"gideon {'  '.join(sessionhook.PACKET_COMMAND)}"), "packet", writer, None),
            (command(f"docker exec {worker} stat {mount}"), "secret", mount, None),
            (call("Edit", {"file_path": settings_name}, settings_dir), "own-files", settings_name, settings_dir),
            (call("Grep", {"path": drill_name, "pattern": "fictitious"}, drill_parent),
             "data-path", drill_name, drill_parent),
            (call("Glob", {"path": "fictitious-dir", "pattern": f"{pattern_prefix}/*"}, drill_parent),
             "data-path", pattern_prefix, posixpath.join(drill_parent, "fictitious-dir")),
            (call("Glob", {"path": drill_name, "pattern": "*/fictitious"}, drill_parent),
             "data-path", drill_name, drill_parent),
            (call("Glob", {"pattern": "*/fictitious"}, drill_root), "data-path", None, drill_root),
            *((command(f"{search} {search_root}"), "data-path", search_root, None) for search in arity_cases),
            (command(f"docker exec {postgres} true"), "container", None, None),
            (command(f"psql -d {sessionhook.FRONTEND_DATABASE}"), "database-client", None, None),
            (command("claude --bare"), "harness", None, None),
            (None, "unreadable", None, None),
        ]
        for payload, rule, word, directory in cases:
            with self.subTest(payload=payload):
                refusal = sessionhook.judge(payload, resolve=resolve)
                actual = None if refusal is None else (refusal.rule, refusal.word, refusal.directory)
                self.assertEqual(actual, (rule, word, directory))

    def test_data_paths_and_tool_input_shapes(self) -> None:
        uploads = backupset.FRONTEND_UPLOADS
        self.check_rule("data-path", refused=[
            *(read(path) for path in sessionhook.DATA_PATHS),
            *(command(f"stat {path}") for path in sessionhook.DATA_PATHS),
            command(f"stat {backupset.STAGING}-fictitious/state"),
            command(f"stat {drill.DRILL_ROOT}", tool="Monitor"),
            command(f"grep -F '{uploads}' fictitious.py"),
            command("stat /data/{fictitious,drill}/state"),
            command("stat /data/b*/openwebu?/state"),
            command("stat /data/backup-stag?ng-fictitious/state"),
            read("../bulk/openwebui/./fictitious", "/data/fast"),
            read("fixture-record/./fictitious"),
            call("FutureTool", {"items": [{"source_paths": [None, False, 2, "fixture-record"]}]}),
            call("Artifact", {"files": {"report.html": f"{uploads}/fictitious"}}),
            call("Grep", {"path": None, "pattern": "fictitious"}, "/data/bulk"),
            call("Glob", {"pattern": "*.txt"}, "/data/bulk"),
            call("Glob", {"path": "", "pattern": "*.txt"}, "/data/bulk"),
            call("Grep", {"path": CWD, "pattern": "fictitious", "glob": f"{uploads}/*"}),
            call("Glob", {"path": CWD, "pattern": f"{uploads}/*"}),
        ], allowed=[
            read(f"{uploads}-fictitious/report"),
            command("stat /data/{fictitious,ci}/state"),
            command("stat /data/bu*/fictitious/state"),
            call("Grep", {"pattern": uploads}),
            call("Grep", {"path": None, "pattern": "fictitious"}),
            call("Glob", {"pattern": "*.txt"}),
            call("Artifact", {"files": {"report.html": f"{CWD}/fictitious"}}),
            call("Edit", {
                "file_path": "fictitious.md", "old_str": uploads, "new_str": uploads,
                "old_string": uploads, "new_string": uploads,
            }),
            call("NotebookEdit", {"notebook_path": "fictitious.ipynb", "new_source": uploads}),
            call("FutureTool", dict.fromkeys(("prompt", "content", "description"), uploads)),
            call("FutureTool", {"source_path": [None, True, 3]}),
        ])

    def test_rendered_secrets_and_relative_shell_operands(self) -> None:
        directory = f"{_RENDERED_DIR}/{FRONTEND}"
        self.check_rule("rendered-secret", refused=[
            *(read(path) for path in sessionhook.RENDERED_SECRETS),
            *(command(f"stat {path}") for path in sessionhook.RENDERED_SECRETS),
            command("stat env", directory),
            command(f"grep -C {directory} -f env fictitious"),
            command(f"cd {_RENDERED_DIR} && cd {FRONTEND} && stat env"),
            command("sh -c 'stat env'", directory),
            command(f"stat {_RENDERED_DIR}/*/en?"),
            call("Grep", {"path": directory, "pattern": "fictitious"}),
        ], allowed=[
            read(f"{directory}/manifest.yaml"),
            command(f"stat {_RENDERED_DIR}/*/manifest.yaml"),
            command("sh -c 'stat manifest.yaml'", directory),
            command(f"stat {_RENDERED_DIR}/*"),
            command("stat /etc/[g-z]*"),
        ])

    def test_host_secrets_and_container_mounts(self) -> None:
        ci_worker = compose.container_name(ci.WorkerService.name, project=ci.CI_PROJECT)
        ci_postgres = compose.container_name(POSTGRES, project=ci.CI_PROJECT)
        production_worker = compose.container_name(ci.WorkerService.name)
        drill_postgres = compose.container_name(POSTGRES, project=drill.DRILL_PROJECT)
        mount = sessionhook.CONTAINER_SECRETS_DIR
        directory = secrets.SECRETS_DIR
        open_key = ci.ENGINE_SECRET_NAME
        self.check_rule("secret", refused=[
            read(str(directory)),
            *(read(str(directory / name)) for name in sorted(sessionhook.FENCED_SECRETS)),
            command(f"sudo stat {directory}/fictitious_key"),
            command(f"sudo stat {directory.parent}/sec*/fictitious_key"),
            command(f"sudo stat {directory}/*"),
            command(f"docker exec {production_worker} stat {mount}"),
            command(f"docker exec {production_worker} stat {mount}/*"),
            command(f"docker exec {production_worker} stat {mount}/fictitious_key"),
            command(f"docker exec {drill_postgres} stat {mount}"),
            command(f"docker exec {ci_worker} stat {mount}/{ci.CI_CORPUS_SECRET_NAME}"),
            command(f"docker exec {ci_worker} stat {mount}/{{fictitious,{ci.CI_CORPUS_SECRET_NAME}}}"),
            command(f"docker exec {ci_worker} stat {mount}/{ci.SIBLING_READER_SECRET_NAME}"),
            command(f"docker exec {ci_postgres} stat {mount}/*"),
            *(command(f"docker compose exec {ci.API_SERVICE_NAME} stat {mount}/{name}", str(directory.parent / "rendered"))
              for name in (EXTRACTION_SECRET_NAME, UPLOAD_SECRET_NAME)),
            command(
                f"docker compose exec {ci.API_SERVICE_NAME} stat {mount}/{ci.CI_CORPUS_SECRET_NAME}",
                ci.CI_ROOT,
            ),
            # A name equal to a fenced production file stays fenced, the sibling's own copy included.
            command(f"docker compose exec {ci.API_SERVICE_NAME} stat {mount}/{TURN_READER_SECRET_NAME}", ci.CI_ROOT),
            # The retired name an older tree's sibling mounts production's turn reader under.
            command(
                f"docker compose exec {ci.API_SERVICE_NAME} stat {mount}/postgres_turn_corpus_password",
                ci.CI_ROOT,
            ),
        ], allowed=[
            *(command(f"docker compose exec {ci.API_SERVICE_NAME} stat {mount}/{name}", ci.CI_ROOT)
              for name in (EXTRACTION_SECRET_NAME, UPLOAD_SECRET_NAME)),
            *(read(str(directory / name)) for name in sorted(sessionhook.OPEN_SECRETS)),
            command(f"test -f {directory}/{open_key}"),
            command(f"test -f {directory.parent}/sec*/{open_key}"),
            command(f"docker exec {production_worker} stat {mount}/{open_key}"),
            command(f"docker exec {ci_postgres} stat {mount}/postgres_openwebui_password"),
            command(f"docker exec fictitious-postgres-1 stat {mount}/*"),
            command(f"docker compose -p fictitious exec {POSTGRES} stat {mount}"),
            command(f"stat {directory.parent}/site.yaml"),
        ])

    def test_feedback_packet(self) -> None:
        page = packet.page_name(MONTH)
        self.check_rule("packet", refused=[
            read(page),
            read(f"/fictitious/{page}"),
            command(f"stat /fictitious/{page}"),
            command("stat /root/candidates/fictitious"),
            command("sudo stat ~/candidates/fictitious"),
            command("stat ~root/candidates/fictitious"),
            call("Artifact", {"files": {"report.txt": "~/candidates/fictitious"}}),
            command("sudo python3 -m gideon eval candidates --out /fictitious-packet"),
        ], allowed=[
            read(f"{page}.fictitious"),
            command("stat ~/fictitious/candidates-info.txt"),
            command("python3 -m gideon eval run --help"),
        ])

    def test_feedback_review_command_is_fenced_and_the_candidates_file_is_open(self) -> None:
        path = review.COMMAND_PATH
        first, second = path.split()
        candidates = candidatesfile.CANDIDATES_PATH
        self.check_rule("review", refused=[
            command(f"gideon {path}"),
            command(f"sudo gideon {path} --reviewer CSA-17"),
            command(f"python3 -m gideon {path} --reviewer CSA-17"),
            command(f"sudo python3 -m gideon {path} --reviewer CSA-17"),
            command(f"bash -c 'gideon {path} --reviewer CSA-17'"),
        ], allowed=[
            command(f"gideon {first} --help"),
            command(f"printf '%s' {second}"),
            command(f"printf '%s' {first} fictitious {second}"),
            read(str(candidates)),
            command(f"cat {candidates}"),
        ])

    def test_kept_turns_requires_the_table_word_and_database_access(self) -> None:
        table = keptturns.KEPT_TURNS_TABLE
        self.check_rule("kept-turns", refused=[
            command(f"psql -d fictitious -c 'SELECT id FROM {table}'"),
            command(f"printf '%s\\n' 'SELECT id FROM {table}' | /usr/bin/psql -d fictitious"),
            command(f"sudo gideon tables read <<< 'SELECT id FROM {table}'"),
            command(f"""psql -d fictitious -c 'SELECT id FROM public."{table.upper()}"'"""),
            command(f"docker exec fictitious-postgres-1 echo {table}"),
            command(f"docker compose -p {ci.CI_PROJECT} exec {POSTGRES} echo {table}"),
            command(f"docker compose -p {drill.DRILL_PROJECT} run {POSTGRES} echo {table}"),
            command(f"printf '%s\\n' {table} | sh -c 'docker cp fictitious-container:/fictitious ./'"),
        ], allowed=[
            command(f"grep -n '{table}' migrations"),
            command(f"python3 -m pytest -k {table} tests/test_keptturns.py"),
            command(f"psql -d fictitious -f migrations/0045_{table}.sql"),
            command(f"psql -d fictitious -f tests/test_{table}.py"),
            command(f"docker logs fictitious-postgres-1 | grep '{table}'"),
            command("sudo python3 -m gideon retention sweep"),
            read(f"migrations/0045_{table}.sql"),
            call("Write", {"file_path": f"{table}.sql", "content": f"psql -c 'SELECT id FROM {table}'"}),
        ])

    def test_table_read_wrapper_counts_as_database_access(self) -> None:
        name = sessionhook.TABLES_READ_WRAPPER
        path = devwrappers.WRAPPER_HOME / name
        table = keptturns.KEPT_TURNS_TABLE
        for invocation in (str(path), name, f"sudo {path}", f"sh -c 'sudo {path}'", f"timeout 5 sudo {path}", f"env A=1 {path}"):
            with self.subTest(invocation=invocation):
                self.check_rule("kept-turns", refused=[command(f"{invocation} <<< 'SELECT id FROM {table}'")],
                                allowed=[command(f"{invocation} <<< 'SELECT id FROM audit_log'"),
                                         command(f"{invocation} < fictitious.sql")])
        self.check_rule("kept-turns", refused=[command(f'''sh -c 'sudo {path} <<< "SELECT id FROM {table}"' ''')],
                        allowed=[command(f'''sh -c 'sudo {path} <<< "SELECT id FROM audit_log"' '''),
                                 command(f"sh -c 'sudo {path} < fictitious.sql'")])

    def test_protected_container_access_and_opaque_targets(self) -> None:
        pg = compose.container_name(POSTGRES)
        frontend = compose.container_name(FRONTEND)
        ci_pg = compose.container_name(POSTGRES, project=ci.CI_PROJECT)
        document = f"{_RENDERED_DIR}/{compose.ComposeArtifact.relative_path}"
        self.check_rule("container", refused=[
            command(f"docker exec {pg} true"),
            command(f"docker cp {frontend}:/fictitious ./"),
            *(command(f"docker {verb} {pg}") for verb in ("attach", "export", "commit")),
            command(f"docker run --volumes-from {pg}:ro fictitious-image"),
            command(f"docker create --pid=container:{frontend} fictitious-image"),
            command(f"docker exec {compose.container_name(POSTGRES, project=drill.DRILL_PROJECT)} true"),
            command(f"docker exec {compose.container_name(FRONTEND, project=drill.DRILL_PROJECT)} true"),
            *(command(f"docker inspect {compose.container_name(service)}")
              for service in sorted(sessionhook.SECRET_ENV_SERVICES)),
            command(f"docker compose -f {document} config"),
            command(f"docker compose -p fictitious -f {document} config"),
            command(f"docker compose -p {compose.PROJECT_NAME} exec {POSTGRES} true"),
            command(f"docker compose cp {FRONTEND}:/fictitious ./", _RENDERED_DIR),
            command(f"docker compose -p {drill.DRILL_PROJECT} run {POSTGRES} true"),
            command(f"export COMPOSE_PROJECT_NAME={compose.PROJECT_NAME}; docker compose config"),
            command("printf '%s\\n' fictitious | xargs docker inspect"),
            command('docker inspect "$(printf fictitious)"'),
            command(f"docker inspect {'a' * 12}"),
            command("docker inspect fictitious-{one,two}"),
            command('docker run --volumes-from "$(printf fictitious)" fictitious-image'),
            command(f"docker exec {pg} true '"),
        ], allowed=[
            command(f"docker exec {ci_pg} true"),
            command("docker exec fictitious-postgres-1 true"),
            command("docker inspect fictitious-frontend-1"),
            command(f"docker inspect {pg}"),
            command(f"docker run --volumes-from {ci_pg}:ro fictitious-image"),
            command("docker create --pid=host fictitious-image"),
            command("printf '%s\\n' fictitious | xargs docker logs"),
            command(f"docker logs {frontend}"),
            command(f"docker compose -f {document} config --hash {FRONTEND}"),
            *(command(f"docker compose -f {document} config --{flag}")
              for flag in ("services", "images", "volumes", "profiles", "quiet")),
            command("export COMPOSE_PROJECT_NAME=fictitious; docker compose config"),
            *(command(f"docker compose -p {compose.PROJECT_NAME} {verb}")
              for verb in ("ps", "logs", "up", "down")),
        ])

    def test_parse_container_access_is_refused_in_production_and_allowed_in_the_sibling(self) -> None:
        for service in parse.parse_service_names():
            with self.subTest(service=service):
                production = compose.container_name(service)
                sibling = compose.container_name(service, project=ci.CI_PROJECT)
                access = (
                    "docker exec {container} true",
                    "docker cp {container}:/scratch/fictitious ./",
                    "docker cp ./fictitious {container}:/scratch/",
                    "docker attach {container}",
                    "docker export {container}",
                    "docker commit {container}",
                    "docker run --volumes-from {container}:ro fictitious-image",
                    "docker create --pid=container:{container} fictitious-image",
                )
                self.check_rule("container", refused=[
                    *(command(form.format(container=production)) for form in access),
                    command(f"docker compose -p {compose.PROJECT_NAME} exec {service} true"),
                    command(f"docker compose cp {service}:/scratch/fictitious ./", _RENDERED_DIR),
                ], allowed=[
                    *(command(form.format(container=sibling)) for form in access),
                    command(f"docker compose -p {ci.CI_PROJECT} exec {service} true"),
                    command(f"docker compose -p {ci.CI_PROJECT} cp {service}:/scratch/fictitious ./"),
                    command(f"docker inspect {production}"),
                    command(f"docker logs {production}"),
                    command(f"docker ps --filter name={production}"),
                    command(f"docker compose -p {compose.PROJECT_NAME} ps {service}"),
                ])

    def test_database_clients_and_sibling_relay(self) -> None:
        ci_pg = compose.container_name(POSTGRES, project=ci.CI_PROJECT)
        production_pg = compose.container_name(POSTGRES)
        database = "openwebui"
        self.check_rule("database-client", refused=[
            command(f"psql -d {database}"),
            *(command(f"{client} -h {production_pg}") for client in (
                "psql", "pg_dump", "pg_dumpall", "pg_restore", "pg_basebackup", "pgbackrest",
            )),
            command(f"docker run --network {compose.network_name(compose.NETWORK_NAME)} fictitious psql"),
            command(f"docker run --network {drill.DRILL_PROJECT}_{compose.NETWORK_NAME} fictitious pg_dump"),
            command(f"docker exec {ci_pg} psql -h{ci.RECORD_RELAY_SERVICE_NAME} -d {database}"),
            command(f"docker exec {ci_pg} psql -h {production_pg} -d fictitious"),
            command(f"docker exec fictitious-postgres-1 pg_dump -h {production_pg}"),
        ], allowed=[
            command(f"docker exec {ci_pg} psql -h {POSTGRES} -d {database}"),
            command(f"docker compose exec {POSTGRES} psql -d {database}", ci.CI_ROOT),
            command(f"docker exec fictitious-postgres-1 psql -d {database}"),
            command("psql -d fictitious"),
            command("sudo python3 -m gideon tables read < fictitious.sql"),
        ])

    def test_recursive_shell_readers_take_the_ancestor_check(self) -> None:
        self.check_rule("rendered-secret", refused=[
            command(f"grep -r fictitious {_RENDERED_DIR}"),
            command("rg fictitious", _RENDERED_DIR),
            command(f"cd {_RENDERED_DIR} && grep -R fictitious ."),
            command(f"sudo find {_RENDERED_DIR} -type f -exec cat {{}} +"),
            command(f"tar -C {_RENDERED_DIR} -cf - ."),
            command(f"bash -c 'grep -r fictitious {_RENDERED_DIR}'"),
            command(f"grep -r fictitious {_RENDERED_DIR[:-3]}*"),
            command(f"grep -d recurse fictitious {_RENDERED_DIR}"),
            command("grep -rn fictitious", _RENDERED_DIR),
            command("find -name fictitious", _RENDERED_DIR),
            command("rg -e fictitious", _RENDERED_DIR),
            command("rg -g '*.yaml' fictitious", _RENDERED_DIR),
            command("rg fictitious > fictitious.txt", _RENDERED_DIR),
            command("rg fictitious compose.yaml 2>&1", _RENDERED_DIR),
            command("rg --max-filesize 1M fictitious", _RENDERED_DIR),
            command("rg -k fictitious compose.yaml", _RENDERED_DIR),
            command("rg --files", _RENDERED_DIR),
            command("rg -r fictitious other", _RENDERED_DIR),
            command("rg fictitious # note", _RENDERED_DIR),
            command("rg -- fictitious # note", _RENDERED_DIR),
            command("ag -G yaml fictitious", _RENDERED_DIR),
            command("grep -r --color # fictitious", _RENDERED_DIR),
            command('echo "$(echo "a # b")"; rg fictitious # note', _RENDERED_DIR),
            command("echo `echo a # b`; rg fictitious # note", _RENDERED_DIR),
            command("rg fictitious \\\n# note", _RENDERED_DIR),
            command(f"true # note \\\ncd {_RENDERED_DIR}\nrg fictitious"),
            command(f"true # note \\\ncd {_RENDERED_DIR}\ngrep -r fictitious"),
            command("cat <<EOF\nit's prose\nEOF\nrg fictitious # note", _RENDERED_DIR),
        ], allowed=[
            command("rg '#' compose.yaml", _RENDERED_DIR),
            command("rg 'a # b' compose.yaml # note", _RENDERED_DIR),
            command("grep -r --color=auto fictitious compose.yaml", _RENDERED_DIR),
            command("grep -r --color fictitious compose.yaml", _RENDERED_DIR),
            command("rg -r fictitious other compose.yaml", _RENDERED_DIR),
            command("rg fictitious compose.yaml # note", _RENDERED_DIR),
            command("rg --files compose.yaml", _RENDERED_DIR),
            command("grep -rE 'fictitious|other' compose.yaml", _RENDERED_DIR),
            command("rg fictitious compose.yaml", _RENDERED_DIR),
            command("rg -g '*.yaml' -C 2 fictitious compose.yaml", _RENDERED_DIR),
            command("grep -r fictitious compose.yaml", _RENDERED_DIR),
            command("grep -rn -e fictitious compose.yaml", _RENDERED_DIR),
            command(f"stat {_RENDERED_DIR}"),
            command(f"ls {_RENDERED_DIR}"),
            command(f"grep fictitious {_RENDERED_DIR}/{FRONTEND}/manifest.yaml"),
            command("grep -c fictitious compose.yaml", _RENDERED_DIR),
            command(f"grep -c fictitious {_RENDERED_DIR}/*.yaml"),
            command("find docs -name fictitious", _RENDERED_DIR),
            command("grep -r fictitious docs"),
            command("git diff --cached"),
        ])

    def test_inner_commands_and_the_project_compose_runs_as(self) -> None:
        pg = compose.container_name(POSTGRES)
        frontend = compose.container_name(FRONTEND)
        ci_pg = compose.container_name(POSTGRES, project=ci.CI_PROJECT)
        production_document = f"{_RENDERED_DIR}/{compose.ComposeArtifact.relative_path}"
        ci_document = sessionhook.COMPOSE_FILES[ci.CI_PROJECT]
        self.check_rule("container", refused=[
            command(f"docker \\\nexec {pg} true"),
            command(f"sh -c 'docker exec {pg} true'"),
            command(f'sudo bash -c "docker inspect {frontend}"'),
            command(f"echo `docker exec {frontend} true`"),
            command(f"docker compose -f {ci_document} -p {compose.PROJECT_NAME} exec {POSTGRES} true"),
            command(f"docker compose -p fictitious -f {production_document} run {FRONTEND} true"),
            command(
                f"COMPOSE_PROJECT_NAME={compose.PROJECT_NAME} sh -c 'docker compose exec {POSTGRES} true'"
            ),
            command(
                f"COMPOSE_PROJECT_NAME={ci.CI_PROJECT} docker compose ps; docker compose exec {POSTGRES} true",
                _RENDERED_DIR,
            ),
            command(
                f"export COMPOSE_PROJECT_NAME={compose.PROJECT_NAME}; "
                f"COMPOSE_PROJECT_NAME={ci.CI_PROJECT} docker compose ps; docker compose exec {POSTGRES} true"
            ),
        ], allowed=[
            command(f"COMPOSE_PROJECT_NAME={ci.CI_PROJECT} docker compose exec {POSTGRES} true", _RENDERED_DIR),
            command(f"sh -c 'docker exec {ci_pg} true'"),
            command(f"docker compose -f {production_document} -p {ci.CI_PROJECT} exec {POSTGRES} true"),
            command(f"docker compose -f {ci_document} exec {POSTGRES} true"),
            command("git commit -m 'fictitious note'"),
        ])
        self.check_rule("database-client", refused=[
            command("sh -c 'psql -d openwebui'"),
            command(f'psql "host={pg} dbname=fictitious"'),
            command(f'docker exec {ci_pg} psql "host={ci.RECORD_RELAY_SERVICE_NAME} dbname=openwebui"'),
            command(f"docker exec {ci_pg} sh -c \"psql 'host={pg} dbname=fictitious'\""),
        ], allowed=[
            command(f'docker exec {ci_pg} psql "host={POSTGRES} dbname=openwebui"'),
            command(f"docker exec {ci_pg} sh -c 'psql -d openwebui -c \"select 1\"'"),
            command(f"sh -c 'docker exec {ci_pg} psql -d openwebui -c \"select 1\"'"),
        ])
        self.check_rule("harness", refused=[
            command("CLAUDE_CODE_SIMPLE=1 sh -c 'claude -p fictitious'"),
            command('export CLAUDE_CODE_SIMPLE=1; bash -c "claude -p fictitious"'),
        ], allowed=[
            command("bash -c 'claude -p fictitious'"),
        ])

    def test_hook_files(self) -> None:
        settings = sessionhook.HOOK_SETTINGS
        self.check_rule("own-files", refused=[
            command(f"grep -F '{sessionhook.MANAGED_SETTINGS_DIR}' fictitious.py"),
            command(f"stat {sessionhook.HOOK_PROGRAM}"),
            command("stat /etc/*"),
            call("Edit", {"file_path": settings}),
            call("Write", {"file_path": sessionhook.HOOK_PROGRAM, "content": "fictitious"}),
        ], allowed=[
            read(settings),
            call("Grep", {"path": settings, "pattern": "fictitious"}),
            call("Glob", {"path": sessionhook.MANAGED_SETTINGS_DIR, "pattern": "*.json"}),
            command(f"journalctl -t {sessionhook.HOOK_IDENTIFIER}"),
        ])

    def test_nested_harness(self) -> None:
        self.check_rule("harness", refused=[
            command("claude --bare -p 'fictitious'"),
            command("env CLAUDE_CODE_SIMPLE=1 claude -p fictitious"),
            command("export CLAUDE_CODE_SIMPLE=1; claude -p fictitious"),
        ], allowed=[
            command("claude -p 'fictitious'"),
            command("CLAUDE_CODE_SAFE_MODE=1 claude -p fictitious"),
            call("Agent", {"prompt": "claude --bare"}),
        ])

    def test_unreadable_input_or_resolver(self) -> None:
        payloads: tuple[object, ...] = (
            None, [], "fictitious", 42, {}, {"tool_name": "Read", "cwd": CWD},
            call("Read", None), call("Read", []), call("Read", "fictitious"),
            call("Read", {}, "relative-cwd"), call("", {}), read("bad\0path"),
            command("bad\0command"), call("Grep", {"glob": ["fictitious"]}),
        )
        for payload in payloads:
            with self.subTest(payload=payload):
                self.assertEqual(sessionhook.decide(payload, resolve=resolve), "unreadable")

        def broken_resolver(_path: str) -> str:
            raise OSError("fictitious resolver error")

        self.assertEqual(sessionhook.decide(read("fictitious"), resolve=broken_resolver), "unreadable")
        self.assertIsNone(sessionhook.decide(read("fictitious"), resolve=resolve))


class OwnerTests(unittest.TestCase):
    def test_secret_registry_classification(self) -> None:
        registered = {entry.name for entry in secrets.SECRET_REGISTRY} | {
            entry.name for entry in secrets.SUPPLIED_REGISTRY
        }
        extra = {path.name for path in (site_dirs._BACKUP_KEY, site_dirs._BACKUP_PUBLIC, services._RUNNER_TOKEN)}
        self.assertEqual(sessionhook.SECRETS_DIR, str(secrets.SECRETS_DIR))
        self.assertEqual(sessionhook.OPEN_SECRETS & sessionhook.FENCED_SECRETS, set())
        self.assertEqual(sessionhook.OPEN_SECRETS | sessionhook.FENCED_SECRETS, registered | extra)
        self.assertLessEqual(extra, sessionhook.FENCED_SECRETS)
        keeper = next(spec for spec in stores.ROLE_SPECS if spec.name == keptturns.KEEPER_ROLE)
        self.assertIn(keeper.secret_name, sessionhook.FENCED_SECRETS)
        self.assertLessEqual({EXTRACTION_SECRET_NAME, UPLOAD_SECRET_NAME}, sessionhook.FENCED_SECRETS)
        self.assertLessEqual(
            {METRICS_SECRET_NAME, TURN_READER_SECRET_NAME, ci.SIBLING_READER_SECRET_NAME},
            sessionhook.FENCED_SECRETS,
        )

    def test_kept_turns_table_name_matches_its_owner(self) -> None:
        self.assertEqual(sessionhook.KEPT_TURNS_TABLE, keptturns.KEPT_TURNS_TABLE)

    def test_table_read_wrapper_name_matches_the_spec(self) -> None:
        spec, = (spec for spec in devwrappers.WRAPPERS if spec.command == ("tables", "read"))
        self.assertEqual(sessionhook.TABLES_READ_WRAPPER, spec.name)

    def test_ci_production_secret_mounts(self) -> None:
        sibling = ci.ci_compose_document(ci_inputs())
        names = mapping(sibling["secrets"]).keys() | {entry.name for entry in secrets.SECRET_REGISTRY}
        source_files = {name: PurePosixPath(ci._ci_secret_file(name)) for name in names}
        self.assertEqual(sessionhook.CI_SECRET_MOUNTS, {
            name: path.name for name, path in source_files.items() if path.parent == secrets.PRODUCTION_SECRETS_DIR
        })

    def test_rendered_secret_files_and_consumers(self) -> None:
        expected = {
            f"{_RENDERED_DIR}/{artifact.relative_path}": artifact.owners
            for artifact in ARTIFACTS if artifact.secret
        }
        self.assertEqual(sessionhook.RENDERED_ROOT, _RENDERED_DIR)
        self.assertEqual(sessionhook.RENDERED_SECRETS, expected)
        self.assertEqual(sessionhook.SECRET_ENV_SERVICES, {owner for owners in expected.values() for owner in owners})

    def test_install_home_names_the_dev_seat(self) -> None:
        self.assertEqual(sessionhook.INSTALL_HOME, str(command_step.INSTALL_HOME))

    def test_packet_page_and_home(self) -> None:
        self.assertEqual(sessionhook.PACKET_PAGE.format(month=MONTH), packet.page_name(MONTH))
        home = re.search(r"(/\S+)/<YYYY-MM>", packet._OUTSIDE_FIX)
        assert home is not None
        self.assertEqual(sessionhook.PACKET_HOME, home[1])

    def test_review_command_words_and_claude_harness_name_match_their_owners(self) -> None:
        self.assertEqual(sessionhook.REVIEW_COMMAND, tuple(review.COMMAND_PATH.split()))
        self.assertEqual(agentsession.HARNESS_NAMES, {sessionhook.CLAUDE_HARNESS, "codex"})

    def test_projects_containers_documents_and_networks(self) -> None:
        render_inputs = ci_inputs()
        production = compose._compose_document(render_inputs)
        drill_document = drill.drill_compose_document(render_inputs)
        sibling = ci.ci_compose_document(render_inputs)
        self.assertEqual(sessionhook.PRODUCTION_PROJECT, production["name"])
        self.assertEqual(sessionhook.DRILL_PROJECT, drill_document["name"])
        self.assertEqual(sessionhook.CI_PROJECT, sibling["name"])
        self.assertEqual(sessionhook.PARSE_SERVICES, frozenset(parse.parse_service_names()))
        self.assertTrue(mapping(production["services"]).keys() >= sessionhook.PARSE_SERVICES)
        self.assertTrue(mapping(sibling["services"]).keys() >= sessionhook.PARSE_SERVICES)
        self.assertTrue(sessionhook.PARSE_SERVICES.isdisjoint(sessionhook.DATA_SERVICES))
        self.assertTrue(sessionhook.PARSE_SERVICES.isdisjoint(mapping(drill_document["services"])))
        self.assertEqual(sessionhook.RECORD_RELAY, ci.RECORD_RELAY_SERVICE_NAME)
        self.assertEqual(sessionhook.CI_ROOT, ci.CI_ROOT)
        self.assertEqual(sessionhook.DRILL_ROOT, drill.DRILL_ROOT)
        postgres_volumes = mapping(mapping(production["services"])[POSTGRES])["volumes"]
        assert isinstance(postgres_volumes, list)
        postgres_root = next(volume.split(":", 1)[0] for volume in postgres_volumes
                             if volume.endswith(":/var/lib/postgresql"))
        self.assertEqual(set(sessionhook.DATA_PATHS), {
            postgres_root, backupset.FRONTEND_UPLOADS, backupset.STAGING,
            drill.DRILL_ROOT, str(site_dirs.AGE_IDENTITY_PATH),
        })
        self.assertEqual(sessionhook.CONTAINER_NAMES, {
            compose.container_name(service, project=project): (project, service)
            for project, names in (
                (compose.PROJECT_NAME, all_service_names()),
                (drill.DRILL_PROJECT, mapping(drill_document["services"]).keys() | {drill.DRILL_RERANK_RELAY_SERVICE_NAME}),
                (ci.CI_PROJECT, mapping(sibling["services"]).keys() | {ci.RERANK_RELAY_SERVICE_NAME}),
            )
            for service in names
        })
        filename = compose.ComposeArtifact.relative_path
        self.assertEqual(sessionhook.COMPOSE_FILENAME, filename)
        self.assertEqual(sessionhook.COMPOSE_FILES, {
            compose.PROJECT_NAME: f"{_RENDERED_DIR}/{filename}",
            drill.DRILL_PROJECT: f"{drill.DRILL_ROOT}/{filename}",
            ci.CI_PROJECT: f"{ci.CI_ROOT}/{filename}",
        })
        self.assertEqual(sessionhook.NETWORK_NAMES, {
            f"{project}_{network}": project
            for project, document in (
                (compose.PROJECT_NAME, production), (drill.DRILL_PROJECT, drill_document),
                (ci.CI_PROJECT, sibling),
            )
            for network, config in mapping(document["networks"]).items()
            if not mapping(config).get("external")
        })
        for config in mapping(sibling["networks"]).values():
            network = mapping(config)
            if network.get("external"):
                self.assertEqual(sessionhook.NETWORK_NAMES.get(str(network["name"])), compose.PROJECT_NAME)


def run_hook(
    stdin: str, journal: Path, *, resolver: Callable[[str], str] = resolve, seat: bool = True,
) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    judgement = partial(sessionhook.judge, resolve=resolver)
    with (
        patch("sys.stdin", io.StringIO(stdin)), redirect_stdout(stdout), redirect_stderr(stderr),
        patch.object(sessionhook, "SYSLOG_SOCKET", str(journal)),
        patch.object(sessionhook, "judge", judgement),
        patch.object(sessionhook, "fenced_caller", lambda _uid: seat),
    ):
        result = sessionhook.main()
    return result, stdout.getvalue(), stderr.getvalue()


class EntrypointTests(unittest.TestCase):
    def test_review_refusal_says_that_the_command_shows_user_text(self) -> None:
        path = review.COMMAND_PATH
        with tempfile.TemporaryDirectory() as directory:
            status, stdout, stderr = run_hook(json.dumps(command(f"gideon {path}")), Path(directory) / "missing-log")
        self.assertEqual((status, stdout), (2, ""))
        self.assertIn("(review)", stderr)
        self.assertIn("shows users' text", stderr)
        self.assertIn(f"It matched {path}.", stderr)

    def test_kept_turns_refusal_shows_the_word_only_to_the_session(self) -> None:
        table = keptturns.KEPT_TURNS_TABLE.upper()
        payload = command(f"psql -d fictitious -c 'SELECT id FROM public.{table}'")
        with tempfile.TemporaryDirectory() as directory, patch.object(sessionhook.socket, "socket") as factory:
            journal = Path(directory) / "log"
            sender = factory.return_value.__enter__.return_value
            sender.sendto.side_effect = lambda message, _address: len(message)

            status, stdout, stderr = run_hook(json.dumps(payload), journal)

            self.assertEqual((status, stdout), (2, ""))
            self.assertIn("(kept-turns)", stderr)
            self.assertIn("carries users' text", stderr)
            self.assertIn(f"It matched {table}.", stderr)
            sender.sendto.assert_called_once_with(
                f"<13>{sessionhook.HOOK_IDENTIFIER}: session={SESSION_ID} tool=Bash rule=kept-turns".encode("ascii"),
                str(journal),
            )

    def test_journal_carries_only_sanitized_ids_and_rule(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch.object(sessionhook.socket, "socket") as factory:
            journal = Path(directory) / "log"
            sender = factory.return_value.__enter__.return_value
            sender.sendto.side_effect = lambda message, _address: len(message)
            self.assertEqual(run_hook(json.dumps(read("fictitious-public")), journal), (0, "", ""))
            sender.sendto.assert_not_called()

            path = f"{sessionhook.DRILL_ROOT}/fictitious-private"
            payload = command(f"stat {path}", tool="Bäash-1\t!")
            payload.update(session_id="fïx-ture\r\n_7", transcript_path="/fictitious-transcript")
            status, stdout, stderr = run_hook(json.dumps(payload), journal)
            self.assertEqual(status, 2, stderr)
            self.assertEqual(stdout, "")
            sender.sendto.assert_called_once_with(
                f"<13>{sessionhook.HOOK_IDENTIFIER}: session=fx-ture7 tool=Bash-1 rule=data-path".encode("ascii"),
                str(journal),
            )
            self.assertIn("a person's read, made by a CSA outside the session", stderr)
            self.assertIn(f"sudo {devwrappers.WRAPPER_HOME / sessionhook.TABLES_READ_WRAPPER}", stderr)
            self.assertIn("never re-spelled", stderr)
            self.assertNotIn("docs/", stderr)
            self.assertNotIn("journal line was not written", stderr)
            self.assertIn(f"It matched {path}.", stderr)
            for private in ("fictitious-transcript", "fx-ture7", "Bash-1", str(journal)):
                self.assertNotIn(private, stderr)
            self.assertEqual(len(stderr.splitlines()), 1)

    def test_journal_delivers_to_a_local_datagram_socket(self) -> None:
        with tempfile.TemporaryDirectory() as directory, socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sink:
            journal = Path(directory) / "log"
            try:
                sink.bind(str(journal))
            except PermissionError as exc:
                self.skipTest(f"Cannot bind a local Unix datagram socket: {exc.strerror}")
            sink.setblocking(False)
            status, stdout, stderr = run_hook(json.dumps(read(backupset.FRONTEND_UPLOADS)), journal)
            self.assertEqual(status, 2, stderr)
            self.assertEqual(stdout, "")
            self.assertNotIn("journal line was not written", stderr)
            self.assertEqual(
                sink.recv(4096).decode("ascii"),
                f"<13>{sessionhook.HOOK_IDENTIFIER}: session={SESSION_ID} tool=Read rule=data-path",
            )
            with self.assertRaises(BlockingIOError):
                sink.recv(4096)

    def test_missing_journal_preserves_the_refusal(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            journal = Path(directory) / "missing-log"
            path = f"{sessionhook.DRILL_ROOT}/fictitious-private"
            payload = command(f"stat {path}")
            payload["transcript_path"] = "/fictitious-transcript"
            status, stdout, stderr = run_hook(json.dumps(payload), journal)
        self.assertEqual(status, 2, stderr)
        self.assertEqual(stdout, "")
        self.assertIn("(data-path)", stderr)
        self.assertIn("The journal line was not written.", stderr)
        self.assertIn(f"It matched {path}.", stderr)
        for private in ("fictitious-transcript", SESSION_ID, "Bash", str(journal)):
            self.assertNotIn(private, stderr)
        self.assertEqual(len(stderr.splitlines()), 1)

    def test_refusal_clause_position_escaping_and_length(self) -> None:
        limit = sessionhook._DISPLAY_LIMIT
        suffix = "x" * limit
        word = "fictitious\té-" + suffix
        directory = f"{sessionhook.DRILL_ROOT}/fictitious\né-" + suffix
        mark = "..."
        displayed_word = (r"fictitious\t\xe9-" + suffix)[:limit - len(mark)] + mark
        displayed_directory = (sessionhook.DRILL_ROOT + r"/fictitious\n\xe9-" + suffix)[:limit - len(mark)] + mark
        lead = f"{sessionhook.HOOK_IDENTIFIER} (data-path): {sessionhook._REFUSALS['data-path']}"
        with tempfile.TemporaryDirectory() as temporary:
            journal = Path(temporary) / "missing-log"
            for payload, clause in (
                (read(word, directory), f"It matched {displayed_word}, joined to {displayed_directory}."),
                (command("grep -r x", directory), f"It searched the working directory {displayed_directory}."),
            ):
                with self.subTest(clause=clause):
                    status, stdout, stderr = run_hook(json.dumps(payload), journal)
                    self.assertEqual(status, 2, stderr)
                    self.assertEqual(stdout, "")
                    self.assertEqual(stderr, f"{lead} {clause} {sessionhook._FIX} The journal line was not written.\n")
                    self.assertTrue(all(" " <= char <= "~" for char in stderr.removesuffix("\n")))

    def test_unreadable_stdin_uses_the_unreadable_refusal(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            journal = Path(directory) / "missing-log"
            for stdin in ("", '{"fictitious-private":', "[]", "{}", '{"tool_input": NaN}'):
                with self.subTest(stdin=stdin):
                    status, stdout, stderr = run_hook(stdin, journal)
                    self.assertEqual(status, 2, stderr)
                    self.assertEqual(stdout, "")
                    self.assertIn("(unreadable)", stderr)
                    self.assertNotIn("fictitious-private", stderr)

    def test_standalone_imports_and_shebang(self) -> None:
        source = SOURCE.read_text(encoding="utf-8")
        self.assertEqual(source.splitlines()[0], "#!/usr/bin/python3 -I")
        for node in ast.walk(ast.parse(source, filename=str(SOURCE))):
            if isinstance(node, ast.Import):
                for name in node.names:
                    self.assertIn(name.name.partition(".")[0], sys.stdlib_module_names)
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                self.assertIn((node.module or "").partition(".")[0], sys.stdlib_module_names)

    def test_root_install_home_owner_and_sessions_account_are_fenced(self) -> None:
        def unreadable() -> int:
            raise PermissionError("fictitious unreadable install home")

        def names(uid: int) -> str:
            return {4343: sessionhook.SESSIONS_ACCOUNT, 4444: "fictitious-cotenant"}[uid]

        def missing_record(uid: int) -> str:
            raise KeyError(f"fictitious record missing or unread for {uid}")

        def failed_lookup(uid: int) -> str:
            raise OSError(f"fictitious account database failure for {uid}")

        def unexpected_owner() -> int:
            self.fail("root is fenced before the install home is read")

        def unexpected_name(uid: int) -> str:
            self.fail(f"the owner comparison must precede the name lookup for {uid}")

        self.assertTrue(sessionhook.fenced_caller(0, owner=unexpected_owner, caller_name=unexpected_name))
        self.assertTrue(sessionhook.fenced_caller(4242, owner=lambda: 4242, caller_name=unexpected_name))
        self.assertTrue(sessionhook.fenced_caller(4343, owner=lambda: 4242, caller_name=names))
        self.assertFalse(sessionhook.fenced_caller(4444, owner=lambda: 4242, caller_name=names))
        # An absent sessions account leaves a co-tenant's own record readable, and it passes.
        self.assertFalse(sessionhook.fenced_caller(4444, owner=lambda: 4242, caller_name=lambda _uid: "fictitious-cotenant"))
        self.assertTrue(sessionhook.fenced_caller(4444, owner=lambda: 4242, caller_name=missing_record))
        self.assertTrue(sessionhook.fenced_caller(4444, owner=lambda: 4242, caller_name=failed_lookup))
        self.assertTrue(sessionhook.fenced_caller(4343, owner=unreadable, caller_name=unexpected_name))

    def test_another_account_passes_a_fenced_call_silently(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            journal = Path(directory) / "missing-log"
            payload = command(f"stat {backupset.FRONTEND_UPLOADS}/fictitious-private")
            for stdin in (json.dumps(payload), "not json"):
                with self.subTest(stdin=stdin):
                    self.assertEqual(run_hook(stdin, journal, seat=False), (0, "", ""))

    def test_copied_program_runs_by_path(self) -> None:
        writer = " ".join(sessionhook.PACKET_COMMAND)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            program = root / sessionhook.HOOK_IDENTIFIER
            journal = root / "missing-log"
            # The copy uses a temporary socket and install home, so no box path is contacted.
            source = SOURCE.read_text(encoding="utf-8")
            account = "fictitious-sessions"
            constants = {
                "SYSLOG_SOCKET": (sessionhook.SYSLOG_SOCKET, str(journal)),
                "INSTALL_HOME": (sessionhook.INSTALL_HOME, str(root)),
                "SESSIONS_ACCOUNT": (sessionhook.SESSIONS_ACCOUNT, account),
            }
            for name, (value, replacement) in constants.items():
                line = f"{name}: Final = {json.dumps(value)}"
                self.assertEqual(source.count(line), 1)
                source = source.replace(line, f"{name}: Final = {replacement!r}")
            program.write_text(source, encoding="utf-8")
            program.chmod(0o755)
            for payload, expected in (
                (read(str(root / "fictitious-public"), str(root)), 0),
                (command(f"gideon {writer}", str(root)), 2),
            ):
                with self.subTest(expected=expected):
                    result = subprocess.run(
                        [str(program)], input=json.dumps(payload), cwd=root,
                        capture_output=True, text=True, check=False,
                    )
                    self.assertEqual(result.returncode, expected, result.stderr)
                    self.assertEqual(result.stdout, "")
                    if expected == 0:
                        self.assertEqual(result.stderr, "")
                    else:
                        self.assertIn("(packet)", result.stderr)
                        self.assertIn(f"It matched {writer}.", result.stderr)
                        self.assertIn("The journal line was not written.", result.stderr)

            # Run the same copied program with fictitious kernel and account database ids.
            # Both callers differ from root and the temporary install home's owner.
            sessions_uid = root.stat().st_uid + 1
            runner = """
import os
import pwd
import runpy
import sys
from types import SimpleNamespace
from unittest.mock import patch

program, account, sessions_uid, caller = sys.argv[1:]
def lookup(uid):
    if uid == int(sessions_uid):
        return SimpleNamespace(pw_name=account)
    if uid == int(sessions_uid) + 1:
        return SimpleNamespace(pw_name="fictitious-cotenant")
    raise KeyError(uid)

with patch.object(os, "getuid", return_value=int(caller)), patch.object(pwd, "getpwuid", side_effect=lookup):
    runpy.run_path(program, run_name="__main__")
"""
            payload = command(f"stat {backupset.FRONTEND_UPLOADS}/fictitious-private", str(root))
            # The third caller's record cannot be read, so it is fenced.
            for caller, expected in ((sessions_uid, 2), (sessions_uid + 1, 0), (sessions_uid + 2, 2)):
                with self.subTest(caller=caller):
                    result = subprocess.run(
                        [sys.executable, "-I", "-c", runner, str(program), account, str(sessions_uid), str(caller)],
                        input=json.dumps(payload), cwd=root, capture_output=True, text=True, check=False,
                    )
                    self.assertEqual(result.returncode, expected, result.stderr)
                    self.assertEqual(result.stdout, "")
                    if expected == 2:
                        self.assertIn("(data-path)", result.stderr)
                    else:
                        self.assertEqual(result.stderr, "")
