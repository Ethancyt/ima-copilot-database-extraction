import unittest

import ima_protocol as protocol


class ProtocolTests(unittest.TestCase):
    def test_catalog_request_groups_and_limits(self):
        request = protocol.catalog_home_request()
        self.assertEqual(request.transport_hint, "plain")
        self.assertEqual([(p["type"], p["limit"]) for p in request.payload["knowledge_base_list_req"]["params"]],
                         [(1001, 20), (1002, 20), (1004, 20), (1005, 50)])

    def test_catalog_distinct_ids_and_deduplication(self):
        item = {"id": "display-id", "knowledge_base_id": "api-id", "root_folder_id": "root-id", "basic_info": {"name": "Research"}}
        value = {"data": {"results": [{"type": 1001, "knowledge_base_list": [item, item], "is_end": False, "next_cursor": "next"}]}}
        result = protocol.normalize_knowledge_bases(value)
        self.assertEqual(len(result["knowledge_bases"]), 1)
        self.assertEqual(result["knowledge_bases"][0]["api_knowledge_base_id"], "api-id")
        self.assertEqual(result["knowledge_bases"][0]["root_folder_id"], "root-id")
        self.assertEqual(result["pending_groups"], [{"type": 1001, "cursor": "next"}])

    def test_catalog_continuation_and_root_selection(self):
        self.assertEqual(protocol.knowledge_base_page_request(1005, "next").payload["params"][0]["limit"], 10)
        root = protocol.folder_request("kb", root_folder_id="root")
        self.assertEqual(root.payload["folder_id"], "root")
        child = protocol.folder_request("kb", root_folder_id="root", folder_id="child", cursor="next")
        self.assertEqual(child.payload["folder_id"], "child")
        self.assertEqual(child.payload["limit"], 50)

    def test_pdf_folder_note_and_web_are_distinct(self):
        items = [{"media_id": "pdf1", "name": "Report.PDF", "media_type": 1},
                 {"folder_info": {"folder_id": "f1", "name": "Folder"}},
                 {"media_id": "note", "name": "Note.pdf", "media_type": 11},
                 {"media_id": "web", "name": "Page.pdf", "media_type": 6}]
        result = protocol.normalize_catalog_page({"knowledge_list": items, "is_end": True}, "parent")
        self.assertEqual([n["kind"] for n in result["nodes"]], ["attachment", "folder", "notebook", "web"])
        self.assertEqual([n["pdf_candidate"] for n in result["nodes"]], [True, False, False, False])
        self.assertEqual(result["nodes"][0]["parent_id"], "parent")
        self.assertEqual(result["nodes"][0]["access_state"], "unverified")

    def test_nested_aliases_and_share_identity(self):
        node = protocol.normalize_node({"mediaInfo": {"mediaId": "m", "mimeType": "application/pdf", "shareId": "share", "sourceKnowledgeBaseId": "source"}, "fileName": "Report"})
        self.assertTrue(node["pdf_candidate"])
        request = protocol.fresh_media_request("kb", node["media_id"], share_id=node["share_id"], source_knowledge_base_id=node["source_knowledge_base_id"])
        self.assertEqual(request.transport_hint, "native-secure")
        self.assertEqual(request.payload["share_id"], "share")
        self.assertEqual(request.payload["source_knowledge_base_id"], "source")

    def test_missing_cursor_or_completion_is_error(self):
        for flags in ({"is_end": False}, {}, {"is_end": "false"}, {"is_end": True, "has_more": True}):
            with self.assertRaises(protocol.ProtocolError):
                protocol.normalize_catalog_page({"knowledge_list": [], **flags})

    def test_invalid_nodes_report_partial(self):
        result = protocol.normalize_catalog_page({"result": {"knowledge_list_rsp": {"knowledge_list": [None, {"name": "Missing ID"}], "is_end": True}}})
        self.assertFalse(result["complete_page"])
        self.assertEqual(result["omitted_items"], 2)

    def test_cursor_cycles(self):
        guard = protocol.CursorGuard()
        guard.advance(None, "a")
        guard.advance("a", "b")
        with self.assertRaises(protocol.ProtocolError):
            guard.advance("b", "a")

    def test_business_error_not_empty_catalog(self):
        with self.assertRaises(protocol.ProtocolError):
            protocol.normalize_catalog_page({"code": 600001, "knowledge_list": [], "is_end": True})

    def test_read_request_validation(self):
        with self.assertRaises(protocol.ProtocolError):
            protocol.permission_request("")
        with self.assertRaises(protocol.ProtocolError):
            protocol.knowledge_base_page_request(9999, "next")
        self.assertEqual(protocol.permission_request("media").payload, {"media_id": "media"})


if __name__ == "__main__":
    unittest.main()
