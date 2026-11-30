#!/usr/bin/env python3
"""Free-first AI YouTube Shorts agent. Generates Hindi content, Cloudflare-only scene images, TTS, subtitles and uploads to YouTube. Missing Cloudflare images use designed placeholders; no external photo sources are used."""
import json, os, re, subprocess, sys, time
from difflib import SequenceMatcher
from pathlib import Path
from datetime import datetime

import requests
from cloudflare_media import generate_cloudflare_images
from PIL import Image, ImageDraw, ImageFont, ImageFilter
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")
WORK = ROOT / "work"
OUT = ROOT / "output"
WORK.mkdir(exist_ok=True); OUT.mkdir(exist_ok=True)


def env(name, default=""):
    return os.getenv(name, default).strip()


def cfg():
    p = Path(env("CONFIG_FILE", str(ROOT / "config.json")))
    if not p.exists(): p = ROOT / "config.example.json"
    config = json.loads(p.read_text(encoding="utf-8"))
    # Per-run Telegram overrides; empty values preserve repository defaults.
    topic = env("VIDEO_TOPIC")
    if topic:
        config.setdefault("content", {})["topic_seed"] = topic[:240]
    duration = env("VIDEO_DURATION_SECONDS")
    if duration:
        try:
            config.setdefault("content", {})["duration_seconds"] = max(30, min(60, int(duration)))
        except ValueError:
            raise RuntimeError("VIDEO_DURATION_SECONDS must be an integer from 30 to 60")
    voice = env("VIDEO_VOICE")
    if voice:
        if not re.fullmatch(r"[A-Za-z]{2,3}-[A-Za-z]{2,4}-[A-Za-z0-9_-]{2,40}", voice):
            raise RuntimeError("VIDEO_VOICE has an invalid format")
        config.setdefault("video", {})["voice"] = voice
    return config


def gemini(prompt):
    keys = list(dict.fromkeys(
        value for value in (
            env("GEMINI_API_KEY"), env("GEMINI_API_KEY_2"), env("GEMINI_API_KEY_3")
        ) if value
    ))
    if not keys:
        raise RuntimeError("Add GEMINI_API_KEY (and optionally GEMINI_API_KEY_2 / GEMINI_API_KEY_3) to GitHub Secrets.")
    primary = env("GEMINI_MODEL", "gemini-3.8-flash")
    fallbacks = [x.strip() for x in env("GEMINI_FALLBACK_MODELS", "gemini-3.5-flash,gemini-3.5-flash-lite").split(",") if x.strip()]
    models = list(dict.fromkeys([primary] + fallbacks))
    last_error = None

    # Rotate through every configured key and model on quota, overload, auth, or network errors.
    for key_index, key in enumerate(keys, 1):
        for model in models:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            for attempt in range(1, 3):
                try:
                    response = requests.post(
                        url,
                        json={"contents": [{"parts": [{"text": prompt}]}]},
                        headers={"x-goog-api-key": key},
                        timeout=(12, 75),
                    )
                    response.raise_for_status()
                    body = response.json()
                    candidates = body.get("candidates") or []
                    if not candidates:
                        feedback = body.get("promptFeedback", {})
                        raise RuntimeError(f"Gemini {model} returned no candidate: {feedback or body}")
                    print(f"Gemini key slot {key_index}, model used: {model}")
                    content = candidates[0].get("content") or {}
                    parts = content.get("parts") or []
                    generated = next((part.get("text") for part in parts if isinstance(part, dict) and part.get("text")), None)
                    if not generated:
                        last_error = RuntimeError(f"Gemini {model} returned an empty or blocked candidate")
                        print(f"Gemini key slot {key_index}, model {model} returned no text; switching fallback.")
                        break
                    return generated
                except (requests.Timeout, requests.ConnectionError, requests.HTTPError) as exc:
                    last_error = exc
                    status = exc.response.status_code if isinstance(exc, requests.HTTPError) and exc.response is not None else None
                    if isinstance(exc, requests.HTTPError) and exc.response is not None:
                        try:
                            detail = exc.response.json()
                        except ValueError:
                            detail = exc.response.text
                        detail_text = json.dumps(detail, ensure_ascii=False) if isinstance(detail, (dict, list)) else str(detail)
                        # Never print the request URL (it contains the API key); redact key-like values too.
                        detail_text = re.sub(r"AIza[0-9A-Za-z_-]{20,}", "[REDACTED_API_KEY]", detail_text)
                        print(f"Gemini API response details (HTTP {status}): {detail_text[:1500]}")
                    if isinstance(exc, requests.HTTPError) and status not in (400, 401, 403, 404, 408, 429, 500, 502, 503, 504):
                        raise
                    # A quota/auth/model error should immediately try the next option.
                    if status in (400, 401, 403, 404, 429):
                        print(f"Gemini key slot {key_index}, model {model} returned HTTP {status}; switching fallback.")
                        break
                    if attempt < 2:
                        print(f"Gemini key slot {key_index}, model {model} temporary error (attempt {attempt}/2): {exc}. Retrying in 4s...")
                        time.sleep(4)
                except RuntimeError as exc:
                    last_error = exc
                    break

    raise RuntimeError(
        f"Gemini generation failed with {len(keys)} configured key(s) and models "
        f"({', '.join(models)}). Last error: {last_error}"
    ) from last_error

