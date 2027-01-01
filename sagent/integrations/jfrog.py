"""JFrog Artifactory (REST API), authenticated with username + password."""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Tuple
from urllib.parse import quote, urlparse

from ..errors import IntegrationError
from .base import Integration, RestClient, Tool, i, require, s, schema, to_int

_REPO = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_PROP_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9._-]*$")
_SHA256 = re.compile(r"^[a-f0-9]{64}$")
_REPO_TYPES = ("local", "remote", "virtual", "federated")

REPO = s("Repository key, e.g. libs-release-local")
PATH = s("Path inside the repository, e.g. com/acme/app/1.0/app-1.0.jar")


def _base_url(raw: Any) -> str:
    """Normalise a pasted JFrog URL (site root, /ui/... page or .../artifactory) to the API root."""
    parsed = urlparse(str(raw or "").strip())
    # https only: basic auth would otherwise send the password in clear text.
    if parsed.scheme.lower() != "https" or not parsed.netloc or "@" in parsed.netloc:
        raise IntegrationError("JFrog: base_url must look like https://your-company.jfrog.io")
    prefix = re.split(r"/(?:artifactory|ui)(?:/|$)", parsed.path, maxsplit=1)[0].rstrip("/")
    return f"https://{parsed.netloc}{prefix}/artifactory"


def _path(value: str, label: str = "path") -> str:
    parts = [p for p in value.strip().split("/") if p]
    if any(p in (".", "..") for p in parts):
        raise IntegrationError(f"{label} must not contain '.' or '..' segments")
    return "/".join(parts)


def _pattern(value: str, label: str) -> str:
    if re.search(r'["\\\x00-\x1f]', value):
        raise IntegrationError(f"{label} must not contain quotes, backslashes or control characters")
    return value if "*" in value or "?" in value else f"*{value}*"


def _repo_row(r: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "key": r.get("key"),
        "type": r.get("type"),
        "package_type": r.get("packageType"),
        "description": r.get("description"),
    }


