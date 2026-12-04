from ast import literal_eval
from asyncio import gather, sleep
from functools import partial
from html import escape
from io import BytesIO
from os import getcwd
from re import sub
from time import time

from aiofiles.os import makedirs, remove
from aiofiles.os import path as aiopath
from langcodes import Language
from pyrogram.enums import ButtonStyle, ChatType
from pyrogram.filters import create
from pyrogram.handlers import MessageHandler

from web.security import make_signed_token

from .. import (
    auth_chats,
    blacklisted_keywords,
    excluded_extensions,
    sudo_users,
    user_data,
)
from ..core.config_manager import BinConfig, Config
from ..core.tg_client import TgClient
from ..helper.ext_utils.bot_utils import (
    get_web_secret,
    new_task,
    update_user_ldata,
)
from ..helper.ext_utils.db_handler import database
from ..helper.ext_utils.filter_utils import compile_pattern
from ..helper.ext_utils.leech_font import LEECH_FONT_STYLES, normalize_leech_font
from ..helper.ext_utils.media_utils import create_thumb, normalize_encode_profile
from ..helper.ext_utils.mega_utils import get_mega_account_info
from ..helper.ext_utils.session_crypt import SessionCrypt, SessionCryptError
from ..helper.ext_utils.session_vault import UserSession, vault
from ..helper.ext_utils.settings_portal import PortalError, SettingsPortal
from ..helper.ext_utils.status_utils import get_readable_file_size, get_readable_time
from ..helper.ext_utils.telegram_destinations import (
    format_named_leech_dumps,
    normalize_named_leech_dumps,
    parse_leech_dump_destination,
    parse_named_leech_dumps,
)
from ..helper.telegram_helper.bot_commands import BotCommands
from ..helper.telegram_helper.button_build import ButtonMaker
from ..helper.telegram_helper.compat import get_user_mention
from ..helper.telegram_helper.message_utils import (
    delete_message,
    edit_message,
    send_file,
    send_message,
)
from ..helper.telegram_helper.prompt import STOP, ask_in_pm

handler_dict = {}


def _clean_setting_markup(text):
    text = str(text or "None")
    while text.count("</i>") > text.count("<i>"):
        text = text.replace("</i>", "", 1)
    while text.count("<i>") > text.count("</i>"):
        text += "</i>"
    if "<code>" in text:
        text = text.replace("<i>", "").replace("</i>", "")
    return text


def _display_value(value, fallback="None"):
    if value is None or value == "":
        value = fallback
    return escape(str(value))

leech_options = [
    "THUMBNAIL",
    "LEECH_DUMP",
    "LEECH_PREFIX",
    "LEECH_SUFFIX",
    "LEECH_FONT",
    "LEECH_CAPTION",
    "THUMBNAIL_LAYOUT",
    "AUTO_LEECH_MAX_LINKS",
    "AUTO_LEECH_EXT",
]
uphoster_options = [
    "GOFILE_TOKEN",
    "GOFILE_FOLDER_ID",
    "BUZZHEAVIER_TOKEN",
    "BUZZHEAVIER_FOLDER_ID",
    "PIXELDRAIN_KEY",
    "DEVUPLOADS_KEY",
    "DEVUPLOADS_FOLDER",
    "VIKINGFILE_HASH",
    "VIKINGFILE_FOLDER",
]
rclone_options = ["RCLONE_CONFIG", "RCLONE_PATH", "RCLONE_FLAGS"]
gdrive_options = ["TOKEN_PICKLE", "GDRIVE_ID", "INDEX_URL", "DRIVE_CAT"]
ffset_options = [
    "FFMPEG_CMDS",
    "METADATA",
    "AUDIO_METADATA",
    "VIDEO_METADATA",
    "SUBTITLE_METADATA",
]
advanced_options = [
    "EXCLUDED_EXTENSIONS",
    "BLACKLISTED_KEYWORDS",
    "NAME_SWAP",
    "AUTORENAME_TEMPLATE",
    "YT_DLP_OPTIONS",
    "UPLOAD_PATHS",
    "USER_COOKIE_FILE",
    "USER_SESSION",
]
yt_options = ["YT_DESP", "YT_TAGS", "YT_CATEGORY_ID", "YT_PRIVACY_STATUS"]
mega_options = ["MEGA_EMAIL", "MEGA_PASSWORD"]
seedr_options = ["SEEDR_EMAIL", "SEEDR_PASSWORD", "SEEDR_DELETE_FOLDER"]
clone_options = [
    "CLONE_DUMP_CHATS",
    "CLONE_CONTENT_TYPE",
    "CLONE_EXCLUDED_EXTENSIONS",
    "CLONE_FILTERS",
]

