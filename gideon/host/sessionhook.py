#!/usr/bin/python3 -I
"""Refuse a session's direct touch of users' data before a tool runs.

Rule             Refuses
---------------  -------------------------------------------------------------
data-path        Postgres, uploads, backup and drill data, age identity,
                 OpenSearch and Qdrant data and snapshots, the parse spool,
                 the content-addressed store, and Loki logs
rendered-secret  Rendered environment files carrying secrets
secret           Fenced host secrets and their mounts in GIDEON containers
review           The feedback review command where its words follow the program word (_runs_review)
kept-turns       The kept-turns table in a command that also names database access
container        Data-bearing container access and disclosure of secret env files
database-client  Clients aimed at production or drill Postgres
own-files        Shell access to fence programs or policies, and file tools that can edit them
harness          Nested Claude sessions in minimal mode
mcp-server       A call to an MCP server the release's list does not name,
                 or a skill named by address
unreadable       Unreadable calls and internal errors

MCP_SERVERS, the servers a fenced caller may reach, names claude-artifacts, context7,
and exa, and a server joins only by the developer's ruling on where its calls go.
context7 carries a library name and a session's question to Upstash, exa a query, an
address, or a research task to Exa Labs, and claude-artifacts a page, its data, and the
files it reads by path to the developer's claude.ai account. None may carry a client's
text, and each adds a party but no route, since WebFetch already reaches any host. A
name is trusted as the account's own configuration holds it, the account and root alone
writing that list, and the rule lists servers, so each listed server's every tool
passes. A tool named mcp__<server>__<tool> names its server in the tool name;
any other name carrying mcp in any letter case is judged by the server field
of its input. An unlisted, empty, or absent server is refused, and a listed
server's call still meets the command and path rules. Claude Code's Skill names
a skill in its skill field, OpenCode's skill in its id field. A name holding ://
anywhere, or both a colon and a slash after its first colon, is an address. The
rule refuses it whatever server it names, because it asks a server for an entry
the server never listed and carries the model's text there before any approval,
and no session's work needs that form. An absent, empty, or non-string name is
refused as an absent server is.

A refusal that matches a word shows it to the session. The journal records the rule.

The open secrets support by-file proofs against services that store no user text.
* engine_api_key authenticates a proof to the generator.
* embed_api_key authenticates a proof to the embedding server.
* rerank_2_api_key authenticates a proof to the reranker.
* gideon_api_key authenticates a proof to the GIDEON API.
* gideon_eval_password signs in as the evaluation identity.
* gideon_eval_api_key authenticates a proof as the evaluation identity.

The sibling mounts production's model-server keys and its corpus reader's
password. The corpus mount and production's metrics and turn reader passwords
are fenced.

The hook judges the calls of root, the account owning the install home, and
the development sessions' account. It also judges callers holding sudo, docker,
lxd, or libvirt in the process or the account database. An unreadable owner,
account, group list, or held group's name puts the caller under the same rules.
Other callers holding none of the four pass at once.

Outside the first three, a sudoers entry naming an account or another privileged
group can grant root without any of the four. The group database can also return
a partial list that the hook cannot distinguish from a complete one. A caller
missed either way meets neither the fence nor the wall. The wall's entries apply
only to gideon-dev and leave every other account's access as it was.

The hook judges visible text and paths.

It judges a word quoted $'…' or $"…" as written and as bash reads it, and refuses
escapes outside the set it decodes. A command both readings allow is judged again
in the words bash 5.3.9 makes: comments and here-document bodies fall outside
them. A body and the literal words of earlier stages that pipe into a GIDEON
container call are read as words of that call. A substitution in an unquoted
body is judged as a command, since bash runs it. A call whose quotes bash
leaves open is refused, and so is one holding a case inside a substitution or
group, whose pattern's ) the reading could take for the close. It reads a
backtick body as written, before bash removes its escapes, and searches the text
for the kept-turns table's name, so a name written with an escape passes that
rule. An inner command's text may be prose, so in that reading
its words after an open quote, or all of it beside the case shape, go unread. It
follows no alias, function, or shell option that changes what bash reads. It
cannot see a word carried in a variable or a ${…} default, or the text bash takes
from a message catalog when it translates a $"…" string. It cannot see text a
stage assembles or reads through a format's escapes, xargs, or a file's contents.

It starts no child and reads no file contents, including scripts named in a
command. A person with root can change the fence. A person's own ! command or
@ mention is subject to the person's-read rule. Managed policy precedence,
workflow agents, and harness updates need verification in the running harness.

Claude Code calls the hook directly; Codex CLI and OpenCode call it through the
session adapter. No hook sees Codex's input typed into an open shell session,
its hosted tools and MCP app calls, another hook's rewrite after the check, or
a shell-startup file run before the hook; nor OpenCode's file mentions, its
server's own shell and file routes, full Code Mode's file globals, a plugin
that fails to load, or a session's own working directory under its experimental
machines flag, which the adapter judges as the plugin's load directory. A person's
own prompt command or resource mention is the person's act.

Each harness connects its enabled configured servers around a session's start,
before any call the hook judges; no run or source shows a prompt's text sent
there. Run against one local stdio server, Claude Code gave the child the
working directory and its whole environment with names of its own (a session
id, the project directory, a messaging token) and answered a roots request with
the working directory, inside a skill's read too; Codex gave a filtered
environment and the working directory and answered roots with none. By
documentation, interactive Claude Code holds a project file's server until it
is approved while print mode connects it unapproved, a remote server with a
cached tool list may connect at first use, a disabled one is not connected, and
two settings can cut the child's environment; by source, OpenCode passes its
whole environment and answers roots with a directory. One local server's run
settles nothing for a remote server, a project file's server, or a cut
environment. Claude Code's Skill (by run) and OpenCode's skill (by source)
carry a name and no server field. A user-added server and a plugin name their
skills alike, so the rule passes a listed skill's load for any server. By run
under Claude Code the server received no model text at a load: it already held
the environment and working directory from connection, and learned which of its
own skills loaded and when, returning the skill's instructions to the session.
By a second run, a refused address stopped the call before any request reached
the server. Two questions stay unread: whether a model's Skill call can run a
server's prompt and carry its arguments, and how OpenCode behaves at run. Codex
offers no configured server's skill. OpenCode keeps a tool's namespace in the
event's info, which the plugin does not pass on; MCP
tools are Code Mode tools the adapter refuses through execute unless the
account's configuration makes them direct, and a direct one goes on to the
command and path rules unless its name carries mcp. Every resource tool the three harnesses publish carries mcp
in its name, so the second arm reads it. The recorded study holds each reading
and what stays unread. For the sessions' account, the account wall carries what
no hook sees.
"""

import csv
import grp
import json
import os
import posixpath
import pwd
import re
import shlex
import socket
import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import suppress
from dataclasses import dataclass
from fnmatch import fnmatchcase
from itertools import chain, dropwhile, takewhile
from typing import Final

# Host data roots and identity from backupset, render.services, steps.site_dirs,
# render.opensearch, render.qdrant, cas, importwalk, render.parse, and render.loki.
BACKUP_STAGING: Final = "/data/backup-staging"
DRILL_ROOT: Final = "/data/drill"
OPENSEARCH_DATA_ROOT: Final = "/data/fast/opensearch"
DATA_PATHS: Final = (
    "/data/fast/postgres", "/data/bulk/openwebui", BACKUP_STAGING, DRILL_ROOT,
    "/etc/gideon/backup_age_identity",
    OPENSEARCH_DATA_ROOT, "/data/fast/opensearch-snapshots",
    "/data/fast/qdrant", "/data/fast/qdrant-snapshots",
    "/data/bulk/cas", "/data/import", "/data/spool", "/data/observability/loki",
)
# Backup staging and derivedstores' reseed siblings share their root's prefix.
FAMILY_ROOTS: Final = (BACKUP_STAGING, OPENSEARCH_DATA_ROOT)
RENDERED_ROOT: Final = "/etc/gideon/rendered"
POSTGRES_SERVICE: Final = "postgres"
FRONTEND_SERVICE: Final = "open-webui"
DATA_SERVICES: Final = frozenset({POSTGRES_SERVICE, FRONTEND_SERVICE})
PARSE_SERVICES: Final = frozenset({"gideon-parse-1", "gideon-parse-2"})
# The stores and services that read a matter's content; the drill runs
# OpenSearch, Qdrant, and the API of them.
STORE_SERVICES: Final = frozenset({"opensearch", "qdrant", "gideon-worker", "gideon-api", "loki"})
# The secret artifacts and their owners in render.owui, render.pgbackrest, render.searxng,
# and render.egress.
RENDERED_SECRETS: Final = {
    f"{RENDERED_ROOT}/{FRONTEND_SERVICE}/env": (FRONTEND_SERVICE,),
    f"{RENDERED_ROOT}/{POSTGRES_SERVICE}/env": (POSTGRES_SERVICE,),
    f"{RENDERED_ROOT}/searxng/env": ("searxng",),
    f"{RENDERED_ROOT}/gideon-egress/env": ("gideon-egress",),
}
SECRET_ENV_SERVICES: Final = frozenset(
    owner for owners in RENDERED_SECRETS.values() for owner in owners
)

# The names classified here come from secrets.SECRET_REGISTRY and SUPPLIED_REGISTRY.
SECRETS_DIR: Final = "/etc/gideon/secrets"
_MODEL_SECRETS = frozenset({"engine_api_key", "embed_api_key", "rerank_2_api_key"})
OPEN_SECRETS: Final = frozenset({
    *_MODEL_SECRETS, "gideon_api_key", "gideon_eval_password", "gideon_eval_api_key",
})
# render.ci maps the mount name to the production source basename.
CI_SECRET_MOUNTS: Final = {
    **{name: name for name in _MODEL_SECRETS},
    "postgres_corpus_password": "postgres_gideon_ro_sibling_password",
}
# A sibling converged by an older tree may still mount production's turn
# reader password under its retired name, so that name stays fenced.
_RETIRED_CI_SECRET_MOUNTS: Final = {"postgres_turn_corpus_password": "postgres_gideon_ro_turn_password"}
_CI_MOUNT_SOURCES: Final = {**_RETIRED_CI_SECRET_MOUNTS, **CI_SECRET_MOUNTS}
_CI_PRODUCTION_SECRETS = frozenset(_CI_MOUNT_SOURCES.values()) - OPEN_SECRETS
FENCED_SECRETS: Final = frozenset({
    "postgres_superuser_password", "postgres_openwebui_password", "postgres_gideon_password",
    "postgres_gideon_audit_password", "postgres_gideon_eval_password",
    "postgres_gideon_worker_password", "postgres_gideon_keeper_password",
    "postgres_gideon_ro_metrics_password", "postgres_gideon_ro_turn_password",
    "postgres_gideon_ro_grafana_password",
    *_CI_PRODUCTION_SECRETS, "webui_secret_key",
    "gideon_admin_password", "gideon_admin_api_key", "grafana_admin_password",
    "searxng_secret_key", "qdrant_api_key", "qdrant_read_only_api_key", "opensearch_password",
    "opensearch_transport_key", "opensearch_transport_cert", "opensearch_metrics_password",
    "opensearch_turn_password", "tls_key", "ldap_bind_password", "smtp_password", "proxy_auth",
    "backup_ssh_key", "backup_ssh_key.pub", "gh_runner_token", "pgbackrest_repository_passphrase",
    "owui_extraction_key", "postgres_gideon_upload_password", "postgres_gideon_ro_owui_password",
})
CONTAINER_SECRETS_DIR: Final = "/run/secrets"

# gideon/improvement/review.py owns the review command's path.
REVIEW_COMMAND: Final = ("feedback", "review")
KEPT_TURNS_TABLE: Final = "kept_turns"
TABLES_READ_WRAPPER: Final = "gideon-dev-tables-read"
_KEPT_TURNS_WORD = re.compile(rf"\b{re.escape(KEPT_TURNS_TABLE)}\b", re.IGNORECASE)