def openrouter_generate(prompt):
    """Last-resort text generation through OpenRouter when Gemini options fail."""
    api_key = env("OPENROUTER_API_KEY")
    if not api_key:
        raise RuntimeError("OpenRouter fallback is not configured.")
    model = env("OPENROUTER_MODEL") or "openrouter/auto"
    response = requests.post(
        "https://openrouter.ai/api/v1/chat/completions",
        headers={"Authorization": "Bearer " + api_key, "Content-Type": "application/json",
                 "HTTP-Referer": "https://github.com", "X-Title": "Bhakti Video Automation"},
        json={"model": model, "messages": [
            {"role": "system", "content": "Return only valid JSON and follow the requested schema."},
            {"role": "user", "content": prompt}], "temperature": 0.7},
        timeout=(15, 120),
    )
    if not response.ok:
        detail = re.sub(r"(?i)(sk-or-v1-[A-Za-z0-9_-]{12,})", "[REDACTED_API_KEY]", response.text[:800])
        raise RuntimeError("OpenRouter HTTP " + str(response.status_code) + ": " + detail)
    body = response.json()
    choices = body.get("choices") or []
    message = (choices[0].get("message") or {}) if choices else {}
    generated = message.get("content")
    if isinstance(generated, list):
        generated = "".join(str(part.get("text", "")) for part in generated if isinstance(part, dict))
    if not isinstance(generated, str) or not generated.strip():
        raise RuntimeError("OpenRouter returned an empty response")
    print("OpenRouter fallback model used: " + str(body.get("model") or model))
    return generated.strip()


def groq_generate(prompt):
    """Final text-generation fallback using Groq's OpenAI-compatible API."""
    api_key = env("GROQ_API_KEY")
    if not api_key:
        raise RuntimeError("Groq fallback is not configured.")
    model = env("GROQ_MODEL") or "llama-3.3-70b-versatile"
    response = requests.post(
        "https://api.groq.com/openai/v1/chat/completions",
        headers={"Authorization": "Bearer " + api_key, "Content-Type": "application/json"},
        json={"model": model, "messages": [
            {"role": "system", "content": "Return only valid JSON and follow the requested schema."},
            {"role": "user", "content": prompt}], "temperature": 0.7},
        timeout=(15, 120),
    )
    if not response.ok:
        detail = re.sub(r"(?i)(gsk_[A-Za-z0-9_-]{12,})", "[REDACTED_API_KEY]", response.text[:800])
        raise RuntimeError("Groq HTTP " + str(response.status_code) + ": " + detail)
    body = response.json()
    choices = body.get("choices") or []
    message = (choices[0].get("message") or {}) if choices else {}
    generated = message.get("content")
    if not isinstance(generated, str) or not generated.strip():
        raise RuntimeError("Groq returned an empty response")
    print("Groq fallback model used: " + str(body.get("model") or model))
    return generated.strip()


def parse_gemini_json(raw):
    """Parse Gemini JSON despite optional markdown fences or surrounding prose."""
    text = (raw or "").strip()
    text = re.sub(r"^\s*```(?:json)?\s*", "", text, flags=re.I)
    text = re.sub(r"\s*```\s*$", "", text)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("Gemini response did not contain a JSON object")
    data = json.loads(text[start:end + 1])
    for key in ("title", "narration", "slides"):
        if not data.get(key):
            raise ValueError("Gemini response missing required field: " + key)
    if not isinstance(data["slides"], list) or not all(isinstance(x, str) and x.strip() for x in data["slides"]):
        raise ValueError("Gemini slides must be a non-empty list of text strings")
    if not isinstance(data.get("tags", []), list):
        data["tags"] = []
    if not isinstance(data.get("visual_queries", []), list):
        data["visual_queries"] = []
    return data


