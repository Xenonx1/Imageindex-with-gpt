import os, re, asyncio, logging
from aiohttp import web
from telethon import TelegramClient, Button, events, utils
from telethon.sessions import StringSession
from telethon.tl.types import InputPeerChannel, Chat, MessageActionTopicCreate, MessageActionTopicEdit
import db, local_tags, context, auto, torrents

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("bot")
ADMINS = {int(x) for x in os.environ["ADMIN_ID"].split(",") if x.strip()}
PUBLIC = os.getenv("PUBLIC_INLINE", "").lower() == "true"
bot = TelegramClient(StringSession(), int(os.environ["API_ID"]), os.environ["API_HASH"],
                     flood_sleep_threshold=600)
jobs = {}                       # chat_id -> index task
paused = False
wake = asyncio.Event()
fetch_lock = asyncio.Lock()     # one history request at a time across all groups
_entity_cache = {}
reader = bot  # falls back to bot for live-message-only operation

dialog_lock = asyncio.Lock()

async def resolve_chat(chat_id):
    """Resolve a chat for the reader. The chat list is walked by one job at a time."""
    if chat_id in _entity_cache:
        return _entity_cache[chat_id]
    async with dialog_lock:
        if chat_id not in _entity_cache:
            try:
                _entity_cache[chat_id] = await reader.get_entity(chat_id)
            except (ValueError, TypeError):
                wanted = {c["_id"] async for c in db.d.chats.find({}, {"_id": 1})} | {chat_id}
                async for dialog in reader.iter_dialogs():
                    if dialog.id in wanted:
                        _entity_cache[dialog.id] = dialog.entity
                    if wanted <= _entity_cache.keys():
                        break      # no need to read the rest of the list
    if chat_id not in _entity_cache:
        raise ValueError(f"The session account is not in chat {chat_id}")
    return _entity_cache[chat_id]

async def start_namer():
    """The name tagger starts only after the reader knows the chats."""
    async for c in db.d.chats.find({}, {"_id": 1}):
        try:
            await resolve_chat(c["_id"])
        except Exception as exc:
            log.warning("cannot open %s: %s", c["_id"], exc)
    await auto.worker(reader, fetch_lock)

async def bot_peer(chat_id):
    """The bot's own handle for a chat, remembered across restarts."""
    try:
        peer = await bot.get_input_entity(chat_id)
        if isinstance(peer, InputPeerChannel):
            await db.d.chats.update_one({"_id": chat_id}, {"$set": {"bot_hash": peer.access_hash}})
        return peer
    except ValueError:
        c = await db.d.chats.find_one({"_id": chat_id})
        if not c or "bot_hash" not in c:
            raise
        return InputPeerChannel(utils.resolve_id(chat_id)[0], c["bot_hash"])

HELP = """/add <id or @username>, /chats, /remove <id>
/index [id] load old images (resumes), /reindex [id], /stop
/check, /topics, /title <id> <name>, /stats
Local OCR/name tagging: /tagstatus, /tagpause, /tagresume, /retry [all]
/batch [count] name - reply to the first image to tag a whole set
/tagadd tag1, tag2 | /tagdel tag1 | /scene label (reply to an image)
/purge - delete blocked images from their chats
/autotag - redo tags from file names
Tags use filenames, captions, nearby context and local OCR (no AI/face recognition).\nSend me a .torrent file to tag matching images
/tag - reply to an image in an added chat to tag it again
/tags [word] - popular tags as search buttons
Search: @botname words, #tag, word*"""

def topic_of(m):
    r = m.reply_to
    if r and getattr(r, "forum_topic", False):
        return r.reply_to_top_id or r.reply_to_msg_id
    return None

def is_torrent(m):
    return bool(m.document and (m.file.name or "").lower().endswith(".torrent") and m.file.size < 5_000_000)

async def ingest(m, chat):
    """Saves one message; also learns forum topic names from service messages."""
    action = getattr(m, "action", None)
    if isinstance(action, (MessageActionTopicCreate, MessageActionTopicEdit)) and action.title:
        tid = m.id if isinstance(action, MessageActionTopicCreate) else topic_of(m)
        chat.setdefault("topics", {})[str(tid)] = action.title
        await db.d.chats.update_one({"_id": chat["_id"]}, {"$set": {f"topics.{tid}": action.title}})
        return 0
    if m is not None and is_torrent(m):
        try:
            await torrents.store(await m.download_media(file=bytes))
        except Exception:
            log.exception("torrent")
    if m is None or not m.photo:
        return 0
    topic = chat.get("topics", {}).get(str(topic_of(m)), "")
    n = await db.add_image(m, chat["_id"], chat["title"], topic)
    wake.set()
    return n