# Compose identities and document locations follow render.compose, render.drill, and render.ci.
PRODUCTION_PROJECT: Final = "gideon"
DRILL_PROJECT: Final = "gideon-drill"
CI_PROJECT: Final = "gideon-ci"
CI_ROOT: Final = "/data/ci"
COMPOSE_FILENAME: Final = "compose.yaml"
COMPOSE_FILES: Final = {
    PRODUCTION_PROJECT: f"{RENDERED_ROOT}/{COMPOSE_FILENAME}",
    DRILL_PROJECT: f"{DRILL_ROOT}/{COMPOSE_FILENAME}",
    CI_PROJECT: f"{CI_ROOT}/{COMPOSE_FILENAME}",
}
_PROTECTED_PROJECTS = frozenset({PRODUCTION_PROJECT, DRILL_PROJECT})
RECORD_RELAY: Final = "record-relay"
_CI_SERVICES = ("qdrant", "opensearch", "gideon-api", "gideon-worker", *sorted(PARSE_SERVICES))
_PROJECT_SERVICES = {
    PRODUCTION_PROJECT: DATA_SERVICES | SECRET_ENV_SERVICES | frozenset({
        *_CI_SERVICES, "caddy", "gideon-generator", "gideon-embed", "gideon-rerank-2",
        "prometheus", "grafana", "cadvisor", "postgres-exporter", "dcgm-exporter",
        "node-exporter", "blackbox-exporter", "loki",
    }),
    DRILL_PROJECT: DATA_SERVICES | frozenset({
        "qdrant", "opensearch", "gideon-api",
        "drill-engine-relay", "drill-embed-relay", "drill-rerank-relay",
    }),
    CI_PROJECT: DATA_SERVICES | frozenset({
        *_CI_SERVICES, RECORD_RELAY, "engine-relay", "embed-relay", "rerank-relay",
    }),
}
CONTAINER_NAMES: Final = {
    f"{project}-{service}-1": (project, service)
    for project, services in _PROJECT_SERVICES.items()
    for service in services
}
# The sibling also joins production's internal and integration networks as external networks.
NETWORK_NAMES: Final = {
    f"{PRODUCTION_PROJECT}_gideon": PRODUCTION_PROJECT,
    f"{PRODUCTION_PROJECT}_internal": PRODUCTION_PROJECT,
    f"{PRODUCTION_PROJECT}_integration": PRODUCTION_PROJECT,
    f"{DRILL_PROJECT}_gideon": DRILL_PROJECT,
    f"{CI_PROJECT}_gideon": CI_PROJECT,
}
DATABASE_CLIENTS: Final = frozenset({
    "psql", "pg_dump", "pg_dumpall", "pg_restore", "pg_basebackup", "pgbackrest",
})
FRONTEND_DATABASE: Final = "openwebui"
_DATABASE_HOSTS = frozenset({
    RECORD_RELAY, f"{CI_PROJECT}-{RECORD_RELAY}", f"{CI_PROJECT}-{RECORD_RELAY}-1",
    *(name for name, project in NETWORK_NAMES.items() if project in _PROTECTED_PROJECTS),
    *(f"{project}-{POSTGRES_SERVICE}" for project in _PROTECTED_PROJECTS),
})

MANAGED_SETTINGS_DIR: Final = "/etc/claude-code"
HOOK_IDENTIFIER: Final = "gideon-session-hook"
HOOK_PROGRAM: Final = f"/usr/local/sbin/{HOOK_IDENTIFIER}"
HOOK_SETTINGS: Final = f"{MANAGED_SETTINGS_DIR}/managed-settings.d/50-{HOOK_IDENTIFIER}.json"
ADAPTER_PROGRAM: Final = "/usr/local/sbin/gideon-session-adapter"
CODEX_MANAGED_DIR: Final = "/etc/codex"
CODEX_REQUIREMENTS: Final = f"{CODEX_MANAGED_DIR}/requirements.toml"
OPENCODE_MANAGED_DIR: Final = "/etc/opencode"
OPENCODE_CONFIG: Final = f"{OPENCODE_MANAGED_DIR}/opencode.jsonc"
PLUGIN_DIR: Final = "/usr/local/lib/gideon-session-plugin"
PLUGIN_FILE: Final = f"{PLUGIN_DIR}/index.js"
_OWN_FILES_ROOTS: Final = (
    MANAGED_SETTINGS_DIR, HOOK_PROGRAM, ADAPTER_PROGRAM, CODEX_MANAGED_DIR,
    OPENCODE_MANAGED_DIR, PLUGIN_DIR,
)
SYSLOG_SOCKET: Final = "/dev/log"
# Root, the install home's owner, and the sessions' account are fenced.
# Other callers pass only if both group sources clear them.
INSTALL_HOME: Final = "/opt/gideon"
SESSIONS_ACCOUNT: Final = "gideon-dev"
# The MCP servers a fenced caller may reach, each listed by the developer's ruling on where
# its calls go and on who its name can point to. A name is what a tool name reads between
# `mcp__` and the next `__`, so a server whose own name holds `__` is listed by its first
# segment. The harness takes the name from the account's own configuration, which only the
# account and root write, and the hook reads no file's contents to check it.
MCP_SERVERS: Final[frozenset[str]] = frozenset({"claude-artifacts", "context7", "exa"})
# Each group grants a way to root. These names identify groups only.
FENCED_GROUPS: Final = frozenset({"sudo", "docker", "lxd", "libvirt"})

_SEARCH_TOOLS = frozenset({"Grep", "Glob"})
_READ_TOOLS = _SEARCH_TOOLS | {"Read"}
_PATH_FIELDS = frozenset({"file_path", "notebook_path", "path"})
_PATH_SUFFIXES = ("_path", "_paths", "_dir", "_file")
_PROSE_FIELDS = frozenset({
    "prompt", "content", "new_string", "old_string", "new_str", "old_str", "new_source",
    "description",
})
_ABSOLUTE_PATH = re.compile(r"(?<![\w./~+-])/[^\s'\"`;&|<>()=:,]*")
_ATTACHED_ABSOLUTE_PATH = re.compile(
    r"(?<![\w./~+-])-[^/\s'\"`;&|<>()=-][^/\s'\"`;&|<>()=]*(/[^\s'\"`;&|<>()=:,]*)"
)
_WORD_ABSOLUTE_PATH = re.compile(r"(?<![\w./~+*?\]-])/[^\s'\"`;&|<>()=:,]*")
_PATH_WORD = re.compile(r"[^\s'\"`;&|<>()=:,]+")
_HOME_PATH = re.compile(r"(?<![\w./~+-])~(?:root)?(/[^\s'\"`;&|<>()=:,]*)")
_GLOB = re.compile(r"[*?\[]")
_SHELL_PUNCTUATION = "();|&<>`\n"
_PUNCTUATION_WORD = re.compile(rf"[{re.escape(_SHELL_PUNCTUATION)}]+\Z")
_SHELL_SEPARATOR = re.compile(r"[;|&()`\n]+\Z")
# Match compound operators before their single-character parts, including redirections.
_SHELL_OPERATOR = re.compile(r"\|&|\|\||&&|[<>]\(|&>>|&>|[<>][&|]|<<<|<<|>>|<>|[();|&<>`\n]")
# A word holding a blank or a shell separator may be an inner command, as sh -c's operand is.
_INNER_COMMAND = re.compile(r"[\s;|&()`]")
_INNER_DEPTH: Final = 4
# An interpreter's attached module option, as in -mgideon or -Imgideon, names the program.
_MODULE_PROGRAM = re.compile(r"-[A-Za-z]*mgideon")
# Marks a substitution inside a word; a command holding this character is refused before it is read.
_EXPANSION: Final = "\0"
_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*=")
# A name opening a word, which a [ straight after makes an array subscript.
_SHELL_NAME = re.compile(r"[A-Za-z_][A-Za-z_0-9]*")
# Readers that descend below a directory operand, or below the working directory given none.
_RECURSIVE_TOOLS = frozenset({
    "grep", "egrep", "fgrep", "zgrep", "rg", "ag", "ack", "find", "tar", "cp", "rsync", "scp",
    "zip", "7z", "cpio", "diff",
})
_GREP_TOOLS = frozenset({"grep", "egrep", "fgrep", "zgrep"})
_IMPLICIT_SEARCHERS = frozenset({"rg", "ag", "ack"})
# A search's path operands are read only past options known here; any other option, or a
# redirection, leaves them unestablished and the working directory is judged as a search root.
_PATTERN_OPTIONS = frozenset({"-e", "--regexp", "-f", "--file"})
_SEARCH_VALUE_OPTIONS = _PATTERN_OPTIONS | {
    "-g", "--glob", "--iglob", "-t", "--type", "-T", "--type-not", "-A", "--after-context",
    "-B", "--before-context", "-C", "--context", "-m", "--max-count", "-j", "--threads",
    "-M", "--max-columns", "-d", "--max-depth", "--maxdepth", "--directories", "-D", "--devices",
    "--include", "--exclude", "--exclude-dir", "--exclude-from", "--label",
    "--ignore-file", "--pre", "--sort", "--sortr", "--encoding", "--type-add",
}
_SEARCH_FLAGS = frozenset({
    "-r", "-R", "-n", "-i", "-l", "-L", "-c", "-v", "-w", "-x", "-s", "-h", "-H", "-o", "-q",
    "-F", "-P", "-z", "-Z", "-U", "-a", "-I", "-S", "-u", "-b", "-N", "-0", "-p", "-.",
    "--recursive", "--dereference-recursive", "--line-number", "--no-line-number",
    "--ignore-case", "--case-sensitive", "--smart-case", "--count", "--count-matches",
    "--files-with-matches", "--files-without-match", "--invert-match", "--word-regexp",
    "--line-regexp", "--no-messages", "--no-filename", "--with-filename", "--only-matching",
    "--quiet", "--silent", "--fixed-strings", "--perl-regexp", "--extended-regexp",
    "--basic-regexp", "--null", "--null-data", "--text", "--hidden", "--no-ignore", "--heading",
    "--no-heading", "--json", "--vimgrep", "--multiline", "--files", "--follow", "--pretty",
    "--column", "--search-zip", "--unrestricted", "--byte-offset", "--line-buffered", "--trim",
    "--stats", "--no-config", "--color", "--colour",
})
# grep, ag, and ack take a colour choice only after an equals sign; ripgrep takes it as a value.
_OPTIONAL_VALUES = frozenset({"--color", "--colour"})
# Short letters differ by tool: grep's -r, -R, -E, and -G are flags, while ripgrep's -r and -E
# take a value and ag's -G does; the other searchers know only the letters they share.
_GREP_FLAGS = _SEARCH_FLAGS | {"-E", "-G"}
_OTHER_FLAGS = _SEARCH_FLAGS - {"-r", "-R", "-h", "-Z"}
_RG_VALUE_OPTIONS = _SEARCH_VALUE_OPTIONS | {"-E", "-r", "--replace", *_OPTIONAL_VALUES}
# Pattern positions require option arities shared by every program answering to the tool name.
_PATTERN_FLAGS = {
    "grep": frozenset({
        "-E", "-F", "-G", "-P", "-i", "-w", "-x", "-s", "-v", "-b", "-n", "-H", "-h", "-o",
        "-q", "-a", "-I", "-r", "-R", "-L", "-l", "-c", "-T", "-U", "-z",
        "--extended-regexp", "--fixed-strings", "--basic-regexp", "--perl-regexp",
        "--ignore-case", "--word-regexp", "--line-regexp", "--no-messages", "--invert-match",
        "--byte-offset", "--line-number", "--line-buffered", "--with-filename", "--no-filename",
        "--only-matching", "--quiet", "--silent", "--text", "--recursive", "--dereference-recursive",
        "--files-without-match", "--files-with-matches", "--count", "--initial-tab", "--null",
        "--null-data", "--binary", "--no-group-separator",
    }),
    "rg": frozenset({
        "-z", "-s", "-F", "-i", "-v", "-x", "-U", "-P", "-S", "-a", "-w", "-L", "-.", "-u",
        "-b", "-n", "-N", "-0", "-o", "-p", "-q", "-H", "-I", "-c", "-l",
        "--search-zip", "--case-sensitive", "--crlf", "--fixed-strings", "--ignore-case",
        "--invert-match", "--line-regexp", "--mmap", "--multiline", "--multiline-dotall",
        "--no-unicode", "--null-data", "--pcre2", "--smart-case", "--text", "--word-regexp",
        "--binary", "--follow", "--glob-case-insensitive", "--hidden", "--no-ignore",
        "--no-ignore-dot", "--no-ignore-vcs", "--no-ignore-parent", "--no-ignore-global",
        "--no-ignore-files", "--no-ignore-exclude", "--no-require-git", "--one-file-system",
        "--unrestricted", "--byte-offset", "--column", "--heading", "--no-heading",
        "--line-buffered", "--line-number", "--no-line-number", "--null", "--only-matching",
        "--passthru", "--pretty", "--quiet", "--trim", "--vimgrep", "--with-filename",
        "--no-filename", "--count", "--count-matches", "--files-with-matches", "--files-without-match",
        "--json", "--no-messages", "--stats", "--files", "--no-config", "--sort-files", "--include-zero",
        "--max-columns-preview",
    }),
    "ag": frozenset({
        "-a", "-c", "-F", "-i", "-l", "-L", "-n", "-o", "-Q", "-r", "-s", "-S", "-u", "-U",
        "-v", "-w", "-z", "--literal", "--fixed-strings", "--ignore-case", "--case-sensitive",
        "--smart-case", "--word-regexp", "--invert-match", "--count", "--files-with-matches",
        "--files-without-matches", "--hidden", "--unrestricted", "--only-matching",
    }),
    "ack": frozenset({
        "-i", "-I", "-S", "-w", "-v", "-c", "-l", "-L", "-h", "-H", "-Q", "-s", "-n", "-r", "-R",
        "-o", "--ignore-case", "--no-ignore-case", "--smart-case", "--word-regexp", "--invert-match",
        "--count", "--files-with-matches", "--files-without-matches", "--no-filename", "--with-filename",
        "--literal", "--recurse", "--no-recurse",
    }),
}
_PATTERN_VALUE_OPTIONS = {
    "grep": frozenset({
        "-e", "-f", "-m", "-A", "-B", "-C", "-d", "-D", "--regexp", "--file", "--max-count",
        "--label", "--binary-files", "--directories", "--devices", "--include", "--exclude",
        "--exclude-from", "--exclude-dir", "--after-context", "--before-context", "--context",
    }),
    "rg": frozenset({
        "-e", "-f", "-E", "-m", "-j", "-g", "-d", "-t", "-T", "-A", "-B", "-C", "-M", "-r",
        "--regexp", "--file", "--pre", "--pre-glob", "--dfa-size-limit", "--encoding", "--engine",
        "--max-count", "--regex-size-limit", "--threads", "--glob", "--iglob", "--ignore-file",
        "--max-depth", "--max-filesize", "--type", "--type-not", "--type-add", "--type-clear",
        "--after-context", "--before-context", "--color", "--colors", "--context", "--context-separator",
        "--max-columns", "--path-separator", "--replace", "--sort", "--sortr",
    }),
}
_REDIRECTION = re.compile(r"[0-9&]*[<>][<>&0-9-]*")
_WORD = re.compile(r"[\w.-]+")
_SAFE_ID = re.compile(r"[^a-zA-Z0-9-]")