user_settings_text = {
    "USER_SESSION": (
        "String Session",
        "Your own telegram session, sealed with a passphrase you choose. The bot "
        "stores only the ciphertext, salt and nonce, never the passphrase and never "
        "the derived key, so a database dump carries nothing usable. After one "
        "unlock the key is held in memory for 12h and is lost on restart. An owner "
        "who patches the running bot can read the plaintext during that window. If "
        "that is not acceptable to you, do not use this.",
        f"""<i>Send your Pyrogram V2 string session. Generate one with /{BotCommands.GenPyroSessCommand}.
The message is deleted the moment it arrives.</i>
┖ <b>Time Left :</b> <code>60 sec</code>""",
    ),
    "THUMBNAIL": (
        "Photo or Doc",
        "Custom Thumbnail is used as the thumbnail for the files you upload to telegram in media or document mode.",
        "<i>Send a photo to save it as custom thumbnail.</i> \n┖ <b>Time Left :</b> <code>60 sec</code>",
    ),
    "RCLONE_CONFIG": (
        "",
        "",
        "<i>Send your <code>rclone.conf</code> file to use as your Upload Dest to RClone.</i> \n┖ <b>Time Left :</b> <code>60 sec</code>",
    ),
    "TERABOX_COOKIE": (
        "File",
        "Your private TeraBox session cookie for account browsing and downloads.",
        "<i>Send a cookies.txt export from a logged-in TeraBox browser session.</i> "
        "\n┖ <b>Time Left :</b> <code>60 sec</code>",
    ),
    "TOKEN_PICKLE": (
        "",
        "",
        "<i>Send your <code>token.pickle</code> to use as your Upload Dest to GDrive</i> \n┖ <b>Time Left :</b> <code>60 sec</code>",
    ),
    "LEECH_DUMP": (
        "String",
        "Extra Telegram chats where the bot can send copies of leeched files.",
        """<b>Set Leech Dump</b>

A Leech Dump is an extra chat where the bot sends a copy of your leeched files.

<b>Send your list like this:</b>
<code>Movies -1001234567890
Anime @animebackup
My Private Chat pm</code>

Put one dump on each line: first type a name, then its destination.
The destination can be a chat ID, <code>@username</code>, or <code>pm</code> for
your private chat.

<b>Forum topic:</b>
Add <code>|topic_id</code> after the chat ID:
<code>Requests -1009876543210|45</code>

<b>Choose dumps when leeching (with Dump Mode on):</b>
• No <code>-ud</code> → one dump is automatic; for several, use the picker.
• <code>-ud Movies</code> → send to Movies.
• <code>-ud Movies,Anime</code> → choose up to 3 dumps.
• <code>-ud all</code> → send to every saved dump.

<b>Remember:</b>
• You can save up to 10 dumps.
• Dump names can contain spaces, but not commas.
• Add the bot to each destination chat before saving.
• A new valid list replaces the old list. If any line is wrong, nothing changes.
• Turning off <b>Dump Mode</b> pauses extra copies without deleting your list.
  Your normal leech upload is not affected.

┖ <b>Time Left :</b> <code>60 sec</code>""",
    ),
    "LEECH_PREFIX": (
        "",
        "",
        "Send Leech Filename Prefix. You can add HTML tags. Example: <code>@mychannel</code>.</i> \n┖ <b>Time Left :</b> <code>60 sec</code>",
    ),
    "LEECH_SUFFIX": (
        "",
        "",
        "Send Leech Filename Suffix. You can add HTML tags. Example: <code>@mychannel</code>.</i> \n┖ <b>Time Left :</b> <code>60 sec</code>",
    ),
    "LEECH_FONT": (
        "String",
        "Font style applied to the generated leech caption.",
        "Send one font style: <code>b</code>, <code>i</code>, <code>u</code>, "
        "<code>s</code>, <code>code</code>, or <code>spoiler</code>."
        "\n┖ <b>Time Left :</b> <code>60 sec</code>",
    ),
    "LEECH_CAPTION": (
        "String",
        "Custom Telegram caption template for leeched files.",
        "Send a leech caption template. Supports HTML and: "
        "<code>{filename}</code>, <code>{size}</code>, "
        "<code>{duration}</code>, <code>{quality}</code>, "
        "<code>{languages}</code>, <code>{subtitles}</code>, "
        "<code>{md5_hash}</code>, <code>{mime_type}</code>, "
        "<code>{prefilename}</code>, <code>{precaption}</code>, "
        "<code>{smartcaption}</code>, <code>{orig_filename}</code>, "
        "<code>{show_name}</code>, <code>{season}</code>, <code>{episode}</code>, "
        "<code>{year}</code> and <code>{imdb_url}</code>."
        "\nExample: <code>{filename} {quality}</code>"
        "\n┖ <b>Time Left :</b> <code>60 sec</code>",
    ),
    "THUMBNAIL_LAYOUT": (
        "",
        "",
        "Send thumbnail layout (widthxheight, 2x2, 3x3, 2x4, 4x4, ...). Example: 3x3.</i> \n┖ <b>Time Left :</b> <code>60 sec</code>",
    ),
    "RCLONE_PATH": (
        "",
        "",
        "Send Rclone Path. If you want to use your rclone config edit using owner/user config from usetting or add mrcc: before rclone path. Example mrcc:remote:folder. </i> \n┖ <b>Time Left :</b> <code>60 sec</code>",
    ),
    "RCLONE_FLAGS": (
        "",
        "",
        "key:value|key|key|key:value . Check here all <a href='https://rclone.org/flags/'>RcloneFlags</a>\nEx: --buffer-size:8M|--drive-starred-only",
    ),
    "GDRIVE_ID": (
        "",
        "",
        "Send Gdrive ID. If you want to use your token.pickle edit using owner/user token from usetting or add mtp: before the id. Example: mtp:F435RGGRDXXXXXX . </i> \n┖ <b>Time Left :</b> <code>60 sec</code>",
    ),
    "INDEX_URL": (
        "",
        "",
        "Send Index URL for your gdrive option. </i> \n┖ <b>Time Left :</b> <code>60 sec</code>",
    ),
    "UPLOAD_PATHS": (
        "",
        "",
        "Send Dict of keys that have path values. Example: {'path 1': 'remote:rclonefolder', 'path 2': 'gdrive1 id', 'path 3': 'tg chat id', 'path 4': 'mrcc:remote:', 'path 5': b:@username} . </i> \n┖ <b>Time Left :</b> <code>60 sec</code>",
    ),
    "EXCLUDED_EXTENSIONS": (
        "",
        "",
        "Send exluded extenions seperated by space without dot at beginning. </i> \n┖ <b>Time Left :</b> <code>60 sec</code>",
    ),
    "BLACKLISTED_KEYWORDS": (
        "Space separated keywords",
        "Tasks whose name or link contains one of these words are cancelled. Overrides the owner list.",
        "<i>Send blacklisted keywords separated by space (e.g. hdcam camrip hdtc).</i> \n┖ <b>Time Left :</b> <code>60 sec</code>",
    ),
    "AUTO_LEECH_MAX_LINKS": (
        "Number",
        "Maximum direct media links to auto-leech per message for your requests.",
        "<i>Send the maximum number of direct media links to auto-leech per message (e.g. 5, 10, 20).</i> \n┖ <b>Time Left :</b> <code>60 sec</code>",
    ),
    "AUTO_LEECH_EXT": (
        "Space or comma-separated extensions/domains",
        "Custom extensions or domain keywords to auto-leech for your requests.",
        "<i>Send custom extensions or domain keywords to auto-leech (e.g. zip, rar, 7z or video-downloads.googleusercontent.com).</i> \n┖ <b>Time Left :</b> <code>60 sec</code>",
    ),
    "CLONE_DUMP_CHATS": (
        "Dict",
        "Default destinations for /clone when -ud is not given.",
        "<i>Send a dict of name to chat id. Example: {'Movies': -1001234567890}</i> \n┖ <b>Time Left :</b> <code>60 sec</code>",
    ),
    "CLONE_CONTENT_TYPE": (
        "doc | med | all",
        "Restrict /clone to documents only, media only, or everything.",
        "<i>Send one of: <code>doc</code>, <code>med</code>, <code>all</code></i> \n┖ <b>Time Left :</b> <code>60 sec</code>",
    ),
    "CLONE_EXCLUDED_EXTENSIONS": (
        "Space separated extensions",
        "Extensions skipped by /clone only. Independent of the leech list.",
        "<i>Send extensions separated by space. Example: mkv srt txt</i> \n┖ <b>Time Left :</b> <code>60 sec</code>",
    ),
    "CLONE_FILTERS": (
        "Dict",
        "Regex applied to every /clone task. mn keeps matching names, xn drops them, mc and xc do the same against the caption.",
        "<i>Send a dict. Example: {'mn': '1080p', 'xc': 'sample'}</i> \n┖ <b>Time Left :</b> <code>60 sec</code>",
    ),
    "NAME_SWAP": (
        "",
        "",
        """<i>Send your Name Swap. You can add pattern instead of normal text according to the format.</i>
<b>Full Documentation Guide</b> <a href="https://t.me/its_niloy">Click Here</a>
┖ <b>Time Left :</b> <code>60 sec</code>
""",
    ),
    "AUTORENAME_TEMPLATE": (
        "String",
        "Template for auto-renaming files. Extracts Season, Episode, and Quality automatically.",
        """<i>Send your Auto-Rename Template.</i>
<b>Format variables:</b> <code>{title}</code>, <code>{season}</code>, <code>{episode}</code>, <code>{quality}</code>
<b>Example:</b> <code>[MyChannel] {title} S{season}E{episode} - {quality}</code>
┖ <b>Time Left :</b> <code>60 sec</code>
""",
    ),
    "YT_DLP_OPTIONS": (
        "",
        "",
        """Format: {key: value, key: value, key: value}.
Example: {"format": "bv*+mergeall[vcodec=none]", "nocheckcertificate": True, "playliststart": 10, "fragment_retries": float("inf"), "matchtitle": "S13", "writesubtitles": True, "live_from_start": True, "postprocessor_args": {"ffmpeg": ["-threads", "4"]}, "wait_for_video": (5, 100), "download_ranges": [{"start_time": 0, "end_time": 10}]}
Check all yt-dlp api options from this <a href='https://github.com/yt-dlp/yt-dlp/blob/master/yt_dlp/YoutubeDL.py#L184'>FILE</a> or use this <a href='https://t.me/mltb_official_channel/177'>script</a> to convert cli arguments to api options.

<i>Send dict of YT-DLP Options according to format.</i> \n┖ <b>Time Left :</b> <code>60 sec</code>""",
    ),
    "FFMPEG_CMDS": (
        "",
        "",
        """Dict of list values of ffmpeg commands. You can set multiple ffmpeg commands for all files before upload. Don't write ffmpeg at beginning, start directly with the arguments.
Examples: {"subtitle": ["-i mltb.mkv -c copy -c:s srt mltb.mkv", "-i mltb.video -c copy -c:s srt mltb"], "convert": ["-i mltb.m4a -c:a libmp3lame -q:a 2 mltb.mp3", "-i mltb.audio -c:a libmp3lame -q:a 2 mltb.mp3"], extract: ["-i mltb -map 0:a -c copy mltb.mka -map 0:s -c copy mltb.srt"]}
Notes:
- Add `-del` to the list which you want from the bot to delete the original files after command run complete!
- To execute one of those lists in bot for example, you must use -ff subtitle (list key) or -ff convert (list key)
Here I will explain how to use mltb.* which is reference to files you want to work on.
1. First cmd: the input is mltb.mkv so this cmd will work only on mkv videos and the output is mltb.mkv also so all outputs is mkv. -del will delete the original media after complete run of the cmd.
2. Second cmd: the input is mltb.video so this cmd will work on all videos and the output is only mltb so the extenstion is same as input files.
3. Third cmd: the input in mltb.m4a so this cmd will work only on m4a audios and the output is mltb.mp3 so the output extension is mp3.
4. Fourth cmd: the input is mltb.audio so this cmd will work on all audios and the output is mltb.mp3 so the output extension is mp3.

<i>Send dict of FFMPEG_CMDS Options according to format.</i> \n┖ <b>Time Left :</b> <code>60 sec</code>
""",
    ),
    "METADATA_CMDS": (
        "",
        "",
        """<i>Send your Meta data. You can according to the format title="Join @Amaterasu".</i>
<b>Full Documentation Guide</b> <a href="https://t.me/its_niloy">Click Here</a>
┖ <b>Time Left :</b> <code>60 sec</code>
""",
    ),
    "METADATA": (
        "🏷 Global Metadata (key=value|key=value)",
        "Apply metadata to all media files with dynamic variables.",
        """<i>📝 Send metadata as</i> <code>key=value|key2=value2</code>

<b>🔧 Dynamic Variables:</b>
• <code>{filename}</code> - Original filename
• <code>{basename}</code> - Name without extension
• <code>{audiolang}</code> - Audio language (English/Hindi etc.)
• <code>{year}</code> - Year from filename

<b>📋 Example:</b>
<code>title={basename}|artist={audiolang} Version|year={year}</code>

⏱ <b>Time Left:</b> <code>60 sec</code>""",
    ),
    "AUDIO_METADATA": (
        "🎵 Audio Stream Metadata",
        "Metadata applied to each audio track separately.",
        """<i>🎧 Audio stream metadata with per-track language support</i>

<b>📋 Example:</b>
<code>language={audiolang}|title=Audio - {audiolang}</code>

⏱ <b>Time Left:</b> <code>60 sec</code>""",
    ),
    "VIDEO_METADATA": (
        "🎥 Video Stream Metadata",
        "Metadata applied to video streams.",
        """<i>📹 Video stream metadata for visual tracks</i>

<b>📋 Example:</b>
<code>title={basename}|comment=HD Video</code>

⏱ <b>Time Left:</b> <code>60 sec</code>""",
    ),
    "SUBTITLE_METADATA": (
        "💬 Subtitle Stream Metadata",
        "Metadata applied to each subtitle track separately.",
        """<i>📄 Subtitle stream metadata with per-track language support</i>

<b>📋 Example:</b>
<code>language={sublang}|title=Subtitles - {sublang}</code>

⏱ <b>Time Left:</b> <code>60 sec</code>""",
    ),
    "YT_DESP": (
        "String",
        "Custom description for YouTube uploads. Default is used if not set.",
        "<i>Send your custom YouTube description.</i> \nTime Left : <code>60 sec</code>",
    ),
    "YT_TAGS": (
        "Comma-separated strings",
        "Custom tags for YouTube uploads (e.g., tag1,tag2,tag3). Default is used if not set.",
        "<i>Send your custom YouTube tags as a comma-separated list.</i> \nTime Left : <code>60 sec</code>",
    ),
    "YT_CATEGORY_ID": (
        "Number",
        "Custom category ID for YouTube uploads. Default is used if not set.",
        "<i>Send your custom YouTube category ID (e.g., 22).</i> \nTime Left : <code>60 sec</code>",
    ),
    "YT_PRIVACY_STATUS": (
        "public, private, or unlisted",
        "Custom privacy status for YouTube uploads. Default is used if not set.",
        "<i>Send your custom YouTube privacy status (public, private, or unlisted).</i> \nTime Left : <code>60 sec</code>",
    ),
    "USER_COOKIE_FILE": (
        "File",
        "User's YT-DLP Cookie File to authenticate access to websites and youtube.",
        "<i>Send your cookie file (e.g., cookies.txt or abc.txt).</i> \n┖ <b>Time Left :</b> <code>60 sec</code>",
    ),
    "GOFILE_TOKEN": (
        "String",
        "Gofile API Token",
        "<i>Send your Gofile API Token.</i> \n┖ <b>Time Left :</b> <code>60 sec</code>",
    ),
    "GOFILE_FOLDER_ID": (
        "String",
        "Gofile Folder ID",
        "<i>Send your Gofile Folder ID. If empty, uploads to Root.</i> \n┖ <b>Time Left :</b> <code>60 sec</code>",
    ),
    "BUZZHEAVIER_TOKEN": (
        "String",
        "BuzzHeavier API Token",
        "<i>Send your BuzzHeavier API Token (Account ID).</i> \n┖ <b>Time Left :</b> <code>60 sec</code>",
    ),
    "BUZZHEAVIER_FOLDER_ID": (
        "String",
        "BuzzHeavier Folder ID",
        "<i>Send your BuzzHeavier Folder ID.</i> \n┖ <b>Time Left :</b> <code>60 sec</code>",
    ),
    "PIXELDRAIN_KEY": (
        "String",
        "PixelDrain API Key",
        "<i>Send your PixelDrain API Key.</i> \n┖ <b>Time Left :</b> <code>60 sec</code>",
    ),
    "DEVUPLOADS_KEY": (
        "String",
        "DevUploads API Key",
        "<i>Send your DevUploads API Key.</i> \n┖ <b>Time Left :</b> <code>60 sec</code>",
    ),
    "DEVUPLOADS_FOLDER": (
        "String",
        "DevUploads Folder ID",
        "<i>Send your DevUploads Folder ID. Leave empty to upload to root.</i> \n┖ <b>Time Left :</b> <code>60 sec</code>",
    ),
    "VIKINGFILE_HASH": (
        "String",
        "VikingFile Hash",
        "<i>Send your VikingFile User Hash.</i> \n┖ <b>Time Left :</b> <code>60 sec</code>",
    ),
    "VIKINGFILE_FOLDER": (
        "String",
        "VikingFile folder name/path. Leave empty to upload to root.",
        "<i>Send your VikingFile folder name/path. Leave empty to upload to root.</i> \n┖ <b>Time Left :</b> <code>60 sec</code>",
    ),
    "MEGA_EMAIL": (
        "String",
        "Your Mega.nz account email for per-user Mega downloads & uploads.",
        "<i>Send your Mega.nz email address.</i> \n┖ <b>Time Left :</b> <code>60 sec</code>",
    ),
    "MEGA_PASSWORD": (
        "String",
        "Your Mega.nz account password for per-user Mega downloads & uploads.",
        "<i>Send your Mega.nz account password.</i> \n┖ <b>Time Left :</b> <code>60 sec</code>",
    ),
    "SEEDR_EMAIL": (
        "String",
        "Your Seedr.cc account email for per-user Seedr cloud downloads.",
        "<i>Send your Seedr.cc email address.</i> \n┖ <b>Time Left :</b> <code>60 sec</code>",
    ),
    "SEEDR_PASSWORD": (
        "String",
        "Your Seedr.cc account password for per-user Seedr cloud downloads.",
        "<i>Send your Seedr.cc account password.</i> \n┖ <b>Time Left :</b> <code>60 sec</code>",
    ),
    "SEEDR_DELETE_FOLDER": (
        "Bool",
        "Removes the folder from Seedr once the download finishes, so the "
        "account does not fill up. Toggled from the Seedr Tools panel.",
        "<i>Toggle it from the Seedr Tools panel.</i>",
    ),
    "DRIVE_CAT": (
        "Dict",
        "User-defined GDrive categories (name → drive_id). Format: {\"name\": \"drive_id|index_link\"}.",
        "<i>Send dict of user drive categories.\nExample: {\"Movies\": \"0Bxxxxxxxx\", \"TV\": \"1Ayyyyyyy|https://index.tv\"}\nEach value: drive_id or drive_id|index_link</i> \n┖ <b>Time Left :</b> <code>60 sec</code>",
    ),
}


