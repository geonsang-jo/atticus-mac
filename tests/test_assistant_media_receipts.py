"""The media receipt is distinct from Aside's console and system notices."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from assistant.media import AsideMedia, _receipt


PREFIX = "ATTICUS_MEDIA_RECEIPT_V1 "
RECEIPT = {"op": "open", "ok": True, "url": "https://www.youtube.com/"}
DETACHED = (
    "[system] last tab detached from this session; the original browser tab remains open and is still "
    "listed in `listBrowserTabs()`, so attaching and closing it again only detaches it again. "
    "`page` is now null. call openTab(url) to open a new one."
)
EMPTY = "[system] no current open tabs in this session."


def payload(receipt=RECEIPT):
    return json.dumps({"atticusMedia": receipt})


def cli(*texts, **run_fields):
    return json.dumps({"run": {
        "content": [{"type": "text", "text": text} for text in texts],
        "error": None, **run_fields,
    }})


class MediaReceiptTests(unittest.TestCase):
    def test_framed_result_survives_merged_system_notices(self):
        output = cli(EMPTY + "\n" + PREFIX + payload() + "\n" + DETACHED + "\n" + EMPTY)
        self.assertEqual(_receipt(output), RECEIPT)

    def test_framed_result_survives_separate_system_content_items(self):
        output = cli(PREFIX + payload(), DETACHED, EMPTY)
        self.assertEqual(_receipt(output), RECEIPT)

    def test_mcp_content_envelope_uses_the_same_receipt_contract(self):
        output = json.dumps({"content": [{"type": "text", "text": PREFIX + payload()}],
                             "isError": False})
        self.assertEqual(_receipt(output), RECEIPT)

    def test_legacy_direct_and_console_receipts_remain_readable(self):
        for output in (payload(), cli(payload())):
            with self.subTest(output=output):
                self.assertEqual(_receipt(output), RECEIPT)

    def test_multiple_or_competing_receipts_are_rejected(self):
        for second in (PREFIX + payload(), PREFIX + payload({**RECEIPT, "ok": False}), payload()):
            with self.subTest(second=second):
                self.assertIsNone(_receipt(cli(PREFIX + payload(), second)))

    def test_invalid_or_missing_frame_payload_is_rejected(self):
        for text in (PREFIX, PREFIX + "{", PREFIX + "null", PREFIX + "{}",
                     PREFIX + '{"atticusMedia":false}',
                     EMPTY, "unrelated console output"):
            with self.subTest(text=text):
                self.assertIsNone(_receipt(cli(text)))

    def test_unrecognized_console_output_cannot_be_hidden_next_to_a_receipt(self):
        for extra in ('{"otherResult":true}', '{"error":"execution failed"}',
                      "unexpected execution failure", "[system] execution failed.",
                      PREFIX + "{not-json}"):
            with self.subTest(extra=extra):
                self.assertIsNone(_receipt(cli(PREFIX + payload(), extra)))

    def test_transport_errors_at_each_envelope_level_are_rejected(self):
        content = [{"type": "text", "text": PREFIX + payload()}]
        for output in (
            {"run": {"content": content, "error": "execution failed"}},
            {"run": {"content": content, "error": None}, "isError": True},
            {"run": {"content": content, "error": None}, "error": "execution failed"},
            {"run": {"content": content, "isError": True}},
            {"run": {"content": [*content, {"type": "text", "text": "[system] Failed.",
                                              "isError": True}]}},
            {"run": {"content": [*content, {"type": "error", "text": "failed"}]}},
        ):
            with self.subTest(output=output):
                self.assertIsNone(_receipt(json.dumps(output)))

    def test_action_failure_receipt_is_preserved_for_local_diagnostics(self):
        receipt = {"op": "pause", "ok": False, "error": "unloaded"}
        self.assertEqual(_receipt(cli(PREFIX + payload(receipt))), receipt)

    def test_success_receipt_cannot_include_an_error(self):
        for fields in ({"error": "browser"}, {"error": False}, {"isError": True}):
            for output in (payload({**RECEIPT, **fields}), cli(PREFIX + payload({**RECEIPT, **fields}))):
                with self.subTest(fields=fields, output=output):
                    self.assertIsNone(_receipt(output))

    def test_ambiguous_json_keys_and_receipt_envelopes_are_rejected(self):
        for output in (
            '{"atticusMedia":{"op":"open"},"atticusMedia":{"op":"pause"}}',
            cli(PREFIX + '{"atticusMedia":{"op":"open","ok":false,"ok":true}}'),
            json.dumps({"run": {"content": [{"type": "text", "text": PREFIX + payload()}]},
                        "atticusMedia": RECEIPT}),
        ):
            with self.subTest(output=output):
                self.assertIsNone(_receipt(output))

    def test_non_text_corrupt_and_oversized_stdout_are_rejected(self):
        for output in (None, b"{}", "not-json", "[]", " " * 262_145,
                       cli(PREFIX + payload(), **{"content": [{"type": "text", "text": None}]})):
            with self.subTest(output_type=type(output).__name__):
                self.assertIsNone(_receipt(output))

    def test_request_rejects_wrong_operation_and_oversized_transport_output(self):
        with tempfile.TemporaryDirectory() as directory:
            for stdout in (cli(PREFIX + payload({**RECEIPT, "op": "pause"})),
                           " " * 262_145):
                with self.subTest(size=len(stdout)):
                    def transport(args, **kwargs):
                        return subprocess.CompletedProcess(args, 0, stdout, "")
                    adapter = AsideMedia(transport=transport, state_path=Path(directory) / "media.json")
                    self.assertIsNone(adapter._request({"op": "open", "url": RECEIPT["url"]}))


if __name__ == "__main__":
    unittest.main()
