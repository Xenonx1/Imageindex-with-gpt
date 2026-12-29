# Telegram Image Indexer (no AI)

A Telegram image indexer rebuilt around deterministic rules. It does not call an AI API,
download ML models, use face recognition, or run a vision-language model.

## What it indexes

- Telegram photos from chats/channels you add.
- Filename, caption, nearby album/message context, topic names, and optional torrent file lists.
- OCR text found in the image. It OCRs the full image and gives extra attention to the bottom-right
  corner, where creator/watermark labels are often placed.
- Search tags for explicit terms such as `milf`, `ass`, `anal`, `boobs`, `big_boobs`,
  `natural_boobs`, and `onlyfans` **only when those words are present in filename/context/OCR**.
- OCR-visible creator handles/names and other text become searchable words/tags.
- Inline search: `@YourBot milf`, `@YourBot #onlyfans`, `@YourBot creatorname`.

## Important limits (because this is strictly non-AI)

It cannot look at pixels and reliably decide that an image depicts a particular body feature,
sexual act, or person. It therefore does **not** invent tags such as `natural_boobs` from visual
appearance and does **not** identify porn performers by face. A performer/creator name is indexed
only if it is written in the filename, caption, nearby source context, or readable watermark/OCR.
OCR can misread stylized or low-resolution text. This is intentional: no identity guesses.

## Deploy to Render

1. Create a MongoDB database (MongoDB Atlas is suitable) and allow Render to connect.
2. Push this folder to your own GitHub repository.
3. Create a Render Blueprint from `render.yaml`.
4. Add these environment variables in Render:
   - `API_ID` and `API_HASH` from Telegram's developer portal
   - `BOT_TOKEN` from BotFather
   - `MONGODB_URL`
   - `ADMIN_ID` (numeric Telegram user ID; comma-separated for multiple admins)
   - `SESSION_STRING` (recommended for historical indexing; see below)
5. In BotFather, enable inline mode with `/setinline`.
6. Add the bot to source chats with permission to read new posts. For private channels, the reader
   account must also be a member.
7. DM the bot `/add @channelusername`, then `/index`.

Render's build command installs Tesseract OCR and Python dependencies. No model cache or GPU is
needed. A paid always-on Render service is recommended; free instances may sleep and interrupt
indexing. Persistent disk is not required because MongoDB stores the index.

## Telegram historical indexing

Telegram bot accounts generally cannot read arbitrary old channel history. Set `SESSION_STRING`
to a Telethon **user-account** StringSession for an account that is already a member of each source
chat. The bot token remains the inline/search bot; the user session reads historical messages.
Keep the session string private like a password. If exposed, revoke the Telegram session and
generate a new one. If no session is configured, live indexing may work but historical indexing
may fail depending on chat permissions.

## Commands

- `/start` or `/help` — help
- `/add <chat id or @username>` — add a source chat
- `/chats` — list sources and indexed counts
- `/index [chat id]` — index history and resume
- `/reindex [chat id]` — start indexing from the beginning
- `/stop` — stop current indexing jobs
- `/tags [word]` — show popular tags as inline-search buttons
- `/stats` — counts
- `/tag` — reply to a previously indexed image to requeue its text extraction
- `/batch [count] <tag>` — reply to the first image in a run to add a tag to following images
- `/remove <chat id>` — remove a source and its indexed rows
- `/title <chat id> <name>` — set a source label
- `/autotag` — rerun filename/context tagging
- `/retry [all]` — retry failed items

Send a `.torrent` file to the bot in a private chat to add filename-to-folder metadata.

## Search

Enable inline mode in BotFather. Then type `@YourBot search words` in any Telegram chat.
Use `#tag` for an exact tag filter and `word*` for prefix matching. Admin users can search all
indexed rows; other users see only rows marked available by the bot's existing access rules.
Set `PUBLIC_INLINE=true` only if you intend to expose your indexed collection publicly.

## Notes

- Only index material you have the right to access and store.
- OCR is local Tesseract; text is not sent to a third-party service.
- The index stores Telegram message references, not a separate permanent copy of every image.


## Custom tags and quiet background operation

Reply to an indexed image in its source chat with:

- `/tagadd tag1, tag2` — add searchable custom tags.
- `/tagdel tag1, tag2` — remove those tags.
- `/scene label` — save a manually verified scene label as a searchable tag.
- `/batch [count] label` — apply a tag to a run of images.

The worker indexes in the background. It sends no periodic progress edits or unsolicited completion messages; it replies only to commands. Errors and progress are written to Render logs. Telegram FloodWait handling remains enabled through Telethon, and history reads are serialized with pauses.

### Scene-identification limitation

This project intentionally uses no AI model or external AI API. It can infer broad labels only when those terms appear in filenames, captions, archive names, nearby text, or OCR. It cannot inspect pixels and reliably determine a specific sexual act, scene, or performer. Scene labels added with `/scene` are manual labels. Do not treat text-derived labels as verified visual classifications.