async def get_user_settings(from_user, stype="main"):
    user_id = from_user.id
    user_name = get_user_mention(from_user)
    buttons = ButtonMaker()
    rclone_conf = f"rclone/{user_id}.conf"
    token_pickle = f"tokens/{user_id}.pickle"
    user_dict = user_data.get(user_id, {})

    if stype == "main":
        buttons.data_button(
            "General Settings", f"userset {user_id} general", position="header"
        )
        buttons.data_button("⚙ Mirror Settings", f"userset {user_id} mirror")
        buttons.data_button("⚙ Leech Settings", f"userset {user_id} leech")
        buttons.data_button("⚙ Uphoster Settings", f"userset {user_id} uphoster")
        buttons.data_button("⚙ FF Media Settings", f"userset {user_id} ffset")
        buttons.data_button("⚙ Clone Settings", f"userset {user_id} clone")

        is_sudo = user_id == Config.OWNER_ID or user_id in sudo_users or user_dict.get("SUDO")
        if is_sudo:
            buttons.data_button("🎬 Encode Profiles", f"userset {user_id} encode")

        buttons.data_button(
            "Mics Settings", f"userset {user_id} advanced", position="l_body"
        )
        buttons.data_button("Export", f"userset {user_id} export", "footer")
        buttons.data_button("Import", f"userset {user_id} import", "footer")

        if user_dict and any(
            key in user_dict
            for key in list(user_settings_text.keys())
            + [
                "USER_TOKENS",
                "BOT_PM",
                "ONLY_LEECH_DUMP",
                "USER_AUTO_LEECH",
                "AS_DOCUMENT",
                "EQUAL_SPLITS",
                "MEDIA_SPLIT",
                "SMART_AUTORENAME",
                "AUTO_THUMBNAIL",
                "MEDIA_GROUP",
                "STOP_DUPLICATE",
                "DEFAULT_UPLOAD",
                "AUTO_FILETOLINK",
            ]
        ):
            buttons.data_button(
                "Reset All", f"userset {user_id} confirm_reset_all", position="footer"
            )
        buttons.data_button("✕ CLOSE", f"userset {user_id} close", position="footer", style=ButtonStyle.DANGER)

        text = f"""<b>✦ USER SETTINGS</b>
<code>├─ Name     : </code>{user_name}
<code>├─ UserID   : #ID{user_id}</code>
<code>├─ Username : @{from_user.username}</code>
<code>├─ Tele DC  : {from_user.dc_id}</code>
<code>└─ Tele Lang: {Language.get(lc).display_name() if (lc := from_user.language_code) else "N/A"}</code>
"""

        btns = buttons.build_menu(2)

    elif stype == "general":
        default_upload = Config._normalize_default_upload(
            user_dict.get("DEFAULT_UPLOAD") or Config.DEFAULT_UPLOAD
        )
        _du_names = {"gd": "GDRIVE API", "rc": "RCLONE", "mega": "MEGA"}
        du = _du_names.get(default_upload, "RCLONE")
        next_upload = {"rc": "gd", "gd": "mega", "mega": "rc"}.get(
            default_upload, "rc"
        )
        dur = _du_names[next_upload]
        buttons.data_button(
            f"✦ Swap to {dur} Mode", f"userset {user_id} {default_upload}"
        )

        user_tokens = user_dict.get("USER_TOKENS", False)
        tr = "USER" if user_tokens else "OWNER"
        trr = "OWNER" if user_tokens else "USER"
        buttons.data_button(
            f"✦ Swap to {trr} token/config",
            f"userset {user_id} tog USER_TOKENS {'f' if user_tokens else 't'}",
        )

        buttons.data_button("↩ BACK", f"userset {user_id} back", "footer")
        buttons.data_button("✕ CLOSE", f"userset {user_id} close", "footer", style=ButtonStyle.DANGER)

        def_cookies = user_dict.get("USE_DEFAULT_COOKIE", False)
        cookie_mode = "Owner's Cookie" if def_cookies else "User's Cookie"
        buttons.data_button(
            f"✦ Swap to {'OWNER' if not def_cookies else 'USER'}'s Cookie File",
            f"userset {user_id} tog USE_DEFAULT_COOKIE {'f' if def_cookies else 't'}",
        )
        user_bot_pm = user_dict["BOT_PM"] if "BOT_PM" in user_dict else Config.BOT_PM
        if user_bot_pm:
            buttons.data_button("Disable Bot PM", f"userset {user_id} tog BOT_PM f")
            bot_pm_str = "Enabled" if "BOT_PM" in user_dict else "Enabled (Default)"
        else:
            buttons.data_button("Enable Bot PM", f"userset {user_id} tog BOT_PM t")
            bot_pm_str = "Disabled" if "BOT_PM" in user_dict else "Disabled (Default)"
        btns = buttons.build_menu(2)

        text = f"""<b>✦ GENERAL SETTINGS</b>
<code>├─ Name      : </code>{user_name}
<code>├─ Upload Pkg: {du}</code>
<code>├─ Usage Mode: {tr}'s token/config</code>
<code>├─ YT Cookies: {cookie_mode}</code>
<code>└─ Bot PM    : {bot_pm_str}</code>
"""

    elif stype == "leech":
        thumbpath = f"thumbnails/{user_id}.jpg"
        buttons.data_button("✦ THUMBNAIL", f"userset {user_id} menu THUMBNAIL")
        thumbmsg = "Exists" if await aiopath.exists(thumbpath) else "Not Exists"
        buttons.data_button("✦ Leech Dump", f"userset {user_id} menu LEECH_DUMP")
        try:
            leech_dumps = normalize_named_leech_dumps(
                user_dict.get("LEECH_DUMP")
                if "LEECH_DUMP" in user_dict
                else user_dict.get("LDUMP"),
                user_dict.get("LEECH_DUMP_CHAT"),
                user_id,
            )
        except ValueError:
            leech_dumps = []
        if leech_dumps:
            dump_names = ", ".join(name for name, _chat, _topic in leech_dumps)
            leech_dest = f"{len(leech_dumps)} saved ({dump_names})"
            dump_mode = user_dict.get("DUMP_MODE", True)
            buttons.data_button(
                "Disable Dump Mode" if dump_mode else "Enable Dump Mode",
                f"userset {user_id} tog DUMP_MODE {'f' if dump_mode else 't'}",
            )
            dump_mode_text = "Enabled" if dump_mode else "Disabled"
        else:
            leech_dest = "None"
            dump_mode_text = "Not configured"
        buttons.data_button("✦ LEECH PREFIX", f"userset {user_id} menu LEECH_PREFIX")
        if user_dict.get("LEECH_PREFIX", False):
            lprefix = user_dict["LEECH_PREFIX"]
        elif "LEECH_PREFIX" not in user_dict and Config.LEECH_PREFIX:
            lprefix = Config.LEECH_PREFIX
        else:
            lprefix = "Not Exists"
        buttons.data_button("✦ LEECH SUFFIX", f"userset {user_id} menu LEECH_SUFFIX")
        if user_dict.get("LEECH_SUFFIX", False):
            lsuffix = user_dict["LEECH_SUFFIX"]
        elif "LEECH_SUFFIX" not in user_dict and Config.LEECH_SUFFIX:
            lsuffix = Config.LEECH_SUFFIX
        else:
            lsuffix = "Not Exists"

        buttons.data_button("✦ LEECH FONT", f"userset {user_id} menu LEECH_FONT")
        if user_dict.get("LEECH_FONT", False):
            lfont = user_dict["LEECH_FONT"]
        elif "LEECH_FONT" not in user_dict and Config.LEECH_FONT:
            lfont = Config.LEECH_FONT
        else:
            lfont = "None"

        buttons.data_button("✦ LEECH CAPTION", f"userset {user_id} menu LEECH_CAPTION")
        if user_dict.get("LEECH_CAPTION", False):
            lcap = user_dict["LEECH_CAPTION"]
        elif "LEECH_CAPTION" not in user_dict and Config.LEECH_CAPTION:
            lcap = Config.LEECH_CAPTION
        else:
            lcap = "Not Exists"

        if (
            user_dict.get("AS_DOCUMENT", False)
            or "AS_DOCUMENT" not in user_dict
            and Config.AS_DOCUMENT
        ):
            ltype = "DOCUMENT"
            buttons.data_button("✦ SEND AS MEDIA", f"userset {user_id} tog AS_DOCUMENT f")
        else:
            ltype = "MEDIA"
            buttons.data_button("✦ Send As Document", f"userset {user_id} tog AS_DOCUMENT t")
        if (
            user_dict.get("EQUAL_SPLITS", False)
            or "EQUAL_SPLITS" not in user_dict
            and Config.EQUAL_SPLITS
        ):
            buttons.data_button(
                "Disable Equal Splits", f"userset {user_id} tog EQUAL_SPLITS f"
            )
            equal_splits = "Enabled"
        else:
            buttons.data_button(
                "Enable Equal Splits", f"userset {user_id} tog EQUAL_SPLITS t"
            )
            equal_splits = "Disabled"
        if (
            user_dict.get("MEDIA_GROUP", False)
            or "MEDIA_GROUP" not in user_dict
            and Config.MEDIA_GROUP
        ):
            buttons.data_button(
                "Disable Media Group", f"userset {user_id} tog MEDIA_GROUP f"
            )
            media_group = "Enabled"
        else:
            buttons.data_button(
                "Enable Media Group", f"userset {user_id} tog MEDIA_GROUP t"
            )
            media_group = "Disabled"
        if (
            user_dict.get("MEDIA_SPLIT", True)
            if "MEDIA_SPLIT" in user_dict
            else Config.MEDIA_SPLIT
        ):
            buttons.data_button(
                "Media Split: FFmpeg", f"userset {user_id} tog MEDIA_SPLIT f"
            )
            media_split = "FFmpeg (.part001.mkv)"
        else:
            buttons.data_button(
                "Media Split: Binary", f"userset {user_id} tog MEDIA_SPLIT t"
            )
            media_split = "Binary (.mkv.001)"
        if (
            user_dict.get("SMART_AUTORENAME", False)
            or "SMART_AUTORENAME" not in user_dict
            and Config.SMART_AUTORENAME
        ):
            buttons.data_button(
                "Disable Smart Autorename", f"userset {user_id} tog SMART_AUTORENAME f"
            )
            smart_autorename = "Enabled"
        else:
            buttons.data_button(
                "Enable Smart Autorename", f"userset {user_id} tog SMART_AUTORENAME t"
            )
            smart_autorename = "Disabled"
        if (
            user_dict.get("AUTO_THUMBNAIL", False)
            or "AUTO_THUMBNAIL" not in user_dict
            and Config.AUTO_THUMBNAIL
        ):
            buttons.data_button(
                "Disable Auto Thumbnail", f"userset {user_id} tog AUTO_THUMBNAIL f"
            )
            auto_thumb = "Enabled"
        else:
            buttons.data_button(
                "Enable Auto Thumbnail", f"userset {user_id} tog AUTO_THUMBNAIL t"
            )
            auto_thumb = "Disabled"
        buttons.data_button(
            "Thumbnail Layout", f"userset {user_id} menu THUMBNAIL_LAYOUT"
        )
        if user_dict.get("THUMBNAIL_LAYOUT", False):
            thumb_layout = user_dict["THUMBNAIL_LAYOUT"]
        elif "THUMBNAIL_LAYOUT" not in user_dict and Config.THUMBNAIL_LAYOUT:
            thumb_layout = Config.THUMBNAIL_LAYOUT
        else:
            thumb_layout = "None"
        leech_dest = _display_value(leech_dest)
        thumb_layout = _display_value(thumb_layout)

        if user_dict.get("ONLY_LEECH_DUMP", False):
            buttons.data_button(
                "Disable Only Leech Dump", f"userset {user_id} tog ONLY_LEECH_DUMP f"
            )
            only_leech_dump = "Enabled"
        else:
            buttons.data_button(
                "Enable Only Leech Dump", f"userset {user_id} tog ONLY_LEECH_DUMP t"
            )
            only_leech_dump = "Disabled"

        if user_dict.get("USER_AUTO_LEECH", False):
            buttons.data_button(
                "Disable Auto-Leech", f"userset {user_id} tog USER_AUTO_LEECH f"
            )
            user_auto_leech = "Enabled"
        else:
            buttons.data_button(
                "Enable Auto-Leech", f"userset {user_id} tog USER_AUTO_LEECH t"
            )
            user_auto_leech = "Disabled"
        if not Config.AUTO_LEECH:
            user_auto_leech += " (off by owner)"
        buttons.data_button(
            "Auto-Leech Max Links", f"userset {user_id} menu AUTO_LEECH_MAX_LINKS"
        )
        if "AUTO_LEECH_MAX_LINKS" in user_dict:
            auto_leech_max_links = f"{user_dict['AUTO_LEECH_MAX_LINKS']}"
        else:
            auto_leech_max_links = f"{Config.AUTO_LEECH_MAX_LINKS} (Default)"
        buttons.data_button(
            "Auto-Leech Custom Ext", f"userset {user_id} menu AUTO_LEECH_EXT"
        )
        auto_leech_ext = _display_value(", ".join(user_dict.get("AUTO_LEECH_EXT") or []))

        buttons.data_button("↩ BACK", f"userset {user_id} back", "footer")
        buttons.data_button("✕ CLOSE", f"userset {user_id} close", "footer", style=ButtonStyle.DANGER)
        btns = buttons.build_menu(2)

        text = f"""<b>✦ LEECH SETTINGS</b>
<code>┌─ {'Name':<15}: {user_name}
├─ {'Type':<15}: {ltype}
├─ {'Thumbnail':<15}: {thumbmsg}
├─ {'Split Size':<15}: {get_readable_file_size(TgClient.MAX_SPLIT_SIZE)} (automatic)
├─ {'Equal Splits':<15}: {equal_splits}
├─ {'Media Group':<15}: {media_group}
├─ {'Media Split':<15}: {media_split}
├─ {'Smart Rename':<15}: {smart_autorename}
├─ {'Auto Thumb':<15}: {auto_thumb}
├─ {'Prefix':<15}: {escape(lprefix)}
├─ {'Suffix':<15}: {escape(lsuffix)}
├─ {'Font':<15}: {escape(lfont)}
├─ {'Caption':<15}: {escape(lcap)}
├─ {'Leech Dump':<15}: {leech_dest}
├─ {'Dump Mode':<15}: {dump_mode_text}
├─ {'Only Dump':<15}: {only_leech_dump}
├─ {'Thumb Layout':<15}: {thumb_layout}
├─ {'Auto-Leech':<15}: {user_auto_leech}
├─ {'Auto Max Links':<15}: {auto_leech_max_links}
└─ {'Auto Custom Ext':<15}: {auto_leech_ext}
</code>
"""

    elif stype == "uphoster":
        uphoster_service = user_dict.get("UPHOSTER_SERVICE", "gofile")
        buttons.data_button(
            "Change Destination ⇋",
            f"userset {user_id} uphoster_destinations",
            "header"
        )
        buttons.data_button("⚙ Gofile Tools", f"userset {user_id} gofile")
        buttons.data_button("⚙ BuzzHeavier Tools", f"userset {user_id} buzzheavier")
        buttons.data_button("⚙ PixelDrain Tools", f"userset {user_id} pixeldrain")
        buttons.data_button("⚙ DevUploads Tools", f"userset {user_id} devuploads")
        buttons.data_button("⚙ VikingFile Tools", f"userset {user_id} vikingfile")
        buttons.data_button("↩ BACK", f"userset {user_id} back", "footer")
        buttons.data_button("✕ CLOSE", f"userset {user_id} close", "footer", style=ButtonStyle.DANGER)
        btns = buttons.build_menu(1)

        destinations = [_display_value(s.capitalize()) for s in uphoster_service.split(",")]
        text = f"""<b>✦ UPHOSTER SETTINGS</b>
<code>┌─ {'Name':<11}: {user_name}
└─ {'Destination':<11}: {', '.join(destinations)}
</code>
"""

    elif stype == "pixeldrain":
        buttons.data_button("✦ PIXELDRAIN KEY", f"userset {user_id} menu PIXELDRAIN_KEY")
        buttons.data_button("↩ BACK", f"userset {user_id} back uphoster", "footer")
        buttons.data_button("✕ CLOSE", f"userset {user_id} close", "footer", style=ButtonStyle.DANGER)
        btns = buttons.build_menu(1)

        if user_dict.get("PIXELDRAIN_KEY", False):
            pdtoken = user_dict["PIXELDRAIN_KEY"]
        elif Config.PIXELDRAIN_KEY:
            pdtoken = Config.PIXELDRAIN_KEY
        else:
            pdtoken = "None"
        pdtoken = _display_value(pdtoken)

        text = f"""<b>✦ PIXELDRAIN SETTINGS</b>
<code>┌─ {'Name':<9}: {user_name}
└─ {'API Key':<9}: {pdtoken}
</code>
"""

    elif stype == "devuploads":
        buttons.data_button(
            "DevUploads API Key", f"userset {user_id} menu DEVUPLOADS_KEY"
        )
        buttons.data_button(
            "DevUploads Folder ID", f"userset {user_id} menu DEVUPLOADS_FOLDER"
        )
        buttons.data_button("↩ BACK", f"userset {user_id} back uphoster", "footer")
        buttons.data_button("✕ CLOSE", f"userset {user_id} close", "footer", style=ButtonStyle.DANGER)
        btns = buttons.build_menu(1)

        dukey = _display_value(user_dict.get("DEVUPLOADS_KEY") or Config.DEVUPLOADS_KEY)
        dufolder = _display_value(
            user_dict.get("DEVUPLOADS_FOLDER") or Config.DEVUPLOADS_FOLDER
        )

        text = f"""<b>✦ DEVUPLOADS SETTINGS</b>
<code>┌─ {'Name':<11}: {user_name}
├─ {'API Key':<11}: {dukey}
└─ {'Folder ID':<11}: {dufolder}
</code>
"""

    elif stype == "vikingfile":
        buttons.data_button(
            "VikingFile Hash", f"userset {user_id} menu VIKINGFILE_HASH"
        )
        buttons.data_button(
            "VikingFile Folder", f"userset {user_id} menu VIKINGFILE_FOLDER"
        )
        buttons.data_button("↩ BACK", f"userset {user_id} back uphoster", "footer")
        buttons.data_button("✕ CLOSE", f"userset {user_id} close", "footer", style=ButtonStyle.DANGER)
        btns = buttons.build_menu(1)

        vfhash = _display_value(user_dict.get("VIKINGFILE_HASH") or Config.VIKINGFILE_HASH)
        vffolder = _display_value(
            user_dict.get("VIKINGFILE_FOLDER") or Config.VIKINGFILE_FOLDER
        )

        text = f"""<b>✦ VIKINGFILE SETTINGS</b>
<code>┌─ {'Name':<9}: {user_name}
├─ {'Hash':<9}: {vfhash}
└─ {'Folder':<9}: {vffolder}
</code>
"""

    elif stype == "buzzheavier":
        buttons.data_button(
            "BuzzHeavier Token", f"userset {user_id} menu BUZZHEAVIER_TOKEN"
        )
        buttons.data_button(
            "BuzzHeavier Folder ID", f"userset {user_id} menu BUZZHEAVIER_FOLDER_ID"
        )
        buttons.data_button("↩ BACK", f"userset {user_id} back uphoster", "footer")
        buttons.data_button("✕ CLOSE", f"userset {user_id} close", "footer", style=ButtonStyle.DANGER)
        btns = buttons.build_menu(1)

        if user_dict.get("BUZZHEAVIER_TOKEN", False):
            bztoken = user_dict["BUZZHEAVIER_TOKEN"]
        elif Config.BUZZHEAVIER_API:
            bztoken = Config.BUZZHEAVIER_API
        else:
            bztoken = "None"

        if user_dict.get("BUZZHEAVIER_FOLDER_ID", False):
            bzfolder = user_dict["BUZZHEAVIER_FOLDER_ID"]
        else:
            bzfolder = "None"
        bztoken = _display_value(bztoken)
        bzfolder = _display_value(bzfolder)

        text = f"""<b>✦ BUZZHEAVIER SETTINGS</b>
<code>┌─ {'Name':<11}: {user_name}
├─ {'Token':<11}: {bztoken}
└─ {'Folder ID':<11}: {bzfolder}
</code>
"""

    elif stype == "gofile":
        buttons.data_button("✦ GOFILE TOKEN", f"userset {user_id} menu GOFILE_TOKEN")
        buttons.data_button(
            "Gofile Folder ID", f"userset {user_id} menu GOFILE_FOLDER_ID"
        )
        auto_create = (
            user_dict.get("GOFILE_AUTO_CREATE_FOLDER")
            if "GOFILE_AUTO_CREATE_FOLDER" in user_dict
            else Config.GOFILE_AUTO_CREATE_FOLDER
        )
        auto_state = "✓" if auto_create else ""
        buttons.data_button(
            f"Auto-Create Folder {auto_state}",
            f"userset {user_id} tog GOFILE_AUTO_CREATE_FOLDER {'f' if auto_create else 't'}",
        )
        buttons.data_button("↩ BACK", f"userset {user_id} back uphoster", "footer")
        buttons.data_button("✕ CLOSE", f"userset {user_id} close", "footer", style=ButtonStyle.DANGER)
        btns = buttons.build_menu(1)

        if user_dict.get("GOFILE_TOKEN", False):
            gftoken = user_dict["GOFILE_TOKEN"]
        elif Config.GOFILE_API:
            gftoken = Config.GOFILE_API
        else:
            gftoken = "None"

        if user_dict.get("GOFILE_FOLDER_ID", False):
            gffolder = user_dict["GOFILE_FOLDER_ID"]
        elif Config.GOFILE_FOLDER_ID:
            gffolder = Config.GOFILE_FOLDER_ID
        else:
            gffolder = "None (Uploads to Root)"
        gftoken = _display_value(gftoken)
        gffolder = _display_value(gffolder)

        text = f"""<b>✦ GOFILE SETTINGS</b>
<code>┌─ {'Name':<11}: {user_name}
├─ {'Token':<11}: {gftoken}
├─ {'Folder ID':<11}: {gffolder}
└─ {'Auto Folder':<11}: {'Enabled' if auto_create else 'Disabled'}
</code>
"""

    elif stype == "rclone":
        buttons.data_button("✦ RCLONE CONFIG", f"userset {user_id} menu RCLONE_CONFIG")
        buttons.data_button(
            "Default Rclone Path", f"userset {user_id} menu RCLONE_PATH"
        )
        buttons.data_button("✦ RCLONE FLAGS", f"userset {user_id} menu RCLONE_FLAGS")

        buttons.data_button("↩ BACK", f"userset {user_id} back mirror", "footer")
        buttons.data_button("✕ CLOSE", f"userset {user_id} close", "footer", style=ButtonStyle.DANGER)

        rccmsg = "Exists" if await aiopath.exists(rclone_conf) else "Not Exists"
        if user_dict.get("RCLONE_PATH", False):
            rccpath = user_dict["RCLONE_PATH"]
        elif Config.RCLONE_PATH:
            rccpath = Config.RCLONE_PATH
        else:
            rccpath = "None"
        btns = buttons.build_menu(2)

        if user_dict.get("RCLONE_FLAGS", False):
            rcflags = user_dict["RCLONE_FLAGS"]
        elif "RCLONE_FLAGS" not in user_dict and Config.RCLONE_FLAGS:
            rcflags = Config.RCLONE_FLAGS
        else:
            rcflags = "None"
        rccpath = _display_value(rccpath)
        rcflags = _display_value(rcflags)

        text = f"""<b>✦ RCLONE SETTINGS</b>
<code>┌─ {'Name':<9}: {user_name}
├─ {'Config':<9}: {rccmsg}
├─ {'Flags':<9}: {rcflags}
└─ {'Path':<9}: {rccpath}
</code>
"""

    elif stype == "gdrive":
        buttons.data_button("✦ TOKEN.PICKLE", f"userset {user_id} menu TOKEN_PICKLE")
        buttons.data_button("✦ DEFAULT GDRIVE ID", f"userset {user_id} menu GDRIVE_ID")
        buttons.data_button("✦ INDEX URL", f"userset {user_id} menu INDEX_URL")
        if (
            user_dict.get("STOP_DUPLICATE", False)
            or "STOP_DUPLICATE" not in user_dict
            and Config.STOP_DUPLICATE
        ):
            buttons.data_button(
                "Disable Stop Duplicate", f"userset {user_id} tog STOP_DUPLICATE f"
            )
            sd_msg = "Enabled"
        else:
            buttons.data_button(
                "Enable Stop Duplicate",
                f"userset {user_id} tog STOP_DUPLICATE t",
                "l_body",
            )
            sd_msg = "Disabled"
        buttons.data_button("✦ User Drive Categories", f"userset {user_id} menu DRIVE_CAT", "header")
        buttons.data_button("↩ BACK", f"userset {user_id} back mirror", "footer")
        buttons.data_button("✕ CLOSE", f"userset {user_id} close", "footer", style=ButtonStyle.DANGER)

        tokenmsg = "Exists" if await aiopath.exists(token_pickle) else "Not Exists"
        if user_dict.get("GDRIVE_ID", False):
            gdrive_id = user_dict["GDRIVE_ID"]
        elif GDID := Config.GDRIVE_ID:
            gdrive_id = GDID
        else:
            gdrive_id = "None"
        gdrive_id = escape(str(gdrive_id))
        index = escape(
            str(user_dict["INDEX_URL"] if user_dict.get("INDEX_URL", False) else "None")
        )
        upload_sa = user_dict.get("DRIVE_CATEGORY_SA") or Config.DRIVE_CATEGORY_SA
        sa_display = escape(upload_sa) if upload_sa else "Not Set"
        dc_status = "Enabled" if user_dict.get("drive_cat_mode", False) else "Disabled"
        if not Config.DRIVE_CATEGORY_MODE:
            dc_status = "Force Disabled (Global)"
        drive_cat_val = user_dict.get("DRIVE_CAT")
        lines = []
        default_ilink_part = f" | {escape(index)}" if index != "None" else ""
        lines.append(f"<code>├─ Default   : {escape(gdrive_id)}{default_ilink_part}</code>")
        if drive_cat_val:
            for k, v in drive_cat_val.items():
                did = v.get("drive_id", "")
                ilink = v.get("index_link", "")
                ilink_part = f" | {escape(ilink)}" if ilink else ""
                lines.append(f"<code>├─ {escape(k)[:10]:<10}: {escape(did)}{ilink_part}</code>")
        if lines:
            lines[-1] = lines[-1].replace("├─", "└─")
        else:
            lines.append("<code>└─ None</code>")
        drive_cat_display = "\n".join(lines)
        btns = buttons.build_menu(2)

        text = f"""<b>✦ GDRIVE SETTINGS</b>
<code>┌─ {'Name':<11}: {user_name}
├─ {'Token':<11}: {tokenmsg}
├─ {'GDrive ID':<11}: {gdrive_id}
├─ {'Index URL':<11}: {index}
├─ {'Stop Dupe':<11}: {sd_msg}
├─ {'Upload SA':<11}: {sa_display}
├─ {'Drive Cat':<11}: {dc_status}
├─ ─── CATEGORIES ───────────────
{drive_cat_display}
</code>
"""
    elif stype == "mirror":
        buttons.data_button("⚙ RClone Tools", f"userset {user_id} rclone")
        buttons.data_button(
            "⚙ TeraBox Cookie", f"userset {user_id} menu TERABOX_COOKIE"
        )
        tbx_cookie = (
            "Exists"
            if await aiopath.exists(f"terabox_cookies/{user_id}.txt")
            else "Not Exists"
        )
        rccmsg = "Exists" if await aiopath.exists(rclone_conf) else "Not Exists"
        if user_dict.get("RCLONE_PATH", False):
            rccpath = user_dict["RCLONE_PATH"]
        elif RP := Config.RCLONE_PATH:
            rccpath = RP
        else:
            rccpath = "None"
        rccpath = escape(str(rccpath))

        buttons.data_button("⚙ GDrive Tools", f"userset {user_id} gdrive")
        tokenmsg = "Exists" if await aiopath.exists(token_pickle) else "Not Exists"
        if user_dict.get("GDRIVE_ID", False):
            gdrive_id = user_dict["GDRIVE_ID"]
        elif GI := Config.GDRIVE_ID:
            gdrive_id = GI
        else:
            gdrive_id = "None"
        gdrive_id = escape(str(gdrive_id))

        index = escape(
            str(user_dict["INDEX_URL"] if user_dict.get("INDEX_URL", False) else "None")
        )
        if (
            user_dict.get("STOP_DUPLICATE", False)
            or "STOP_DUPLICATE" not in user_dict
            and Config.STOP_DUPLICATE
        ):
            sd_msg = "Enabled"
        else:
            sd_msg = "Disabled"

        buttons.data_button("⚙ YT Up Tools", f"userset {user_id} yttools")
        buttons.data_button("⚙ Mega Tools", f"userset {user_id} mega")
        if not Config.DISABLE_SEEDR:
            buttons.data_button("⚙ Seedr Tools", f"userset {user_id} seedr")
        if Config.DRIVE_CATEGORY_MODE:
            dc_enabled = user_dict.get("drive_cat_mode", False)
            buttons.data_button(
                f"Drive Categories: {'ON' if dc_enabled else 'OFF'}",
                f"userset {user_id} tog drive_cat_mode {'f' if dc_enabled else 't'}",
                "header"
            )
        buttons.data_button("↩ BACK", f"userset {user_id} back", "footer")
        buttons.data_button("✕ CLOSE", f"userset {user_id} close", "footer", style=ButtonStyle.DANGER)
        btns = buttons.build_menu(1)

        text = f"""<b>✦ MIRROR SETTINGS</b>
<code>┌─ {'Name':<11}: {user_name}
├─ {'Rclone Conf':<11}: {rccmsg}
├─ {'Rclone Path':<11}: {rccpath}
├─ {'TeraBox':<11}: {tbx_cookie}
├─ {'Gdrive Tok':<11}: {tokenmsg}
├─ {'Gdrive ID':<11}: {gdrive_id}
├─ {'Index Link':<11}: {index}
└─ {'Stop Dupe':<11}: {sd_msg}
</code>
"""

    elif stype == "mega":
        mega_email = user_dict.get("MEGA_EMAIL", "")
        mega_password = user_dict.get("MEGA_PASSWORD", "")
        has_creds = bool(mega_email and mega_password)
        masked_pass = (
            mega_password[:2] + "*" * (len(mega_password) - 4) + mega_password[-2:]
            if len(mega_password) > 6
            else "****"
        ) if mega_password else ""

        buttons.data_button("Mega Email", f"userset {user_id} menu MEGA_EMAIL")
        if mega_email:
            buttons.data_button(
                "Mega Password", f"userset {user_id} menu MEGA_PASSWORD"
            )

        if has_creds:
            buttons.data_button(
                "Remove Account",
                f"userset {user_id} remove MEGA_EMAIL",
                position="l_body",
            )

        buttons.data_button("Back", f"userset {user_id} back mirror", "footer")
        buttons.data_button(
            "Close", f"userset {user_id} close", "footer", style=ButtonStyle.DANGER
        )
        btns = buttons.build_menu(1)

        email_display = _display_value(mega_email, "Not Set")
        pass_display = _display_value(masked_pass if mega_password else None, "Not Set")
        account_status = "✅ Configured" if has_creds else "❌ Not Configured"
        text = f"""<b>✦ MEGA SETTINGS</b>
<code>┌─ {'Name':<9}: {user_name}
├─ {'Account':<9}: {account_status}
├─ {'Email':<9}: {email_display}
└─ {'Password':<9}: {pass_display}
</code>
"""

    elif stype == "seedr":
        seedr_email = user_dict.get("SEEDR_EMAIL", "")
        seedr_password = user_dict.get("SEEDR_PASSWORD", "")
        seedr_delete = user_dict.get("SEEDR_DELETE_FOLDER", Config.SEEDR_DELETE_FOLDER)
        has_creds = bool(seedr_email and seedr_password)
        masked_pass = (
            seedr_password[:2] + "*" * (len(seedr_password) - 4) + seedr_password[-2:]
            if len(seedr_password) > 6
            else "****"
        ) if seedr_password else ""

        buttons.data_button("Seedr Email", f"userset {user_id} menu SEEDR_EMAIL")
        if seedr_email:
            buttons.data_button(
                "Seedr Password", f"userset {user_id} menu SEEDR_PASSWORD"
            )
        buttons.data_button(
            f"Delete Folder: {'ON' if seedr_delete else 'OFF'}",
            f"userset {user_id} tog SEEDR_DELETE_FOLDER {'f' if seedr_delete else 't'}",
        )
        if has_creds:
            buttons.data_button(
                "Clear Seedr Storage",
                f"userset {user_id} clear_seedr",
                position="l_body",
            )
            buttons.data_button(
                "Remove Account",
                f"userset {user_id} remove SEEDR_EMAIL",
                position="l_body",
            )

        buttons.data_button("Back", f"userset {user_id} back mirror", "footer")
        buttons.data_button(
            "Close", f"userset {user_id} close", "footer", style=ButtonStyle.DANGER
        )
        btns = buttons.build_menu(1)

        email_display = _display_value(seedr_email, "Not Set")
        pass_display = _display_value(masked_pass if seedr_password else None, "Not Set")
        account_status = "✅ Configured" if has_creds else "❌ Not Configured"
        delete_display = "Enabled" if seedr_delete else "Disabled"
        text = f"""<b>✦ SEEDR SETTINGS</b>
<code>┌─ {'Name':<9}: {user_name}
├─ {'Account':<9}: {account_status}
├─ {'Email':<9}: {email_display}
├─ {'Password':<9}: {pass_display}
└─ {'Del Folder':<9}: {delete_display}
</code>
"""

    elif stype == "ffset":
        buttons.data_button(
            "FFmpeg Cmds", f"userset {user_id} menu FFMPEG_CMDS", "header"
        )
        if user_dict.get("FFMPEG_CMDS", False):
            ffc = user_dict["FFMPEG_CMDS"]
        elif "FFMPEG_CMDS" not in user_dict and Config.FFMPEG_CMDS:
            ffc = Config.FFMPEG_CMDS
        else:
            ffc = "<b>Not Exists</b>"

        if isinstance(ffc, dict):
            ffc = "; ".join(
                [
                    f"{no}. {key}: {value[0]}"
                    for no, (key, value) in enumerate(ffc.items(), start=1)
                ]
            )
        elif ffc == "<b>Not Exists</b>":
            ffc = "Not Exists"
        ffc = _display_value(ffc)

        buttons.data_button("✦ METADATA", f"userset {user_id} menu METADATA")
        metadata_setting = user_dict.get("METADATA")
        display_meta_val = "Not Set"
        if isinstance(metadata_setting, dict) and metadata_setting:
            display_meta_val = ", ".join(
                f"{k}={v}" for k, v in metadata_setting.items()
            )
        elif isinstance(metadata_setting, str) and metadata_setting:  # Legacy
            display_meta_val = f"{metadata_setting} [Legacy, needs re-set]"
        display_meta_val = _display_value(display_meta_val)

        buttons.data_button("✦ AUDIO METADATA", f"userset {user_id} menu AUDIO_METADATA")
        audio_meta_setting = user_dict.get("AUDIO_METADATA")
        display_audio_meta = "Not Set"
        if isinstance(audio_meta_setting, dict) and audio_meta_setting:
            display_audio_meta = ", ".join(
                f"{k}={v}" for k, v in audio_meta_setting.items()
            )
        display_audio_meta = _display_value(display_audio_meta)

        buttons.data_button("✦ VIDEO METADATA", f"userset {user_id} menu VIDEO_METADATA")
        video_meta_setting = user_dict.get("VIDEO_METADATA")
        display_video_meta = "Not Set"
        if isinstance(video_meta_setting, dict) and video_meta_setting:
            display_video_meta = ", ".join(
                f"{k}={v}" for k, v in video_meta_setting.items()
            )
        display_video_meta = _display_value(display_video_meta)

        buttons.data_button(
            "Subtitle Metadata", f"userset {user_id} menu SUBTITLE_METADATA"
        )
        subtitle_meta_setting = user_dict.get("SUBTITLE_METADATA")
        display_subtitle_meta = "Not Set"
        if isinstance(subtitle_meta_setting, dict) and subtitle_meta_setting:
            display_subtitle_meta = ", ".join(
                f"{k}={v}" for k, v in subtitle_meta_setting.items()
            )
        display_subtitle_meta = _display_value(display_subtitle_meta)

        buttons.data_button("↩ BACK", f"userset {user_id} back", "footer")
        buttons.data_button("✕ CLOSE", f"userset {user_id} close", "footer", style=ButtonStyle.DANGER)
        btns = buttons.build_menu(2)

        text = f"""<b>✦ FF SETTINGS</b>
<code>┌─ {'Name':<11}: {user_name}
├─ {'FFmpeg CMDs':<11}: {ffc}
├─ {'Def Meta':<11}: {display_meta_val}
├─ {'Audio Meta':<11}: {display_audio_meta}
├─ {'Video Meta':<11}: {display_video_meta}
└─ {'Sub Meta':<11}: {display_subtitle_meta}
</code>
"""

    elif stype == "advanced":
        buttons.data_button(
            "Excluded Extensions", f"userset {user_id} menu EXCLUDED_EXTENSIONS"
        )
        if user_dict.get("EXCLUDED_EXTENSIONS", False):
            ex_ex = user_dict["EXCLUDED_EXTENSIONS"]
        elif "EXCLUDED_EXTENSIONS" not in user_dict:
            ex_ex = excluded_extensions
        else:
            ex_ex = "None"

        if ex_ex != "None":
            ex_ex = ", ".join(ex_ex)

        buttons.data_button(
            "Blacklisted Keywords", f"userset {user_id} menu BLACKLISTED_KEYWORDS"
        )
        if user_dict.get("BLACKLISTED_KEYWORDS", False):
            bl_kw = ", ".join(user_dict["BLACKLISTED_KEYWORDS"])
        elif "BLACKLISTED_KEYWORDS" not in user_dict and blacklisted_keywords:
            bl_kw = ", ".join(blacklisted_keywords)
        else:
            bl_kw = "None"
        bl_kw = _display_value(bl_kw)

        ns_msg = (
            _display_value(swap)
            if (swap := user_dict.get("NAME_SWAP", False))
            else "Not Exists"
        )
        buttons.data_button("✦ NAME SWAP", f"userset {user_id} menu NAME_SWAP")

        ar_msg = (
            _display_value(ar)
            if (ar := user_dict.get("AUTORENAME_TEMPLATE", False))
            else "Not Exists"
        )
        buttons.data_button("✦ AUTO-RENAME", f"userset {user_id} menu AUTORENAME_TEMPLATE")

        buttons.data_button("✦ YT-DLP OPTIONS", f"userset {user_id} menu YT_DLP_OPTIONS")
        if user_dict.get("YT_DLP_OPTIONS", False):
            ytopt = user_dict["YT_DLP_OPTIONS"]
        elif "YT_DLP_OPTIONS" not in user_dict and Config.YT_DLP_OPTIONS:
            ytopt = Config.YT_DLP_OPTIONS
        else:
            ytopt = "None"

        if user_dict.get("UPLOAD_PATHS", False):
            upload_paths = user_dict["UPLOAD_PATHS"]
        elif "UPLOAD_PATHS" not in user_dict and Config.UPLOAD_PATHS:
            upload_paths = Config.UPLOAD_PATHS
        else:
            upload_paths = "None"
        buttons.data_button("✦ UPLOAD PATHS", f"userset {user_id} menu UPLOAD_PATHS")
        ex_ex = _display_value(ex_ex)
        upload_paths = _display_value(upload_paths)
        ytopt = _display_value(ytopt)

        yt_cookie_path = f"cookies/{user_id}/cookies.txt"
        user_cookie_msg = (
            "Exists" if await aiopath.exists(yt_cookie_path) else "Not Exists"
        )
        buttons.data_button(
            "YT Cookie File", f"userset {user_id} menu USER_COOKIE_FILE"
        )

        if user_dict.get("AUTO_FILETOLINK", False):
            buttons.data_button("Disable Auto FileToLink", f"userset {user_id} tog AUTO_FILETOLINK f")
            auto_ftl = "Enabled"
        else:
            buttons.data_button("Enable Auto FileToLink", f"userset {user_id} tog AUTO_FILETOLINK t")
            auto_ftl = "Disabled"

        buttons.data_button(
            "✦ USER SESSION", f"userset {user_id} menu USER_SESSION"
        )
        if user_dict.get("USER_SESSION") and vault.has(user_id):
            buttons.data_button(
                "Lock Now", f"userset {user_id} sesslock", style=ButtonStyle.DANGER
            )
            sess_state = f"Unlocked ({get_readable_time(vault.ttl_left(user_id))} left)"
        elif user_dict.get("USER_SESSION"):
            sess_state = "Locked"
        else:
            sess_state = "Not Exists"

        buttons.data_button("↩ BACK", f"userset {user_id} back", "footer")
        buttons.data_button("✕ CLOSE", f"userset {user_id} close", "footer", style=ButtonStyle.DANGER)
        btns = buttons.build_menu(1)

        text = f"""<b>✦ ADVANCED SETTINGS</b>
<code>┌─ {'Name':<11}: {user_name}
├─ {'Name Swap':<11}: {ns_msg}
├─ {'Auto-Rename':<11}: {ar_msg}
├─ {'Auto F2Link':<11}: {auto_ftl}
├─ {'Exclud Exts':<11}: {ex_ex}
├─ {'Blacklisted':<11}: {bl_kw}
├─ {'Up Paths':<11}: {upload_paths}
├─ {'YT-DLP Opts':<11}: {ytopt}
├─ {'YT Cookie':<11}: {user_cookie_msg}
└─ {'User Sess':<11}: {sess_state}
</code>
"""
    elif stype == "clone":
        buttons.data_button("✦ DESTINATIONS", f"userset {user_id} menu CLONE_DUMP_CHATS")
        buttons.data_button(
            "✦ CONTENT TYPE", f"userset {user_id} menu CLONE_CONTENT_TYPE"
        )
        buttons.data_button(
            "✦ EXCLUDED EXT", f"userset {user_id} menu CLONE_EXCLUDED_EXTENSIONS"
        )
        buttons.data_button("✦ REGEX FILTERS", f"userset {user_id} menu CLONE_FILTERS")
        buttons.data_button("↩ BACK", f"userset {user_id} back", "footer")
        buttons.data_button("✕ CLOSE", f"userset {user_id} close", "footer", style=ButtonStyle.DANGER)
        btns = buttons.build_menu(2)

        dests = user_dict.get("CLONE_DUMP_CHATS") or {}
        dests = _display_value(", ".join(dests) if dests else "None")
        exts = user_dict.get("CLONE_EXCLUDED_EXTENSIONS") or []
        exts = _display_value(", ".join(exts) if exts else "None")
        rules = user_dict.get("CLONE_FILTERS") or {}
        rules = _display_value(", ".join(k for k, v in rules.items() if v) or "None")
        ctype = _display_value(
            user_dict.get("CLONE_CONTENT_TYPE") or Config.CLONE_CONTENT_TYPE
        )
        text = f"""<b>✦ CLONE SETTINGS</b>
<code>┌─ {'Name':<12}: {user_name}
├─ {'Destinations':<12}: {dests}
├─ {'Content Type':<12}: {ctype}
├─ {'Excluded Ext':<12}: {exts}
└─ {'Regex':<12}: {rules}
</code>
"""
    elif stype == "yttools":
        buttons.data_button("✦ YT DESCRIPTION", f"userset {user_id} menu YT_DESP")
        yt_desp_val = user_dict.get(
            "YT_DESP",
            Config.YT_DESP if hasattr(Config, "YT_DESP") else "Not Set (Uses Default)",
        )

        buttons.data_button("✦ YT TAGS", f"userset {user_id} menu YT_TAGS")
        yt_tags_val = user_dict.get(
            "YT_TAGS",
            Config.YT_TAGS if hasattr(Config, "YT_TAGS") else "Not Set (Uses Default)",
        )
        if isinstance(yt_tags_val, list):
            yt_tags_val = ",".join(yt_tags_val)

        buttons.data_button("✦ YT CATEGORY ID", f"userset {user_id} menu YT_CATEGORY_ID")
        yt_cat_id_val = user_dict.get(
            "YT_CATEGORY_ID",
            (
                Config.YT_CATEGORY_ID
                if hasattr(Config, "YT_CATEGORY_ID")
                else "Not Set (Uses Default)"
            ),
        )

        buttons.data_button(
            "YT Privacy Status", f"userset {user_id} menu YT_PRIVACY_STATUS"
        )
        yt_privacy_val = user_dict.get(
            "YT_PRIVACY_STATUS",
            (
                Config.YT_PRIVACY_STATUS
                if hasattr(Config, "YT_PRIVACY_STATUS")
                else "Not Set (Uses Default)"
            ),
        )

        buttons.data_button("↩ BACK", f"userset {user_id} back mirror", "footer")
        buttons.data_button("✕ CLOSE", f"userset {user_id} close", "footer", style=ButtonStyle.DANGER)
        btns = buttons.build_menu(2)

        text = f"""<b>✦ YOUTUBE TOOLS</b>
<code>┌─ {'Name':<13}: {user_name}
├─ {'Description':<13}: {escape(str(yt_desp_val))}
├─ {'Tags':<13}: {escape(str(yt_tags_val))}
├─ {'Category ID':<13}: {escape(str(yt_cat_id_val))}
└─ {'Privacy':<13}: {escape(str(yt_privacy_val))}
</code>"""

    elif stype == "encode":
        profiles = await database.get_encode_profiles(user_id)

        buttons.data_button("➕ Create Profile", f"userset {user_id} enc_create", position="header")

        text = "<b>✦ ENCODE PROFILES</b>\n<code>"
        if not profiles or len(profiles) <= 1:
            text += "└─ No custom profiles found.\n</code>"
        else:
            text += "└─ Select a profile to edit/delete/set default.\n</code>"
            for pid, pdata in profiles.items():
                if pid == "_id":
                    continue
                name = pdata.get("name", pid)
                if pdata.get("is_default"):
                    name = f"⭐ {name}"
                buttons.data_button(name, f"userset {user_id} enc_view {pid}")

        buttons.data_button("↩ BACK", f"userset {user_id} back main", "footer")
        buttons.data_button("✕ CLOSE", f"userset {user_id} close", "footer", style=ButtonStyle.DANGER)
        btns = buttons.build_menu(2)

    return text, btns


