"""Finds the batch name and album caption that belong to an image."""
import os, re, asyncio
from urllib.parse import unquote_plus

ARCHIVE = re.compile(r"\.(zip|rar|7z|cbz|cbr|torrent)(\.\d+)?$", re.I)
JUNK = re.compile(r"^(\[[^\]]*\]\.?)?t?\d+$", re.I)     # names like [site].t123456
POSITION = os.getenv("ZIP_POSITION", "nearest")          # nearest | before | after
RANGE = 20
cache = {}

def clean(name):
    name = ARCHIVE.sub("", name or "").strip()
    return "" if JUNK.match(name) else name

def entry(m):
    text = m.message or ""
    name = (m.file.name or "") if m.document else ""
    dn = re.search(r"magnet:\?\S*?[?&]dn=([^&\s]+)", text)
    done = re.search(r"^\W*Name\W*:\s*(.+)$", text, re.M)      # leech bot summary
    source = unquote_plus(dn[1]) if dn else done[1] if done else name if ARCHIVE.search(name) else ""
    return m.grouped_id, text, clean(source), m.reply_to_msg_id

async def load(bot, lock, chat_id, msg_id):
    if (chat_id, msg_id) not in cache:
        ids = list(range(max(1, msg_id - 80), msg_id + RANGE + 1))
        async with lock:
            msgs = await bot.get_messages(chat_id, ids=ids)
            await asyncio.sleep(1)
        if len(cache) > 5000:
            cache.clear()
        for i, m in zip(ids, msgs):
            cache[(chat_id, i)] = entry(m) if m else (None, "", "", None)
    return cache[(chat_id, msg_id)]

async def find(bot, lock, chat_id, msg_id):
    group = (await load(bot, lock, chat_id, msg_id))[0]
    await load(bot, lock, chat_id, msg_id + RANGE)      # make sure the look-ahead is there
    near = {i: cache.get((chat_id, i)) for i in range(msg_id - RANGE, msg_id + RANGE + 1)}
    near = {i: v for i, v in near.items() if v}
    album = [i for i, v in near.items() if group and v[0] == group] or [msg_id]
    caption = " ".join(near[i][1] for i in sorted(album) if i in near and near[i][1])
    name, current = "", msg_id
    for _ in range(300):                 # image -> leech command -> magnet / torrent
        parent = (await load(bot, lock, chat_id, current))[3]
        if not parent or parent >= current:
            break
        current = parent
        name = (await load(bot, lock, chat_id, current))[2]
        if name:
            break
    if not name:                         # otherwise the closest archive or summary
        found = []
        for i, v in near.items():
            if v[2]:
                after = i > max(album)
                gap = i - max(album) if after else min(album) - i
                if 0 < gap <= RANGE and POSITION in ("nearest", "after" if after else "before"):
                    found.append((gap, not after, v[2]))
        name = min(found)[2] if found else ""
    return caption[:500], name[:200]
