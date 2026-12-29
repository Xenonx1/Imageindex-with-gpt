"""Deterministic image indexing. No ML models, AI APIs, or face recognition.

Tags are derived only from filenames/captions/context and OCR-visible text.
The bot does not infer sexual acts/body features from pixels or identify people by face.
"""
import asyncio, io, logging, os, re
from PIL import Image, ImageOps

log = logging.getLogger("text_index")
IMAGE_WORDS = {
    "milf": ("milf",), "anal": ("anal",), "ass": ("ass", "booty"),
    "boobs": ("boob", "boobs", "breast", "breasts", "tits"),
    "big_boobs": ("big boobs", "huge boobs", "large breasts", "big tits"),
    "natural_boobs": ("natural boobs", "natural breasts", "real breasts"),
    "onlyfans": ("onlyfans", "only fans", "of.com"),
    "pornstar": ("pornstar", "porn star", "xxx star"),
}
# Scene labels are inferred ONLY from text supplied with the image (filename,
# caption, album/archive context or OCR). They are not visual scene recognition.
SCENE_WORDS = {
    "solo": ("solo", "selfie", "self shot"),
    "couple": ("couple", "duo", "two people"),
    "group": ("group", " threesome", "orgy"),
    "lingerie": ("lingerie", "underwear", "bra and panties"),
    "cosplay": ("cosplay", "costume", "roleplay"),
    "shower": ("shower", "bathroom"),
    "outdoor": ("outdoor", "outside", "beach"),
    "bedroom": ("bedroom", "bed scene", "on bed"),
    "fitness": ("gym", "fitness", "workout"),
}

GENERIC = set("the and for with from this that image photo video jpg jpeg png webp gif "
              "official original free full set collection part".split())

def slug(s):
    return "_".join(re.findall(r"[^\W_]+", (s or "").lower(), re.UNICODE))[:48]

def _ocr(data):
    """OCR full image plus bottom-right watermark area; gracefully degrades if unavailable."""
    try:
        import pytesseract
        im = ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert("RGB")
        im.thumbnail((1800, 1800))
        w, h = im.size
        full = pytesseract.image_to_string(im, config="--psm 11")
        # Watermarks/usernames are commonly placed in this corner.
        crop = im.crop((int(w * .62), int(h * .68), w, h))
        corner = pytesseract.image_to_string(crop, config="--psm 11")
        return full, corner
    except Exception as exc:
        log.info("OCR unavailable or failed: %s", exc)
        return "", ""

def _terms(text):
    low = re.sub(r"[_\-.]+", " ", (text or "").lower())
    tags = set()
    for tag, variants in IMAGE_WORDS.items():
        if any(re.search(r"(?<!\w)" + re.escape(v) + r"(?!\w)", low) for v in variants):
            tags.add(tag)
    for scene, variants in SCENE_WORDS.items():
        if any(re.search(r"(?<!\w)" + re.escape(v.strip()) + r"(?!\w)", low) for v in variants):
            tags.add(scene)
    # Keep useful filename/context phrases as searchable tags, not every common word.
    for phrase in re.findall(r"#[\w]+|@[\w.]+", text or ""):
        tags.add(slug(phrase.lstrip("#@")))
    return tags

def _analyze(data, context=""):
    full, corner = _ocr(data)
    source = " ".join((context or "", full, corner))
    tags = _terms(source)
    # OCR terms are searchable; skip generic/noisy one-character tokens.
    tokens = re.findall(r"[^\W_]{2,}", source.lower(), re.UNICODE)
    tags.update(slug(t) for t in tokens if t not in GENERIC and len(t) <= 40)
    # Preserve phrases from the supplied filename/context as an additional tag.
    for phrase in re.split(r"[\n|]+", context or ""):
        value = slug(phrase)
        if value and len(value) > 2:
            tags.add(value)
    # Only OCR-visible names/handles are indexed. There is deliberately no face matching.
    caption = " ".join(dict.fromkeys((full + " " + corner).split()))[:600]
    return "ok", caption, sorted(t for t in tags if len(t) > 1)[:100]

async def describe(http, data, context=""):
    return await asyncio.to_thread(_analyze, data, context)
