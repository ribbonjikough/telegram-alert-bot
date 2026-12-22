"""Telegram handlers. Everything works in the owner's private chat only."""
from __future__ import annotations

import asyncio
import html
import logging

from telegram import (InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, KeyboardButtonRequestChat,
                      LinkPreviewOptions, ReplyKeyboardMarkup, ReplyKeyboardRemove, Update)
from telegram.constants import ChatMemberStatus, ChatType, ParseMode
from telegram.error import BadRequest, Conflict, Forbidden, InvalidToken, NetworkError, RetryAfter, TelegramError
from telegram.ext import (ApplicationHandlerStop, CallbackQueryHandler, ChatMemberHandler, CommandHandler,
                          ContextTypes, MessageHandler, TypeHandler, filters)

from bot.src.config import OWNER_PM_TITLE
from bot.src.formatter import build_list_text
from bot.src.sender import DestinationLost, tg_call
from bot.src.supportedsites import get_site, match_site, supported_labels

log = logging.getLogger(__name__)

DENIED = "You are not allowed to use this bot. Please contact t.me/ribbonjikough"
REQUEST_IDS = {"group": 1, "channel": 2}
KIND_BY_REQUEST = {v: k for k, v in REQUEST_IDS.items()}
KIND_TYPES = {"group": ("group", "supergroup"), "channel": ("channel",)}
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)

START_TEXT = """Feed reader bot for X / Twitter and Danbooru.

Commands (private chat only):
/group - choose a saved group or configure a new one
/channel - choose a saved channel or configure a new one
/group_list - list saved groups and channels (alias: /destinations)
/add <link or @handle> - subscribe the selected chat to an X account or a Danbooru search
/remove - choose a subscription to remove (or /remove <link>)
/list - show the subscriptions of the selected chat
/check - check all feeds now
/cancel - go back to this private chat

How it works: by default feeds go to this private chat. To send feeds to a group or channel, add the bot to it and promote the bot to Administrator, then use /group or /channel and pick it. After that, /add, /remove and /list apply to the selected chat until you send /cancel. New posts are checked every hour."""


def _db(context):
    return context.bot_data["db"]


def _describe(sub) -> tuple[str, str]:
    """(name, site label) of a stored subscription, for /list and the remove buttons."""
    try:
        site = get_site(sub["source"])
    except KeyError:  # a site that is no longer enabled
        return sub["twitter_username"], sub["source"]
    return site.describe(sub["twitter_username"], sub["twitter_url"]), site.label


def _type_str(chat_type) -> str:
    return str(getattr(chat_type, "value", chat_type))


# access control -----------------------------------------------------------------

