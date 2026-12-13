"""Generate one Lotus Lane Daily podcast episode.

Pipeline:
    1. Load wisdom/cache/{slug}.json (or other source)
    2. Strip HTML to spoken-text body
    3. Wrap with intro + outro template
    4. Call Gemini TTS (gemini-3.8-flash-tts, voice Sulafat) → MP3
    5. Append warm 7s outro sting (pipeline/assets/outro_sting.mp3)
    6. Upload MP3 to gs://lotus-lane-content/podcast/{slug}.mp3
    7. Insert row in public.podcast_episodes (Supabase)

Default mode is DRY-RUN — generates the script + estimates cost without
calling TTS, uploading, or writing to Supabase. Pass --live to run for real.
Universal-framing rule: no "Nichiren", "daimoku", "SGI" in spoken text;
quote attributions in the source content stay as-is.

Usage:
    python pipeline/generate_podcast.py --slug burnout-recovery
    python pipeline/generate_podcast.py --slug burnout-recovery --live
    python pipeline/generate_podcast.py --pick-next --live
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(REPO_ROOT / ".env")

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
SUPABASE_URL = os.environ.get("SUPABASE_URL", "")
SUPABASE_SERVICE_KEY = os.environ.get("SUPABASE_SERVICE_KEY", "")

GCS_BUCKET = "lotus-lane-podcast"
GCS_PREFIX = ""
PUBLIC_BASE_URL = f"https://storage.googleapis.com/{GCS_BUCKET}"

# Keep in step with pipeline/gemini_tts.py (GEMINI_TTS_MODEL, GEMINI_TTS_VOICE).
VOICE_MODEL = "google:gemini-3.8-flash-tts:Sulafat"

OUTRO_MUSIC_PATH = REPO_ROOT / "pipeline" / "assets" / "outro_sting.mp3"
OUTRO_MUSIC_GAP_SECONDS = 0.5  # silence between voice end and music start
OUTRO_MUSIC_SECONDS = 7.0  # length of outro_sting.mp3

INTRO_TEMPLATE = (
    "Welcome to Lotus Lane Daily. I'm glad you're here.\n\n"
    "Today's wisdom is for anyone {intro_subject}.\n\n"
)
OUTRO = (
    "\n\nThat's the wisdom for today. "
    "If something here landed for you, share it with one person who might "
    "need to hear it too. Take it slow. I'll see you tomorrow on Lotus Lane Daily."
)

INTRO_SUBJECTS: dict[str, str] = {
    "burnout-recovery": "running on empty",
    "anxiety-insomnia": "lying awake at 3am with a racing mind",
    "anger-you-cant-control": "carrying anger they can't put down",
    "caregiver-burden": "looking after someone they love and disappearing inside it",
    "chronic-illness": "living inside a body that won't cooperate",
    "comparison-trap": "stuck watching everyone else's life and feeling behind",
    "dealing-with-jealousy": "noticing jealousy and not knowing where to put it",
    "depression-fog": "going through the days inside a fog",
    "divorce": "in the middle of an ending they didn't fully choose",
    "feeling-like-a-failure": "feeling like they should be further along by now",
    "financial-anxiety": "carrying money worry into every quiet moment",
    "how-to-forgive": "trying to forgive someone they're not sure deserves it",
    "loneliness-despite-everything": "lonely in the middle of a full life",
    "overcoming-imposter-syndrome": "convinced they don't really belong here",
    "parenting-is-breaking-me": "loving their kids and quietly falling apart",
    "rejection": "still flinching from a no that didn't break them but did mark them",
    "relationship-falling-apart": "watching a relationship slowly come undone",
    "sidelined-at-work": "doing the work and watching someone else get the credit",
    "social-anxiety": "feeling their pulse race at the thought of being around people",
    "procrastination-paralysis": "frozen in front of the thing they most need to do",
    "quarter-life-crisis": "in their twenties and quietly lost about what comes next",
    "midlife-crisis": "halfway through life and questioning all of it",
    "empty-nest": "standing in a house gone quiet after the children left",
    "aging-parents": "watching the people who raised them slowly grow frail",
    "sibling-conflict": "estranged from a brother or sister and grieving it",
    "losing-a-friendship": "watching a friendship fade without a single fight",
    "people-pleasing": "exhausted from saying yes and losing themselves in it",
    "perfectionism-trap": "held hostage by a standard no human could ever meet",
    "decision-paralysis": "frozen at a crossroads, unable to choose any path",
    "regret-over-past-choices": "kept awake by a choice they cannot take back",
    "fear-of-the-future": "filled with dread every time they think of tomorrow",
    "losing-motivation": "drained of the spark that used to pull them forward",
    "health-scare-fear": "waiting on test results and fearing the worst",
    "body-image-struggles": "at war with their own reflection",
    "addiction-recovery": "doing the daily, unglamorous work of staying free",
    "betrayal-trust-broken": "trying to trust again after someone they believed in lied",
}


def _strip_html(html: str) -> str:
    """HTML body → spoken text. Preserves italics inline (TTS reads naturally)."""
    text = html
    # Headers become paragraph breaks with a slight pause cue
    text = re.sub(r"<h[1-6][^>]*>(.*?)</h[1-6]>", r"\n\n\1.\n\n", text, flags=re.S | re.I)
    # Paragraphs and line breaks
    text = re.sub(r"</?p[^>]*>", "\n\n", text, flags=re.I)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    # Strip remaining tags but keep the inner text (em, strong, etc.)
    text = re.sub(r"<[^>]+>", "", text)
    # HTML entities
    replacements = {
        "&ldquo;": '"', "&rdquo;": '"', "&lsquo;": "'", "&rsquo;": "'",
        "&hellip;": "...", "&mdash;": "—", "&ndash;": "–",
        "&amp;": "&", "&nbsp;": " ", "&quot;": '"', "&#39;": "'",
    }
    for k, v in replacements.items():
        text = text.replace(k, v)
    # Collapse whitespace
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _supabase_headers() -> dict[str, str]:
    return {
        "apikey": SUPABASE_SERVICE_KEY,
        "Authorization": f"Bearer {SUPABASE_SERVICE_KEY}",
        "Content-Type": "application/json",
        "Prefer": "return=representation",
    }


def load_wisdom_cache(slug: str) -> dict:
    cache_path = REPO_ROOT / "wisdom" / "cache" / f"{slug}.json"
    if not cache_path.exists():
        raise FileNotFoundError(f"Wisdom cache not found: {cache_path}")
    return json.loads(cache_path.read_text(encoding="utf-8"))


def load_wisdom_meta(slug: str) -> dict:
    """Pull title + meta description from the rendered HTML page."""
    page = REPO_ROOT / "wisdom" / f"{slug}.html"
    html = page.read_text(encoding="utf-8")
    title_m = re.search(r'<meta property="og:title" content="([^"]+)"', html)
    desc_m = re.search(r'<meta property="og:description" content="([^"]+)"', html)
    title = title_m.group(1) if title_m else slug
    title = title.replace(" | The Lotus Lane", "").strip()
    description = desc_m.group(1) if desc_m else ""
    return {"title": title, "description": description}


def build_script(slug: str, body_html: str) -> str:
    intro = INTRO_TEMPLATE.format(
        intro_subject=INTRO_SUBJECTS.get(slug, "going through something hard"),
    )
    body = _strip_html(body_html)
    return intro + body + OUTRO


def already_published(slug: str) -> bool:
    if not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        return False
    r = httpx.get(
        f"{SUPABASE_URL}/rest/v1/podcast_episodes",
        headers=_supabase_headers(),
        params={"slug": f"eq.{slug}", "select": "id"},
        timeout=15,
    )
    r.raise_for_status()
    return len(r.json()) > 0


def episode_published_today_utc() -> dict | None:
    """Return today's (UTC) episode row if one exists, else None.

    Daily-cadence guard: when the workflow is re-triggered after a crash in
    a post-generation step (notify, commit, etc.), the episode itself has
    already been written. Re-running --pick-next would silently produce a
    second episode for the same day. (2026-05-02 incident: notify import
    bug failed run 25246589340, manual re-trigger spawned a duplicate.)
    """
    if not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        return None
    today = datetime.now(timezone.utc).date().isoformat()
    r = httpx.get(
        f"{SUPABASE_URL}/rest/v1/podcast_episodes",
        headers=_supabase_headers(),
        params={
            "published_at": f"gte.{today}T00:00:00Z",
            "select": "slug,episode_number,published_at",
            "order": "published_at.asc",
            "limit": "1",
        },
        timeout=15,
    )
    r.raise_for_status()
    rows = r.json()
    return rows[0] if rows else None


def next_episode_number() -> int:
    r = httpx.get(
        f"{SUPABASE_URL}/rest/v1/podcast_episodes",
        headers=_supabase_headers(),
        params={"select": "episode_number", "order": "episode_number.desc", "limit": "1"},
        timeout=15,
    )
    r.raise_for_status()
    rows = r.json()
    return (rows[0]["episode_number"] + 1) if rows else 1


def pick_next_unpublished_slug() -> str | None:
    """Pick first wisdom slug not yet in podcast_episodes."""
    cache_dir = REPO_ROOT / "wisdom" / "cache"
    candidates = sorted(p.stem for p in cache_dir.glob("*.json"))
    for slug in candidates:
        if not already_published(slug):
            return slug
    return None


# Delivery direction for the narrator. It goes to Gemini as a style
# annotation; the model reads the script text verbatim, so it never goes there.
PODCAST_TTS_STYLE = (
    "Warm, calm and unhurried, like a kind friend reading aloud to one listener. "
    "Gentle pauses between paragraphs."
)


def _gemini_tts():
    """The shared Gemini TTS module, imported lazily so a dry run needs nothing."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import gemini_tts
    return gemini_tts