async def update_user_settings(query, stype="main"):
    handler_dict[query.from_user.id] = False
    msg, button = await get_user_settings(query.from_user, stype)
    await edit_message(query.message, msg, button)


@new_task
async def send_user_settings(_, message):
    from_user = message.from_user
    handler_dict[from_user.id] = False
    msg, button = await get_user_settings(from_user)
    await send_message(message, msg, button)


@new_task
async def do_export(_, message, rfunc):
    user_id = message.from_user.id
    handler_dict[user_id] = False
    phrase = message.text
    await delete_message(message)
    try:
        blob, count = await SettingsPortal.export(user_id, phrase)
    except (PortalError, SessionCryptError) as err:
        await send_message(message, str(err))
        await rfunc()
        return
    finally:
        phrase = None
    with BytesIO(blob) as out:
        out.name = f"amaterasu-settings-{user_id}.json"
        await send_file(
            message,
            out,
            f"<b>{count} setting(s) exported.</b> Import needs the same "
            "passphrase, so keep it somewhere safe.",
        )
    await rfunc()


@new_task
async def do_import(_, message, rfunc):
    user_id = message.from_user.id
    handler_dict[user_id] = False
    phrase = (message.caption or "").strip()
    doc = message.document
    if not phrase:
        await delete_message(message)
        await send_message(
            message, "Send the file again with the passphrase as its caption."
        )
        await rfunc()
        return
    if doc.file_size > SettingsPortal.MAX_BYTES:
        await delete_message(message)
        await send_message(message, "That file is too big to be a settings export.")
        await rfunc()
        return
    blob = await message.download(in_memory=True)
    await delete_message(message)
    try:
        taken, refused = await SettingsPortal.restore(user_id, blob.getvalue(), phrase)
    except (PortalError, SessionCryptError) as err:
        await send_message(message, str(err))
        await rfunc()
        return
    finally:
        phrase = None
    note = f"<b>Restored {taken} setting(s).</b>"
    if refused:
        note += f"\nIgnored: <code>{escape(', '.join(refused))}</code>"
    await send_message(message, note)
    await rfunc()


