import io
import os
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from PIL import Image

from cloudflare_media import generate_cloudflare_images


class CloudflareSceneImageTests(unittest.TestCase):
    def test_generates_all_seven_scene_images(self):
        buffer = io.BytesIO()
        Image.effect_noise((768, 1344), 90).convert("RGB").save(buffer, format="JPEG", quality=90)
        response = Mock()
        response.status_code = 200
        response.ok = True
        response.headers = {"content-type": "image/jpeg"}
        response.content = buffer.getvalue()

        data = {
            "title": "Test devotional video",
            "video_profile": "bhakti",
            "slides": [f"scene {i}" for i in range(7)],
            "visual_queries": [f"real devotional scene {i}" for i in range(7)],
        }
        with TemporaryDirectory() as tmp, patch.dict(
            os.environ,
            {"CLOUDFLARE_IMAGE_WORKER_URL": "https://worker.invalid", "CLOUDFLARE_IMAGE_TOKEN": "test"},
        ), patch("cloudflare_media.requests.post", return_value=response) as post:
            paths = generate_cloudflare_images(data, tmp)
            self.assertEqual(len(paths), 7)
            self.assertEqual(post.call_count, 7)
            self.assertTrue(all(path is not None and path.is_file() for path in paths))
            self.assertTrue(paths[6].name.endswith("07.jpg"))


if __name__ == "__main__":
    unittest.main()