def synthesize_tts(text: str, out_path: Path):
    """Chunked Gemini TTS: sentence-boundary chunks, PCM joined, one MP3 encode.
    Returns the TTSResult (tokens, cost, exact voice duration)."""
    g = _gemini_tts()
    return g.synthesize_to_mp3(
        text, out_path, voice=g.GEMINI_TTS_VOICE, style=PODCAST_TTS_STYLE,
        log_action="podcast_tts", verbose=True,
    )


def append_outro_music(voice_mp3: Path) -> None:
    """Append the warm outro sting to a freshly-rendered TTS file, in place.

    Voice → 0.5s silence → 7s music. Re-encodes via libmp3lame so the seam
    is clean and the whole file has uniform bitrate (no clicks at the join).
    """
    if not OUTRO_MUSIC_PATH.exists():
        raise FileNotFoundError(f"Outro sting missing: {OUTRO_MUSIC_PATH}")
    tmp = voice_mp3.with_suffix(".with_outro.mp3")
    filter_chain = (
        f"[0:a]apad=pad_dur={OUTRO_MUSIC_GAP_SECONDS}[v];"
        f"[v][1:a]concat=n=2:v=0:a=1[out]"
    )
    subprocess.run(
        [
            "ffmpeg", "-y", "-loglevel", "error",
            "-i", str(voice_mp3),
            "-i", str(OUTRO_MUSIC_PATH),
            "-filter_complex", filter_chain,
            "-map", "[out]",
            "-c:a", "libmp3lame", "-b:a", "128k",
            str(tmp),
        ],
        check=True,
    )
    tmp.replace(voice_mp3)


