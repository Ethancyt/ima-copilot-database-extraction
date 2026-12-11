"""Independent Python request descriptions and metadata parsing from static analysis.

This module performs NO network calls and provides NO authentication/crypto bridge.
Transport hints describe observed Panda behavior, not a public IMA API guarantee.
"""
from dataclasses import dataclass
from typing import Any


class ProtocolError(ValueError):
    pass


@dataclass(frozen=True)
class ReadRequest:
    path: str
    payload: dict[str, Any]
    transport_hint: str = "plain"


RELATIONS = {1001: "owned", 1002: "shared", 1004: "subscribed", 1005: "subscribed"}


def _text(*values, limit=512):
    for value in values:
        if isinstance(value, (str, int)) and not isinstance(value, bool):
            value = str(value).strip()
            if value and len(value) <= limit:
                return value
    return None


def _required(value, label, limit=512):
    result = _text(value, limit=limit)
    if result is None:
        raise ProtocolError(f"Missing or invalid {label}")
    return result


def _record(value):
    return value if isinstance(value, dict) else {}


def _first(data, *names):
    return next((data[name] for name in names if data.get(name) is not None), None)


def _unwrap(value, page=False):
    if not isinstance(value, dict):
        raise ProtocolError("Expected a JSON object")
    for key in ("code", "retcode", "ret"):
        if key in value and str(value[key]) != "0":
            raise ProtocolError("IMA response reports a business error")
    for key in ("data", "result"):
        if isinstance(value.get(key), dict):
            value = value[key]
            break
    names = ("list_rsp", "listRsp", "knowledge_list_rsp", "knowledgeListRsp", "knowledge_list_result") if page else ("list_rsp", "listRsp")
    for key in names:
        if isinstance(value.get(key), dict):
            return value[key]
    return value


def _pagination(value):
    end = _first(value, "is_end", "isEnd")
    more = _first(value, "has_more", "hasMore")
    if end is not None and not isinstance(end, bool) or more is not None and not isinstance(more, bool):
        raise ProtocolError("Invalid pagination flags")
    if end is None and more is None:
        raise ProtocolError("Pagination completion is unknown")
    if end is not None and more is not None and end == more:
        raise ProtocolError("Conflicting pagination flags")
    if end is False or more is True:
        return _required(_first(value, "next_cursor", "nextCursor", "next", "cursor", "next_cursor_str", "nextCursorStr"), "continuation cursor", 2048)
    return None


def catalog_home_request():
    return ReadRequest("/cgi-bin/knowledge_tab_reader/get_home_page_data", {
        "need_folder_number": True, "need_first_knowledge_base": False,
        "knowledge_list_req": {"need_default_cover": False, "sort_type": 0, "limit": 50, "cursor": ""},
        "knowledge_base_list_req": {"params": [
            {"type": kind, "cursor": "", "limit": 50 if kind == 1005 else 20}
            for kind in RELATIONS
        ]},
    })


def knowledge_base_page_request(group_type, cursor):
    if group_type not in RELATIONS:
        raise ProtocolError("Unsupported knowledge-base group")
    return ReadRequest("/cgi-bin/knowledge_tab_reader/get_knowledge_base_list", {
        "params": [{"type": group_type, "cursor": _required(cursor, "cursor"), "limit": 10}],
    })


def folder_request(knowledge_base_id, *, root_folder_id=None, folder_id=None, cursor="", updated_first=False):
    kb = _required(knowledge_base_id, "knowledge base ID", 256)
    folder = _required(folder_id or root_folder_id or kb, "folder ID")
    if cursor:
        cursor = _required(cursor, "cursor", 2048)
    return ReadRequest("/cgi-bin/knowledge_tab_reader/get_knowledge_list", {
        "sort_type": 9 if updated_first else 0, "need_default_cover": True,
        "knowledge_base_id": kb, "folder_id": folder, "cursor": cursor,
        "limit": 50, "version": "", "ext_info": {},
    })


def permission_request(media_id):
    return ReadRequest("/cgi-bin/file_manager/check_media_access_perm", {
        "media_id": _required(media_id, "media ID"),
    })


def fresh_media_request(knowledge_base_id, media_id, *, share_id=None, source_knowledge_base_id=None):
    payload = {"knowledge_base_id": _required(knowledge_base_id, "knowledge base ID", 256),
               "media_id": _required(media_id, "media ID")}
    for name, value in (("share_id", share_id), ("source_knowledge_base_id", source_knowledge_base_id)):
        if value is not None:
            payload[name] = _required(value, name)
    return ReadRequest("/cgi-bin/s/file_manager/get_media", payload, "native-secure")