@new_task
async def add_file(_, message, ftype, rfunc):
    user_id = message.from_user.id
    handler_dict[user_id] = False
    if ftype == "THUMBNAIL":
        des_dir = await create_thumb(message, user_id)
    elif ftype == "RCLONE_CONFIG":
        rpath = f"{getcwd()}/rclone/"
        await makedirs(rpath, exist_ok=True)
        des_dir = f"{rpath}{user_id}.conf"
        await message.download(file_name=des_dir)
    elif ftype == "TOKEN_PICKLE":
        tpath = f"{getcwd()}/tokens/"
        await makedirs(tpath, exist_ok=True)
        des_dir = f"{tpath}{user_id}.pickle"
        await message.download(file_name=des_dir)
    elif ftype == "USER_COOKIE_FILE":
        cpath = f"{getcwd()}/cookies/{user_id}"
        await makedirs(cpath, exist_ok=True)
        des_dir = f"{cpath}/cookies.txt"
        await message.download(file_name=des_dir)
    elif ftype == "TERABOX_COOKIE":
        tbpath = f"{getcwd()}/terabox_cookies/"
        await makedirs(tbpath, exist_ok=True)
        des_dir = f"{tbpath}{user_id}.txt"
        await message.download(file_name=des_dir)
    await delete_message(message)
    update_user_ldata(user_id, ftype, des_dir)
    await rfunc()
    await database.update_user_doc(user_id, ftype, des_dir)


