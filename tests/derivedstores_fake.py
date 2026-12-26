"""Derived-store replies for in-process command fakes."""

import json
import os
import re
import subprocess
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import asdict, replace
from typing import Any

from gideon.host import secrets, stack, worker
from gideon.host.index import matters, record
from gideon.host.render.opensearch import (
    OPENSEARCH_PASSWORD_SECRET_NAME,
    OPENSEARCH_REPOSITORY,
    OPENSEARCH_REST_PORT,
    OPENSEARCH_SERVICE_NAME,
    OPENSEARCH_TURN_SECRET_NAME,
    OPENSEARCH_TURN_USER,
    OPENSEARCH_USER,
)
from gideon.host.render.qdrant import (
    QDRANT_READ_ONLY_SECRET_NAME,
    QDRANT_SECRET_NAME,
    QDRANT_SERVICE_NAME,
    QDRANT_SNAPSHOTS_ROOT,
)
from gideon.host.sysio import PathLike

OPENSEARCH_AUTHINFO_PATH = "/_plugins/_security/authinfo"


def opensearch_snapshot_entry(
    name: str, started: int, state: str, *,
    total: int, successful: int, failed: int, indices: Sequence[str],
) -> dict[str, object]:
    """Build a verbose repository listing entry for a fictitious snapshot."""

    return {
        "snapshot": name,
        "start_time_in_millis": started,
        "state": state,
        "shards": {"total": total, "successful": successful, "failed": failed},
        "indices": list(indices),
    }


def opensearch_authinfo_result(
    command: Sequence[str], request: str | None, rendered_dir: PathLike, *,
    authorized: bool = True,
) -> subprocess.CompletedProcess[str] | None:
    """Answer the turn reader's authenticated request inside the named project."""

    argv = stack.exec_argv(
        rendered_dir, OPENSEARCH_SERVICE_NAME, "curl", "-s", "-S", "-K", "-"
    )
    if tuple(command) != tuple(argv) or request is None:
        return None
    base_url = f"http://127.0.0.1:{OPENSEARCH_REST_PORT}"
    options = dict(line.split(" = ", 1) for line in request.splitlines())
    if (
        json.loads(options["request"]) != "GET"
        or json.loads(options["url"]) != base_url + OPENSEARCH_AUTHINFO_PATH
    ):
        return None
    assert json.loads(options["user"]).startswith(f"{OPENSEARCH_TURN_USER}:")
    status = 200 if authorized else 401
    body = json.dumps({"user_name": OPENSEARCH_TURN_USER}) if authorized else "Unauthorized"
    return subprocess.CompletedProcess(argv, 0, f"{body}\ngideon-status:{status}\n", "")


def empty_store_secrets() -> Mapping[str, str]:
    """The visibly fictitious credentials read by a full-run fake."""

    return {
        os.fspath(secrets.secret_path(QDRANT_SECRET_NAME)): "fictitious-qdrant-key\n",
        os.fspath(secrets.secret_path(OPENSEARCH_PASSWORD_SECRET_NAME)): "fictitious-opensearch-password\n",
    }


def turn_reader_secrets() -> Mapping[str, str]:
    """Fictitious turn reader credentials for the selected stack."""

    return {
        os.fspath(secrets.secret_path(OPENSEARCH_TURN_SECRET_NAME)): "fictitious-turn-password\n",
        os.fspath(secrets.secret_path(QDRANT_READ_ONLY_SECRET_NAME)): "fictitious-read-only-key\n",
    }


def turn_search_reply(count: int) -> dict[str, object]:
    """A completed zero-size lexical search with an exact total."""

    return {"timed_out": False, "_shards": {"failed": 0}, "hits": {
        "total": {"value": count, "relation": "eq"}, "hits": [],
    }}


