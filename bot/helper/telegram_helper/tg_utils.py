from time import time
from uuid import uuid4

from pyrogram.enums import ChatAction, ChatMemberStatus
from pyrogram.errors import ChannelInvalid, PeerIdInvalid, RPCError, UserNotParticipant

from ..ext_utils.links_utils import encode_slink

from ... import LOGGER, user_data
from ...core.config_manager import Config
from ...core.tg_client import TgClient
from ..ext_utils.shortener_utils import short_url
from ..ext_utils.status_utils import get_readable_time
from .button_build import ButtonMaker


async def chat_info(channel_id):
    channel_id = str(channel_id).strip()
    if channel_id.startswith("-100"):
        channel_id = int(channel_id)
    elif channel_id.startswith("@"):
        channel_id = channel_id.replace("@", "")
    else:
        return None
    try:
        return await TgClient.bot.get_chat(channel_id)
    except (PeerIdInvalid, ChannelInvalid) as e:
        LOGGER.error(f"{e.NAME}: {e.MESSAGE} for {channel_id}")
        return None


CHATPM_PENDING = {}
CHATPM_JOIN_TTL = 900

CHATPM_MSG = (
    "┠ Add this bot as admin with Post Messages permission in your own channel, "
    "so your files and links can be delivered there.\n"
    "<blockquote>After adding the bot, press Verify in your channel, "
    "then send your command again.\n"
    "Or set your own channel/group in User Settings → Leech Settings → Leech Dump "
    "(you must be admin there).</blockquote>"
)
CHATPM_FSUB_MSG = (
    "┠ Join the required force-sub channel(s), then add this bot as admin with "
    "Post Messages in your own channel to receive files.\n"
    "<blockquote>After joining and adding the bot, press Verify in your channel, "
    "then send your command again.</blockquote>"
)
BOTPM_MSG = (
    "┠ Tap Start Bot Now and press Start in DM, so your files and links "
    "can be delivered to you there.\n"
    "<blockquote>After starting the bot in DM, come back to this group "
    "and send your command again.</blockquote>"
)


def parse_force_sub(ids):
    # "-100123 | UPDATE , -100456 | DISCUSS"  ->  [("-100123", "UPDATE"), ("-100456", "DISCUSS")]
    # "-100123 -100456" (old space-separated style) still works, with no custom text.
    items = []
    for part in str(ids).split(","):
        part = part.strip()
        if not part:
            continue
        if "|" in part:
            channel_id, label = part.split("|", 1)
            items.append((channel_id.strip(), label.strip() or None))
        else:
            items.extend((channel_id, None) for channel_id in part.split())
    return items


async def forcesub(message, ids, button=None):
    join_button = []
    _msg = ""
    for channel_id, label in parse_force_sub(ids):
        chat = await chat_info(channel_id)
        try:
            await chat.get_member(message.from_user.id)
        except UserNotParticipant:
            if username := chat.username:
                invite_link = f"https://t.me/{username}"
            else:
                invite_link = chat.invite_link
            join_button.append((label or f"Join {chat.title}", invite_link))
        except RPCError as e:
            LOGGER.error(f"{e.NAME}: {e.MESSAGE} for {channel_id}")
        except Exception as e:
            LOGGER.error(f"{e} for {channel_id}")
    if join_button:
        if button is None:
            button = ButtonMaker()
        _msg = "┠ Channel(s) pending to be joined, Join Now!"
        for text, link in join_button:
            button.url_button(text, link, "footer")
    return _msg, button


async def user_info(user_id):
    try:
        return await TgClient.bot.get_users(user_id)
    except Exception:
        return ""


async def check_botpm(message, button=None):
    try:
        await TgClient.bot.send_chat_action(message.from_user.id, ChatAction.TYPING)
        return None, button
    except Exception:
        if button is None:
            button = ButtonMaker()
        _msg = BOTPM_MSG
        button.url_button(
            "Start Bot Now", f"https://t.me/{TgClient.BNAME}?start=start", "header"
        )
        return _msg, button


_DUMP_ADMINS = (ChatMemberStatus.OWNER, ChatMemberStatus.ADMINISTRATOR)


def parse_dump_chat(value):
    """'-100123' / '-100123|topic' / '@name' -> int or '@name'; None if invalid."""
    if value is None:
        return None
    v = str(value).strip().split("|", 1)[0].strip()
    if not v:
        return None
    if v.lstrip("-").isdigit():
        return int(v)
    if v.startswith("@") and len(v) > 1:
        return v
    return None


