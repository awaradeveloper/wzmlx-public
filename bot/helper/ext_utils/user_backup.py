"""Backup / restore of one user's own settings (values + personal files).

Pure logic, no Telegram code. Everything that comes from an uploaded zip is
treated as untrusted: only known member names are read (file names inside the
zip are never used as paths), sizes are capped, setting keys are whitelisted
and every value is type-checked before it can reach ``user_data``.
"""

from json import JSONDecodeError, dumps, loads
from os import makedirs, replace
from os import path as ospath
from re import fullmatch
from time import time
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile

MB = 1024 * 1024
APP_ID = "wzmlx-user-backup"
VERSION = 1
MANIFEST = "settings.json"
MAX_MANIFEST = 256 * 1024
MAX_ZIP = 20 * MB
MAX_MEMBERS = 12

# key -> (member name inside the zip, path inside the bot folder, size cap)
FILES = {
    "THUMBNAIL": ("files/THUMBNAIL.jpg", "thumbnails/{uid}.jpg", 5 * MB),
    "RCLONE_CONFIG": ("files/RCLONE_CONFIG.conf", "rclone/{uid}.conf", 1 * MB),
    "TOKEN_PICKLE": ("files/TOKEN_PICKLE.pickle", "tokens/{uid}.pickle", 1 * MB),
    "USER_COOKIE_FILE": (
        "files/USER_COOKIE_FILE.txt",
        "cookies/{uid}/cookies.txt",
        2 * MB,
    ),
}
FILE_LABELS = {
    "THUMBNAIL": "thumbnail",
    "RCLONE_CONFIG": "rclone config",
    "TOKEN_PICKLE": "token.pickle",
    "USER_COOKIE_FILE": "cookie file",
}

DUMP_KEY = "LEECH_DUMP_CHAT"  # validated by the caller (needs Telegram)

BOOL_KEYS = frozenset(
    {
        "AS_DOCUMENT",
        "BOT_PM",
        "EQUAL_SPLITS",
        "HYBRID_LEECH",
        "MEDIA_GROUP",
        "STOP_DUPLICATE",
        "USER_TOKENS",
        "USER_TRANSMISSION",
        "USE_DEFAULT_COOKIE",
        "drive_cat_mode",
    }
)
INT_KEYS = {"LEECH_SPLIT_SIZE": (0, 2**40), "YT_CATEGORY_ID": (0, 100000)}
DICT_KEYS = frozenset(
    {
        "UPLOAD_PATHS",
        "FFMPEG_CMDS",
        "YT_DLP_OPTIONS",
        "DRIVE_CAT",
        "METADATA",
        "AUDIO_METADATA",
        "VIDEO_METADATA",
        "SUBTITLE_METADATA",
    }
)
LIST_KEYS = frozenset({"EXCLUDED_EXTENSIONS", "YT_TAGS"})
ENUM_KEYS = {
    "DEFAULT_UPLOAD": frozenset({"gd", "rc"}),
    "YT_PRIVACY_STATUS": frozenset({"public", "private", "unlisted"}),
}
STR_KEYS = frozenset(
    {
        "LEECH_PREFIX",
        "LEECH_SUFFIX",
        "LEECH_CAPTION",
        "THUMBNAIL_LAYOUT",
        "RCLONE_PATH",
        "RCLONE_FLAGS",
        "GDRIVE_ID",
        "INDEX_URL",
        "NAME_SWAP",
        "METADATA_CMDS",
        "YT_DESP",
        "GOFILE_TOKEN",
        "GOFILE_FOLDER_ID",
        "BUZZHEAVIER_TOKEN",
        "BUZZHEAVIER_FOLDER_ID",
        "PIXELDRAIN_KEY",
        "DEVUPLOADS_KEY",
        "DEVUPLOADS_FOLDER",
        "VIKINGFILE_HASH",
        "VIKINGFILE_FOLDER",
        "MEGA_EMAIL",
        "MEGA_PASSWORD",
    }
)
# every key a backup may carry (file keys and the dump are handled separately)
SETTING_KEYS = (
    BOOL_KEYS
    | frozenset(INT_KEYS)
    | DICT_KEYS
    | LIST_KEYS
    | frozenset(ENUM_KEYS)
    | STR_KEYS
    | {"UPHOSTER_SERVICE"}
)


class BackupError(Exception):
    """Raised with a message that is safe to show to the user."""


def _json_ok(value, depth=0):
    if depth > 4:
        return False
    if value is None or isinstance(value, (bool, int, float)):
        return True
    if isinstance(value, str):
        return len(value) <= 8192
    if isinstance(value, list):
        return len(value) <= 500 and all(_json_ok(v, depth + 1) for v in value)
    if isinstance(value, dict):
        return len(value) <= 500 and all(
            isinstance(k, str)
            and k
            and len(k) <= 256
            and not k.startswith("$")
            and "\x00" not in k
            and _json_ok(v, depth + 1)
            for k, v in value.items()
        )
    return False