def empty_store_result(
    command: Sequence[str], request: str | None, rendered_dir: str
) -> subprocess.CompletedProcess[str] | None:
    """Answer the two stores' empty listings and the repository registration."""

    argv = tuple(command)
    if argv == (
        "find", QDRANT_SNAPSHOTS_ROOT, "-mindepth", "1", "-maxdepth", "1",
        "-type", "d", "-printf", "%f\\0",
    ):
        return subprocess.CompletedProcess(list(argv), 0, "", "")
    qdrant_exec = tuple(stack.exec_argv(rendered_dir, QDRANT_SERVICE_NAME))
    if argv[:len(qdrant_exec)] == qdrant_exec:
        assert request is not None
        assert request.startswith("GET /collections HTTP/1.0\r\n")
        body = json.dumps({"result": {"collections": []}})
        reply = f"HTTP/1.0 200 OK\r\ncontent-length: {len(body)}\r\n\r\n{body}"
        return subprocess.CompletedProcess(list(argv), 0, reply, "")
    opensearch_exec = tuple(stack.exec_argv(rendered_dir, OPENSEARCH_SERVICE_NAME))
    if argv[:len(opensearch_exec)] == opensearch_exec:
        assert request is not None
        paths: dict[tuple[str, str], object] = {
            ("PUT", f"/_snapshot/{OPENSEARCH_REPOSITORY}"): {"acknowledged": True},
            ("GET", "/_cat/indices/*,-.*?format=json&expand_wildcards=open,hidden"): [],
            ("GET", f"/_snapshot/{OPENSEARCH_REPOSITORY}/_all"): {"snapshots": []},
        }
        for (method, path), payload in paths.items():
            if f'request = "{method}"' in request and f"127.0.0.1:9200{path}" in request:
                reply = json.dumps(payload) + "\ngideon-status:200\n"
                return subprocess.CompletedProcess(list(argv), 0, reply, "")
        raise AssertionError("unexpected OpenSearch request")
    return None


def recovery_store_result(
    command: Sequence[str], request: str | None, rendered_dir: str, *,
    qdrant_files: Sequence[str] = (),
    opensearch_snapshots: Sequence[Mapping[str, object]] = (),
    qdrant_status: int = 200,
    restore_failed: int = 0,
) -> subprocess.CompletedProcess[str] | None:
    """Answer the restored roots' walk and the two stores' recovery calls."""

    argv = tuple(command)
    if argv == (
        "find", QDRANT_SNAPSHOTS_ROOT, "-mindepth", "2", "-maxdepth", "2",
        "-type", "f", "-name", "*.snapshot", "-printf", "%P\\0",
    ):
        listing = "".join(f"{name}\0" for name in qdrant_files)
        return subprocess.CompletedProcess(list(argv), 0, listing, "")
    qdrant_exec = tuple(stack.exec_argv(rendered_dir, QDRANT_SERVICE_NAME))
    if argv[:len(qdrant_exec)] == qdrant_exec:
        assert request is not None
        if re.match(r"PUT /collections/[^/]+/snapshots/recover\?wait=true HTTP/1\.0\r\n", request) is None:
            return None
        payload: object = (
            {"result": True} if qdrant_status == 200
            else {"status": {"error": "recovery refused"}}
        )
        body = json.dumps(payload)
        reply = f"HTTP/1.0 {qdrant_status} Reply\r\ncontent-length: {len(body)}\r\n\r\n{body}"
        return subprocess.CompletedProcess(list(argv), 0, reply, "")
    opensearch_exec = tuple(stack.exec_argv(rendered_dir, OPENSEARCH_SERVICE_NAME))
    if argv[:len(opensearch_exec)] == opensearch_exec:
        assert request is not None
        repository = f"/_snapshot/{OPENSEARCH_REPOSITORY}"
        paths: dict[tuple[str, str], tuple[int, object]] = {
            ("DELETE", repository): (404, {"error": "missing"}),
            ("PUT", repository): (200, {"acknowledged": True}),
            ("GET", f"{repository}/_all"): (200, {"snapshots": list(opensearch_snapshots)}),
        }
        for (method, path), (status, payload) in paths.items():
            if f'request = "{method}"' in request and f"127.0.0.1:9200{path}" in request:
                reply = json.dumps(payload) + f"\ngideon-status:{status}\n"
                return subprocess.CompletedProcess(list(argv), 0, reply, "")
        if 'request = "DELETE"' in request:
            reply = '{"error":"missing"}\ngideon-status:404\n'
            return subprocess.CompletedProcess(list(argv), 0, reply, "")
        if 'request = "POST"' in request and "_restore?wait_for_completion=true" in request:
            reply = json.dumps({"snapshot": {"shards": {"failed": restore_failed}}})
            return subprocess.CompletedProcess(list(argv), 0, reply + "\ngideon-status:200\n", "")
        raise AssertionError("unexpected OpenSearch recovery request")
    return None


