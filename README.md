# AI YouTube Auto Publisher — Bhakti Edition

यह project GitHub Actions पर Hindi Bhakti Shorts बनाने के लिए है। यह **Bhakti-only** है; Technology profile workflow में disabled है.

## Schedule control

- Video workflow में fixed daily schedule हटा दिया गया है.
- Telegram से /schedule 07:30,19:30 भेजकर India time में daily times set करें.
- /schedule off से automatic video schedule बंद करें.
- Telegram controller हर 5 मिनट में commands और configured schedule check करता है; GitHub runner delay के कारण trigger में कुछ मिनट का अंतर हो सकता है.
- Manual run: Telegram /run या Actions → AI YouTube Auto Publisher → Run workflow.

## Pipeline

1. Gemini नया विषय, title, description, tags, narration, scene captions और visual search queries बनाता है.
2. हर scene (6-8) के लिए Cloudflare Workers AI से अलग image generate और validate होती है.
3. Wikimedia Commons और Google Custom Search disabled हैं. अगर Cloudflare image worker configured न हो या कम-से-कम दो valid photos न बनें, generation fail होगी; fake circle/graphic placeholder नहीं बनेगा. किसी एक scene की image fail होने पर उसी video की दूसरी valid photo fallback हो सकती है.
4. अगर ElevenLabs API key और Voice ID configured हों तो ElevenLabs Flash Hindi narration बनाता है; API/quota/error पर Edge TTS और फिर gTTS fallback चलता है. प्रति वीडियो character cap default 1800 है.
5. Pillow + FFmpeg 1080×1920 vertical MP4 और subtle zoom movement बनाते हैं.
6. ffprobe QC video file size, audio/video streams, resolution और 25–65 sec duration जाँचता है.
7. कम-से-कम 2 distinct visual files न मिलने पर YouTube upload रोक दिया जाता है.
8. MP4 और JSON metadata GitHub Actions artifact में 7 दिनों तक रखे जाते हैं.

**वर्तमान सीमाएँ:** यह photo-led explainer है, वास्तविक AI talking-head/lip-sync नहीं। हिंदी subtitles वीडियो में burn-in होते हैं। Image prompts scene captions के आधार पर बनते हैं; generated photo का semantic match अलग vision model से score नहीं किया जाता. Telegram control/alerts के लिए TELEGRAM_BOT_TOKEN और TELEGRAM_CHAT_ID secrets आवश्यक हैं.

## ElevenLabs free-plan note

ElevenLabs Free credits सीमित हैं और account billing-cycle पर reset होते हैं; इस integration में हर video पर अधिकतम 1800 characters की request भेजी जाती है. API quota/error या missing settings पर generation Edge TTS/gTTS से जारी रहती है. Free plan की personal/non-commercial और attribution शर्तें लागू होती हैं; monetized/commercial YouTube के लिए पहले ElevenLabs की वर्तमान license terms जाँचें.

## Safe publishing defaults

YouTube upload visibility Telegram के /privacy command से control होती है। वर्तमान default **public** है; पहली test video के लिए /privacy unlisted भेजें। Private test के लिए /privacy private भेजें।

## Required GitHub Actions secrets

- `GEMINI_API_KEY` — कम-से-कम एक Gemini key आवश्यक.
- वैकल्पिक ElevenLabs: `ELEVENLABS_API_KEY` secret और `ELEVENLABS_VOICE_ID` repository variable. Optional variables: `ELEVENLABS_MODEL_ID` (default `eleven_flash_v2_5`) और `ELEVENLABS_MAX_CHARS_PER_VIDEO` (default `1800`). Voice ID अपने ElevenLabs account में उपलब्ध API-compatible voice से लें. Key को कभी code में न डालें.
- `YOUTUBE_TOKEN_B64` — YouTube upload के लिए OAuth token JSON का base64.
- वैकल्पिक backup: `GEMINI_API_KEY_2`, `GEMINI_API_KEY_3`.
- **आवश्यक image worker:** `CLOUDFLARE_IMAGE_WORKER_URL`, `CLOUDFLARE_IMAGE_TOKEN`. इन secrets के बिना image generation fail होगी और fake placeholder video नहीं बनेगा.
- **आवश्यक Telegram controller:** `TELEGRAM_BOT_TOKEN` और `TELEGRAM_CHAT_ID`.

