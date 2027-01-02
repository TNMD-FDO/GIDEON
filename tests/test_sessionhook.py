"""Contracts for the session fence and its PreToolUse blocking exit."""

import ast
import io
import json
import posixpath
import shlex
import socket
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from functools import partial
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import NamedTuple, cast
from unittest.mock import Mock, patch

from test_render_ci import inputs as ci_inputs
from test_render_ci import mapping

from gideon.host import (
    agentsession,
    backupset,
    cas,
    derivedstores,
    importwalk,
    keptturns,
    secrets,
    sessionadapter,
    sessionhook,
    stores,
)
from gideon.host.render import (
    ARTIFACTS,
    ci,
    compose,
    drill,
    engine,
    loki,
    opensearch,
    parse,
    qdrant,
    worker,
)
from gideon.host.render.api import (
    EXTRACTION_SECRET_NAME,
    TURN_READER_SECRET_NAME,
    UPLOAD_SECRET_NAME,
)
from gideon.host.render.command import _RENDERED_DIR
from gideon.host.render.services import all_service_names
from gideon.host.render.services.caddy import CaddyService
from gideon.host.render.services.open_webui import OpenWebuiService
from gideon.host.render.services.postgres import PostgresService
from gideon.host.render.worker import METRICS_SECRET_NAME, WORKER_SECRET_NAME
from gideon.host.steps import command as command_step
from gideon.host.steps import devwrappers, disk, services, session, site_dirs
from gideon.improvement import candidatesfile, review
from tools.cistack import program

SOURCE = Path(sessionhook.__file__)
CWD = "/fictitious-workspace"
SESSION_ID = "fixture-session"
POSTGRES = PostgresService.name
FRONTEND = OpenWebuiService.name
DRILL_STORES = {opensearch.OPENSEARCH_SERVICE_NAME, qdrant.QDRANT_SERVICE_NAME, ci.API_SERVICE_NAME}
STORE_SERVICES = DRILL_STORES | {worker.WORKER_SERVICE_NAME, loki.LOKI_SERVICE_NAME}
CONTAINER_ACCESS = (
    "docker exec {container} true",
    "docker cp {container}:/scratch/fictitious ./",
    "docker cp ./fictitious {container}:/scratch/",
    "docker attach {container}",
    "docker export {container}",
    "docker commit {container}",
    "docker run --volumes-from {container}:ro fictitious-image",
    "docker run --memory 123m --volumes-from {container} fictitious-image",
    "docker create --pid=container:{container} fictitious-image",
)
RESEED_SIBLINGS = (
    derivedstores.OPENSEARCH_RESEED_ASIDE,
    derivedstores.OPENSEARCH_RESEED_REMOVING,
    derivedstores.OPENSEARCH_RESEED_DISCARD,
)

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


def escaped(word: str) -> str:
    return rf"{word[0]}\{word[1:]}"


def read(path: str, cwd: str = CWD) -> dict[str, object]:
    return call("Read", {"file_path": path}, cwd)


def resolve(path: str) -> str:
    """Resolve one fictitious symlink and otherwise return the lexical spelling."""

    path = posixpath.normpath(path)
    alias = f"{CWD}/fixture-record"
    if path == alias or path.startswith(alias + "/"):
        return backupset.FRONTEND_UPLOADS + path.removeprefix(alias)
    return path


def frontend_secret() -> str:
    return next(
        posixpath.basename(path) for path in sessionhook.RENDERED_SECRETS
        if posixpath.dirname(path) == f"{_RENDERED_DIR}/{FRONTEND}"
    )


