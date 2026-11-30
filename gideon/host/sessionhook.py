#!/usr/bin/python3 -I
"""Refuse a session's direct touch of users' data before a tool runs.

Rule             Refuses
---------------  -------------------------------------------------------------
data-path        Postgres, frontend uploads, backup and drill data, age identity
rendered-secret  Rendered environment files carrying secrets
secret           Fenced host secrets and their mounts in GIDEON containers
packet           The feedback packet's page, conventional home, and writer
container        Data-bearing container access and disclosure of secret env files
database-client  Clients aimed at production or drill Postgres
own-files        Shell access to the hook or policy, and file tools that can edit them
harness          Nested Claude sessions in minimal mode
unreadable       Unreadable calls and internal errors

The open secrets support by-file proofs against services that store no user text.
* engine_api_key authenticates a proof to the generator.
* embed_api_key authenticates a proof to the embedding server.
* rerank_2_api_key authenticates a proof to the reranker.
* gideon_api_key authenticates a proof to the GIDEON API.
* gideon_eval_password signs in as the evaluation identity.
* gideon_eval_api_key authenticates a proof as the evaluation identity.

The hook judges the calls of root and of the dev seat, the account owning the
install home; another project's account on a shared box passes at once. It
judges visible text and paths. It starts no child and reads no file
contents, including scripts named in a command. A person with root can change
the fence. A person's own ! command or @ mention is subject to the person's-read
rule. Codex has its own sandbox. Managed policy precedence, workflow agents,
and harness updates need verification in the running harness.
"""

import json
import os
import posixpath
import re
import shlex
import socket
import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import suppress
from dataclasses import dataclass
from fnmatch import fnmatchcase
from itertools import chain, takewhile
from typing import Final

# Host data roots and identity from backupset, render.services, and steps.site_dirs.
BACKUP_STAGING: Final = "/data/backup-staging"
DRILL_ROOT: Final = "/data/drill"
DATA_PATHS: Final = (
    "/data/fast/postgres", "/data/bulk/openwebui", BACKUP_STAGING, DRILL_ROOT,
    "/etc/gideon/backup_age_identity",
)
RENDERED_ROOT: Final = "/etc/gideon/rendered"
POSTGRES_SERVICE: Final = "postgres"
FRONTEND_SERVICE: Final = "open-webui"
DATA_SERVICES: Final = frozenset({POSTGRES_SERVICE, FRONTEND_SERVICE})
# The secret artifacts and their owners in render.owui, render.searxng, and render.egress.
RENDERED_SECRETS: Final = {
    f"{RENDERED_ROOT}/{FRONTEND_SERVICE}/env": (FRONTEND_SERVICE,),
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
    "postgres_corpus_password": "postgres_gideon_ro_metrics_password",
    "postgres_turn_corpus_password": "postgres_gideon_ro_turn_password",
}
_CI_PRODUCTION_SECRETS = frozenset(CI_SECRET_MOUNTS.values()) - OPEN_SECRETS
FENCED_SECRETS: Final = frozenset({
    "postgres_superuser_password", "postgres_openwebui_password", "postgres_gideon_password",
    "postgres_gideon_audit_password", "postgres_gideon_eval_password",
    "postgres_gideon_worker_password", *_CI_PRODUCTION_SECRETS, "webui_secret_key",
    "gideon_admin_password", "gideon_admin_api_key", "grafana_admin_password",
    "searxng_secret_key", "qdrant_api_key", "qdrant_read_only_api_key", "opensearch_password",
    "opensearch_transport_key", "opensearch_transport_cert", "opensearch_metrics_password",
    "opensearch_turn_password", "tls_key", "ldap_bind_password", "smtp_password", "proxy_auth",
    "backup_ssh_key", "backup_ssh_key.pub", "gh_runner_token",
})
CONTAINER_SECRETS_DIR: Final = "/run/secrets"

