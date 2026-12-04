"""FileToLink extras: argument parsing, link
lifetime checks and merged (continuous) playback timelines.

Kept free of Telegram and web imports so the bot and the web worker share it.
"""

from re import compile as re_compile
from time import time

from .links_utils import is_telegram_link, is_url
from .split_parts import part_key, part_series
from .status_utils import get_raw_time

PLAYABLE = ("video/", "audio/")
_TOKEN_OK = re_compile(r"^[A-Za-z0-9_-]{4,64}$")


def parse_stream_args(parts):
    poster = None
    link = None
    playlist = False
    merge = False
    drop = False
    ttl = 0
    words = []
    urls = []
    want = None
    for part in parts:
        if want == "poster":
            want = None
            if is_telegram_link(part) or is_url(part):
                poster = part
                continue
        elif want == "ttl":
            want = None
            seconds = get_raw_time(part)
            if seconds:
                ttl = seconds
                continue
        if part in ("-t", "-thumb"):
            want = "poster"
            continue
        if part in ("-ttl", "-expire"):
            want = "ttl"
            continue
        if part in ("-pl", "-playlist"):
            playlist = True
            continue
        if part in ("-m", "-merge"):
            merge = True
            continue
        if part in ("-d", "-del", "-delete"):
            drop = True
            continue
        if is_telegram_link(part):
            if link is None:
                link = part
            continue
        if is_url(part):
            urls.append(part)
            continue
        words.append(part)
    return {
        "link": link,
        "poster": poster,
        "playlist": playlist,
        "merge": merge,
        "delete": drop,
        "ttl": ttl,
        "urls": urls,
        "name": " ".join(words).strip(),
    }


def uses_extras(args):
    return bool(
        args["link"]
        or args["poster"]
        or args["playlist"]
        or args["merge"]
        or args["delete"]
        or args["ttl"]
    )


def token_of(value):
    """Return the route or playlist token at the end of a FileToLink URL."""
    if not value:
        return None
    part = value.split("?", 1)[0].split("#", 1)[0].rstrip("/")
    part = part.rsplit("/", 1)[-1]
    if "." in part:
        return None
    return part if _TOKEN_OK.match(part) else None


def link_gone(doc, now=None):
    """Why a link record no longer serves: "deleted", "expired" or None."""
    if not doc:
        return None
    if doc.get("deleted"):
        return "deleted"
    exp = doc.get("exp")
    if exp and int(exp) <= int(now if now is not None else time()):
        return "expired"
    return None


def gone_detail(reason):
    if reason == "deleted":
        return "This link was deleted by the owner."
    return "This link has expired. Ask for a new one in the bot."


def playable(media):
    return (getattr(media, "mime_type", "") or "").startswith(PLAYABLE)


def order_parts(picked, name_of):
    """Sort split parts (name.part001.mkv, ...) by part number.

    Returns (picked, is_split); unrelated or gapped files keep their order.
    """
    names = [name_of(item) for item in picked]
    keys = part_series(names)
    if keys is None:
        return picked, False
    nums = sorted(k[1] for k in keys)
    if nums != list(range(nums[0], nums[0] + len(nums))):
        return picked, False
    ordered = [pair for _k, pair in sorted(zip(keys, picked, strict=True), key=lambda kp: kp[0][1])]
    return ordered, True


def timeline(durs, trims=None):
    """Start offsets of each part on one timeline, and the total runtime."""
    starts = []
    at = 0
    for index, one in enumerate(durs):
        starts.append(at)
        cut = int(trims[index]) if trims and index < len(trims) else 0
        at += max(0, int(one or 0) - max(0, cut))
    return starts, at


def merge_parts(items, durs, trims):
    """Player descriptor for a merged playlist."""
    starts, total = timeline(durs, trims)
    parts = []
    for index, item in enumerate(items):
        dur = int(durs[index]) if index < len(durs) else 0
        trim = int(trims[index]) if index < len(trims) else 0
        parts.append(
            {
                "token": str(item.get("token") or ""),
                "name": str(item.get("name") or "Media"),
                "dur": dur,
                "trim": trim,
                "start": starts[index] if index < len(starts) else 0,
                "span": max(0, dur - trim),
            }
        )
    return parts, total


def merge_title(name):
    found = part_key(name)
    return f"{found[0]}{found[2]}" if found else (name or "")


def merge_blocker(picked, asked, name_of):
    """Why a range cannot play as one continuous video, or None."""
    if len(picked) != asked:
        return (
            "<b>✦ RANGE INCOMPLETE</b>\n"
            f"<i>Only {len(picked)} of {asked} messages carried media, so parts "
            "would be missing from the middle of the video. Use -pl for a "
            "playlist page instead.</i>"
        )
    kinds = set()
    for item in picked:
        media = item[1]
        name = name_of(item)
        mime = (getattr(media, "mime_type", "") or "").lower()
        if not playable(media):
            return (
                "<b>✦ CANNOT PLAY</b>\n"
                f"<i>{name} is {mime or 'unknown'}. Every part must be audio "
                "or video to play as one continuous video.</i>"
            )
        if not (getattr(media, "duration", 0) or 0):
            return (
                "<b>✦ NO DURATION</b>\n"
                f"<i>{name} was sent as a document, so its runtime is unknown and "
                "the parts cannot share one timeline. Use -pl instead.</i>"
            )
        kinds.add(mime.split("/", 1)[0])
    if len(kinds) > 1:
        return (
            "<b>✦ NOT ONE VIDEO</b>\n"
            "<i>The range mixes audio and video files. Use -pl instead.</i>"
        )
    return None