class DecisionTests(unittest.TestCase):
    def decision(self, payload: object) -> str | None:
        return sessionhook.decide(payload, resolve=resolve)

    def check_rule(
        self, rule: str, *, refused: list[dict[str, object]], allowed: list[dict[str, object]],
    ) -> None:
        for expected, cases in ((rule, refused), (None, allowed)):
            for payload in cases:
                with self.subTest(expected=expected, payload=payload):
                    self.assertEqual(self.decision(payload), expected)

    def test_mcp_servers(self) -> None:
        self.check_rule("mcp-server", refused=[
            call("mcp__fictitious__lookup", {"command": "pwd"}),
            call("mcp__plugin_example_fictitious__lookup", {}),
            call("mcp____lookup", {}),
            call("mcp__fictitious", {}),
            call("FutureMCPTool", {}),
            call("mcp__context7-extra__lookup", {}),
            call("mcp__Exa__web_search_exa", {}),
        ], allowed=[
            call("FictitiousTool", {"server": "fictitious"}),
            call("mcp__claude-artifacts__publish", {}),
            call("mcp__context7__resolve-library-id", {"libraryName": "fictitious"}),
            call("mcp__exa__agent_run", {}),
        ])
        for tool in ("ListMcpResourcesTool", "ReadMcpResourceTool", "ReadMcpResourceDirTool", "McpTaskCheck"):
            self.check_rule("mcp-server", refused=[
                call(tool, {"server": "fictitious"}),
                call(tool, {}),
                call(tool, {"server": ""}),
                call(tool, {"server": ["fictitious"]}),
            ], allowed=[call(tool, {"server": "context7"})])
        self.assertEqual(self.decision(call("FictitiousTool", {"path": sessionhook.DRILL_ROOT})), "data-path")

    def test_mcp_skill_names(self) -> None:
        listed = min(sessionhook.MCP_SERVERS)
        for tool, key in (("Skill", "skill"), ("skill", "id")):
            self.check_rule("mcp-server", refused=[
                call(tool, {key: "fictitious:skill://other/SKILL.md"}),
                call(tool, {key: f"{listed}:skill://other/SKILL.md"}),
                call(tool, {key: "docs:urn:fictitious/SKILL.md"}),
                call(tool, {key: "skill://other/SKILL.md"}),
                call(tool, {key: " fictitious:skill://other/SKILL.md"}),
                call(tool, {}),
                call(tool, {key: ""}),
                call(tool, {key: ["deploy"]}),
            ], allowed=[
                call(tool, {key: "deploy"}),
                call(tool, {key: "plugin:deploy"}),
                call(tool, {key: f"{listed}:deploy"}),
                call(tool, {key: "fictitious:deploy"}),
                call(tool, {key: "apps/web:deploy"}),
                call(tool, {key: "b/cli:verify"}),
                call(tool, {key: "frontend:component:create"}),
                call(tool, {key: "fictitious:frontend.deploy"}),
            ])
        self.check_rule("mcp-server", refused=[], allowed=[
            call("Skill", {"skill": "deploy", "args": "https://fictitious.invalid/path"}),
        ])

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
            command(f"grep --recursive fictitious {search_root}"),
            command(f"grep --dereference-recursive fictitious {search_root}"),
            command(f"grep --directories=recurse fictitious {search_root}"),
            command(f"grep --directories recurse fictitious {search_root}"),
            command("find ! -name fictitious", search_root),
            command(f"find {search_root} ! -name fictitious"),
            command(f"grep -r x -- {search_root}"),
            command(f"grep -r x -- {data_root}"),
            command(f"grep -r - {search_root}"),
            command(f"grep -r {search_root} -e x --line-number"),
            command(f"grep -r {search_root} --line-number -e x"),
            command(f"rg {search_root} --files"),
            command(f"grep -r -ex {search_root}"),
            command(f"grep -r {search_root} -e y -m 1"),
            command(f"grep -r --regexp x {search_root}"),
            command(f"grep -r -f fictitious.txt {search_root}"),
            command(f"grep -r --file fictitious.txt {search_root}"),
            command("rg --hidden fictitious", search_root),
            command("rg --glob '*.yaml' fictitious", search_root),
            command("rg --colour never fictitious", search_root),
            command("egrep -r fictitious", search_root),
            command("fgrep -r fictitious", search_root),
            command("zgrep -r fictitious", search_root),
            command("ack fictitious", search_root),
            command(f"cp -r {search_root} fictitious-copy"),
            command(f"rsync -a {search_root}/ fictitious-copy"),
            command(f"scp -r {search_root} fictitious-host:"),
            command(f"zip -r fictitious.zip {search_root}"),
            command(f"7z a fictitious.7z {search_root}"),
            command(f"cpio -o -D {search_root}"),
            command(f"diff -r {search_root} fictitious-copy"),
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
            command("grep --recursive fictitious docs"),
            command("grep --dereference-recursive fictitious docs"),
            command(f"grep --directories=skip fictitious {search_root}"),
            command(f"grep --directories skip fictitious {search_root}"),
            command("find docs ! -name fictitious", search_root),
            command("grep -r x -- docs"),
            command("grep -r - docs"),
            command("grep -r docs -e x --line-number"),
            command("grep -r docs --line-number -e x"),
            command("rg docs --files"),
            command("grep -r -ex docs"),
            command("grep -r docs -e y -m 1"),
            command("grep -r --regexp x docs"),
            command("grep -r -f fictitious.txt docs"),
            command("grep -r --file fictitious.txt docs"),
            command("rg --hidden fictitious docs", search_root),
            command("rg --glob 'fictitious*.yaml' fictitious docs", search_root),
            command("rg --colour never fictitious docs", search_root),
            command("egrep -r fictitious docs", search_root),
            command("fgrep -r fictitious docs", search_root),
            command("zgrep -r fictitious docs", search_root),
            command("ack fictitious docs", search_root),
            command("cp -r docs fictitious-copy"),
            command("rsync -a docs/ fictitious-copy"),
            command("scp -r docs fictitious-host:"),
            command("zip -r fictitious.zip docs"),
            command("7z a fictitious.7z docs"),
            command("cpio -o -D docs"),
            command("diff -r docs fictitious-copy"),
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
        uploads_parent, uploads_name = posixpath.split(backupset.FRONTEND_UPLOADS)
        bind_source = f"./{uploads_name}"
        postgres_path = next(path for path in sessionhook.DATA_PATHS if posixpath.basename(path) == POSTGRES)
        pg_parent = posixpath.dirname(postgres_path)
        search_root = posixpath.dirname(sessionhook.DATA_PATHS[0])
        search_parent, search_name = posixpath.split(search_root)
        search_cd = f"./{search_name}"
        rendered = sessionhook.RENDERED_ROOT
        frontend = sessionhook.FRONTEND_SERVICE
        rendered_frontend = posixpath.join(rendered, frontend)
        raw_path = f"{drill_root}/./fictitious"
        brace_path = f"{drill_name}/{{fictitious,other}}"
        link_path = "fixture-record/./fictitious"
        worker = compose.container_name(ci.WorkerService.name, project=sessionhook.PRODUCTION_PROJECT)
        postgres = compose.container_name(sessionhook.POSTGRES_SERVICE, project=sessionhook.PRODUCTION_PROJECT)
        mount = f"{sessionhook.CONTAINER_SECRETS_DIR}/{{fictitious,other}}"
        attached_mount = f"{sessionhook.CONTAINER_SECRETS_DIR}/fictitious_key"
        workdir = posixpath.dirname(sessionhook.CONTAINER_SECRETS_DIR)
        relative_mount = posixpath.relpath(attached_mount, workdir)
        relative_brace = posixpath.relpath(mount, workdir)
        root_mount = attached_mount.lstrip("/")
        settings_dir, settings_name = posixpath.split(sessionhook.HOOK_SETTINGS)
        pattern_prefix = f"../{drill_name}/."
        arity_cases = ("grep -r -T x", "grep -r -j x", "rg -T rust x", "rg -j 2 x")
        cases: list[tuple[object, str, str | None, str | None]] = [
            (command(rf"echo $'\cA'; stat {raw_path}"), "data-path", raw_path, None),
            (command(rf"""bash -c "echo $'\cA'"; stat {raw_path}"""), "data-path", raw_path, None),
            (command(f"stat {raw_path}"), "data-path", raw_path, None),
            (command(f"stat {raw_path}\necho 'x"), "data-path", raw_path, None),
            (command(f"stat {raw_path}; echo $(case a in a) echo q;; esac)"), "data-path", raw_path, None),
            (command(f"grep -ne{raw_path} fictitious.txt"), "data-path", raw_path, None),
            (command(f"tar -xOf{raw_path}"), "data-path", raw_path, None),
            (command(f"find {search_root}"), "data-path", search_root, None),
            (command("stat env", rendered_frontend), "rendered-secret", "env", rendered_frontend),
            (command(f"cd {frontend} && stat env", rendered), "rendered-secret", "env", rendered_frontend),
            (command(f"grep -C {rendered_frontend} -f env fictitious"),
             "rendered-secret", "env", rendered_frontend),
            (command("grep -r x", search_root), "data-path", None, search_root),
            (command(f"cd {search_cd} && grep -r x", search_parent), "data-path", search_cd, search_parent),
            (command(f"stat {brace_path}", drill_parent), "data-path", brace_path, drill_parent),
            (command(f"stat {link_path}"), "data-path", link_path, CWD),
            (command(f"tar -xOf{link_path}"), "data-path", link_path, CWD),
            (command(f"docker run -v {bind_source}:/x fictitious-image", uploads_parent),
             "data-path", bind_source, uploads_parent),
            (command("docker run -v /:/host fictitious-image"), "data-path", "/", None),
            (command("docker build .", pg_parent), "data-path", ".", pg_parent),
            (command("docker build -t fictitious /"), "data-path", "/", None),
            (command(f"docker exec {worker} stat {mount}"), "secret", mount, None),
            (command(f"docker exec {worker} grep -rf{attached_mount} ."), "secret", attached_mount, None),
            (command(f"docker exec -w {workdir} {worker} cat {relative_mount}"),
             "secret", relative_mount, workdir),
            (command(f"docker exec -w {workdir} {worker} grep -rf{relative_mount} ."),
             "secret", relative_mount, workdir),
            (command(f"docker exec -w {workdir} {worker} cat {relative_brace}"),
             "secret", relative_brace, workdir),
            (command(f"docker cp {worker}:{root_mount} ."), "secret", root_mount, "/"),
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
            (command(f"psql -Xh{postgres}"), "database-client", None, None),
            (command("claude --bare"), "harness", None, None),
            (None, "unreadable", None, None),
        ]
        for payload, rule, word, directory in cases:
            with self.subTest(payload=payload):
                refusal = sessionhook.judge(payload, resolve=resolve)
                actual = None if refusal is None else (refusal.rule, refusal.word, refusal.directory)
                self.assertEqual(actual, (rule, word, directory))

    def test_reseed_siblings_and_store_neighbours(self) -> None:
        for sibling in RESEED_SIBLINGS:
            wildcard = sibling.with_name("?" + sibling.name[1:])
            self.check_rule("data-path", refused=[
                command(f"stat {sibling}"),
                command(f"stat {wildcard}"),
                command(f"stat {sibling.with_name(sibling.name[:-2] + '*')}"),
                command(f"sudo stat {sibling}"),
            ], allowed=[])

        observability = Path(loki.LOKI_DATA_ROOT).parent
        self.check_rule("data-path", refused=[
            command(f"grep -r fictitious {observability}"),
        ], allowed=[
            command(f"grep -r fictitious {worker.WORK_ROOT}"),
            command(f"grep -r fictitious {worker.SNAPSHOTS_ROOT}"),
            command(f"grep -r fictitious {observability}/prometheus"),
            command(f"grep -r fictitious {observability}/grafana"),
        ])

    def test_data_paths_and_tool_input_shapes(self) -> None:
        postgres = next(path for path in sessionhook.DATA_PATHS if posixpath.basename(path) == POSTGRES)
        pg_parent, pg_name = posixpath.split(postgres)
        pg_base, pg_directory = posixpath.split(pg_parent)
        secret_parent = secrets.SECRETS_DIR.parent
        escaped_root = postgres.replace("/", r"\x2f")
        uploads = backupset.FRONTEND_UPLOADS
        uploads_parent, uploads_name = posixpath.split(uploads)
        data_root = posixpath.dirname(sessionhook.DRILL_ROOT)
        relative = f"{uploads_name}/fictitious.tar"
        lookalike = f"fictitious{uploads}/fictitious.tar"
        ci_pg = compose.container_name(POSTGRES, project=ci.CI_PROJECT)
        export_sources = (
            ("docker", ci_pg),
            ("docker container", ci_pg),
            (f"docker compose -p {ci.CI_PROJECT}", POSTGRES),
        )
        export_forms = tuple(
            f"{prefix} export {arguments}"
            for prefix, source in export_sources
            for arguments in (f"{{output}} {source}", f"{source} {{output}}")
        )
        output_options = ("-o{path}", "-o {path}", "-o={path}", "--output {path}", "--output={path}")
        bind_calls = (
            "docker run", "docker create", "docker container run", "docker container create",
            "docker compose run",
        )
        bind_options = (
            "-v {source}:/x", "-v{source}:/x", "-v={source}:/x", "--volume {source}:/x",
            "--volume={source}:/x", "-v {source}:/x:ro",
            "--mount type=bind,source={source},target=/x", "--mount type=bind,src={source},target=/x",
            "--mount type=bind,SOURCE={source},target=/x", """--mount 'type=bind,"Src={source}",target=/x'""",
        )
        bind_source = f"./{uploads_name}"
        self.check_rule("data-path", refused=[
            command(f"stat {escaped(pg_name)} # don't", pg_parent),
            command(f"cat $'{pg_name}/fictitious'", pg_parent),
            command(f"stat $'{escaped_root}'"),
            command(f"cd $'{pg_directory}' && grep -r fictitious", pg_base),
            command(f"cd $'{secret_parent.name}' && grep -r fictitious", str(secret_parent.parent)),
            command(f"cd $'{pg_name}' && cat fictitious", pg_parent),
            *(read(path) for path in sessionhook.DATA_PATHS),
            read(str(importwalk.IMPORT_HOME / "2099-01-12-01" / "fictitious.txt")),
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
            *(command(form.format(output=option.format(path=path)))
              for form in export_forms for option in output_options
              for path in (f"{uploads}/fictitious.tar", "fixture-record/fictitious.tar",
                           "fixture-record/fictitious=1.tar")),
            command(f"docker export -o {uploads}/fictitious.tar {compose.container_name(POSTGRES)}"),
            command(f"docker compose -p {compose.PROJECT_NAME} export {POSTGRES} --output={uploads}/fictitious.tar"),
            command(f"tar -xOf{uploads}/fictitious.tar"),
            command(f"grep -rf{uploads}/fictitious.txt {CWD}"),
            command(f"docker run -v{uploads}:/fictitious fictitious-image"),
            *(command(f"{prefix} {option.format(source=bind_source)} fictitious-image", uploads_parent)
              for prefix in bind_calls for option in bind_options),
            command(f"docker run --memory 123m -v {bind_source}:/x fictitious-image", uploads_parent),
            command(f"docker run -dv{bind_source}:/x fictitious-image", uploads_parent),
            command(f"docker run -dv {bind_source}:/x fictitious-image", uploads_parent),
            command(f"docker run fictitious-image -v {bind_source}:/x", uploads_parent),
            command(f"docker run fictitious-image --volume {bind_source}:/x", uploads_parent),
            command("docker run -v /:/host fictitious-image"),
            command(f"docker run -v {uploads_parent}:/x fictitious-image"),
            command("docker run --mount source=/ fictitious-image"),
            command(f"docker run --mount=type=bind,source={uploads_parent},target=/x fictitious-image"),
            command("docker run -v .:/x fictitious-image", uploads_parent),
            *(case for verb in ("build", "image build", "builder build", "buildx build", "buildx b")
              for case in (command(f"docker {verb} {pg_parent}"), command(f"docker {verb} /"),
                           command(f"docker {verb} .", pg_parent))),
            *(command(f"docker build --build-context{separator}fictitious={pg_parent} .")
              for separator in (" ", "=")),
            command("docker build --build-context fictitious=. -", pg_parent),
            command(f"docker build --build-context fictitious=oci-layout://{pg_parent} ."),
            command(f"docker build -f docker/Dockerfile {pg_parent}"),
            command(f"docker build -t fictitious {pg_parent}"),
            command(f"docker build -- {pg_parent}"),
            command(f"sudo docker build {pg_parent}"),
            command(f"docker --log-level info build {pg_parent}"),
            command(f"sh -c 'docker build {pg_parent}'"),
            command(f"docker buildx --builder fictitious build {pg_parent}"),
            command(f"docker run -v {uploads_name}:/x fictitious-image", uploads_parent),
            command(f"docker run --mount type=bind,source={bind_source}/fictitious=1,target=/x fictitious-image",
                    uploads_parent),
            command(f"rg -.f{uploads}/fictitious.txt ."),
            command(f"tar -xOf{uploads}/fictitious=1.tar"),
            command(f"cat <<EOF\nit's\nEOF\nstat {drill.DRILL_ROOT[:-2]}\\\n{drill.DRILL_ROOT[-2:]}"),
            command("tar -xOffixture-record/fictitious.tar"),
            command("grep --file=fixture-record/fictitious=1.txt fictitious"),
            command(f"tar -xOf{uploads_name}/fictitious.tar", uploads_parent),
            command(f"tar -C {uploads_parent}/fictitious -xOf../{uploads_name}/fictitious.tar"),
            command(f"tar -xOf{uploads_parent}/{{fictitious,{uploads_name}}}/fictitious.tar"),
            command(f"tar -xOf{uploads_parent}/{uploads_name[:-1]}?/fictitious.tar"),
            command(f"sh -c 'tar -xOf{uploads}/fictitious.tar'"),
            *(command(f"{prefix} export {arguments}")
              for prefix, source in export_sources
              for arguments in (f"-- {source} -ofixture-record/fictitious.tar",
                                f"{source} -- -ofixture-record/fictitious.tar")),
            command(f"tar -xf{lookalike}"),
            call("Glob", {"path": CWD, "pattern": f"{data_root}/*/*"}),
            call("Grep", {"pattern": "fictitious", "output_path": f"{uploads}/fictitious"}),
            call("Grep", {"path": f"{uploads[:-1]}?", "pattern": "fictitious"}),
            command(f"fictitious-tool -Xf{uploads}/fictitious.tar"),
            command(f"grep -f{uploads}/fictitious.txt fictitious"),
            call("FutureTool", {"work_dir": uploads_name}, uploads_parent),
            call("FutureTool", {"source_path": uploads_name}, uploads_parent),
            command(f"true | pushd {uploads_parent}; cat {relative}"),
            command(f"(pushd {uploads_parent}; cat {relative}) | cat"),
            command("rg fictitious . ; ls /"),
            command("rg fictitious . && ls /"),
            command(f"cd {uploads_parent} | cat {relative}"),
            command(f"env -C {uploads_parent} cat '|' {relative}"),
            command(f"env -C {uploads_parent} cat \\| {relative}"),
            command(f"env -C {uploads_parent} cat ${{fixture:-a|b}} {relative}"),
            command(f"env -C {uploads_parent} cat $'|' {relative}"),
            command("rg fictitious . |\ncut -d/ -f1"),
            # An inner command's pieces are the outer segment's, so the delimiter stands in the search's own.
            command(r"find . -exec sh -c 'cat {} | cut -d / -f1' \;"),
            command(f"env -C {uploads_parent} cat ')' | cat {relative}"),
        ], allowed=[
            command(f"stat {escaped(pg_name)}-fictitious # don't", pg_parent),
            command(f"cat $'{pg_name}-fictitious/fictitious'", pg_parent),
            command(f"stat $'{escaped_root}-fictitious'"),
            command(f"cd $'{pg_directory}-fictitious' && grep -r fictitious", pg_base),
            command(f"cd $'{secret_parent.name}-fictitious' && grep -r fictitious", str(secret_parent.parent)),
            command(f"cd $'{pg_name}-fictitious' && cat fictitious", pg_parent),
            read(f"{uploads}-fictitious/report"),
            command("stat /data/{fictitious,ci}/state"),
            command(f"cat <<EOF\nit's\nEOF\nstat {ci.CI_ROOT[:-1]}\\\n{ci.CI_ROOT[-1:]}"),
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
            *(command(form.format(output=option.format(path=path)))
              for form in export_forms for option in output_options
              for path in ("fictitious.tar", "fictitious/fictitious=1.tar")),
            command("ls -la"),
            command("grep -rn fictitious ."),
            command("tar -xzf fictitious.tar"),
            command("ls -la", uploads_parent),
            command(f"tar -xOf{uploads}-fictitious/fictitious.tar"),
            command("cut -d/ -f2 fictitious.txt"),
            # A delimiter's slash reaches its own pipeline stage, spaced or attached.
            command("rg fictitious . | cut -d / -f1"),
            command("rg fictitious . | cut -d/ -f1"),
            command("rg fictitious . | awk -F/ '{print $1}'"),
            command("rg fictitious . | tr / ."),
            command("find . -type f | sed s,/,.,g"),
            command("sh -c 'find . -type f | sed s,/,.,g'"),
            command("sh -c 'rg fictitious . | cut -d/ -f1'"),
            command("rg fictitious . | cut -d/ -f1 && ls fictitious"),
            command("(rg fictitious .) | cut -d/ -f1"),
            command(f"echo {relative} | xargs env -C {uploads_parent} cat"),
            command(f"echo {relative} | xargs env -C{uploads_parent} cat"),
            command(f"pushd {uploads_parent} | cat {relative}"),
            command(f"tar -xf {lookalike}"),
            command(f"tar --file={lookalike}"),
            command("grep --file=fictitious/fictitious=1.txt fictitious"),
            command(f"fictitious-tool -Dfixture={lookalike}"),
            call("Glob", {"path": CWD, "pattern": "/fictitious/*/*"}),
            call("Grep", {"pattern": "fictitious", "output_path": f"{CWD}/fictitious"}),
            call("Grep", {"path": f"{CWD}/fict*", "pattern": "fictitious"}),
            command(f"fictitious-tool -Xf{uploads}-fictitious/fictitious.tar"),
            command(f"grep -f{uploads}-fictitious/fictitious.txt fictitious"),
            call("FutureTool", {"work_dir": "fictitious"}, uploads_parent),
            call("FutureTool", {"source_path": "fictitious"}, uploads_parent),
            command("docker run -v ./fictitious-directory:/x fictitious-image"),
            command(f"docker run -v {CWD}:/src fictitious-image"),
            command(f"sudo docker run --rm -v {CWD}/tests/fixtures/render/example/caddy/Caddyfile:"
                    "/etc/caddy/Caddyfile:ro fictitious-image caddy adapt --config /etc/caddy/Caddyfile"
                    " | grep -o -E '\"format\":\"[a-z]+\"|\"filter\":\"[a-z]+\"|\"replace\"' | sort | uniq -c"),
            command(f"docker run -v {posixpath.dirname(drill.DRILL_ROOT)} fictitious-image"),
            command("docker run fictitious-image ls -v /"),
            command(f"docker run -v {CWD}:{uploads_parent} fictitious-image"),
            command('docker run -v "$PWD":/x fictitious-image', uploads_parent),
            command("docker run --mount type=bind,source=./fictitious/fictitious=1,target=/x fictitious-image",
                    uploads_parent),
            command("docker run fictitious-image --volume ./fictitious:/x", uploads_parent),
            command("docker build ."),
            command("docker build -f docker/Dockerfile ."),
            *(command(f"docker build {context}", directory)
              for directory in (CWD, pg_parent) for context in ("-", "https://fictitious.invalid/repo.git")),
            command("docker image ls", pg_parent),
            # A Compose document or a bake file names these contexts, which stay open.
            command("docker compose build", pg_parent),
            command(f"docker buildx bake --set fictitious.context={pg_parent}"),
        ])

    def test_rendered_secrets_and_relative_shell_operands(self) -> None:
        directory = f"{_RENDERED_DIR}/{FRONTEND}"
        rendered_parent, rendered_name = posixpath.split(_RENDERED_DIR)
        name = frontend_secret()
        open_file = "manifest.yaml"
        search = escaped("rg") + " fictitious"
        # A mistaken here-document would swallow the next command through the EOF line.
        shapes = ("echo $((1<<EOF))", "(( 1 << EOF ))", "echo $[1<<EOF]", "a[1<<EOF]=5", "echo ${x:- # }")

        def spellings(filename: str) -> list[dict[str, object]]:
            operand = escaped(filename)
            return [
                command(f"stat {operand} # don't", directory),
                command(f"stat {filename[0]}''{filename[1:]} # don't", directory),
                command(f"cat <<'EOF'\nit's prose\nEOF\nstat {operand}", directory),
                command(f"cat <<EOF\nit's prose\nEOF\nstat {operand}", directory),
                command(f"cat <<EOF\nit's prose\nEOF\nstat $'\\x{ord(filename[0]):02x}{filename[1:]}'", directory),
                command(f"cat <<EOF\nit's $(stat {operand})\nEOF", directory),
                command(f'''stat {operand} "$(echo "it's")"''', directory),
                command(f'''echo "it's $(stat {operand})"''', directory),
                command(f'''echo "it's `stat {operand}`"''', directory),
                command(f'''echo "it's ${{x:-$(stat {operand})}}"''', directory),
                command(f"cat <<EOF\nit's \\\\$(stat {operand})\nEOF", directory),
                command(f"cat <<EOF\nit's prose\\\\\nEOF\nstat {operand}", directory),
                command(f'''bash -c "stat {operand} # don't"''', directory),
                command(f"echo $(cat <<EOF\nit's prose\nEOF\n)\nstat {operand}", directory),
                *(command(f"{shape}\nstat {operand} # don't\nEOF", directory) for shape in shapes),
                command(f'''bash -c "stat {operand}\necho 'x"''', directory),
                command(f"stat {directory}/{operand} # don't"),
                command(f"""stat $'{filename[0]}'$"{filename[1]}"{filename[2:]}""", directory),
                command(rf"stat $'\u{ord(filename[0]):04x}{filename[1:]}'", directory),
                command(rf"stat $'\{ord(filename[0]):03o}{filename[1:]}'", directory),
                command(f'''bash -c "stat $'{filename}'"''', directory),
                command(f"bash -c $'stat {filename}'", directory),
                command(f'''echo $"$(stat $'{filename}')"''', directory),
                command(rf"stat $'{filename}\0fictitious'", directory),
                command(f'''echo "$( echo "$( (true); stat $'{filename}' )" )"''', directory),
                command(rf'''sh -c "stat \$'/../{filename}'"''', directory),
                command(rf"stat $$'a\x2f../../{filename}'", directory),
            ]

        self.check_rule("rendered-secret", refused=[
            *spellings(name),
            command(f"stat {escaped(name)}\necho 'x", directory),
            command(f'''echo "it's $({search})"; cd docs''', _RENDERED_DIR),
            # The body's apostrophe leaves the lexer unbalanced, so only the bash reading sees the
            # search, and the substitution's own cd must not move it.
            command(f'''cat <<EOF\nit's prose\nEOF\necho "it's $(cd docs)"; {search} # don't''', _RENDERED_DIR),
            command(f"cd {escaped(FRONTEND)} && stat {name} # don't", _RENDERED_DIR),
            # A body's substitution runs after the cd its group made before the operator's command.
            command(f"(cd {FRONTEND} && cat <<EOF)\n$(stat {escaped(name)})\nEOF", _RENDERED_DIR),
            command(f"(printf '%s\\n' \"$(cd {FRONTEND} && cat <<EOF)\")\n$(stat {escaped(name)})\nEOF", _RENDERED_DIR),
            command(f"stat $'{name}'", directory),
            command(f'stat $"{name}"', directory),
            command(f"stat {name[0]}$'{name[1:]}'", directory),
            command(rf"stat $'\x{ord(name[0]):02x}{name[1:]}'", directory),
            *(read(path) for path in sessionhook.RENDERED_SECRETS),
            *(command(f"stat {path}") for path in sessionhook.RENDERED_SECRETS),
            command("stat env", directory),
            command("tar -xOfenv", directory),
            command(f"tar -xOf{directory}/env"),
            command(f"grep -C {directory} -f env fictitious"),
            command(f"cd {_RENDERED_DIR} && cd {FRONTEND} && stat env"),
            command(f"true # x \\\ncd {FRONTEND}\nstat env", _RENDERED_DIR),
            command(f"# x \\\ncd {FRONTEND}\nstat env", _RENDERED_DIR),
            command(f"true;# x \\\ncd {FRONTEND}\nstat env", _RENDERED_DIR),
            command(f"echo `true`; true # a ` b \\\ncd {FRONTEND}\nstat env", _RENDERED_DIR),
            command(f"true # x \\\ncd {FRONTEND[:-2]}\\\n{FRONTEND[-2:]}\nstat env", _RENDERED_DIR),
            command(f"true # x \\\ncd {FRONTEND}\n" r"stat e\nv", _RENDERED_DIR),
            command(f"stat {FRONTEND}/fictitious-X/../env", _RENDERED_DIR),
            command("sh -c 'stat env'", directory),
            command(f"stat {_RENDERED_DIR}/*/en?"),
            command(f"docker run -v ./{rendered_name}:/x fictitious-image", rendered_parent),
            call("Grep", {"path": directory, "pattern": "fictitious"}),
            command(f"stat {_RENDERED_DIR}/**"),
            call("FutureTool", {"env_file": "env"}, directory),
        ], allowed=[
            *spellings(open_file),
            command(f"stat {escaped(open_file)}\necho 'x'", directory),
            command(f'''cd docs; echo "it's $({search})"''', _RENDERED_DIR),
            command(
                f'''cat <<EOF\nit's prose\nEOF\necho "it's $(cd docs)"; {search} compose.yaml # don't''',
                _RENDERED_DIR,
            ),
            command(f"cat <<EOF\nit's prose\nEOF\ncd docs; {search} # don't", _RENDERED_DIR),
            command(f"cat <<EOF\nit's \\\\\\$(stat {escaped(name)})\nEOF", directory),
            command(f"cd {escaped(FRONTEND)} && stat {open_file} # don't", _RENDERED_DIR),
            command(f"(cd {FRONTEND} && cat <<EOF)\n$(stat {escaped(open_file)})\nEOF", _RENDERED_DIR),
            command(
                f"(printf '%s\\n' \"$(cd {FRONTEND} && cat <<EOF)\")\n$(stat {escaped(open_file)})\nEOF",
                _RENDERED_DIR,
            ),
            command("printf '%s\\n' \"$(cat <<'EOF')\"\nit's prose\nEOF", directory),
            command("stat README # don't", directory),
            command("cat <<'EOF' > fictitious.txt\nit's prose\nEOF", directory),
            command(r"printf $'it\'s\n'"),
            command("git commit -m \"$(cat <<'EOF'\nit's prose\nEOF\n)\""),
            command("git commit -m \"$(cat <<EOF\nit's prose\nEOF\n)\""),
            command("case a in a) echo q;; esac"),
            command("echo $(echo case)"),
            command('git commit -m "don\'t"'),
            command('git commit -m "Describe the shell syntax (case a in a) echo q;; esac) in prose"'),
            command(f"stat $'{open_file}'", directory),
            command(f'stat $"{open_file}"', directory),
            command(f"stat {open_file[0]}$'{open_file[1:]}'", directory),
            command(rf"stat $'\x{ord(open_file[0]):02x}{open_file[1:]}'", directory),
            command(f"stat \"$'{name}'\"", directory),
            command('echo $"text"', directory),
            command(f"grep '^fictitious$' {open_file}", directory),
            command(f'grep "^fictitious$" {open_file}', directory),
            command(r"read -r -d $'\0' fictitious", directory),
            command(rf"sed $'s/\(fictitious\)/\1/' {open_file}", directory),
            command(r"echo fictitious # $'\cA'", directory),
            read(f"{directory}/manifest.yaml"),
            command("tar -xOfmanifest.yaml", directory),
            command(f"stat {_RENDERED_DIR}/*/manifest.yaml"),
            command("sh -c 'stat manifest.yaml'", directory),
            command(f"true # x \\\ncd {FRONTEND}\nstat manifest.yaml", _RENDERED_DIR),
            command(f"# x \\\ncd {FRONTEND}\nstat manifest.yaml", _RENDERED_DIR),
            command(f"true;# x \\\ncd {FRONTEND}\nstat manifest.yaml", _RENDERED_DIR),
            command(f"echo `true`; true # a ` b \\\ncd {FRONTEND}\nstat manifest.yaml", _RENDERED_DIR),
            command(f"true # x \\\ncd {FRONTEND[:-2]}\\\n{FRONTEND[-2:]}\nstat manifest.yaml", _RENDERED_DIR),
            command(f"true # x \\\ncd {FRONTEND}\n" r"stat manifest.yam\l", _RENDERED_DIR),
            command(f"stat {FRONTEND}/fictitious-X/../manifest.yaml", _RENDERED_DIR),
            command(f"stat {_RENDERED_DIR}/*"),
            command("stat /etc/[g-n]*"),
            call("FutureTool", {"env_file": "manifest.yaml"}, directory),
        ])

    def test_host_secrets_and_container_mounts(self) -> None:
        ci_worker = compose.container_name(ci.WorkerService.name, project=ci.CI_PROJECT)
        ci_postgres = compose.container_name(POSTGRES, project=ci.CI_PROJECT)
        production_worker = compose.container_name(ci.WorkerService.name)
        generator = compose.container_name(engine.ENGINE_SERVICE_NAME)
        drill_postgres = compose.container_name(POSTGRES, project=drill.DRILL_PROJECT)
        drill_api = compose.container_name(ci.API_SERVICE_NAME, project=drill.DRILL_PROJECT)
        drill_relay = compose.container_name(drill.DRILL_EMBED_RELAY_SERVICE_NAME, project=drill.DRILL_PROJECT)
        network = compose.network_name(compose.NETWORK_NAME)
        internal_network = compose.network_name(compose.INTERNAL_NETWORK_NAME)
        mount = "/run/secrets"
        fenced_mount = f"{mount}/{ci.CI_CORPUS_SECRET_NAME}"
        lookalike = f"fictitious{fenced_mount}"
        directory = secrets.SECRETS_DIR
        fenced_key = min(sessionhook.FENCED_SECRETS)
        open_key = ci.ENGINE_SECRET_NAME
        fenced_path = str(directory / fenced_key).replace("/", r"\x2f")
        open_path = str(directory / open_key).replace("/", r"\x2f")
        workdir, mount_name = posixpath.split(mount)
        relative_mount = posixpath.relpath(fenced_mount, workdir)
        root_mount = fenced_mount.lstrip("/")
        relative_forms = (
            f"-w {workdir} {{target}} cat {relative_mount}",
            f"-w{workdir} {{target}} cat {relative_mount}",
            f"-itw={workdir} {{target}} cat {relative_mount}",
            f"--workdir {workdir} {{target}} cat {relative_mount}",
            f"--workdir={workdir} {{target}} cat {relative_mount}",
            f"-w / {{target}} cat {root_mount}",
            f"{{target}} sh -c 'cd {workdir} && cat {relative_mount}'",
            f"{{target}} sh -c 'cd /; cd {workdir.lstrip('/')} ; cat {relative_mount}'",
            f"{{target}} sh -c 'cd -P {workdir} && cat {relative_mount}'",
            f"{{target}} sh -c 'builtin cd {workdir} && cat {relative_mount}'",
            f"{{target}} sh -c 'command cd {workdir} && cat {relative_mount}'",
            f"{{target}} cat {relative_mount} --workdir {workdir}",
            f"{{target}} cat ../../{root_mount}",
            f"-w {workdir} {{target}} ls {mount_name}",
            f"-w {workdir} {{target}} cat {mount_name}/{{{{fictitious,{ci.CI_CORPUS_SECRET_NAME}}}}}",
        )
        relative_calls = (
            ("docker exec", ci_worker, CWD),
            ("docker exec", production_worker, CWD),
            ("docker compose exec", ci.WorkerService.name, ci.CI_ROOT),
            ("docker compose run", ci.WorkerService.name, ci.CI_ROOT),
        )
        unrelated_calls = (
            ("docker exec", "fictitious-worker"),
            ("docker compose -p fictitious exec", ci.WorkerService.name),
            ("docker compose -p fictitious run", ci.WorkerService.name),
        )
        worker_shell = f"docker exec -i {ci_worker} sh"
        caddy_shell = f"docker exec -i {compose.container_name(CaddyService.name)} sh"
        compose_shell = f"docker compose -p {ci.CI_PROJECT} exec -T {ci.WorkerService.name} sh"
        inner_shell = f"sh -c '{worker_shell}'"
        listing = f"docker exec {ci_worker} ls"
        read_mount = f"cat {fenced_mount}"
        producer = f"echo '{read_mount}'"
        brace_lists = " ".join(["{one,two}"] * 9)

        def saved(read: str) -> str:
            return f"cat <<'EOF' > script.sh\n{read}\nEOF"

        def inputs(path: str) -> list[dict[str, object]]:
            read = f"cat {path}"
            relative = f"cat {posixpath.relpath(path, workdir)}"
            echo = f"echo '{read}'"
            return [
                *(command(f"{call} <<{delimiter}\n{read}\nEOF")
                  for call in (worker_shell, caddy_shell, compose_shell) for delimiter in ("'EOF'", "EOF", "-EOF")),
                command(f"{worker_shell} <<EOF\ncd {workdir}\n{relative}\nEOF"),
                command(f"docker exec -i {ci_worker} python3 - <<EOF\nprint(open('{path}').read())\nEOF"),
                command(f"{worker_shell} <<$X\n{read}\n$X"),
                command(f"{worker_shell} <<EOF\n{read}"),
                command(f"{worker_shell} <<FIRST <<SECOND\n{read}\nFIRST\nls\nSECOND"),
                command(f"({worker_shell} <<EOF)\n{read}\nEOF"),
                command(f"echo $({worker_shell} <<EOF)\n{read}\nEOF"),
                command(f'echo "$({worker_shell} <<EOF)"\n{read}\nEOF'),
                command(f"{inner_shell} <<EOF\n{read}\nEOF"),
                command(f"{echo} | {worker_shell}"),
                command(f"echo {read} | {worker_shell}"),
                command(f"printf '%s\\n' '{read}' | {worker_shell}"),
                command(f"cat <<'EOF' | {worker_shell}\n{read}\nEOF"),
                command(f"{echo} | cat | {worker_shell}"),
                command(f"{echo} |& {worker_shell}"),
                command(f"({echo}) | {worker_shell}"),
                command(f"{echo} | (true; {worker_shell})"),
                command(f"{echo} | {inner_shell}"),
                command(f"{inner_shell} <<< '{read}'"),
                command(f"{echo} | {{ true; {worker_shell}; }}"),
                command(f"{echo} | while read line; do {worker_shell}; done"),
                command(f"echo 'cd {workdir}' '{relative}' | {worker_shell}"),
                command(f"{echo} | {compose_shell}"),
                *(command(f"{echo} {pipe}{worker_shell}") for pipe in ("|\n", "|&\n", "| # comment\n", "|\n\n")),
                command(f"cat <<'EOF' |\n{read}\nEOF\n{worker_shell}"),
                command(f"{echo} |\n{{\ntrue\n{worker_shell}\n}}"),
                command(f"{echo} |\nwhile read line\ndo\n{worker_shell}\ndone"),
                # A stage that pipes onward may feed a later call inside a group the lexer cannot see.
                command(f"{echo} | cat; {listing}"),
                command(f"{saved(read)}\n{listing}"),
            ]

        self.check_rule("secret", refused=[
            *inputs(fenced_mount),
            command(f"cat $'{directory.name}/{fenced_key}'", str(directory.parent)),
            command(f"cat $'{fenced_path}'"),
            command(f"cd $'{directory.name}' && grep -r fictitious", str(directory.parent)),
            command(f"cd $'{directory.name}' && cat {fenced_key}", str(directory.parent)),
            read(str(directory)),
            *(read(str(directory / name)) for name in sorted(sessionhook.FENCED_SECRETS)),
            command(f"sudo stat {directory}/fictitious_key"),
            command(f"sudo tar -xOf{directory}/fictitious_key"),
            command(f"sudo stat {directory.parent}/sec*/fictitious_key"),
            command(f"sudo stat {directory}/*"),
            command(f"docker run -v ./{directory.name}:/x fictitious-image", str(directory.parent)),
            command(f"docker exec {production_worker} stat {mount}"),
            command(f"docker exec {production_worker} stat {mount}/*"),
            command(f"docker exec {production_worker} stat {mount}/fictitious_key"),
            command(f"docker exec {production_worker} cat /run/./secrets/{WORKER_SECRET_NAME}"),
            command(f"docker exec {production_worker} cat /run//secrets/{WORKER_SECRET_NAME}"),
            command(f"docker exec {production_worker} cat /run/fictitious/../secrets/{WORKER_SECRET_NAME}"),
            command(f"docker compose -p {compose.PROJECT_NAME} exec {ci.WorkerService.name} "
                    f"cat /run/./secrets/{WORKER_SECRET_NAME}"),
            command(f"docker exec {ci_worker} cat /run/./secrets/{ci.CI_CORPUS_SECRET_NAME}"),
            command(f"docker exec {production_worker} cat /run/secrets*"),
            command(f"docker exec {ci_worker} cat /run/secrets*"),
            command(f"docker exec {production_worker} cat /run/secrets?/{WORKER_SECRET_NAME}"),
            command(f"docker exec {production_worker} cat /run/secrets[s]"),
            command(f"docker exec {production_worker} cat {mount}/post*"),
            command(f"docker exec {production_worker} cat {mount}/"),
            command(f"docker exec {production_worker} cat {mount}/{WORKER_SECRET_NAME}/fictitious"),
            command(
                f"docker compose exec {ci.API_SERVICE_NAME} cat {mount}/{TURN_READER_SECRET_NAME}/fictitious",
                ci.CI_ROOT,
            ),
            command(f"docker-compose -p {compose.PROJECT_NAME} exec {ci.WorkerService.name} "
                    f"cat {mount}/{WORKER_SECRET_NAME}"),
            command(f"docker compose -p {compose.PROJECT_NAME} run {ci.WorkerService.name} "
                    f"cat {mount}/{WORKER_SECRET_NAME}"),
            command(f"docker container exec {production_worker} cat {mount}/{WORKER_SECRET_NAME}"),
            command(f"docker cp {production_worker}:{mount}/{WORKER_SECRET_NAME} ./"),
            command(f"docker cp {production_worker}:{mount} ./"),
            command(f"docker exec {drill_api} cat {mount}/{TURN_READER_SECRET_NAME}"),
            command(f"docker run --network {network} fictitious-image cat {mount}/{WORKER_SECRET_NAME}"),
            command(f"docker create --network {network} fictitious-image cat {mount}/{WORKER_SECRET_NAME}"),
            command(f"docker run --net={internal_network} fictitious-image cat {mount}/{WORKER_SECRET_NAME}"),
            command(f"docker create --net={internal_network} fictitious-image cat {mount}/{WORKER_SECRET_NAME}"),
            command(f"docker exec {drill_postgres} stat {mount}"),
            command(f"docker exec {ci_worker} stat {mount}/{ci.CI_CORPUS_SECRET_NAME}"),
            command(f"docker exec {ci_worker} stat {mount}/{{fictitious,{ci.CI_CORPUS_SECRET_NAME}}}"),
            command(f"docker exec {ci_worker} stat {mount}/{ci.SIBLING_READER_SECRET_NAME}"),
            command(f"docker exec {ci_worker} cat {mount}/{ci.SIBLING_READER_SECRET_NAME}/fictitious/fictitious"),
            command(f"docker exec {ci_worker} grep -rf{fenced_mount} ."),
            command(f"docker exec {production_worker} grep -rf{mount}/{WORKER_SECRET_NAME} ."),
            command(f"docker compose exec {ci.WorkerService.name} grep -rf{fenced_mount} .", ci.CI_ROOT),
            command(f"docker exec {ci_worker} sh -c 'grep -rf{fenced_mount} .'"),
            command(f"docker exec {ci_worker} grep -rf{mount}/{{fictitious,{ci.CI_CORPUS_SECRET_NAME}}} ."),
            *(command(f"{prefix} {form.format(target=target)}", cwd)
              for prefix, target, cwd in relative_calls for form in relative_forms),
            command(f"docker run --memory 123m -w {workdir} --volumes-from {ci_worker} "
                    f"fictitious-image cat {relative_mount}"),
            command(f"docker cp {ci_worker}:{root_mount} ."),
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
            command(f"cat $'{directory.name}/{open_key}'", str(directory.parent)),
            command(f"cat $'{open_path}'"),
            command(f"cd $'{directory.name}-fictitious' && grep -r fictitious", str(directory.parent)),
            command(f"cd $'{directory.name}-fictitious' && cat {fenced_key}", str(directory.parent)),
            command(f"test -f {directory}/{open_key}"),
            command(f"sudo tar -xOf{directory}/{open_key}"),
            command(f"test -f {directory.parent}/sec*/{open_key}"),
            command(f"docker exec {generator} stat {mount}/{open_key}"),
            command(f"docker exec {generator} cat /run/./secrets/{open_key}"),
            command(f"docker exec {generator} cat /run//secrets/{open_key}"),
            command(f"docker exec {generator} cat /run/fictitious/../secrets/{open_key}"),
            command(f"docker compose -p {compose.PROJECT_NAME} exec {engine.ENGINE_SERVICE_NAME} "
                    f"cat /run/./secrets/{open_key}"),
            command(f"docker exec {ci_worker} cat /run/./secrets/{open_key}"),
            command(f"docker exec {ci_worker} cat {mount}/{open_key}/fictitious/fictitious"),
            command(f"docker exec {generator} cat /run/secretsfictitious"),
            command(f"docker exec {ci_worker} cat /run/secretsfictitious"),
            command(f"docker exec {generator} cat /run/fictitious"),
            command(f"docker exec {generator} cat {mount}/{open_key}"),
            command(f"docker compose exec {ci.API_SERVICE_NAME} cat {mount}/{open_key}/fictitious", ci.CI_ROOT),
            command(f"docker-compose -p {compose.PROJECT_NAME} exec {engine.ENGINE_SERVICE_NAME} "
                    f"cat {mount}/{open_key}"),
            command(f"docker compose -p {compose.PROJECT_NAME} run {engine.ENGINE_SERVICE_NAME} "
                    f"cat {mount}/{open_key}"),
            command(f"docker container exec {generator} cat {mount}/{open_key}"),
            command(f"docker cp {generator}:{mount}/{open_key} ./"),
            command(f"docker exec {drill_relay} cat {mount}/{open_key}"),
            command(f"docker run --network {network} fictitious-image cat {mount}/{open_key}"),
            command(f"docker create --network {network} fictitious-image cat {mount}/{open_key}"),
            command(f"docker run --net={internal_network} fictitious-image cat {mount}/{open_key}"),
            command(f"docker create --net={internal_network} fictitious-image cat {mount}/{open_key}"),
            command(f"docker run --network fictitious-network fictitious-image cat {mount}/{WORKER_SECRET_NAME}"),
            command(f"docker create --network fictitious-network fictitious-image cat {mount}/{WORKER_SECRET_NAME}"),
            command(f"docker run --net=fictitious-network fictitious-image cat {mount}/{WORKER_SECRET_NAME}"),
            command(f"docker create --net=fictitious-network fictitious-image cat {mount}/{WORKER_SECRET_NAME}"),
            command(f"docker exec {generator} grep -rf{mount}/{open_key} ."),
            *inputs(f"{mount}/{open_key}"),
            command(f"cat <<'EOF'\n{read_mount}\nEOF"),
            command(saved(read_mount)),
            command(f"{worker_shell} <<EOF\nls\nEOF\n{read_mount}"),
            command(f"{worker_shell} < script.sh"),
            command(f"echo ls | {worker_shell}"),
            *(command(f"{producer}{separator}{worker_shell}") for separator in ("; ", " && ", "\n")),
            command(f"{worker_shell} | {producer}"),
            command(f'sh -c "{worker_shell}; {producer}"'),
            command(f'sh -c "{producer}; {worker_shell}"'),
            command(f"cat <<EOF | {worker_shell}\necho {brace_lists}\nEOF"),
            command(f"{producer}; {listing}"),
            command(f"{producer} > script.sh; {listing}"),
            # The producer assembles the path only when it runs.
            command(f"printf 'cat {fenced_mount.replace('/', r'\x2f')}\\n' | {worker_shell}"),
            # The shell reading treats the group as arithmetic and cannot pair the inner case pattern.
            command(f"echo $(({worker_shell} <<EOF\n{read_mount}\nEOF\n) )"),
            command(f"sh -c 'echo $(case a in a) echo q;; esac); {worker_shell} <<EOF\n{read_mount}\nEOF'"),
            command(f"docker exec {ci_worker} grep -rf{mount}/{WORKER_SECRET_NAME} ."),
            command(f"docker exec -w {workdir} {generator} cat {mount_name}/{open_key}"),
            command(f"docker exec -w {workdir} {ci_worker} ls"),
            command(f"docker exec -w {workdir} {ci_worker} cat {mount_name}/{WORKER_SECRET_NAME}"),
            command(f"docker exec {ci_worker} cat {relative_mount}"),
            *(command(f"{prefix} {form.format(target=target)}")
              for prefix, target in unrelated_calls for form in relative_forms),
            command(f"docker run --memory 123m -w {workdir} --volumes-from fictitious-worker "
                    f"fictitious-image cat {relative_mount}"),
            command(f"docker cp fictitious-worker:{root_mount} ."),
            command(f"docker exec fictitious-postgres-1 grep -rf{fenced_mount} ."),
            command(f"docker exec {ci_worker} grep --file={lookalike} ."),
            command(f"docker exec {ci_worker} fictitious-tool -Dfixture={lookalike}"),
            command(f"docker exec {ci_postgres} stat {mount}/postgres_openwebui_password"),
            command(f"docker exec fictitious-postgres-1 stat {mount}/*"),
            command(f"docker compose -p fictitious exec {POSTGRES} stat {mount}"),
            command(f"stat {directory.parent}/site.yaml"),
        ])

    def test_retired_packet_paths_and_command_are_open(self) -> None:
        home = "/root/candidates"
        page = "candidates-2099-12.txt"
        parent, name = posixpath.split(home)
        for payload in [
            read(home),
            read(page),
            read(f"/fictitious/{page}"),
            command(f"stat /fictitious/{page}"),
            command(f"grep '{page}' fictitious.txt"),
            call("Glob", {"pattern": page}),
            command(f"stat {home}/fictitious"),
            command(f"sudo stat ~/{name}/fictitious"),
            command(f"sudo tar -xOf~/{name}/fictitious"),
            command(f"stat ~root/{name}/fictitious"),
            call("Artifact", {"files": {"report.txt": f"~/{name}/fictitious"}}),
            command("sudo python3 -m gideon eval candidates --out /fictitious-packet"),
            command(f"stat {home[:-6]}*/fictitious"),
            command(f"grep -r fictitious {parent[:-2]}*"),
            command(f"grep -r fictitious {parent}"),
            command(f"stat /fictitious/{page.replace('2099-12', '*')}"),
            read(f"/fictitious*/{page}"),
            read(f"~root/{name}/fictitious"),
            read(f"{page}.fictitious"),
            command("stat ~/fictitious/candidates-info.txt"),
            command("sudo tar -xOf~/fictitious/candidates-info.txt"),
            command("python3 -m gideon eval run --help"),
            command("stat /fictitious/cand*/fictitious"),
            command("grep -r fictitious /fict*"),
            command("stat /fictitious/candidate-*.txt"),
            read("/fictitious*/candidates-info.txt"),
            read("~root/fictitious/report"),
        ]:
            with self.subTest(payload=payload):
                self.assertIsNone(sessionhook.decide(payload, resolve=resolve))

    def test_feedback_review_command_is_fenced_and_the_candidates_file_is_open(self) -> None:
        path = review.COMMAND_PATH
        first, second = path.split()
        candidates = candidatesfile.CANDIDATES_PATH
        self.check_rule("review", refused=[
            command(f"gideon {first} {escaped(second)} # don't"),
            command(f"gideon $'{first}' {second}"),
            command(rf"gideon $'\x{ord(first[0]):02x}{first[1:]}' {second}"),
            command(f'gideon $"{first}" {second}'),
            command(f"gideon {first} $'{second}'"),
            command(f"gideon {path}"),
            command(f"sudo gideon {path} --reviewer CSA-17"),
            command(f"python3 -m gideon {path} --reviewer CSA-17"),
            command(f"sudo python3 -m gideon {path} --reviewer CSA-17"),
            command(f"python3 -mgideon {path} --reviewer CSA-17"),
            command(f"python3 -Imgideon {path} --reviewer CSA-17"),
            command(f"env FIXTURE=1 nohup gideon {path}"),
            command(f"gideon 2>/dev/null {path}"),
            command(f"gideon 2>&1 {path}"),
            command(f"gideon > /fictitious-log --plain {path}"),
            command(f"gideon <<<fixture {path}"),
            command(f"gideon 2>>(cat) {path}"),
            command(f"gideon 2> >(cat >&2) --plain {path}"),
            command(f"xargs -I '>' '>' gideon {path} < /dev/null"),
            command(f"sh -c 'gideon \"$@\"' fixture {path}"),
            command(f"gideon {first} >/dev/null {second}"),
            command(f"gideon 2> >(cat | tee /dev/null) {path}"),
            command(f"(gideon {path})"),
            command(f"gideon \\{first} '{second}'"),
            command(f"gideon > log-$(date).log {path}"),
            command(f"gideon 2>$(date)-err.log --plain {path}"),
            command(f"gideon $(true){first} {second}"),
            command(f"gideon $(true) {path}"),
            command(f"gideon {first[:4]}$(true){first[4:]} {second}"),
            command(f"sh -c 'python3 -mgideon \"$@\"' fixture {path}"),
            command(f"gideon --plain {path}"),
            command(f"bash -c 'gideon {path} --reviewer CSA-17'"),
            command(f"sh -c 'gideon {path} --reviewer CSA-17'"),
            command(f"docker compose exec fictitious-service gideon {path}"),
            command(f"tmux send-keys 'gideon {path}' Enter"),
        ], allowed=[
            command(f"gideon {first} {escaped('fictitious')} # don't"),
            command(f"gideon $'{first}' --help"),
            command(rf"gideon $'\x{ord(first[0]):02x}{first[1:]}' --help"),
            command(f'gideon $"{first}" --help'),
            command(f"gideon fictitious $'{second}'"),
            command(f"gideon {first} --help"),
            command(f"printf '%s' {second}"),
            command(f"printf '%s' {first} fictitious {second}"),
            read(str(candidates)),
            command(f"cat {candidates}"),
            command(f"git commit -m 'Describe the {path} command'"),
            command(f"grep '{path}' fictitious.txt"),
            command(f"tmux send-keys 'Describe the {path} command' Enter"),
            command(f"printf '%s' '{path}'"),
            command(f"gideon status && printf '%s ' {path}"),
            command(f"gideon status 2>&1 | grep {path}"),
            command(f"git commit -m 'Update gideon docs for {path}'"),
            command(f"gideon status '>' {path}"),
            command(f"echo `gideon status` {path}"),
            command(f"printf '%s\\n' gideon '' {path}"),
            command(f"printf '%s\\n' gideon ''$(true) {path}"),
            command(f"printf '%s\\n' gideon $(true)\"\" {path}"),
            command(
                r"""awk '/^- \*\*/{print FILENAME": "$0}' """
                ".scratch/slice-4-2/NOTES.md .scratch/improvement-2/NOTES.md"
            ),
            command("python3 - <<'EOF'\nprint(2 ** 10)\nEOF"),
        ])

    def test_kept_turns_requires_the_table_word_and_database_access(self) -> None:
        table = keptturns.KEPT_TURNS_TABLE
        access = "docker exec fictitious-web-1 true"
        no_access = "docker ps"
        nested_refused = []
        nested_allowed = []
        for _ in range(4):
            access = f"sh -c {shlex.quote(access)}"
            no_access = f"sh -c {shlex.quote(no_access)}"
            nested_refused.append(command(f"echo {table}; {access}"))
            nested_allowed.append(command(f"echo {table}; {no_access}"))
        self.check_rule("kept-turns", refused=[
            command(f"echo {sessionhook.KEPT_TURNS_TABLE}; bash -c \"gideon tables r\\ead # don't\""),
            command(rf"gideon tables r\ead {sessionhook.KEPT_TURNS_TABLE} # don't"),
            command(f"gideon $'tables' read {sessionhook.KEPT_TURNS_TABLE}"),
            command(f'''echo {sessionhook.KEPT_TURNS_TABLE}; bash -c "gideon $'tables' read"'''),
            command(f"psql -d fictitious -c 'SELECT id FROM {table}'"),
            command(f"printf '%s\\n' 'SELECT id FROM {table}' | /usr/bin/psql -d fictitious"),
            command(f"sudo gideon tables read <<< 'SELECT id FROM {table}'"),
            command(f"""psql -d fictitious -c 'SELECT id FROM public."{table.upper()}"'"""),
            command(f"docker exec fictitious-postgres-1 echo {table}"),
            command(f"docker compose -p {ci.CI_PROJECT} exec {POSTGRES} echo {table}"),
            command(f"docker compose -p {drill.DRILL_PROJECT} run {POSTGRES} echo {table}"),
            command(f"printf '%s\\n' {table} | sh -c 'docker cp fictitious-container:/fictitious ./'"),
            *nested_refused,
        ], allowed=[
            command("echo fictitious; bash -c \"gideon tables r\\ead # don't\""),
            command(r"gideon tables r\ead fictitious # don't"),
            command(f"grep -n '{table}' migrations"),
            command(f"python3 -m pytest -k {table} tests/test_keptturns.py"),
            command(f"psql -d fictitious -f migrations/0045_{table}.sql"),
            command(f"psql -d fictitious -f tests/test_{table}.py"),
            command(f"docker logs fictitious-postgres-1 | grep '{table}'"),
            command("sudo python3 -m gideon retention sweep"),
            *nested_allowed,
            command("gideon $'tables' read fictitious"),
            command('''echo fictitious; bash -c "gideon $'tables' read"'''),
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
        drill_pg = compose.container_name(POSTGRES, project=drill.DRILL_PROJECT)
        ci_pg = compose.container_name(POSTGRES, project=ci.CI_PROJECT)
        ci_frontend = compose.container_name(FRONTEND, project=ci.CI_PROJECT)
        document = f"{_RENDERED_DIR}/{compose.ComposeArtifact.relative_path}"
        ci_document = f"{ci.CI_ROOT}/{compose.ComposeArtifact.relative_path}"
        production = f"docker compose -p {compose.PROJECT_NAME}"
        sibling = f"docker compose -p {ci.CI_PROJECT}"
        ordinary_service = engine.ENGINE_SERVICE_NAME
        access = ("attach", "export", "commit")
        docker_options = (
            ("-c", "fictitious-context"), ("--context", "fictitious-context"),
            ("-H", "unix:///fictitious.sock"), ("--host", "unix:///fictitious.sock"),
            ("-l", "info"), ("--log-level", "info"), ("--config", "fictitious-config"),
            ("--tlscacert", "fictitious-ca.pem"), ("--tlscert", "fictitious-cert.pem"),
            ("--tlskey", "fictitious-key.pem"),
        )
        sharing_options = ("--net", "--ipc", "--uts", "--userns", "--cgroupns")
        exec_options = (
            ("-e", "FIXTURE=1"), ("--env", "FIXTURE=1"), ("--env-file", "fictitious.env"),
            ("--env-from-file", "fictitious.env"), ("-u", "root"), ("--user", "root"),
            ("-w", "fictitious"), ("--workdir", "fictitious"), ("--detach-keys", "ctrl-x"), ("--index", "2"),
        )
        exec_flags = ("-d", "-i", "-t", "--privileged")
        commit_options = (
            ("-m", "fictitious-note"), ("--message", "fictitious-note"),
            ("-a", "fictitious-author"), ("--author", "fictitious-author"),
            ("-c", "'LABEL fictitious=1'"), ("--change", "'LABEL fictitious=1'"),
        )
        run_options = (
            ("--entrypoint", "fictitious-entrypoint"), ("--name", "fictitious-name"),
            ("--label", "fictitious-label=1"), ("-l", "fictitious-label=1"),
            ("-v", "fictitious-volume:/fictitious"), ("--volume", "fictitious-volume:/fictitious"),
            ("-p", "12345:12346"), ("--publish", "12345:12346"), ("--pull", "missing"),
            ("--cap-add", "NET_ADMIN"), ("--cap-drop", "NET_RAW"), ("--security-opt", "no-new-privileges"),
            ("-e", "FIXTURE=1"), ("-u", "root"), ("-w", "fictitious"),
        )
        # Each value reads as a name, so the option must take it before the service.
        run_name_values = (
            "--label fictitious", "-l fictitious", "-v /fictitious", "--volume /fictitious", "--publish 12345",
            "-f fictitious", "--format fictitious", "--type fictitious",
        )
        sharing_forms = [
            f"{prefix} {verb} {leading} {sharing} fictitious-image"
            for prefix in ("docker", "docker container")
            for verb in ("run", "create")
            for leading in ("--memory 123m", "-h fictitious-host", "--restart on-failure")
            for sharing in (
                "--volumes-from {container}", "--volumes-from={container}",
                "--network container:{container}", "--network=container:{container}",
            )
        ]
        self.check_rule("container", refused=[
            command(rf"docker e\xec {pg} true # don't"),
            command(f"docker exec {pg} true"),
            command(f"docker cp {frontend}:/fictitious ./"),
            *(command(f"docker {verb} {pg}") for verb in ("attach", "export", "commit")),
            command(f"docker container exec {pg} true"),
            command(f"docker container attach {pg}"),
            command(f"docker container cp {frontend}:/fictitious ./"),
            command(f"docker container inspect {frontend}"),
            command(f"/usr/bin/docker exec {pg} true"),
            command(f"sudo docker container exec {pg} true"),
            command(f"docker-compose -p {compose.PROJECT_NAME} exec {POSTGRES} true"),
            command(f"docker-compose -p {drill.DRILL_PROJECT} exec {POSTGRES} true"),
            command(f"/usr/local/bin/docker-compose -p {compose.PROJECT_NAME} exec {POSTGRES} true"),
            command(f"docker-compose --project-name {compose.PROJECT_NAME} cp {FRONTEND}:/fictitious ./"),
            command(f"docker-compose exec {POSTGRES} true", _RENDERED_DIR),
            command(f"docker-compose -f {document} config"),
            *(command(f"docker {option} {value} exec {pg} true") for option, value in docker_options),
            command(f"docker --log-level=info exec {pg} true"),
            command(f"docker -D exec {pg} true"),
            command(f"docker --debug exec {pg} true"),
            command(f"docker --log-level info compose -p {compose.PROJECT_NAME} exec {POSTGRES} true"),
            command(f"docker exec /{pg} true"),
            command(f"docker inspect /{frontend}"),
            command(f"docker exec {compose.PROJECT_NAME}-{POSTGRES}-run-fictitious true"),
            command(f"docker exec {compose.PROJECT_NAME}-{POSTGRES}-2 true"),
            command(f"docker exec {compose.PROJECT_NAME}-{POSTGRES} true"),
            command(f"docker inspect fictitious {frontend}"),
            command(f"docker inspect {frontend} fictitious"),
            # Postgres's environment carries the repository passphrase.
            command(f"docker container inspect {pg}"),
            command(f"docker inspect {pg}"),
            command(f"docker inspect fictitious {pg}"),
            command(f"docker inspect {pg} fictitious"),
            command(f"docker inspect {drill_pg}"),
            command(f"docker cp ./fictitious {frontend}:/fictitious"),
            command(f"docker cp {ci_pg}:/fictitious {frontend}:/fictitious"),
            command(f"{production} cp ./fictitious {FRONTEND}:/fictitious"),
            command(f'{production} exec "$(printf {POSTGRES})" true'),
            command(f"{production} exec"),
            command("docker compose exec ${fixture} true", _RENDERED_DIR),
            command("docker exec"),
            command("docker exec $fixture true"),
            command('docker create --volumes-from "$(printf fictitious)" fictitious-image'),
            command("docker run --volumes-from= fictitious-image"),
            *(command(f"docker {verb} {option} container:{pg} fictitious-image")
              for verb in ("run", "create") for option in sharing_options),
            *(command(f"docker {verb} {option}=container:{frontend} fictitious-image")
              for verb in ("run", "create") for option in sharing_options),
            command(f"docker run --pid container:{pg} fictitious-image"),
            command(f"docker create --pid container:{pg} fictitious-image"),
            command(f"docker run --volumes-from {drill_pg} fictitious-image"),
            command(f"docker create --volumes-from {drill_pg} fictitious-image"),
            *(command(f"{prefix} exec {option} {value} {target} true")
              for prefix, target in (("docker", pg), (production, POSTGRES))
              for option, value in exec_options),
            *(command(f"{prefix} exec {flag} {target} true")
              for prefix, target in (("docker", pg), (production, POSTGRES))
              for flag in exec_flags),
            *(command(f"{prefix} commit {option} {value} {target} fictitious-image")
              for prefix, target in (("docker", pg), (production, POSTGRES))
              for option, value in commit_options),
            *(command(f"{production} run {option} {value} {POSTGRES} true") for option, value in run_options),
            *(command(f"{production} run {option} {POSTGRES} true") for option in run_name_values),
            # After the first operand, inspect's words are all targets and config's options are unread,
            # while a sharing option is read wherever it stands.
            command(f"docker inspect fictitious --format {frontend}"),
            command(f"{production} config {POSTGRES} --services"),
            command(f"docker run fictitious-image --net container:{pg}"),
            command(f"docker attach --detach-keys ctrl-x {pg}"),
            command(f"docker cp -L {frontend}:/fictitious ./"),
            command(f"docker export {pg} -o fictitious.tar"),
            command(f"docker export --output=fictitious.tar {pg}"),
            command(f"docker compose -p{compose.PROJECT_NAME} exec {POSTGRES} true"),
            command(f"docker compose -f{document} exec {POSTGRES} true"),
            command(f"docker -lerror exec {pg} true"),
            command(f"docker -Hunix:///fictitious.sock exec {pg} true"),
            command(f"docker exec -eFIXTURE=1 {pg} true"),
            command(f"docker exec -wfictitious {pg} true"),
            command(f"docker exec -it -u=root {pg} true"),
            command(f"docker exec -- {pg} true"),
            command(f"docker commit -mfictitious {pg} fictitious-image"),
            command(f"docker run --volumes-from {pg}:ro fictitious-image"),
            command(f"docker create --pid=container:{frontend} fictitious-image"),
            command(f"docker exec {drill_pg} true"),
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
            *(command(f"docker compose -p {project} {verb} {service}")
              for project in (compose.PROJECT_NAME, drill.DRILL_PROJECT)
              for verb in access for service in (POSTGRES, FRONTEND)),
            *(command(f"docker compose {verb} {service}", _RENDERED_DIR)
              for verb in access for service in (POSTGRES, FRONTEND)),
            command(f"{production} attach --index 1 {POSTGRES}"),
            command(f"{production} attach --no-stdin {POSTGRES}"),
            *(command(f"{prefix} export {flag} fictitious.tar {target}")
              for prefix, target in (("docker", pg), ("docker container", pg), (production, POSTGRES))
              for flag in ("-o", "--output")),
            *(command(f"{prefix} commit -p {target} fictitious-image")
              for prefix, target in (("docker", pg), ("docker container", pg), (production, POSTGRES))),
            command(f"{production} commit -pm fictitious-note {POSTGRES} fictitious-image"),
            command(f"docker commit -pm fictitious-note {pg} fictitious-image"),
            command(f"docker exec -itu root {pg} true"),
            command(f"{production} exec -Tu root {POSTGRES} true"),
            command(f"docker exec -ituroot {pg} true"),
            command(f"docker run -dp 12345:12346 --volumes-from {pg} fictitious-image"),
            command(f"docker run -p 12345:12346 --volumes-from {pg} fictitious-image"),
            *(command(form.format(container=container))
              for container in (pg, drill_pg) for form in sharing_forms),
            command(f"docker run fictitious-image --volumes-from {pg}"),
            command(f"docker run fictitious-image true --network=container:{pg}"),
            command(f'docker run --memory "$fixture_size" --volumes-from {pg} fictitious-image'),
            command('docker run --memory 123m --volumes-from "$fixture_container" fictitious-image'),
            command("docker run fictitious-image --volumes-from"),
            *(command(f"{prefix} cp {flag} {target}:/fictitious ./")
              for prefix, target in (("docker", pg), (production, POSTGRES))
              for flag in ("-a", "-La")),
            *(command(f"docker commit {compose.container_name(service)} fictitious-image")
              for service in sorted(sessionhook.SECRET_ENV_SERVICES)),
            *(command(f"{production} commit {service} fictitious-image")
              for service in sorted(sessionhook.SECRET_ENV_SERVICES)),
            command(f"docker export -o{backupset.FRONTEND_UPLOADS}/fictitious.tar {pg}"),
            command(f"{production} export {POSTGRES} -o{backupset.FRONTEND_UPLOADS}/fictitious.tar"),
        ], allowed=[
            command(rf"docker e\xec {ci_pg} true # don't"),
            command(f"docker exec {ci_pg} true"),
            command(f"docker container exec {ci_pg} true"),
            command(f"docker container attach {ci_pg}"),
            command(f"docker container cp {compose.container_name(FRONTEND, project=ci.CI_PROJECT)}:/fictitious ./"),
            command(f"docker container inspect {ci_pg}"),
            command(f"/usr/bin/docker exec {ci_pg} true"),
            command(f"sudo docker container exec {ci_pg} true"),
            command(f"docker-compose -p {ci.CI_PROJECT} exec {POSTGRES} true"),
            command(f"/usr/local/bin/docker-compose -p {ci.CI_PROJECT} exec {POSTGRES} true"),
            command(f"docker-compose --project-name {ci.CI_PROJECT} cp {FRONTEND}:/fictitious ./"),
            command(f"docker-compose exec {POSTGRES} true", ci.CI_ROOT),
            command(f"docker-compose -f {document} config --services"),
            *(command(f"docker {option} {value} exec {ci_pg} true") for option, value in docker_options),
            command(f"docker --log-level=info exec {ci_pg} true"),
            command(f"docker -D exec {ci_pg} true"),
            command(f"docker --debug exec {ci_pg} true"),
            command(f"docker --log-level info compose -p {ci.CI_PROJECT} exec {POSTGRES} true"),
            command(f"docker exec /{ci_pg} true"),
            command(f"docker inspect /{ci_pg}"),
            command(f"docker exec {ci.CI_PROJECT}-{POSTGRES}-run-fictitious true"),
            command(f"docker exec {ci.CI_PROJECT}-{POSTGRES}-2 true"),
            command(f"docker exec {ci.CI_PROJECT}-{POSTGRES} true"),
            command(f"docker inspect fictitious {ci_pg}"),
            command(f"docker inspect {ci_pg} fictitious"),
            command(f"docker cp ./fictitious {ci_pg}:/fictitious"),
            command(f"docker cp {ci_pg}:/fictitious {ci_frontend}:/fictitious"),
            command(f"{sibling} cp ./fictitious {FRONTEND}:/fictitious"),
            command(f'{sibling} exec "$(printf {POSTGRES})" true'),
            command(f"{sibling} exec"),
            command("docker compose exec ${fixture} true", ci.CI_ROOT),
            command("docker logs"),
            command(f"docker create --volumes-from {ci_pg} fictitious-image"),
            command(f"docker run --volumes-from={ci_pg} fictitious-image"),
            *(command(f"docker {verb} {option} container:{ci_pg} fictitious-image")
              for verb in ("run", "create") for option in sharing_options),
            *(command(f"docker {verb} {option}=container:{ci_pg} fictitious-image")
              for verb in ("run", "create") for option in sharing_options),
            command(f"docker run --pid container:{ci_pg} fictitious-image"),
            command(f"docker create --pid container:{ci_pg} fictitious-image"),
            command(f"docker run --volumes-from {ci_pg} fictitious-image"),
            *(command(f"{prefix} exec {option} {value} {target} true")
              for prefix, target in (("docker", ci_pg), (sibling, POSTGRES))
              for option, value in exec_options),
            *(command(f"{prefix} exec {flag} {target} true")
              for prefix, target in (("docker", ci_pg), (sibling, POSTGRES))
              for flag in exec_flags),
            *(command(f"{prefix} commit {option} {value} {target} fictitious-image")
              for prefix, target in (("docker", ci_pg), (sibling, POSTGRES))
              for option, value in commit_options),
            *(command(f"{sibling} run {option} {value} {POSTGRES} true") for option, value in run_options),
            *(command(f"{sibling} run {option} {POSTGRES} true") for option in run_name_values),
            command(f"docker inspect --format fictitious {ci_frontend}"),
            command(f"{sibling} config {POSTGRES} --services"),
            command(f"docker run fictitious-image --net container:{ci_pg}"),
            command(f"docker attach --detach-keys ctrl-x {ci_pg}"),
            command(f"docker cp -L {ci_frontend}:/fictitious ./"),
            command(f"docker export {ci_pg} -o fictitious-export.tar"),
            command(f"docker export --output=fictitious-export.tar {ci_pg}"),
            command(f"docker compose -p{ci.CI_PROJECT} exec {POSTGRES} true"),
            command(f"docker compose -f{ci_document} exec {POSTGRES} true"),
            command(f"docker -lerror exec {ci_pg} true"),
            command(f"docker -Hunix:///fictitious.sock exec {ci_pg} true"),
            command(f"docker exec -eFIXTURE=1 {ci_pg} true"),
            command(f"docker exec -wfictitious {ci_pg} true"),
            command(f"docker exec -it -u=root {ci_pg} true"),
            command(f"docker exec -- {ci_pg} true"),
            command(f"docker commit -mfictitious {ci_pg} fictitious-image"),
            command(f"docker exec -uroot {ci_pg} true"),
            command("docker exec fictitious-postgres-1 true"),
            command("docker inspect fictitious-frontend-1"),
            command(f"docker inspect {ci_pg}"),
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
            *(command(f"{sibling} {verb} {service}")
              for verb in access for service in (POSTGRES, FRONTEND)),
            *(command(f"docker compose {verb} {service}", ci.CI_ROOT)
              for verb in access for service in (POSTGRES, FRONTEND)),
            command(f"{sibling} attach --index 1 {POSTGRES}"),
            command(f"{sibling} attach --no-stdin {POSTGRES}"),
            *(command(f"{prefix} export {flag} fictitious.tar {target}")
              for prefix, target in (("docker", ci_pg), ("docker container", ci_pg), (sibling, POSTGRES))
              for flag in ("-o", "--output")),
            *(command(f"{prefix} commit -p {target} fictitious-image")
              for prefix, target in (("docker", ci_pg), ("docker container", ci_pg), (sibling, POSTGRES))),
            command(f"{sibling} commit -pm fictitious-note {POSTGRES} fictitious-image"),
            command(f"docker commit -pm fictitious-note {ci_pg} fictitious-image"),
            command(f"docker exec -itu root {ci_pg} true"),
            command(f"{sibling} exec -Tu root {POSTGRES} true"),
            command(f"docker exec -ituroot {ci_pg} true"),
            command(f"docker run -dp 12345:12346 --volumes-from {ci_pg} fictitious-image"),
            command(f"docker run -p 12345:12346 --volumes-from {ci_pg} fictitious-image"),
            *(command(form.format(container=ci_pg)) for form in sharing_forms),
            command("docker run --memory 123m fictitious-image true"),
            command("docker run fictitious-image true --network host"),
            command(f"{production} run -p 12345:12346 {ordinary_service}"),
            command(f"{production} commit -p {ordinary_service} fictitious-image"),
            command(f"docker commit {compose.container_name(ordinary_service)} fictitious-image"),
            command("docker exec -it fictitious-container true"),
            *(command(f"{prefix} cp {flag} {target}:/fictitious ./")
              for prefix, target in (("docker", ci_pg), (sibling, POSTGRES))
              for flag in ("-a", "-La")),
            *(command(f"docker commit {compose.container_name(service, project=ci.CI_PROJECT)} fictitious-image")
              for service in sorted(sessionhook.SECRET_ENV_SERVICES)),
            *(command(f"{sibling} commit {service} fictitious-image")
              for service in sorted(sessionhook.SECRET_ENV_SERVICES)),
            *(command(f"{prefix} {verb} {target}")
              for service in sorted(sessionhook.SECRET_ENV_SERVICES - sessionhook.DATA_SERVICES - sessionhook.PARSE_SERVICES)
              for prefix, target in (("docker", compose.container_name(service)), (production, service))
              for verb in ("export", "attach")),
        ])

    def test_parse_container_access_is_refused_in_production_and_allowed_in_the_sibling(self) -> None:
        for service in parse.parse_service_names():
            with self.subTest(service=service):
                production = compose.container_name(service)
                sibling = compose.container_name(service, project=ci.CI_PROJECT)
                self.check_rule("container", refused=[
                    *(command(form.format(container=production)) for form in CONTAINER_ACCESS),
                    command(f"docker compose -p {compose.PROJECT_NAME} exec {service} true"),
                    # The service name ends in a number, so its unnumbered container name must not lose it.
                    command(f"docker exec {compose.PROJECT_NAME}-{service} true"),
                    command(f"docker compose cp {service}:/scratch/fictitious ./", _RENDERED_DIR),
                    *(command(f"docker compose -p {compose.PROJECT_NAME} {verb} {service}")
                      for verb in ("attach", "export", "commit")),
                ], allowed=[
                    *(command(form.format(container=sibling)) for form in CONTAINER_ACCESS),
                    command(f"docker compose -p {ci.CI_PROJECT} exec {service} true"),
                    command(f"docker exec {ci.CI_PROJECT}-{service} true"),
                    command(f"docker compose -p {ci.CI_PROJECT} cp {service}:/scratch/fictitious ./"),
                    command(f"docker inspect {production}"),
                    command(f"docker logs {production}"),
                    command(f"docker ps --filter name={production}"),
                    command(f"docker compose -p {compose.PROJECT_NAME} ps {service}"),
                    *(command(f"docker compose -p {ci.CI_PROJECT} {verb} {service}")
                      for verb in ("attach", "export", "commit")),
                ])

    def test_store_container_access_is_refused_in_production_and_the_drill_and_allowed_in_the_sibling(self) -> None:
        def access(service: str, project: str, directory: str) -> list[dict[str, object]]:
            container = compose.container_name(service, project=project)
            return [
                *(command(form.format(container=container)) for form in CONTAINER_ACCESS),
                command(f"docker exec {project}-{service} true"),
                command(f"docker compose cp {service}:/scratch/fictitious ./", directory),
                command(f"docker compose -p {project} cp ./fictitious {service}:/scratch/"),
                *(command(f"docker compose -p {project} {verb} {service}")
                  for verb in ("attach", "export", "commit")),
            ]

        for service in sorted(STORE_SERVICES):
            with self.subTest(service=service):
                production = compose.container_name(service)
                self.check_rule("container", refused=[
                    *access(service, compose.PROJECT_NAME, _RENDERED_DIR),
                    command(f"docker compose -p {compose.PROJECT_NAME} exec {service} true"),
                    command(f"docker compose -p {drill.DRILL_PROJECT} exec {service} true"),
                    *(access(service, drill.DRILL_PROJECT, drill.DRILL_ROOT) if service in DRILL_STORES else []),
                ], allowed=[
                    *access(service, ci.CI_PROJECT, ci.CI_ROOT),
                    command(f"docker compose -p {ci.CI_PROJECT} exec {service} true"),
                    command(f"docker inspect {production}"),
                    command(f"docker logs {production}"),
                    command(f"docker ps --filter name={production}"),
                    command(f"docker compose -p {compose.PROJECT_NAME} ps {service}"),
                ])

    def test_sibling_worker_mount_targets_are_judged_before_container_access(self) -> None:
        sibling = ci.ci_compose_document(ci_inputs())
        volumes = mapping(mapping(sibling["services"])[worker.WORKER_SERVICE_NAME])["volumes"]
        assert isinstance(volumes, list)
        targets = {source: target for source, target, *_ in (volume.split(":") for volume in volumes)}
        container = compose.container_name(worker.WORKER_SERVICE_NAME, project=ci.CI_PROJECT)
        self.check_rule("data-path", refused=[
            command(f"docker exec {container} stat {targets[ci.CI_CASELAW_CAS_ROOT]}"),
            command(f"docker exec {container} stat {targets[ci.CI_SPOOL_ROOT]}"),
        ], allowed=[
            command(f"docker exec {container} stat {targets[ci.CI_WORK_ROOT]}"),
            command(f"docker exec {container} true"),
        ])

    def test_database_clients_and_sibling_relay(self) -> None:
        ci_pg = compose.container_name(POSTGRES, project=ci.CI_PROJECT)
        production_pg = compose.container_name(POSTGRES)
        drill_pg = compose.container_name(POSTGRES, project=drill.DRILL_PROJECT)
        generator = compose.container_name(engine.ENGINE_SERVICE_NAME)
        ci_api = compose.container_name(ci.API_SERVICE_NAME, project=ci.CI_PROJECT)
        ci_worker = compose.container_name(ci.WorkerService.name, project=ci.CI_PROJECT)
        relay_container = compose.container_name(ci.RECORD_RELAY_SERVICE_NAME, project=ci.CI_PROJECT)
        network = compose.network_name(compose.NETWORK_NAME)
        ci_network = f"{ci.CI_PROJECT}_{compose.NETWORK_NAME}"
        database = keptturns.FRONTEND_DATABASE
        self.check_rule("database-client", refused=[
            command(rf"p\sql -d {database} # don't"),
            command(f"psql -d {database}"),
            command(f"psql -d{database}"),
            command(f"psql --dbname={database}"),
            command(f"psql --dbname {database}"),
            command(f"psql {database}"),
            command(f"pg_dump -d{database}"),
            command(f"PGDATABASE={database} psql"),
            command(f"/usr/bin/psql -d {database}"),
            command(f"sudo -u {POSTGRES} psql -d {database}"),
            command(f"psql -h{production_pg}"),
            command(f"psql -h{drill_pg}"),
            command(f"psql --host={production_pg}"),
            command(f"psql -h {compose.PROJECT_NAME}-{POSTGRES}"),
            command(f"psql -h {network}"),
            command(f"PGHOST={production_pg} psql"),
            command(f"psql 'postgresql://fictitious@{production_pg}/fictitious'"),
            command(f"pgbackrest --pg1-host={production_pg} info"),
            command(f"psql -h {ci.CI_PROJECT}-{ci.RECORD_RELAY_SERVICE_NAME}"),
            command(f"psql -h {relay_container}"),
            command(f"psql -h {ci.RECORD_RELAY_SERVICE_NAME}"),
            command(f"psql -h{relay_container}"),
            command(f"docker exec {ci_pg} pg_dump -h {ci.RECORD_RELAY_SERVICE_NAME}"),
            command(f"docker exec {ci_worker} psql -h {network}"),
            command(f"docker exec {generator} psql -h {POSTGRES}"),
            command(f"docker exec {generator} psql -h {POSTGRES} -d fictitious"),
            command(f"docker compose -p {compose.PROJECT_NAME} exec {engine.ENGINE_SERVICE_NAME} psql -h {POSTGRES}"),
            command(f"docker compose exec {engine.ENGINE_SERVICE_NAME} psql -h {POSTGRES}", _RENDERED_DIR),
            command(f"docker exec {POSTGRES} psql -d {database}"),
            command(f"docker compose exec {POSTGRES} psql -d {database}"),
            command(f"export FIXTURE=1; docker compose exec {POSTGRES} psql -d {database}"),
            command(f"docker run --rm fictitious-image psql -d {database}"),
            *(command(f"{client} -h {production_pg}") for client in (
                "psql", "pg_dump", "pg_dumpall", "pg_restore", "pg_basebackup", "pgbackrest",
            )),
            command(f"docker run --network {compose.network_name(compose.NETWORK_NAME)} fictitious psql"),
            command(f"docker run --network {drill.DRILL_PROJECT}_{compose.NETWORK_NAME} fictitious pg_dump"),
            command(f"docker exec {ci_pg} psql -h{ci.RECORD_RELAY_SERVICE_NAME} -d {database}"),
            command(f"docker exec {ci_pg} psql -h {production_pg} -d fictitious"),
            command(f"docker exec fictitious-postgres-1 pg_dump -h {production_pg}"),
            *(command(f"psql -Xh{host}") for host in (production_pg, drill_pg.removesuffix("-1"), drill_pg)),
            command(f"psql -Xd{database}"),
            command(f"pg_dump -wd{database}"),
            command(f"pg_dump -wh{production_pg}"),
        ], allowed=[
            command(r"p\sql -d fictitious # don't"),
            command(f"docker exec {ci_pg} psql -h {POSTGRES} -d {database}"),
            command(f"docker compose exec {POSTGRES} psql -d {database}", ci.CI_ROOT),
            command(f"docker exec fictitious-postgres-1 psql -d {database}"),
            command("psql -d fictitious"),
            command("psql -dfictitious"),
            command("psql --dbname=fictitious"),
            command("psql --dbname fictitious"),
            command("psql fictitious"),
            command("pg_dump -dfictitious"),
            command("PGDATABASE=fictitious psql"),
            command("/usr/bin/psql -d fictitious"),
            command(f"sudo -u {POSTGRES} psql -d fictitious"),
            command(f"psql -h{ci_pg}"),
            command(f"psql --host={ci_pg}"),
            command(f"psql -h {ci.CI_PROJECT}-{POSTGRES}"),
            command(f"psql -h {ci_network}"),
            command(f"PGHOST={ci_pg} psql"),
            command(f"psql 'postgresql://fictitious@{ci_pg}/fictitious'"),
            command(f"pgbackrest --pg1-host={ci_pg} info"),
            command(f"psql -h {ci_pg} -d fictitious"),
            command("psql -h localhost -d fictitious"),
            command(f"psql -h {ci_pg}"),
            command(f"docker exec {ci_pg} pg_dump -h {POSTGRES}"),
            command(f"docker exec {ci_worker} psql -h {POSTGRES}"),
            command(f"docker exec {ci_api} psql -h {POSTGRES}"),
            command(f"docker exec {ci_api} psql -h {POSTGRES} -d fictitious"),
            command(f"docker compose -p {ci.CI_PROJECT} exec {ci.API_SERVICE_NAME} psql -h {POSTGRES}"),
            command(f"docker compose exec {ci.API_SERVICE_NAME} psql -h {POSTGRES}", ci.CI_ROOT),
            command(f"docker exec fictitious-web-1 psql -d {database}"),
            command(f"docker compose -p {ci.CI_PROJECT} exec {POSTGRES} psql -d {database}"),
            command(f"docker compose -p fictitious exec {POSTGRES} psql -d {database}"),
            command(f"export FIXTURE=1; docker compose -p {ci.CI_PROJECT} exec {POSTGRES} psql -d {database}"),
            command("docker run --rm fictitious-image psql -d fictitious"),
            command("psql -Xhlocalhost -d fictitious"),
            command("pg_dump -wdfictitious"),
            command("sudo python3 -m gideon tables read < fictitious.sql"),
        ])

    def test_recursive_shell_readers_take_the_ancestor_check(self) -> None:
        self.check_rule("rendered-secret", refused=[
            command(f"grep -r fictitious {_RENDERED_DIR}"),
            command(f"grep -r fictitious {_RENDERED_DIR}; stat {_RENDERED_DIR}"),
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
            command("rg -g '*.yaml' fictitious # note", _RENDERED_DIR),
            command(r"echo it\'s; rg fictitious # note", _RENDERED_DIR),
            command('echo "it\'s"; rg fictitious # note', _RENDERED_DIR),
            command(r"echo 'a\'; rg fictitious # note", _RENDERED_DIR),
            command(r"echo a\ b; rg fictitious # note", _RENDERED_DIR),
            command(r"echo \\'a'; rg fictitious # note", _RENDERED_DIR),
            command("echo $('true'); rg fictitious # note", _RENDERED_DIR),
            command("echo `true # c`; rg fictitious # note `true`", _RENDERED_DIR),
            command("echo X#b; rg fictitious # note", _RENDERED_DIR),
            command(r"printf $'it\'s'; rg fictitious # note", _RENDERED_DIR),
            command(r"printf $'it\''; rg fictitious # note", _RENDERED_DIR),
            command("ag -G yaml fictitious", _RENDERED_DIR),
            command("grep -r --color # fictitious", _RENDERED_DIR),
            command('echo "$(echo "a # b")"; rg fictitious # note', _RENDERED_DIR),
            command("echo `echo a # b`; rg fictitious # note", _RENDERED_DIR),
            command("rg fictitious \\\n# note", _RENDERED_DIR),
            command(f"true # note \\\ncd {_RENDERED_DIR}\nrg fictitious"),
            command(f"true # note \\\ncd {_RENDERED_DIR}\ngrep -r fictitious"),
            command("cat <<EOF\nit's prose\nEOF\nrg fictitious # note", _RENDERED_DIR),
            command("cd - && grep -r fictitious", _RENDERED_DIR),
            command("ag -r fictitious docs", _RENDERED_DIR),
            command("ag -R fictitious docs", _RENDERED_DIR),
            command("ack -h fictitious docs", _RENDERED_DIR),
            command("ag -Z fictitious docs", _RENDERED_DIR),
            command("find '(fictitious' -name fictitious", _RENDERED_DIR),
            command("'\nrg fictitious # note", _RENDERED_DIR),
            command("cat <<< 'it; rg fictitious # note", _RENDERED_DIR),
            command("cat <<EOF\nit's prose\nEOF\necho 'a #1'; rg fictitious # note", _RENDERED_DIR),
        ], allowed=[
            command("rg '#' compose.yaml", _RENDERED_DIR),
            command("rg 'a # b' compose.yaml # note", _RENDERED_DIR),
            command("grep -r --color=auto fictitious compose.yaml", _RENDERED_DIR),
            command("grep -r --color fictitious compose.yaml", _RENDERED_DIR),
            command("rg -r fictitious other compose.yaml", _RENDERED_DIR),
            command("rg fictitious compose.yaml # note", _RENDERED_DIR),
            command("rg -g '*.yaml' fictitious compose.yaml # note", _RENDERED_DIR),
            command(r"echo it\'s; rg fictitious compose.yaml # note", _RENDERED_DIR),
            command('echo "it\'s"; rg fictitious compose.yaml # note', _RENDERED_DIR),
            command(r"echo 'a\'; rg fictitious compose.yaml # note", _RENDERED_DIR),
            command(r"echo a\ b; rg fictitious compose.yaml # note", _RENDERED_DIR),
            command(r"echo \\'a'; rg fictitious compose.yaml # note", _RENDERED_DIR),
            command("echo $('true'); rg fictitious compose.yaml # note", _RENDERED_DIR),
            command("echo `true # c`; rg fictitious compose.yaml # note `true`", _RENDERED_DIR),
            command("echo X#b; rg fictitious compose.yaml # note", _RENDERED_DIR),
            command(r"printf $'it\'s'; rg fictitious compose.yaml # note", _RENDERED_DIR),
            command(r"printf $'it\''; rg fictitious compose.yaml # note", _RENDERED_DIR),
            command(r"printf $'a\tb'", _RENDERED_DIR),
            command("rg --files compose.yaml", _RENDERED_DIR),
            command("grep -rE 'fictitious|other' compose.yaml", _RENDERED_DIR),
            command("rg fictitious compose.yaml", _RENDERED_DIR),
            command("rg -g '*.yaml' -C 2 fictitious compose.yaml", _RENDERED_DIR),
            command("grep -r fictitious compose.yaml", _RENDERED_DIR),
            command("grep -rn -e fictitious compose.yaml", _RENDERED_DIR),
            command(f"stat {_RENDERED_DIR}"),
            command(f"stat {_RENDERED_DIR}; ls {_RENDERED_DIR}"),
            command(f"ls {_RENDERED_DIR}"),
            command(f"grep fictitious {_RENDERED_DIR}/{FRONTEND}/manifest.yaml"),
            command("grep -c fictitious compose.yaml", _RENDERED_DIR),
            command(f"grep -c fictitious {_RENDERED_DIR}/*.yaml"),
            command("find docs -name fictitious", _RENDERED_DIR),
            command("grep -r fictitious docs"),
            command("git diff --cached"),
            command("cd docs && grep -r fictitious", _RENDERED_DIR),
            command("ag fictitious docs", _RENDERED_DIR),
            command("ack fictitious docs", _RENDERED_DIR),
            command("find docs '(fictitious' -name fictitious", _RENDERED_DIR),
            command("':'\nrg fictitious compose.yaml # note", _RENDERED_DIR),
            command("cat <<< 'it'; rg fictitious compose.yaml # note", _RENDERED_DIR),
            command("cat <<EOF\nit's prose\nEOF\necho 'a #1'; rg fictitious compose.yaml # note", _RENDERED_DIR),
        ])

    def test_inner_commands_and_the_project_compose_runs_as(self) -> None:
        pg = compose.container_name(POSTGRES)
        frontend = compose.container_name(FRONTEND)
        generator = compose.container_name(engine.ENGINE_SERVICE_NAME)
        ci_pg = compose.container_name(POSTGRES, project=ci.CI_PROJECT)
        ci_api = compose.container_name(ci.API_SERVICE_NAME, project=ci.CI_PROJECT)
        production_document = f"{_RENDERED_DIR}/{compose.ComposeArtifact.relative_path}"
        ci_document = f"{ci.CI_ROOT}/{compose.ComposeArtifact.relative_path}"
        compose_options = (
            ("--env-file", "fictitious.env"), ("--profile", "fictitious-profile"), ("--parallel", "2"),
            ("--progress", "plain"), ("--ansi", "never"),
        )
        compose_flags = ("--progress=plain", "--dry-run", "--compatibility")

        def nested(text: str) -> str:
            for _ in range(4):
                text = f"sh -c {shlex.quote(text)}"
            return text

        self.check_rule("container", refused=[
            command(f"docker \\\nexec {pg} true"),
            command(f"sh -c 'docker exec {pg} true'"),
            command(nested(f"docker exec {pg} true")),
            command(f'sudo bash -c "docker inspect {frontend}"'),
            command(f"echo `docker exec {frontend} true`"),
            command(f"docker compose -f {ci_document} -p {compose.PROJECT_NAME} exec {POSTGRES} true"),
            command(f"docker compose -p fictitious -f {production_document} run {FRONTEND} true"),
            command(
                f"COMPOSE_PROJECT_NAME={compose.PROJECT_NAME} sh -c 'docker compose exec {POSTGRES} true'"
            ),
            command(
                f"COMPOSE_PROJECT_NAME={compose.PROJECT_NAME} sh -c 'docker compose \\'\"\nexec {POSTGRES} true\""
            ),
            command(
                f"COMPOSE_PROJECT_NAME={ci.CI_PROJECT} docker compose ps; docker compose exec {POSTGRES} true",
                _RENDERED_DIR,
            ),
            command(
                f"export COMPOSE_PROJECT_NAME={compose.PROJECT_NAME}; "
                f"COMPOSE_PROJECT_NAME={ci.CI_PROJECT} docker compose ps; docker compose exec {POSTGRES} true"
            ),
            command(f"docker compose --project-name {compose.PROJECT_NAME} exec {POSTGRES} true"),
            command(f"docker compose --project-name={compose.PROJECT_NAME} exec {POSTGRES} true"),
            command(f"docker compose -p={compose.PROJECT_NAME} exec {POSTGRES} true"),
            command(f"docker compose -p {drill.DRILL_PROJECT} exec {FRONTEND} true"),
            command(f"docker compose -p {ci.CI_PROJECT} -p {compose.PROJECT_NAME} exec {POSTGRES} true"),
            command(f"docker compose --file {production_document} exec {POSTGRES} true"),
            command(f"docker compose --file={production_document} exec {POSTGRES} true"),
            command(f"COMPOSE_FILE={production_document} docker compose exec {POSTGRES} true"),
            command(f"export COMPOSE_FILE={production_document}; docker compose exec {POSTGRES} true"),
            command(f"export COMPOSE_FILE={production_document} && docker compose exec {POSTGRES} true"),
            command(f"COMPOSE_FILE={production_document}:./fictitious.yaml docker compose exec {POSTGRES} true"),
            command(f"COMPOSE_FILE=./fictitious.yaml:{production_document} docker compose exec {POSTGRES} true"),
            command(f"export COMPOSE_FILE={production_document}:./fictitious.yaml; docker compose exec {POSTGRES} true"),
            command(f"export COMPOSE_FILE=./fictitious.yaml:{production_document}; docker compose exec {POSTGRES} true"),
            command(f"COMPOSE_FILE={production_document} sh -c 'docker compose exec {POSTGRES} true'"),
            command(f"docker compose --project-directory {_RENDERED_DIR} exec {POSTGRES} true"),
            command(f"docker compose --project-directory={_RENDERED_DIR} exec {POSTGRES} true"),
            command(
                f"docker compose --project-directory {ci.CI_ROOT} --project-directory {_RENDERED_DIR} "
                f"exec {POSTGRES} true"
            ),
            *(command(f"docker compose {option} {value} exec {POSTGRES} true", _RENDERED_DIR)
              for option, value in compose_options),
            *(command(f"docker compose {option} {value} -p {compose.PROJECT_NAME} exec {POSTGRES} true")
              for option, value in compose_options),
            *(command(f"docker compose {flag} exec {POSTGRES} true", _RENDERED_DIR) for flag in compose_flags),
            *(command(f"docker compose {flag} -p {compose.PROJECT_NAME} exec {POSTGRES} true")
              for flag in compose_flags),
            command(f"docker compose -p fictitious run {FRONTEND} true", _RENDERED_DIR),
            command(f"docker compose exec {POSTGRES} true", f"{_RENDERED_DIR}/fictitious"),
            command(f"docker compose -f compose.yaml exec {POSTGRES} true", _RENDERED_DIR),
            command(f"docker compose -f ../compose.yaml exec {POSTGRES} true", f"{_RENDERED_DIR}/fictitious"),
            command(f"docker compose -f {_RENDERED_DIR}/override.yaml exec {POSTGRES} true"),
            command(f"docker compose -f {_RENDERED_DIR}/a.yaml -f ./b.yaml exec {POSTGRES} true"),
            command(f"docker compose -f {production_document} -f {ci_document} exec {POSTGRES} true"),
            command(f"docker compose -f {ci_document} -f {production_document} exec {POSTGRES} true"),
            command(f"docker compose -p {ci.CI_PROJECT} -f {production_document} config"),
            command(f"docker compose -f {production_document} -p {ci.CI_PROJECT} run {POSTGRES} true"),
            command(
                f"COMPOSE_PROJECT_NAME={ci.CI_PROJECT} docker compose ps; "
                f"export COMPOSE_PROJECT_NAME={compose.PROJECT_NAME}; docker compose exec {POSTGRES} true"
            ),
            command(
                f"export COMPOSE_PROJECT_NAME={ci.CI_PROJECT}; export COMPOSE_PROJECT_NAME={compose.PROJECT_NAME}; "
                f"docker compose exec {POSTGRES} true"
            ),
            command(
                f"export COMPOSE_FILE={ci_document}; export COMPOSE_FILE={production_document}; "
                f"docker compose exec {POSTGRES} true"
            ),
            command(f"docker exec {ci_pg} sh -c 'docker exec {pg} true'"),
            command(f"docker exec {ci_pg} sh -c 'docker-compose -p {compose.PROJECT_NAME} exec {POSTGRES} true'"),
            command(f"ssh fictitious-host 'docker container exec {pg} true'"),
            # An empty name leaves Compose to infer the project from the document it finds.
            *(command(f"docker compose {name} exec {POSTGRES} true", _RENDERED_DIR)
              for name in ("-p=", "--project-name=", "-p ''")),
            command(f"docker compose --file={_RENDERED_DIR}/fictitious=1.yaml exec {POSTGRES} true"),
            command(f"docker compose --project-directory={_RENDERED_DIR}/fictitious=1 exec {POSTGRES} true"),
        ], allowed=[
            command(f"COMPOSE_PROJECT_NAME={ci.CI_PROJECT} docker compose exec {POSTGRES} true", _RENDERED_DIR),
            command(
                f"COMPOSE_PROJECT_NAME={ci.CI_PROJECT} sh -c 'docker compose \\'\"\nexec {POSTGRES} true\""
            ),
            command(f"sh -c 'docker exec {ci_pg} true'"),
            command(nested(f"docker exec {ci_pg} true")),
            command(f"docker compose -f {production_document} -p {ci.CI_PROJECT} exec {POSTGRES} true"),
            command(f"docker compose -f {ci_document} exec {POSTGRES} true"),
            command(f"docker compose --project-name {ci.CI_PROJECT} exec {POSTGRES} true"),
            command(f"docker compose --project-name={ci.CI_PROJECT} exec {POSTGRES} true"),
            command(f"docker compose -p={ci.CI_PROJECT} exec {POSTGRES} true"),
            command(f"docker compose -p {ci.CI_PROJECT} exec {FRONTEND} true"),
            command(f"docker compose -p {compose.PROJECT_NAME} -p {ci.CI_PROJECT} exec {POSTGRES} true"),
            command(f"docker compose --file {ci_document} exec {POSTGRES} true"),
            command(f"docker compose --file={ci_document} exec {POSTGRES} true"),
            command(f"COMPOSE_FILE={ci_document} docker compose exec {POSTGRES} true"),
            command(f"export COMPOSE_FILE={ci_document}; docker compose exec {POSTGRES} true"),
            command(f"export COMPOSE_FILE={ci_document} && docker compose exec {POSTGRES} true"),
            command(f"COMPOSE_FILE={ci_document}:./fictitious.yaml docker compose exec {POSTGRES} true"),
            command(f"COMPOSE_FILE=./fictitious.yaml:{ci_document} docker compose exec {POSTGRES} true"),
            command(f"export COMPOSE_FILE={ci_document}:./fictitious.yaml; docker compose exec {POSTGRES} true"),
            command(f"export COMPOSE_FILE=./fictitious.yaml:{ci_document}; docker compose exec {POSTGRES} true"),
            command(f"COMPOSE_FILE={ci_document} sh -c 'docker compose exec {POSTGRES} true'"),
            command(f"docker compose --project-directory {ci.CI_ROOT} exec {POSTGRES} true"),
            command(f"docker compose --project-directory={ci.CI_ROOT} exec {POSTGRES} true"),
            command(
                f"docker compose --project-directory {_RENDERED_DIR} --project-directory {ci.CI_ROOT} "
                f"exec {POSTGRES} true"
            ),
            *(command(f"docker compose {option} {value} exec {POSTGRES} true", ci.CI_ROOT)
              for option, value in compose_options),
            *(command(f"docker compose {option} {value} -p {ci.CI_PROJECT} exec {POSTGRES} true")
              for option, value in compose_options),
            *(command(f"docker compose {flag} exec {POSTGRES} true", ci.CI_ROOT) for flag in compose_flags),
            *(command(f"docker compose {flag} -p {ci.CI_PROJECT} exec {POSTGRES} true")
              for flag in compose_flags),
            command(f"docker compose -p fictitious exec {FRONTEND} true", _RENDERED_DIR),
            command(f"docker compose exec {POSTGRES} true", f"{ci.CI_ROOT}/fictitious"),
            command(f"docker compose -f compose.yaml exec {POSTGRES} true", ci.CI_ROOT),
            command(f"docker compose -f ../compose.yaml exec {POSTGRES} true", f"{ci.CI_ROOT}/fictitious"),
            command(f"docker compose -f {ci.CI_ROOT}/override.yaml exec {POSTGRES} true"),
            command("docker compose -f ./other.yaml exec web true"),
            command(f"docker compose -f {ci_document} -f ./other.yaml exec {POSTGRES} true"),
            command(f"docker compose -f ./other.yaml -f {ci_document} exec {POSTGRES} true"),
            command(f"docker compose -p {ci.CI_PROJECT} -f {ci_document} config"),
            command(f"docker compose -f {ci_document} -p {ci.CI_PROJECT} run {POSTGRES} true"),
            command(f"docker exec {ci_pg} sh -c 'docker-compose -p {ci.CI_PROJECT} exec {POSTGRES} true'"),
            command(f"ssh fictitious-host 'docker container exec {ci_pg} true'"),
            *(command(f"docker compose {name} exec {POSTGRES} true", ci.CI_ROOT)
              for name in ("-p=", "--project-name=", "-p ''")),
            command(f"docker compose --file={ci.CI_ROOT}/fictitious=1.yaml exec {POSTGRES} true"),
            command(f"docker compose --project-directory={ci.CI_ROOT}/fictitious=1 exec {POSTGRES} true"),
            command("git commit -m 'fictitious note'"),
        ])
        self.check_rule("database-client", refused=[
            command("sh -c 'psql -d openwebui'"),
            command(f'psql "host={pg} dbname=fictitious"'),
            command(f'docker exec {ci_pg} psql "host={ci.RECORD_RELAY_SERVICE_NAME} dbname=openwebui"'),
            command(f"docker exec {generator} sh -c 'psql -h {POSTGRES[:4]}\\'\"\n{POSTGRES[4:]} -d fictitious\""),
            command(rf"""docker exec {generator} sh -c 'sh -c "sh -c \"psql -h {POSTGRES[:4]}\"{POSTGRES[4:]}"'"""),
            command(f"docker exec {ci_pg} sh -c \"psql 'host={pg} dbname=fictitious'\""),
        ], allowed=[
            command(f'docker exec {ci_pg} psql "host={POSTGRES} dbname=openwebui"'),
            command(f"docker exec {ci_pg} sh -c 'psql -d openwebui -c \"select 1\"'"),
            command(f"docker exec {ci_api} sh -c 'psql -h {POSTGRES[:4]}\\'\"\n{POSTGRES[4:]} -d fictitious\""),
            command(rf"""docker exec {ci_api} sh -c 'sh -c "sh -c \"psql -h {POSTGRES[:4]}\"{POSTGRES[4:]}"'"""),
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
            command(f"tar -xOf{sessionhook.HOOK_PROGRAM}"),
            command("stat /etc/*"),
            call("Edit", {"file_path": settings}),
            call("Write", {"file_path": sessionhook.HOOK_PROGRAM, "content": "fictitious"}),
        ], allowed=[
            read(settings),
            call("Grep", {"path": settings, "pattern": "fictitious"}),
            call("Glob", {"path": sessionhook.MANAGED_SETTINGS_DIR, "pattern": "*.json"}),
            command(f"journalctl -t {sessionhook.HOOK_IDENTIFIER}"),
            command(f"tar -xOf{sessionhook.HOOK_PROGRAM}-fictitious"),
        ])

    def test_adapter_and_managed_files(self) -> None:
        # A range over /etc can expand to the managed OpenCode directory.
        self.check_rule("own-files", refused=[command("stat /etc/[g-z]*")], allowed=[])
        for path in (
            sessionhook.CODEX_REQUIREMENTS, sessionhook.OPENCODE_CONFIG,
            sessionhook.PLUGIN_FILE, sessionhook.ADAPTER_PROGRAM,
        ):
            directory, name = posixpath.split(path)
            # A wildcard in the basename also exercises the glob rule for the program.
            pattern = name[:-1] + "*"
            with self.subTest(path=path):
                self.check_rule("own-files", refused=[
                    command(f"grep -F fictitious {path}"),
                    command(f"ls {directory}/*"),
                    command(f"ls {directory}/{pattern}"),
                    call("Edit", {"file_path": path}),
                    call("Write", {"file_path": path, "content": "fictitious"}),
                ], allowed=[
                    read(path),
                    call("Grep", {"path": path, "pattern": "fictitious"}),
                    call("Glob", {"path": directory, "pattern": pattern}),
                ])

    def test_managed_directories(self) -> None:
        for directory in (
            sessionhook.CODEX_MANAGED_DIR, sessionhook.OPENCODE_MANAGED_DIR, sessionhook.PLUGIN_DIR,
        ):
            path = f"{directory}/fictitious-subdirectory/fictitious-file"
            pattern = f"{directory[:-1]}[{directory[-1]}]/*"
            with self.subTest(directory=directory):
                self.check_rule("own-files", refused=[
                    command(f"stat {directory}"),
                    command(f"ls {pattern}"),
                    command(f"grep -F fictitious {path}"),
                    call("Write", {"file_path": path, "content": "fictitious"}),
                ], allowed=[
                    read(path),
                    call("Glob", {"path": directory, "pattern": "**/*"}),
                    command(f"stat {directory}-fictitious/fictitious-file"),
                ])

    def test_nested_harness(self) -> None:
        self.check_rule("harness", refused=[
            command(f"{escaped(sessionhook.CLAUDE_HARNESS)} --bare # don't"),
            command("claude --bare -p 'fictitious'"),
            command("env CLAUDE_CODE_SIMPLE=1 claude -p fictitious"),
            command("CLAUDE_CODE_SIMPLE=1=x claude -p fictitious"),
            command("export CLAUDE_CODE_SIMPLE=1; claude -p fictitious"),
        ], allowed=[
            command(f"{escaped('fictitious')} --bare # don't"),
            command("claude -p 'fictitious'"),
            command("CLAUDE_CODE_SAFE_MODE=1 claude -p fictitious"),
            command("CLAUDE_CODE_SAFE_MODE=1=x claude -p fictitious"),
            call("Agent", {"prompt": "claude --bare"}),
        ])

    def test_unreadable_input_or_resolver(self) -> None:
        too_many_choices = ",".join(str(choice) for choice in range(257))
        allowed_choices = ",".join(str(choice) for choice in range(256))
        payloads: tuple[object, ...] = (
            None, [], "fictitious", 42, {}, {"tool_name": "Read", "cwd": CWD},
            call("Read", None), call("Read", []), call("Read", "fictitious"),
            call("Read", {}, "relative-cwd"), call("Read", {}, CWD + "\0"),
            call("", {}), {"tool_name": 5, "cwd": CWD, "tool_input": {}}, read("bad\0path"),
            command("bad\0command"), command("ls --fictitious\0"), call("Grep", {"glob": ["fictitious"]}),
            call("Grep", {"path": 5, "pattern": "fictitious"}),
            command(f"stat fictitious-{{{too_many_choices}}}"),
            # A mount value the CSV reader cannot read hides its source.
            command("""docker run --mount 'type=bind,"src=fictitious"x,target=/x' fictitious-image"""),
        )
        for payload in payloads:
            with self.subTest(payload=payload):
                self.assertEqual(sessionhook.decide(payload, resolve=resolve), "unreadable")

        worker = compose.container_name(ci.WorkerService.name, project=ci.CI_PROJECT)
        # Each distinct relative cd doubles the directory set, starting from /.
        steps = [f"cd fictitious-{index}" for index in range(sessionhook._CONTAINER_DIRECTORY_LIMIT.bit_length())]
        # Eight relative cds hold 256 directories with /, and an absolute one adds the 257th.
        bound = "; ".join(f"cd fictitious-{index}" for index in range(8))

        def nested(text: str, depth: int) -> dict[str, object]:
            for _ in range(depth):
                text = f"sh -c {shlex.quote(text)}"
            return command(text, f"{_RENDERED_DIR}/{FRONTEND}")

        substitution = f'''echo "it's $(stat {escaped(frontend_secret())})"'''
        depth = sessionhook._INNER_DEPTH
        self.check_rule("rendered-secret", refused=[
            nested(substitution, depth - 1),
        ], allowed=[
            nested(f'''echo "it's $(stat {escaped('manifest.yaml')})"''', depth - 1),
        ])
        self.check_rule("unreadable", refused=[
            command("ls\necho 'x"),
            command('ls\necho "x'),
            command("ls\necho $(echo x"),
            command("ls\necho `echo x"),
            command("ls\necho ${x"),
            command("'\nrg fictitious compose.yaml # note", _RENDERED_DIR),
            command("cat <<< 'it; rg fictitious compose.yaml # note", _RENDERED_DIR),
            command("cat <<EOF\nit's prose"),
            command("echo $(case a in a) echo q;; esac)"),
            nested(substitution, depth),
            command(r"echo $'\cA'"),
            command(r"echo $'\x{65}'"),
            command(r"echo $'\xc3\xa9'"),
            command(r"echo $'\351'"),
            command(r"echo $'\u00e9'"),
            command(r"echo $'\U0001F600'"),
            command(r"echo $'a\0\cA'"),
            command(f"docker exec {worker} sh -c '{'; '.join(steps)}; true'"),
            command(f"docker exec {worker} sh -c '{bound}; cd /fictitious; true'"),
        ], allowed=[
            command("ls\necho 'x'"),
            command('ls\necho "x"'),
            command("ls\necho $(echo x)"),
            command("ls\necho `echo x`"),
            command("ls\necho ${x}"),
            command("cat <<EOF\nit's prose\nEOF"),
            command("(cat <<'EOF')\nit's prose\nEOF"),
            command(r"grep -F 'C:\Program Files\' README.md"),
            command("case a in a) echo q;; esac"),
            nested('''echo "it's prose"''', depth),
            command(f"docker exec {worker} sh -c '{'; '.join(steps[:-1])}; true'"),
            command(f"docker exec {worker} sh -c '{bound}; true'"),
            command(r"echo $'\x41'"),
            command(r"echo $'\101'"),
            command(r"echo $'\u0041'"),
            command(r"echo $'\U00000041'"),
            command(r"echo $'a\0\x41'"),
        ])

        def broken_resolver(_path: str) -> str:
            raise OSError("fictitious resolver error")

        self.assertEqual(sessionhook.decide(read("fictitious"), resolve=broken_resolver), "unreadable")
        self.assertIsNone(sessionhook.decide(read("fictitious"), resolve=resolve))
        self.assertIsNone(sessionhook.decide(command("ls --fictitious"), resolve=resolve))
        self.assertIsNone(sessionhook.decide(call("Read", {}, CWD), resolve=resolve))
        self.assertIsNone(sessionhook.decide({"tool_name": "Read", "cwd": CWD, "tool_input": {}}, resolve=resolve))
        self.assertIsNone(sessionhook.decide(call("Grep", {"path": "docs", "pattern": "fictitious"}), resolve=resolve))
        self.assertIsNone(sessionhook.decide(command(f"stat fictitious-{{{allowed_choices}}}"), resolve=resolve))


class AgreementTests(unittest.TestCase):
    shell_word = "fictitious-mark"

    class Shape(NamedTuple):
        text: str
        runs: bool
        holds: bool
        rule: str | None
        # Why the form holds a command bash does not run: a shape the reading leaves as command text.
        by_design: str = ""
        open_quote: bool = False
        body: bool = False

    def holds_mark(self, form: str, carries: bool, depth: int = 0) -> bool:
        for words in sessionhook._segments(form):
            if words[0] == self.shell_word:
                return True
            if not carries or depth >= sessionhook._INNER_DEPTH or len(words) != 1:
                continue
            if words[0].startswith(("$(", "`")) and self.holds_mark(*sessionhook._bash_form(words[0]), depth + 1):
                return True
        return False

    def test_commands_agree_with_bash(self) -> None:
        directory = f"{_RENDERED_DIR}/{FRONTEND}"
        stat = f"stat {escaped(frontend_secret())}"
        printf = r'''printf '%s %s\n' $(date +%F) "it's $(@)"'''
        secret = "rendered-secret"
        rows = [
            # A comment ends at the newline even when its last character is a backslash.
            self.Shape("# don't; @", False, False, None),
            self.Shape("# don't\\\n@", True, True, secret),
            *(self.Shape(f"{prefix}# don't\n@", True, True, secret) for prefix in (
                "echo ", "echo\t", "echo\n", ":;", ":&", ":&&", "false||", ":|", ":|&",
                "(true)", "echo \\\n",
            )),
            self.Shape("(# don't\n@)", True, True, secret),
            self.Shape("echo $(# don't\n@)", True, True, secret),
            self.Shape("echo `# don't\n@`", True, True, secret),
            *(self.Shape(f"{prefix}; @ # don't", True, True, secret) for prefix in (
                "echo word#tail", r"echo \#", r"echo a\ #b", "echo '#'", 'echo "#"',
                "echo $'#'", 'echo $"#"', "echo $(true)#tail", "echo $#", "echo ''#tail", "echo ${word:- # }",
                "echo $((2#1))", "echo $[2#1]", "a[2#1]=5", "(( 2#1 ))",
                "echo '<<EOF'", 'echo "<<EOF"', "echo ${word:-<<EOF}",
                "cat <<<EOF",
            )),
            self.Shape("cat <(# don't\n:; @)", True, True, secret),
            self.Shape("echo >(# don't\n:; @)", True, True, secret),
            self.Shape("echo $(echo x # don't\n@)", True, True, secret),
            self.Shape('''echo "it's `@`"''', True, True, secret),
            self.Shape('''echo "it's ${x:-$(@)}"''', True, True, secret),
            self.Shape("echo \"it's $(@)\"", True, True, secret),
            self.Shape(printf, True, True, secret),

            # Quote removal makes the delimiter. Quoting even one letter stops expansion.
            *(self.Shape(f"cat <<{delimiter}\nit's prose\nEOF\n@", True, True, secret)
              for delimiter in ("EOF", "'EOF'", '"EOF"', "E'O'F", 'E"O"F', r"\EOF", r"E\OF")),
            # The first judgment sees visible words even when a quoted body never expands.
            *(self.Shape(f"cat <<{delimiter}\n$(@)\nEOF", False, False, secret, body=True)
              for delimiter in ("'EOF'", '"EOF"', "E'O'F", 'E"O"F', r"\EOF", r"E\OF")),
            self.Shape("cat <<'EOF'\nit's $(@)\nEOF", False, False, None, body=True),
            self.Shape("cat <<''\n@\n\n", False, False, secret, body=True),
            self.Shape("cat <<-true\n\ttrue\n@ # don't\ntrue", True, True, secret),
            self.Shape("cat <<-true\n true\n@\ntrue", False, False, secret, body=True),
            self.Shape("cat <<true\n\ttrue\n@\ntrue", False, False, secret, body=True),
            self.Shape("cat <<true\nit's text\\\ntrue\n@\ntrue", False, False, None, body=True),
            self.Shape("cat <<true\nit's text\\\\\ntrue\n@ # note\ntrue", True, True, secret),
            self.Shape("cat <<true\nit's text\\\\\\\ntrue\n@\ntrue", False, False, None, body=True),
            self.Shape("cat <<'true'\nit's text\\\ntrue\n@ # note\ntrue", True, True, secret),

            self.Shape("cat <<EOF\nit's $(@)\nEOF", True, True, secret),
            self.Shape("cat <<EOF\nit's \\$(@)\nEOF", False, False, None, body=True),
            self.Shape("cat <<EOF\nit's \\\\$(@)\nEOF", True, True, secret),
            self.Shape("cat <<EOF\nit's \\\\\\$(@)\nEOF", False, False, None, body=True),
            self.Shape("cat <<EOF\nit's $((1+$(@)0))\nEOF", True, True, secret),
            self.Shape("cat <<EOF\nit's `@`\nEOF", True, True, secret),
            self.Shape("cat <<EOF\nit's ${x:-$(@)}\nEOF", True, True, secret),
            self.Shape("cat <<EOF\n# it's $(@)\nEOF", True, True, secret),
            self.Shape("cat <<A <<B\nit's $(@)\nA\ntext\nB", True, True, secret),
            self.Shape("cat <<A <<B\ntext\nA\nit's $(@)\nB", True, True, secret),
            self.Shape("cat <<A <<'B'\ntext\nA\n$(@)\nB", False, False, secret, body=True),
            self.Shape("echo $(cat <<EOF\nit's $(@)\nEOF\n)", True, True, secret),
            self.Shape("echo $(cat <<EOF\nit's prose\nEOF\n@)", True, True, secret),

            # Unsure bodies stay visible so a command line cannot disappear.
            # A backslash-newline inside the delimiter is removed before the word is read.
            self.Shape("cat << E\\\nOF\nit's prose\nEOF\n@", True, True, secret),
            # An operator inside a group or substitution closed on its line takes the next lines.
            self.Shape("(cat <<'EOF')\nit's prose\nEOF\n@", True, True, secret),
            self.Shape("(cat <<EOF)\nit's $(@)\nEOF", True, True, secret),
            self.Shape("echo $(cat <<EOF)\nit's prose\nEOF\n@", True, True, secret),
            self.Shape("(cd . && cat <<EOF)\nit's $(@)\nEOF", True, True, secret),
            self.Shape("printf '%s\\n' \"$(cat <<'EOF')\"\nit's prose\nEOF\n@", True, True, secret),
            # A backslash ending a quoted inner text is literal, and the text is read on past it.
            self.Shape("echo 'a b\\'; @ # don't", True, True, secret),
            self.Shape("cat <<EOF\n@ # don't", False, True, secret, "missing end line"),
            *(self.Shape(f"cat <<{word}\n@ # don't\n{end}", False, True, secret, "unread delimiter")
              for word, end in (("$'EOF'", "EOF"), ('$"EOF"', "EOF"), ("$EOF", "$EOF"), ("$(true)", "$(true)"),
                                ("`true`", "`true`"), ("'(EOF)'", "(EOF)"))),
            self.Shape("cat <<$A <<B\ntext\n$A\n@ # don't\nB", False, True, secret, "unread queue"),
            self.Shape("cat <<A <<$B\n@ # don't\nA\ntext\n$B", False, True, secret, "unread queue"),
            self.Shape("cat <<A <<B\n@ # don't\nA\ntext", False, True, secret, "missing end line"),

            *(self.Shape(f"{shape}\n@ # don't\ntrue", True, True, secret) for shape in (
                "echo $((1<<true))", "(( 1 << true ))", "echo $[1<<true]", "a[1<<true]=5", "echo ${x:- # }",
            )),
            self.Shape("echo $((cat <<EOF\n@\nEOF\n) ) # don't", False, True, secret, "arithmetic group"),
            self.Shape("echo 'x\n@", False, False, "unreadable", open_quote=True),
            self.Shape("@\necho 'x", True, True, secret, open_quote=True),
        ]
        for row in rows:
            with self.subTest(row=row):
                self.assertEqual(row.text.count("@"), 1)
                self.assertFalse(row.runs and not row.holds)
                self.assertEqual(row.runs != row.holds, bool(row.by_design))
                with tempfile.TemporaryDirectory() as cwd:
                    result = subprocess.run(
                        ["bash", "-c", row.text.replace("@", "echo marked >&2")],
                        cwd=cwd, env={"LC_ALL": "C"}, stdin=subprocess.DEVNULL,
                        capture_output=True, timeout=5, check=False,
                    )
                self.assertEqual(result.returncode, 2 if row.open_quote else 0, result.stderr)
                self.assertEqual(b"marked" in result.stderr.splitlines(), row.runs)
                text = row.text.replace("@", self.shell_word)
                if row.open_quote:
                    with self.assertRaises(sessionhook._OpenQuote) as raised:
                        sessionhook._bash_form(text)
                    form, carries = raised.exception.form, raised.exception.carries_substitution
                else:
                    form, carries = sessionhook._bash_form(text)
                self.assertEqual(self.holds_mark(form, carries), row.holds)
                if row.body:
                    # Only the end lines disappear. Each body must survive whole, including
                    # the lines before the mark and any earlier body on the same command.
                    *stages, words = sessionhook._segments(form)
                    bodies = [stage[1] for stage in stages if len(stage) == 2 and stage[0] == "<<<"]
                    self.assertTrue(any(self.shell_word in body for body in bodies))
                    line, _, rest = text.partition("\n")
                    self.assertEqual(words, list(shlex.shlex(line, posix=True, punctuation_chars="<")))
                    rest = rest.replace("\\\n", "")
                    for body, delimiter in zip(bodies, words[2::2], strict=True):
                        self.assertTrue(rest.startswith(body))
                        end, _, rest = rest[len(body):].partition("\n")
                        self.assertEqual(end, delimiter.removeprefix("-") if "<<-" in line else delimiter)
                    self.assertEqual(rest, "")
                if row.text == printf:
                    segments = list(sessionhook._segments(form))
                    index = next(i for i, words in enumerate(segments) if words[0] == "printf")
                    self.assertGreater(index, 0)
                    self.assertEqual(segments.pop(index - 1), [f"$({self.shell_word})"])
                    self.assertEqual(segments, list(sessionhook._segments(text)))
                call_text = row.text.replace("@", stat)
                # A refusal meant to exercise the third reading must reach it.
                if row.holds:
                    for quotes in (False, True):
                        earlier = sessionhook._command_rule(call_text, directory, resolve, read_quotes=quotes)
                        self.assertIsNone(earlier)
                refusal = sessionhook.judge(command(call_text, directory), resolve=resolve)
                self.assertEqual(refusal.rule if refusal else None, row.rule)

    def test_continued_pipeline_agrees_with_bash(self) -> None:
        producer = f"echo {self.shell_word}"
        consumer = "cat >&2"
        for prefix, piped in (
            (f"{producer} |\n", True),
            (f"{producer} |&\n", True),
            (f"{producer} | # don't\n", True),
            (f"{producer} |\n\n", True),
            (f"cat <<EOF |\n{self.shell_word}\nEOF\n", True),
            (f"{producer};\n", False),
        ):
            with self.subTest(prefix=prefix):
                text = prefix + consumer
                with tempfile.TemporaryDirectory() as cwd:
                    result = subprocess.run(
                        ["bash", "-c", text], cwd=cwd, env={"LC_ALL": "C"}, stdin=subprocess.DEVNULL,
                        capture_output=True, timeout=5, check=False,
                    )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr, (self.shell_word + "\n").encode() if piped else b"")
                form, _ = sessionhook._bash_form(text)
                segments = list(sessionhook._placed_segments(form))
                if prefix.startswith("cat"):
                    body, position = segments.pop(0)
                    self.assertEqual(body, ["<<<", self.shell_word + "\n"])
                    self.assertEqual(position, ((0, 0, 0),))
                    self.assertEqual(segments[0][1], ((0, 0, 1),))
                (source, start), (sink, end) = segments
                self.assertEqual(source[0], prefix.split()[0])
                self.assertEqual(sink[0], "cat")
                self.assertEqual(len(start), 1)
                group, pipeline, stage = start[0]
                if piped:
                    self.assertEqual(end, ((group, pipeline, stage + 1),))
                else:
                    self.assertEqual(end[0][0], group)
                    self.assertNotEqual(end[0][1], pipeline)


class DollarQuoteTests(unittest.TestCase):
    def test_decoded_words_agree_with_bash(self) -> None:
        forms = (
            r"$'\a'", r"$'\b'", r"$'\e'", r"$'\E'", r"$'\f'", r"$'\n'", r"$'\r'", r"$'\t'", r"$'\v'",
            r"$'\\'", r"$'\''", r"$'\"'", r"$'\?'",
            r"$'\7'", r"$'\41'", r"$'\101'", r"$'\501'", r"$'\x7'", r"$'\x41'",
            r"$'\u7'", r"$'\u41'", r"$'\u041'", r"$'\u0041'",
            r"$'\U7'", r"$'\U41'", r"$'\U041'", r"$'\U0041'",
            r"$'\U00041'", r"$'\U000041'", r"$'\U0000041'", r"$'\U00000041'",
            r"$'\0'", r"$'left\0dropped'right", r"""$'a'$"b"c""",
            r"$'\('", r"$'\8'", r"$'\x'", r"$'\u'", r"$'\U'", r"$'ab\c'", "$'a\\\nb'",
        )
        for locale in ("C", "C.UTF-8"):
            for form in forms:
                with self.subTest(locale=locale, form=form):
                    result = subprocess.run(
                        ["bash", "-c", rf"printf '%s\0' {form}"], env={"LC_ALL": locale},
                        stdin=subprocess.DEVNULL, capture_output=True, timeout=5, check=True,
                    )
                    (word,) = shlex.split(sessionhook._dollar_quotes(form), posix=True)
                    self.assertEqual(word.encode() + b"\0", result.stdout)


class ListedServerTests(unittest.TestCase):
    @patch.object(sessionhook, "MCP_SERVERS", frozenset({"fictitious"}))
    def test_exact_server_name_still_subject_to_path_rules(self) -> None:
        for server, expected in (
            ("fictitious", None),
            ("another", "mcp-server"),
            ("fictitious-extra", "mcp-server"),
            ("Fictitious", "mcp-server"),
        ):
            self.check_call(f"mcp__{server}__lookup", {}, expected)
            self.check_call("ReadMcpResourceTool", {"server": server}, expected)
        self.check_call("mcp__fictitious__lookup", {"path": sessionhook.DRILL_ROOT}, "data-path")
        self.check_call("ReadMcpResourceTool", {"server": "fictitious", "path": sessionhook.DRILL_ROOT}, "data-path")

    def test_release_servers_pass_and_still_meet_the_path_rules(self) -> None:
        for server in sorted(sessionhook.MCP_SERVERS):
            self.check_call(f"mcp__{server}__lookup", {}, None)
            self.check_call("ReadMcpResourceTool", {"server": server}, None)
            self.check_call("Skill", {"skill": f"{server}:skill://fictitious/SKILL.md"}, "mcp-server")
            self.check_call(f"mcp__{server}__lookup", {"path": sessionhook.DRILL_ROOT}, "data-path")
            self.check_call("ReadMcpResourceTool", {"server": server, "path": sessionhook.DRILL_ROOT}, "data-path")
            self.check_call(f"mcp__{server}__lookup", {"command": "pwd"}, None)
            self.check_call(f"mcp__{server}__lookup", {"command": "pwd", "path": sessionhook.DRILL_ROOT}, "data-path")
            self.check_call(f"mcp__{server}__lookup", {"command": f"stat {sessionhook.DRILL_ROOT}"}, "data-path")
        self.check_call("mcp__fictitious__lookup", {}, "mcp-server")
        self.check_call("ReadMcpResourceTool", {}, "mcp-server")

    def check_call(self, tool: str, inputs: dict[str, object], expected: str | None) -> None:
        payload = call(tool, inputs)
        event = {"tool": tool, "input": inputs, "sessionID": SESSION_ID, "directory": CWD}
        for harness, translated in (
            ("direct", payload),
            ("codex", sessionadapter.translate("codex", payload)),
            ("opencode", sessionadapter.translate("opencode", event)),
        ):
            with self.subTest(harness=harness, payload=payload):
                self.assertEqual(sessionhook.decide(translated, resolve=resolve), expected)


class OwnerTests(unittest.TestCase):
    def test_release_mcp_list_starts_empty(self) -> None:
        self.assertEqual(sessionhook.MCP_SERVERS, frozenset({"claude-artifacts", "context7", "exa"}))

    def test_proof_server_stays_unlisted(self) -> None:
        self.assertNotIn(session._PROOF_SERVER, sessionhook.MCP_SERVERS)

    def test_reseed_family(self) -> None:
        self.assertEqual(sessionhook.FAMILY_ROOTS, (backupset.STAGING, sessionhook.OPENSEARCH_DATA_ROOT))
        self.assertEqual(sessionhook.OPENSEARCH_DATA_ROOT, opensearch.OPENSEARCH_DATA_ROOT)
        for sibling in RESEED_SIBLINGS:
            with self.subTest(sibling=sibling):
                self.assertTrue(str(sibling).startswith(sessionhook.OPENSEARCH_DATA_ROOT))
                self.assertFalse(any(sibling.is_relative_to(root) for root in sessionhook.DATA_PATHS))
                self.assertEqual(sessionhook.decide(read(str(sibling)), resolve=resolve), "data-path")

    def test_managed_data_directories_are_classified(self) -> None:
        open_paths = {
            "bulk/snapshots": "case law alone, ruling (a)",
            "work": "case law alone, ruling (a)",
            "models": "the weights tree",
            "registry": "the image mirror",
            "ci": "the sibling's root, out of this ticket's scope",
            "acceptance": "the acceptance harness's throwaway runs",
            "observability/prometheus": "counts and seconds from fixed vocabularies",
            "observability/grafana": (
                "Grafana's own database and boards, no matter's content; ruling (a) names Loki alone, "
                "and ruling (g) records the route to Loki's API"
            ),
        }
        parents = {"fast", "bulk", "observability"}
        classified = set()
        for row in disk._DATA_DIRS:
            name = row.relative_path
            path = disk.DATA_MOUNT / name
            fenced = any(path.is_relative_to(root) for root in sessionhook.DATA_PATHS)
            self.assertEqual(
                sum((fenced, name in open_paths, name in parents)), 1,
                f"{path}: fence it or list it open with a reason, exactly once",
            )
            classified.add(name)
        self.assertLessEqual(set(disk.data_directories()), classified)
        # A listed entry the layout no longer makes is stale.
        self.assertLessEqual(set(open_paths) | parents, classified)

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
        reader = next(spec for spec in stores.ROLE_SPECS if spec.name == stores.OWUI_READER_ROLE)
        self.assertIn(reader.secret_name, sessionhook.FENCED_SECRETS)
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

    def test_review_command_words_and_claude_harness_name_match_their_owners(self) -> None:
        self.assertEqual(sessionhook.REVIEW_COMMAND, tuple(review.COMMAND_PATH.split()))
        self.assertEqual(agentsession.HARNESS_NAMES, {sessionhook.CLAUDE_HARNESS, "codex"} | agentsession.OPENCODE_NAMES)

    def test_store_services_match_production_and_the_drill(self) -> None:
        render_inputs = ci_inputs()
        production = compose._compose_document(render_inputs)
        drill_document = drill.drill_compose_document(render_inputs)
        self.assertEqual(sessionhook.STORE_SERVICES, STORE_SERVICES)
        self.assertLessEqual(sessionhook.STORE_SERVICES, mapping(production["services"]).keys())
        self.assertEqual(sessionhook.STORE_SERVICES & mapping(drill_document["services"]).keys(), DRILL_STORES)
        self.assertTrue(sessionhook.STORE_SERVICES.isdisjoint(sessionhook.DATA_SERVICES))
        self.assertTrue(sessionhook.STORE_SERVICES.isdisjoint(sessionhook.PARSE_SERVICES))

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
            opensearch.OPENSEARCH_DATA_ROOT, opensearch.OPENSEARCH_SNAPSHOTS_ROOT,
            qdrant.QDRANT_DATA_ROOT, qdrant.QDRANT_SNAPSHOTS_ROOT,
            str(cas.ROOT), str(importwalk.IMPORT_HOME), str(parse.PARSE_SPOOL_ROOT), loki.LOKI_DATA_ROOT,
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
    stdin: str, journal: Path, *, resolver: Callable[[str], str] = resolve,
    seat: bool | Callable[[int], bool] = True,
    judgement: Callable[[object], sessionhook.Refusal | None] | None = None,
) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    if judgement is None:
        judgement = partial(sessionhook.judge, resolve=resolver)
    with (
        patch("sys.stdin", io.StringIO(stdin)), redirect_stdout(stdout), redirect_stderr(stderr),
        patch.object(sessionhook, "SYSLOG_SOCKET", str(journal)),
        patch.object(sessionhook, "judge", judgement),
        patch.object(sessionhook, "fenced_caller", seat if callable(seat) else lambda _uid: seat),
    ):
        result = sessionhook.main()
    return result, stdout.getvalue(), stderr.getvalue()