def level_store_result(
    command: Sequence[str], request: str | None, rendered_dir: str, *,
    counts: Mapping[str, Mapping[str, int | None]],
    aliases: dict[str, dict[str, tuple[str, ...]]],
) -> subprocess.CompletedProcess[str] | None:
    """Answer count and alias requests, updating the test's alias table on writes."""

    argv = tuple(command)
    for store in (OPENSEARCH_SERVICE_NAME, QDRANT_SERVICE_NAME):
        prefix = tuple(stack.exec_argv(rendered_dir, store))
        if argv[:len(prefix)] != prefix:
            continue
        assert request is not None
        payload: object
        status = 200
        targets = aliases.setdefault(store, {})
        if store == OPENSEARCH_SERVICE_NAME:
            options = dict(line.split(" = ", 1) for line in request.splitlines())
            method = json.loads(options["request"])
            path = json.loads(options["url"]).removeprefix("http://127.0.0.1:9200")
            count_match = re.fullmatch(r"/([^/]+)/_count", path)
            if method == "GET" and count_match is not None:
                count = counts.get(store, {}).get(count_match.group(1))
                status = 404 if count is None else 200
                payload = {"error": "fictitious missing index"} if count is None else {"count": count}
            elif method == "GET" and path.startswith("/_alias/"):
                alias = path.removeprefix("/_alias/")
                names = targets.get(alias, ())
                status = 200 if names else 404
                payload = {name: {"aliases": {alias: {}}} for name in names}
            elif method == "POST" and path == "/_aliases":
                actions = json.loads(json.loads(options["data"]))["actions"]
                for action in actions:
                    if "remove" in action:
                        entry = action["remove"]
                        targets[entry["alias"]] = tuple(
                            name for name in targets.get(entry["alias"], ()) if name != entry["index"]
                        )
                    else:
                        entry = action["add"]
                        current = targets.get(entry["alias"], ())
                        targets[entry["alias"]] = tuple(dict.fromkeys((*current, entry["index"])))
                payload = {"acknowledged": True}
            else:
                return None
            reply = json.dumps(payload) + f"\ngideon-status:{status}\n"
        else:
            method, path, _ = request.split("\r\n", 1)[0].split(" ")
            count_match = re.fullmatch(r"/collections/([^/]+)/points/count", path)
            if method == "GET" and path == "/collections":
                payload = {"result": {"collections": [
                    {"name": name} for name in counts.get(store, {})
                ]}}
            elif method == "POST" and count_match is not None:
                selector = json.loads(request.partition("\r\n\r\n")[2])
                if "filter" in selector:
                    return None
                assert selector == {"exact": True}
                count = counts.get(store, {}).get(count_match.group(1))
                status = 404 if count is None else 200
                payload = {"status": {"error": "fictitious missing collection"}} if count is None else {"result": {"count": count}}
            elif method == "GET" and path == "/aliases":
                payload = {"result": {"aliases": [
                    {"alias_name": alias, "collection_name": name}
                    for alias, names in targets.items() for name in names
                ]}}
            elif method == "POST" and path == "/collections/aliases":
                actions = json.loads(request.partition("\r\n\r\n")[2])["actions"]
                for action in actions:
                    if "delete_alias" in action:
                        targets.pop(action["delete_alias"]["alias_name"], None)
                    else:
                        entry = action["create_alias"]
                        targets[entry["alias_name"]] = (entry["collection_name"],)
                payload = {"result": True}
            else:
                return None
            body = json.dumps(payload)
            reply = f"HTTP/1.0 {status} Reply\r\ncontent-length: {len(body.encode())}\r\n\r\n{body}"
        return subprocess.CompletedProcess(list(argv), 0, reply, "")
    return None


