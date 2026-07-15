import io
import os
import tempfile
import unittest
from pathlib import Path


TEST_DATA = tempfile.TemporaryDirectory()
os.environ["INDEXTTS2_VOICE_DATA_DIR"] = TEST_DATA.name
os.environ["INDEXTTS2_SKIP_LEGACY_MIGRATION"] = "1"

import creator_paths
import mac_web_app
from multipart_form import parse_multipart


class HeaderMap(dict):
    pass


class MultipartTests(unittest.TestCase):
    def test_fields_and_binary_upload(self):
        boundary = "codex-boundary"
        binary = b"RIFF\x00\x01\xffWAVE"
        body = (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="title"\r\n\r\n'
            "测试标题\r\n"
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="reference_audio"; filename="voice.wav"\r\n'
            "Content-Type: audio/wav\r\n\r\n"
        ).encode("utf-8") + binary + f"\r\n--{boundary}--\r\n".encode("utf-8")
        headers = HeaderMap({
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Content-Length": str(len(body)),
        })
        form = parse_multipart(io.BytesIO(body), headers)
        self.assertEqual(form.getfirst("title"), "测试标题")
        upload = form["reference_audio"]
        self.assertEqual(upload.filename, "voice.wav")
        self.assertEqual(upload.file.read(), binary)

    def test_rejects_oversized_upload(self):
        headers = HeaderMap({
            "Content-Type": "multipart/form-data; boundary=x",
            "Content-Length": "20",
        })
        with self.assertRaises(ValueError):
            parse_multipart(io.BytesIO(b""), headers, max_bytes=10)


class ConfigTests(unittest.TestCase):
    def test_official_24_item_template_is_preserved(self):
        official = list(range(24))
        self.assertEqual(mac_web_app.normalize_inputs_template(official), official)

    def test_custom_25_item_template_is_preserved(self):
        custom = list(range(25))
        self.assertEqual(mac_web_app.normalize_inputs_template(custom), custom)

    def test_default_template_matches_official_24_item_contract(self):
        self.assertEqual(len(mac_web_app.DEFAULT_CONFIG["inputs_template"]), 24)

    def test_default_emotion_weight(self):
        self.assertEqual(mac_web_app.DEFAULT_CONFIG["emotion_weight"], 0.90)


class PathSecurityTests(unittest.TestCase):
    def test_output_stays_inside_project(self):
        valid = mac_web_app.resolve_project_output("20260715_120000", ["segment_audio", "001.wav"])
        self.assertIsNotNone(valid)
        self.assertIn(mac_web_app.RUNS_DIR.resolve(), valid.parents)

    def test_output_rejects_traversal(self):
        self.assertIsNone(mac_web_app.resolve_project_output("20260715_120000", ["..", "config.json"]))
        self.assertIsNone(mac_web_app.resolve_project_output("..", ["config.json"]))


class DataLocationTests(unittest.TestCase):
    def test_support_override(self):
        self.assertEqual(creator_paths.support_root(), Path(TEST_DATA.name).resolve())
        self.assertTrue(str(mac_web_app.CONFIG_PATH).startswith(str(Path(TEST_DATA.name).resolve())))


if __name__ == "__main__":
    unittest.main()