async def run_index(chat_id, reply=None):
    """Quiet background history scan: no periodic Telegram messages/edits."""
    try:
        await db.d.chats.update_one({"_id": chat_id}, {"$set": {"indexing": True}})
        chat = await db.d.chats.find_one({"_id": chat_id})
        if not chat:
            return
        entity = await resolve_chat(chat_id)
        latest = await reader.get_messages(entity, limit=1)
        if not latest:
            log.info("no readable messages in %s", chat_id)
            return
        newest_id = latest[0].id
        found = 0
        for start in range(chat.get("last_id", 0) + 1, newest_id + 1, 100):
            ids = list(range(start, min(start + 100, newest_id + 1)))
            async with fetch_lock:
                batch = await reader.get_messages(entity, ids=ids)
                await asyncio.sleep(2)
            for m in batch:
                found += await ingest(m, chat)
            await db.d.chats.update_one({"_id": chat_id}, {"$set": {"last_id": ids[-1]}})
        log.info("background indexing complete: chat=%s new_images=%s", chat_id, found)
    except asyncio.CancelledError:
        log.info("background indexing cancelled: %s", chat_id)
        raise
    except Exception:
        log.exception("background indexing stopped for %s; /index can resume", chat_id)
    finally:
        await db.d.chats.update_one({"_id": chat_id}, {"$set": {"indexing": False}})
        if jobs.get(chat_id) is asyncio.current_task():
            jobs.pop(chat_id, None)

async def notify(text):
    for a in ADMINS:
        try:
            await bot.send_message(a, text)
        except Exception:
            pass

async def tagger():
    while True:
        wake.clear()
        try:
            row = None if paused else await db.d.images.find_one({"status": "new"}, sort=[("_id", -1)])
            if not row:
                await wake.wait()
                continue
            m = await reader.get_messages(await resolve_chat(row["chat_id"]), ids=row["msg_id"])
            if not m or not m.photo:
                await db.d.images.delete_one({"_id": row["_id"]})
                continue
            album, zipname = await context.find(reader, fetch_lock, row["chat_id"], row["msg_id"])
            status, caption, tags = await local_tags.describe(None, await m.download_media(file=bytes),
                                                      " | ".join(filter(None, [zipname, album])))
            change = {"$set": {"status": status, "ai": caption}}
            if status != "blocked" and (zipname or album):
                extra = [db.slug(zipname)] if zipname else []
                change["$addToSet"] = {"tags": {"$each": extra},
                                       "words": {"$each": db.words(zipname, album)}}
            if status == "ok":
                extra = [db.slug(zipname)] if zipname else []
                change["$addToSet"] = {"tags": {"$each": tags + extra},
                    "words": {"$each": db.words(caption, " ".join(tags), zipname, album)}}
            await db.d.images.update_one({"_id": row["_id"]}, change)
            await asyncio.sleep(float(os.getenv("AI_DELAY", "7")))
        except asyncio.TimeoutError as exc:
            log.warning("OCR/tagger retry: %s", exc)
            await asyncio.sleep(60)
        except Exception:
            log.exception("tagger")
            if row:
                await db.d.images.update_one({"_id": row["_id"]}, {"$set": {"status": "error"}})
            await asyncio.sleep(10)