def _gsutil_cmd() -> str:
    """Locate gsutil — Windows uses .cmd wrapper, Linux/Mac uses bare binary."""
    if os.name == "nt":
        for c in ("gsutil.cmd", "gsutil"):
            for p in os.environ.get("PATH", "").split(os.pathsep):
                full = Path(p) / c
                if full.exists():
                    return str(full)
        # Fallback to known gcloud SDK location
        sdk = Path.home() / "AppData/Local/Google/Cloud SDK/google-cloud-sdk/bin/gsutil.cmd"
        if sdk.exists():
            return str(sdk)
    return "gsutil"


def upload_to_gcs(local: Path, gcs_object: str) -> str:
    """Upload via gsutil (already authenticated). Returns public URL.

    Bucket has uniform bucket-level access + public IAM grant, so no
    per-object ACL needed.
    """
    gsutil = _gsutil_cmd()
    dest = f"gs://{GCS_BUCKET}/{gcs_object}"
    subprocess.run(
        [gsutil, "-h", "Content-Type:audio/mpeg", "cp", str(local), dest],
        check=True,
        capture_output=True,
    )
    return f"https://storage.googleapis.com/{GCS_BUCKET}/{gcs_object}"


def gcs_object_exists(gcs_object: str) -> bool:
    """Check if an MP3 already lives in the bucket (idempotency)."""
    url = f"https://storage.googleapis.com/{GCS_BUCKET}/{gcs_object}"
    try:
        r = httpx.head(url, timeout=10)
        return r.status_code == 200
    except Exception:
        return False


