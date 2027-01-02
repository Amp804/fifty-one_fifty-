from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest

from PIL import Image

from library_manager.metadata_discovery import (
    bounded_sample, date_role, extract_batch, field_kind, filename_candidates, profile_candidates, summarize,
)


class MetadataDiscoveryTests(unittest.TestCase):
    def test_observed_filename_structure_is_candidate_only(self):
        values = filename_candidates("username_1784137497_3941952544908982761_33789848.webp")
        self.assertIn("account_username_candidate", [v["kind"] for v in values])
        self.assertEqual(1, sum(v["kind"] == "timestamp_candidate" for v in values))
        self.assertIn("3941952544908982761", [v["raw"] for v in values if v["kind"] == "numeric_identifier_candidate"])
        self.assertTrue(all(v.get("date_role") != "verified_posting" for v in values))

    def test_dates_uuid_custom_rule_and_url_candidates(self):
        values = filename_candidates("Jane_20240718_550e8400-e29b-41d4-a716-446655440000_1710000000000.jpg",
                                     custom_rules=[("name", r"^(?P<value>Jane)_", "name_or_alias_candidate")])
        self.assertIn("filename_date_candidate", [v["kind"] for v in values])
        self.assertIn("uuid_candidate", [v["kind"] for v in values])
        self.assertIn("name_or_alias_candidate", [v["kind"] for v in values])
        urls = profile_candidates("See https://www.instagram.com/example.person/ and https://example.org/no", "XMP:Description")
        self.assertEqual(1, len(urls))
        self.assertEqual("example.person", urls[0]["candidate_handle"])
        self.assertEqual("unreviewed", urls[0]["status"])
        shifted = filename_candidates("photo_1710000000.jpg", timezone_name="-05:00")
        self.assertTrue(next(v["local"].endswith("-05:00") for v in shifted if v["kind"] == "timestamp_candidate"))

    def test_windows_field_mapping(self):
        self.assertEqual("title", field_kind("EXIF:XPTitle"))
        self.assertEqual("keywords", field_kind("EXIF:XPKeywords"))
        self.assertEqual("comment", field_kind("EXIF:XPComment"))
        self.assertEqual("author", field_kind("EXIF:XPAuthor"))
        self.assertEqual("capture_candidate", date_role("ExifIFD:DateTimeOriginal"))
        self.assertEqual("modification_candidate", date_role("System:FileModifyDate"))

    def test_semantic_overlap_remains_a_review_signal(self):
        record = {"path": "example.jpg", "filename_candidates": [], "profile_candidates": [],
                  "embedded_uuid_candidates": [], "errors": [], "observations": [
                      {"source_file": "example.jpg", "source_kind": "embedded", "field": "IFD0:XPKeywords", "kind": "keywords", "raw": "one"},
                      {"source_file": "example.jpg", "source_kind": "embedded", "field": "XMP-dc:Subject", "kind": "keywords", "raw": "two"},
                  ]}
        summary = summarize([record], 1)
        self.assertEqual(1, summary["potentially_conflicting_semantic_field_files"]["keywords"])

    def test_bounded_sample_and_exiftool_are_read_only(self):
        executable = shutil.which(os.getenv("LIBRARY_MANAGER_EXIFTOOL") or "exiftool")
        if not executable: self.skipTest("ExifTool not installed")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            first = root / "one"
            second = root / "two"
            first.mkdir(); second.mkdir()
            image = first / "example_1710000000.jpg"
            Image.new("RGB", (4, 4), "red").save(image)
            other = second / "plain.png"
            Image.new("RGB", (4, 4), "blue").save(other)
            sidecar = image.with_suffix(".xmp")
            sidecar.write_text('''<?xpacket begin="" id="W5M0MpCehiHzreSzNTczkc9d"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
<rdf:Description rdf:about="" xmlns:dc="http://purl.org/dc/elements/1.1/">
<dc:title><rdf:Alt><rdf:li xml:lang="x-default">Synthetic title</rdf:li></rdf:Alt></dc:title>
<dc:description><rdf:Alt><rdf:li xml:lang="x-default">https://instagram.com/syntheticuser</rdf:li></rdf:Alt></dc:description>
</rdf:Description></rdf:RDF></x:xmpmeta>''', encoding="utf-8")
            before = [(p.read_bytes(), p.stat().st_mtime_ns) for p in (image, other, sidecar)]
            selected, walk = bounded_sample([root], limit=2)
            self.assertEqual({image, other}, set(selected))
            self.assertLessEqual(walk["directories_visited"], 600)
            records = extract_batch(selected, exiftool=executable)
            tagged = next(r for r in records if r["path"] == str(image))
            self.assertTrue(any(o["source_kind"] == "xmp_sidecar" and o["kind"] == "title" for o in tagged["observations"]))
            self.assertTrue(tagged["profile_candidates"])
            self.assertEqual(before, [(p.read_bytes(), p.stat().st_mtime_ns) for p in (image, other, sidecar)])
            self.assertEqual(2, summarize(records, 1)["sample_size"])

    def test_rejects_unbounded_batch(self):
        with self.assertRaises(ValueError):
            extract_batch([Path("absent.jpg")] * 65)


if __name__ == "__main__":
    unittest.main()