@bot.on(events.NewMessage(pattern=r"^/(\w+)(?:@\w+)?(?:\s+(.+))?$", func=lambda e: e.sender_id in ADMINS))
async def command(e):
    global paused
    cmd, arg = e.pattern_match[1].lower(), (e.pattern_match[2] or "").strip()
    if cmd in ("tagadd", "tagdel", "scene") and e.is_reply:
        m = await e.get_reply_message()
        labels = [db.slug(x) for x in re.split(r"[,;]+", arg) if db.slug(x)]
        if not labels:
            return await e.reply("Use /tagadd tag1, tag2 or /tagdel tag1, tag2 or /scene label (reply to an indexed image).")
        row = await db.d.images.find_one({"chat_id": e.chat_id, "msg_id": m.id, "status": {"$ne": "blocked"}})
        if not row:
            return await e.reply("That image isn't in the index.")
        if cmd == "tagadd":
            await db.d.images.update_one({"_id": row["_id"]}, {"$addToSet": {
                "tags": {"$each": labels}, "custom_tags": {"$each": labels},
                "words": {"$each": db.words(*labels)}}})
            return await e.reply(f"Added: {' '.join('#'+x for x in labels)}")
        if cmd == "tagdel":
            await db.d.images.update_one({"_id": row["_id"]}, {"$pull": {
                "tags": {"$in": labels}, "custom_tags": {"$in": labels}}})
            return await e.reply(f"Removed tags: {', '.join(labels)}")
        await db.d.images.update_one({"_id": row["_id"]}, {"$set": {"scene_label": labels[0]},
            "$addToSet": {"tags": labels[0], "custom_tags": labels[0],
                          "words": {"$each": db.words(*labels)}}})
        return await e.reply(f"Scene label saved: #{labels[0]}")
    if cmd == "tag" and e.is_reply:
        m = await e.get_reply_message()
        r = await db.d.images.update_one({"chat_id": e.chat_id, "msg_id": m.id, "status": {"$ne": "blocked"}},
                                         {"$set": {"status": "new"}})
        wake.set()
        return await e.reply("Queued." if r.matched_count else "That image isn't in the index.")
    if cmd == "batch" and e.is_reply:
        first = (await e.get_reply_message()).id
        head, _, rest = arg.partition(" ")
        count, name = (int(head), rest) if head.isdigit() and rest else (100, arg)
        if not db.slug(name):
            return await e.reply("Use: /batch [count] name, as a reply to the first image")
        rows = await db.d.images.find({"chat_id": e.chat_id, "msg_id": {"$gte": first}},
                                      {"_id": 1}).sort("msg_id", 1).limit(min(count, 2000)).to_list()
        await db.d.images.update_many({"_id": {"$in": [r["_id"] for r in rows]}}, {"$addToSet": {
            "tags": db.slug(name), "words": {"$each": db.words(name)}}})
        return await e.reply(f"Tagged {len(rows)} images #{db.slug(name)}")
    if not e.is_private:
        return
    num = int(arg) if arg.lstrip("-").isdigit() else None
    chats = await db.d.chats.find().to_list()
    if cmd in ("start", "help"):
        await e.reply(HELP)
    elif cmd == "add" and arg:
        try:
            ent = await reader.get_entity(num or arg)
            if isinstance(ent, Chat):
                return await e.reply("Convert the basic group to a supergroup first.")
            chat_id, title = utils.get_peer_id(ent), utils.get_display_name(ent)
            _entity_cache[chat_id] = ent
        except Exception as exc:
            return await e.reply(f"Can't open it. Make the bot admin there. {exc}")
        await db.d.chats.update_one({"_id": chat_id}, {"$set": {"title": title},
                                    "$setOnInsert": {"last_id": 0, "indexing": False}}, upsert=True)
        await e.reply(f"Added {title}. Now /index {chat_id}")
    elif cmd == "tags":
        word = arg.lstrip("#").lower()
        pipe = [{"$match": {"status": {"$ne": "blocked"}}}, {"$unwind": "$tags"}]
        if word:
            pipe.append({"$match": {"tags": {"$regex": re.escape(word)}}})
        pipe += [{"$group": {"_id": "$tags", "n": {"$sum": 1}}}, {"$sort": {"n": -1, "_id": 1}},
                 {"$limit": 40}]
        cur = await db.d.images.aggregate(pipe, allowDiskUse=True)
        found = await cur.to_list()
        if not found:
            return await e.reply("No matching tags yet.")
        buttons = [Button.switch_inline(f"#{t['_id']} ({t['n']})"[:60], f"#{t['_id']}", same_peer=True)
                   for t in found]
        await e.reply("Tap a tag to search. Filter with /tags word",
                      buttons=[buttons[i:i + 2] for i in range(0, len(buttons), 2)])
    elif cmd == "chats":
        lines = [f"{c['title']} | {c['_id']} | {await db.d.images.count_documents({'chat_id': c['_id']})} images"
                 for c in chats]
        await e.reply("\n".join(lines) or "No chats. Use /add.")
    elif cmd == "remove" and num:
        if num in jobs:
            jobs.pop(num).cancel()
        r = await db.d.images.delete_many({"chat_id": num})
        c = await db.d.chats.delete_one({"_id": num})
        await e.reply(f"Removed, {r.deleted_count} images deleted." if c.deleted_count else "Not added.")
    elif cmd in ("index", "reindex"):
        targets = [c["_id"] for c in chats if not num or c["_id"] == num]
        if not targets:
            return await e.reply("Use /add first.")
        for cid in targets:
            if cid not in jobs:
                if cmd == "reindex":
                    await db.d.chats.update_one({"_id": cid}, {"$set": {"last_id": 0}})
                jobs[cid] = asyncio.create_task(run_index(cid, None))
        await e.reply("Indexing started in background. I will only message again if you issue a command.")
    elif cmd == "stop":
        for cid in list(jobs):
            jobs.pop(cid).cancel()
        await db.d.chats.update_many({}, {"$set": {"indexing": False}})
        await e.reply("Stopped. /index resumes.")
    elif cmd == "check":
        lines = []
        for c in chats:
            try:
                p = await bot.get_permissions(c["_id"], "me")
                lines.append(f"{c['title']}: {'admin ✓' if p.is_admin else 'NOT admin ✗'}")
            except Exception as exc:
                lines.append(f"{c['title']}: ✗ {type(exc).__name__}")
        await e.reply("\n".join(lines) or "No chats.")
    elif cmd == "topics":
        lines = [f"{c['title']}: #{db.slug(t)}" for c in chats for t in c.get("topics", {}).values()]
        await e.reply("\n".join(lines)[:4000] or "No topics found yet.")
    elif cmd == "title" and len(arg.split(maxsplit=1)) == 2:
        cid, name = arg.split(maxsplit=1)
        cid = int(cid)
        await db.d.chats.update_one({"_id": cid}, {"$set": {"title": name}})
        await db.d.images.update_many({"chat_id": cid}, {"$addToSet": {
            "tags": db.slug(name), "words": {"$each": db.words(name)}}})
        await e.reply(f"Name set. Tag: #{db.slug(name)}")
    elif cmd in ("stats", "tagstatus"):
        cur = await db.d.images.aggregate([{"$group": {"_id": "$status", "n": {"$sum": 1}}}])
        lines = [f"{r['_id']}: {r['n']}" for r in await cur.to_list()]
        lines.append(f"name-tagged: {await db.d.images.count_documents({'named': True})}")
        await e.reply("\n".join(lines + ["tagger: filename/context + local OCR (no AI)", "PAUSED" if paused else "running"]))
    elif cmd in ("tagpause", "tagresume"):
        paused = cmd == "tagpause"
        wake.set()
        await e.reply("Paused." if paused else "Resumed.")
    elif cmd == "purge":
        rows = await db.d.images.find({"status": "blocked"}, {"chat_id": 1, "msg_id": 1}).to_list()
        if arg.lower() != "confirm":
            return await e.reply(f"{len(rows)} blocked images. /purge confirm deletes them from their "
                                 "chats for good, without showing them.")
        by_chat, done, failed, errors = {}, 0, 0, set()
        for r in rows:
            by_chat.setdefault(r["chat_id"], []).append(r)
        deleter, session = bot, os.getenv("SESSION_STRING", "").strip()
        if session:                     # a user account can delete old posts
            deleter = TelegramClient(StringSession(session), int(os.environ["API_ID"]),
                                     os.environ["API_HASH"], receive_updates=False)
            await deleter.connect()
            if not await deleter.is_user_authorized():
                await deleter.disconnect()
                return await e.reply("SESSION_STRING is invalid or expired.")
            await deleter.get_dialogs()     # learns the chats
        for cid, items in by_chat.items():
            for n in range(0, len(items), 100):
                part = items[n:n + 100]
                try:
                    p = await deleter.get_permissions(cid, "me")
                    if not p.delete_messages:
                        raise PermissionError("no delete permission")
                    await deleter.delete_messages(cid, [r["msg_id"] for r in part])
                    await db.d.images.delete_many({"_id": {"$in": [r["_id"] for r in part]}})
                    done += len(part)
                except Exception as exc:
                    log.exception("purge")
                    failed += len(part)
                    errors.add(f"{cid}: {type(exc).__name__}: {exc}"[:200])
        if deleter is not bot:
            await deleter.disconnect()
        await e.reply("\n".join([f"Deleted {done}. Failed {failed}."] + sorted(errors))[:4000])
    elif cmd == "autotag":
        r = await db.d.images.update_many({}, {"$set": {"named": False}})
        await e.reply(f"Name tagging will redo {r.modified_count} images.")
    elif cmd == "retry":
        again = ["error", "refused"] + (["ok"] if arg.lower() == "all" else [])
        r = await db.d.images.update_many({"status": {"$in": again}}, {"$set": {"status": "new"}})
        wake.set()
        await e.reply(f"Queued {r.modified_count} again.")