@new_task
async def add_one(_, message, option, rfunc):
    user_id = message.from_user.id
    handler_dict[user_id] = False
    user_dict = user_data.get(user_id, {})
    value = message.text
    if value.startswith("{") and value.endswith("}"):
        try:
            value = literal_eval(value)
            if not isinstance(value, dict):
                raise ValueError("Expected a dict")
            if option == "DRIVE_CAT":
                parsed = {}
                for k, v in value.items():
                    if k.strip().casefold() == "default":
                        raise ValueError('"Default" is reserved and cannot be used as a category name')
                    parts = str(v).split("|", 1)
                    did = parts[0].strip()
                    ilink = parts[1].strip() if len(parts) > 1 else ""
                    parsed[k.strip()] = {"drive_id": did, "index_link": ilink}
                value = parsed
            if user_dict.get(option):
                user_dict[option].update(value)
            else:
                update_user_ldata(user_id, option, value)
        except Exception as e:
            await send_message(message, str(e))
            return
    else:
        await send_message(message, "It must be Dict!")
        return
    await delete_message(message)
    await rfunc()
    await database.update_user_data(user_id)


@new_task
async def remove_one(_, message, option, rfunc):
    user_id = message.from_user.id
    handler_dict[user_id] = False
    user_dict = user_data.get(user_id, {})
    names = message.text.split("/")
    for name in names:
        if name in user_dict[option]:
            del user_dict[option][name]
    await delete_message(message)
    await rfunc()
    await database.update_user_data(user_id)


@new_task
async def set_leech_dumps(_, message, option, rfunc):
    user_id = message.from_user.id
    handler_dict[user_id] = False
    try:
        parsed = parse_named_leech_dumps(message.text)
    except ValueError as err:
        await send_message(message, str(err))
        return

    async def resolve_dump(name, destination):
        chat_id, topic_id = destination
        if chat_id == "pm":
            return name, ("pm", None), None
        try:
            chat = await TgClient.bot.get_chat(chat_id)
        except Exception as err:
            return name, destination, str(err) or type(err).__name__
        if chat is None:
            return name, destination, "chat not found"
        return name, (chat.id, topic_id), None

    results = await gather(
        *(resolve_dump(name, destination) for name, destination in parsed.items())
    )
    errors = [
        f"• {escape(name)}: {escape(error)}"
        for name, _destination, error in results
        if error is not None
    ]
    if errors:
        await send_message(
            message,
            "<b>Leech Dumps were not changed.</b> The bot could not access:\n"
            + "\n".join(errors)
            + "\n\nAdd the bot to those chats and make sure the IDs/usernames are correct.",
        )
        return

    resolved = {name: destination for name, destination, _error in results}
    update_user_ldata(user_id, "LEECH_DUMP", format_named_leech_dumps(resolved))
    user_data.get(user_id, {}).pop("LDUMP", None)
    # Once the named model is saved, prevent a legacy per-user value from
    # silently reappearing if the named list is later removed.
    update_user_ldata(user_id, "LEECH_DUMP_CHAT", "")
    await delete_message(message)
    await rfunc()
    await database.update_user_data(user_id)
    await database.update_user_doc(user_id, "LDUMP")


@new_task
async def set_option(_, message, option, rfunc):
    user_id = message.from_user.id
    handler_dict[user_id] = False
    value = message.text
    if option == "EXCLUDED_EXTENSIONS":
        fx = value.split()
        value = ["aria2", "!qB"]
        for x in fx:
            x = x.lstrip(".")
            value.append(x.strip().lower())
    elif option == "AUTO_LEECH_MAX_LINKS":
        if isinstance(value, str) and value.isdigit():
            value = int(value)
        elif not isinstance(value, int):
            await send_message(message, "Auto Leech Max Links must be a whole number.")
            return
    elif option == "AUTO_LEECH_EXT":
        raw_list = [
            x.strip().lower() for x in value.replace(",", " ").split() if x.strip()
        ]
        value = [
            x.lstrip(".") if not ("." in x and not x.startswith(".")) else x
            for x in raw_list
        ]
    elif option == "BLACKLISTED_KEYWORDS":
        value = [x.strip().lower() for x in value.split()]
    elif option == "CLONE_CONTENT_TYPE":
        value = value.strip().lower()
        if value in ("media", "medias"):
            value = "med"
        if value not in ("doc", "med", "all"):
            await send_message(message, "Must be one of: doc, med, all")
            return
    elif option == "CLONE_EXCLUDED_EXTENSIONS":
        value = [x.lstrip(".").strip().lower() for x in value.split() if x.strip()]
    elif option == "CLONE_DUMP_CHATS":
        try:
            value = literal_eval(value)
            if not isinstance(value, dict):
                raise TypeError
            for dest in value.values():
                parse_leech_dump_destination(dest, user_id)
        except ValueError as err:
            await send_message(message, str(err))
            return
        except Exception:
            await send_message(
                message, "Must be a dict. Example: {'Movies': -1001234567890}"
            )
            return
    elif option == "CLONE_FILTERS":
        try:
            value = literal_eval(value)
            if not isinstance(value, dict):
                raise TypeError
        except Exception:
            await send_message(message, "Must be a dict. Example: {'mn': '1080p'}")
            return
        bad = set(value) - {"mn", "xn", "mc", "xc"}
        if bad:
            await send_message(
                message, f"Unknown keys: {', '.join(sorted(bad))}. Use mn, xn, mc, xc"
            )
            return
        for key, pattern in value.items():
            try:
                compile_pattern(pattern, f"-{key}")
            except ValueError as err:
                await send_message(message, escape(str(err)))
                return
    elif option == "LEECH_FONT":
        value = normalize_leech_font(value)
        if not value:
            await send_message(
                message,
                f"Leech Font must be one of: {', '.join(LEECH_FONT_STYLES)}.",
            )
            return
    elif option == "YT_TAGS":
        if isinstance(value, str):
            value = [tag.strip() for tag in value.split(",") if tag.strip()]
        elif not isinstance(value, list):
            await send_message(message, "YT Tags must be a comma-separated string.")
            return
    elif option == "YT_CATEGORY_ID":
        if isinstance(value, str) and value.isdigit():
            value = int(value)
        elif not isinstance(value, int):
            await send_message(message, "YT Category ID must be a whole number.")
            return
    elif option == "YT_PRIVACY_STATUS":
        allowed_statuses = ["public", "private", "unlisted"]
        if not isinstance(value, str) or value.lower() not in allowed_statuses:
            await send_message(
                message,
                f"YT Privacy Status must be one of: {', '.join(allowed_statuses)}.",
            )
            return
        value = value.lower()
    elif option in [
        "METADATA",
        "AUDIO_METADATA",
        "VIDEO_METADATA",
        "SUBTITLE_METADATA",
    ]:
        parsed_metadata_dict = {}
        if value and isinstance(value, str):
            if value.strip() == "":
                value = {}
            else:
                parts = []
                current = ""
                i = 0
                while i < len(value):
                    if value[i] == "\\" and i + 1 < len(value) and value[i + 1] == "|":
                        current += "|"
                        i += 2
                    elif value[i] == "|":
                        parts.append(current)
                        current = ""
                        i += 1
                    else:
                        current += value[i]
                        i += 1
                if current:
                    parts.append(current)

                for part in parts:
                    if "=" in part:
                        key, val_str = part.split("=", 1)
                        parsed_metadata_dict[key.strip()] = val_str.strip()
                if not parsed_metadata_dict and value.strip() != "":
                    await send_message(
                        message,
                        "Malformed metadata string. Format: key1=value1|key2=value2. Use \\| to escape pipe characters.",
                    )
                    return
                value = parsed_metadata_dict
        else:
            value = {}

    elif option in ["UPLOAD_PATHS", "FFMPEG_CMDS", "YT_DLP_OPTIONS", "DRIVE_CAT"]:
        if value.startswith("{") and value.endswith("}"):
            try:
                value = literal_eval(sub(r"\s+", " ", value))
                if not isinstance(value, dict):
                    raise ValueError("Expected a dict")
                if option == "DRIVE_CAT":
                    parsed = {}
                    for k, v in value.items():
                        if k.strip().casefold() == "default":
                            raise ValueError('"Default" is reserved and cannot be used as a category name')
                        parts = str(v).split("|", 1)
                        did = parts[0].strip()
                        ilink = parts[1].strip() if len(parts) > 1 else ""
                        parsed[k.strip()] = {"drive_id": did, "index_link": ilink}
                    value = parsed
            except Exception as e:
                await send_message(message, str(e))
                return
        else:
            await send_message(message, "It must be dict!")
            return
    update_user_ldata(user_id, option, value)
    await delete_message(message)
    await rfunc()
    await database.update_user_data(user_id)


