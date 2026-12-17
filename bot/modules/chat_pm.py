from asyncio import create_task, sleep
from time import time

from pyrogram.enums import ChatMemberStatus, ChatType

from .. import LOGGER, user_data
from ..core.config_manager import Config
from ..helper.ext_utils.db_handler import database
from ..helper.telegram_helper.button_build import ButtonMaker
from ..helper.telegram_helper.tg_utils import CHATPM_PENDING

DELETE_AFTER = 30
_ADMINS = {ChatMemberStatus.OWNER, ChatMemberStatus.ADMINISTRATOR}
_recent = {}
_state = {}
_tasks = set()


def _schedule_delete(client, chat_id, msg_id, expect):
    task = create_task(_delete_later(client, chat_id, msg_id, expect))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def _delete_later(client, chat_id, msg_id, expect):
    await sleep(DELETE_AFTER)
    if _state.get((chat_id, msg_id)) != expect:
        return
    _state.pop((chat_id, msg_id), None)
    try:
        await client.delete_messages(chat_id, msg_id)
    except Exception as e:
        LOGGER.error(f"CHAT_PM: Failed to delete message {msg_id} in {chat_id}: {e}")


async def chat_pm_joined(client, update):
    if not Config.CHAT_PM:
        return
    new = update.new_chat_member
    if not new or not new.user or new.user.id != client.me.id:
        return
    chat = update.chat
    if chat.type != ChatType.CHANNEL or new.status != ChatMemberStatus.ADMINISTRATOR:
        return
    old = update.old_chat_member
    if old and old.status == ChatMemberStatus.ADMINISTRATOR:
        return
    actor = update.from_user
    if not actor or CHATPM_PENDING.get(actor.id, 0) < time():
        LOGGER.info(f"CHAT_PM: bot added to channel {chat.id} outside Join flow, ignored")
        return
    now = time()
    if now - _recent.get(chat.id, 0) < 15:
        return
    _recent[chat.id] = now
    CHATPM_PENDING.pop(actor.id, None)
    LOGGER.info(f"CHAT_PM: bot added to channel {chat.id}, sending Verify button")
    buttons = ButtonMaker()
    buttons.data_button("Verify", "chatpm verify")
    msg = (
        "⌬ <b>Verify Channel :</b>\n│\n"
        "┠ Your channel is linked successfully. Files and links from your "
        "tasks will now be delivered to this channel.\n"
        "<blockquote>Now return to the bot group and retry your command "
        "to start the task.</blockquote>"
    )
    try:
        sent = await client.send_message(
            chat.id, msg, reply_markup=buttons.build_menu(1)
        )
    except Exception as e:
        LOGGER.error(f"CHAT_PM: Failed to send Verify button in {chat.id}: {e}")
        return
    _state[(chat.id, sent.id)] = "verify"
    _schedule_delete(client, chat.id, sent.id, "verify")


async def chat_pm_verify(client, query):
    if not query.message:
        return
    chat = query.message.chat
    user = query.from_user
    if not Config.CHAT_PM:
        return await query.answer("This feature is turned off.", show_alert=True)
    if chat.type != ChatType.CHANNEL:
        return await query.answer("Only channels can be verified.", show_alert=True)
    try:
        member = await client.get_chat_member(chat.id, user.id)
        bot_member = await client.get_chat_member(chat.id, client.me.id)
    except Exception as e:
        LOGGER.error(f"CHAT_PM: Verify check failed in {chat.id}: {e}")
        return await query.answer("Could not check rights. Try again.", show_alert=True)
    if member.status not in _ADMINS:
        return await query.answer(
            "Only the owner/admins of this channel can verify.", show_alert=True
        )
    priv = bot_member.privileges
    if bot_member.status != ChatMemberStatus.ADMINISTRATOR or not (
        priv and priv.can_post_messages
    ):
        return await query.answer(
            "Make the bot admin with 'Post Messages' permission, then verify.",
            show_alert=True,
        )
    udata = user_data.setdefault(user.id, {})
    old_pm = udata.get("CHAT_PM_ID")
    udata["CHAT_PM_ID"] = chat.id
    # verified channel shows up as the user's Leech Dump; a different dump the
    # user chose on their own is left untouched
    cur_dump = udata.get("LEECH_DUMP_CHAT")
    if not cur_dump or str(cur_dump).split("|", 1)[0].strip() == str(old_pm):
        udata["LEECH_DUMP_CHAT"] = chat.id
    await database.update_user_data(user.id)
    await query.answer("Verified ✅")
    _state.pop((chat.id, query.message.id), None)
    try:
        await query.message.delete()
    except Exception as e:
        LOGGER.error(f"CHAT_PM: Failed to delete Verify message: {e}")
