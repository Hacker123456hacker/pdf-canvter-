"""Cloudflare Workers AI image generation for every video scene."""
import os
import time
from pathlib import Path

import requests
from PIL import Image


def generate_cloudflare_images(data, work_dir):
    """Generate and validate one image per scene; retry transient and invalid responses."""
    endpoint = os.getenv("CLOUDFLARE_IMAGE_WORKER_URL", "").strip()
    token = os.getenv("CLOUDFLARE_IMAGE_TOKEN", "").strip()
    queries = data.get("visual_queries") or [data.get("title", "documentary scene")]
    if not endpoint or not token:
        raise RuntimeError(
            "Cloudflare Workers AI image generation is not configured. "
            "Set CLOUDFLARE_IMAGE_WORKER_URL and CLOUDFLARE_IMAGE_TOKEN; "
            "refusing to create circle/blank placeholders."
        )

    work = Path(work_dir)
    work.mkdir(parents=True, exist_ok=True)
    image_paths = []
    for index, query in enumerate(queries, 1):
        profile = str(data.get("video_profile", os.getenv("CONTENT_PROFILE", "bhakti"))).lower()
        if profile == "bhakti":
            prompt = (
                f"Create a distinct, realistic devotional photograph for scene {index} of a Hindi Hindu "
                f"spirituality video about: {query}. Show the exact main subject/action described. "
                "Respectful and culturally accurate Indian setting, authentic clothing and objects where "
                "relevant, cinematic natural lighting, rich realistic detail, vertical portrait 9:16. "
                "This must be a full photographic scene, not an icon, circle, mandala, logo, illustration, "
                "poster, text graphic, collage, or abstract background. No text or watermark."
            )
        else:
            prompt = (
                f"Create a distinct photorealistic documentary photograph for scene {index}: {query}. "
                "Show the exact main subject/action described, cinematic natural lighting, vertical "
                "portrait 9:16, no icons, circles, illustrations, text, watermark, logos, or collage."
            )
        path = work / f"cloudflare_image_{index:02d}.jpg"
        path.unlink(missing_ok=True)
        saved = False
        last_error = "unknown image generation error"
        for attempt in range(1, 4):
            try:
                response = requests.post(
                    endpoint,
                    headers={"Authorization": f"Bearer {token}"},
                    json={"prompt": prompt, "steps": 4, "width": 768, "height": 1344},
                    timeout=(15, 90),
                )
                if response.status_code in (408, 429, 500, 502, 503, 504):
                    last_error = f"HTTP {response.status_code}: {response.text[:250]}"
                    if attempt < 3:
                        print(f"Cloudflare image {index}: {last_error}; retry {attempt + 1}/3 in 4s")
                        time.sleep(4)
                        continue
                    break
                if not response.ok:
                    last_error = f"HTTP {response.status_code}: {response.text[:250]}"
                    break
                content_type = response.headers.get("content-type", "").lower()
                if not content_type.startswith("image/") or len(response.content) < 20_000:
                    last_error = f"invalid image response ({content_type}, {len(response.content)} bytes)"
                    if attempt < 3:
                        time.sleep(2)
                        continue
                    break
                path.write_bytes(response.content)
                with Image.open(path) as image:
                    image.verify()
                with Image.open(path) as image:
                    width, height = image.size
                    if width < 256 or height < 256:
                        raise ValueError(f"image dimensions too small: {width}x{height}")
                saved = True
                print(f"Cloudflare image {index}/{len(queries)} validated: {path.name} ({len(response.content)} bytes)")
                break
            except (requests.Timeout, requests.ConnectionError) as exc:
                last_error = type(exc).__name__ + ": " + str(exc)
                path.unlink(missing_ok=True)
                if attempt < 3:
                    time.sleep(4)
            except Exception as exc:
                last_error = type(exc).__name__ + ": " + str(exc)
                path.unlink(missing_ok=True)
                if attempt < 3:
                    time.sleep(2)
        if saved:
            image_paths.append(path)
        else:
            print(f"ERROR: Scene image {index} failed after 3 attempts: {last_error}")
            image_paths.append(None)

    valid = sum(path is not None and Path(path).is_file() for path in image_paths)
    print(f"Cloudflare Workers AI validated images: {valid}/{len(queries)}")
    if valid < 2:
        raise RuntimeError(
            f"Only {valid} valid scene image(s) were generated for {len(queries)} scenes. "
            "At least two real images are required; video creation stopped instead of using placeholders."
        )
    return image_paths