async def get_menu(option, message, user_id):
    handler_dict[user_id] = False
    user_dict = user_data.get(user_id, {})

    file_dict = {
        "THUMBNAIL": f"thumbnails/{user_id}.jpg",
        "RCLONE_CONFIG": f"rclone/{user_id}.conf",
        "TOKEN_PICKLE": f"tokens/{user_id}.pickle",
        "USER_COOKIE_FILE": f"cookies/{user_id}/cookies.txt",
        "TERABOX_COOKIE": f"terabox_cookies/{user_id}.txt",
    }

    buttons = ButtonMaker()
    if option in [
        "THUMBNAIL",
        "RCLONE_CONFIG",
        "TOKEN_PICKLE",
        "USER_COOKIE_FILE",
        "TERABOX_COOKIE",
    ]:
        key = "file"
    elif option == "USER_SESSION":
        key = "sesset"
    else:
        key = "set"
    buttons.data_button("✦ CHANGE" if user_dict.get(option, False) else "✦ SET",
        f"userset {user_id} {key} {option}",
    )
    if user_dict.get(option, False):
        if option == "THUMBNAIL":
            buttons.data_button(
                "View Thumb", f"userset {user_id} view THUMBNAIL", "header"
            )
        elif option in ["YT_DLP_OPTIONS", "FFMPEG_CMDS", "UPLOAD_PATHS", "DRIVE_CAT"]:
            buttons.data_button(
                "Add One", f"userset {user_id} addone {option}", "header"
            )
            buttons.data_button(
                "Remove One", f"userset {user_id} rmone {option}", "header"
            )

        if key != "file":  # TODO: option default val check
            buttons.data_button("↻ Reset", f"userset {user_id} reset {option}")
        elif await aiopath.exists(file_dict[option]):
            buttons.data_button("✦ REMOVE", f"userset {user_id} remove {option}")
    if option in leech_options:
        back_to = "leech"
    elif option in rclone_options:
        back_to = "rclone"
    elif option in gdrive_options:
        back_to = "gdrive"
    elif option in yt_options:
        back_to = "yttools"
    elif option in ffset_options:
        back_to = "ffset"
    elif option in advanced_options:
        back_to = "advanced"
    elif option in uphoster_options:
        back_to = option.split("_")[0].lower()
    elif option in mega_options:
        back_to = "mega"
    elif option in seedr_options:
        back_to = "seedr"
    elif option in clone_options:
        back_to = "clone"
    else:
        back_to = "back"
    buttons.data_button("↩ BACK", f"userset {user_id} {back_to}", "footer")
    buttons.data_button("✕ CLOSE", f"userset {user_id} close", "footer", style=ButtonStyle.DANGER)
    val = user_dict.get(option)
    if option == "USER_SESSION":
        val = "Exists" if val else None
    elif option in file_dict and await aiopath.exists(file_dict[option]):
        val = "Exists"
    elif option == "METADATA":
        current_meta_val = user_dict.get(option)
        if isinstance(current_meta_val, dict) and current_meta_val:
            val = ", ".join(
                f"{k}={escape(str(v))}" for k, v in current_meta_val.items()
            )
            val = f"<code>{val}</code>"
        elif isinstance(current_meta_val, str) and current_meta_val:
            val = (
                f"<code>{escape(current_meta_val)}</code> [<i>Legacy, needs re-set</i>]"
            )
        elif not current_meta_val:
            val = "<b>Not Set</b>"

        if val is None:
            val = "<b>Not Exists</b>"

    elif option == "DRIVE_CAT":
        default_id = user_dict.get("GDRIVE_ID") or Config.GDRIVE_ID
        default_index = user_dict.get("INDEX_URL") or Config.INDEX_URL
        lines = [f"  <b>Default</b>: <code>{escape(str(default_id))}</code>"]
        if default_index:
            lines[0] += f" | <code>{escape(default_index)}</code>"
        if isinstance(val, dict):
            for k, v in val.items():
                did = v.get("drive_id", "")
                ilink = v.get("index_link", "")
                ilink_part = f" | <code>{escape(ilink)}</code>" if ilink else ""
                lines.append(f"  <b>{escape(k)}</b>: <code>{escape(did)}</code>{ilink_part}")
            val = "\n   ".join(lines)
        elif not val:
            val = "<b>Not Exists</b>"
    elif option == "LEECH_DUMP":
        try:
            dumps = normalize_named_leech_dumps(
                user_dict.get("LEECH_DUMP")
                if "LEECH_DUMP" in user_dict
                else user_dict.get("LDUMP"),
                user_dict.get("LEECH_DUMP_CHAT"),
                user_id,
            )
        except ValueError as err:
            val = f"<b>Invalid saved value:</b> {escape(str(err))}"
        else:
            val = (
                "\n".join(
                    f"• <b>{escape(name)}</b>: "
                    f"<code>{escape(str(chat_id))}"
                    f"{'|' + str(topic_id) if topic_id is not None else ''}</code>"
                    for name, chat_id, topic_id in dumps
                )
                if dumps
                else "<b>Not Exists</b>"
            )

    option_display = escape(str(option))
    input_type_display = escape(str(user_settings_text[option][0]))
    description_display = _clean_setting_markup(user_settings_text[option][1])

    if option == "METADATA":
        value_display = val if val else "<code>Not Exists</code>"
        text = f"""<b>✦ MENU SETTINGS</b>
<b>Option:</b> <code>{option_display}</code>
<b>Value:</b> {value_display}
<b>Input Type:</b> <code>{input_type_display}</code>
<b>Description:</b> {description_display}

<b>✦ DYNAMIC VARIABLES</b>
<code>{{filename}}</code> : Full filename
<code>{{basename}}</code> : Name without extension
<code>{{extension}}</code>: File extension
<code>{{audiolang}}</code>: Audio language
<code>{{sublang}}</code>  : Subtitle language
"""
    elif option == "LEECH_DUMP":
        text = f"""<b>✦ MENU SETTINGS</b>
<b>Option:</b> <code>Leech Dump</code>
<b>Saved Dumps:</b>
{val}
<b>Input Type:</b> <code>{input_type_display}</code>
<b>Description:</b> {description_display}
"""
    else:
        value_display = f"<code>{escape(str(val))}</code>" if val else "<code>Not Exists</code>"
        text = f"""<b>✦ MENU SETTINGS</b>
<b>Option:</b> <code>{option_display}</code>
<b>Value:</b> {value_display}
<b>Input Type:</b> <code>{input_type_display}</code>
<b>Description:</b> {description_display}
"""
    await edit_message(message, text, buttons.build_menu(2))


async def event_handler(client, query, pfunc, rfunc, photo=False, document=False):
    user_id = query.from_user.id
    handler_dict[user_id] = True
    start_time = update_time = time()

    async def event_filter(_, __, event):
        if photo:
            mtype = event.photo or event.document
        elif document:
            mtype = event.document
        else:
            mtype = event.text
        user = event.from_user or event.sender_chat
        return bool(
            user.id == user_id and event.chat.id == query.message.chat.id and mtype
        )

    handler = client.add_handler(
        MessageHandler(pfunc, filters=create(event_filter)), group=-1
    )

    while handler_dict[user_id]:
        await sleep(0.5)
        if time() - start_time > 60:
            handler_dict[user_id] = False
            await rfunc()
        elif time() - update_time > 8 and handler_dict[user_id]:
            update_time = time()
            msg = await client.get_messages(query.message.chat.id, query.message.id)
            text = msg.text.split("\n")
            text[-1] = (
                f"└ Time Left  : <i>◷ {round(60 - (time() - start_time), 2)} sec</i>"
            )
            await edit_message(msg, "\n".join(text), msg.reply_markup)
    client.remove_handler(*handler)


async def _handle_enc_create(client, message, rfunc):
    user_id = message.from_user.id
    handler_dict[user_id] = False
    try:
        import json
        import uuid
        pdata = json.loads(message.text.strip())
        if "name" not in pdata:
            raise Exception("Profile must have a 'name' field")
        pdata, profile_warnings = normalize_encode_profile(pdata)
        if pdata.get("svtav1_variant") == "5fish" and not BinConfig.FFMPEG_5FISH_NAME:
            raise ValueError("SVT-AV1 (5fish · Anime) requires an updated Amaterasu base image.")
        pid = uuid.uuid4().hex[:8]
        await database.save_encode_profile(user_id, pid, pdata)
        warning_text = (
            "\nAdjusted: " + "; ".join(profile_warnings)
            if profile_warnings
            else ""
        )
        await send_message(
            message, f"Profile '{pdata['name']}' saved!{warning_text}"
        )
    except Exception as e:
        await send_message(message, f"Error: {str(e)}")
    await delete_message(message)
    await rfunc()


_USERS_DUMP_SKIP = {
    "USER_SESSION",
    "usess",
    "VERIFY_TOKEN",
    "MEGA_PASSWORD",
    "SEEDR_PASSWORD",
}


@new_task
async def set_user_session(client, query):
    user_id = query.from_user.id
    handler_dict[user_id] = False
    phrase = await ask_in_pm(
        user_id,
        "<b>✦ STEP 1 OF 2 — PASSPHRASE</b>\n"
        "<i>Choose a passphrase, at least 8 characters.</i>\n"
        "<i>It is never stored. Lose it and the session is unrecoverable.</i>\n"
        "└ Timeout  : <i>◷ 120 sec</i>",
    )
    if phrase is None or phrase == STOP:
        await update_user_settings(query, "advanced")
        return
    if len(phrase) < 8:
        await send_message(user_id, "Passphrase must be at least 8 characters.")
        await update_user_settings(query, "advanced")
        return
    session = await ask_in_pm(
        user_id,
        "<b>✦ STEP 2 OF 2 — SESSION</b>\n"
        "<i>Send your Pyrogram V2 string session.</i>\n"
        "<i>The message is deleted the moment it arrives.</i>\n"
        "└ Timeout  : <i>◷ 120 sec</i>",
    )
    if session is None or session == STOP:
        await update_user_settings(query, "advanced")
        return
    session = session.strip()
    if len(session) < 300:
        await send_message(user_id, "That does not look like a string session.")
        await update_user_settings(query, "advanced")
        return
    record, key = await SessionCrypt.seal(phrase, user_id, session)
    session = phrase = None
    update_user_ldata(user_id, "USER_SESSION", record)
    vault.put(user_id, key, SessionCrypt.salt_of(record))
    await database.update_user_data(user_id)
    await send_message(user_id, "Session sealed and unlocked.")
    await update_user_settings(query, "advanced")


@new_task
async def lock_my_session(_, message):
    await UserSession.forget(message.from_user.id)
    await send_message(
        message, "Session key purged from memory. Any running task will finish."
    )