def normalize_knowledge_bases(value):
    """Return metadata and separate group cursors; do not conflate list/root/API IDs."""
    page = _unwrap(value)
    groups = _first(page, "results", "list", "items", "knowledge_base_groups", "knowledgeBaseGroups")
    if not isinstance(groups, list):
        raise ProtocolError("Knowledge-base groups are missing")
    output, pending, seen = [], [], set()
    for group in groups:
        if not isinstance(group, dict):
            raise ProtocolError("Invalid knowledge-base group")
        kind = group.get("type")
        if isinstance(kind, str) and kind.isdigit():
            kind = int(kind)
        if not isinstance(kind, int) or kind not in RELATIONS:
            continue
        items = _first(group, "knowledge_base_list", "knowledgeBaseList", "list", "items")
        if not isinstance(items, list):
            raise ProtocolError("Knowledge-base list is missing")
        for item in items:
            if not isinstance(item, dict):
                raise ProtocolError("Invalid knowledge-base entry")
            identity = _required(item.get("id"), "catalog ID", 256)
            if identity in seen:
                continue
            seen.add(identity)
            basic = _record(_first(item, "basic_info", "basicInfo"))
            info = _record(_first(item, "knowledge_base_info", "knowledgeBaseInfo"))
            sources = (item, basic, info)
            api_id = _text(*[_first(s, "knowledge_base_id", "knowledgeBaseId") for s in sources], limit=256)
            root_id = _text(*[_first(s, "root_folder_id", "rootFolderId", "folder_id", "folderId") for s in sources], identity)
            output.append({"id": identity, "name": _text(basic.get("name")) or "Unnamed KB",
                           "relation_type": RELATIONS[kind], "api_knowledge_base_id": api_id,
                           "root_folder_id": root_id})
        cursor = _pagination(group)
        if cursor is not None:
            pending.append({"type": kind, "cursor": cursor})
    return {"knowledge_bases": output, "pending_groups": pending}


def normalize_node(raw, parent_id=None):
    if not isinstance(raw, dict):
        raise ProtocolError("Invalid catalog node")
    basic = _record(_first(raw, "basic_info", "basicInfo"))
    media = _record(_first(raw, "media_info", "mediaInfo"))
    file = _record(_first(raw, "file_info", "fileInfo"))
    folder = _record(_first(raw, "folder_info", "folderInfo") or _first(media, "folder_info", "folderInfo"))
    permission = _record(_first(raw, "permission_info", "permissionInfo"))
    sources = (raw, basic, media, file)
    media_type = next((_first(s, "media_type", "mediaType") for s in sources if _first(s, "media_type", "mediaType") is not None), None)
    try:
        media_type = int(media_type) if media_type is not None else None
    except (TypeError, ValueError):
        media_type = None
    media_id = _text(*[_first(s, "media_id", "mediaId") for s in (raw, media, file)], raw.get("id"))
    folder_id = _text(*[_first(s, "folder_id", "folderId") for s in (folder, media, raw)])
    is_folder = bool(folder or folder_id or media_type == 0 or (media_id or "").startswith("folder_")) or any(_first(s, "is_folder", "isFolder") is True for s in (raw, media))
    kind = "folder" if is_folder else {11: "notebook", 6: "web", 2: "link"}.get(media_type, "attachment")
    identity = _required(folder_id or media_id if is_folder else media_id, "node ID")
    name = _text(*[s.get(k) for s in (raw, basic, file, media, folder) for k in ("title", "name", "file_name", "fileName", "media_name", "mediaName", "source_name", "sourceName")], limit=1024) or "Unnamed"
    content_type = _text(*[s.get(k) for s in (raw, media, file) for k in ("content_type", "contentType", "mime_type", "mimeType")], limit=256)
    return {
        "id": identity, "parent_id": parent_id, "name": name, "kind": kind,
        "media_id": None if is_folder else media_id, "content_type": content_type,
        "pdf_candidate": kind == "attachment" and (name.lower().endswith(".pdf") or (content_type or "").split(";")[0].strip().lower() == "application/pdf"),
        "share_id": _text(*[_first(s, "share_id", "shareId") for s in (raw, media, permission)]),
        "source_knowledge_base_id": _text(*[_first(s, "source_knowledge_base_id", "sourceKnowledgeBaseId") for s in (raw, media)], limit=256),
        "access_state": "unverified",  # Visible metadata is not permission to download.
    }


def normalize_catalog_page(value, parent_id=None):
    page = _unwrap(value, page=True)
    items = _first(page, "knowledge_list", "knowledgeList", "list", "items", "results")
    if not isinstance(items, list) or len(items) > 500:
        raise ProtocolError("Catalog list is missing or exceeds the inspected limit")
    nodes, omitted = [], 0
    for item in items:
        try:
            nodes.append(normalize_node(item, parent_id))
        except ProtocolError:
            omitted += 1
    return {"nodes": nodes, "next_cursor": _pagination(page), "omitted_items": omitted,
            "complete_page": omitted == 0}


class CursorGuard:
    """One instance per group/folder; stop stalls/cycles rather than loop forever."""
    def __init__(self):
        self.seen = set()

    def advance(self, current, following):
        if following is None:
            return
        _required(following, "continuation cursor", 2048)
        if following == current or following in self.seen:
            raise ProtocolError("Pagination cursor stalled or cycled")
        self.seen.add(following)