def estimate_duration_seconds(char_count: int) -> int:
    # Read rate ~14 chars/second was measured on OpenAI nova. One 109-char
    # Sulafat sample (2026-12-08) read at ~12.6 chars/s, too small to re-fit on.
    # Only the dry-run estimate and the idempotent-retry path use this; a fresh
    # render records the real decoded audio length.
    # Add ~7.5s for the 0.5s gap + 7s outro music sting.
    voice = max(60, int(char_count / 14))
    return voice + 8


def estimate_tts_cost(char_count: int, duration_seconds: int) -> float:
    """Dry-run Gemini TTS cost: ~4 chars per input token, 25 audio tokens/s."""
    sys.path.insert(0, str(REPO_ROOT))
    from usage_logger import gemini_tts_cost
    voice_seconds = max(0, duration_seconds - 8)
    return round(gemini_tts_cost(-(-char_count // 4), voice_seconds * 25), 5)


def insert_episode_row(payload: dict) -> dict:
    r = httpx.post(
        f"{SUPABASE_URL}/rest/v1/podcast_episodes",
        headers=_supabase_headers(),
        json=payload,
        timeout=15,
    )
    if r.status_code >= 400:
        raise RuntimeError(f"Supabase insert failed {r.status_code}: {r.text}")
    return r.json()[0]


def run(slug: str, live: bool) -> None:
    # The vertex backend authenticates with the workflow's service account.
    if live and not GEMINI_API_KEY and _gemini_tts().backend() != "vertex":
        sys.exit("GEMINI_API_KEY missing")
    if live and not (SUPABASE_URL and SUPABASE_SERVICE_KEY):
        sys.exit("SUPABASE_URL / SUPABASE_SERVICE_KEY missing")

    if live and already_published(slug):
        sys.exit(f"Already published: {slug}")

    cache = load_wisdom_cache(slug)
    meta = load_wisdom_meta(slug)
    script = build_script(slug, cache["article_html"])
    chars = len(script)
    duration = estimate_duration_seconds(chars)
    cost = estimate_tts_cost(chars, duration)

    print(f"slug:        {slug}")
    print(f"title:       {meta['title']}")
    print(f"description: {meta['description']}")
    print(f"chars:       {chars:,} (~{duration}s = {duration//60}:{duration%60:02d})")
    print(f"cost:        ${cost:.5f} (estimate)")
    print(f"---script preview (first 240 chars)---")
    print(script[:240] + "...")

    if not live:
        print("\nDRY RUN. Add --live to actually generate + upload.")
        return

    out_dir = REPO_ROOT / "podcast" / "audio"
    out_dir.mkdir(parents=True, exist_ok=True)
    mp3_path = out_dir / f"{slug}.mp3"
    gcs_object = f"{slug}.mp3"

    if gcs_object_exists(gcs_object):
        print("\n[1/3] MP3 already in GCS — skipping TTS (idempotent retry)")
        # Pull file size from HEAD so the row carries accurate bytes
        head = httpx.head(f"https://storage.googleapis.com/{GCS_BUCKET}/{gcs_object}", timeout=10)
        file_size = int(head.headers.get("Content-Length", "0"))
        audio_url = f"https://storage.googleapis.com/{GCS_BUCKET}/{gcs_object}"
        print(f"      {file_size/1024:.1f} KB at {audio_url}")
    else:
        print("\n[1/4] Synthesizing audio via Gemini TTS (Sulafat)...")
        tts = synthesize_tts(script, mp3_path)
        duration = round(tts.duration_seconds + OUTRO_MUSIC_GAP_SECONDS + OUTRO_MUSIC_SECONDS)
        if tts.cost_usd is not None:
            cost = round(tts.cost_usd, 5)
        print(f"      voice {mp3_path.stat().st_size/1024:.1f} KB, "
              f"{tts.duration_seconds:.1f}s, {tts.requests} request(s), ${cost:.5f}")

        print("[2/4] Appending outro music sting...")
        append_outro_music(mp3_path)
        file_size = mp3_path.stat().st_size
        print(f"      final {file_size/1024:.1f} KB -> {mp3_path}")

        print("[3/4] Uploading to GCS...")
        audio_url = upload_to_gcs(mp3_path, gcs_object)
        print(f"      {audio_url}")

    print("[4/4] Inserting Supabase row...")
    ep_num = next_episode_number()
    row = insert_episode_row({
        "slug": slug,
        "source_type": "wisdom",
        "episode_number": ep_num,
        "title": meta["title"],
        "description": meta["description"],
        "audio_url": audio_url,
        "audio_size_bytes": file_size,
        "duration_seconds": duration,
        "voice_model": VOICE_MODEL,
        "script_chars": chars,
        "cost_usd": cost,
        "published_at": datetime.now(timezone.utc).isoformat(),
    })
    print(f"      ep #{row['episode_number']} id={row['id']}")
    print("\nDONE.")


def main() -> None:
    p = argparse.ArgumentParser()
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--slug", help="Wisdom slug to generate")
    g.add_argument("--pick-next", action="store_true", help="Pick first unpublished slug")
    p.add_argument("--live", action="store_true", help="Actually generate + upload + write")
    args = p.parse_args()

    if args.pick_next:
        if not (SUPABASE_URL and SUPABASE_SERVICE_KEY):
            sys.exit("--pick-next requires SUPABASE_URL / SUPABASE_SERVICE_KEY")
        if args.live:
            existing = episode_published_today_utc()
            if existing:
                print(
                    f"Today's episode already published "
                    f"(#{existing['episode_number']} {existing['slug']} "
                    f"at {existing['published_at']}) — skipping to preserve "
                    f"daily cadence. Pass --slug <name> to force a specific "
                    f"slug if this was intentional."
                )
                return
        slug = pick_next_unpublished_slug()
        if not slug:
            # Genuinely nothing left to publish is not a failure — the daily
            # cron should exit cleanly so it doesn't fire a false-alarm
            # "workflow failed" email. Add wisdom essays to resume episodes.
            print("No unpublished wisdom slugs remaining — nothing to "
                  "publish, exiting cleanly.")
            return
        print(f"picked: {slug}")
    else:
        slug = args.slug

    run(slug, args.live)


if __name__ == "__main__":
    main()