# improvement.packet owns the page name, month grammar, home, and command words.
PACKET_HOME: Final = "/root/candidates"
PACKET_PAGE: Final = "candidates-{month}.txt"
PACKET_MONTH: Final = r"[0-9]{4}-(?:0[1-9]|1[0-2])"
PACKET_COMMAND: Final = ("eval", "candidates")
_PACKET_NAME = re.escape(PACKET_PAGE).replace(r"\{month\}", PACKET_MONTH)
_PACKET_WORD = re.compile(rf"(?<![\w.+-]){_PACKET_NAME}(?![\w.+-])")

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
_CI_SERVICES = ("qdrant", "opensearch", "gideon-api", "gideon-worker")
_PROJECT_SERVICES = {
    PRODUCTION_PROJECT: DATA_SERVICES | SECRET_ENV_SERVICES | frozenset({
        *_CI_SERVICES, "caddy", "gideon-generator", "gideon-embed", "gideon-rerank-2",
        "prometheus", "grafana", "cadvisor", "postgres-exporter", "dcgm-exporter",
        "node-exporter", "blackbox-exporter",
    }),
    DRILL_PROJECT: DATA_SERVICES,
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
SYSLOG_SOCKET: Final = "/dev/log"
# The dev seat is the account owning the install home; the box's other accounts are not fenced.
INSTALL_HOME: Final = "/opt/gideon"

_SEARCH_TOOLS = frozenset({"Grep", "Glob"})
_READ_TOOLS = _SEARCH_TOOLS | {"Read"}
_PATH_FIELDS = frozenset({"file_path", "notebook_path", "path"})
_PATH_SUFFIXES = ("_path", "_paths", "_dir", "_file")
_PROSE_FIELDS = frozenset({
    "prompt", "content", "new_string", "old_string", "new_str", "old_str", "new_source",
    "description",
})
_ABSOLUTE_PATH = re.compile(r"(?<![\w./~+-])/[^\s'\"`;&|<>()=:,]*")
_HOME_PATH = re.compile(r"(?<![\w./~+-])~(?:root)?(/[^\s'\"`;&|<>()=:,]*)")
_GLOB = re.compile(r"[*?\[]")
_SHELL_SEPARATOR = re.compile(r"[;|&()`\n]+\Z")
# A word holding a blank or a shell separator may be an inner command, as sh -c's operand is.
_INNER_COMMAND = re.compile(r"[\s;|&()`]")
_INNER_DEPTH: Final = 4
_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*=")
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
_CONTAINER_ACCESS = frozenset({"exec", "cp", "attach", "export", "commit"})
_COMPOSE_ACCESS = frozenset({"exec", "cp", "run"})
_CONFIG_METADATA = frozenset({
    "--hash", "--services", "--images", "--volumes", "--profiles", "--quiet",
})
_PATH_OPTIONS = frozenset({"-C", "-f"})
_OPEN_SECRET_PATHS = frozenset(f"{SECRETS_DIR}/{name}" for name in OPEN_SECRETS)

_REFUSALS = {
    "data-path": "This call touches a path used to store or recover users' data.",
    "rendered-secret": "This call touches a rendered environment file carrying secrets.",
    "secret": "This call touches a fenced secret or secret mount.",
    "packet": "This call touches the feedback packet, which carries users' text.",
    "container": "This call accesses a protected container or its secret environment.",
    "database-client": "This call directs a database client to protected Postgres.",
    "own-files": "This call touches the files that enforce the session fence.",
    "harness": "This call starts a nested Claude session in minimal mode.",
    "unreadable": "The session hook could not read or judge this call.",
}
_FIX = (
    "Answer it as it stands, never re-spelled: this is a person's read, made by a CSA outside "
    "the session, who gives the session ids and counts. For GIDEON's own tables, use "
    "gideon tables read."
)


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
    if any(_glob_under(path, root, ancestor=search) for root in DATA_PATHS) or _glob_under(
        path, BACKUP_STAGING, family=True,
    ):
        return "data-path"
    if any(_glob_under(path, root, ancestor=search) for root in RENDERED_SECRETS):
        return "rendered-secret"
    if _glob_under(path, SECRETS_DIR, ancestor=search) and not _open_secret_file(path):
        return "secret"
    if _glob_under(path, PACKET_HOME, ancestor=search) or any(
        "candidates" in part for part in path.split("/") if _GLOB.search(part)
    ):
        return "packet"
    if _glob_under(path, MANAGED_SETTINGS_DIR) or _glob_under(path, HOOK_PROGRAM):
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
    if path.startswith(BACKUP_STAGING) or any(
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
    if (_under(path, PACKET_HOME) or (search and _under(PACKET_HOME, path))
            or any(re.fullmatch(_PACKET_NAME, part) for part in path.split("/"))):
        return "packet"
    if protect_hook and (_under(path, MANAGED_SETTINGS_DIR) or _under(path, HOOK_PROGRAM)):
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
) -> str | None:
    search = tool in _SEARCH_TOOLS
    paths = _field_paths(inputs)
    if search:
        root = inputs.get("path") or cwd
        pattern = inputs.get("pattern" if tool == "Glob" else "glob", "")
        if not isinstance(root, str) or not isinstance(pattern, str):
            raise ValueError("invalid search input")
        if "/" in pattern or _PACKET_WORD.search(pattern):
            # Resolve the static directory before the first wildcard as a search root.
            prefix = _GLOB.split(pattern, maxsplit=1)[0]
            if prefix != pattern:
                prefix = posixpath.dirname(prefix)
            for path in _path_forms(prefix, posixpath.join(cwd, root), resolve):
                rule = _path_rule(path, search=True, protect_hook=False)
                if rule:
                    return rule
        if not inputs.get("path"):
            paths = chain((root,), paths)

    for value in paths:
        for path in _path_forms(value, cwd, resolve):
            rule = _path_rule(path, search=search, protect_hook=tool not in _READ_TOOLS)
            if rule:
                return rule
    return None


def _segments(command: str) -> Iterator[list[str]]:
    lexer = shlex.shlex(command, posix=True, punctuation_chars="();|&<>`\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        words = list(lexer)
    except ValueError:
        # Keep the visible words when the command has an incomplete quote or escape.
        words = re.findall(r"[^\s'\"`;|&()<>]+|[;|&()`\n]+", command)
    segment: list[str] = []
    for word in words:
        if _SHELL_SEPARATOR.fullmatch(word):
            if segment:
                yield segment
                segment = []
        else:
            segment.append(word)
    if segment:
        yield segment


def _option(word: str, value_options: frozenset[str]) -> tuple[str, str | None]:
    key, equals, value = word.partition("=")
    if equals:
        return key, value
    if len(word) > 2 and not word.startswith("--") and word[:2] in value_options:
        return word[:2], word[2:]
    return word, None


def _leading_options(
    words: Sequence[str], value_options: frozenset[str],
) -> tuple[list[tuple[str, str]], Sequence[str]]:
    options: list[tuple[str, str]] = []
    index = 0
    while index < len(words) and words[index].startswith("-") and words[index] != "-":
        word = words[index]
        index += 1
        if word == "--":
            break
        key, value = _option(word, value_options)
        if value is None and key in value_options and index < len(words):
            value = words[index]
            index += 1
        options.append((key, value or ""))
    return options, words[index:]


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
                for key, value in self.options
                if key in _SHARING_OPTIONS and (value.startswith("container:") or key == "--volumes-from")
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
            for key, value in self.options:
                if key in _SHARING_OPTIONS and value in NETWORK_NAMES:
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
            options, operands = _leading_options(tail[1:], _TARGET_OPTIONS | _SHARING_OPTIONS)
            return _DockerCall(compose, verb, project, options, operands, documents, alternates)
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
        return CI_SECRET_MOUNTS.get(mount, mount).split("/", 1)[0] in _CI_PRODUCTION_SECRETS
    return mount not in OPEN_SECRETS


def _container_rule(docker: _DockerCall, words: Sequence[str]) -> str | None:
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
        return "container"
    for project, service in docker.targets():
        if project is None:
            continue
        if project in COMPOSE_FILES and any(
            _mount_fenced(form, project)
            for word in words for expanded in _braces(word) for path in _ABSOLUTE_PATH.findall(expanded)
            for form in (path, _normal(path))
        ):
            return "secret"
        if project not in _PROTECTED_PROJECTS:
            continue
        access = _COMPOSE_ACCESS if docker.compose else _CONTAINER_ACCESS | {"run", "create"}
        if (docker.verb in access and service in DATA_SERVICES) or (
            docker.verb == "inspect" and service in SECRET_ENV_SERVICES
        ):
            return "container"
    if (docker.compose and docker.verb == "config"
            and any(project in _PROTECTED_PROJECTS for project in docker.projects())
            and not any(key in _CONFIG_METADATA for key, _ in docker.options)):
        return "container"
    return None


def _database_rule(words: Sequence[str], docker: _DockerCall | None) -> str | None:
    tokens = set(_WORD.findall(" ".join(words)))
    if not tokens & DATABASE_CLIENTS:
        return None
    tokens.update(word[2:] for word in tokens.copy() if word.startswith(("-d", "-h")))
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


def _search_operands(tool: str, words: Sequence[str]) -> list[str] | None:
    """The path operands after a search tool's pattern, or None when they cannot be established."""

    if any(_REDIRECTION.fullmatch(word) for word in words):
        return None
    flags = _GREP_FLAGS if tool in _GREP_TOOLS else _OTHER_FLAGS
    values = _RG_VALUE_OPTIONS if tool == "rg" else _SEARCH_VALUE_OPTIONS
    operands: list[str] = []
    # A pattern given by option, or ripgrep's file listing, leaves every operand a path.
    pattern_given = False
    remaining = iter(words)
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
                return None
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
                    return None
            continue
        operands.append(word)
    return operands if pattern_given else operands[1:]


def _recursive_reader(words: Sequence[str]) -> tuple[bool, bool]:
    """Whether a segment's reader descends below a directory, and whether it searches the working one."""

    for index, word in enumerate(words):
        tool = posixpath.basename(word)
        if tool not in _RECURSIVE_TOOLS:
            continue
        rest = words[index + 1:]
        if tool in _GREP_TOOLS:
            # grep reads a named file alone unless told to recurse, and then searches the working directory.
            recursive = any(
                option in {"--recursive", "--dereference-recursive"}
                or option.startswith("--directories=r") or re.fullmatch(r"-[A-Za-z]*[rR][A-Za-z]*", option)
                or (option in {"-d", "--directories"} and value.startswith("r"))
                for option, value in zip(rest, [*rest[1:], ""], strict=True)
            )
            return recursive, recursive and not _search_operands(tool, rest)
        if tool in _IMPLICIT_SEARCHERS:
            return True, not _search_operands(tool, rest)
        if tool == "find":
            return True, not rest or rest[0].startswith(("-", "(", "!"))
        return True, False
    return False, False


def _uncommented(command: str) -> str:
    """The command with its continuations joined and its shell comments removed."""

    return _shell_scan(command, drop_comments=True)


def _joined(command: str) -> str:
    """The command with the backslash-newlines the shell removes removed, its comments kept."""

    return _shell_scan(command, drop_comments=False)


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


def _implicit_search_roots(command: str, cwd: str) -> list[str]:
    """The working directories a recursive reader searches when it names no path.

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
    roots: list[str] = []
    for segments in readings:
        here = cwd
        for words in segments:
            if words[0] == "cd":
                _, operands = _leading_options(words[1:], frozenset())
                if operands and operands[0] != "-":
                    here = posixpath.join(here, operands[0])
            if _recursive_reader(words)[1]:
                roots.append(here)
    return roots


def _command_rule(
    command: str, cwd: str, resolve: Callable[[str], str], *, depth: int = 0,
    prior: Sequence[str] = (), scope: _DockerCall | None = None, joined: bool = False,
) -> str | None:
    """Judge command text; an inner command takes the outer assignments and exec scope."""

    if "\0" in command:
        raise ValueError("invalid command")
    if not joined and "\\\n" in command:
        # The shell removes a backslash-newline before reading words, except inside a comment or
        # single quotes; both the scan's joining and a plain one are judged, either refusing.
        for form in dict.fromkeys((_joined(command), command.replace("\\\n", ""))):
            rule = _command_rule(
                form, cwd, resolve, depth=depth, prior=prior, scope=scope, joined=True,
            )
            if rule:
                return rule
        return None
    # Under sudo a tilde can be root's home, so a home path is judged as root's too.
    homes = ("/root" + rest for rest in _HOME_PATH.findall(command))
    for path in chain(_ABSOLUTE_PATH.findall(command), homes):
        rule = _path_rule(_normal(path))
        if rule:
            return rule
    if _PACKET_WORD.search(command):
        return "packet"

    directories = {cwd: None}
    # Each possible path, and whether a recursive reader takes it, so an ancestor refuses too.
    possible_paths = dict.fromkeys(_implicit_search_roots(command, cwd), True)
    assignments = list(prior)
    minimal_mode = "CLAUDE_CODE_SIMPLE" in _assigned(assignments)
    for words in _segments(command):
        recursive, _ = _recursive_reader(words)
        for word in words:
            _, value = _option(word, _PATH_OPTIONS)
            path = (value or "") if word.startswith("-") else word
            if path and not path.startswith("-"):
                # A quoted inner command, such as sh -c's, is read word by word too.
                for candidate in (path, *path.split(), *_ABSOLUTE_PATH.findall(path)):
                    possible_paths[candidate] = possible_paths.get(candidate, False) or recursive
                for absolute in _ABSOLUTE_PATH.findall(path):
                    # An open key is a file and cannot anchor a relative operand.
                    if not any(map(_open_secret_file, _path_forms(absolute, cwd, resolve))):
                        directories[absolute] = None
        if words[0] == "cd":
            _, operands = _leading_options(words[1:], frozenset())
            if operands and operands[0] != "-":
                cwd = posixpath.join(cwd, operands[0])
                directories[cwd] = None

        docker = _docker_call(words, cwd, resolve, assignments)
        if docker:
            rule = _container_rule(docker, words)
            if rule:
                return rule
        nests = depth < _INNER_DEPTH
        # An inner command that runs its own docker call is judged inside it, where its exec target
        # is known; any other quoted word, a connection string among them, stays with its client.
        outer = [word for word in words if not (nests and _runs_docker(word))]
        rule = _database_rule(outer, docker or scope)
        if rule:
            return rule
        if nests:
            inner_scope = docker if docker and docker.verb == "exec" else scope
            # A prefixed assignment, as in NAME=value sh -c '…', reaches the inner command.
            inner_prior = [*assignments, *(word for word in words if _ASSIGNMENT.match(word))]
            for word in words:
                if _INNER_COMMAND.search(word):
                    rule = _command_rule(
                        word, cwd, resolve, depth=depth + 1, prior=inner_prior, scope=inner_scope,
                    )
                    if rule:
                        return rule
        if any(pair == PACKET_COMMAND for pair in zip(words, words[1:], strict=False)):
            return "packet"
        # An exported or prefixed assignment holds for the later segments too.
        assignments.extend(word for word in words if _ASSIGNMENT.match(word))
        minimal_mode |= "CLAUDE_CODE_SIMPLE" in _assigned(words)
        if any(posixpath.basename(word) == "claude" for word in words) and (
            minimal_mode or "--bare" in words
        ):
            return "harness"

    for value, search in possible_paths.items():
        for directory in ("/",) if value.startswith("/") else directories:
            for path in _path_forms(value, directory, resolve):
                rule = _path_rule(path, search=search)
                if rule:
                    return rule
    return None


def decide(call: object, *, resolve: Callable[[str], str] = _resolve) -> str | None:
    """Return a refusal rule for a parsed hook call, or None to defer to permissions."""

    try:
        if not isinstance(call, dict):
            return "unreadable"
        tool, cwd, inputs = call.get("tool_name"), call.get("cwd"), call.get("tool_input")
        if not isinstance(tool, str) or not isinstance(cwd, str) or not isinstance(inputs, dict):
            return "unreadable"
        if not tool or not posixpath.isabs(cwd) or "\0" in cwd:
            return "unreadable"
        command = inputs.get("command")
        if isinstance(command, str):
            return _command_rule(command, cwd, resolve)
        return _file_rule(tool, inputs, cwd, resolve)
    except Exception:  # noqa: BLE001 - the hook must refuse any decision error.
        return "unreadable"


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


def fenced_caller(uid: int, *, owner: Callable[[], int] = _install_home_owner) -> bool:
    """Root and the dev seat are fenced; another project's account sharing the box is not."""

    if uid == 0:
        return True
    try:
        return uid == owner()
    except OSError:
        # An install home that cannot be read never clears a caller.
        return True


def main() -> int:
    """Read one call and emit the hook protocol's exit status and refusal, if any."""

    call: object = None
    try:
        # The whole call is read before any exit, so the harness never writes to a closed pipe.
        text = sys.stdin.read()
        if not fenced_caller(os.getuid()):
            return 0
        call = json.loads(text, parse_constant=_reject_json_constant)
        rule = decide(call)
    except Exception:  # noqa: BLE001 - the hook must refuse any input error.
        rule = "unreadable"
    if rule is None:
        return 0

    journal_note = ""
    try:
        _journal(call, rule)
    except Exception:  # noqa: BLE001 - a journal failure leaves the refusal standing.
        journal_note = " The journal line was not written."
    # Even a broken diagnostic stream must leave the tool blocked.
    with suppress(OSError, UnicodeError):
        print(f"{HOOK_IDENTIFIER} ({rule}): {_REFUSALS[rule]} {_FIX}{journal_note}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