@new_task
async def edit_user_settings(client, query):
    from_user = query.from_user
    user_id = from_user.id
    name = from_user.mention
    message = query.message
    data = query.data.split()

    handler_dict[user_id] = False
    thumb_path = f"thumbnails/{user_id}.jpg"
    rclone_conf = f"rclone/{user_id}.conf"
    token_pickle = f"tokens/{user_id}.pickle"
    yt_cookie_path = f"cookies/{user_id}/cookies.txt"
    terabox_cookie_path = f"terabox_cookies/{user_id}.txt"

    user_dict = user_data.get(user_id, {})
    if user_id != int(data[1]):
        return await query.answer("Not Yours!", show_alert=True)
    elif data[2] == "setevent":
        await query.answer()
    elif data[2] in [
        "general",
        "mirror",
        "leech",
        "uphoster",
        "gofile",
        "buzzheavier",
        "pixeldrain",
        "devuploads",
        "vikingfile",
        "ffset",
        "advanced",
        "gdrive",
        "rclone",
        "encode",
        "clone",
    ]:
        await query.answer()
        await update_user_settings(query, data[2])
    elif data[2] == "mega":
        await query.answer()
        msg, button = await get_user_settings(query.from_user, "mega")
        await edit_message(message, msg, button)
        mega_email = user_dict.get("MEGA_EMAIL", "")
        mega_password = user_dict.get("MEGA_PASSWORD", "")
        if mega_email and mega_password:
            info_text = await get_mega_account_info(mega_email, mega_password)
            msg += f"\n\n{info_text}"
            await edit_message(message, msg, button)
    elif data[2] == "seedr":
        await query.answer()
        msg, button = await get_user_settings(query.from_user, "seedr")
        await edit_message(message, msg, button)
        seedr_email = user_dict.get("SEEDR_EMAIL", "")
        seedr_password = user_dict.get("SEEDR_PASSWORD", "")
        if seedr_email and seedr_password:
            try:
                from ..core.seedr_client import SeedrClient

                sc = SeedrClient(seedr_email, seedr_password)
                await sc.login()
                space_max, space_used = await sc.get_space()
                msg += f"\n<b>Seedr Space</b> : <code>{get_readable_file_size(space_used)} / {get_readable_file_size(space_max)}</code>"
            except Exception as e:
                msg += f"\n<b>Seedr Login Failed</b> : {escape(str(e))}"
            await edit_message(message, msg, button)
    elif data[2] == "clear_seedr":
        seedr_email = user_dict.get("SEEDR_EMAIL", "")
        seedr_password = user_dict.get("SEEDR_PASSWORD", "")
        if seedr_email and seedr_password:
            try:
                from .seedr import clear_seedr_account

                t_c, f_c = await clear_seedr_account(seedr_email, seedr_password)
                await query.answer(
                    f"Removed {t_c} torrent(s) and {f_c} folder(s)!", show_alert=True
                )
            except Exception as e:
                await query.answer(f"Error: {e}"[:180], show_alert=True)
        else:
            await query.answer("Seedr credentials missing!", show_alert=True)
        await update_user_settings(query, "seedr")
    elif data[2] == "yttools":
        await query.answer()
        await update_user_settings(query, data[2])
    elif data[2] == "enc_view":
        await query.answer()
        pid = data[3]
        profiles = await database.get_encode_profiles(user_id)
        pdata = profiles.get(pid)
        if not pdata:
            return await update_user_settings(query, "encode")

        buttons = ButtonMaker()
        buttons.data_button("⭐ Set Default", f"userset {user_id} enc_def {pid}")
        buttons.data_button("✕ Delete", f"userset {user_id} enc_del {pid}")
        buttons.data_button("↩ BACK", f"userset {user_id} back encode", "footer")
        buttons.data_button("✕ CLOSE", f"userset {user_id} close", "footer", style=ButtonStyle.DANGER)

        profile_name = escape(str(pdata.get("name", pid)))
        text = (
            f"<b>✦ ENCODE PROFILE : {profile_name}</b>\n"
            "<i>Review the active codecs and parameters.</i>\n\n"
            f"╭─ <b>Video codec</b> : "
            f"<code>{escape(str(pdata.get('video_codec', 'libx264')))}</code>\n"
            f"├─ <b>Audio codec</b> : "
            f"<code>{escape(str(pdata.get('audio_codec', 'aac')))}</code>\n"
            f"├─ <b>Video params</b> : "
            f"<code>{escape(str(pdata.get('video_params', {})))}</code>\n"
            f"╰─ <b>Audio params</b> : "
            f"<code>{escape(str(pdata.get('audio_params', {})))}</code>"
        )

        await edit_message(message, text, buttons.build_menu(2))
    elif data[2] == "enc_def":
        await query.answer("Profile set as default!", show_alert=True)
        await database.set_default_encode_profile(user_id, data[3])
        await update_user_settings(query, "encode")
    elif data[2] == "enc_del":
        await query.answer("Profile deleted!", show_alert=True)
        await database.delete_encode_profile(user_id, data[3])
        await update_user_settings(query, "encode")
    elif data[2] == "enc_create":
        await query.answer()
        buttons = ButtonMaker()
        if Config.BASE_URL:
            token = make_signed_token(get_web_secret(), "encode-profile", user_id)
            web_url = (
                f"{Config.BASE_URL}/app/encode-profiles"
                f"?user_id={user_id}&token={token}"
            )
            buttons.url_button("🌐 Open Web Creator", web_url)
            buttons.data_button("↩ BACK", f"userset {user_id} back encode")
            text = "<b>Encoding Profile Creator</b>\n\nClick the button below to open the interactive Web UI and visually build your Encoding Profiles."
            await edit_message(message, text, buttons.build_menu(1))
        else:
            buttons.data_button("↩ BACK", f"userset {user_id} back encode")
            await edit_message(message, "<b>Error:</b> BASE_URL is not configured in your bot settings. The Web UI cannot be accessed.", buttons.build_menu(1))
    elif data[2] == "uphoster_destinations":
        await query.answer()
        user_dict = user_data.get(user_id, {})
        uphoster_service = user_dict.get("UPHOSTER_SERVICE", "gofile")
        selected_services = uphoster_service.split(",") if uphoster_service else []

        if len(data) > 3:
            service = data[3]
            if service in selected_services:
                if len(selected_services) > 1:
                    selected_services.remove(service)
                else:
                    await query.answer(
                        "At least one destination must be selected!", show_alert=True
                    )
            else:
                selected_services.append(service)
            new_services = ",".join(selected_services)
            update_user_ldata(user_id, "UPHOSTER_SERVICE", new_services)
            await database.update_user_data(user_id)
            selected_services = new_services.split(",")
        else:
            selected_services = (
                uphoster_service.split(",") if uphoster_service else ["gofile"]
            )

        buttons = ButtonMaker()
        for service in [
            "gofile",
            "buzzheavier",
            "pixeldrain",
            "devuploads",
            "vikingfile",
        ]:
            state = "✓" if service in selected_services else ""
            buttons.data_button(
                f"{service.capitalize()} {state}",
                f"userset {user_id} uphoster_destinations {service}",
            )

        buttons.data_button("↩ BACK", f"userset {user_id} back uphoster", "footer")
        buttons.data_button("✕ CLOSE", f"userset {user_id} close", "footer", style=ButtonStyle.DANGER)

        text = (
            "<b>✦ SELECT UPHOSTER DESTINATIONS</b>\n"
            "<i>Choose one or more services. At least one must remain active.</i>"
        )
        await edit_message(message, text, buttons.build_menu(1))
    elif data[2] == "sesslock":
        await UserSession.forget(user_id)
        await query.answer("Session key purged from memory.", show_alert=True)
        await update_user_settings(query, "advanced")
    elif data[2] == "sesset":
        if query.message.chat.type != ChatType.PRIVATE:
            await query.answer(
                "Open the bot in private chat to set a session.", show_alert=True
            )
            return
        await query.answer()
        await set_user_session(client, query)
    elif data[2] in ["export", "import"]:
        await query.answer()
        buttons = ButtonMaker()
        buttons.data_button("↩ BACK", f"userset {user_id} back", "footer")
        buttons.data_button("✕ CLOSE", f"userset {user_id} close", "footer", style=ButtonStyle.DANGER)
        if data[2] == "export":
            body = (
                "<i>Send a passphrase to lock the file with. "
                "You need the same one to import it again, and nobody can "
                "recover it for you.</i>"
            )
            func = do_export
        else:
            body = (
                "<i>Send the exported file with its passphrase as the caption. "
                "Privileges, uploaded files and login state are never "
                "restored.</i>"
            )
            func = do_import
        await edit_message(
            message,
            f"<b>✦ {data[2].upper()} SETTINGS</b>\n"
            "┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄\n"
            f"{body}\n"
            "└ Time Left  : <i>◷ 60 sec</i>",
            buttons.build_menu(1),
        )
        rfunc = partial(update_user_settings, query, "main")
        pfunc = partial(func, rfunc=rfunc)
        await event_handler(client, query, pfunc, rfunc, document=data[2] == "import")
    elif data[2] == "menu":
        await query.answer()
        await get_menu(data[3], message, user_id)
    elif data[2] == "tog":
        await query.answer()
        update_user_ldata(user_id, data[3], data[4] == "t")
        if data[3] == "STOP_DUPLICATE":
            back_to = "gdrive"
        elif data[3] == "drive_cat_mode":
            back_to = "mirror"
        elif data[3] in ["USER_TOKENS", "USE_DEFAULT_COOKIE", "BOT_PM"]:
            back_to = "general"
        elif data[3] == "GOFILE_AUTO_CREATE_FOLDER":
            back_to = "gofile"
        elif data[3] == "AUTO_FILETOLINK":
            back_to = "advanced"
        elif data[3] == "SEEDR_DELETE_FOLDER":
            back_to = "seedr"
        else:
            back_to = "leech"
        await update_user_settings(query, stype=back_to)
        await database.update_user_data(user_id)
    elif data[2] == "file":
        await query.answer()
        buttons = ButtonMaker()
        text = _clean_setting_markup(user_settings_text[data[3]][2])
        buttons.data_button("✕ Stop", f"userset {user_id} menu {data[3]} stop")
        buttons.data_button("↩ BACK", f"userset {user_id} menu {data[3]}", "footer")
        buttons.data_button("✕ CLOSE", f"userset {user_id} close", "footer", style=ButtonStyle.DANGER)
        prompt_title = data[3].replace("_", " ").title()
        new_message_text = f"<b>✦ SET {prompt_title.upper()}</b>\n<code>{text}"
        await edit_message(message, new_message_text, buttons.build_menu(1))
        rfunc = partial(get_menu, data[3], message, user_id)
        pfunc = partial(add_file, ftype=data[3], rfunc=rfunc)
        await event_handler(
            client,
            query,
            pfunc,
            rfunc,
            photo=data[3] == "THUMBNAIL",
            document=data[3] != "THUMBNAIL",
        )
    elif data[2] in ["set", "addone", "rmone"]:
        await query.answer()
        buttons = ButtonMaker()
        if data[2] == "set":
            text = _clean_setting_markup(user_settings_text[data[3]][2])
            func = set_leech_dumps if data[3] == "LEECH_DUMP" else set_option
        elif data[2] == "addone":
            text = f"Add one or more string key and value to {data[3]}. Example: {{'key 1': 62625261, 'key 2': 'value 2'}}. Timeout: 60 sec"
            func = add_one
        elif data[2] == "rmone":
            text = f"Remove one or more key from {data[3]}. Example: key 1/key2/key 3. Timeout: 60 sec"
            func = remove_one
        buttons.data_button("✕ Stop", f"userset {user_id} menu {data[3]} stop")
        buttons.data_button("↩ BACK", f"userset {user_id} menu {data[3]}", "footer")
        buttons.data_button("✕ CLOSE", f"userset {user_id} close", "footer", style=ButtonStyle.DANGER)
        prompt_title = data[3].replace("_", " ").title()
        prompt_text = (
            f"<b>✦ SET {prompt_title.upper()}</b>\n"
            "┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄\n"
            f"{text}"
        )
        await edit_message(message, prompt_text, buttons.build_menu(1))
        rfunc = partial(get_menu, data[3], message, user_id)
        pfunc = partial(func, option=data[3], rfunc=rfunc)
        await event_handler(client, query, pfunc, rfunc)
    elif data[2] == "remove":
        await query.answer("Removed!", show_alert=True)
        if data[3] in [
            "THUMBNAIL",
            "RCLONE_CONFIG",
            "TOKEN_PICKLE",
            "USER_COOKIE_FILE",
            "TERABOX_COOKIE",
        ]:
            if data[3] == "THUMBNAIL":
                fpath = thumb_path
            elif data[3] == "RCLONE_CONFIG":
                fpath = rclone_conf
            elif data[3] == "USER_COOKIE_FILE":
                fpath = yt_cookie_path
            elif data[3] == "TERABOX_COOKIE":
                fpath = terabox_cookie_path
            else:
                fpath = token_pickle
            if await aiopath.exists(fpath):
                await remove(fpath)
            del user_dict[data[3]]
            await database.update_user_doc(user_id, data[3])
        else:
            if data[3] == "LEECH_DUMP":
                update_user_ldata(user_id, "LEECH_DUMP", {})
                user_data.get(user_id, {}).pop("LDUMP", None)
                update_user_ldata(user_id, "LEECH_DUMP_CHAT", "")
            else:
                update_user_ldata(user_id, data[3], "")
            if data[3] == "MEGA_EMAIL":
                update_user_ldata(user_id, "MEGA_PASSWORD", "")
            elif data[3] == "SEEDR_EMAIL":
                update_user_ldata(user_id, "SEEDR_PASSWORD", "")
            await database.update_user_data(user_id)
            if data[3] == "LEECH_DUMP":
                await database.update_user_doc(user_id, "LDUMP")
        await get_menu(data[3], message, user_id)
    elif data[2] == "reset":
        await query.answer("Reset Done!", show_alert=True)
        user_dict.pop(data[3], None)
        if data[3] == "USER_SESSION":
            await UserSession.forget(user_id)
        if data[3] == "LEECH_DUMP":
            update_user_ldata(user_id, "LEECH_DUMP", {})
            user_data.get(user_id, {}).pop("LDUMP", None)
            update_user_ldata(user_id, "LEECH_DUMP_CHAT", "")
        await database.update_user_data(user_id)
        if data[3] == "LEECH_DUMP":
            await database.update_user_doc(user_id, "LDUMP")
        await get_menu(data[3], message, user_id)
    elif data[2] == "confirm_reset_all":
        await query.answer()
        buttons = ButtonMaker()
        buttons.data_button("✦ YES", f"userset {user_id} do_reset_all yes")
        buttons.data_button("✕ No", f"userset {user_id} do_reset_all no")
        buttons.data_button("✕ CLOSE", f"userset {user_id} close", "footer", style=ButtonStyle.DANGER)
        text = "<i>⚑ Are you sure you want to reset all your user settings?</i>"
        await edit_message(query.message, text, buttons.build_menu(2))
    elif data[2] == "do_reset_all":
        if data[3] == "yes":
            await query.answer("Reset Done!", show_alert=True)
            user_dict = user_data.get(user_id, {})
            for k in list(user_dict.keys()):
                if k not in ("SUDO", "AUTH", "VERIFY_TOKEN", "VERIFY_TIME"):
                    del user_dict[k]
            await UserSession.forget(user_id)
            for fpath in [
                thumb_path,
                rclone_conf,
                token_pickle,
                yt_cookie_path,
                terabox_cookie_path,
            ]:
                if await aiopath.exists(fpath):
                    await remove(fpath)
            await update_user_settings(query)
            await database.update_user_data(user_id)
        else:
            await query.answer("Reset Cancelled.", show_alert=True)
            await update_user_settings(query)
    elif data[2] == "view":
        await query.answer()
        await send_file(message, thumb_path, name)
    elif data[2] in ["gd", "rc", "mega"]:
        await query.answer()
        du = {"rc": "gd", "gd": "mega", "mega": "rc"}.get(data[2], "rc")
        update_user_ldata(user_id, "DEFAULT_UPLOAD", du)
        await update_user_settings(query, stype="general")
        await database.update_user_data(user_id)
    elif data[2] == "back":
        await query.answer()
        stype = data[3] if len(data) == 4 else "main"
        await update_user_settings(query, stype)
    else:
        await query.answer()
        await delete_message(message, message.reply_to_message)


@new_task
async def get_users_settings(_, message):
    msg = ""
    if auth_chats:
        msg += f"AUTHORIZED_CHATS: {auth_chats}\n"
    if sudo_users:
        msg += f"SUDO_USERS: {sudo_users}\n\n"
    if user_data:
        for u, d in user_data.items():
            kmsg = f"\n<b>{u}:</b>\n"
            if vmsg := "".join(
                f"{escape(str(k))}: <code>{_display_value(v)}</code>\n"
                for k, v in d.items()
                if k not in _USERS_DUMP_SKIP
            ):
                msg += kmsg + vmsg
        if not msg:
            await send_message(message, "No users data!")
            return
        msg_ecd = msg.encode()
        if len(msg_ecd) > 4000:
            with BytesIO(msg_ecd) as ofile:
                ofile.name = "users_settings.txt"
                await send_file(message, ofile)
        else:
            await send_message(message, msg)
    else:
        await send_message(message, "No users data!")