async def check_user_dump(user_id, value):
    """Check a user's own Leech Dump chat.

    Returns (chat_id | None, reason). reason is one of:
    ok | invalid | bot_missing | bot_no_rights | user_not_admin
    """
    target = parse_dump_chat(value)
    if target is None:
        return None, "invalid"
    try:
        chat = await TgClient.bot.get_chat(target)
        bot_member = await TgClient.bot.get_chat_member(chat.id, TgClient.bot.me.id)
    except Exception:
        return None, "bot_missing"
    ctype = chat.type.name
    if ctype == "CHANNEL":
        priv = bot_member.privileges
        if bot_member.status != ChatMemberStatus.ADMINISTRATOR or not (
            priv and priv.can_post_messages
        ):
            return None, "bot_no_rights"
    elif ctype in ("GROUP", "SUPERGROUP", "FORUM"):
        if bot_member.status not in (
            ChatMemberStatus.OWNER,
            ChatMemberStatus.ADMINISTRATOR,
            ChatMemberStatus.MEMBER,
        ):
            return None, "bot_missing"
    else:
        return None, "invalid"
    try:
        member = await TgClient.bot.get_chat_member(chat.id, user_id)
    except Exception:
        return None, "user_not_admin"
    if member.status not in _DUMP_ADMINS:
        return None, "user_not_admin"
    return chat.id, "ok"


async def get_user_dump(user_id):
    """Chat id of the user's own Leech Dump if it is usable right now, else None."""
    raw = user_data.get(user_id, {}).get("LEECH_DUMP_CHAT")
    if not raw:
        return None
    chat_id, why = await check_user_dump(user_id, raw)
    if not chat_id:
        LOGGER.info(f"LEECH_DUMP: {user_id}'s dump {raw} not usable ({why})")
    return chat_id


async def check_chatpm(message, button=None):
    user_id = message.from_user.id
    if await get_user_dump(user_id):
        return None, button
    if chat_id := user_data.get(user_id, {}).get("CHAT_PM_ID"):
        try:
            member = await TgClient.bot.get_chat_member(chat_id, TgClient.bot.me.id)
            if member.status in (
                ChatMemberStatus.OWNER,
                ChatMemberStatus.ADMINISTRATOR,
                ChatMemberStatus.MEMBER,
            ):
                return None, button
        except Exception as e:
            LOGGER.error(f"CHAT_PM: saved chat {chat_id} not usable: {e}")
    CHATPM_PENDING[user_id] = time() + CHATPM_JOIN_TTL
    if button is None:
        button = ButtonMaker()
    _msg = CHATPM_MSG
    button.url_button(
        "Join",
        f"https://t.me/{TgClient.BNAME}?startchannel&admin=post_messages",
        "header",
    )
    return _msg, button


async def verify_token(user_id, button=None):
    if not Config.VERIFY_TIMEOUT or bool(
        user_id == Config.OWNER_ID
        or user_id in user_data
        and user_data[user_id].get("is_sudo")
    ):
        return None, button
    user_data.setdefault(user_id, {})
    data = user_data[user_id]
    expire = data.get("VERIFY_TIME")
    if Config.LOGIN_PASS and data.get("VERIFY_TOKEN", "") == Config.LOGIN_PASS:
        return None, button
    isExpired = (
        expire is None
        or expire is not None
        and (time() - expire) > Config.VERIFY_TIMEOUT
    )
    if isExpired:
        token = (
            data["VERIFY_TOKEN"]
            if expire is None and "VERIFY_TOKEN" in data
            else str(uuid4())
        )
        if expire is not None:
            del data["VERIFY_TIME"]
        data["VERIFY_TOKEN"] = token
        user_data[user_id].update(data)
        if button is None:
            button = ButtonMaker()
        encrypt_url = encode_slink(f"{token}&&{user_id}")
        button.url_button(
            "Verify Access Token",
            await short_url(f"https://t.me/{TgClient.BNAME}?start={encrypt_url}"),
        )
        return (
            f"┠ <i>Verify Access Token has been expired,</i> Kindly validate a new access token to start using bot again.\n┃\n┖ <b>Validity :</b> <code>{get_readable_time(Config.VERIFY_TIMEOUT)}</code>",
            button,
        )
    return None, button