def _coerce(key, value, max_split=None):
    """-> (ok, value) for one setting."""
    if key in BOOL_KEYS:
        return isinstance(value, bool), value
    if key in INT_KEYS:
        lo, hi = INT_KEYS[key]
        if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
            return False, None
        if key == "LEECH_SPLIT_SIZE" and max_split:
            value = min(value, int(max_split))
        return True, value
    if key in DICT_KEYS:
        if not isinstance(value, dict) or not _json_ok(value):
            return False, None
        if key == "DRIVE_CAT" and not all(
            isinstance(v, dict) and isinstance(v.get("drive_id", ""), str)
            for v in value.values()
        ):
            return False, None
        return True, value
    if key in LIST_KEYS:
        if not isinstance(value, list) or len(value) > 500:
            return False, None
        if not all(isinstance(v, str) and 0 < len(v) <= 128 for v in value):
            return False, None
        if key == "EXCLUDED_EXTENSIONS":
            # same rule as the settings menu: these two are always excluded
            out = ["aria2", "!qB"]
            for v in value:
                v = v.lstrip(".").strip().lower()
                if v and v not in out:
                    out.append(v)
            return True, out
        return True, value
    if key in ENUM_KEYS:
        ok = isinstance(value, str) and value.lower() in ENUM_KEYS[key]
        return ok, value.lower() if ok else None
    if key == "UPHOSTER_SERVICE":
        ok = (
            isinstance(value, str)
            and len(value) <= 120
            and fullmatch(r"[a-z]+(,[a-z]+)*", value) is not None
        )
        return ok, value
    if key in STR_KEYS:
        return isinstance(value, str) and len(value) <= 8192, value
    return False, None


def sanitize_settings(raw, max_split=None):
    """Filter untrusted settings.

    Returns (clean, dump, skipped_count). ``dump`` is the raw Leech Destination
    (needs an async admin check by the caller). Unknown keys - including
    SUDO/AUTH/BLACKLIST/CHAT_PM_ID and friends - are dropped.
    """
    clean, dump, skipped = {}, None, 0
    if not isinstance(raw, dict):
        return clean, dump, 1
    for key, value in raw.items():
        if key == DUMP_KEY:
            if isinstance(value, (str, int)) and not isinstance(value, bool) and value:
                dump = value
            else:
                skipped += 1
            continue
        ok, value = _coerce(key, value, max_split) if isinstance(key, str) else (False, None)
        if ok:
            clean[key] = value
        else:
            skipped += 1
    return clean, dump, skipped


def _file_ok(key, data):
    if not data:
        return False
    if key == "THUMBNAIL":
        return data[:3] == b"\xff\xd8\xff"
    if key == "TOKEN_PICKLE":
        return len(data) >= 10 and data[:1] == b"\x80"
    if b"\x00" in data:
        return False
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return "[" in text if key == "RCLONE_CONFIG" else True


def _read_member(zf, info, cap):
    if info.flag_bits & 0x1:
        raise BackupError("Encrypted zip files are not supported.")
    with zf.open(info) as member:
        data = member.read(cap + 1)
    if len(data) > cap:
        raise BackupError("The backup contains an oversized file.")
    return data


def user_file_paths(uid):
    return {k: v[1].format(uid=int(uid)) for k, v in FILES.items()}


def build_backup_zip(uid, udata, out_path):
    """Write the backup zip for one user. Returns {"settings": n, "files": [...]}."""
    clean, dump, _ = sanitize_settings(dict(udata))
    if dump:
        clean[DUMP_KEY] = dump
    included = []
    members = {}
    for key, rel in user_file_paths(uid).items():
        _, _, cap = FILES[key]
        if not ospath.isfile(rel) or ospath.getsize(rel) > cap:
            continue
        with open(rel, "rb") as f:
            data = f.read()
        if _file_ok(key, data):
            members[FILES[key][0]] = data
            included.append(key)
    manifest = {
        "app": APP_ID,
        "version": VERSION,
        "created": int(time()),
        "settings": clean,
        "files": included,
    }
    with ZipFile(out_path, "w", ZIP_DEFLATED) as zf:
        zf.writestr(MANIFEST, dumps(manifest, ensure_ascii=False, default=str))
        for name, data in members.items():
            zf.writestr(name, data)
    return {"settings": len(clean), "files": included}


def read_backup_zip(zip_path):
    """Read an untrusted backup. Returns (raw_settings, {file_key: bytes}, notes)."""
    try:
        zf = ZipFile(zip_path)
    except (BadZipFile, OSError):
        raise BackupError("This is not a valid zip file.") from None
    with zf:
        infos = zf.infolist()
        if len(infos) > MAX_MEMBERS:
            raise BackupError("Unexpected zip content.")
        by_name = {i.filename: i for i in infos if not i.is_dir()}
        info = by_name.get(MANIFEST)
        if info is None:
            raise BackupError("Not a settings backup (settings.json missing).")
        if info.file_size > MAX_MANIFEST:
            raise BackupError("settings.json is too large.")
        try:
            manifest = loads(_read_member(zf, info, MAX_MANIFEST).decode("utf-8"))
        except (UnicodeDecodeError, JSONDecodeError):
            raise BackupError("settings.json is damaged.") from None
        if not isinstance(manifest, dict) or manifest.get("app") != APP_ID:
            raise BackupError("This backup was not made by this bot.")
        version = manifest.get("version")
        if isinstance(version, bool) or not isinstance(version, int) or version > VERSION:
            raise BackupError("Unsupported backup version.")
        files, notes = {}, []
        for key, (name, _, cap) in FILES.items():
            member = by_name.get(name)
            if member is None:
                continue
            if member.file_size > cap:
                notes.append(f"{FILE_LABELS[key]} skipped (too large)")
                continue
            data = _read_member(zf, member, cap)
            if _file_ok(key, data):
                files[key] = data
            else:
                notes.append(f"{FILE_LABELS[key]} skipped (invalid)")
        settings = manifest.get("settings", {})
    return settings, files, notes


def write_user_files(uid, files):
    """Write restored files into the importing user's own paths (remap).

    Returns {file_key: relative path}.
    """
    paths = user_file_paths(uid)
    written = {}
    for key, data in files.items():
        dest = paths[key]
        makedirs(ospath.dirname(dest), exist_ok=True)
        tmp = f"{dest}.tmp"
        with open(tmp, "wb") as f:
            f.write(data)
        replace(tmp, dest)
        written[key] = dest
    return written