class LayoutStores:
    """Keep the stores' generation bodies, payload indexes, and aliases in memory."""

    def __init__(self) -> None:
        self.indices: dict[str, dict[str, Any]] = {}
        self.collections: dict[str, dict[str, Any]] = {}
        self.aliases: dict[str, dict[str, tuple[str, ...]]] = {}
        self.events: list[str] = []
        self.writes: list[tuple[str, str, str, object]] = []
        self.unconfirmed_fields: set[str] = set()
        self.reader_refused: set[str] = set()
        self.points: list[dict[str, str]] = []
        self.documents: list[dict[str, str]] = []
        self.ignored_deletes: Counter[str] = Counter()

    def _matching(
        self, store: str, items: list[dict[str, str]], terms: dict[str, str], *, unkeyed: bool, delete: bool,
    ) -> int:
        def matches(item: dict[str, str]) -> bool:
            if unkeyed and item.get("kb_id") is not None and item.get("doc_id") is not None:
                return False
            return all(item.get(key) == value for key, value in terms.items())

        if not delete:
            return sum(matches(item) for item in items)
        if self.ignored_deletes[store]:
            self.ignored_deletes[store] -= 1
            return 0
        before = len(items)
        items[:] = [item for item in items if not matches(item)]
        return before - len(items)

    def _lexical_match(self, body: dict[str, Any], *, delete: bool) -> dict[str, object]:
        query = body["query"]["bool"]
        terms = {key: value for term in query.get("filter", []) for key, value in term["term"].items()}
        unkeyed = "must_not" in query
        if unkeyed:
            assert query["must_not"] == [{"bool": {"filter": [
                {"exists": {"field": key}} for key in ("kb_id", "doc_id")
            ]}}]
            assert delete and set(terms) <= {"kb_id"}
        else:
            assert set(terms) == {"kb_id", "doc_id"}
        count = self._matching(OPENSEARCH_SERVICE_NAME, self.documents, terms, unkeyed=unkeyed, delete=delete)
        if delete:
            return {"failures": [], "timed_out": False, "deleted": count}
        return {"_shards": {"failed": 0}, "count": count}

    def _dense_match(self, body: dict[str, Any], *, delete: bool) -> dict[str, object]:
        selector = body["filter"]
        terms = {entry["key"]: entry["match"]["value"] for entry in selector.get("must", [])}
        unkeyed = "should" in selector
        if unkeyed:
            assert selector["should"] == [{"is_empty": {"key": key}} for key in ("kb_id", "doc_id")]
            assert delete and set(terms) <= {"kb_id"}
        else:
            assert set(terms) == {"kb_id", "doc_id"}
        count = self._matching(QDRANT_SERVICE_NAME, self.points, terms, unkeyed=unkeyed, delete=delete)
        if delete:
            return {"status": "ok", "result": {"status": "completed"}}
        assert body["exact"] is True
        return {"status": "ok", "result": {"count": count}}

    def _scroll(self, body: dict[str, Any]) -> dict[str, object]:
        assert body["with_payload"] == ["kb_id", "doc_id"] and body["with_vector"] is False
        points = self.points
        if "filter" in body:
            condition, = body["filter"]["must"]
            assert condition["key"] == "kb_id"
            points = [p for p in points if p.get("kb_id") == condition["match"]["value"]]
        start = body.get("offset", 0)
        end = start + body["limit"]
        return {"result": {
            "points": [
                {"id": index, "payload": {k: point[k] for k in body["with_payload"] if k in point}}
                for index, point in enumerate(points[start:end], start)
            ],
            "next_page_offset": end if end < len(points) else None,
        }}

    def _aggregation(self, body: dict[str, Any]) -> dict[str, object]:
        assert body["size"] == 0
        composite = body["aggs"]["pairs"]["composite"]
        assert composite["sources"] == [
            {key: {"terms": {"field": key, "missing_bucket": True}}} for key in ("kb_id", "doc_id")
        ]
        docs = self.documents
        if "query" in body:
            tenant = body["query"]["term"]["kb_id"]
            docs = [doc for doc in docs if doc.get("kb_id") == tenant]
        counts = Counter((doc.get("kb_id"), doc.get("doc_id")) for doc in docs)
        buckets = [
            {"key": {"kb_id": kb, "doc_id": doc}, "doc_count": counts[kb, doc]}
            for kb, doc in sorted(counts, key=lambda pair: (pair[0] or "", pair[1] or ""))
        ]
        if "after" in composite:
            start = next(i for i, bucket in enumerate(buckets) if bucket["key"] == composite["after"])
            buckets = buckets[start + 1:]
        page = buckets[:composite["size"]]
        pairs: dict[str, object] = {"buckets": page}
        if page:
            pairs["after_key"] = page[-1]["key"]
        return {"_shards": {"failed": 0}, "timed_out": False, "aggregations": {"pairs": pairs}}

    def result(
        self, command: Sequence[str], request: str | None, rendered_dir: str, *,
        files: Mapping[str, str],
    ) -> subprocess.CompletedProcess[str] | None:
        if request is None:
            return None
        argv = tuple(command)
        for store in (OPENSEARCH_SERVICE_NAME, QDRANT_SERVICE_NAME):
            prefix = tuple(stack.exec_argv(rendered_dir, store))
            if argv[:len(prefix)] != prefix:
                continue
            if store == OPENSEARCH_SERVICE_NAME:
                options = dict(line.split(" = ", 1) for line in request.splitlines())
                method = json.loads(options["request"])
                path = json.loads(options["url"]).removeprefix(f"http://127.0.0.1:{OPENSEARCH_REST_PORT}")
                body = json.loads(json.loads(options["data"])) if "data" in options else None
                search = method == "POST" and path.endswith("/_search") and isinstance(body, dict) and "aggs" not in body
                secret = OPENSEARCH_TURN_SECRET_NAME if search else OPENSEARCH_PASSWORD_SECRET_NAME
                user = OPENSEARCH_TURN_USER if search else OPENSEARCH_USER
                password = files[os.fspath(secrets.secret_path(secret))].strip()
                assert json.loads(options["user"]) == f"{user}:{password}"
                assert password not in str(argv)
            else:
                headers, _, payload = request.partition("\r\n\r\n")
                method, path, _ = headers.split("\r\n", 1)[0].split(" ")
                body = json.loads(payload) if payload else None
                total = path.endswith("/points/count") and body == {"exact": True}
                secret = QDRANT_READ_ONLY_SECRET_NAME if total else QDRANT_SECRET_NAME
                key = files[os.fspath(secrets.secret_path(secret))].strip()
                assert f"api-key: {key}" in headers.split("\r\n")
                assert key not in str(argv)
            self.events.append(f"{store} {method} {path}")
            if body is not None and not path.endswith(("/_search", "/_count", "/points/count", "/points/scroll")):
                self.writes.append((store, method, path, body))

            alias_reply = level_store_result(
                argv, request, rendered_dir, counts={QDRANT_SERVICE_NAME: dict.fromkeys(self.collections, 0)},
                aliases=self.aliases,
            )
            if alias_reply is not None:
                return alias_reply
            status = 200
            data: object
            if store == OPENSEARCH_SERVICE_NAME:
                if method == "POST" and path.endswith("/_refresh"):
                    data = {"_shards": {"failed": 0}}
                elif method == "POST" and path.endswith(("/_count", "/_delete_by_query?refresh=true")):
                    assert isinstance(body, dict)
                    data = self._lexical_match(body, delete=path.endswith("?refresh=true"))
                elif method == "POST" and path.endswith("/_search") and isinstance(body, dict) and "aggs" in body:
                    data = self._aggregation(body)
                elif method == "POST" and path.endswith("/_search"):
                    assert body == {"size": 0, "track_total_hits": True}
                    name = path.removeprefix("/").removesuffix("/_search")
                    if name in self.reader_refused:
                        status, data = 403, {"error": "fictitious permission refusal"}
                    elif name not in self.indices:
                        status, data = 404, {"error": "fictitious absent index"}
                    else:
                        data = turn_search_reply(0)
                elif method == "GET" and path.endswith("/_mapping"):
                    name = path.removeprefix("/").removesuffix("/_mapping")
                    if name in self.indices:
                        data = {name: {"mappings": self.indices[name]["mappings"]}}
                    else:
                        status, data = 404, {"error": "fictitious absent index"}
                elif method == "PUT":
                    name = path.removeprefix("/")
                    assert name not in self.indices and isinstance(body, dict)
                    self.indices[name] = body
                    data = {"acknowledged": True}
                else:
                    raise AssertionError(f"unexpected lexical request {method} {path}")
                reply = json.dumps(data) + f"\ngideon-status:{status}\n"
            else:
                collection = re.fullmatch(r"/collections/([^/]+)", path)
                index = re.fullmatch(r"/collections/([^/]+)/index\?wait=true", path)
                if method == "POST" and path.endswith("/points/scroll"):
                    assert isinstance(body, dict)
                    data = self._scroll(body)
                elif method == "POST" and path.endswith(("/points/count", "/points/delete?wait=true")):
                    assert isinstance(body, dict)
                    data = self._dense_match(body, delete=path.endswith("?wait=true"))
                elif method == "GET" and collection:
                    name = collection[1]
                    if name in self.collections:
                        data = {"result": self.collections[name], "status": "ok"}
                    else:
                        status, data = 404, {"status": {"error": "fictitious absent collection"}}
                elif method == "PUT" and collection:
                    name = collection[1]
                    assert name not in self.collections and isinstance(body, dict)
                    self.collections[name] = {
                        "config": {
                            "params": {"vectors": body["vectors"], "on_disk_payload": True},
                            "hnsw_config": {**body["hnsw_config"], "full_scan_threshold": 123},
                            "quantization_config": body["quantization_config"],
                        },
                        "payload_schema": {},
                    }
                    data = {"result": True, "status": "ok"}
                elif method == "PUT" and index:
                    assert isinstance(body, dict)
                    field, schema = body["field_name"], body["field_schema"]
                    indexes = self.collections[index[1]]["payload_schema"]
                    assert field not in indexes
                    if field not in self.unconfirmed_fields:
                        indexes[field] = {
                            "data_type": schema if isinstance(schema, str) else schema["type"],
                            "params": None if isinstance(schema, str) else schema,
                            "points": 0,
                        }
                    data = {"result": {"status": "completed"}, "status": "ok"}
                else:
                    raise AssertionError(f"unexpected vector request {method} {path}")
                payload = json.dumps(data)
                reply = f"HTTP/1.0 {status} Reply\r\ncontent-length: {len(payload.encode())}\r\n\r\n{payload}"
            return subprocess.CompletedProcess(list(argv), 0, reply, "")
        return None


