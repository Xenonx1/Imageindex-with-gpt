"""Reads .torrent file lists and tags images whose filename matches."""
import re
import db

IMAGE = re.compile(r"\.(jpe?g|png|webp|gif|bmp|heic)$", re.I)

def decode(data, i=0):
    """Minimal bencode reader: returns (value, next position)."""
    c = data[i:i + 1]
    if c == b"i":
        end = data.index(b"e", i)
        return int(data[i + 1:end]), end + 1
    if c in (b"l", b"d"):
        i, items = i + 1, []
        while data[i:i + 1] != b"e":
            value, i = decode(data, i)
            items.append(value)
        return (items if c == b"l" else dict(zip(items[::2], items[1::2]))), i + 1
    colon = data.index(b":", i)
    end = colon + 1 + int(data[i:colon])
    return data[colon + 1:end], end

def key(text):
    """'path/01_Name.JPG\\nmore' -> '01_name' ; too-common names give ''."""
    name = (text or "").strip().split("\n")[0].split("/")[-1].strip()
    k = IMAGE.sub("", re.sub(r"(\.(jpe?g|png|webp|gif|bmp|heic))\b.*$", r"\1", name, flags=re.I)).lower()
    return k if len(k) >= 6 and not k.isdigit() else ""

def files(data):
    info = decode(data)[0][b"info"]
    text = lambda b: b.decode("utf-8", "replace")
    title = text(info.get(b"name.utf-8") or info[b"name"])
    out = []
    for f in info.get(b"files", [{b"path": [title.encode()]}]):
        path = [text(p) for p in (f.get(b"path.utf-8") or f[b"path"])]
        if IMAGE.search(path[-1]) and key(path[-1]):
            out.append((key(path[-1]), path[:-1]))
    return title, out

async def names(k):
    """Set and folder names, only if exactly one torrent has this filename."""
    docs = await db.d.tfiles.find({"key": k}).limit(2).to_list() if k else []
    return [docs[0]["torrent"], *docs[0]["folders"]] if len(docs) == 1 else []

async def store(data):
    """Saves a torrent's file list and retags matching images already indexed."""
    title, found = files(data)
    for k, folders in found:
        await db.d.tfiles.update_one({"key": k, "torrent": title}, {"$set": {"folders": folders}}, upsert=True)
    keys, tagged = {k for k, _ in found}, 0
    if keys:
        async for r in db.d.images.find({"status": {"$ne": "blocked"}}, {"caption": 1}):
            k = key(r.get("caption"))
            if k in keys and (n := await names(k)):
                await db.d.images.update_one({"_id": r["_id"]}, {"$addToSet": {
                    "tags": {"$each": [t for t in map(db.slug, n) if t]}, "words": {"$each": db.words(*n)}}})
                tagged += 1
    return title, len(found), tagged