async def guard(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs before every handler. Only the allowed user in a private chat gets through."""
    if update.my_chat_member:
        return  # handled by on_my_chat_member, which decides by itself
    chat, user = update.effective_chat, update.effective_user
    allowed = context.bot_data["settings"].allowed_user_id
    if chat is None or chat.type != ChatType.PRIVATE:
        raise ApplicationHandlerStop  # groups and channels are ignored
    if user is not None and user.id == allowed:
        return
    if update.message:
        await update.message.reply_text(DENIED)
    raise ApplicationHandlerStop


# helpers ------------------------------------------------------------------------

async def _selected(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """The destination /add, /remove and /list act on. Defaults to the private chat."""
    db, uid = _db(context), update.effective_user.id
    await db.upsert_destination(uid, uid, "private", OWNER_PM_TITLE, True)
    row = await db.get_destination(uid, context.user_data.get("dest", uid))
    if row is None:
        context.user_data.pop("dest", None)
        row = await db.get_destination(uid, uid)
    return row


def _labels(rows) -> dict:
    """Button label per saved destination. Duplicate titles get the chat id appended."""
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["title"]] = counts.get(r["title"], 0) + 1
    return {(r["title"] if counts[r["title"]] == 1 else f"{r['title']} ({r['target_chat_id']})"): r for r in rows}


# commands -----------------------------------------------------------------------

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    await _db(context).upsert_destination(uid, uid, "private", OWNER_PM_TITLE, True)
    await update.message.reply_text(START_TEXT)


async def _pick(update: Update, context: ContextTypes.DEFAULT_TYPE, kind: str) -> None:
    uid = update.effective_user.id
    rows = [r for r in await _db(context).list_destinations(uid) if r["chat_type"] in KIND_TYPES[kind]]
    labels = _labels(rows)
    parts = update.message.text.split(maxsplit=1)
    wanted = parts[1].strip() if len(parts) > 1 else ""
    if wanted:
        row = labels.get(wanted)
        if row is None:
            await update.message.reply_text(f"No saved {kind} named '{wanted}'. Send /{kind} to see the list.")
            return
        context.user_data["dest"] = row["target_chat_id"]
        await update.message.reply_text(
            f"Selected {kind}: {row['title']}\nUse /add, /remove and /list for it. Send /cancel to go back "
            "to your private chat.", reply_markup=ReplyKeyboardRemove())
        return
    request = KeyboardButtonRequestChat(REQUEST_IDS[kind], chat_is_channel=(kind == "channel"))
    keyboard = [[KeyboardButton(f"-- Configure a new {kind} --", request_chat=request)]]
    keyboard += [[f"/{kind} {label}"] for label in labels]
    await update.message.reply_text(
        f"Choose a {kind}:", reply_markup=ReplyKeyboardMarkup(keyboard, resize_keyboard=True, one_time_keyboard=True))


async def cmd_group(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _pick(update, context, "group")


async def cmd_channel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _pick(update, context, "channel")


async def cmd_group_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    selected = await _selected(update, context)
    rows = await _db(context).list_destinations(update.effective_user.id)
    lines = ["Saved destinations:"]
    for i, r in enumerate(rows, 1):
        mark = "  [selected]" if r["target_chat_id"] == selected["target_chat_id"] else ""
        lines.append(f"{i}. {r['title']} ({r['chat_type']}) id {r['target_chat_id']}, admin: "
                     f"{'yes' if r['is_admin'] else 'no'}{mark}")
    await update.message.reply_text("\n".join(lines))


async def cmd_add(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        await update.message.reply_text("Usage: /add <link or @handle> (several allowed, separated by spaces)")
        return
    dest, db = await _selected(update, context), _db(context)
    lines = []
    for token in context.args:
        try:
            matched = match_site(token)
        except ValueError as exc:
            lines.append(f"{token}: {exc}")
            continue
        if matched is None:
            lines.append(f"{token}: not a supported link or @handle. Supported sites: {supported_labels()}")
            continue
        site, sub = matched
        added = await db.add_subscription(update.effective_user.id, dest["target_chat_id"], site.category,
                                          sub.key, sub.url)
        lines.append(f"{'Added' if added else 'Already subscribed'} ({site.label}): {site.describe(sub.key, sub.url)}")
    lines.append(f"Selected chat: {dest['title']}")
    await update.message.reply_text("\n".join(lines))


async def cmd_remove(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    dest, db = await _selected(update, context), _db(context)
    chat_id = dest["target_chat_id"]
    if context.args:
        lines = []
        for token in context.args:
            try:
                matched = match_site(token)
            except ValueError as exc:
                lines.append(f"{token}: {exc}")
                continue
            if matched is None:
                lines.append(f"{token}: not a supported link or @handle. Supported sites: {supported_labels()}")
                continue
            site, sub = matched
            removed = await db.remove_subscription(chat_id, site.category, sub.key)
            lines.append(f"{'Removed' if removed else 'Not subscribed'} ({site.label}): "
                         f"{site.describe(sub.key, sub.url)}")
        await update.message.reply_text("\n".join(lines))
        return
    subs = await db.list_subscriptions(chat_id)
    if not subs:
        await update.message.reply_text(f"No subscriptions in {dest['title']}.")
        return
    keyboard = [[InlineKeyboardButton(f"{name} ({label})", callback_data=f"rm:{s['id']}")]
                for s in subs for name, label in [_describe(s)]]
    await update.message.reply_text(f"Choose an account to remove from {dest['title']}:",
                                    reply_markup=InlineKeyboardMarkup(keyboard))


async def on_remove_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    db = _db(context)
    # The button carries the subscription id, because a Danbooru search can be too long for Telegram's 64 byte limit.
    sub = await db.get_subscription(int(query.data.split(":", 1)[1]))
    if sub is None or await db.get_destination(update.effective_user.id, sub["target_chat_id"]) is None:
        text = "That subscription was already removed."
    else:
        name, label = _describe(sub)
        await db.remove_subscription(sub["target_chat_id"], sub["source"], sub["twitter_username"])
        text = f"Removed {name} ({label})."
    try:
        await query.answer()
    except BadRequest:
        pass  # the button was pressed long ago; the removal above still happened
    await query.edit_message_text(text)


async def cmd_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    dest = await _selected(update, context)
    subs = await _db(context).list_subscriptions(dest["target_chat_id"])
    await update.message.reply_text(build_list_text(dest["title"], subs, _describe), parse_mode=ParseMode.HTML,
                                    link_preview_options=NO_PREVIEW)


async def cmd_check(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    checker = context.bot_data["checker"]
    if checker.lock.locked():
        await update.message.reply_text("A check is already running.")
        return
    await update.message.reply_text("Checking all feeds now. I will tell you when it is done.")

    async def job() -> None:
        stats = await checker.run()
        await update.message.reply_text(
            f"Check finished. Destinations: {stats['destinations']}, subscriptions: {stats['subscriptions']}, "
            f"posts sent: {stats['posted']}, errors: {stats['errors']}.")

    task = asyncio.create_task(job())
    tasks = context.bot_data.setdefault("tasks", set())
    tasks.add(task)  # keeps a reference so the task is not garbage collected
    task.add_done_callback(tasks.discard)


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data.pop("dest", None)
    await update.message.reply_text("Cancelled. Back to your private chat.", reply_markup=ReplyKeyboardRemove())


# group / channel registration ---------------------------------------------------

async def _verify(bot, chat_id: int, kind: str):
    """Return (chat, None) when the bot is an administrator there, else (None, explanation)."""
    try:
        member = await tg_call(lambda: bot.get_chat_member(chat_id, bot.id))
    except DestinationLost:
        return None, (f"The bot is nowhere to be seen in that {kind}. Add the bot to it and promote it to "
                      f"Administrator, then choose it again with /{kind}.")
    except TelegramError as exc:
        return None, f"Telegram error while checking that {kind}: {exc}"
    if member.status != ChatMemberStatus.ADMINISTRATOR:
        return None, (f"The bot is in that {kind} but is not an Administrator. Promote it to Administrator, "
                      f"then choose it again with /{kind}.")
    try:
        chat = await tg_call(lambda: bot.get_chat(chat_id))
    except (DestinationLost, TelegramError) as exc:
        return None, f"Telegram error while reading that {kind}: {exc}"
    if chat.type == ChatType.CHANNEL and not getattr(member, "can_post_messages", False):
        return None, "The bot is an Administrator of that channel but is not allowed to post messages there."
    return chat, None


async def on_chat_shared(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    shared = update.message.chat_shared
    kind = KIND_BY_REQUEST.get(shared.request_id)
    if kind is None:
        return
    chat, problem = await _verify(context.bot, shared.chat_id, kind)
    if chat is None:
        await update.message.reply_text(problem, reply_markup=ReplyKeyboardRemove())
        return
    uid = update.effective_user.id
    title = chat.title or str(chat.id)
    await _db(context).upsert_destination(uid, chat.id, _type_str(chat.type), title, True)
    context.user_data["dest"] = chat.id
    await update.message.reply_text(
        f"{title} is registered and selected. Send links with /add, remove them with /remove, and use /cancel "
        "to go back to your private chat.", reply_markup=ReplyKeyboardRemove())


async def on_my_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """The bot was added, promoted, demoted or removed somewhere."""
    event, chat = update.my_chat_member, update.my_chat_member.chat
    if chat.type == ChatType.PRIVATE:
        return
    db, notifier = _db(context), context.bot_data["notifier"]
    owner = context.bot_data["settings"].allowed_user_id
    status = event.new_chat_member.status
    title = chat.title or str(chat.id)
    registered = await db.get_destination(owner, chat.id)
    can_post = chat.type != ChatType.CHANNEL or bool(getattr(event.new_chat_member, "can_post_messages", False))

    if status == ChatMemberStatus.ADMINISTRATOR and can_post:
        if event.from_user.id == owner:
            await db.upsert_destination(owner, chat.id, _type_str(chat.type), title, True)
            if registered is None:
                log.info("Registered %s (%s) from a membership update", title, chat.id)
                await notifier.send(f"<b>{html.escape(title)}</b> is ready. Choose it with /{'channel' if chat.type == ChatType.CHANNEL else 'group'} "
                                    "and send links with /add.")
        return
    if status == ChatMemberStatus.ADMINISTRATOR and registered is None and event.from_user.id == owner:
        await notifier.send(f"The bot is an Administrator of <b>{html.escape(title)}</b> but cannot post messages "
                            "there. Enable the post permission for the bot.")
        return
    if registered is not None:
        await db.delete_destination(chat.id)
        log.warning("Bot is no longer an administrator in %s (%s), status %s; destination removed", title, chat.id, status)
        await notifier.send(f"The bot is no longer an Administrator in <b>{html.escape(title)}</b> (status: "
                            f"{html.escape(str(status))}). Its subscriptions were deleted. Add the bot again as "
                            "Administrator and configure the chat from scratch.")


# errors -------------------------------------------------------------------------

async def on_error(update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Central error handler. Transient network trouble is only logged; the rest also goes to the owner."""
    err = context.error
    notifier = context.bot_data.get("notifier")
    if isinstance(err, Conflict):
        log.critical("Telegram 409 Conflict: another instance is polling with this bot token")
        text, key = "<b>Conflict (409)</b>\nAnother instance of the bot is running with this token.", "conflict"
    elif isinstance(err, InvalidToken):
        log.critical("Telegram rejected the bot token (401/404): %s", err)
        text, key = "<b>Invalid bot token</b>\nTelegram rejected the token in .env.", "token"
    elif isinstance(err, RetryAfter):
        log.warning("Telegram flood limit (429): %s", err)
        return
    elif isinstance(err, Forbidden):
        log.warning("Telegram forbade an action (403): %s", err)
        return
    elif isinstance(err, NetworkError) and not isinstance(err, BadRequest):
        log.warning("Network problem talking to Telegram: %s", err)  # includes timeouts and 5xx
        return
    else:
        log.error("Unhandled error: %s", err, exc_info=err)
        text, key = f"<b>Unhandled error</b>\n{html.escape(type(err).__name__)}: {html.escape(str(err))}", \
            f"error:{type(err).__name__}"
    if notifier:
        await notifier.send(text, key=key, with_log_tail=True)


def register(app) -> None:
    app.add_handler(TypeHandler(Update, guard), group=-1)
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("group", cmd_group))
    app.add_handler(CommandHandler("channel", cmd_channel))
    app.add_handler(CommandHandler(["group_list", "destinations"], cmd_group_list))
    app.add_handler(CommandHandler("add", cmd_add))
    app.add_handler(CommandHandler("remove", cmd_remove))
    app.add_handler(CommandHandler("list", cmd_list))
    app.add_handler(CommandHandler("check", cmd_check))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(MessageHandler(filters.StatusUpdate.CHAT_SHARED, on_chat_shared))
    app.add_handler(CallbackQueryHandler(on_remove_button, pattern=r"^rm:"))
    app.add_handler(ChatMemberHandler(on_my_chat_member, ChatMemberHandler.MY_CHAT_MEMBER))
    app.add_error_handler(on_error)
