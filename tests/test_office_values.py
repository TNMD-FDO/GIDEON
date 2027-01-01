"""This tripwire names no office value and derives its public-suffix set from
the allowlist.
"""

from __future__ import annotations

import io
import ipaddress
import re
import tempfile
import tokenize
import unittest
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import cast
from unittest.mock import patch

from gideon.evaluation.discovery_marks import TRANSCRIPTIONS_PATH
from gideon.evaluation.evalset import SET_ROOT
from gideon.host.corpus.sources import SOURCES
from gideon.host.egress import load_egress_allowlist
from gideon.host.images import LIBVIRT_BRIDGE_CIDR
from gideon.host.site import FIELD_REGISTRY
from tools.exportboundary import absent_from_export

ROOT = Path(__file__).resolve().parent.parent
_SKILLS_NOTICE = Path(".claude/skills/NOTICE-mattpocock-skills.md")
_SKILL_DIRECTORIES_HEADING = "## Skill directories"
_SKILL_BULLET = re.compile(r"- `([^/\\`\s]+)`")
_DEFAULT_EGRESS = ROOT / "config" / "egress.yaml"
_SKIP_NAMES = frozenset(
    {".git", ".venv", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
)
# The registry marker is the one home for the tripwire's site-key vocabulary.
_SITE_KEYS = frozenset(
    spec.path.rsplit(".", 1)[-1]
    for spec in FIELD_REGISTRY
    if spec.office_value
)
_PRIVATE_SUFFIXES = frozenset(
    {"local", "lan", "corp", "home", "intranet", "private", "pvt", "ad"}
)
_RESERVED_LABELS = frozenset({"example", "test", "invalid", "localhost", "internal"})
# A workflow's expression over the Actions event context is dotted syntax, never
# a hostname; the exemption holds under .github/workflows/ alone.
_ACTIONS_EVENT_CONTEXT = "github.event."
# Registrable domains the tree cites beyond the egress allowlist's hosts: the
# documentation hosts of the research notes, the ADRs, the licences, the
# workflows, and the runbooks. A host the product or its tooling reaches lives
# in config/egress.yaml and is seeded from there, never restated here; a name
# invented for a test or an example is a reserved documentation name, never an
# entry. The public-suffix set is derived from these entries and the seed, so an
# entry whose final label is new judges every dotted name ending in it, a
# logger's among them: a host under a new final label is cited by an address
# under a curated domain where one serves the same page.
_CURATED_ALLOWLIST: tuple[str, ...] = (
    "7-zip.org",
    "aals.org",
    "aclanthology.org",
    "age-encryption.org",
    "agendasuite.org",
    "agentskills.io",
    "alibabacloud.com",
    "aliyuncs.com",
    "amazonaws.com",
    "amd.com",
    "american.edu",
    "anthropic.com",
    "apache.org",
    "apple.com",
    "archives.gov",
    "archlinux.org",
    "armisteadinvestigators.org",
    "army.mil",
    "artificialanalysis.ai",
    "artificiallawyer.com",
    "arxiv.org",
    "aws.com",
    "belkasoft.com",
    "berkeley.edu",
    "bing.com",
    "bixense.com",
    "box.com",
    "brave.com",
    "buildkite.com",
    "caddyserver.com",
    "casebriefly.com",
    "cdia.org",
    "cellebrite.com",
    "census.gov",
    "ceros.com",
    "chatgpt.com",
    "civicweb.net",
    "claude.ai",
    "claude.com",
    "clig.dev",
    "clio.com",
    "codeberg.org",
    "columbia.edu",
    "containerd.io",
    "coreweave.com",
    "cornell.edu",
    "costbench.com",
    "counciloncj.org",
    "courtlistener.com",
    "courtrules.net",
    "crates.io",
    "crusoe.ai",
    "cuny.edu",
    "curl.se",
    "damiencharlotin.com",
    "data.gov",
    "defuse.ca",
    "dfir.science",
    "dhs.gov",
    "digital.gov",
    "digitalcorpora.org",
    "dingduff.com",
    "doi.org",
    "ecma-international.org",
    "ediscovery.co",
    "edrm.net",
    "everlaw.com",
    "everycrsreport.com",
    "fbi.gov",
    "fd.org",
    "fda.gov",
    "federalregister.gov",
    "fedramp.gov",
    "fedscoop.com",
    "five-ten-sg.com",
    "fjc.gov",
    "floridabar.org",
    "force-color.org",
    "forensicfocus.com",
    "free.law",
    "freedesktop.org",
    "gcr.io",
    "gemma.ai",
    "github.blog",
    "globenewswire.com",
    "gnu.org",
    "go.dev",
    "golang.org",
    "google.com",
    "google.dev",
    "googleapis.com",
    "googlesource.com",
    "gov.uk",
    "govtech.com",
    "grafana.com",
    "grafana.org",
    "gravatar.com",
    "greenend.org.uk",
    "gsa.gov",
    "gsaadvantage.gov",
    "gstatic.com",
    "harvey.ai",
    "hashicorp.com",
    "healthchecks.io",
    "ibm.com",
    "ich.org",
    "idaho.gov",
    "intel.com",
    "ipro.com",
    "json-schema.org",
    "jsdelivr.net",
    "justice.gov",
    "kalink0.github.io",
    "kernel.org",
    "lambda.ai",
    "launchpad.net",
    "legalbenchmarks.ai",
    "legaltechnologist.co.uk",
    "legaltechnology.com",
    "lexisnexis.co.uk",
    "lexisnexis.com",
    "libarchive.org",
    "libreoffice.org",
    "linkedin.com",
    "loc.gov",
    "louisville.edu",
    "magnetforensics.com",
    "manualslib.com",
    "manualzz.com",
    "medium.com",
    "miami.edu",
    "microsoft.com",
    "mindee.com",
    "mitchellhamline.edu",
    "mobiledfir.com",
    "modelscope.ai",
    "modelscope.cn",
    "mojeek.com",
    "msab.com",
    "naag.org",
    "nacdl.org",
    "nala.org",
    "nature.com",
    "ndia.net",
    "nebius.com",
    "nist.gov",
    "nlada.org",
    "nngroup.com",
    "no-color.org",
    "northwestern.edu",
    "npmjs.org",
    "nuetzlich.net",
    "nuix.com",
    "nvidia.github.io",
    "ny.gov",
    "oclc.org",
    "ontariocourts.ca",
    "openai.com",
    "opencode.ai",
    "openmdw.ai",
    "openoffice.org",
    "openrouter.ai",
    "opensearch.org",
    "openssh.com",
    "openwebui.com",
    "openxmlformats.org",
    "openxps.org",
    "oxygenforensics.com",
    "paddlepaddle.org.cn",
    "perplexity.ai",
    "pkg.dev",
    "pkware.cachefly.net",
    "plainlanguage.gov",
    "playwright.dev",
    "prnewswire.com",
    "prometheus.io",
    "prosemirror.net",
    "protomaps.com",
    "psycopg.org",
    "purl.org",
    "pypa.io",
    "pypi.org",
    "python.org",
    "pytorch.org",
    "quay.io",
    "qdrant.io",
    "qdrant.tech",
    "qut.edu.au",
    "qwant.com",
    "rclone.org",
    "readthedocs.io",
    "reason.com",
    "redhat.com",
    "relativity.com",
    "relx.com",
    "rensselaercounty.org",
    "resource.org",
    "revealdata.com",
    "rfc-editor.org",
    "runpod.io",
    "sam.gov",
    "sched.com",
    "searxng.org",
    "sec.gov",
    "sil.org",
    "socket.io",
    "sourceforge.io",
    "spellbook.com",
    "sqlalchemy.org",
    "sqlite.org",
    "ssa.gov",
    "ssrn.com",
    "stanford.edu",
    "startpage.com",
    "state.gov",
    "swebench.com",
    "tbench.ai",
    "texas.gov",
    "textualize.io",
    "thebinaryhick.blog",
    "therecord.media",
    "thinkingmachines.ai",
    "thomsonreuters.ca",
    "thomsonreuters.co.uk",
    "thomsonreuters.com",
    "thomsonreuters.com.au",
    "ucsf.edu",
    "uga.edu",
    "unicode.org",
    "untdallas.edu",
    "utexas.edu",
    "vals.ai",
    "veritas.com",
    "visualstudio.com",
    "vlex.com",
    "vllm.ai",
    "w3.org",
    "w3c.github.io",
    "westlaw.com",
    "whatwg.org",
    "whistic.com",
    "wiley.com",
    "wustl.edu",
    "yaml.org",
    "ymaws.com",
    "youtube.com",
)
# The export tree holds about five hundred files; a glob
# mistake that walked one directory would fall under this floor.
MINIMUM_SCANNED_FILES: int = 400


def _ipv4(octets: tuple[int, int, int, int], prefix: int | None = None) -> str:
    value = ".".join(str(octet) for octet in octets)
    return f"{value}/{prefix}" if prefix is not None else value


def _network(octets: tuple[int, int, int, int], prefix: int) -> ipaddress.IPv4Network:
    return cast(ipaddress.IPv4Network, ipaddress.ip_network(_ipv4(octets, prefix)))


_RFC1918_NETWORKS = (
    _network((10, 0, 0, 0), 8),
    _network((172, 16, 0, 0), 12),
    _network((192, 168, 0, 0), 16),
)
_RFC1918_RANGES = frozenset(str(network) for network in _RFC1918_NETWORKS)
_LIBVIRT_NETWORK = ipaddress.ip_network(LIBVIRT_BRIDGE_CIDR)
_DOCKER_NETWORKS = tuple(_network((172, second, 0, 0), 16) for second in range(17, 32))
_IPV4 = re.compile(r"(?<![0-9])(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?:/[0-9]{1,2})?(?![0-9])")
_DOTTED_TOKEN = re.compile(r"[A-Za-z0-9_]+(?:[A-Za-z0-9_-]*[A-Za-z0-9_])?(?:\.[A-Za-z0-9_]+(?:[A-Za-z0-9_-]*[A-Za-z0-9_])?)+")
_DN = re.compile(
    r"(?i)\b(?:dc\s*=\s*[A-Za-z0-9-]+)(?:\s*,\s*dc\s*=\s*[A-Za-z0-9-]+)+"
)
_HTTP_ACCESS_LOG = re.compile(r'"[A-Z]+ [^"]+ HTTP/[0-9]\.[0-9]"')
_PLACEHOLDER = re.compile(
    r"<(?:[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*(?:\[[0-9]+\])?"
    r"|address in (?:lan_cidrs|https_only_cidrs|ssh_only_cidrs)\[[0-9]+\]|redacted)>"
)
_SSH_TARGET = re.compile(r"(?:^|\s)ssh(?:\s+-\S+(?:\s+\S+)?)*\s+$", re.IGNORECASE)
# The token kinds that carry a Python source's text: plain strings, comments,
# and — since the tokenizer split f-strings (Python 3.12) and t-strings (3.14)
# into parts — the middle parts of those, which hold the literal text.
_LITERAL_TOKEN_TYPES: frozenset[int] = frozenset(
    kind
    for kind in (
        tokenize.STRING,
        tokenize.COMMENT,
        getattr(tokenize, "FSTRING_MIDDLE", None),
        getattr(tokenize, "TSTRING_MIDDLE", None),
    )
    if kind is not None
)


@dataclass(frozen=True, slots=True)
class _Finding:
    path: Path
    line: int
    what: str
    fix: str

    def render(self) -> str:
        return f"{self.path}:{self.line}: {self.what}. Fix: {self.fix}"


def _skill_directories(root: Path) -> frozenset[Path]:
    notice = root / _SKILLS_NOTICE
    if not notice.is_file():
        if absent_from_export(_SKILLS_NOTICE, ROOT):
            return frozenset()
        notice = ROOT / _SKILLS_NOTICE
    lines = notice.read_text(encoding="utf-8").splitlines()
    if _SKILL_DIRECTORIES_HEADING not in lines:
        return frozenset()
    bullets = lines[lines.index(_SKILL_DIRECTORIES_HEADING) + 1 :]
    return frozenset(
        root / _SKILLS_NOTICE.parent / match[1]
        for line in bullets
        if (match := _SKILL_BULLET.fullmatch(line)) is not None
        and match[1] not in {".", ".."}
    )


# A built presentation, an iteration folder's HTML, pptx, and PDFs under the memo tree
# the export omits, is a render of the slide source beside it, which is scanned; its
# bulk is base64 on a few lines that the hostname scan reads at microseconds a
# character. The outputs are untracked, but a local build leaves them in the tree, so
# the walk skips them by shape.
_PRESENTATIONS = ("docs", "6-memo", "presentations")
_BUILT_DECK_SUFFIXES = frozenset({".html", ".pptx", ".pdf"})


def _is_built_deck(relative: Path) -> bool:
    parts = relative.parts
    return (
        len(parts) == 5
        and parts[:3] == _PRESENTATIONS
        and relative.suffix.lower() in _BUILT_DECK_SUFFIXES
    )


# A captured source's page is a third party's bytes pinned by digest: the release
# maintainer's saved copy under corpus/captures/ and the cut's committed copy beside
# its lockfile. Its own links name public domains no edit may change, so the public
# domain rule is waived there; every office-value rule still reads it.
_CAPTURED_PAGES = frozenset(
    f"{source.name}.{source.captured_file}" for source in SOURCES if source.captured
)


# The discovery transcriptions are third parties' pages copied word for word, checked
# by a person, and pinned by digest; the export omits them. A page's printed web or mail
# domain is its author's, so the public domain rule is waived there as for a captured
# page; every office-value rule still reads it.
_TRANSCRIBED_PAGES = SET_ROOT / TRANSCRIPTIONS_PATH


def _is_captured_page(relative: Path) -> bool:
    parts = relative.parts
    if relative == _TRANSCRIBED_PAGES:
        return True
    if parts[:2] == ("corpus", "captures"):
        return len(parts) == 3
    return len(parts) == 4 and parts[:2] == ("corpus", "lockfiles") and parts[3] in _CAPTURED_PAGES


def _walk(root: Path) -> Iterator[Path]:
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        relative_parts = path.relative_to(root).parts
        if any(part in _SKIP_NAMES for part in relative_parts):
            continue
        if _is_built_deck(path.relative_to(root)):
            continue
        if ".claude" in relative_parts:
            marker = relative_parts.index(".claude")
            if len(relative_parts) > marker + 1 and relative_parts[marker + 1] == "worktrees":
                continue
            # A skill's Codex run logs under its state directory are gitignored.
            if (
                len(relative_parts) > marker + 4
                and relative_parts[marker + 1] == "skills"
                and relative_parts[marker + 3] == "state"
            ):
                continue
        yield path


def _registrable(host: str) -> str:
    parsed = ipaddress.ip_address(host) if _is_ip(host) else None
    if parsed is not None:
        return host
    labels = host.lower().rstrip(".").split(".")
    return ".".join(labels[-2:]) if len(labels) >= 2 else host.lower()


def _is_ip(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return False
    return True


def _egress_allowlist(root: Path) -> tuple[frozenset[str], tuple[str, ...]]:
    egress_path = root / "config" / "egress.yaml"
    if not egress_path.is_file():
        egress_path = _DEFAULT_EGRESS
    result = load_egress_allowlist(egress_path)
    if not result.ok or result.allowlist is None:
        raise AssertionError(result.errors)
    allowlist = set(_CURATED_ALLOWLIST)
    hosts: list[str] = []
    for group in result.allowlist.groups:
        for item in group.hosts:
            hosts.append(item.host)
            allowlist.add(_registrable(item.host))
    return frozenset(allowlist), tuple(hosts)


def _public_suffixes(allowlist: Iterable[str]) -> frozenset[str]:
    return frozenset(entry.rsplit(".", 1)[-1].lower() for entry in allowlist if "." in entry)


def _is_reserved(labels: list[str]) -> bool:
    lowered = [label.lower() for label in labels]
    return (
        "example" in lowered
        or any(label in _RESERVED_LABELS for label in lowered[-1:])
        or tuple(lowered[-2:]) == ("home", "arpa")
    )


def _is_hostname_position(line: str, start: int, *, forced: bool) -> bool:
    if forced:
        return True
    before = line[:start]
    if before.endswith("://"):
        return True
    if before.endswith("@"):
        if len(before) <= 1 or not (before[-2].isalnum() or before[-2] in "_-"):
            return False
        candidate = _DOTTED_TOKEN.match(line[start:])
        labels = candidate.group(0).split(".") if candidate is not None else []
        return not (
            len(labels) == 2
            and re.fullmatch(r"[0-9]+(?:-[0-9]+)*", labels[0])
            and labels[1].lower() in {"zip", "json"}
        )
    return _SSH_TARGET.search(before) is not None


def _in_placeholder(text: str, start: int) -> bool:
    return any(match.start() <= start < match.end() for match in _PLACEHOLDER.finditer(text))


def _candidate_boundary(text: str, start: int) -> bool:
    if start and (text[start - 1].isalnum() or text[start - 1] in "_-."):
        return False
    return not (
        start
        and text[start - 1] == "/"
        and text[max(0, start - 3) : start] != "://"
    )


def _docker_access_log(line: str, value: str) -> bool:
    return re.search(rf"{re.escape(value)}:[0-9]+\b", line) is not None and _HTTP_ACCESS_LOG.search(line) is not None


def _range_definition_allowed(
    path: Path, line: str, *, markdown_prose: bool
) -> bool:
    return (
        path.suffix.lower() in {".md", ".markdown"}
        and markdown_prose
        and re.search(r"\b(?:lan_cidrs|https_only_cidrs|ssh_only_cidrs)\s*:", line, re.IGNORECASE) is None
    )


def _address_findings(
    path: Path,
    line_number: int,
    line: str,
    *,
    markdown_prose: bool,
) -> list[_Finding]:
    findings: list[_Finding] = []
    for match in _IPV4.finditer(line):
        value = match.group(0)
        address_text, _, prefix_text = value.partition("/")
        try:
            address = ipaddress.ip_address(address_text)
        except ValueError:
            continue
        network = next(
            (private for private in _RFC1918_NETWORKS if address in private), None
        )
        if network is None:
            continue
        if value in _RFC1918_RANGES and _range_definition_allowed(
            path, line, markdown_prose=markdown_prose
        ):
            continue
        if address in _LIBVIRT_NETWORK:
            continue
        if any(address in docker for docker in _DOCKER_NETWORKS) and _docker_access_log(
            line, address_text
        ):
            continue
        suffix = f"/{prefix_text}" if prefix_text else ""
        findings.append(
            _Finding(
                path,
                line_number,
                f"RFC 1918 address {address_text}{suffix}",
                "replace it with an RFC 5737 network or the site key's placeholder",
            )
        )
    return findings


def _hostname_finding(
    path: Path,
    line_number: int,
    token: str,
    *,
    hostname_position: bool,
    allowlist: frozenset[str],
    public_suffixes: frozenset[str],
    third_party: bool = False,
    upstream_text: bool = False,
) -> _Finding | None:
    labels = token.rstrip(".").lower().split(".")
    if len(labels) < 2 or all(label.isdigit() for label in labels):
        return None
    final = labels[-1]
    reserved = _is_reserved(labels)
    allowed = any(token.lower().rstrip(".") == item or token.lower().endswith("." + item) for item in allowlist)
    if reserved:
        return None
    if final in _PRIVATE_SUFFIXES:
        return _Finding(
            path,
            line_number,
            f"hostname {token} uses a private-use suffix",
            "replace it with a documentation value — RFC 2606 — or the site key's placeholder",
        )
    if allowed or third_party:
        return None
    if final in public_suffixes:
        # Prose taken from an upstream can name public hosts outside the allowlist.
        if upstream_text:
            return None
        return _Finding(
            path,
            line_number,
            f"hostname {token} uses an unallowlisted public domain",
            "replace it with a documentation value, or add its registrable domain to the allowlist in this test",
        )
    if hostname_position:
        return _Finding(
            path,
            line_number,
            f"hostname {token} appears in a hostname position",
            "replace it with a documentation value or the site key's placeholder",
        )
    return None


def _actions_expression(path: Path, token: str) -> bool:
    return token.startswith(_ACTIONS_EVENT_CONTEXT) and path.parts[-3:-1] == (
        ".github",
        "workflows",
    )


def _hostname_findings(
    path: Path,
    line_number: int,
    line: str,
    *,
    forced: bool,
    allowlist: frozenset[str],
    public_suffixes: frozenset[str],
    third_party: bool = False,
    upstream_text: bool = False,
) -> list[_Finding]:
    findings: list[_Finding] = []
    for match in _DOTTED_TOKEN.finditer(line):
        token = match.group(0)
        if _actions_expression(path, token):
            continue
        if _in_placeholder(line, match.start()):
            continue
        if not _candidate_boundary(line, match.start()):
            continue
        if len(token.split(".")) == 4 and all(part.isdigit() for part in token.split(".")):
            continue
        finding = _hostname_finding(
            path,
            line_number,
            token,
            hostname_position=_is_hostname_position(line, match.start(), forced=forced),
            allowlist=allowlist,
            public_suffixes=public_suffixes,
            third_party=third_party,
            upstream_text=upstream_text,
        )
        if finding is not None:
            findings.append(finding)
    return findings


def _dn_findings(path: Path, line_number: int, line: str) -> list[_Finding]:
    findings: list[_Finding] = []
    for match in _DN.finditer(line):
        labels = [part.split("=", 1)[1].strip() for part in re.split(r"\s*,\s*", match.group(0))]
        if _is_reserved(labels):
            continue
        findings.append(
            _Finding(
                path,
                line_number,
                f"distinguished name {match.group(0)} is outside a documentation domain",
                "replace it with a documentation domain's chain or <auth.ldap.search_base>",
            )
        )
    return findings


def _yaml_site_key(line: str) -> bool:
    content = line.split("#", 1)[0].strip()
    if ":" not in content:
        return False
    key = content.split(":", 1)[0].strip()
    return key in _SITE_KEYS


def _markdown_prose(lines: list[str], path: Path) -> list[bool]:
    if path.suffix.lower() not in {".md", ".markdown"}:
        return [False] * len(lines)
    fenced = False
    prose: list[bool] = []
    for line in lines:
        marker = line.lstrip().startswith(("```", "~~~"))
        if marker:
            prose.append(False)
            fenced = not fenced
        else:
            prose.append(not fenced)
    return prose


def _text_findings(
    path: Path,
    text: str,
    *,
    allowlist: frozenset[str],
    public_suffixes: frozenset[str],
    third_party: bool = False,
    upstream_text: bool = False,
) -> list[_Finding]:
    findings: list[_Finding] = []
    if path.suffix.lower() == ".py":
        try:
            tokens = tokenize.generate_tokens(io.StringIO(text).readline)
            for token in tokens:
                if token.type not in _LITERAL_TOKEN_TYPES:
                    continue
                for offset, fragment in enumerate(token.string.splitlines() or [token.string]):
                    line_number = token.start[0] + offset
                    findings.extend(
                        _address_findings(path, line_number, fragment, markdown_prose=False)
                    )
                    findings.extend(
                        _hostname_findings(
                            path,
                            line_number,
                            fragment,
                            forced=False,
                            allowlist=allowlist,
                            public_suffixes=public_suffixes,
                            upstream_text=upstream_text,
                        )
                    )
                    findings.extend(_dn_findings(path, line_number, fragment))
        except (IndentationError, tokenize.TokenError):
            pass
        return findings

    lines = text.splitlines()
    prose = _markdown_prose(lines, path)
    for line_number, line in enumerate(lines, start=1):
        findings.extend(
            _address_findings(path, line_number, line, markdown_prose=prose[line_number - 1])
        )
        findings.extend(
            _hostname_findings(
                path,
                line_number,
                line,
                forced=_yaml_site_key(line) if path.suffix.lower() in {".yaml", ".yml"} else False,
                allowlist=allowlist,
                public_suffixes=public_suffixes,
                third_party=third_party,
                upstream_text=upstream_text,
            )
        )
        findings.extend(_dn_findings(path, line_number, line))
    return findings


def _twin_finding(root: Path) -> _Finding | None:
    config = root / "config" / "site.example.yaml"
    twin = root / ".scratch" / "greenfield-spec" / "assets" / "23-site-example.yaml"
    if not config.is_file() or not twin.is_file() or config.read_bytes() == twin.read_bytes():
        return None
    return _Finding(
        twin,
        1,
        "example site twin differs from the maintained config",
        "write config/site.example.yaml over the twin",
    )


def findings(root: Path) -> list[str]:
    """Return one rendered office-value finding for each violating line."""

    allowlist, _ = _egress_allowlist(root)
    public_suffixes = _public_suffixes(allowlist)
    skill_directories = _skill_directories(root)
    rendered: list[_Finding] = []
    for path in _walk(root):
        try:
            text = path.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            continue
        rendered.extend(
            _text_findings(
                path,
                text,
                allowlist=allowlist,
                public_suffixes=public_suffixes,
                third_party=_is_captured_page(path.relative_to(root)),
                upstream_text=any(parent in skill_directories for parent in path.parents),
            )
        )
    twin = _twin_finding(root)
    if twin is not None:
        rendered.append(twin)
    return [finding.render() for finding in rendered]


def _seed_text(*parts: str) -> str:
    return ".".join(parts)


def _seed_range(octets: tuple[int, int, int, int], prefix: int) -> str:
    return _ipv4(octets, prefix)


def _seed_dn(labels: tuple[str, ...]) -> str:
    return ",".join(f"DC={label}" for label in labels)


def _seed_skill_notice(root: Path, name: str) -> Path:
    notice = root / _SKILLS_NOTICE
    notice.parent.mkdir(parents=True)
    notice.write_text(
        f"# Fictitious skills notice\n\n{_SKILL_DIRECTORIES_HEADING}\n\n- `{name}`\n",
        encoding="utf-8",
    )
    return notice.parent / name


class OfficeValueTripwireTests(unittest.TestCase):
    def test_real_tree_is_clean(self) -> None:
        self.assertEqual(findings(ROOT), [])

    def test_walk_has_a_file_count_floor(self) -> None:
        self.assertGreaterEqual(len(tuple(_walk(ROOT))), MINIMUM_SCANNED_FILES)

    def test_skill_notice_falls_back_to_the_development_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            development = Path(directory) / "development"
            root = Path(directory) / "scan"
            root.mkdir()
            listed = _seed_skill_notice(development, "example-upstream-skill")
            with patch(f"{__name__}.ROOT", development):
                self.assertEqual(
                    _skill_directories(root),
                    frozenset({root / listed.relative_to(development)}),
                )

    def test_skill_notice_is_omitted_from_the_export(self) -> None:
        for local_settings in (False, True):
            with self.subTest(local_settings=local_settings), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                if local_settings:
                    # A contributor's own local settings file in an export tree.
                    (root / ".claude").mkdir()
                    (root / ".claude" / "settings.local.json").write_text("{}\n", encoding="utf-8")
                with patch(f"{__name__}.ROOT", root):
                    self.assertEqual(_skill_directories(root), frozenset())

    def test_listed_skill_waives_only_unallowlisted_public_domains(self) -> None:
        public_host = _seed_text("service", "unlisted", "com")
        private_host = _seed_text("service", "corp")
        ssh_host = _seed_text("service", "unlisted", "xyz")
        address = _ipv4((10, 0, 0, 9))
        dn = _seed_dn(("unlisted", "com"))
        lines = (
            f"See https://{public_host}/guide",
            f"address: {address}",
            f"host: {private_host}",
            f"connect with ssh {ssh_host}",
            f"dn: {dn}",
        )
        for filename in ("SKILL.md", "example.py"):
            with self.subTest(filename=filename), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                listed = _seed_skill_notice(root, "example-upstream-skill")
                listed.mkdir()
                upstream_file = listed / filename
                prefix = "# " if upstream_file.suffix == ".py" else ""
                upstream_file.write_text(
                    "".join(f"{prefix}{line}\n" for line in lines), encoding="utf-8"
                )
                local_file = listed.with_name("example-local-skill") / "SKILL.md"
                local_file.parent.mkdir()
                local_file.write_text(f"{lines[0]}\n", encoding="utf-8")

                self.assertCountEqual(
                    [item.split(". Fix: ", 1)[0] for item in findings(root)],
                    [
                        f"{upstream_file}:2: RFC 1918 address {address}",
                        f"{upstream_file}:3: hostname {private_host} uses a private-use suffix",
                        f"{upstream_file}:4: hostname {ssh_host} appears in a hostname position",
                        f"{upstream_file}:5: distinguished name {dn} is outside a documentation domain",
                        f"{local_file}:1: hostname {public_host} uses an unallowlisted public domain",
                    ],
                )

    def test_seeded_rules_and_exemptions(self) -> None:
        private_host = _seed_text("service", "corp")
        public_host = _seed_text("service", "unlisted", "com")
        unusual_host = _seed_text("service", "unlisted", "xyz")
        documentation_host = _seed_text("service", "example", "com")
        safe_dn = _seed_dn(("ad", "test"))
        bad_dn = _seed_dn(("unlisted", "com"))
        private_address = _seed_range((10, 0, 0, 9), 32)
        docker_address = str(next(_DOCKER_NETWORKS[1].hosts()))
        docker_plain = str(next(_DOCKER_NETWORKS[2].hosts()))
        docker_port = str(next(_DOCKER_NETWORKS[3].hosts()))
        libvirt_address = str(next(_LIBVIRT_NETWORK.hosts()))
        range_text = "\n".join(sorted(_RFC1918_RANGES))
        allowlisted_host = _egress_allowlist(ROOT)[1][0]
        actions_token = _seed_text("github", "event", "repository", "private")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "config").mkdir()
            (root / ".scratch" / "greenfield-spec" / "assets").mkdir(parents=True)
            (root / "config" / "site.example.yaml").write_text("same\n", encoding="utf-8")
            (root / ".scratch" / "greenfield-spec" / "assets" / "23-site-example.yaml").write_text(
                "different\n", encoding="utf-8"
            )
            (root / "bad.md").write_text(
                f"private: {private_host}\n"
                f"public: {public_host}\n"
                f"url: https://{unusual_host}/api\n"
                f"autolink: <https://{unusual_host}/api>\n"
                f"address: {private_address}\n"
                f"dn: {bad_dn}\n"
                f"safe-dn: {safe_dn}\n"
                f"safe: {documentation_host}\n"
                f"safe-private: {_seed_text('service', 'internal')} {_seed_text('service', 'home', 'arpa')} {_seed_text('service', 'test')}\n"
                f"ssh: ssh {unusual_host}\n"
                f"placeholder: https://<auth.ldap.host>/api\n"
                "single: https://localhost/api\n"
                f"libvirt: {libvirt_address}\n"
                f'access: {docker_address}:1234 - "GET /v1/models HTTP/1.1" 200\n'
                f"plain: {docker_plain}\n"
                f"ordinary: {docker_port}:1234\n"
                f"ranges: {range_text}\n"
                "```\n"
                f"fenced: {_seed_range((10, 0, 0, 0), 8)}\n"
                "```\n"
                f"expression: {actions_token}\n",
                encoding="utf-8",
            )
            (root / ".github" / "workflows").mkdir(parents=True)
            (root / ".github" / "workflows" / "seed.yml").write_text(
                f"    if: github.event_name == 'push' && {actions_token}\n",
                encoding="utf-8",
            )
            (root / "site.yaml").write_text(
                f"hostname: {unusual_host}\n"
                "hostname: <auth.ldap.host>\n"
                f"lan_cidrs: [{_seed_range((10, 0, 0, 0), 8)}]\n",
                encoding="utf-8",
            )
            (root / "source.py").write_text(
                f"attribute.{private_host}.value\n"
                f"value = {private_host!r}\n"
                f"# {private_host}\n"
                'path = f"https://' + private_host + '/{value}"\n',
                encoding="utf-8",
            )
            (root / "allowlisted.txt").write_text(
                f"https://{allowlisted_host}/\n",
                encoding="utf-8",
            )
            (root / ".claude" / "skills" / "x" / "state").mkdir(parents=True)
            (root / ".claude" / "skills" / "x" / "state" / "run.log").write_text(
                f"private: {private_host}\n",
                encoding="utf-8",
            )
            (root / ".claude" / "skills" / "x" / "SKILL.md").write_text(
                f"private: {private_host}\n",
                encoding="utf-8",
            )
            captured_name = sorted(_CAPTURED_PAGES)[0]
            (root / "corpus" / "lockfiles" / "corpus-2099-01-01").mkdir(parents=True)
            (root / "corpus" / "lockfiles" / "corpus-2099-01-01" / captured_name).write_text(
                f"<script src=https://{public_host}/a.js></script>\n"
                f"private: {private_host}\n",
                encoding="utf-8",
            )
            (root / "corpus" / "lockfiles" / "corpus-2099-01-01" / "other.html").write_text(
                f"public: {public_host}\n",
                encoding="utf-8",
            )
            (root / _TRANSCRIBED_PAGES).parent.mkdir(parents=True)
            (root / _TRANSCRIBED_PAGES).write_text(
                f"public: {public_host}\n"
                f"private: {private_host}\n",
                encoding="utf-8",
            )
            (root / _TRANSCRIBED_PAGES.with_name("discovery-50.marks.jsonl")).write_text(
                f"public: {public_host}\n",
                encoding="utf-8",
            )
            seeded = findings(root)
        located = {
            (Path(match.group(1)).name, int(match.group(2)))
            for match in (re.match(r"^(.*):([0-9]+): ", line) for line in seeded)
            if match is not None
        }
        text = "\n".join(seeded)
        self.assertTrue(all(". Fix: " in line for line in seeded), text)
        # bad.md, line by line: the private suffix, the unlisted public domain, the
        # URL authority, the autolink, the address, the DN, the ssh target, the bare
        # Docker address, the ported one on an ordinary line, and the fenced range
        # are reported; the reserved names, the placeholder, the single label, the
        # libvirt address, the access-log address, and the prose definitions are not.
        reported = {("bad.md", number) for number in (1, 2, 3, 4, 5, 6, 10, 15, 16, 21, 23)}
        silent = {("bad.md", number) for number in (7, 8, 9, 11, 12, 13, 14, 17, 18, 19)}
        self.assertTrue(reported <= located, text)
        self.assertTrue(located.isdisjoint(silent), text)
        # A hostname-kind site key is judged whatever its suffix, a placeholder never,
        # and a range definition in a YAML value is a finding.
        self.assertIn(("site.yaml", 1), located)
        self.assertNotIn(("site.yaml", 2), located)
        self.assertIn(("site.yaml", 3), located)
        # A Python source is read through its literals and comments alone — a
        # plain string, a comment, and an f-string's text, never an attribute chain.
        self.assertNotIn(("source.py", 1), located)
        self.assertIn(("source.py", 2), located)
        self.assertIn(("source.py", 3), located)
        self.assertIn(("source.py", 4), located)
        self.assertIn(("23-site-example.yaml", 1), located)
        self.assertFalse(any(name == "allowlisted.txt" for name, _ in located), text)
        # The Actions event context is an expression in a workflow and a hostname anywhere else.
        self.assertFalse(any(name == "seed.yml" for name, _ in located), text)
        # A skill's Codex state is skipped; the skill's other files are scanned.
        self.assertNotIn(("run.log", 1), located)
        self.assertIn(("SKILL.md", 1), located)
        # A captured page's own public links are its source's; a private suffix in it
        # is still a finding, and a page of another name beside a lockfile is judged whole.
        self.assertNotIn((captured_name, 1), located)
        self.assertIn((captured_name, 2), located)
        self.assertIn(("other.html", 1), located)
        # The transcribed pages' printed domains are their authors'; a private suffix in
        # them is still a finding, and the marks file beside them is judged whole.
        self.assertNotIn((_TRANSCRIBED_PAGES.name, 1), located)
        self.assertIn((_TRANSCRIBED_PAGES.name, 2), located)
        self.assertIn(("discovery-50.marks.jsonl", 1), located)
        self.assertIn("private-use suffix", text)
        self.assertIn("unallowlisted public domain", text)
        self.assertIn(f"hostname {unusual_host} appears in a hostname position", text)
        self.assertIn("RFC 1918 address", text)
        self.assertIn("distinguished name", text)
        self.assertIn("example site twin differs", text)

    def test_optional_ranges_in_site_definitions_and_placeholders(self) -> None:
        private_range = _seed_range((10, 0, 0, 0), 8)
        for key in ("https_only_cidrs", "ssh_only_cidrs"):
            with self.subTest(key=key), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                note = root / "example.md"
                note.write_text(
                    f"Private network range {private_range}\n"
                    f"{key}: [{private_range}]\n"
                    f"{key}: [<{key}[0]>]\n"
                    f"address <address in {key}[1]>\n",
                    encoding="utf-8",
                )
                site = root / "site.yaml"
                site.write_text(
                    f"{key}: [{private_range}]\n"
                    f"{key}: [<{key}[0]>]\n",
                    encoding="utf-8",
                )
                self.assertCountEqual(findings(root), [
                    f"{note}:2: RFC 1918 address {private_range}. Fix: replace it with an RFC 5737 network or the site key's placeholder",
                    f"{site}:1: RFC 1918 address {private_range}. Fix: replace it with an RFC 5737 network or the site key's placeholder",
                ])
                self.assertIsNotNone(_PLACEHOLDER.fullmatch(f"<address in {key}[1]>"))


if __name__ == "__main__":
    unittest.main()