def rule_text_findings(source: str) -> list[str]:
    """Check that every rule expression can be traced to the refusal text table."""

    nodes = list(ast.walk(ast.parse(source)))
    parents = {child: node for node in nodes for child in ast.iter_child_nodes(node)}
    rule_functions = {
        node for node in nodes
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name.endswith("_rule") and node.returns is not None
        and ast.unparse(node.returns) == "str | None"
    }
    rule_names = {node.name for node in rule_functions}

    def enclosing_function(node: ast.AST) -> ast.AST | None:
        while node in parents:
            node = parents[node]
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                return node
        return None

    assignments: dict[tuple[ast.AST | None, str], list[bool]] = {}
    for node in nodes:
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            parent = parents[node]
            value = parent.value if isinstance(parent, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) else None
            from_rule = isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id in rule_names
            assignments.setdefault((enclosing_function(node), node.id), []).append(from_rule)
        elif isinstance(node, ast.arg):
            assignments.setdefault((enclosing_function(node), node.arg), []).append(False)

    findings: list[str] = []

    def check(value: ast.expr | None, position: ast.Call | ast.Return, *, returned: bool = False) -> None:
        if isinstance(value, ast.IfExp):
            check(value.body, position, returned=returned)
            check(value.orelse, position, returned=returned)
            return
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            if value.value not in sessionhook._REFUSALS:
                findings.append(f"line {value.lineno}: unknown rule {value.value!r}")
            return
        if returned and (value is None or isinstance(value, ast.Constant) and value.value is None):
            return
        if isinstance(value, ast.Name) and (function := enclosing_function(position)) is not None:
            writes = assignments.get((function, value.id), [])
            if writes and all(writes):
                return
        line = value.lineno if value is not None else position.lineno
        expression = ast.unparse(value) if value is not None else "<missing>"
        findings.append(f"line {line}: computed rule {expression}")

    for node in nodes:
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "Refusal":
            value = node.args[0] if node.args else next((kw.value for kw in node.keywords if kw.arg == "rule"), None)
            check(value, node)
        elif isinstance(node, ast.Return) and enclosing_function(node) in rule_functions:
            check(node.value, node, returned=True)
    return findings