@bot.on(events.NewMessage())
async def live(e):
    if e.sender_id in ADMINS and e.is_private and is_torrent(e.message):
        try:
            title, count, tagged = await torrents.store(await e.message.download_media(file=bytes))
            await e.reply(f"{title[:200]}: {count} images listed, {tagged} indexed images tagged.")
        except Exception as exc:
            await e.reply(f"Couldn't read that torrent: {exc}")
    elif e.photo or is_torrent(e.message):
        chat = await db.d.chats.find_one({"_id": e.chat_id})
        if chat:
            await ingest(e.message, chat)

@bot.on(events.MessageDeleted())
async def deleted(e):
    if e.chat_id:
        await db.d.images.delete_many({"chat_id": e.chat_id, "msg_id": {"$in": e.deleted_ids}})

@bot.on(events.InlineQuery())
async def inline(e):
    admin = e.sender_id in ADMINS
    if not (admin or PUBLIC):
        return await e.answer([], private=True)
    offset = int(e.offset or 0)
    rows = await db.search(e.text, 30, offset, tagged_only=not admin)
    by_chat, photos = {}, {}
    for r in rows:
        by_chat.setdefault(r["chat_id"], []).append(r["msg_id"])
    for cid, ids in by_chat.items():     # fresh fetch: file references expire
        try:
            for m in await bot.get_messages(await bot_peer(cid), ids=ids):
                if m and m.photo:
                    photos[(cid, m.id)] = m.photo
        except Exception as exc:
            log.warning("cannot read %s: %s", cid, exc)
    results = [await e.builder.photo(photos[k], id=str(photos[k].id))
               for r in rows if (k := (r["chat_id"], r["msg_id"])) in photos]
    log.info("inline %r: %d matches, %d loaded", e.text, len(rows), len(results))
    await e.answer(results, gallery=True, private=True, cache_time=5,
                   next_offset=str(offset + 30) if len(rows) == 30 else None)

