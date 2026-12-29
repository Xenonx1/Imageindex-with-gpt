"""Tags from file names and neighbouring messages. No AI, runs beside the AI tagger."""
import re, asyncio, logging
from collections import Counter
import db, context, torrents

GENERIC = set("img image images photo photos pic pics dsc dscn pxl screenshot whatsapp telegram file "
              "jpg jpeg png webp gif zip rar part copy final edit hd uhd at of the".split())

def stem(caption):
    """'01_Some Set_(12) 1920x1080.jpg' -> 'some set'."""
    text = (caption or "").strip().split("\n")[0]
    text = re.sub(r"https?://\S+|[@#]\w+", " ", text)
    text = re.sub(r"\.(jpe?g|png|webp|gif|bmp|heic)\b.*$", "", text, flags=re.I)
    words = [w for w in re.findall(r"[^\W_]+", text.lower())
             if w not in GENERIC and not re.fullmatch(r"\d+|\d+x\d+|[0-9a-f]{8,}|\d+[kp]", w)]
    return " ".join(words[:6])

def runs(rows, gap=3):
    """Messages next to each other form one batch."""
    run = []
    for r in rows:
        if run and r["msg_id"] - run[-1]["msg_id"] > gap:
            yield run
            run = []
        run.append(r)
    if run:
        yield run

async def worker(bot, lock):
    while True:
        try:
            first = await db.d.images.find_one({"named": {"$ne": True}, "status": {"$ne": "blocked"}},
                                               sort=[("_id", -1)])
            if not first:
                await asyncio.sleep(60)
                continue
            chat = first["chat_id"]
            rows = await db.d.images.find({"chat_id": chat, "named": {"$ne": True},
                                           "status": {"$ne": "blocked"}}).sort("msg_id", 1).limit(200).to_list()
            for run in runs(rows):
                stems = Counter(s for s in (stem(r["caption"]) for r in run) if s)
                shared = stems.most_common(1)[0][0] if stems else ""
                for r in run:
                    album, name = await context.find(bot, lock, chat, r["msg_id"])
                    own = stem(r["caption"])
                    listed = await torrents.names(torrents.key(r["caption"]))
                    names = [n for n in (stem(name) or name, own or shared, stem(album)) if n] + listed
                    await db.d.images.update_one({"_id": r["_id"]}, {"$set": {"named": True}, "$addToSet": {
                        "tags": {"$each": list(dict.fromkeys(t for t in map(db.slug, names) if t))},
                        "words": {"$each": db.words(name, album, *names)}}})
                await asyncio.sleep(0.05)
        except Exception:
            logging.getLogger("auto").exception("name tagger")
            await asyncio.sleep(60)
