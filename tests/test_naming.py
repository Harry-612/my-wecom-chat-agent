from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent.naming import clean_manual, infer_sku_from_name, plan_images, plan_videos, sanitize_sku
from agent.netdisk_ota import apply_manifest, build_manifest


def image(name: str, width: int, height: int, white: bool) -> dict:
    return {
        "file_name": name,
        "file_path": f"D:/media/{name}",
        "width": width,
        "height": height,
        "ratio": round(width / height, 4),
        "white_background": white,
        "product_candidate": white and width > 1000 and height > 1000,
    }


class ImageNamingTests(unittest.TestCase):
    def test_order_front_scene_white_dimension(self) -> None:
        files = [
            image("white2.jpg", 1600, 1600, True),
            image("front.jpg", 1600, 1600, True),
            image("scene.jpg", 1600, 1600, False),
            image("dim.jpg", 1545, 321, True),
        ]
        plan, issues = plan_images("6447NN", files)
        self.assertEqual([item["target_name"] for item in plan], [
            "6447NN-1.jpg", "6447NN-2.jpg", "6447NN-3.jpg", "6447NN-4.jpg",
        ])
        self.assertEqual(plan[0]["role"], "white_front")
        self.assertEqual(plan[1]["role"], "scene")
        self.assertEqual(plan[-1]["role"], "dimension")
        self.assertEqual(issues, [])

    def test_missing_dimension_is_reported(self) -> None:
        plan, issues = plan_images("6447NN", [image("front.jpg", 1600, 1600, True)])
        self.assertTrue(any("尺寸图" in issue for issue in issues))
        self.assertFalse(any(item["role"] == "dimension" for item in plan))

    def test_tiny_image_is_ignored(self) -> None:
        # Member8950a images are filtered before plan_images; this checks naming still
        # works when only real product images are supplied.
        plan, _ = plan_images("6447NN", [image("front.jpg", 1600, 1600, True), image("other.jpg", 1200, 1200, False)])
        self.assertEqual(len(plan), 2)
        self.assertEqual(plan[-1]["role"], "scene")

    def test_video_name(self) -> None:
        plan = plan_videos("6447NN", [{"file_path": "D:/media/a.mp4", "file_name": "a.mp4"}, {"file_path": "D:/media/b.mp4", "file_name": "b.mp4"}])
        self.assertEqual(plan[0]["target_name"], "6447NN-video.mp4")
        self.assertEqual(plan[1]["target_name"], "6447NN-video-2.mp4")


class ManualCleanupTests(unittest.TestCase):
    def _blank_pdf(self, path: Path, pages: int) -> None:
        from pypdf import PdfWriter
        writer = PdfWriter()
        for _ in range(pages):
            writer.add_blank_page(width=200, height=200)
        with path.open("wb") as handle:
            writer.write(handle)

    def test_removes_chinese_pages_from_delivery_copy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "manual.pdf"
            self._blank_pdf(source, 3)
            info = {"status": "chinese_pages", "chinese_pages": [2], "page_count": 3, "reason": ""}
            with patch("agent.naming._manual_pages", return_value=info):
                result = clean_manual(source, "6447NN", Path(tmp) / "staging")
            self.assertEqual(result["status"], "cleaned")
            delivered = Path(result["delivered_source"])
            self.assertTrue(delivered.exists())
            self.assertNotEqual(delivered, source)
            self.assertEqual(result["chinese_pages"], [2])
            self.assertTrue(result["issues"])

    def test_no_chinese_keeps_original(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "manual.pdf"
            self._blank_pdf(source, 2)
            info = {"status": "no_chinese", "chinese_pages": [], "page_count": 2, "reason": ""}
            with patch("agent.naming._manual_pages", return_value=info):
                result = clean_manual(source, "6447NN", Path(tmp) / "staging")
            self.assertEqual(result["status"], "no_chinese")
            self.assertEqual(result["delivered_source"], str(source))


class ManifestTests(unittest.TestCase):
    def test_build_and_apply_manifest_renames_and_places(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "raw.jpg"
            source.write_bytes(b"fake-jpeg")
            run = {
                "batches": [{
                    "batch_id": "B1",
                    "supplier_code": "VDBW",
                    "category": "家电",
                    "skus": [{
                        "sku": "6447NN",
                        "media": [{
                            "file_name": "raw.jpg",
                            "file_path": str(source),
                            "category": "image",
                            "sender_role": "supplier",
                            "width": 1600,
                            "height": 1600,
                            "ratio": 1.0,
                            "white_background": True,
                            "product_candidate": True,
                        }],
                    }],
                }],
            }
            manifest = build_manifest(run, str(Path(tmp) / "netdisk"), staging_dir=Path(tmp) / "staging")
            self.assertEqual(manifest[0]["file_name"], "6447NN-1.jpg")
            self.assertIn("6447NN", manifest[0]["target"])
            # The target here is a temporary folder. The SMB connection itself
            # is exercised by the netdisk authentication tests.
            with patch("agent.netdisk_ota.ensure_connection", return_value={"connected": True}):
                result = apply_manifest(manifest, confirm_write=True)
            self.assertEqual(result["copied"], 1)
            self.assertTrue(Path(manifest[0]["target"]).exists())


class SkuInferenceTests(unittest.TestCase):
    def test_variants(self) -> None:
        self.assertEqual(infer_sku_from_name("ABC123-1.jpg"), "ABC123")
        self.assertEqual(infer_sku_from_name("PD50K-1.jpg"), "PD50K")
        self.assertEqual(infer_sku_from_name("6447NN-2.jpg"), "6447NN")
        self.assertEqual(infer_sku_from_name("IQDVR-JQ-SAZ5KP5-57MPH"), "IQDVR-JQ-SAZ5KP5-57MPH")
        self.assertEqual(infer_sku_from_name("DE190L主图0919(1).rar"), "DE190L")

    def test_sanitize(self) -> None:
        self.assertEqual(sanitize_sku(" PT/2488 "), "PT-2488")


if __name__ == "__main__":
    unittest.main()