class JFrog(Integration):
    name = "jfrog"
    title = "JFrog Artifactory"
    section = "jfrog"
    config_help = "[jfrog]: base_url, username, password"
    setup_keys = {
        "base_url": "https://REPLACE_ME.jfrog.io", "username": "REPLACE_ME", "password": "REPLACE_ME",
    }
    setup_steps = (
        "Use your JFrog username and password. If you sign in with SSO, try an access or identity token as the password.",
    )

    def __init__(self, cfg):
        super().__init__(cfg)
        self._client = None

    def configured(self) -> bool:
        return all(self.conf.get(k) for k in ("base_url", "username", "password"))

    def _c(self) -> RestClient:
        if self._client is None:
            user, password = self.conf.get("username"), self.conf.get("password")
            if not isinstance(user, str) or not isinstance(password, str):
                raise IntegrationError("JFrog: username and password must be quoted strings in [jfrog]")
            client = RestClient("JFrog", _base_url(self.conf.get("base_url")))
            # Bytes, because requests would encode str as latin-1 and fail on other characters.
            client.session.auth = (user.encode("utf-8"), password.encode("utf-8"))
            self._client = client
        return self._client

    # --- scope enforcement -------------------------------------------------

    def _allowed_repos(self) -> List[str]:
        return self.cfg.get_list("jfrog", "allowed_repos")

    def _check_repo(self, repo: str) -> str:
        if not _REPO.match(repo):
            raise IntegrationError(f"Invalid repository key: {repo!r}")
        allowed = self._allowed_repos()
        if allowed and repo not in allowed:
            raise IntegrationError(f"Repository '{repo}' is not in allowed_repos ({', '.join(allowed)})")
        return repo

    def _item(self, a: Dict[str, Any], repo_key: str = "repo", path_key: str = "path") -> Tuple[str, str]:
        repo = self._check_repo(require(a, repo_key))
        path = _path(require(a, path_key), path_key)
        if not path:
            raise IntegrationError(f"{path_key} must name an item inside the repository")
        return repo, path

    def _storage(self, repo: str, path: str) -> Dict[str, Any]:
        return self._c().request("GET", f"/api/storage/{repo}/{quote(path, safe='/')}".rstrip("/"))

    # --- read tools --------------------------------------------------------

    def list_repos(self, a):
        params = {}
        if a.get("type"):
            kind = str(a["type"]).lower()
            if kind not in _REPO_TYPES:
                raise IntegrationError(f"type must be one of: {', '.join(_REPO_TYPES)}")
            params["type"] = kind
        if a.get("package_type"):
            params["packageType"] = str(a["package_type"]).lower()
        rows = [_repo_row(r) for r in self._c().request("GET", "/api/repositories", params=params)]
        allowed = self._allowed_repos()
        if allowed:
            rows = [r for r in rows if r["key"] in allowed]
        needle = str(a.get("name_contains") or "").lower()
        rows = [r for r in rows if needle in str(r["key"]).lower()]
        limit = to_int(a.get("limit"), 50, 1, 200)
        return {"items": rows[:limit], "total": len(rows)}

    def get_item(self, a):
        repo = self._check_repo(require(a, "repo"))
        info = self._storage(repo, _path(str(a.get("path") or "")))
        out = {
            "repo": info.get("repo"),
            "path": info.get("path"),
            "created": info.get("created"),
            "created_by": info.get("createdBy"),
            "modified": info.get("lastModified"),
            "modified_by": info.get("modifiedBy"),
        }
        if "children" in info:
            children = info.get("children") or []
            limit = to_int(a.get("limit"), 100, 1, 500)
            out["children"] = [
                {"name": str(c.get("uri", "")).lstrip("/"), "folder": c.get("folder")} for c in children[:limit]
            ]
            out["total_children"] = len(children)
        else:
            out.update(size=info.get("size"), mime_type=info.get("mimeType"), checksums=info.get("checksums"))
        return out

    def get_properties(self, a):
        repo, path = self._item(a)
        try:
            data = self._c().request("GET", f"/api/storage/{repo}/{quote(path, safe='/')}", params={"properties": ""})
        except IntegrationError as exc:
            # Artifactory answers 404 both for "no properties" and "no such item".
            if "HTTP 404" not in str(exc):
                raise
            self._storage(repo, path)
            return {"properties": {}}
        return {"properties": data.get("properties") or {}}

    def search(self, a):
        criteria: Dict[str, Any] = {"type": "file"}
        if a.get("name"):
            criteria["name"] = {"$match": _pattern(str(a["name"]), "name")}
        if a.get("path"):
            criteria["path"] = {"$match": _pattern(str(a["path"]), "path")}
        if a.get("sha256"):
            digest = str(a["sha256"]).strip().lower()
            if not _SHA256.match(digest):
                raise IntegrationError("sha256 must be 64 hexadecimal characters")
            criteria["sha256"] = digest
        if len(criteria) == 1 and not a.get("repo"):
            raise IntegrationError("Give at least one of: name, path, sha256, repo")
        if a.get("repo"):
            criteria["repo"] = self._check_repo(str(a["repo"]).strip())
        elif self._allowed_repos():
            criteria["$or"] = [{"repo": self._check_repo(r)} for r in self._allowed_repos()]
        limit = to_int(a.get("limit"), 25, 1, 100)
        aql = (
            f"items.find({json.dumps(criteria, ensure_ascii=False)})"
            '.include("repo","path","name","size","created","modified","sha256")'
            f'.sort({{"$desc":["modified"]}}).limit({limit})'
        )
        data = self._c().request(
            "POST", "/api/search/aql", data=aql.encode("utf-8"), headers={"Content-Type": "text/plain"}
        )
        items = data.get("results", [])
        return {"items": items, "limit_reached": len(items) >= limit}

    def list_docker_images(self, a):
        repo = self._check_repo(require(a, "repo"))
        params = {"n": to_int(a.get("limit"), 100, 1, 500)}
        data = self._c().request("GET", f"/api/docker/{repo}/v2/_catalog", params=params)
        return {"images": data.get("repositories") or []}

    def list_docker_tags(self, a):
        repo, image = self._item(a, path_key="image")
        params = {"n": to_int(a.get("limit"), 100, 1, 500)}
        data = self._c().request(
            "GET", f"/api/docker/{repo}/v2/{quote(image, safe='/')}/tags/list", params=params
        )
        return {"image": image, "tags": data.get("tags") or []}

    # --- write tools -------------------------------------------------------

    def _validate_property(self, a):
        self._item(a)
        if not _PROP_KEY.match(require(a, "key")):
            raise IntegrationError("key may only contain letters, digits, '.', '_' and '-'")
        # These characters separate properties/values in the API and could set additional ones.
        if re.search(r"[,;|=\\\x00-\x1f]", require(a, "value")):
            raise IntegrationError("value must not contain , ; | = \\ or control characters")

    def set_property(self, a):
        self._validate_property(a)
        repo, path = self._item(a)
        self._c().request(
            "PUT",
            f"/api/storage/{repo}/{quote(path, safe='/')}",
            params={"properties": f"{require(a, 'key')}={require(a, 'value')}", "recursive": "0"},
        )
        return {"ok": True}

    def _validate_copy(self, a):
        self._item(a)
        self._item(a, "target_repo", "target_path")

    def copy_artifact(self, a):
        repo, path = self._item(a)
        target_repo, target_path = self._item(a, "target_repo", "target_path")
        if "children" in self._storage(repo, path):
            raise IntegrationError("Only single files can be copied, not folders")
        try:
            self._storage(target_repo, target_path)
        except IntegrationError as exc:
            if "HTTP 404" not in str(exc):
                raise
        else:
            raise IntegrationError(f"{target_repo}/{target_path} already exists; refusing to overwrite it")
        data = self._c().request(
            "POST",
            f"/api/copy/{repo}/{quote(path, safe='/')}",
            params={"to": f"/{target_repo}/{target_path}"},
        )
        messages = data.get("messages") or [] if isinstance(data, dict) else []
        errors = [str(m.get("message")) for m in messages if str(m.get("level")).upper() == "ERROR"]
        if errors:
            raise IntegrationError("JFrog: copy failed: " + "; ".join(errors)[:500])
        return {"ok": True, "target": f"{target_repo}/{target_path}"}

    # --- registry ----------------------------------------------------------

    def tools(self) -> List[Tool]:
        T = Tool
        return [
            T("jfrog_list_repos", "List Artifactory repositories.",
              schema({"type": s("local, remote, virtual or federated"),
                      "package_type": s("Package type, e.g. maven, npm, docker, pypi"),
                      "name_contains": s("Filter by key substring"), "limit": i("Max items (default 50, max 200)")}),
              self.list_repos),
            T("jfrog_get_item", "Get file details (size, checksums, dates) or list a folder's children.",
              schema({"repo": REPO, "path": s("Path inside the repository; omit for the repository root"),
                      "limit": i("Max children (default 100, max 500)")}, ["repo"]), self.get_item),
            T("jfrog_get_properties", "Get the properties set on an artifact or folder.",
              schema({"repo": REPO, "path": PATH}, ["repo", "path"]), self.get_properties),
            T("jfrog_search_artifacts", "Search files by name, path, checksum and/or repository, newest first.",
              schema({"name": s("File name; substring, or a pattern with * and ?"),
                      "path": s("Folder path; substring, or a pattern with * and ?"),
                      "sha256": s("Exact SHA-256 checksum"), "repo": REPO,
                      "limit": i("Max items (default 25, max 100)")}), self.search),
            T("jfrog_list_docker_images", "List images in a Docker repository.",
              schema({"repo": REPO, "limit": i("Max items (default 100, max 500)")}, ["repo"]),
              self.list_docker_images),
            T("jfrog_list_docker_tags", "List tags of an image in a Docker repository.",
              schema({"repo": REPO, "image": s("Image name, e.g. team/app"),
                      "limit": i("Max items (default 100, max 500)")}, ["repo", "image"]), self.list_docker_tags),
            T("jfrog_set_property", "WRITE: set one property on an artifact or folder (not recursive).",
              schema({"repo": REPO, "path": PATH, "key": s("Property name"), "value": s("Property value")},
                     ["repo", "path", "key", "value"]),
              self.set_property, write=True, validate=self._validate_property,
              summary=lambda a: f"JFrog: set property {a.get('key')}={a.get('value')!r} on "
                                f"{a.get('repo')}/{a.get('path')}"),
            T("jfrog_copy_artifact", "WRITE: copy (promote) one file to another repository/path; never overwrites.",
              schema({"repo": REPO, "path": PATH, "target_repo": s("Target repository key"),
                      "target_path": s("Full target path including the file name")},
                     ["repo", "path", "target_repo", "target_path"]),
              self.copy_artifact, write=True, validate=self._validate_copy,
              summary=lambda a: f"JFrog: copy {a.get('repo')}/{a.get('path')} -> "
                                f"{a.get('target_repo')}/{a.get('target_path')}"),
        ]

    def check(self) -> str:
        # Not /api/system/ping: that can succeed without valid credentials.
        repos = self._c().request("GET", "/api/repositories")
        return f"authenticated as {self.conf['username']}, {len(repos)} repositories visible"


INTEGRATION = JFrog