async def main():
    app = web.Application()
    app.router.add_get("/", lambda _: web.Response(text="ok"))
    app.router.add_get("/health", lambda _: web.Response(text="ok"))
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", "10000"))).start()
    await db.init(os.environ["MONGODB_URL"])
    await bot.start(bot_token=os.environ["BOT_TOKEN"])
    global reader
    session_string = os.getenv("SESSION_STRING", "").strip()
    if session_string:
        reader = TelegramClient(StringSession(session_string), int(os.environ["API_ID"]),
                                os.environ["API_HASH"], receive_updates=False,
                                flood_sleep_threshold=600)
        await reader.connect()
        if not await reader.is_user_authorized():
            raise RuntimeError("SESSION_STRING is invalid/expired; generate a fresh user session.")
        log.info("Historical reader user session connected.")
    else:
        log.warning("SESSION_STRING not configured: historical channel indexing will fail for bot accounts.")
    if os.getenv("LOCAL_TAGGER", "true").lower() == "true":
        worker = asyncio.create_task(tagger())
    namer = asyncio.create_task(start_namer())
    async for c in db.d.chats.find({"indexing": True}):     # resume after a restart
        jobs[c["_id"]] = asyncio.create_task(run_index(c["_id"], None))
    await bot.run_until_disconnected()

if __name__ == "__main__":
    bot.loop.run_until_complete(main())
