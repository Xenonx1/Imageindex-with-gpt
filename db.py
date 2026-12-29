import re
from pymongo import AsyncMongoClient
from pymongo.errors import DuplicateKeyError

d = None
TOKEN = re.compile(r"[^\W_]+")

def words(*texts):
    return sorted(set(TOKEN.findall(" ".join(t or "" for t in texts).lower())))

def slug(text):
    return "_".join(TOKEN.findall((text or "").lower()))[:40]

async def init(url):
    global d
    d = AsyncMongoClient(url).get_default_database(default="img_bot")
    await d.images.create_index([("chat_id", 1), ("msg_id", 1)], unique=True)
    await d.images.create_index("photo_id", unique=True)
    await d.images.create_index("words")
    await d.images.create_index("tags")
    await d.images.create_index("status")
    await d.tfiles.create_index("key")

async def add_image(msg, chat_id, chat_title, topic):
    if not msg or not msg.photo:        # files sent as documents are skipped
        return 0
    caption = msg.message or ""
    auto = [t for t in (slug(chat_title), slug(topic)) if t]
    own = [t.lower() for t in re.findall(r"#(\w+)", caption)]
    try:
        r = await d.images.update_one(
            {"chat_id": chat_id, "msg_id": msg.id},
            {"$set": {"photo_id": msg.photo.id, "caption": caption},
             "$setOnInsert": {"status": "new", "ai": ""},
             "$addToSet": {"tags": {"$each": own + auto},
                           "words": {"$each": words(caption, chat_title, topic)}}},
            upsert=True)
    except DuplicateKeyError:
        return 0
    return 1 if r.upserted_id else 0

async def search(q, limit, offset, tagged_only):
    tags = [t.lower() for t in re.findall(r"#(\w+)", q)]
    rest = re.sub(r"#\w+", " ", q)
    cond = [{"status": "ok"} if tagged_only else {"status": {"$ne": "blocked"}}]
    if tags:
        cond.append({"tags": {"$all": tags}})
    for raw in rest.split():
        for w in words(raw):
            cond.append({"words": {"$regex": "^" + w}} if raw.endswith("*") else {"words": w})
    cur = d.images.find({"$and": cond}).sort("_id", -1).skip(offset).limit(limit)
    return await cur.to_list()
