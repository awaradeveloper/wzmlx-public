from time import time

from pyrogram.enums import ChatMemberStatus, ChatType

from .. import LOGGER, user_data
from ..core.config_manager import Config
from ..helper.ext_utils.db_handler import database
from ..helper.telegram_helper.button_build import ButtonMaker

_ADMINS = {ChatMemberStatus.OWNER, ChatMemberStatus.ADMINISTRATOR}
_recent = {}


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
    now = time()
    if now - _recent.get(chat.id, 0) < 15:
        return
    _recent[chat.id] = now
    LOGGER.info(f"CHAT_PM: bot added to channel {chat.id}, sending Verify button")
    buttons = ButtonMaker()
    buttons.data_button("Verify", "chatpm verify")
    msg = (
        "⌬ <b>Verify Channel :</b>\n│\n"
        "┠ <i>Channel admin, press Verify to link this channel with your account.</i>\n"
        "┖ <i>After that, send your command and link in the bot group.</i>"
    )
    try:
        await client.send_message(chat.id, msg, reply_markup=buttons.build_menu(1))
    except Exception as e:
        LOGGER.error(f"CHAT_PM: Failed to send Verify button in {chat.id}: {e}")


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
    user_data.setdefault(user.id, {})["CHAT_PM_ID"] = chat.id
    await database.update_user_data(user.id)
    await query.answer("Verified ✅", show_alert=True)
    try:
        await query.message.edit_text(
            "⌬ <b>Channel Verified ✅</b>\n│\n"
            f"┠ <b>User</b> → {user.first_name} ( #ID{user.id} )\n"
            "┖ <i>Now send your command and link in the bot group. "
            "Files and links will come to this channel.</i>"
        )
    except Exception as e:
        LOGGER.error(f"CHAT_PM: Failed to edit Verify message: {e}")