def read_topic_history():
    path = ROOT / "topic_history.json"
    if not path.exists():
        return {"topics": [], "music_rotation": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("topic history must be an object")
        data.setdefault("topics", [])
        data.setdefault("music_rotation", {})
        return data
    except Exception as exc:
        print("WARNING: topic history could not be read:", type(exc).__name__)
        return {"topics": [], "music_rotation": {}}


def topic_title(item):
    return str(item.get("title", "")) if isinstance(item, dict) else str(item)


def topic_is_duplicate(candidate, previous):
    def words(value):
        # Python's Unicode \w splits Devanagari vowel marks; split on whitespace
        # and strip punctuation so full Hindi words remain intact.
        punctuation = ".,!?;:|()[]{}'\"।…—-"
        stop = {"भगवान", "श्री", "कथा", "महत्व", "और", "का", "की", "के", "में", "एक", "कैसे", "क्यों", "क्या", "है", "हैं", "जानिए", "इसका", "the", "and", "how", "why"}
        return {x.strip(punctuation) for x in str(value).lower().split()
                if len(x.strip(punctuation)) > 1 and x.strip(punctuation) not in stop}
    new_words = words(candidate)
    for item in previous[-80:]:
        old_title = topic_title(item)
        old_words = words(old_title)
        if not new_words or not old_words:
            continue
        overlap = len(new_words & old_words) / max(1, min(len(new_words), len(old_words)))
        similarity = SequenceMatcher(None, re.sub(r"\s+", "", str(candidate).lower()), re.sub(r"\s+", "", old_title.lower())).ratio()
        if similarity >= 0.70 or (overlap >= 0.60 and len(new_words & old_words) >= 3):
            return True, old_title
    return False, ""


def generate_text_with_fallback(prompt):
    try:
        return gemini(prompt)
    except Exception as gemini_error:
        if not env("OPENROUTER_API_KEY") and not env("GROQ_API_KEY"):
            raise
        print("Gemini options exhausted (" + type(gemini_error).__name__ + "); trying configured fallback.")
        try:
            return openrouter_generate(prompt)
        except Exception as openrouter_error:
            if not env("GROQ_API_KEY"):
                raise
            print("OpenRouter failed (" + type(openrouter_error).__name__ + "); trying Groq.")
            return groq_generate(prompt)


def record_topic_and_music(data, category, music_path):
    history = read_topic_history()
    topics = history.get("topics", [])
    topics.append({
        "title": str(data.get("title", ""))[:180],
        "date": datetime.now().astimezone().isoformat(timespec="minutes"),
        "music": music_path.name if music_path else "",
        "category": category,
    })
    history["topics"] = topics[-100:]
    rotation = history.setdefault("music_rotation", {})
    rotation["all_tracks"] = int(rotation.get("all_tracks", 0)) + 1
    (ROOT / "topic_history.json").write_text(json.dumps(history, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def make_content(c):
    profile=env("CONTENT_PROFILE","bhakti").lower()
    # Bhakti videos must always use natural Hindi written in Devanagari.
    # English is reserved only for visual_queries, which are image-generation prompts.
    lang = "Hindi written only in Devanagari script" if profile == "bhakti" else c["content"].get("language","hi")
    if profile == "bhakti":
        niche="Hindi devotional and spiritual content: bhajans, aarti, mantra meaning, festival traditions, stories from Hindu scriptures and practical values"
        profile_rules="""Keep the tone respectful, peaceful and devotional. Choose a different bhakti topic each day: aarti, bhajan meaning, mantra meaning, festival tradition, or a short story/value from a Hindu scripture. Attribute scripture-based stories carefully; do not invent quotations, verses, miracles, historical facts, or claims. Do not present generated lyrics as traditional lyrics. Avoid asking viewers to pay, donate, or perform unsafe rituals."""
        category_id="22"
    else:
        niche="Hindi technology, AI tools, smartphones, internet, useful apps, cybersecurity awareness and digital skills"
        profile_rules="""Keep the tone practical, clear and exciting. Choose a different useful technology topic each day, prioritizing AI tools, Android/mobile tips, internet safety, useful apps and digital skills. Verify product names and avoid fabricated features, fake news, or unsafe hacking instructions."""
        category_id="28"
    seed=c["content"].get("topic_seed","")
    avoid=", ".join(c["content"].get("avoid_topics",[])) or "none"
    history = read_topic_history()
    recent_titles = [topic_title(x) for x in history.get("topics", [])[-80:] if topic_title(x)]
    recent_topics_text = "\n".join("- " + title for title in recent_titles) or "none"
    target_seconds=max(30,min(60,int(c["content"].get("duration_seconds",60))))
    prompt=f'''Create ONE original short-form YouTube video in {lang} for the niche: {niche}.
Video profile: {profile}. {profile_rules}
LANGUAGE RULE (MANDATORY): For the Bhakti profile, write title, description, tags, narration, and every slide caption entirely in natural Hindi using Devanagari script. Do not write these fields in English or Hinglish. Use simple spoken Hindi that Indian viewers can understand. Do not mix English words into Hindi sentences unless a proper name has no natural Hindi form. The ONLY field allowed to contain English is visual_queries, because it is used for image generation.
No daily topic will be supplied, so choose a fresh, specific and useful topic yourself. Never repeat a topic, story, lesson, mantra, angle, or wording from the recent history below. Pick a genuinely different subject and explain it with specific details.
Topic hint (optional): {seed or "none"}. Avoid: {avoid}.
RECENTLY USED TOPICS — DO NOT REPEAT OR REPHRASE THESE:
{recent_topics_text}
Target narration length: 30-60 seconds, ideally about 50-55 seconds.
Write roughly 100-125 Hindi words in natural, conversational spoken Hindi; do not make it too brief.
Start with a strong 2-second hook, explain the topic clearly with concrete details, and finish with a memorable takeaway.
SEO: Write a clear, compelling Hindi title with the main searchable subject near the beginning (ideally 45-75 characters, never keyword-stuffed). Write a useful 2-3 paragraph Hindi description that naturally includes the topic name, related search phrases, what viewers will learn, and a brief subscribe/comment invitation. Provide 10-15 accurate search tags mixing relevant Hindi and common English spellings; no unrelated trending tags.
Return ONLY valid JSON with keys title, description, tags, narration, slides, visual_queries.
slides must contain 6-8 short Hindi scene captions in Devanagari, in the exact order of the narration.
visual_queries must contain exactly the same number of concise English image-generation queries, one per scene, each only 2-5 concrete search terms.
Ask for real photographs of the actual subject (not illustrations, icons, logos, text, or generic backgrounds).
Do not make medical/legal/financial claims or sensational misinformation.'''

    data = None
    rejected_titles = []
    for attempt in range(4):
        raw_content = generate_text_with_fallback(prompt)
        candidate = parse_gemini_json(raw_content)
        duplicate, previous_title = (False, "")
        duplicate, previous_title = topic_is_duplicate(candidate["title"], recent_titles + rejected_titles)
        if not duplicate:
            data = candidate
            break
        rejected_titles.append(candidate["title"])
        print(f"Duplicate topic rejected ({attempt + 1}/4): {candidate['title']} — similar to {previous_title}")
        prompt += "\nThe last generated topic was too similar to an already used topic. Choose a completely different subject, not merely a new title. Rejected: " + candidate["title"] + "."
    if data is None:
        raise RuntimeError("AI kept proposing a repeated topic after 4 attempts; refusing duplicate video.")
    data["video_profile"] = profile
    data["youtube_category_id"] = category_id
    # Gemini sometimes ignores the requested word count. Cap narration so Hindi
    # speech reliably fits the requested 30-60 second Shorts format.
    narration=data["narration"].strip()
    if len(narration.split()) > 120:
        sentences=re.split(r"(?<=[।!?])\s+", narration)
        kept=[]; count=0
        for sentence in sentences:
            n=len(sentence.split())
            if count+n > 120:
                break
            kept.append(sentence); count+=n
        if not kept:
            kept=[" ".join(narration.split()[:118])+"।"]
        data["narration"]=" ".join(kept).strip()
        print(f"Shortened Gemini narration from {len(narration.split())} to {len(data['narration'].split())} words")
    data["visual_queries"] = [str(x) for x in data.get("visual_queries", []) if str(x).strip()]
    if len(data["visual_queries"]) < len(data["slides"]):
        data["visual_queries"].extend(str(data["slides"][i]) for i in range(len(data["visual_queries"]), len(data["slides"])))
    data["visual_queries"] = data["visual_queries"][:len(data["slides"])]

    # Build relevant, searchable tags and topic-aware hashtags.
    raw_tags = data.get("tags", []) if isinstance(data.get("tags"), list) else []
    title_lower = str(data.get("title", "")).lower()
    keyword_sets = [
        (["हनुमान", "बजरंगबली"], ["हनुमान भक्ति", "Hanuman", "Bajrangbali"]),
        (["कृष्ण", "राधा", "कान्हा", "मुरली"], ["कृष्ण भक्ति", "Krishna", "Radha Krishna"]),
        (["शिव", "महादेव", "भोलेनाथ"], ["शिव भक्ति", "Mahadev", "Shiv"]),
        (["राम", "सीता", "रामायण"], ["राम भक्ति", "Shri Ram", "Ramayan"]),
        (["दुर्गा", "देवी", "नवरात्रि"], ["माता रानी", "Durga", "Devi"]),
    ]
    category_keywords = []
    for terms, keywords in keyword_sets:
        if any(term in title_lower for term in terms):
            category_keywords.extend(keywords)
            break
    category_keywords.extend(["भक्ति", "सनातन धर्म", "Hindi Bhakti", "Spirituality"])
    tags, seen_tags = [], set()
    for item in list(raw_tags) + category_keywords:
        tag = re.sub(r"\s+", " ", str(item)).strip().strip("#")
        if not tag or len(tag) > 70 or tag.lower() in seen_tags:
            continue
        if sum(len(x) + 1 for x in tags) + len(tag) > 470:
            continue
        tags.append(tag)
        seen_tags.add(tag.lower())
        if len(tags) >= 15:
            break
    data["tags"] = tags
    topic_hash = next((keys[0].replace(" ", "") for terms, keys in keyword_sets if any(term in title_lower for term in terms)), "")
    if not topic_hash:
        extra_hash_rules = [
            (["आरती", "कपूर", "पूजा"], "Aarti"),
            (["गायत्री"], "GayatriMantra"),
            (["महामृत्युंजय"], "MahamrityunjayaMantra"),
            (["मंत्र", "जप"], "Mantra"),
            (["गीता"], "BhagavadGita"),
            (["ध्यान", "शांति"], "Meditation"),
        ]
        topic_hash = next((tag for terms, tag in extra_hash_rules if any(term in title_lower for term in terms)), "Spirituality")
    profile_hashtags = ["#Bhakti", "#" + topic_hash, "#SanatanDharma"] if profile == "bhakti" else ["#Technology", "#AI", "#TechTips"]
    topic_hashtags = []
    for tag in tags:
        clean = re.sub(r"[^\w]", "", tag, flags=re.UNICODE)
        if len(clean) >= 2:
            hashtag = "#" + clean
            if hashtag.lower() not in {x.lower() for x in profile_hashtags + topic_hashtags}:
                topic_hashtags.append(hashtag)
        if len(topic_hashtags) >= 2:
            break
    hashtags = (profile_hashtags + topic_hashtags)[:5]
    description = str(data.get("description", "")).strip()
    description = re.sub(r"(?:\s*#[\w]+)+\s*$", "", description).rstrip()
    if profile == "bhakti":
        description += "\n\nइस वीडियो में जानिए " + str(data["title"]).strip() + " से जुड़ी महत्वपूर्ण बातें।"
        description += "\nऐसे ही सरल भक्ति और आध्यात्मिक ज्ञान के लिए चैनल को Subscribe करें और अपना विचार Comment में लिखें।"
    data["hashtags"] = hashtags
    data["description"] = (description + "\n\n" + " ".join(hashtags)).strip()
    print("YouTube search tags:", ", ".join(tags))
    print("YouTube hashtags:", " ".join(hashtags))
    return data


def font(size, bold=True):
    candidates = [
        "/usr/share/fonts/truetype/noto/NotoSansDevanagari-Bold.ttf" if bold else "/usr/share/fonts/truetype/noto/NotoSansDevanagari-Regular.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    for p in candidates:
        if Path(p).exists(): return ImageFont.truetype(p,size)
    return ImageFont.load_default()


def fetch_visuals(data, c):
    """Generate and return one real image per scene using the configured image worker."""
    (OUT / "visual_credits.json").write_text("[]", encoding="utf-8")
    print("Generating one Cloudflare AI image per scene.")
    return generate_cloudflare_images(data, WORK), []


def fit_cover(im, size):
    w,h=size; src=im.convert("RGB"); sw,sh=src.size
    scale=max(w/sw,h/sh); nw,nh=int(sw*scale),int(sh*scale)
    src=src.resize((nw,nh),Image.Resampling.LANCZOS)
    left=(nw-w)//2; top=(nh-h)//2
    return src.crop((left,top,left+w,top+h))


def make_slides(slides,c,visual_paths=None):
    """Build every scene from a validated photo; never draw fake circle placeholders."""
    w,h=c["video"].get("width",1080),c["video"].get("height",1920)
    paths=[]
    visual_paths=visual_paths or []
    valid_paths=[]
    for candidate in visual_paths:
        if not candidate:
            continue
        try:
            with Image.open(candidate) as check:
                check.verify()
            valid_paths.append(Path(candidate))
        except Exception as exc:
            print("Ignoring invalid scene image:", type(exc).__name__)
    if not valid_paths:
        raise RuntimeError("No valid scene photos were generated; refusing to create placeholder/circle scenes.")
    for i,_scene_text in enumerate(slides):
        candidate = visual_paths[i] if i < len(visual_paths) else None
        if candidate:
            try:
                with Image.open(candidate) as src:
                    im=fit_cover(src,(w,h)).convert("RGB")
            except Exception:
                candidate = valid_paths[i % len(valid_paths)]
                with Image.open(candidate) as src:
                    im=fit_cover(src,(w,h)).convert("RGB")
        else:
            candidate = valid_paths[i % len(valid_paths)]
            with Image.open(candidate) as src:
                im=fit_cover(src,(w,h)).convert("RGB")
        p=WORK/f"slide_{i:02d}.jpg"
        im.save(p,quality=92,optimize=True)
        paths.append(p)
    return paths

def vtt_to_srt(source_path, srt_path):
    """Normalize Edge TTS subtitle output to SRT (edge-tts 7 emits SRT, not VTT)."""
    raw = Path(source_path).read_text(encoding="utf-8-sig")
    # Accept both SRT timestamps (comma) and older WebVTT timestamps (period).
    pattern = r"(?m)^(\d{2}:\d{2}:\d{2}[,.]\d{3})\s+-->\s+(\d{2}:\d{2}:\d{2}[,.]\d{3})[^\n]*\n(.*?)(?=\n\s*\n|\Z)"
    cues = re.findall(pattern, raw, re.S)
    rows = []
    for n, (begin, finish, caption) in enumerate(cues, 1):
        caption = re.sub(r"<[^>]+>", "", caption).strip()
        caption = " ".join(line.strip() for line in caption.splitlines() if line.strip())
        if caption:
            rows.extend([str(n), f"{begin.replace('.', ',')} --> {finish.replace('.', ',')}", caption, ""])
    Path(srt_path).write_text("\n".join(rows), encoding="utf-8")
    return bool(rows)


def media_duration(path):
    probe=subprocess.run(
        ["ffprobe","-v","error","-show_entries","format=duration","-of","default=noprint_wrappers=1:nokey=1",str(path)],
        capture_output=True,text=True
    )
    if probe.returncode != 0:
        raise RuntimeError("Could not inspect generated media: "+probe.stderr[-1000:])
    return float(probe.stdout.strip())



def validate_video_probe(probe, expected_width=1080, expected_height=1920, min_duration=25, max_duration=65, file_size=0):
    if file_size < 100_000:
        raise RuntimeError(f"Generated MP4 is too small ({file_size} bytes)")
    streams = probe.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if not video:
        raise RuntimeError("Generated MP4 has no video stream")
    if not audio:
        raise RuntimeError("Generated MP4 has no audio stream")
    width, height = int(video.get("width") or 0), int(video.get("height") or 0)
    if (width, height) != (int(expected_width), int(expected_height)):
        raise RuntimeError(f"Unexpected video resolution {width}x{height}; expected {expected_width}x{expected_height}")
    try:
        duration = float((probe.get("format") or {}).get("duration", 0))
    except (TypeError, ValueError):
        duration = 0
    if not min_duration <= duration <= max_duration:
        raise RuntimeError(f"Video duration {duration:.2f}s is outside {min_duration}-{max_duration}s")
    if not video.get("codec_name") or not audio.get("codec_name"):
        raise RuntimeError("Video or audio codec metadata is missing")
    return {"duration": duration, "width": width, "height": height, "video_codec": video["codec_name"], "audio_codec": audio["codec_name"]}



def make_thumbnail(title, scene_path, c):
    """Create a 1280x720 YouTube thumbnail using the first scene and readable Hindi title."""
    thumb = OUT / (datetime.now().strftime("%Y%m%d_%H%M%S") + "_thumbnail.jpg")
    width, height = 1280, 720
    try:
        with Image.open(scene_path) as source:
            image = fit_cover(source, (width, height)).convert("RGB")
    except Exception:
        image = Image.new("RGB", (width, height), (18, 24, 42))
    overlay = Image.new("RGBA", image.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    for y in range(height):
        alpha = int(35 + 185 * (y / height))
        draw.line((0, y, width, y), fill=(0, 0, 0, alpha))
    image = Image.alpha_composite(image.convert("RGBA"), overlay).convert("RGB")
    draw = ImageDraw.Draw(image)
    title = re.sub(r"\s+", " ", str(title)).strip()
    words, lines, line = title.split(), [], ""
    for word in words:
        candidate = (line + " " + word).strip()
        if draw.textbbox((0, 0), candidate, font=font(66)) [2] <= 1160:
            line = candidate
        else:
            if line: lines.append(line)
            line = word
    if line: lines.append(line)
    lines = lines[:3]
    fnt = font(66)
    y = height - 90 - len(lines) * 82
    for line in lines:
        draw.text((60 + 3, y + 3), line, font=fnt, fill=(0, 0, 0), stroke_width=3, stroke_fill=(0, 0, 0))
        draw.text((60, y), line, font=fnt, fill=(255, 255, 255), stroke_width=2, stroke_fill=(35, 35, 35))
        y += 82
    image.save(thumb, "JPEG", quality=92, optimize=True)
    print("Thumbnail created:", thumb)
    return thumb


def verify_video_quality(path, c):
    video_path = Path(path)
    if not video_path.is_file():
        raise RuntimeError("Generated MP4 file is missing")
    probe = subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(video_path)], capture_output=True, text=True, timeout=30)
    if probe.returncode:
        raise RuntimeError("ffprobe could not read generated MP4: " + probe.stderr[-1200:])
    try:
        metadata = json.loads(probe.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("ffprobe returned invalid metadata") from exc
    v = c.get("video", {})
    report = validate_video_probe(metadata, v.get("width", 1080), v.get("height", 1920), file_size=video_path.stat().st_size)
    # Detect sustained black frames and long audio dropouts; short fades/pauses are allowed.
    black = subprocess.run(["ffmpeg", "-hide_banner", "-i", str(video_path), "-vf", "blackdetect=d=2:pix_th=0.10", "-an", "-f", "null", "-"], capture_output=True, text=True, timeout=90)
    if black.returncode not in (0, 1):
        raise RuntimeError("Black-frame QC could not complete: " + black.stderr[-800:])
    black_events = re.findall(r"black_start:([0-9.]+) black_end:([0-9.]+) black_duration:([0-9.]+)", black.stderr)
    long_black = [float(event[2]) for event in black_events if float(event[2]) >= 2.0]
    if long_black:
        raise RuntimeError("Video QC rejected sustained black frames: " + ", ".join(f"{x:.2f}s" for x in long_black))
    silence = subprocess.run(["ffmpeg", "-hide_banner", "-i", str(video_path), "-af", "silencedetect=noise=-50dB:d=3", "-vn", "-f", "null", "-"], capture_output=True, text=True, timeout=90)
    if silence.returncode not in (0, 1):
        raise RuntimeError("Audio-silence QC could not complete: " + silence.stderr[-800:])
    silence_events = re.findall(r"silence_duration: ([0-9.]+)", silence.stderr)
    long_silence = [float(x) for x in silence_events if float(x) >= 3.0]
    if long_silence:
        raise RuntimeError("Video QC rejected long audio dropouts: " + ", ".join(f"{x:.2f}s" for x in long_silence))
    report["black_frame_events"] = len(black_events)
    report["long_silence_events"] = len(long_silence)
    print("Video QC passed: %sx%s, %.2fs, video=%s, audio=%s; black/silence scan passed" % (report["width"], report["height"], report["duration"], report["video_codec"], report["audio_codec"]))
    return report


def _srt_timestamp(seconds):
    milliseconds = max(0, int(round(seconds * 1000)))
    hours, remainder = divmod(milliseconds, 3600000)
    minutes, remainder = divmod(remainder, 60000)
    secs, millis = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def write_approximate_srt(text, duration, target):
    """Create sentence-level captions for fallback speech without word timings."""
    sentences = [x.strip() for x in re.split(r"(?<=[।!?])\s+|(?<=[.!?])\s+", text) if x.strip()] or [text.strip()]
    total = sum(max(1, len(x)) for x in sentences)
    cursor = 0.0
    rows = []
    for index, sentence in enumerate(sentences, 1):
        finish = duration if index == len(sentences) else cursor + duration * max(1, len(sentence)) / total
        rows.extend([str(index), _srt_timestamp(cursor) + " --> " + _srt_timestamp(finish), sentence, ""])
        cursor = finish
    Path(target).write_text("\n".join(rows), encoding="utf-8")
    return bool(rows)


def elevenlabs_tts(text, audio, srt):
    """Try one budget-capped ElevenLabs Hindi TTS request; return False for safe fallback."""
    api_key = env("ELEVENLABS_API_KEY")
    voice_id = env("ELEVENLABS_VOICE_ID")
    if not api_key or not voice_id:
        print("ElevenLabs skipped: add ELEVENLABS_API_KEY and ELEVENLABS_VOICE_ID to enable it.")
        return False
    max_chars = max(300, min(5000, int(env("ELEVENLABS_MAX_CHARS_PER_VIDEO", "1800"))))
    if len(text) > max_chars:
        print(f"ElevenLabs skipped: narration has {len(text)} characters; per-video cap is {max_chars}.")
        return False
    model_id = env("ELEVENLABS_MODEL_ID", "eleven_flash_v2_5")
    url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}?output_format=mp3_44100_128"
    try:
        response = requests.post(
            url,
            headers={"xi-api-key": api_key, "Content-Type": "application/json", "Accept": "audio/mpeg"},
            json={"text": text, "model_id": model_id,
                  "voice_settings": {"stability": 0.48, "similarity_boost": 0.75}},
            timeout=(15, 120),
        )
        if not response.ok:
            detail = re.sub(r"(?i)(xi-api-key|authorization)(\\s*[:=]\\s*)[^\\s,;]+", r"\\1\\2[REDACTED]", response.text[:700])
            print(f"ElevenLabs unavailable (HTTP {response.status_code}): {detail}; switching to Edge TTS.")
            return False
        audio.write_bytes(response.content)
        if not audio.exists() or audio.stat().st_size <= 10000:
            raise RuntimeError("ElevenLabs returned an empty or suspiciously small audio file")
        seconds = media_duration(audio)
        if not 25 <= seconds <= 65:
            raise RuntimeError(f"ElevenLabs audio duration {seconds:.2f}s is outside 25-65s")
        write_approximate_srt(text, seconds, srt)
        if not srt.exists() or srt.stat().st_size <= 20:
            raise RuntimeError("Could not create captions for ElevenLabs audio")
        print(f"ElevenLabs TTS succeeded: {seconds:.2f}s; model={model_id}; characters={len(text)}")
        return True
    except Exception as exc:
        audio.unlink(missing_ok=True)
        srt.unlink(missing_ok=True)
        print("ElevenLabs failed (" + type(exc).__name__ + ": " + str(exc)[:400] + "); switching to Edge TTS.")
        return False


def tts(text,c):
    audio=WORK/"voice.mp3"; vtt=WORK/"voice.srt"; srt=WORK/"voice.srt"
    voice=c["video"].get("voice","hi-IN-SwaraNeural"); rate=c["video"].get("tts_rate","+0%")
    if elevenlabs_tts(text, audio, srt):
        return audio, srt
    reason="Edge TTS did not return usable media"
    for attempt in range(1,4):
        audio.unlink(missing_ok=True); vtt.unlink(missing_ok=True); srt.unlink(missing_ok=True)
        cmd=[sys.executable,"-m","edge_tts","--voice",voice,"--rate",rate,"--text",text,"--write-media",str(audio),"--write-subtitles",str(vtt)]
        try:
            r=subprocess.run(cmd,capture_output=True,text=True,timeout=180)
        except (subprocess.TimeoutExpired, OSError) as exc:
            r=None; reason=type(exc).__name__ + ": " + str(exc)
        if r is not None and r.returncode:
            reason=(r.stderr or r.stdout)[-1200:]
            print("Hindi Edge TTS attempt " + str(attempt) + "/3 failed: " + reason)
        elif r is not None and audio.exists() and audio.stat().st_size > 10000 and vtt.exists():
            try:
                seconds=media_duration(audio); captions_ok=vtt_to_srt(vtt,srt)
            except Exception as exc:
                seconds=0; captions_ok=False; print("Edge TTS validation failed: " + str(exc))
            if 25 <= seconds <= 65 and captions_ok and srt.stat().st_size > 20:
                print("Hindi Edge TTS succeeded: %.2fs" % seconds)
                return audio,srt
            reason="invalid audio duration or missing/empty timed subtitles"
        elif r is not None:
            reason="audio or subtitle file missing/suspiciously small"
        if attempt < 3: time.sleep(3 * attempt)

    # Edge TTS can return HTTP 403 from hosted runners; use gTTS as a secondary provider.
    audio.unlink(missing_ok=True); vtt.unlink(missing_ok=True); srt.unlink(missing_ok=True)
    try:
        from gtts import gTTS
        print("Trying secondary Hindi TTS provider (gTTS).")
        gTTS(text=text, lang="hi", slow=False).save(str(audio))
        if not audio.exists() or audio.stat().st_size <= 10000:
            raise RuntimeError("gTTS audio missing or too small")
        seconds=media_duration(audio)
        if not 25 <= seconds <= 65:
            raise RuntimeError("gTTS duration %.2fs is outside 25-65 seconds" % seconds)
        write_approximate_srt(text, seconds, srt)
        if not srt.exists() or srt.stat().st_size <= 20:
            raise RuntimeError("gTTS captions could not be created")
        print("Secondary Hindi TTS succeeded: %.2fs" % seconds)
        return audio,srt
    except Exception as exc:
        audio.unlink(missing_ok=True); srt.unlink(missing_ok=True)
        raise RuntimeError("Hindi narration failed: Edge TTS exhausted (" + str(reason) + "); gTTS fallback failed (" + type(exc).__name__ + ": " + str(exc) + ")") from exc


def select_background_music(data):
    """Rotate all uploaded devotional tracks globally so every video uses all three."""
    music_root = ROOT / "assets" / "music"
    haystack = " ".join([str(data.get("title", "")), str(data.get("narration", "")), " ".join(str(x) for x in data.get("tags", []))]).lower()
    topic_rules = [
        ("hanuman", ["हनुमान", "बजरंगबली", "हनुमंत", "हनुमानजी", "hanuman", "bajrang"]),
        ("krishna", ["कृष्ण", "कान्हा", "राधा", "मुरली", "गोवर्धन", "गीता", "krishna", "radha"]),
        ("shiva", ["शिव", "महादेव", "भोलेनाथ", "शंकर", "महाकाल", "डमरू", "shiv", "mahadev"]),
        ("ram", ["रामायण", "श्रीराम", "भगवान राम", "सीता", "अयोध्या", "ramayana", "shri ram"]),
        ("devi", ["दुर्गा", "काली", "लक्ष्मी", "सरस्वती", "नवरात्रि", "देवी", "durga", "devi"]),
        ("meditation", ["ध्यान", "प्रार्थना", "शांति", "मंत्र", "ॐ", "meditation", "prayer", "mantra"]),
    ]
    category = next((name for name, words in topic_rules if any(word in haystack for word in words)), "general")
    extensions = {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac"}
    if not music_root.is_dir():
        print("No background music folder found; rendering voice only.")
        return None, category
    candidates = sorted(path for path in music_root.rglob("*") if path.is_file() and path.suffix.lower() in extensions)
    if not candidates:
        print(f"No background music found for '{category}'; rendering voice only.")
        return None, category
    history = read_topic_history()
    rotation = history.get("music_rotation", {})
    index = int(rotation.get("all_tracks", 0)) % len(candidates)
    selected = candidates[index]
    print(f"Topic music selected: category={category}, track={selected.name}, rotation={index + 1}/{len(candidates)}")
    return selected, category

def render(slides,audio,c,subtitles_path=None,video_clip=None,music_path=None):
    out=OUT/(datetime.now().strftime("%Y%m%d_%H%M%S")+".mp4")
    w=c["video"].get("width",1080); h=c["video"].get("height",1920); fps=c["video"].get("fps",30)
    audio_duration=media_duration(audio)
    if not 25 <= audio_duration <= 65:
        raise RuntimeError(f"Refusing invalid narration duration: {audio_duration:.2f}s")
    if not subtitles_path or not Path(subtitles_path).is_file() or Path(subtitles_path).stat().st_size < 20:
        raise RuntimeError("Timed Hindi subtitles are missing; refusing to render an incomplete video")
    duration=audio_duration/len(slides)
    segments=[]
    for i,slide in enumerate(slides):
        segment=WORK/f"segment_{i:02d}.mp4"
        frames=max(1,int(duration*fps))
        zoom=rf"scale={w}:{h},zoompan=z='1+0.07*on/{frames}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:s={w}x{h}:fps={fps},format=yuv420p"
        if i == 0 and video_clip and Path(video_clip).exists():
            video_filter=f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},fps={fps},format=yuv420p"
            cmd=["ffmpeg","-y","-stream_loop","-1","-i",str(video_clip),
                 "-t",f"{duration:.4f}","-vf",video_filter,"-an","-c:v","libx264",
                 "-preset","ultrafast","-crf","21","-r",str(fps),"-pix_fmt","yuv420p",
                 "-movflags","+faststart",str(segment)]
        else:
            cmd=["ffmpeg","-y","-loop","1","-framerate",str(fps),"-i",str(slide),
                 "-t",f"{duration:.4f}","-vf",zoom,"-an","-c:v","libx264",
                 "-preset","ultrafast","-crf","21","-r",str(fps),"-pix_fmt","yuv420p",
                 "-movflags","+faststart",str(segment)]
        result=subprocess.run(cmd,capture_output=True,text=True)
        if result.returncode:
            raise RuntimeError(f"Could not render scene {i+1}: "+result.stderr[-2500:])
        segments.append(segment)
    listfile=WORK/"video_segments.txt"
    with listfile.open("w",encoding="utf-8") as f:
        for segment in segments:
            f.write("file '" + segment.as_posix() + "'\n")
    # Burn readable Hindi captions into the final video using FFmpeg/libass.
    subtitle_file=Path(subtitles_path).resolve().as_posix().replace(":", r"\:").replace("'", r"\'")
    # Hold the last real frame across tiny concat/narration tail gaps to prevent a blank ending.
    subtitle_filter=(
        "tpad=stop_mode=clone:stop_duration=2,"
        "subtitles=filename='" + subtitle_file + "':"
        "force_style='FontName=Noto Sans Devanagari,FontSize=18,"
        "PrimaryColour=&H00FFFFFF,OutlineColour=&H80000000,"
        "BorderStyle=1,Outline=3,Shadow=1,Alignment=2,MarginV=220'"
    )
    if music_path and Path(music_path).is_file():
        music_fade_out = max(0.0, audio_duration - 2.0)
        audio_filter = (
            "[1:a]volume=0.07,afade=t=in:st=0:d=1,"
            f"afade=t=out:st={music_fade_out:.3f}:d=2[music];"
            "[2:a]volume=1.0[voice];"
            "[voice][music]amix=inputs=2:duration=first:dropout_transition=2[aout]"
        )
        cmd=["ffmpeg","-y","-f","concat","-safe","0","-i",str(listfile),
             "-stream_loop","-1","-i",str(music_path),"-i",str(audio),
             "-filter_complex",audio_filter,"-map","0:v:0","-map","[aout]",
             "-vf",subtitle_filter,"-r",str(fps),"-c:v","libx264",
             "-preset","ultrafast","-crf","21","-c:a","aac","-b:a","160k",
             "-t",f"{audio_duration:.3f}","-movflags","+faststart",str(out)]
    else:
        cmd=["ffmpeg","-y","-f","concat","-safe","0","-i",str(listfile),"-i",str(audio),
             "-map","0:v:0","-map","1:a:0","-vf",subtitle_filter,"-r",str(fps),"-c:v","libx264",
             "-preset","ultrafast","-crf","21","-c:a","aac","-b:a","128k",
             "-t",f"{audio_duration:.3f}","-movflags","+faststart",str(out)]
    result=subprocess.run(cmd,capture_output=True,text=True)
    if result.returncode:
        raise RuntimeError("FFmpeg subtitle/video render failed: "+result.stderr[-3500:])
    final_duration=media_duration(out)
    print(f"Final video duration: {final_duration:.2f}s; Hindi subtitles burned in")
    if not 25 <= final_duration <= 65:
        out.unlink(missing_ok=True)
        raise RuntimeError(f"Rendered video duration is invalid: {final_duration:.2f}s; artifact rejected")
    return out


def youtube_upload(video,data,c,thumbnail=None):
    """Upload a video, apply its generated thumbnail, then verify YouTube's saved status."""
    token_path=Path(env("YOUTUBE_TOKEN_FILE",str(ROOT/"token.json")))
    if not token_path.exists(): raise RuntimeError("YouTube OAuth token.json missing. Run oauth_setup.py locally first.")
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaFileUpload
    from google.auth.transport.requests import Request
    creds=Credentials.from_authorized_user_file(str(token_path),["https://www.googleapis.com/auth/youtube.upload"])
    if creds.expired:
        if not creds.refresh_token:
            raise RuntimeError("YouTube OAuth token expired and has no refresh token. Re-run oauth_setup.py and update YOUTUBE_TOKEN_B64.")
        creds.refresh(Request())
        token_path.write_text(creds.to_json(), encoding="utf-8")
    yt=build("youtube","v3",credentials=creds)
    ch=c["channel"]
    privacy=env("UPLOAD_PRIVACY", "public").lower() or "public"
    if privacy not in {"private", "unlisted", "public"}:
        raise ValueError("channel.privacy_status must be private, unlisted, or public")
    body={"snippet":{"title":data["title"],"description":data.get("description",""),"tags":data.get("tags",[]),"categoryId":str(data.get("youtube_category_id",ch.get("category_id","27"))),"defaultLanguage":ch.get("language","hi")},"status":{"privacyStatus":privacy,"selfDeclaredMadeForKids":False}}
    res=yt.videos().insert(part="snippet,status",body=body,media_body=MediaFileUpload(str(video),chunksize=-1,resumable=True)).execute()
    video_id=res.get("id")
    if not video_id:
        raise RuntimeError("YouTube upload response did not include a video ID")
    print("YouTube upload completed:",video_id)
    if thumbnail and Path(thumbnail).is_file():
        try:
            yt.thumbnails().set(videoId=video_id,media_body=MediaFileUpload(str(thumbnail),mimetype="image/jpeg")).execute()
            print("YouTube custom thumbnail applied:",video_id)
        except Exception as exc:
            # The video is already uploaded; thumbnail failure must not trigger a duplicate video retry.
            print("WARNING: Video uploaded, but custom thumbnail could not be applied:",str(exc)[:500])
    # The upload response itself confirms creation and returns the video ID.
    # Do not call videos.list here: the upload-only OAuth scope is sufficient
    # for publishing, but does not grant read access for this extra verification.
    print("YouTube upload confirmed by API response:", video_id, "; privacyStatus="+privacy)
    return video_id


def main():
    c=cfg(); print("Generating content..."); data=make_content(c); print(data["title"])
    cf_images = generate_cloudflare_images(data, WORK)
    visual_paths = [cf_images[i] if i < len(cf_images) else None for i in range(len(data["slides"]))]
    credits = []
    slides=make_slides(data["slides"],c,visual_paths)
    audio, subtitles=tts(data["narration"],c)
    music_path, music_category = select_background_music(data)
    video=render(slides,audio,c,subtitles_path=subtitles,music_path=music_path)
    data["background_music"] = {
        "category": music_category,
        "track": music_path.name if music_path else None,
        "volume": 0.07 if music_path else 0,
    }
    qc_report=verify_video_quality(video,c)
    thumbnail=make_thumbnail(data["title"], slides[0], c)
    data["thumbnail"]=str(thumbnail)
    data["quality_check"]=qc_report
    data["visual_credits"]=credits
    record_topic_and_music(data, music_category, music_path)
    (OUT/(video.stem+".json")).write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding="utf-8")
    print("Video:",video)
    unique_visuals = {str(Path(p).resolve()) for p in visual_paths if p and Path(p).is_file()}
    if env("YOUTUBE_UPLOAD","false").lower()=="true":
        if len(unique_visuals) < 2:
            print("WARNING: YouTube upload blocked: fewer than 2 distinct visuals were available; MP4 retained as artifact.")
        else:
            data["youtube_video_id"] = youtube_upload(video,data,c,thumbnail=thumbnail)
            (OUT/(video.stem+".json")).write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding="utf-8")
    else:
        print("Upload skipped (set YOUTUBE_UPLOAD=true after OAuth is configured).")


if __name__=="__main__":
    try: main()
    except Exception as e: print("ERROR:",e); raise