def matters_generation(space: str, state: str = "building") -> record.GenerationRow:
    """An empty record row in the requested lifecycle state."""

    stamp = "2099-01-01T00:00:00+00:00"
    complete = state in ("built", "live")
    return record.GenerationRow(
        gen_id=matters.generation_name(space), collection="matters", corpus_lockfile=None,
        lockfiles=(), pipeline=None, embedding_space=space, inputs_hash=matters.inputs_hash(space),
        state=state, failure_reason="store" if state == "failed" else None, counts={}, bytes=0,
        lexical_built_at=stamp if complete else None, dense_built_at=stamp if complete else None,
        built_at=stamp if complete else None, promoted_at=stamp if state == "live" else None,
        retired_at=stamp if state == "retired" else None, created_at=stamp,
    )


def matters_record_result(
    command: Sequence[str], request: str | None, rendered_dir: str, *,
    rows: dict[str, record.GenerationRow], events: list[str],
) -> subprocess.CompletedProcess[str] | None:
    """Answer generation statements and the empty binding record of a new stack."""

    if request is None or list(command) != worker.psql_argv(rendered_dir):
        return None
    stdout, stderr = "", ""
    if "LOCK TABLE public.index_generations" in request:
        events.append("record make live")
        name = request.split("\n", 1)[0].removeprefix("\\set v_name '").removesuffix("'")
        row = rows[name]
        if row.state == "building" and not any(
            other.collection == row.collection and other.state == "live" for other in rows.values()
        ):
            row = rows[name] = matters_generation(row.embedding_space, "live")
        stdout = json.dumps(asdict(row))
    elif "INSERT INTO public.index_generations" in request:
        events.append("record insert")
        payload = json.loads(request.split("\n", 1)[0].removeprefix("\\set v_payload '").removesuffix("'"))
        name = payload["name"]
        assert payload["inputs_hash"] == matters.inputs_hash(payload["embedding_space"])
        assert name == matters.generation_name(payload["embedding_space"])
        outcome = "found" if name in rows else "created"
        row = rows.setdefault(name, matters_generation(payload["embedding_space"]))
        stderr = "NOTICE: INDEX_GENERATION:" + json.dumps({
            "name": name, "state": row.state, "outcome": outcome,
        })
    elif "SELECT row_to_json(held)" in request:
        events.append("record hold")
        name = request.split("\n", 1)[0].removeprefix("\\set v_name '").removesuffix("'")
        row = rows[name]
        if row.state == "live":
            row = rows[name] = replace(
                row, state="building", lexical_built_at=None, dense_built_at=None,
                built_at=None, promoted_at=None, clustered_at=None,
            )
        stdout = json.dumps(asdict(row)) if row.state == "building" else ""
    elif "SELECT row_to_json(generation) FROM public.index_generations" in request:
        events.append("record read")
        stdout = "".join(json.dumps(asdict(row)) + "\n" for row in rows.values())
    elif "FROM public.kb_documents AS b" in request and "binding_ask(" in request:
        events.append("record ask")
        assert any(row.collection == "matters" and row.state == "live" for row in rows.values())
        stdout = "0\n"
    elif "FROM public.kb_documents b" in request and "FROM public.chunks" in request:
        events.append("record bindings")
    elif "FROM public.procrastinate_jobs" in request and "args->>'kb_id'" in request:
        events.append("record jobs")
    else:
        return None
    return subprocess.CompletedProcess(list(command), 0, stdout, stderr)