def cotenant_groups() -> dict[int, str]:
    return {gid: f"fictitious-{gid}" for gid in (5101, 5102, 5103, 5104, 5201, 5202, 5203)}


class EntrypointTests(unittest.TestCase):
    def test_sibling_program_wrapper_forms_pass_for_each_fenced_caller(self) -> None:
        spec, = (spec for spec in devwrappers.WRAPPERS if spec.grammar == "ci-program")
        fence = partial(sessionhook.fenced_caller, owner=lambda: 4242,
                        process_groups=set, database_groups=lambda _uid: set(), group_name=lambda gid: "fictitious-group",
                        caller_name=lambda uid: {4343: sessionhook.SESSIONS_ACCOUNT}[uid])
        with tempfile.TemporaryDirectory() as directory:
            journal = Path(directory) / "missing-log"
            for uid in (0, 4242, 4343):
                self.assertTrue(fence(uid))
                for source in (f"--worktree {CWD}/.claude/worktrees/example-cycle", "--tag v9876.0.0"):
                    for service in program.SERVICES:
                        with (
                            self.subTest(uid=uid, source=source, service=service),
                            patch.object(sessionhook.os, "getuid", return_value=uid),
                            patch("builtins.open") as opened,
                            patch("io.open") as io_opened,
                            patch.object(sessionhook.os, "open") as os_opened,
                        ):
                            payload = command(f"sudo {spec.name} {source} {service} < {CWD}/fictitious-program.py")
                            self.assertEqual(run_hook(json.dumps(payload), journal, seat=fence), (0, "", ""))
                            opened.assert_not_called()
                            io_opened.assert_not_called()
                            os_opened.assert_not_called()

    def test_mcp_refusal_shows_the_prefixed_server(self) -> None:
        payload = call("mcp__fictitious__lookup", {})
        with tempfile.TemporaryDirectory() as directory:
            status, stdout, stderr = run_hook(json.dumps(payload), Path(directory) / "missing-log")
        self.assertEqual((status, stdout), (2, ""))
        self.assertIn("(mcp-server): This call reaches an MCP server the release's list does not name.", stderr)
        self.assertIn("It matched fictitious.", stderr)
        self.assertIn(sessionhook._MCP_FIX, stderr)
        self.assertNotIn(sessionhook._FIX, stderr)

    def test_mcp_refusal_and_journal_omit_the_carried_server(self) -> None:
        payload = call("ReadMcpResourceTool!", {"server": "fictitious-private-marker"})
        with tempfile.TemporaryDirectory() as directory, patch.object(sessionhook.socket, "socket") as factory:
            journal = Path(directory) / "log"
            sender = factory.return_value.__enter__.return_value
            sender.sendto.side_effect = lambda message, _address: len(message)
            status, stdout, stderr = run_hook(json.dumps(payload), journal)
            self.assertEqual((status, stdout), (2, ""))
            self.assertIn("(mcp-server)", stderr)
            self.assertNotIn("It matched", stderr)
            self.assertNotIn("fictitious-private-marker", stderr)
            sender.sendto.assert_called_once_with(
                f"<13>{sessionhook.HOOK_IDENTIFIER}: session={SESSION_ID} tool=ReadMcpResourceTool rule=mcp-server".encode(
                    "ascii",
                ),
                str(journal),
            )

    def test_mcp_refusal_and_journal_omit_the_skill_address(self) -> None:
        payload = call("Skill", {"skill": "fictitious:private-scheme://private-entry/SKILL.md"})
        with tempfile.TemporaryDirectory() as directory, patch.object(sessionhook.socket, "socket") as factory:
            journal = Path(directory) / "log"
            sender = factory.return_value.__enter__.return_value
            sender.sendto.side_effect = lambda message, _address: len(message)
            status, stdout, stderr = run_hook(json.dumps(payload), journal)
            self.assertEqual((status, stdout), (2, ""))
            self.assertIn(f"(mcp-server): {sessionhook._SKILL_ADDRESS} {sessionhook._SKILL_ADDRESS_FIX}", stderr)
            self.assertNotIn(sessionhook._MCP_FIX, stderr)
            self.assertNotIn(sessionhook._FIX, stderr)
            for part in ("fictitious", "private-scheme", "private-entry", "SKILL.md"):
                self.assertNotIn(part, stderr)
            sender.sendto.assert_called_once_with(
                f"<13>{sessionhook.HOOK_IDENTIFIER}: session={SESSION_ID} tool=Skill rule=mcp-server".encode("ascii"),
                str(journal),
            )

    def test_missing_skill_name_uses_the_standing_mcp_refusal(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            status, stdout, stderr = run_hook(json.dumps(call("Skill", {})), Path(directory) / "missing-log")
        self.assertEqual((status, stdout), (2, ""))
        self.assertIn(f"(mcp-server): {sessionhook._REFUSALS['mcp-server']} {sessionhook._MCP_FIX}", stderr)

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
            sender.setblocking.assert_called_once_with(False)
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

    def test_broken_stderr_preserves_the_refusal(self) -> None:
        payload = json.dumps(read(drill.DRILL_ROOT))
        with (
            tempfile.TemporaryDirectory() as directory,
            patch("sys.stdin", io.StringIO(payload)),
            patch("sys.stderr") as stderr,
            patch.object(sessionhook, "SYSLOG_SOCKET", str(Path(directory) / "missing-log")),
            patch.object(sessionhook, "judge", partial(sessionhook.judge, resolve=resolve)),
            patch.object(sessionhook, "fenced_caller", return_value=True),
        ):
            stderr.write.side_effect = OSError("fictitious diagnostic error")
            self.assertEqual(sessionhook.main(), 2)
            stderr.write.assert_called()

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
            for stdin in (
                "", '{"fictitious-private":', "[]", "{}", '{"tool_input": NaN}',
                json.dumps(call("Read", {"file_path": "fictitious-public", "limit": float("nan")})),
            ):
                with self.subTest(stdin=stdin):
                    status, stdout, stderr = run_hook(stdin, journal)
                    self.assertEqual(status, 2, stderr)
                    self.assertEqual(stdout, "")
                    self.assertIn("(unreadable)", stderr)
                    self.assertNotIn("fictitious-private", stderr)

    def test_unknown_rule_uses_the_unreadable_refusal(self) -> None:
        class UnhashableRule(str):
            __hash__ = None  # type: ignore[assignment]

        lead = f"{sessionhook.HOOK_IDENTIFIER} (unreadable): {sessionhook._REFUSALS['unreadable']} {sessionhook._FIX}"
        payload = json.dumps(command("stat fictitious-public"))
        with tempfile.TemporaryDirectory() as directory:
            journal = Path(directory) / "log"
            for rule in ("fictitious-rule", 42, ["fictitious-rule"], UnhashableRule("fictitious-rule")):
                refusal = sessionhook.Refusal(cast(str, rule), "fictitious-word", "/fictitious-directory")
                for journal_present in (True, False):
                    with self.subTest(rule=rule, journal_present=journal_present), patch.object(
                        sessionhook.socket, "socket",
                    ) as factory:
                        sender = factory.return_value.__enter__.return_value
                        if journal_present:
                            sender.sendto.side_effect = lambda message, _address: len(message)
                        else:
                            sender.sendto.side_effect = FileNotFoundError("fictitious missing journal")
                        status, stdout, stderr = run_hook(payload, journal, judgement=Mock(return_value=refusal))
                        note = "" if journal_present else " The journal line was not written."
                        self.assertEqual((status, stdout, stderr), (2, "", f"{lead}{note}\n"))
                        sender.sendto.assert_called_once_with(
                            f"<13>{sessionhook.HOOK_IDENTIFIER}: session={SESSION_ID} tool=Bash rule=unreadable".encode("ascii"),
                            str(journal),
                        )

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

    def test_rule_positions_have_refusal_text(self) -> None:
        self.assertEqual(rule_text_findings(SOURCE.read_text(encoding="utf-8")), [])
        known_rule = next(iter(sessionhook._REFUSALS))
        valid_source = (
            f"def fictitious_rule() -> str | None:\n    return {known_rule!r} if fictitious_condition else None\n"
            "def fictitious_judge():\n    rule = fictitious_rule()\n"
        )
        self.assertEqual(rule_text_findings(valid_source + "    return Refusal(rule=rule)\n"), [])
        for source, expected in (
            ("Refusal('fictitious-rule')", "line 1: unknown rule 'fictitious-rule'"),
            ("Refusal(rule='fictitious-rule')", "line 1: unknown rule 'fictitious-rule'"),
            ("def fictitious_rule() -> str | None:\n    return 'fictitious-rule'",
             "line 2: unknown rule 'fictitious-rule'"),
            ("Refusal('fictitious' + '-rule')", "line 1: computed rule 'fictitious' + '-rule'"),
            (valid_source + "    rule = 'fictitious-rule'\n    return Refusal(rule)\n",
             "line 6: computed rule rule"),
        ):
            with self.subTest(source=source):
                self.assertEqual(rule_text_findings(source), [expected])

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

        process = Mock(return_value={5101})
        database = Mock(return_value={5102})
        name = Mock(return_value="fictitious-group")
        fence = partial(sessionhook.fenced_caller, process_groups=process,
                        database_groups=database, group_name=name)
        self.assertTrue(fence(0, owner=unexpected_owner, caller_name=unexpected_name))
        self.assertTrue(fence(4242, owner=lambda: 4242, caller_name=unexpected_name))
        self.assertTrue(fence(4343, owner=lambda: 4242, caller_name=names))
        process.assert_not_called()
        database.assert_not_called()
        name.assert_not_called()
        self.assertFalse(fence(4444, owner=lambda: 4242, caller_name=names))
        # An absent sessions account leaves a co-tenant's own record readable, and it passes.
        self.assertFalse(fence(4444, owner=lambda: 4242, caller_name=lambda _uid: "fictitious-cotenant"))
        self.assertTrue(fence(4444, owner=lambda: 4242, caller_name=missing_record))
        self.assertTrue(fence(4444, owner=lambda: 4242, caller_name=failed_lookup))
        self.assertTrue(fence(4343, owner=unreadable, caller_name=unexpected_name))

    def test_fenced_groups_are_exactly_the_four_group_names(self) -> None:
        self.assertEqual(sessionhook.FENCED_GROUPS, {"sudo", "docker", "lxd", "libvirt"})
        self.assertNotIn(sessionhook.SESSIONS_ACCOUNT, sessionhook.FENCED_GROUPS)
        for key, value in vars(sessionhook).items():
            if key.endswith("_ACCOUNT"):
                self.assertNotIn(value, sessionhook.FENCED_GROUPS, key)

    def cotenant(self, names: dict[int, str]) -> None:
        """Give the hook fictitious kernel and database records for one co-tenant."""
        record = SimpleNamespace(pw_name="fictitious-cotenant", pw_gid=5201)
        kernel = self.enterContext(patch.object(sessionhook, "os", wraps=sessionhook.os))
        kernel.getuid.return_value = 4444
        kernel.stat.return_value = SimpleNamespace(st_uid=4242)
        kernel.getgid.return_value = 5101
        kernel.getegid.return_value = 5102
        kernel.getgroups.return_value = [5103, 5104]
        memberships = {(record.pw_name, record.pw_gid): [5202, 5203]}
        kernel.getgrouplist.side_effect = lambda name, primary: memberships[name, primary]
        self.enterContext(patch.object(sessionhook.pwd, "getpwuid", side_effect={4444: record}.__getitem__))
        self.enterContext(patch.object(sessionhook.grp, "getgrgid",
                                       side_effect=lambda gid: SimpleNamespace(gr_name=names[gid])))

    def test_default_readers_include_every_held_group(self) -> None:
        self.cotenant({5203: "fictitious-group"})
        self.assertEqual(sessionhook._process_groups(), {5101, 5102, 5103, 5104})
        self.assertEqual(sessionhook._database_groups(4444), {5201, 5202, 5203})
        self.assertEqual(sessionhook._group_name(5203), "fictitious-group")

    def test_each_group_fences_by_either_source_alone(self) -> None:
        names = cotenant_groups()
        self.cotenant(names)
        self.assertFalse(sessionhook.fenced_caller(4444))
        for group in sessionhook.FENCED_GROUPS:
            for gid in names:
                with self.subTest(group=group, gid=gid), patch.dict(names, {gid: group}):
                    self.assertTrue(sessionhook.fenced_caller(4444))

    def test_missing_group_does_not_fence_other_groups_holders(self) -> None:
        for absent in sessionhook.FENCED_GROUPS:
            names = dict(enumerate(sorted(sessionhook.FENCED_GROUPS - {absent}), start=5301))
            names[5401] = "fictitious-other"
            # A lookup of the absent group by name fails, so a hook reading the four
            # groups' records instead of the held ids' names would fence this caller.
            records = {name: SimpleNamespace(gr_gid=gid) for gid, name in names.items()}
            with (
                self.subTest(absent=absent),
                patch.object(sessionhook.grp, "getgrnam", side_effect=records.__getitem__),
            ):
                self.assertFalse(sessionhook.fenced_caller(
                    4444, owner=lambda: 4242, caller_name=lambda uid: "fictitious-cotenant",
                    process_groups=lambda: {5401}, database_groups=lambda uid: {5401},
                    group_name=names.__getitem__,
                ))

    def test_unreadable_groups_fence_the_caller(self) -> None:
        for reader in ("process", "database", "name"):
            with self.subTest(reader=reader):
                process = Mock(return_value={5101})
                database = Mock(return_value={5201})
                name = Mock(return_value="fictitious-group")
                failed = {"process": process, "database": database, "name": name}[reader]
                failed.side_effect = KeyError(5101) if reader == "name" else OSError()
                self.assertTrue(sessionhook.fenced_caller(
                    4444, owner=lambda: 4242, caller_name=lambda uid: "fictitious-cotenant",
                    process_groups=process, database_groups=database, group_name=name,
                ))
                failed.assert_called_once()

    def test_another_account_passes_a_fenced_call_silently(self) -> None:
        self.cotenant(cotenant_groups())
        with tempfile.TemporaryDirectory() as directory, patch.object(sessionhook, "_journal") as journal_line:
            journal = Path(directory) / "missing-log"
            payload = command(f"stat {backupset.FRONTEND_UPLOADS}/fictitious-private")
            lookup = call("mcp__fictitious__lookup", {})
            resource = call("ReadMcpResourceTool", {"server": "fictitious", "uri": "fictitious://example"})
            for stdin in (json.dumps(payload), json.dumps(lookup), json.dumps(resource), "not json"):
                with self.subTest(stdin=stdin):
                    self.assertEqual(run_hook(stdin, journal, seat=sessionhook.fenced_caller), (0, "", ""))
                    journal_line.assert_not_called()

    def test_database_group_holder_meets_each_rule_and_passes_a_public_call(self) -> None:
        names = cotenant_groups()
        names[5203] = min(sessionhook.FENCED_GROUPS)
        self.cotenant(names)
        postgres = compose.container_name(POSTGRES, project=sessionhook.PRODUCTION_PROJECT)
        with tempfile.TemporaryDirectory() as directory:
            run = partial(run_hook, journal=Path(directory) / "missing-log", seat=sessionhook.fenced_caller)
            for rule, stdin in (
                ("unreadable", "not json"),
                ("data-path", json.dumps(read(f"{sessionhook.DRILL_ROOT}/fictitious-private"))),
                ("container", json.dumps(command(f"docker exec {postgres} true"))),
                ("own-files", json.dumps(command(f"stat {sessionhook.HOOK_PROGRAM}"))),
                ("harness", json.dumps(command("claude --bare"))),
            ):
                with self.subTest(rule=rule):
                    status, stdout, stderr = run(stdin)
                    self.assertEqual(status, 2, stderr)
                    self.assertEqual(stdout, "")
                    self.assertIn(f"({rule})", stderr)
            self.assertEqual(run(json.dumps(read("fictitious-public"))), (0, "", ""))

    def test_copied_program_runs_by_path(self) -> None:
        path = review.COMMAND_PATH
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            program = root / sessionhook.HOOK_IDENTIFIER
            listed = root / "listed-hook"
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
            # A second copy lists one fictitious server, so the pass arm is held on the file too.
            prefix = "MCP_SERVERS: Final[frozenset[str]] = "
            declaration = prefix + 'frozenset({"claude-artifacts", "context7", "exa"})'
            self.assertEqual(source.splitlines().count(declaration), 1)
            listed.write_text(source.replace(declaration, prefix + "frozenset({'fictitious'})"), encoding="utf-8")
            listed.chmod(0o755)
            lookup = call("mcp__fictitious__lookup", {}, str(root))
            for hook, payload, expected, word in (
                (program, read(str(root / "fictitious-public"), str(root)), None, ""),
                (program, command(f"gideon {path}", str(root)), "review", path),
                (program, lookup, "mcp-server", "fictitious"),
                (program, call("mcp__context7__resolve-library-id", {}, str(root)), None, ""),
                (listed, lookup, None, ""),
                (listed, call("Skill", {"skill": "fictitious:skill://other/SKILL.md"}, str(root)), "mcp-server", None),
                (listed, call("mcp__another__lookup", {}, str(root)), "mcp-server", "another"),
            ):
                with self.subTest(hook=hook.name, payload=payload):
                    result = subprocess.run(
                        [str(hook)], input=json.dumps(payload), cwd=root,
                        capture_output=True, text=True, check=False,
                    )
                    self.assertEqual(result.returncode, 0 if expected is None else 2, result.stderr)
                    self.assertEqual(result.stdout, "")
                    if expected is None:
                        self.assertEqual(result.stderr, "")
                    else:
                        self.assertIn(f"({expected})", result.stderr)
                        if word is None:
                            self.assertIn(sessionhook._SKILL_ADDRESS, result.stderr)
                        else:
                            self.assertIn(f"It matched {word}.", result.stderr)
                        self.assertIn("The journal line was not written.", result.stderr)

            # Run the same copied program with fictitious kernel and account database ids.
            # All three callers differ from root and the temporary install home's owner.
            sessions_uid = root.stat().st_uid + 1
            runner = """
import grp
import os
import pwd
import runpy
import sys
from types import SimpleNamespace
from unittest.mock import patch

program, account, sessions_uid, caller, source, group = sys.argv[1:]
def lookup(uid):
    if uid == int(sessions_uid):
        return SimpleNamespace(pw_name=account, pw_gid=5101)
    if uid == int(sessions_uid) + 1:
        return SimpleNamespace(pw_name="fictitious-cotenant", pw_gid=5101)
    raise KeyError(uid)

def group_record(gid):
    return SimpleNamespace(gr_name={5101: "fictitious-group", 5102: group}[gid])

with (
    patch.object(os, "getuid", return_value=int(caller)),
    patch.object(pwd, "getpwuid", side_effect=lookup),
    patch.object(os, "getgid", return_value=5101),
    patch.object(os, "getegid", return_value=5101),
    patch.object(os, "getgroups", return_value={"process": [5102], "unreadable": [5103]}.get(source, [])),
    patch.object(os, "getgrouplist", return_value=[5102] if source == "database" else []),
    patch.object(grp, "getgrgid", side_effect=group_record),
):
    runpy.run_path(program, run_name="__main__")
"""
            # The third caller's record cannot be read, so it is fenced.
            for payload, rule in (
                (command(f"stat {backupset.FRONTEND_UPLOADS}/fictitious-private", str(root)), "data-path"),
                (lookup, "mcp-server"),
            ):
                for caller, source_name, expected_status in (
                    (sessions_uid, "none", 2), (sessions_uid + 1, "none", 0), (sessions_uid + 2, "none", 2),
                    (sessions_uid + 1, "process", 2), (sessions_uid + 1, "database", 2),
                    (sessions_uid + 1, "unreadable", 2),
                ):
                    with self.subTest(caller=caller, source=source_name, rule=rule):
                        result = subprocess.run(
                            [sys.executable, "-I", "-c", runner, str(program), account, str(sessions_uid),
                             str(caller), source_name, min(sessionhook.FENCED_GROUPS)],
                            input=json.dumps(payload), cwd=root, capture_output=True, text=True, check=False,
                        )
                        self.assertEqual(result.returncode, expected_status, result.stderr)
                        self.assertEqual(result.stdout, "")
                        if expected_status == 2:
                            self.assertIn(f"({rule})", result.stderr)
                        else:
                            self.assertEqual(result.stderr, "")