**API keys, OAuth token या client-secret JSON को GitHub repository में commit न करें।** इन्हें GitHub → Settings → Secrets and variables → Actions में रखें.

## Local Termux setup

```bash
pkg update
pkg install python ffmpeg
pip install -r requirements.txt
cp config.example.json config.json
python oauth_setup.py
export GEMINI_API_KEY='YOUR_KEY'
export YOUTUBE_UPLOAD=false
python agent.py
```

OAuth के लिए Google Cloud Console में YouTube Data API v3 enable करके Desktop App client JSON को `client_secret.json` नाम से रखें। `token.json` private रखें; GitHub पर raw token commit न करें.

Local output `output/` में आता है। Android Downloads में copy करने के लिए:

```bash
mkdir -p ~/storage/downloads/AIYouTube
cp output/*.mp4 ~/storage/downloads/AIYouTube/
```

GitHub-hosted runner सीधे Android phone storage में file नहीं लिख सकता; cloud run का video artifact से डाउनलोड करना होगा.

## Quality and free-tier notes

Workflow Python compile checks और unit tests चलाता है। Gemini, image services, Edge TTS और GitHub Actions की free limits बदल सकती हैं; पूरी तरह unlimited/free operation की guarantee नहीं है। Cloudflare-generated images के लिए कोई Wikimedia/Google source credits नहीं होते. Cloudflare Workers AI की उपलब्धता और account limits लागू होंगी.

## Telegram control panel

Telegram bot हर 5 मिनट में commands check करता है. Video workflow का कोई fixed cron schedule नहीं है; schedule केवल Telegram settings से चलेगा. Commands केवल configured chat से स्वीकार किए जाते हैं; group chat में owner verification के लिए TELEGRAM_USER_ID secret भी जरूरी है.

Commands:
- /help — सभी commands
- /run [topic] — अभी video बनाओ; topic न देने पर AI नया topic चुनेगा
- /topic <विषय> — अगली video के लिए one-time topic set करो
- /schedule 07:30,19:30 — India time में daily schedule set करो (एक से छह times)
- /schedule off — automatic schedule बंद
- /schedule — वर्तमान schedule देखो
- /pause / /resume — video generation रोकना/फिर चालू करना
- /duration 55 — 30-60 seconds
- /voice hi-IN-SwaraNeural — TTS voice
- /privacy public|unlisted|private — YouTube upload visibility
- /settings — current settings
- /status — latest workflow status
- /lastvideo — latest successful run/artifact
- /history — recently generated topics

Controller permissions: contents:write and actions:write through its scoped GitHub Actions token. It stores schedule/preferences/update offset in .telegram-control-state.json. Topic and music rotation history is stored in topic_history.json. Commands are polling-based, not instant webhook commands; expect a few minutes of delay.


## Topic-matched background music

Add only instrumental tracks that you are licensed to use (recommended: YouTube Studio → Audio Library; choose **Attribution not required** where possible). Place files in these folders:

- `assets/music/krishna/` — Krishna/Radha/Geeta topics
- `assets/music/shiva/` — Shiva/Mahadev topics
- `assets/music/ram/` — Ramayana/Ram topics
- `assets/music/hanuman/` — Hanuman topics
- `assets/music/devi/` — Devi/Durga topics
- `assets/music/meditation/` — mantra/meditation/prayer topics
- `assets/music/general/` — fallback devotional instrumentals

Supported formats: MP3, WAV, M4A, AAC, OGG and FLAC. The generator detects topic keywords and chooses a track from the matching folder. If that folder is empty, it rotates through all uploaded music tracks as a shared fallback. Rotation state is saved between runs, so the three Krishna-folder tracks are used in turn. Background music is mixed at 7% volume, looped/trimmed to narration length, and faded at the beginning/end. The repository does not include third-party music files; add tracks only after checking their license and attribution terms.
