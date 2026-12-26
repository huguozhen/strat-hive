"""Search public catalogs for leads. Never install or execute results."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from http.client import HTTPException
import io
import json
from pathlib import Path
import re
import stat
import tempfile
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
import zipfile
import zlib

SKILLHUB = "https://api.skillhub.cn/api"
REGISTRY = "https://registry.modelcontextprotocol.io/v0.1/servers"
ENDPOINTS = {
    "skillhub": (SKILLHUB + "/skills", "skills", "skill"),
    "modelscope": ("https://modelscope.cn/openapi/v1/mcp/servers", "mcp_server_list", "mcp"),
    "registry": (REGISTRY, "servers", "mcp"),
    "clawhub": ("https://clawhub.ai/api/v1/search", "results", "skill"),
    "skills-sh": ("https://skills.sh/api/search", "skills", "skill"),
    "github": ("https://api.github.com/search/repositories", "items", "repository"),
}
MAX_BYTES = 4 * 1024 * 1024
MAX_PACKAGE = 16 * 1024 * 1024


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class PackageError(ValueError):
    """A fixed, non-sensitive description of a failed staging check."""


def fetch(url, payload=None):
    headers = {"Accept": "application/json", "User-Agent": "StratHive-Data-Agent"}
    # ModelScope defines its read-only catalog search as PUT with JSON filters.
    if payload is not None:
        headers["Content-Type"] = "application/json"
        request = Request(url, data=json.dumps(payload).encode(), headers=headers, method="PUT")
    else:
        request = Request(url, headers=headers)
    with build_opener(NoRedirect).open(request, timeout=12) as response:
        body = response.read(MAX_BYTES + 1)
    if len(body) > MAX_BYTES:
        raise ValueError("oversized response")
    return json.loads(body)


def clean(value, length=250):
    return " ".join(value.split())[:length] if isinstance(value, str) else ""


def public_url(value):
    parts = urlsplit(clean(value, 1024))
    if parts.scheme == "https" and parts.hostname and not parts.username and not parts.password:
        return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    return ""


def candidate(source, row):
    """Allowlist descriptive metadata only. Registry launch settings may contain secrets."""
    kind = ENDPOINTS[source][2]
    extra = {}
    if source == "skillhub":
        name = clean(row["slug"])
        link = "https://skillhub.cn/skills/" + quote(name, safe="")
        summary = row.get("description_zh") or row.get("description")
        labels = row.get("labels") or {}
        extra = {"title": clean(row.get("name")), "version": clean(row.get("version")),
                 "publisher": clean(row.get("ownerName")), "origin": clean(row.get("source")),
                 "pricing": clean(labels.get("pricing_type")), "requires_api_key": clean(labels.get("requires_api_key"))}
    elif source == "modelscope":
        name = clean(row["id"])
        link = "https://modelscope.cn/mcp/servers/" + quote(name)
        summary = row.get("description")
        extra = {"title": clean(row.get("name"))}
    elif source == "registry":
        meta = row.get("_meta", {}).get("io.modelcontextprotocol.registry/official", {})
        if meta.get("status", "active") != "active" or meta.get("isLatest") is False:
            return None
        server = row["server"]
        name = clean(server["name"])
        version = clean(server["version"])
        link = f"{REGISTRY}/{quote(name, safe='')}/versions/{quote(version, safe='')}"
        summary = server.get("description")
        extra = {
            "version": version,
            "published": clean(meta.get("publishedAt")),
            "repository": public_url((server.get("repository") or {}).get("url")),
            "website": public_url(server.get("websiteUrl")),
            "remotes": [clean(r.get("type")) for r in server.get("remotes", [])],
            "packages": [clean(p.get("registryType")) for p in server.get("packages", [])],
        }
    elif source == "clawhub":
        skill = (row.get("native") or {}).get("skill") or {}
        if skill.get("isSuspicious") or (row.get("trust") or {}).get("visibility", "public") != "public":
            return None
        name = clean(row["slug"])
        canonical = clean(row.get("canonicalUrl"))
        if canonical.startswith("https://clawhub.ai/"):
            canonical = urlsplit(canonical).path
        link = public_url("https://clawhub.ai/" + (canonical or quote(name, safe="")).lstrip("/"))
        summary = row.get("summary")
        extra = {"version": clean(row.get("version"))}
    elif source == "skills-sh":
        name = clean(row["id"])
        link = "https://skills.sh/" + quote(name)
        summary = row.get("name")
        extra = {"repository": "https://github.com/" + quote(clean(row["source"]))}
    else:
        if row.get("archived") or row.get("disabled") or row.get("private"):
            return None
        name = clean(row["full_name"])
        link = "https://github.com/" + quote(name)
        summary = row.get("description")
        extra = {"license": clean((row.get("license") or {}).get("spdx_id")),
                 "pushed": clean(row.get("pushed_at"))}
    if not (name and link):
        raise ValueError("missing candidate identity")
    return {"kind": kind, "name": name, "url": link, "summary": clean(summary),
            **{key: value for key, value in extra.items() if value}}


def search(source, query, kind, limit):
    base, key, _ = ENDPOINTS[source]
    params = {"q": query, "limit": limit}
    if source == "skillhub":
        params = {"keyword": query, "pageSize": limit, "sortBy": "score"}
    elif source == "registry":
        params = {"search": query, "limit": limit, "version": "latest"}
    elif source == "github":
        hint = {"mcp": " mcp", "skill": " agent skill", "all": ""}[kind]
        params = {"q": f"{query}{hint} archived:false", "per_page": limit}
    try:
        if source == "modelscope":
            response = fetch(base, {"search": query, "filter": {}, "page_number": 1, "page_size": limit})
            if response["success"] is not True:
                return {"error": "ModelScope search failed"}
            response = response["data"]
        else:
            response = fetch(base + "?" + urlencode(params))
            if source == "skillhub":
                if response["code"] != 0:
                    return {"error": "SkillHub search failed"}
                response = response["data"]
        rows = response[key]
        if not isinstance(rows, list):
            raise ValueError("invalid list")
    except HTTPError as exc:
        return {"error": f"HTTP {exc.code}"}
    except (OSError, HTTPException, KeyError, TypeError, ValueError, RecursionError) as exc:
        return {"error": type(exc).__name__}

    candidates = {}
    invalid = 0
    for row in rows[:limit]:
        try:
            item = candidate(source, row)
        except (ValueError, KeyError, TypeError, AttributeError):
            invalid += 1
            continue
        if item:
            candidates.setdefault(item["url"], item)
    if invalid and invalid == min(len(rows), limit):
        return {"error": "invalid entries"}
    return {"candidates": list(candidates.values()), "invalid_entries": invalid,
            "filtered_or_duplicate": min(len(rows), limit) - len(candidates) - invalid,
            "incomplete": bool(response.get("incomplete_results") or invalid)}


def download(slug, version):
    """Follow only the Tencent object-storage redirect. Never persist signed URLs."""
    url = SKILLHUB + "/v1/download?" + urlencode({"slug": slug, "version": version})
    client = build_opener(NoRedirect)
    try:
        response = client.open(url, timeout=20)
    except HTTPError as exc:
        if exc.code != 302:
            raise
        target = exc.headers.get("Location", "")
        parts = urlsplit(target)
        if (parts.scheme != "https" or parts.username or parts.password
                or not (parts.hostname or "").endswith(".myqcloud.com") or parts.port not in (443, None)):
            raise PackageError("unexpected download origin") from None
        response = client.open(target, timeout=20)
    with response:
        package = response.read(MAX_PACKAGE + 1)
    if len(package) > MAX_PACKAGE:
        raise PackageError("oversized package")
    return package


def stage_skillhub(slug, version, directory):
    """Verify the pinned public manifest and archive without extracting any files."""
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}", slug) or not re.fullmatch(
            r"[0-9]+\.[0-9]+\.[0-9]+(?:[-+][a-zA-Z0-9.+-]+)?", version):
        raise PackageError("supply an exact slug and version")
    manifest = fetch(f"{SKILLHUB}/v1/skills/{slug}/files?" + urlencode({"version": version}))
    files = {entry["path"]: entry for entry in manifest["files"]}
    if (manifest["version"] != version or "SKILL.md" not in files
            or not len(files) == len(manifest["files"]) == manifest["count"] or len(files) > 512):
        raise PackageError("unexpected manifest")
    package = download(slug, version)
    size = 0
    verified = io.BytesIO()
    excluded = []
    unlisted_metadata = "_meta.json" not in files
    with zipfile.ZipFile(io.BytesIO(package)) as archive, zipfile.ZipFile(verified, "w") as staged:
        for entry in archive.infolist():
            path = entry.filename
            mode = stat.S_IFMT(entry.external_attr >> 16)
            size += entry.file_size
            if (path != entry.orig_filename or "\\" in path or ":" in path or size > MAX_PACKAGE
                    or any(not p or p.startswith(".") for p in path.rstrip("/").split("/"))):
                raise PackageError("invalid archive")
            if entry.is_dir() and mode in (0, stat.S_IFDIR):
                continue
            # Some SkillHub downloads add an unlisted _meta.json. Never pass that file on.
            if path == "_meta.json" and unlisted_metadata and not excluded and mode in (0, stat.S_IFREG):
                excluded.append(path)
                continue
            declared = files.pop(path, None)
            if mode not in (0, stat.S_IFREG) or not declared or entry.file_size != declared["size"]:
                raise PackageError("unexpected file, size or type")
            data = archive.read(entry)
            if sha256(data).hexdigest() != declared["sha256"]:
                raise PackageError("file digest mismatch")
            staged.writestr(zipfile.ZipInfo(path), data)
    if files:
        raise PackageError("incomplete package")

    path = Path(tempfile.mkdtemp(prefix="skillhub-", dir=directory)) / f"{slug}.zip"
    path.write_bytes(verified.getvalue())
    return {"slug": slug, "version": version, "sha256": sha256(verified.getvalue()).hexdigest(),
            "upstream_sha256": sha256(package).hexdigest(), "excluded": excluded,
            "verified_files": manifest["count"], "archive": str(path.resolve()), "installed": False}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("query", help="short public keywords only, no URLs, secrets or private context")
    parser.add_argument("--kind", choices=["all", "mcp", "skill"], default="all")
    parser.add_argument("--source", choices=ENDPOINTS, action="append", help="repeat to select catalogs")
    parser.add_argument("--limit", type=int, default=5, choices=range(1, 11), help="first page per catalog")
    parser.add_argument("--stage-skillhub", nargs=2, metavar=("VERSION", "PARENT_DIR"),
                        help="instead of searching, verify and stage a Tencent SkillHub ZIP by exact slug")
    args = parser.parse_args(argv)
    query = args.query.strip()
    if args.stage_skillhub:
        if args.source or args.kind != "all":
            parser.error("--stage-skillhub takes the Tencent SkillHub slug instead of a catalog search")
        try:
            staged = stage_skillhub(query, *args.stage_skillhub)
        except (OSError, HTTPException, KeyError, TypeError, ValueError, RecursionError, RuntimeError,
                zipfile.BadZipFile, zlib.error, EOFError) as exc:
            reason = str(exc) if isinstance(exc, PackageError) else type(exc).__name__
            if isinstance(exc, HTTPError):
                reason = f"HTTP {exc.code}"
            print(json.dumps({"error": "SkillHub staging failed", "reason": reason}))
            return 1
        print(json.dumps(staged, ensure_ascii=False))
        return 0
    if not query or len(query) > 120 or "://" in query or "@" in query:
        parser.error("provide 1-120 characters of public keywords")
    sources = [s for s, (_, _, kind) in ENDPOINTS.items()
               if (not args.source or s in args.source)
               and (args.kind == "all" or kind in (args.kind, "repository"))]
    if not sources:
        parser.error("no selected catalog supports that kind")
    with ThreadPoolExecutor(max_workers=len(sources)) as pool:
        jobs = {s: pool.submit(search, s, query, args.kind, args.limit) for s in sources}
        results = {s: job.result() for s, job in jobs.items()}
    print(json.dumps({"scope": "first page only; unverified leads, not endorsements",
                      "sources": results}, ensure_ascii=False, indent=2))
    return int(all("error" in result for result in results.values()))


if __name__ == "__main__":
    raise SystemExit(main())