_COMPOSE_OPTIONS = frozenset({
    "-f", "--file", "-p", "--project-name", "--project-directory", "--env-file",
    "--profile", "--parallel", "--progress", "--ansi",
})
_DOCKER_OPTIONS = frozenset({
    "-c", "--context", "-H", "--host", "-l", "--log-level", "--config", "--tlscacert",
    "--tlscert", "--tlskey",
})
_TARGET_OPTIONS = frozenset({
    "-e", "--env", "--env-from-file", "--env-file", "-u", "--user", "-w", "--workdir",
    "--index", "--detach-keys", "-f", "--format", "--type", "-m", "--message", "-a", "--author",
    "-c", "--change", "--entrypoint", "--name", "--label", "-l", "-v", "--volume", "-p",
    "--publish", "--pull", "--cap-add", "--cap-drop", "--security-opt",
})
_SHARING_OPTIONS = frozenset({
    "--volumes-from", "--network", "--net", "--pid", "--ipc", "--uts", "--userns", "--cgroupns",
})
_EXPORT_OUTPUT_OPTIONS = frozenset({"-o", "--output"})
# Added and removed value options from the installed CLI's help, shared by Docker and Compose.
_VERB_OPTION_ARITY: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "export": (_EXPORT_OUTPUT_OPTIONS, frozenset()),
    "commit": (frozenset(), frozenset({"-p"})),
    "cp": (frozenset(), frozenset({"-a"})),
}
_CONTAINER_ACCESS = frozenset({"exec", "cp", "attach", "export", "commit"})
_COMPOSE_ACCESS = _CONTAINER_ACCESS | {"run"}
_CONFIG_METADATA = frozenset({
    "--hash", "--services", "--images", "--volumes", "--profiles", "--quiet",
})
_OPEN_SECRET_PATHS = frozenset(f"{SECRETS_DIR}/{name}" for name in OPEN_SECRETS)
CLAUDE_HARNESS: Final = "claude"

_REFUSALS = {
    "data-path": "This call touches a path used to store or recover users' data.",
    "rendered-secret": "This call touches a rendered environment file carrying secrets.",
    "secret": "This call touches a fenced secret or secret mount.",
    "review": "This call runs the feedback review command, which shows users' text.",
    "kept-turns": "The kept-turns table carries users' text.",
    "container": "This call accesses a protected container or its secret environment.",
    "database-client": "This call directs a database client to protected Postgres.",
    "own-files": "This call touches the files that enforce the session fence.",
    "harness": "This call starts a nested Claude session in minimal mode.",
    "mcp-server": "This call reaches an MCP server the release's list does not name.",
    "unreadable": "The session hook could not read or judge this call.",
}
_MCP_FIX = (
    "Answer it as it stands, never re-spelled: a server joins the release's list only by "
    "the developer's ruling on where its calls go."
)
_SKILL_ADDRESS = "This call names a skill by address, which asks an MCP server for an entry it has not listed."
_SKILL_ADDRESS_FIX = "Answer it as it stands, never re-spelled: a skill is loaded by a name the session's own list gives."
_SKILL_ADDRESS_MARK: Final = "skill-address"
_FIX = (
    "Answer it as it stands, never re-spelled: this is a person's read, made by a CSA outside "
    "the session, who gives the session ids and counts. For GIDEON's own tables, use "
    f"sudo /usr/local/sbin/{TABLES_READ_WRAPPER}."
)
# exempt: a display bound on a diagnostic line, deciding no behaviour
_DISPLAY_LIMIT: Final = 200
# exempt: a bound on the hook's directory expansion that fails closed, deciding no behaviour
_CONTAINER_DIRECTORY_LIMIT: Final = 256


@dataclass(frozen=True)
class Refusal:
    """A refusal rule, the matching word, and its directory when applicable."""

    rule: str
    word: str | None = None
    directory: str | None = None
    mark: str | None = None


def _resolve(path: str) -> str:
    """Resolve the links the session user can follow; an unreadable component stays as spelled."""

    return os.path.realpath(path)


def _normal(path: str) -> str:
    return posixpath.normpath("/" + path.lstrip("/"))


def _under(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def _braces(word: str, limit: int = 256) -> list[str]:
    """Expand the shell's comma brace lists, so a fenced name cannot hide in one."""

    match = re.search(r"\{([^{}]*,[^{}]*)\}", word)
    if not match:
        return [word]
    expanded: list[str] = []
    for choice in match.group(1).split(","):
        expanded.extend(_braces(word[:match.start()] + choice + word[match.end():], limit))
        if len(expanded) > limit:
            raise ValueError("brace expansion too wide")
    return expanded


def _glob_under(
    pattern: str, root: str, *, family: bool = False, ancestor: bool = False,
) -> bool:
    """Whether a shell pattern can expand to the root, a path beneath it, or with ancestor one above it."""

    parts = pattern.strip("/").split("/")
    roots = root.strip("/").split("/")
    depth = len(roots)
    if "**" in parts:
        parts = parts[:parts.index("**")] + ["*"] * len(roots)
    if len(parts) < len(roots):
        if not ancestor:
            return False
        roots = roots[:len(parts)]
    for index, (part, name) in enumerate(zip(parts, roots, strict=False)):
        last = family and index == depth - 1
        static = _GLOB.split(part, maxsplit=1)[0]
        if last and (name.startswith(static) or static.startswith(name)):
            continue
        if not fnmatchcase(name, part):
            return False
    return True


def _open_secret_file(path: str) -> bool:
    if path in _OPEN_SECRET_PATHS:
        return True
    # A wildcard in a parent component can still name exactly one open key.
    directory, _, name = path.rpartition("/")
    return (
        name in OPEN_SECRETS and "**" not in directory.split("/")
        and directory.count("/") == SECRETS_DIR.count("/")
        and _glob_under(directory, SECRETS_DIR)
    )


def _glob_rule(path: str, *, search: bool = False) -> str | None:
    if any(_glob_under(path, root, ancestor=search) for root in DATA_PATHS) or any(
        _glob_under(path, root, family=True) for root in FAMILY_ROOTS
    ):
        return "data-path"
    if any(_glob_under(path, root, ancestor=search) for root in RENDERED_SECRETS):
        return "rendered-secret"
    if _glob_under(path, SECRETS_DIR, ancestor=search) and not _open_secret_file(path):
        return "secret"
    if any(_glob_under(path, root) for root in _OWN_FILES_ROOTS):
        return "own-files"
    return None


def _path_forms(path: str, cwd: str, resolve: Callable[[str], str]) -> Iterator[str]:
    if "\0" in path:
        raise ValueError("invalid path")
    spellings = [path]
    # Under sudo a shell's own tilde can be root's, so both homes are judged.
    for home in ("~root", "~"):
        if path == home or path.startswith(home + "/"):
            spellings.append("/root" + path.removeprefix(home))
            break
    for spelling in spellings:
        for word in _braces(spelling):
            joined = posixpath.join(cwd, word)
            yield _normal(joined)
            yield _normal(resolve(joined))


def _path_rule(path: str, *, search: bool = False, protect_hook: bool = True) -> str | None:
    if _GLOB.search(path):
        rule = _glob_rule(path, search=search)
        if rule and (protect_hook or rule != "own-files"):
            return rule
    if path.startswith(FAMILY_ROOTS) or any(
        _under(path, root) or (search and _under(root, path)) for root in DATA_PATHS
    ):
        return "data-path"
    if any(_under(path, root) or (search and _under(root, path)) for root in RENDERED_SECRETS):
        return "rendered-secret"
    if _under(path, SECRETS_DIR):
        name = "/".join(
            part for part in path.removeprefix(SECRETS_DIR + "/").split("/") if part not in {"", "."}
        )
        if name not in OPEN_SECRETS:
            return "secret"
    elif search and _under(SECRETS_DIR, path):
        return "secret"
    if protect_hook and any(_under(path, root) for root in _OWN_FILES_ROOTS):
        return "own-files"
    return None


def _field_paths(value: object, *, path_field: bool = False) -> Iterator[str]:
    """Path fields by name, and any other absolute string outside the prose fields."""

    if isinstance(value, dict):
        for key, child in value.items():
            if key not in _PROSE_FIELDS and key != "pattern":
                yield from _field_paths(
                    child, path_field=key in _PATH_FIELDS or key.endswith(_PATH_SUFFIXES),
                )
    elif isinstance(value, list):
        for child in value:
            yield from _field_paths(child, path_field=path_field)
    elif isinstance(value, str):
        if path_field or value.startswith(("/", "~")):
            yield value
    elif path_field and not (value is None or isinstance(value, (bool, int, float))):
        raise ValueError("invalid path field")


def _file_rule(
    tool: str, inputs: dict[str, object], cwd: str, resolve: Callable[[str], str],
) -> Refusal | None:
    search = tool in _SEARCH_TOOLS
    paths = _field_paths(inputs)
    if search:
        root = inputs.get("path") or cwd
        pattern = inputs.get("pattern" if tool == "Glob" else "glob", "")
        if not isinstance(root, str) or not isinstance(pattern, str):
            raise ValueError("invalid search input")
        if "/" in pattern:
            # Resolve the static directory before the first wildcard as a search root.
            prefix = _GLOB.split(pattern, maxsplit=1)[0]
            if prefix != pattern:
                prefix = posixpath.dirname(prefix)
            base = posixpath.join(cwd, root)
            for path in _path_forms(prefix, base, resolve):
                rule = _path_rule(path, search=True, protect_hook=False)
                if rule:
                    if prefix:
                        return Refusal(rule, prefix, None if posixpath.isabs(prefix) else base)
                    # A pattern opening with a wildcard has no prefix, so its search root is named.
                    if inputs.get("path"):
                        return Refusal(rule, root, None if posixpath.isabs(root) else cwd)
                    return Refusal(rule, None, cwd)
        if not inputs.get("path"):
            paths = chain((root,), paths)

    for value in paths:
        for path in _path_forms(value, cwd, resolve):
            rule = _path_rule(path, search=search, protect_hook=tool not in _READ_TOOLS)
            if rule:
                return Refusal(rule, value, None if posixpath.isabs(value) else cwd)
    return None


_Place = tuple[tuple[int, int, int], ...]


def _punctuation_runs(command: str) -> list[str] | None:
    """Read the shell's punctuation outside quotes, escapes, comments and parameter expansions."""

    spans: list[tuple[int, int]] = []
    # Each context carries whether punctuation is visible through all its enclosing contexts.
    contexts = [("", True)]
    previous = " "
    index = 0
    while index < len(command):
        char = command[index]
        context, visible = contexts[-1]
        if context in {"'", "$'"}:
            if char == "\\" and context == "$'":
                index += 2
                continue
            if char == "'":
                contexts.pop()
        elif char == "\\":
            previous = "\\"
            index += 2
            continue
        elif context == '"' and char == '"':
            contexts.pop()
        elif char == "$" and command[index + 1:index + 2] == "{":
            contexts.append(("${", False))
            index += 2
            previous = "{"
            continue
        elif context == "${" and char == "}":
            contexts.pop()
        elif context != '"' and char in "'\"":
            contexts.append(("$'" if char == "'" and previous == "$" else char, False))
        elif char == "(" and (context != '"' or previous == "$"):
            contexts.append(("(", visible))
        elif context == "(" and char == ")":
            contexts.pop()
        elif char == "`":
            if context == "`":
                contexts.pop()
            else:
                contexts.append(("`", visible))
        elif context in {"", "(", "`"} and char == "#" and (
            previous.isspace() or previous in ";|&()`"
        ):
            terminators = "\n`" if context == "`" else "\n"
            while index < len(command) and command[index] not in terminators:
                index += 1
            previous = "#"
            continue
        if visible and char in _SHELL_PUNCTUATION:
            if spans and spans[-1][1] == index:
                spans[-1] = (spans[-1][0], index + 1)
            else:
                spans.append((index, index + 1))
        previous = char
        index += 1
    if len(contexts) != 1:
        return None
    return [command[start:end] for start, end in spans]


def _segments(command: str) -> Iterator[list[str]]:
    for words, _ in _placed_segments(command, distinguish=False):
        yield words


def _placed_segments(
    command: str, *, distinguish: bool = True, strict: bool = False,
) -> Iterator[tuple[list[str], _Place]]:
    """Keep the lexer segments, giving them distinct places only when both readings agree."""

    lexer = shlex.shlex(command, posix=True, punctuation_chars=_SHELL_PUNCTUATION)
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        words = list(lexer)
    except ValueError:
        if strict:
            raise
        # Keep the visible words when the command has an incomplete quote or escape.
        words = re.findall(r"[^\s'\"`;|&()<>]+|[;|&()`\n]+", command)
        distinguish = False
    if distinguish:
        distinguish = _punctuation_runs(command) == [word for word in words if _PUNCTUATION_WORD.fullmatch(word)]

    groups = [(0, 0, 0)]
    openers = [""]
    next_group = 1
    place: _Place = ()
    segment: list[str] = []
    for word in words:
        if _SHELL_SEPARATOR.fullmatch(word):
            if segment:
                yield segment, place
                segment = []
        else:
            if not segment and distinguish:
                place = tuple(groups)
            segment.append(word)
        if not distinguish or not _PUNCTUATION_WORD.fullmatch(word):
            continue
        for operator in _SHELL_OPERATOR.findall(word):
            group, pipeline, stage = groups[-1]
            if operator in {"|", "|&"}:
                groups[-1] = (group, pipeline, stage + 1)
            elif operator in {";", "&", "&&", "||", "\n"}:
                groups[-1] = (group, pipeline + 1, 0)
            elif operator in {"(", "<(", ">("} or (operator == "`" and openers[-1] != "`"):
                groups.append((next_group, 0, 0))
                openers.append(operator)
                next_group += 1
            elif operator in {")", "`"} and len(groups) > 1:
                groups.pop()
                openers.pop()
            # A punctuation word containing a redirection stays in its original segment.
            # Its place must reach all of that segment's words, including across group boundaries.
            while segment and place != tuple(groups[:len(place)]):
                place = place[:-1]
    if segment:
        yield segment, place


def _apart(left: _Place, right: _Place) -> bool:
    """Whether two places first differ at stages of the same group's pipeline."""

    for first, second in zip(left, right, strict=False):
        if first != second:
            return first[:2] == second[:2]
    return False


def _feeds(earlier: _Place, later: _Place, last_stage: dict[tuple[int, int], int]) -> bool:
    """Whether an earlier segment's output can reach a later one's standard input.

    It does as an earlier stage of the same pipeline, and, since the lexer cannot see a brace
    group or a loop body, as an earlier pipeline of the same group that piped onward. A segment
    holding the other, as a command holds its substitution, feeds nothing. With no places, every
    earlier segment feeds.
    """

    if not earlier or not later:
        return True
    for first, second in zip(earlier, later, strict=False):
        if first == second:
            continue
        group, pipeline, stage = first
        if group != second[0]:
            return False
        if pipeline == second[1]:
            return stage < second[2]
        return pipeline < second[1] and stage < last_stage[group, pipeline]
    return False


def _option(word: str, value_options: frozenset[str]) -> tuple[str, str | None]:
    key, equals, value = word.partition("=")
    if equals:
        return key, value
    if len(word) > 2 and not word.startswith("--") and word[:2] in value_options:
        return word[:2], word[2:]
    return word, None


def _attached_texts(word: str) -> Iterator[str]:
    """Every non-empty text after a letter of a single-dash option group."""

    if not word.startswith("-") or word.startswith("--"):
        return
    for index, letter in enumerate(word[1:-1], start=1):
        if letter in "/=":
            break
        yield word[index + 1:]


def _leading_options(
    words: Sequence[str], value_options: frozenset[str], *, interspersed: bool = False,
) -> tuple[list[tuple[str, str]], Sequence[str]]:
    options: list[tuple[str, str]] = []
    operands: list[str] = []
    value: str | None
    index = 0
    while index < len(words):
        word = words[index]
        if not word.startswith("-") or word == "-":
            if not interspersed:
                break
            operands.append(word)
            index += 1
            continue
        index += 1
        if word == "--":
            break
        if len(word) > 2 and not word.startswith("--"):
            # A short group is flags up to its first value letter, which takes the rest or the next
            # word; an = straight after a letter gives it the rest, so a later = is the value's own.
            for offset, letter in enumerate(word[1:], start=1):
                key, rest = "-" + letter, word[offset + 1:]
                if rest.startswith("="):
                    value = rest[1:]
                    break
                if key in value_options:
                    value = rest or None
                    break
                options.append((key, ""))
            else:
                continue
        else:
            key, value = _option(word, value_options)
        if value is None and key in value_options and index < len(words):
            value = words[index]
            index += 1
        options.append((key, value or ""))
    return options, [*operands, *words[index:]]


def _sharing_options(words: Sequence[str]) -> list[tuple[str, str]]:
    """Read every sharing option, even after an operand or another option's value."""

    options: list[tuple[str, str]] = []
    for index, word in enumerate(words):
        key, equals, value = word.partition("=")
        if key in _SHARING_OPTIONS:
            if not equals and index + 1 < len(words):
                value = words[index + 1]
            options.append((key, value))
    return options


def _option_values(
    words: Sequence[str], long_options: frozenset[str], letter: str,
) -> Iterator[tuple[str, str]]:
    """Every value of the long options or a short letter, in any word, as the sharing read does."""

    for index, word in enumerate(words):
        key, equals, value = word.partition("=")
        if key in long_options:
            if not equals and index + 1 < len(words):
                value = words[index + 1]
        elif match := re.match(rf"-(?!-)[^/=]*?{letter}", word):
            # As in _attached_texts, only the letters before a slash or equals can name an option.
            key = "-" + letter
            value = word[match.end():]
            if not value and index + 1 < len(words):
                value = words[index + 1]
            else:
                value = value.removeprefix("=")
        else:
            continue
        yield key, value


def _bind_sources(words: Sequence[str]) -> list[str]:
    """Read every volume and mount source, including after the image or another option's value."""

    sources: list[str] = []
    for key, value in _option_values(words, frozenset({"--volume", "--mount"}), "v"):
        if key == "--mount":
            # Docker reads a mount as one CSV record and matches its field names in any case.
            try:
                fields = next(csv.reader([value], strict=True), [])
            except csv.Error as error:
                raise ValueError("unreadable mount value") from error
            for field in fields:
                name, equals, source = field.partition("=")
                if equals and name.lower() in {"source", "src"}:
                    sources.append(source)
        else:
            source, colon, _ = value.partition(":")
            if colon and source:
                sources.append(source)
    return sources


def _build_sources(words: Sequence[str]) -> list[str]:
    """Read every word a build may send as a context, an option's separated value among them.

    No table of build's options is kept, so none can go stale and hide a context; a lone dash,
    the context on standard input, opens with a dash and is no source.
    """

    sources: list[str] = []
    separated = False
    for index, word in enumerate(words):
        if separated or not word.startswith("-"):
            sources.append(word)
        elif word == "--":
            separated = True
        if word == "--build-context" and index + 1 < len(words):
            context = words[index + 1]
        elif word.startswith("--build-context="):
            context = word.removeprefix("--build-context=")
        else:
            continue
        _, equals, source = context.partition("=")
        if equals and source:
            sources.append(source.removeprefix("oci-layout://"))
    return sources


def _workdirs(words: Sequence[str]) -> list[str]:
    """Read every working-directory option after the Docker verb."""

    return [value for _, value in _option_values(words, frozenset({"--workdir"}), "w") if value]


def _assigned(words: Sequence[str]) -> dict[str, str]:
    return dict(word.split("=", 1) for word in words if _ASSIGNMENT.match(word))


def _assigned_values(words: Sequence[str], name: str) -> list[str]:
    """Every non-empty value the words assign to a name, in order."""

    prefix = name + "="
    return [word.removeprefix(prefix) for word in words if word.startswith(prefix) and word != prefix]


def _compose_documents(
    files: Sequence[str], directory: str | None, cwd: str, resolve: Callable[[str], str],
) -> tuple[str | None, frozenset[str]]:
    """The project a document set names, and the known projects whose documents it reads."""

    documents: set[str] = set()
    for file in files:
        for path in _path_forms(file, cwd, resolve):
            documents.update(project for project, document in COMPOSE_FILES.items() if path == document)
    if not files:
        # Compose finds its document from the project directory or upwards from the working one.
        for path in _path_forms(directory or cwd, cwd, resolve):
            documents.update(
                project for project, document in COMPOSE_FILES.items()
                if _under(path, posixpath.dirname(document))
            )
    if documents:
        # Merged documents from two projects: judge the call as the protected one.
        protected = sorted(documents & _PROTECTED_PROJECTS)
        return (protected or sorted(documents))[0], frozenset(documents)
    # Another file beside a known document takes that project's directory and so its name.
    location = directory or (files[0] if files else cwd)
    for path in _path_forms(location, cwd, resolve):
        for project, document in COMPOSE_FILES.items():
            if _under(path, posixpath.dirname(document)):
                return project, frozenset()
    if directory or files:
        return _normal(posixpath.join(cwd, location)), frozenset()
    return None, frozenset()


def _compose_project(
    local: Sequence[str], prior: Sequence[str], options: Sequence[tuple[str, str]], cwd: str,
    resolve: Callable[[str], str],
) -> tuple[str | None, frozenset[str], frozenset[str]]:
    """The project Compose runs as, the projects whose documents it reads, and other possible projects.

    An option or an assignment on the call itself is certain. An assignment from an earlier
    segment reaches Compose only if it was exported, and a later command-local one gives way
    to it again, so every earlier value is judged beside the inferred project, never in its place.
    """

    here = _assigned(local)
    directory = next((value for key, value in reversed(options) if key == "--project-directory"), None)
    files = [value for key, value in options if key in {"--file", "-f"}]
    if files or here.get("COMPOSE_FILE"):
        variants = [files or here["COMPOSE_FILE"].split(":")]
    else:
        variants = [[], *(value.split(":") for value in _assigned_values(prior, "COMPOSE_FILE"))]
    inferred = [_compose_documents(variant, directory, cwd, resolve) for variant in variants]
    documents = frozenset(chain.from_iterable(found for _, found in inferred))
    candidates = [project for project, _ in inferred if project is not None]
    # An explicit name decides which project's containers the call reaches, whatever document it reads.
    named = {"--project-name", "-p"}
    explicit = next((value for key, value in reversed(options) if key in named), None)
    if explicit or here.get("COMPOSE_PROJECT_NAME"):
        return explicit or here["COMPOSE_PROJECT_NAME"], documents, frozenset()
    candidates.extend(_assigned_values(prior, "COMPOSE_PROJECT_NAME"))
    project = candidates[0] if candidates else None
    return project, documents, frozenset(candidates[1:]) - {project}


def _container_identity(name: str) -> tuple[str | None, str]:
    name = name.removeprefix("/")
    # Compose numbers replicas and run containers after the project and service.
    stem = re.sub(r"-(?:run-[\w-]+|[0-9]+)$", "", name)
    identity = CONTAINER_NAMES.get(f"{name}-1") or CONTAINER_NAMES.get(f"{stem}-1")
    return identity if identity is not None else (None, name)


@dataclass(frozen=True)
class _DockerCall:
    compose: bool
    verb: str
    project: str | None
    options: Sequence[tuple[str, str]]
    operands: Sequence[str]
    documents: frozenset[str] = frozenset()
    alternates: frozenset[str] = frozenset()
    sharing: Sequence[tuple[str, str]] = ()
    sources: Sequence[str] = ()
    workdirs: Sequence[str] = ()

    def accesses_container(self) -> bool:
        verbs = _COMPOSE_ACCESS if self.compose else _CONTAINER_ACCESS | {"run", "create"}
        return self.verb in verbs

    def projects(self) -> list[str | None]:
        """The projects whose containers or mounts a Compose call may reach."""

        # A run starts a container from the document's own mounts, whatever name it runs under.
        read = self.documents if self.verb in {"run", "config"} else frozenset()
        return [self.project, *sorted((read | self.alternates) - {self.project})]

    def names(self) -> list[str]:
        """The containers or services the call names, as written."""

        if self.verb in {"run", "create"} and not self.compose:
            return [
                value.removeprefix("container:").split(":", 1)[0]
                for key, value in self.sharing
                if value.startswith("container:") or key == "--volumes-from"
            ]
        if self.verb == "cp":
            return [word.split(":", 1)[0] for word in self.operands[:2] if ":" in word]
        return list(self.operands if self.verb == "inspect" else self.operands[:1])

    def targets(self) -> Iterator[tuple[str | None, str]]:
        for name in self.names():
            if self.compose:
                for project in self.projects():
                    yield project, name
            else:
                yield _container_identity(name)
        if self.verb in {"run", "create"} and not self.compose:
            for _, value in self.sharing:
                if value in NETWORK_NAMES:
                    yield NETWORK_NAMES[value], ""


def _determinate(name: str) -> bool:
    """A literal container or service name; an id, expansion, or pattern hides its owner."""

    name = name.removeprefix("/")
    return bool(re.fullmatch(r"[A-Za-z0-9][\w.-]*", name)) and not re.fullmatch(
        r"[0-9a-f]{12,64}", name,
    )


def _docker_call(
    words: Sequence[str], cwd: str, resolve: Callable[[str], str], prior: Sequence[str] = (),
) -> _DockerCall | None:
    for index, word in enumerate(words):
        executable = posixpath.basename(word)
        if executable not in {"docker", "docker-compose"}:
            continue
        tail = words[index + 1:]
        compose = executable == "docker-compose"
        if not compose:
            _, tail = _leading_options(tail, _DOCKER_OPTIONS)
            if tail[:1] == ["compose"]:
                compose = True
                tail = tail[1:]
            elif tail[:1] == ["container"]:
                tail = tail[1:]
        project, documents, alternates = None, frozenset[str](), frozenset[str]()
        if compose:
            options, tail = _leading_options(tail, _COMPOSE_OPTIONS)
            project, documents, alternates = _compose_project(
                words[:index], prior, options, cwd, resolve,
            )
        if tail:
            verb = tail[0]
            added, removed = _VERB_OPTION_ARITY.get(verb, (frozenset(), frozenset()))
            value_options = (_TARGET_OPTIONS | _SHARING_OPTIONS | added) - removed
            options, operands = _leading_options(tail[1:], value_options, interspersed=verb == "export")
            sharing = _sharing_options(tail[1:]) if verb in {"run", "create"} and not compose else ()
            sources: Sequence[str] = ()
            if verb in {"run", "create"}:
                sources = _bind_sources(tail[1:])
            elif not compose and verb in {"build", "image", "builder", "buildx"}:
                sources = _build_sources(tail[1:])
            return _DockerCall(
                compose, verb, project, options, operands, documents, alternates, sharing, sources, _workdirs(tail[1:]),
            )
    return None


def _mount_fenced(path: str, project: str) -> bool:
    if not _under(path, CONTAINER_SECRETS_DIR):
        return path.startswith(CONTAINER_SECRETS_DIR) and bool(
            _GLOB.match(path.removeprefix(CONTAINER_SECRETS_DIR))
        )
    if path == CONTAINER_SECRETS_DIR or _GLOB.search(path):
        return True
    mount = path.removeprefix(CONTAINER_SECRETS_DIR + "/")
    if project == CI_PROJECT:
        return _CI_MOUNT_SOURCES.get(mount, mount).split("/", 1)[0] in _CI_PRODUCTION_SECRETS
    return mount not in OPEN_SECRETS


def _cd_operands(words: Sequence[str]) -> Iterator[str]:
    """Read every cd operand in order, including those in quoted inner commands."""

    for index, word in enumerate(words):
        if word == "cd":
            operand = next((part for part in words[index + 1:] if not part.startswith("-")), None)
            if operand is not None:
                yield operand
        if _INNER_COMMAND.search(word):
            for segment in _segments(word):
                if segment != [word]:
                    yield from _cd_operands(segment)


def _container_directories(workdirs: Sequence[str], words: Sequence[str]) -> list[str]:
    """The distinct directories that can anchor relative words in the container."""

    directories = dict.fromkeys(("/", *map(_normal, workdirs)))
    if len(directories) > _CONTAINER_DIRECTORY_LIMIT:
        raise ValueError("too many container directories")
    for operand in _cd_operands(words):
        for directory in tuple(directories):
            directories[_normal(posixpath.join(directory, operand))] = None
            if len(directories) > _CONTAINER_DIRECTORY_LIMIT:
                raise ValueError("too many container directories")
    return list(directories)


def _relative_words(word: str) -> Iterator[str]:
    """Every relative path word and the relative text attached to a short option."""

    for path in _PATH_WORD.findall(word):
        if not path.startswith("/"):
            yield path
            yield from (text for text in _attached_texts(path) if not text.startswith("/"))


def _container_rule(docker: _DockerCall, words: Sequence[str], fed: Sequence[str]) -> Refusal | None:
    names = docker.names()
    if docker.compose:
        guarded = docker.verb in _COMPOSE_ACCESS and any(
            project in _PROTECTED_PROJECTS for project in docker.projects()
        )
    else:
        guarded = docker.verb in _CONTAINER_ACCESS | {"inspect"}
    # A call whose target cannot be read, such as one fed by xargs, is judged as a protected one.
    sharing = docker.verb in {"run", "create"} and not docker.compose
    if (guarded and not names) or ((guarded or sharing) and not all(map(_determinate, names))):
        return Refusal("container")
    directories: list[str] | None = None
    for project, service in docker.targets():
        if project is None:
            continue
        if project in COMPOSE_FILES:
            if directories is None:
                directories = _container_directories(docker.workdirs, [*words, *fed])
            # Expand braces within each script word so independent lists share no expansion bound.
            pieces = [piece for word in fed for piece in word.split()]
            patterns = (_ABSOLUTE_PATH, _ATTACHED_ABSOLUTE_PATH)
            match = next((
                (word, path)
                for word in chain(words, pieces) for expanded in _braces(word)
                for pattern in patterns for path in pattern.findall(expanded)
                if _mount_fenced(path, project) or _mount_fenced(_normal(path), project)
            ), None)
            if match is not None:
                word, path = match
                # Keep the source word when brace expansion produces the match.
                spelling = path if any(path in pattern.findall(word) for pattern in patterns) else word
                return Refusal("secret", spelling)
            relative = next((
                (word, path, directory)
                for word in chain(words, pieces) for expanded in _braces(word) for path in _relative_words(expanded)
                for directory in directories if _mount_fenced(_normal(posixpath.join(directory, path)), project)
            ), None)
            if relative is not None:
                word, path, directory = relative
                spelling = path if path in _relative_words(word) else word
                return Refusal("secret", spelling, directory)
        if project not in _PROTECTED_PROJECTS:
            continue
        if (docker.accesses_container() and service in DATA_SERVICES | PARSE_SERVICES | STORE_SERVICES) or (
            docker.verb in {"inspect", "commit"} and service in SECRET_ENV_SERVICES
        ):
            return Refusal("container")
    if (docker.compose and docker.verb == "config"
            and any(project in _PROTECTED_PROJECTS for project in docker.projects())
            and not any(key in _CONFIG_METADATA for key, _ in docker.options)):
        return Refusal("container")
    return None


def _database_rule(words: Sequence[str], docker: _DockerCall | None) -> str | None:
    tokens = set(_WORD.findall(" ".join(words)))
    if not tokens & DATABASE_CLIENTS:
        return None
    tokens.update(text for word in tokens.copy() for text in _attached_texts(word))
    if tokens & _DATABASE_HOSTS or any(
        project in _PROTECTED_PROJECTS and service == POSTGRES_SERVICE
        for project, service in map(_container_identity, tokens)
    ):
        return "database-client"
    if docker and docker.verb == "exec" and docker.operands:
        targets = list(docker.targets())
        projects = {project for project, _ in targets}
        if projects & _PROTECTED_PROJECTS and POSTGRES_SERVICE in tokens:
            return "database-client"
        if None not in projects and not projects & _PROTECTED_PROJECTS:
            return None
        target = targets[0][1]
        if (not docker.compose and projects == {None} and target != POSTGRES_SERVICE
                and not re.fullmatch(r"[0-9a-f]{12,64}", target)):
            return None
    return "database-client" if FRONTEND_DATABASE in tokens else None


def _runs_docker(word: str) -> bool:
    """Whether a quoted word is an inner command that starts its own docker call."""

    return bool(_INNER_COMMAND.search(word)) and any(
        posixpath.basename(inner) in {"docker", "docker-compose"}
        for segment in _segments(word) for inner in segment
    )


def _search_operands(
    tool: str, words: Sequence[str], start: int,
) -> tuple[list[str] | None, set[int] | None]:
    """Read path operands and pattern positions using their respective option tables."""

    patterns = _search_pattern_positions(tool, words, start)
    rest = words[start:]
    if any(_REDIRECTION.fullmatch(word) for word in rest):
        return None, patterns
    flags = _GREP_FLAGS if tool in _GREP_TOOLS else _OTHER_FLAGS
    values = _RG_VALUE_OPTIONS if tool == "rg" else _SEARCH_VALUE_OPTIONS
    operands: list[str] = []
    # A pattern given by option, or ripgrep's file listing, leaves every operand a path.
    pattern_given = False
    remaining = iter(rest)
    for word in remaining:
        if word == "--":
            operands.extend(remaining)
            break
        if word.startswith("--"):
            key, equals, _ = word.partition("=")
            pattern_given |= key in _PATTERN_OPTIONS or key == "--files"
            if key in values:
                if not equals:
                    next(remaining, None)
            elif key not in flags or (equals and key not in _OPTIONAL_VALUES):
                return None, patterns
            continue
        if word.startswith("-") and word != "-":
            letters = word[1:]
            for index, letter in enumerate(letters):
                option = "-" + letter
                if option in values:
                    pattern_given |= option in _PATTERN_OPTIONS
                    if index == len(letters) - 1:
                        next(remaining, None)
                    break
                if option not in flags:
                    return None, patterns
            continue
        operands.append(word)
    return (operands if pattern_given else operands[1:]), patterns


def _search_pattern_positions(tool: str, words: Sequence[str], start: int) -> set[int] | None:
    """Locate pattern words before the first redirection, if the options establish them."""

    end = next(
        (index for index in range(start, len(words)) if _REDIRECTION.fullmatch(words[index])),
        len(words),
    )
    if any(word.startswith("-") for word in words[end + 1:]):
        return None
    family = "grep" if tool in _GREP_TOOLS else tool
    flags = _PATTERN_FLAGS[family]
    values = _PATTERN_VALUE_OPTIONS.get(family, frozenset())
    positions: set[int] = set()
    # Under POSIXLY_CORRECT, getopt stops at the first operand and takes every later word for a
    # file, so a position is a pattern only when that ordering reads it as one too.
    ordered: set[int] = set()
    first_operand = None
    pattern_given = ordered_given = False
    remaining = iter(range(start, end))
    for index in remaining:
        word = words[index]
        if word == "--":
            if first_operand is None:
                first_operand = next(remaining, None)
            break
        if not word.startswith("-") or word == "-":
            if first_operand is None:
                first_operand = index
            continue
        if word.startswith("--"):
            option, equals, _ = word.partition("=")
            if (option in flags and not equals) or (
                family == "grep" and option in _OPTIONAL_VALUES
            ):
                pattern_given |= option == "--files"
                ordered_given |= option == "--files" and first_operand is None
                continue
            if option not in values:
                return None
            attached = bool(equals)
        else:
            for offset, letter in enumerate(word[1:], start=2):
                option = "-" + letter
                if option in values:
                    attached = offset < len(word)
                    break
                if option not in flags:
                    return None
            else:
                continue

        pattern_given |= option in _PATTERN_OPTIONS
        ordered_given |= option in _PATTERN_OPTIONS and first_operand is None
        # An attached value is read from the option word itself, as -ekey=^/ or --regexp=^/.
        position = index if attached else next(remaining, None)
        if position is None:
            return None
        if option in {"-e", "--regexp"}:
            positions.add(position)
            if first_operand is None:
                ordered.add(position)
    if first_operand is not None:
        if not pattern_given:
            positions.add(first_operand)
        if not ordered_given:
            ordered.add(first_operand)
    return positions & ordered


def _recursive_reader(words: Sequence[str]) -> tuple[bool, bool, set[int] | None]:
    """Return whether the reader recurses, searches the working directory, and its pattern positions."""

    for index, word in enumerate(words):
        tool = posixpath.basename(word)
        if tool not in _RECURSIVE_TOOLS:
            continue
        rest = words[index + 1:]
        recursive = True
        if tool in _GREP_TOOLS:
            if not rest:
                return False, False, None
            # grep reads a named file alone unless told to recurse, and then searches the working directory.
            recursive = any(
                option in {"--recursive", "--dereference-recursive"}
                or option.startswith("--directories=r") or re.fullmatch(r"-[A-Za-z]*[rR][A-Za-z]*", option)
                or (option in {"-d", "--directories"} and value.startswith("r"))
                for option, value in zip(rest, [*rest[1:], ""], strict=False)
            )
        elif tool == "find":
            return True, not rest or rest[0].startswith(("-", "(", "!")), None
        elif tool not in _IMPLICIT_SEARCHERS:
            return True, False, None
        paths, patterns = _search_operands(tool, words, index + 1)
        return recursive, recursive and not paths, patterns
    return False, False, None


def _uncommented(command: str) -> str:
    """The command with its continuations joined and its shell comments removed."""

    return _shell_scan(command, drop_comments=True)


def _joined(command: str) -> str:
    """The command with the backslash-newlines the shell removes removed, its comments kept."""

    return _shell_scan(command, drop_comments=False)


_DOLLAR_BODY = re.compile(r"([^'\\]*(?:\\.[^'\\]*)*)'", re.DOTALL)
_DOLLAR_ESCAPE = re.compile(
    r"\\([0-7]{1,3}|x\{|x[0-9a-fA-F]{1,2}|u[0-9a-fA-F]{1,4}|U[0-9a-fA-F]{1,8}|c.|.)",
    re.DOTALL,
)
_DOLLAR_NAMED = {
    "a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f", "n": "\n",
    "r": "\r", "t": "\t", "v": "\v", "\\": "\\", "'": "'", '"': '"', "?": "?",
}


class _UnreadableEscape(Exception):
    """A $'…' escape whose text depends on the shell's version or locale, or ends its word early."""


def _dollar_quotes(command: str) -> str:
    """Re-spell each $'…' and $"…" the shell reads as quoting in the plain quoting it stands for.

    A $'…' becomes a single-quoted string of its decoded text, cut at a decoded NUL as bash cuts
    it, and a $"…" loses its $. The walk follows the contexts the shell scan follows, and a
    group's parentheses inside a substitution, so the two
    characters inside a plain quote, a comment, or after a backslash stand as written, and a $'
    with no closing quote leaves the rest of the command as written.
    """

    if "$'" not in command and '$"' not in command:
        return command

    def decode(match: re.Match[str]) -> str:
        escape = match[1]
        # A \c with a character after it is a control character; at the body's end bash keeps it.
        if escape == "x{" or (escape[0] == "c" and len(escape) == 2):
            raise _UnreadableEscape
        if escape[0] in "01234567":
            value = int(escape, 8) % 256
        elif escape[0] in "xuU" and len(escape) > 1:
            value = int(escape[1:], 16)
        else:
            return _DOLLAR_NAMED.get(escape, match[0])
        if value > 0x7F:
            raise _UnreadableEscape
        return chr(value)

    kept: list[str] = []
    contexts: list[str] = []
    previous = " "
    index = 0
    while index < len(command):
        char = command[index]
        context = contexts[-1] if contexts else ""
        if context == "'":
            if char == "'":
                contexts.pop()
        elif char == "\\":
            kept.append(command[index:index + 2])
            if command[index + 1:index + 2] != "\n":
                previous = "\\"
            index += 2
            continue
        elif context == '"' and char == '"':
            contexts.pop()
        elif command.startswith("$(", index):
            contexts.append("$(")
            kept.append("$(")
            previous = "("
            index += 2
            continue
        elif char == "`":
            if context == char:
                contexts.pop()
            else:
                contexts.append(char)
        elif char == "(" and context in ("$(", "("):
            # A group inside a substitution closes before it, so its ) leaves the substitution open.
            contexts.append(char)
        elif context in ("$(", "(") and char == ")":
            contexts.pop()
        elif context != '"':
            if command.startswith("$'", index):
                body = _DOLLAR_BODY.match(command, index + 2)
                if body is None:
                    kept.append(command[index:])
                    break
                decoded = _DOLLAR_ESCAPE.sub(decode, body[1]).partition("\0")[0]
                kept.append("'" + decoded.replace("'", "'\\''") + "'")
                previous = "'"
                index = body.end()
                continue
            if command.startswith('$"', index):
                index += 1
                char = '"'
            if char in "'\"":
                contexts.append(char)
            elif char == "#" and (previous.isspace() or previous in ";|&()`"):
                stop = index
                while stop < len(command) and command[stop] != "\n":
                    if context == "`" and command[stop] == "`":
                        break
                    stop += 1
                kept.append(command[index:stop])
                index = stop
                continue
        kept.append(char)
        previous = char
        index += 1
    return "".join(kept)


class _OpenQuote(Exception):
    """The form before the outermost opening bash could not close."""

    def __init__(self, form: str, carries_substitution: bool) -> None:
        super().__init__(form, carries_substitution)
        self.form = form
        self.carries_substitution = carries_substitution


class _Unpaired(Exception):
    """A case pattern may have closed a command level early."""


def _here_documents(
    text: str, start: int, operators: list[int],
) -> tuple[int, list[tuple[str, str, bool]]]:
    """Read the here-documents a line's operators queue, from the offset after its newline.

    Returns the offset past the last end line and, for each operator in order, its line, its
    body, and whether the body expands. Where any delimiter or end line is unsure, the whole
    queue is left as command lines: the offset is the start and no body is returned.
    """

    documents: list[tuple[str, str, bool]] = []
    pos = start
    for operator in operators:
        tabs = text.startswith("<<-", operator)
        index = operator + 2 + int(tabs)
        while index < start and text[index] in " \t":
            index += 1
        if index >= start or text[index] == "#":
            return start, []
        word: list[str] = []
        quoted = False
        quote = ""
        while index < start:
            char = text[index]
            # An unquoted parenthesis ends the word, as a group's close does.
            if not quote and char in " \t\n;|&<>()":
                break
            if char in "$`()":
                return start, []
            if char == "\\" and quote != "'":
                index += 1
                if index >= start or text[index] in "$`()":
                    return start, []
                if text[index] == "\n":
                    # A backslash-newline is removed before the word is read, and quotes nothing.
                    index += 1
                    continue
                if quote and text[index] not in '\\"':
                    word.append("\\")
                quoted = True
                word.append(text[index])
            elif quote == char:
                quote = ""
            elif not quote and char in "'\"":
                quote = char
                quoted = True
            else:
                word.append(char)
            index += 1
        if quote or (not word and not quoted):
            return start, []
        delimiter = "".join(word)
        line = text[text.rfind("\n", 0, operator) + 1:text.index("\n", operator)]
        body: list[str] = []
        while pos < len(text):
            pieces: list[str] = []
            while True:
                end = text.find("\n", pos)
                if end < 0:
                    end = len(text)
                part = text[pos:end]
                pos = min(end + 1, len(text))
                if quoted or end == len(text) or (len(part) - len(part.rstrip("\\"))) % 2 == 0:
                    pieces.append(part)
                    break
                pieces.append(part[:-1])
            logical = "".join(pieces)
            if tabs:
                logical = logical.lstrip("\t")
            if logical == delimiter:
                documents.append((line, "".join(body), not quoted))
                break
            body.append(logical)
            if end < len(text):
                body.append("\n")
        else:
            return start, []
    return pos, documents


def _bash_form(command: str) -> tuple[str, bool]:
    """Re-spell the command in the words bash makes, and say whether it carries a substitution.

    A sure here-document body leaves the command lines and stands as a stage of its command's
    pipeline, a here-string; an unsure body stands so too, as the rest of the text, and keeps its
    lines. A line break after a pipe starts no new pipeline. Comments and continuations are
    removed and each quoted string written as one plain single-quoted string. A substitution
    inside a double quote or an unquoted body also stands as a word of its own, one pipeline stage
    before its simple command. Raises _OpenQuote for a text bash leaves open and _Unpaired for a case
    inside a substitution or group.
    """

    saw_case = False
    # The operators a level closed with before their line's newline, for the enclosing level:
    # each offset with the text as written from that level's start to the operator's command, so
    # a body's substitution is judged after the directory changes standing before it.
    closed_pending: list[tuple[int, str]] = []

    def single(value: str) -> str:
        return "'" + value.replace("'", "'\\''") + "'"

    def tick_end(text: str, index: int) -> int:
        while index < len(text):
            if text[index] == "`":
                return index + 1
            index += 2 if text[index] == "\\" else 1
        raise _OpenQuote("", False)

    def backticks(text: str, start: int) -> tuple[int, str, bool]:
        end = tick_end(text, start + 1)
        try:
            _, inner, carried = level(text[start + 1:end - 1], 0, "")
        except _OpenQuote as error:
            inner, carried = error.form, error.carries_substitution
        # The body is a text of its own, whose offsets name nothing in the enclosing one.
        closed_pending.clear()
        return end, "`" + inner + "`", carried

    def body_commands(body: str) -> Iterator[str]:
        index = 0
        while index < len(body):
            start = index
            try:
                if body.startswith("$(", index):
                    index, _, _ = level(body, index + 2, "$(")
                    index += 1
                elif body[index] == "`":
                    index = tick_end(body, index + 1)
                else:
                    index += 2 if body[index] == "\\" else 1
                    continue
            except _OpenQuote:
                index = len(body)
            closed_pending.clear()
            yield body[start:index]

    def quoted_part(text: str, start: int, carries: list[str]) -> tuple[int, str]:
        if text.startswith("$'", start):
            match = _DOLLAR_BODY.match(text, start + 2)
            if match is None:
                raise _OpenQuote("", False)
            return match.end(), _dollar_quotes(text[start:match.end()])
        if text[start] == "'":
            end = text.find("'", start + 1)
            if end < 0:
                raise _OpenQuote("", False)
            return end + 1, text[start:end + 1]
        index = start + (2 if text.startswith('$"', start) else 1)
        end, value, _ = expansion(text, index, '"', carries, verbatim=True)
        return end, single(value)

    def expansion(
        text: str, index: int, close: str, carries: list[str], *, verbatim: bool = False,
    ) -> tuple[int, str, bool]:
        """Pair a double quote, a parameter expansion, or arithmetic up to its close.

        Inside a double quote the expansions stay as written, for the next level's reading.
        """

        carried = False
        result: list[str] = []
        while index < len(text):
            start = index
            char = text[index]
            if char == close:
                if close in ")]":
                    result.append(close)
                return index + 1, "".join(result), carried
            if char == "\\":
                pair = text[index:index + 2]
                if pair != "\\\n":
                    result.append(pair[1:] if close == '"' and pair[1:] in '$`"\\' else pair)
                index += 2
                continue
            if text.startswith("$(", index) or char == "`":
                if char == "`":
                    if not verbatim:
                        index, inner, nested = backticks(text, index)
                        result.append(inner)
                        carried |= nested
                        continue
                    index = tick_end(text, index + 1)
                else:
                    index, inner, nested = level(text, index + 2, "$(")
                    index += 1
                    if not verbatim:
                        carried |= nested
                        result.append("$(" + inner + ")")
                        continue
                if verbatim:
                    carries.append(text[start:index])
            elif text.startswith("${", index):
                index, value, nested = expansion(text, index + 2, "}", carries, verbatim=verbatim)
                carried |= nested
                if not verbatim:
                    result.append("${" + value + "}")
                    continue
            elif close != '"' and (char in "'\"" or text.startswith(("$'", '$"'), index)):
                index, spelling = quoted_part(text, index, carries)
                if not verbatim:
                    result.append(spelling)
                    continue
            elif close in ")]" and char in "([":
                index, value, nested = expansion(text, index + 1, ")" if char == "(" else "]", carries)
                carried |= nested
                result.append(char + value)
                continue
            else:
                index += 1
            result.append(text[start:index])
        if close in ")]":
            return index, "".join(result), carried
        raise _OpenQuote("", False)

    def level(text: str, index: int, opener: str) -> tuple[int, str, bool]:
        # Reserve a slot before each simple command. A body can fill the slot
        # even after the walk has passed several more commands on its line.
        stage: list[str] = []
        pieces: list[str | list[str]] = [stage]
        # Each operator with its slot, where the simple command holding it at this level starts,
        # and the text before its command in the levels inside this one: empty for this level's own.
        pending: list[tuple[int, list[str], int, str]] = []
        after_pipe = False
        carried = False
        begin = stage_start = word = index

        def close_pending() -> None:
            closed_pending[:] = [(operator, text[begin:cut] + inner) for operator, _, cut, inner in pending]

        def form() -> str:
            return "".join(item if isinstance(item, str) else "".join(item) for item in pieces)

        def check_word() -> None:
            nonlocal saw_case
            token = text[word:index]
            if opener and token == "case":
                saw_case = True
            if saw_case and token == "esac":
                raise _Unpaired

        while index < len(text):
            start = index
            char = text[index]
            carries: list[str] = []
            if text.startswith("\\\n", index):
                index += 2
                if word == start:
                    word = index
                continue
            if char == "#" and word == index:
                index = text.find("\n", start)
                if index < 0:
                    index = len(text)
                word = index
                continue
            if char in " \t" or (char in _SHELL_PUNCTUATION and char != "`"):
                check_word()
            if char == ")" and opener:
                close_pending()
                return index, form(), carried
            if char == "\n":
                index += 1
                if pending:
                    index, documents = _here_documents(text, index, [entry[0] for entry in pending])
                    for (_, body, expands), (_, destination, _, inner) in zip(documents, pending, strict=False):
                        if expands:
                            for substitution in body_commands(body):
                                # Inside a closed level the substitution follows that level's text.
                                word_text = f"$({inner}{substitution})" if inner else substitution
                                destination.append(single(word_text) + " | ")
                                carried = True
                        destination.append(" <<< " + single(body) + " | ")
                    if not documents:
                        # Bash may feed any prefix of the remaining text to each command.
                        for _, destination, _, _ in pending:
                            destination.append(" <<< " + single(text[index:]) + " | ")
                    pending.clear()
                pieces.append(" " if after_pipe else char)
                stage = []
                pieces.append(stage)
                stage_start = word = index
                continue
            try:
                if char == "\\" and start + 1 == len(text):
                    # A backslash ending the text is literal, so it is quoted for the lexers.
                    index += 1
                    spelling = single(char)
                elif char == "\\":
                    index += 2
                    spelling = text[start:index]
                elif char in "'\"" or text.startswith(("$'", '$"'), start):
                    index, spelling = quoted_part(text, start, carries)
                elif char == "`":
                    index, spelling, nested = backticks(text, start)
                    carried |= nested
                elif text.startswith("${", start):
                    index, value, nested = expansion(text, start + 2, "}", carries)
                    carried |= nested
                    spelling = "${" + value + "}"
                elif text.startswith(("$((", "((", "$["), start) or (
                    char == "[" and _SHELL_NAME.fullmatch(text, word, start)
                ):
                    prefix = text[start:start + 2] if char == "$" else char
                    close = "]" if prefix.endswith("[") else ")"
                    index, value, nested = expansion(text, start + len(prefix), close, carries)
                    carried |= nested
                    spelling = prefix + value
                elif char == "(" or text.startswith(("$(", "<(", ">("), start):
                    opening = "(" if char == "(" else text[start:start + 2]
                    index, inner, nested = level(text, start + len(opening), opening)
                    spelling = opening + inner + text[index:index + 1]
                    if index < len(text):
                        index += 1
                    carried |= nested
                    if opening == "(":
                        word = index
                elif operator := _SHELL_OPERATOR.match(text, start):
                    spelling = operator[0]
                    index = operator.end()
                    if spelling == "<<":
                        pending.append((start, stage, stage_start, ""))
                    word = index
                else:
                    index += 1
                    spelling = char
                    if char in " \t":
                        word = index
            except _OpenQuote as error:
                if char == "(" and not text.startswith("((", start):
                    raise _OpenQuote(form() + "(" + error.form, carried or error.carries_substitution) from error
                if opener and opener != "(":
                    raise _OpenQuote("", False) from error
                raise _OpenQuote(form(), carried) from error

            for substitution in carries:
                stage.append(single(substitution) + " | ")
                carried = True
            # An operator inside a level closed on this line, a group, a substitution, or one in a
            # quote, takes its body after this line's newline and its slot before this command.
            # Its text here ends where this simple command starts, so no word of it joins the prefix.
            pending.extend((operator, stage, stage_start, inner) for operator, inner in closed_pending)
            closed_pending.clear()
            pieces.append(spelling)
            if char not in " \t":
                after_pipe = spelling in {"|", "|&"} and word == index
            if spelling in {";", "&", "&&", "||", "|", "|&"} and word == index:
                stage = []
                pieces.append(stage)
                stage_start = index
        check_word()
        if opener and opener != "(":
            raise _OpenQuote("", False)
        close_pending()
        return index, form(), carried

    _, form, carried = level(command, 0, "")
    return form, carried


def _shell_scan(command: str, *, drop_comments: bool) -> str:
    """Remove each active backslash-newline and, when asked, each comment, as the shell reads them.

    A comment is a # opening an unquoted word, to the line's end; a backslash-newline is active
    outside single quotes and comments, so a comment ending in a backslash still ends at its
    newline. Quotes, command substitutions, and backticks are followed as nested contexts, so a
    # inside a quoted substitution's own quotes is kept as the shell keeps it.
    """

    kept: list[str] = []
    # Each context is a quote character, "$(" for a substitution, or "`".
    contexts: list[str] = []
    ansi: list[bool] = []
    previous = " "
    index = 0
    while index < len(command):
        char = command[index]
        context = contexts[-1] if contexts else ""
        if context == "'":
            if char == "\\" and ansi[-1]:
                kept.append(command[index:index + 2])
                index += 2
                continue
            if char == "'":
                contexts.pop()
                ansi.pop()
        elif char == "\\":
            if command[index + 1:index + 2] != "\n":
                kept.append(command[index:index + 2])
                previous = "\\"
            index += 2
            continue
        elif context == '"' and char == '"':
            contexts.pop()
        elif char == "$" and command[index + 1:index + 2] == "(":
            contexts.append("$(")
            kept.append("$(")
            previous = "("
            index += 2
            continue
        elif char == "`":
            if context == "`":
                contexts.pop()
            else:
                contexts.append("`")
        elif context == "$(" and char == ")":
            contexts.pop()
        elif context != '"' and char in "'\"":
            contexts.append(char)
            if char == "'":
                # Inside $'…' a backslash escapes, a quote among the rest.
                ansi.append(previous == "$")
        elif context != '"' and char == "#" and (previous.isspace() or previous in ";|&()`"):
            # A comment runs to the line's end, or inside backticks to the closing one.
            ends = [end for end in (
                command.find("\n", index), command.find("`", index) if context == "`" else -1,
            ) if end >= 0]
            stop = min(ends) if ends else len(command)
            if not drop_comments:
                # A kept comment is copied without a trailing backslash, which ends nothing in it.
                kept.append(command[index:stop].rstrip("\\"))
                previous = "#"
            index = stop
            continue
        kept.append(char)
        previous = char
        index += 1
    return "".join(kept)


def _changed_directory(words: Sequence[str], cwd: str) -> tuple[str, str, str | None] | None:
    if words[0] != "cd":
        return None
    _, operands = _leading_options(words[1:], frozenset())
    if not operands or operands[0] == "-":
        return None
    word = operands[0]
    return posixpath.join(cwd, word), word, None if posixpath.isabs(word) else cwd


def _implicit_search_roots(
    command: str, cwd: str, origin: tuple[str | None, str | None],
) -> dict[str, tuple[str | None, str | None]]:
    """The directories a recursive reader searches without a path, with their origins.

    The segments are read as written and with comments removed, and a root any reading finds
    is kept: a comment word cannot pass for a named path in the second, and a comment misread
    in the second still leaves the first. A command spanning lines or holding a here-document,
    where line continuations and document bodies make the scan uncertain, is also read with
    every segment cut at its first word opening with #.
    """

    readings = [list(_segments(command)), list(_segments(_uncommented(command)))]
    if "\n" in command or "<<" in command:
        readings.append([
            list(takewhile(lambda word: not word.startswith("#"), words)) or words[:1]
            for words in readings[0]
        ])
    roots: dict[str, tuple[str | None, str | None]] = {}
    for segments in readings:
        here = cwd
        word, directory = origin
        for words in segments:
            if changed := _changed_directory(words, here):
                here, word, directory = changed
            _, searches_here, _ = _recursive_reader(words)
            if searches_here:
                roots.setdefault(here, (word, directory))
    return roots


def _has_database_word(
    command: str, cwd: str, resolve: Callable[[str], str], depth: int, *, read_quotes: bool = False,
    read_bash: bool = False, bash_form: bool = False,
) -> bool:
    """Find database access anywhere in the command, including quoted commands."""

    if read_bash and not bash_form:
        try:
            command, _ = _bash_form(command)
        except _OpenQuote as error:
            command = error.form
        except _Unpaired:
            # The pattern's closing parenthesis is ambiguous. Search the text as written.
            pass
    forms = [command]
    if read_quotes and not read_bash and not bash_form and ("$'" in command or '$"' in command):
        decoded = _dollar_quotes(command)
        if decoded != command:
            forms.append(decoded)
    for form in forms:
        if DATABASE_CLIENTS.intersection(_WORD.findall(form)):
            return True
        for words in _segments(form):
            if ("tables", "read") in zip(words, words[1:], strict=False):
                return True
            if any(posixpath.basename(word) == TABLES_READ_WRAPPER for word in words):
                return True
            docker = _docker_call(words, cwd, resolve)
            if docker is not None and docker.accesses_container():
                return True
            if depth < _INNER_DEPTH and any(
                _has_database_word(word, cwd, resolve, depth + 1, read_quotes=read_quotes, read_bash=read_bash)
                for word in words if _INNER_COMMAND.search(word)
            ):
                return True
    return False


@dataclass(frozen=True, slots=True)
class _Token:
    text: str
    operator: bool
    # Whether the token touches the one before it, so both belong to one shell word.
    glued: bool
    # A quoted part keeps its word an argument even when every expansion in it is empty.
    quoted: bool = False


def _word_token(parts: list[str], glued: bool, quoted: bool) -> _Token:
    text = "".join(parts)
    return _Token(text.replace(_EXPANSION, "") if quoted else text, False, glued, quoted)


def _shell_tokens(command: str) -> list[_Token]:
    """Split shell words and unquoted operator runs, marking each operator run.

    A quoted or escaped operator character stays in its word, so it is never read as syntax.
    """

    tokens: list[_Token] = []
    word: list[str] = []
    started = word_glued = quoted = False
    gap = True
    index = 0
    while index < len(command):
        char = command[index]
        if char in " \t\r" or char in _SHELL_PUNCTUATION:
            if started:
                tokens.append(_word_token(word, word_glued, quoted))
                word, started, quoted = [], False, False
            end = index + 1
            if char in _SHELL_PUNCTUATION:
                while end < len(command) and command[end] in _SHELL_PUNCTUATION:
                    end += 1
                tokens.append(_Token(command[index:end], True, not gap))
            gap = char not in _SHELL_PUNCTUATION
            index = end
            continue
        if not started:
            started, word_glued, gap = True, not gap, False
        if char == "'":
            quoted = True
            end = command.index("'", index + 1)
            word.append(command[index + 1:end])
            index = end + 1
        elif char == '"':
            quoted = True
            index += 1
            while command[index] != '"':
                if command[index] == "\\" and command[index + 1] in '"\\$`\n':
                    index += 1
                word.append(command[index])
                index += 1
            index += 1
        elif char == "\\":
            word.append(command[index + 1])
            index += 2
        else:
            # The dollar sign opening a command substitution is syntax, not the word's text.
            word.append(_EXPANSION if char == "$" and command[index + 1:index + 2] == "(" else char)
            index += 1
    if started:
        tokens.append(_word_token(word, word_glued, quoted))
    return tokens


def _is_program(word: str) -> bool:
    return posixpath.basename(word) == "gideon" or bool(_MODULE_PROGRAM.fullmatch(word))


def _reviews(words: Sequence[str]) -> bool:
    # A word that was only an unquoted substitution, read as empty, leaves the arguments.
    argv = [word.replace(_EXPANSION, "") for word in words if not word or word.strip(_EXPANSION)]
    for index, word in enumerate(argv):
        if _is_program(word):
            rest = list(dropwhile(lambda option: option.startswith("-"), argv[index + 1:]))
            if tuple(rest[:2]) == REVIEW_COMMAND:
                return True
        elif any(map(_is_program, word.split())) and REVIEW_COMMAND in zip(
            argv[index + 1:], argv[index + 2:], strict=False,
        ):
            # A quoted command text naming the program, such as sh -c's, takes the later words as arguments.
            return True
    return False


def _runs_review(command: str, *, strict: bool = False) -> bool:
    """Find the review command in any simple command's effective arguments.

    Each redirection and its target leave the arguments, as the shell consumes them. A group,
    command substitution, or process substitution is its own command and leaves its enclosing
    one whole, so only a separator at a command's own level ends it. A substitution inside a
    word is read as empty, the one expansion that keeps the word's literal text.
    """

    try:
        tokens = _shell_tokens(command)
    except (ValueError, IndexError):
        if strict:
            raise
        # An incomplete quote or escape keeps the visible words as one command.
        return _reviews(re.findall(r"[^\s'\"`;|&()<>]+", command))
    commands: list[list[str]] = [[]]
    targets = [False]
    openers = [""]
    # The word a touching token extends at each level: an argument, a redirection's
    # target, a word so far only a substitution, or none after a gap or an operator.
    words: list[str | None] = [None]
    for token in tokens:
        if not token.operator:
            if token.glued and words[-1] == "argument":
                commands[-1][-1] += token.text
                if token.quoted:
                    commands[-1][-1] = commands[-1][-1].replace(_EXPANSION, "")
            elif token.glued and words[-1] == "target":
                pass
            elif targets[-1]:
                targets[-1], words[-1] = False, "target"
            else:
                commands[-1].append(token.text)
                words[-1] = "argument"
            continue
        glued = token.glued
        for part in _SHELL_OPERATOR.findall(token.text):
            if part in {"(", "<(", ">("} or (part == "`" and openers[-1] != "`"):
                if not (glued and words[-1] is not None):
                    if targets[-1]:
                        targets[-1], words[-1] = False, "target"
                    else:
                        commands[-1].append(_EXPANSION)
                        words[-1] = "argument"
                commands.append([])
                targets.append(False)
                openers.append(part)
                words.append(None)
            elif part in {")", "`"}:
                if len(commands) > 1:
                    if _reviews(commands.pop()):
                        return True
                    targets.pop()
                    openers.pop()
                    words.pop()
                else:
                    words[-1] = None
            elif part in {";", "&", "&&", "||", "|", "|&", "\n"}:
                if _reviews(commands[-1]):
                    return True
                commands[-1], targets[-1], words[-1] = [], False, None
            else:
                # A redirection takes its descriptor number and its target out of the arguments.
                if glued and words[-1] == "argument" and commands[-1][-1].isdigit():
                    commands[-1].pop()
                targets[-1], words[-1] = True, None
            glued = True
    return any(map(_reviews, commands))


def _command_rule(
    command: str, cwd: str, resolve: Callable[[str], str], *, depth: int = 0,
    prior: Sequence[str] = (), scope: _DockerCall | None = None, joined: bool = False,
    read_quotes: bool = False, quote_form: bool = False, read_bash: bool = False, bash_form: bool = False,
    origin: tuple[str | None, str | None] = (None, None), inherited: Sequence[str] = (),
) -> Refusal | None:
    """Judge command text; an inner command takes the outer assignments, exec scope, and input."""

    if "\0" in command:
        raise ValueError("invalid command")
    if read_bash and not bash_form:
        try:
            form, carries = _bash_form(command)
        except _Unpaired:
            return Refusal("unreadable") if depth == 0 else None
        except _OpenQuote as error:
            form, carries = error.form, error.carries_substitution
            incomplete = True
        else:
            incomplete = False
        # The form's continuations are removed and its $-quotes re-spelled already.
        refusal = _command_rule(
            form, cwd, resolve, depth=depth, prior=prior, scope=scope, origin=origin, inherited=inherited,
            joined=True, read_quotes=read_quotes, quote_form=True, read_bash=read_bash, bash_form=True,
        )
        if refusal:
            return refusal
        if carries and depth >= _INNER_DEPTH:
            # Bash runs a carried substitution, and at the bound no inner command is judged.
            return Refusal("unreadable")
        # Bash runs the lines before an open quote and stops; an inner text's quote may be prose.
        return Refusal("unreadable") if incomplete and depth == 0 else None
    if not joined and "\\\n" in command:
        # The shell removes a backslash-newline before reading words, except inside a comment or
        # single quotes; both the scan's joining and a plain one are judged, either refusing.
        for form in dict.fromkeys((_joined(command), command.replace("\\\n", ""))):
            refusal = _command_rule(
                form, cwd, resolve, depth=depth, prior=prior, scope=scope, joined=True, origin=origin,
                read_quotes=read_quotes, quote_form=quote_form, read_bash=read_bash, inherited=inherited,
            )
            if refusal:
                return refusal
        return None
    if read_quotes and not quote_form and ("$'" in command or '$"' in command):
        decoded = _dollar_quotes(command)
        if decoded != command:
            for form in (command, decoded):
                refusal = _command_rule(
                    form, cwd, resolve, depth=depth, prior=prior, scope=scope, joined=joined,
                    origin=origin, read_quotes=read_quotes, quote_form=True, read_bash=read_bash, inherited=inherited,
                )
                if refusal:
                    return refusal
            return None
    # Under sudo a tilde can be root's home, so a home path is judged as root's too.
    absolutes = ((match[0], match[0]) for match in _ABSOLUTE_PATH.finditer(command))
    homes = ((match[0], "/root" + match[1]) for match in _HOME_PATH.finditer(command))
    for spelling, path in chain(absolutes, homes):
        rule = _path_rule(_normal(path))
        if rule:
            return Refusal(rule, spelling)
    if (table := _KEPT_TURNS_WORD.search(command)) and _has_database_word(
        command, cwd, resolve, depth, read_quotes=read_quotes, read_bash=read_bash, bash_form=bash_form,
    ):
        return Refusal("kept-turns", table[0])

    # Keep directory order, with None for the working directory and each cd, which reach all places.
    directories: dict[str, list[_Place] | None] = {cwd: None}
    # Each possible path holds the place and recursive reach of every segment that names it.
    possible_paths: dict[str, list[tuple[_Place, bool]]] = {}
    implicit_roots = _implicit_search_roots(command, cwd, origin)
    assignments = list(prior)
    minimal_mode = "CLAUDE_CODE_SIMPLE" in _assigned(assignments)
    history: list[tuple[list[str], _Place]] = []
    last_stage: dict[tuple[int, int], int] = {}
    for words, place in _placed_segments(command, strict=bash_form):
        history.append((words, place))
        for group, pipeline, stage in place:
            last_stage[group, pipeline] = stage
        # A body supplies input but runs no host command.
        if bash_form and len(words) == 2 and words[0] == "<<<":
            continue
        segment_paths: dict[str, bool] = {}
        recursive, _, patterns = _recursive_reader(words)
        for index, word in enumerate(words):
            texts = (word.partition("=")[2], *_attached_texts(word)) if word.startswith("-") else (word,)
            for path in texts:
                if not path or path.startswith("-"):
                    continue
                # A quoted inner command, such as sh -c's, is read word by word too.
                candidates = (path, *path.split(), *_WORD_ABSOLUTE_PATH.findall(path))
                if patterns is not None and index in patterns:
                    for candidate in candidates:
                        segment_paths.setdefault(candidate, False)
                    continue
                for candidate in candidates:
                    segment_paths[candidate] = segment_paths.get(candidate, False) or recursive
                for absolute in _WORD_ABSOLUTE_PATH.findall(path):
                    # An open key is a file and cannot anchor a relative operand.
                    if not any(map(_open_secret_file, _path_forms(absolute, cwd, resolve))):
                        places = directories.setdefault(absolute, [])
                        if places is not None and place not in places:
                            places.append(place)
        if changed := _changed_directory(words, cwd):
            cwd, operand, base = changed
            origin = (operand, base)
            directories[cwd] = None

        docker = _docker_call(words, cwd, resolve, assignments)
        nests = depth < _INNER_DEPTH
        inner_commands = [word for word in words if _INNER_COMMAND.search(word)] if nests else []
        fed = list(inherited)
        if docker or inner_commands:
            for earlier, previous in history[:-1]:
                if _feeds(previous, place, last_stage):
                    fed.extend(earlier)
        if docker:
            refusal = _container_rule(docker, words, fed)
            if refusal:
                return refusal
            for source in docker.sources:
                segment_paths[source] = True
            if docker.verb == "export":
                for key, value in docker.options:
                    if key in _EXPORT_OUTPUT_OPTIONS and value:
                        segment_paths.setdefault(value, False)
        for value, search in segment_paths.items():
            possible_paths.setdefault(value, []).append((place, search))
        # An inner command that runs its own docker call is judged inside it, where its exec target
        # is known; any other quoted word, a connection string among them, stays with its client.
        outer = [word for word in words if not (nests and _runs_docker(word))]
        rule = _database_rule(outer, docker or scope)
        if rule:
            return Refusal(rule)
        if inner_commands:
            inner_scope = docker if docker and docker.verb == "exec" else scope
            # A prefixed assignment, as in NAME=value sh -c '…', reaches the inner command.
            inner_prior = [*assignments, *(word for word in words if _ASSIGNMENT.match(word))]
            fed.extend(words[index + 1] for index, word in enumerate(words[:-1]) if word == "<<<")
            for word in inner_commands:
                refusal = _command_rule(
                    word, cwd, resolve, depth=depth + 1, prior=inner_prior, scope=inner_scope,
                    origin=origin, read_quotes=read_quotes, read_bash=read_bash, inherited=fed,
                )
                if refusal:
                    return refusal
        # An exported or prefixed assignment holds for the later segments too.
        assignments.extend(word for word in words if _ASSIGNMENT.match(word))
        minimal_mode |= "CLAUDE_CODE_SIMPLE" in _assigned(words)
        if any(posixpath.basename(word) == CLAUDE_HARNESS for word in words) and (
            minimal_mode or "--bare" in words
        ):
            return Refusal("harness")

    if _runs_review(command, strict=bash_form):
        return Refusal("review", " ".join(REVIEW_COMMAND))
    for root, (cd_word, cd_base) in implicit_roots.items():
        for path in _path_forms(root, "/", resolve):
            rule = _path_rule(path, search=True)
            if rule:
                return Refusal(rule, cd_word, root if cd_word is None else cd_base)
        possible_paths.pop(root, None)
    # An absolute path is named before a relative one joined beneath it, as a group's earlier
    # letters are when the absolute text after its last letter anchors them.
    for value, entries in sorted(possible_paths.items(), key=lambda item: not posixpath.isabs(item[0])):
        absolute = posixpath.isabs(value)
        for directory in ("/",) if absolute else directories:
            readers = entries
            if not absolute and (anchors := directories[directory]) is not None:
                readers = [entry for entry in entries if any(not _apart(entry[0], anchor) for anchor in anchors)]
            if not readers:
                continue
            search = any(recursive for _, recursive in readers)
            for path in _path_forms(value, directory, resolve):
                rule = _path_rule(path, search=search)
                if rule:
                    return Refusal(rule, value, None if absolute else directory)
    return None


def _skill_address(name: str) -> bool:
    suffix = name.partition(":")[2]
    return "://" in name or (":" in suffix and "/" in suffix)


def _mcp_rule(tool: str, inputs: dict[str, object]) -> Refusal | None:
    if tool.startswith("mcp__"):
        server, separator, _ = tool.removeprefix("mcp__").partition("__")
        if not separator or not server or server not in MCP_SERVERS:
            return Refusal("mcp-server", server or None)
    elif "mcp" in tool.lower():
        carried = inputs.get("server")
        if not isinstance(carried, str) or not carried or carried not in MCP_SERVERS:
            return Refusal("mcp-server")
    elif tool in ("Skill", "skill"):
        name = inputs.get("skill" if tool == "Skill" else "id")
        if not isinstance(name, str) or not name:
            return Refusal("mcp-server")
        if _skill_address(name):
            return Refusal("mcp-server", mark=_SKILL_ADDRESS_MARK)
    return None


def judge(call: object, *, resolve: Callable[[str], str] = _resolve) -> Refusal | None:
    """Return a refusal for a parsed hook call, or None to defer to permissions."""

    try:
        if not isinstance(call, dict):
            return Refusal("unreadable")
        tool, cwd, inputs = call.get("tool_name"), call.get("cwd"), call.get("tool_input")
        if not isinstance(tool, str) or not isinstance(cwd, str) or not isinstance(inputs, dict):
            return Refusal("unreadable")
        if not tool or not posixpath.isabs(cwd) or "\0" in cwd:
            return Refusal("unreadable")
        refusal = _mcp_rule(tool, inputs)
        if refusal is not None:
            return refusal
        command = inputs.get("command")
        if isinstance(command, str):
            refusal = _command_rule(command, cwd, resolve)
            if refusal:
                return refusal
            refusal = _command_rule(command, cwd, resolve, read_quotes=True)
            if refusal:
                return refusal
            refusal = _command_rule(command, cwd, resolve, read_quotes=True, read_bash=True)
            if refusal or "mcp" not in tool.lower():
                return refusal
            # A listed server's call carrying a command meets the path rules in its other fields.
            inputs = {key: value for key, value in inputs.items() if key != "command"}
        return _file_rule(tool, inputs, cwd, resolve)
    except Exception:  # noqa: BLE001 - the hook must refuse any decision error.
        return Refusal("unreadable")


def decide(call: object, *, resolve: Callable[[str], str] = _resolve) -> str | None:
    """Return a refusal rule for a parsed hook call, or None to defer to permissions."""

    refusal = judge(call, resolve=resolve)
    return refusal.rule if refusal is not None else None


def _journal_id(value: object) -> str:
    if isinstance(value, str):
        return _SAFE_ID.sub("", value) or "unknown"
    return "unknown"


def _journal(call: object, rule: str) -> None:
    fields = call if isinstance(call, dict) else {}
    session = _journal_id(fields.get("session_id"))
    tool = _journal_id(fields.get("tool_name"))
    line = f"<13>{HOOK_IDENTIFIER}: session={session} tool={tool} rule={_journal_id(rule)}".encode("ascii")
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        sock.setblocking(False)
        if sock.sendto(line, SYSLOG_SOCKET) != len(line):
            raise OSError("incomplete journal line")


def _reject_json_constant(_value: str) -> None:
    raise ValueError("invalid JSON constant")


def _install_home_owner() -> int:
    return os.stat(INSTALL_HOME).st_uid


def _caller_name(uid: int) -> str:
    return pwd.getpwuid(uid).pw_name


def _process_groups() -> set[int]:
    return {os.getgid(), os.getegid(), *os.getgroups()}


def _database_groups(uid: int) -> set[int]:
    record = pwd.getpwuid(uid)
    return {record.pw_gid, *os.getgrouplist(record.pw_name, record.pw_gid)}


def _group_name(gid: int) -> str:
    return grp.getgrgid(gid).gr_name


def fenced_caller(
    uid: int, *, owner: Callable[[], int] = _install_home_owner,
    caller_name: Callable[[int], str] = _caller_name,
    process_groups: Callable[[], set[int]] = _process_groups,
    database_groups: Callable[[int], set[int]] = _database_groups,
    group_name: Callable[[int], str] = _group_name,
) -> bool:
    """Fence root, the install home's owner, the sessions' account, and callers
    holding a fenced group in the process or database. Fence unreadable cases too.
    """

    if uid == 0:
        return True
    try:
        if uid == owner():
            return True
    except OSError:
        # An install home that cannot be read never clears a caller.
        return True
    # The caller's own record is read, never the account's: the account database
    # raises KeyError alike for an absent name and a failed lookup, so only a
    # record read for this uid can clear it.
    try:
        if caller_name(uid) == SESSIONS_ACCOUNT:
            return True
    except (KeyError, OSError):
        return True
    try:
        groups = process_groups() | database_groups(uid)
        return any(group_name(gid) in FENCED_GROUPS for gid in groups)
    except (KeyError, OSError, OverflowError):
        return True


def _display(value: str) -> str:
    escaped = value.encode("unicode_escape").decode("ascii")
    mark = "..."
    return escaped if len(escaped) <= _DISPLAY_LIMIT else escaped[:_DISPLAY_LIMIT - len(mark)] + mark


def _refusal_clause(refusal: Refusal) -> str:
    if refusal.word is None:
        if refusal.directory is None:
            return ""
        return f" It searched the working directory {_display(refusal.directory)}."
    matched = f" It matched {_display(refusal.word)}"
    if refusal.directory is not None:
        matched += f", joined to {_display(refusal.directory)}"
    return matched + "."


def main() -> int:
    """Read one call and emit the hook protocol's exit status and refusal, if any."""

    call: object = None
    try:
        # The whole call is read before any exit, so the harness never writes to a closed pipe.
        text = sys.stdin.read()
        # Outside the three account checks, callers holding none of the four
        # groups pass before the hook parses their call.
        if not fenced_caller(os.getuid()):
            return 0
        call = json.loads(text, parse_constant=_reject_json_constant)
        refusal = judge(call)
    except Exception:  # noqa: BLE001 - the hook must refuse any input error.
        refusal = Refusal("unreadable")
    if refusal is None:
        return 0

    # A plain string key has built-in hashing and equality, so the lookup cannot raise.
    if type(refusal.rule) is not str or refusal.rule not in _REFUSALS:
        refusal = Refusal("unreadable")
    rule = refusal.rule
    journal_note = ""
    try:
        _journal(call, rule)
    except Exception:  # noqa: BLE001 - a journal failure leaves the refusal standing.
        journal_note = " The journal line was not written."
    clause = ""
    with suppress(Exception):
        clause = _refusal_clause(refusal)
    # Even a broken diagnostic stream must leave the tool blocked.
    with suppress(OSError, UnicodeError):
        fix = _MCP_FIX if rule == "mcp-server" else _FIX
        sentence = _REFUSALS[rule]
        if rule == "mcp-server" and refusal.mark == _SKILL_ADDRESS_MARK:
            sentence, fix = _SKILL_ADDRESS, _SKILL_ADDRESS_FIX
        print(f"{HOOK_IDENTIFIER} ({rule}): {sentence}{clause} {fix}{journal_note}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
