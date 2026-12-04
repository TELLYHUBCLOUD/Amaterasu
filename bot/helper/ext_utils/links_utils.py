from re import match as re_match
from base64 import urlsafe_b64decode, urlsafe_b64encode
from urllib.parse import urlparse


def is_magnet(url: str):
    return bool(
        re_match(
            r"^magnet:\?.*xt=urn:(btih|btmh):([a-zA-Z0-9]{32,40}|[a-z2-7]{32}).*", url
        )
    )


def extract_info_hash(magnet: str):
    """Phase 1 port P2 — extract the 40-char hex info hash from a magnet URI.

    Returns the lowercase hex hash string, or None if no btih hash is found.
    Used by the Real-Debrid cached-magnet check to query RD's
    /torrents/instantAvailability/{hash} endpoint.

    Handles both v1 (btih:HEX) and v2 (btmh:HEX) magnet formats.
    """
    if not magnet or not isinstance(magnet, str):
        return None
    from re import search
    # btih: followed by 40 hex chars (v1) — most common
    m = search(r"btih:([a-fA-F0-9]{40})", magnet)
    if m:
        return m.group(1).lower()
    # btih: followed by 32 base32 chars (v1 alternate)
    m = search(r"btih:([A-Z2-7]{32})", magnet)
    if m:
        # Decode base32 to hex
        import base64
        try:
            decoded = base64.b32decode(m.group(1))
            return decoded.hex().lower()
        except Exception:
            return None
    return None


def is_url(url: str):
    return bool(
        re_match(
            r"^(?!\/)(rtmps?:\/\/|mms:\/\/|rtsp:\/\/|https?:\/\/|ftp:\/\/)?([^\/:]+:[^\/@]+@)?(www\.)?(?=[^\/:\s]+\.[^\/:\s]+)([^\/:\s]+\.[^\/:\s]+)(:\d+)?(\/[^#\s]*[\s\S]*)?(\?[^#\s]*)?(#.*)?$",
            url,
        )
    )


def is_gdrive_link(url: str):
    return "drive.google.com" in url or "drive.usercontent.google.com" in url


def is_telegram_link(url: str):
    return url.startswith(("https://t.me/", "tg://openmessage?user_id="))


def is_mega_link(url: str):
    return urlparse(url).netloc.lower().removeprefix("www.") in (
        "mega.nz",
        "mega.co.nz",
    )


_TERABOX_DOMAINS = (
    "terabox.com",
    "terabox.app",
    "teraboxapp.com",
    "1024terabox.com",
    "1024tera.com",
    "freeterabox.com",
    "nephobox.com",
    "4funbox.com",
    "mirrobox.com",
    "momerybox.com",
    "teraboxlink.com",
    "teraboxshare.com",
    "terabox.club",
    "terasharelink.com",
    "terafileshare.com",
    "gibibox.com",
    "goaibox.com",
    "dubox.com",
)


def is_terabox_link(url: str):
    if not isinstance(url, str) or not url:
        return False
    host = (urlparse(url).hostname or "").lower().rstrip(".")
    return any(host == domain or host.endswith(f".{domain}") for domain in _TERABOX_DOMAINS)


def is_pixeldrain_link(url: str):
    return "pixeldrain.com" in url


def is_mega_folder_link(link: str) -> bool:
    if not link:
        return False
    return "/folder/" in link or "#F!" in link


def get_mega_subfolder_handle(link: str) -> str | None:
    if not link:
        return None
    parts = link.split("/folder/")
    if len(parts) >= 3:
        return parts[-1].split("#")[0].split("/")[0].split("?")[0]
    parts = link.split("#F!")
    if len(parts) >= 3:
        return parts[-1].split("!")[0].split("/")[0].split("?")[0]
    return None


def get_mega_link_type(url):
    return "folder" if "folder" in url or "/#F!" in url else "file"


def is_share_link(url: str):
    """Detect drive share-link intermediary pages.

    These sites wrap a Google Drive link behind ads + countdowns + JS
    redirects. Each family needs a dedicated scraper (or the generic
    sharer_scraper fallback) to extract the underlying GDrive URL.

    Recognized families (Phase 1 port P4 expanded the list):
      - gdtot (any *.gdtot.* domain — requires subdomain)
      - filepress, filebee, appdrive, gdflix (bare domain only;
        www./sub. NOT matched — preserved from v1.6.3 for backward compat)
      - drivelinks, hubdrive, katdrive, kolop, sharerpp (Phase 1 port P4:
        newly recognized, same bare-domain pattern, route to sharer_scraper)
    """
    if not url or not isinstance(url, str):
        return False
    return bool(
        re_match(
            r"https?:\/\/.+\.gdtot\.\S+"
            r"|https?:\/\/(filepress|filebee|appdrive|gdflix)\.\S+"
            r"|https?:\/\/(drivelinks|hubdrive|katdrive|kolop|sharerpp)\.\S+",
            url,
        )
    )


def is_rclone_path(path: str):
    return bool(
        re_match(
            r"^(mrcc:)?(?!(magnet:|mtp:|sa:|tp:))(?![- ])[a-zA-Z0-9_\. -]+(?<! ):(?!.*\/\/).*$|^rcl$",
            path,
        )
    )


def is_gdrive_id(id_: str):
    return bool(
        re_match(
            r"^(tp:|sa:|mtp:)?(?:[a-zA-Z0-9-_]{33}|[a-zA-Z0-9_-]{19})$|^gdl$|^(tp:|mtp:)?root$",
            id_,
        )
    )


def encode_slink(string):
    return (urlsafe_b64encode(string.encode("ascii")).decode("ascii")).strip("=")


def decode_slink(b64_str):
    return urlsafe_b64decode(
        (b64_str.strip("=") + "=" * (-len(b64_str.strip("=")) % 4)).encode("ascii")
    ).decode("ascii")


def get_magnet_from_torrent(file_path_or_bytes):
    import hashlib
    from urllib.parse import quote

    if isinstance(file_path_or_bytes, str):
        with open(file_path_or_bytes, "rb") as f:
            data = f.read()
    else:
        data = file_path_or_bytes

    if not data or not data.startswith(b"d"):
        raise ValueError(
            "Invalid torrent file: content does not start with a bencoded dictionary"
        )

    def decode(data, idx=0):
        if data[idx : idx + 1] == b"i":
            idx += 1
            end = data.index(b"e", idx)
            return int(data[idx:end]), end + 1
        elif data[idx : idx + 1] == b"l":
            idx += 1
            res = []
            while data[idx : idx + 1] != b"e":
                val, idx = decode(data, idx)
                res.append(val)
            return res, idx + 1
        elif data[idx : idx + 1] == b"d":
            idx += 1
            res = {}
            while data[idx : idx + 1] != b"e":
                key, idx = decode(data, idx)
                val, idx = decode(data, idx)
                res[key] = val
            return res, idx + 1
        elif data[idx : idx + 1].isdigit():
            colon = data.index(b":", idx)
            length = int(data[idx:colon])
            start = colon + 1
            return data[start : start + length], start + length
        raise ValueError("Invalid bencode data")

    def encode(obj):
        if isinstance(obj, int):
            return b"i" + str(obj).encode() + b"e"
        elif isinstance(obj, bytes):
            return str(len(obj)).encode() + b":" + obj
        elif isinstance(obj, list):
            return b"l" + b"".join(encode(x) for x in obj) + b"e"
        elif isinstance(obj, dict):
            return (
                b"d"
                + b"".join(encode(k) + encode(obj[k]) for k in sorted(obj.keys()))
                + b"e"
            )
        raise ValueError("Cannot encode type")

    parsed, _ = decode(data)
    info_bytes = encode(parsed[b"info"])
    info_hash = hashlib.sha1(info_bytes, usedforsecurity=False).hexdigest()
    name = parsed.get(b"info", {}).get(b"name", b"").decode("utf-8", "ignore")
    magnet = f"magnet:?xt=urn:btih:{info_hash}"
    if name:
        magnet += f"&dn={quote(name)}"
    try:
        if b"announce" in parsed and isinstance(parsed[b"announce"], (bytes, str)):
            ann = parsed[b"announce"]
            ann = ann.decode("utf-8", "ignore") if isinstance(ann, bytes) else ann
            if ann:
                magnet += f"&tr={quote(ann)}"
        if b"announce-list" in parsed and isinstance(parsed[b"announce-list"], list):
            for sub in parsed[b"announce-list"]:
                if isinstance(sub, list):
                    for tr in sub:
                        if isinstance(tr, (bytes, str)):
                            tr_str = (
                                tr.decode("utf-8", "ignore")
                                if isinstance(tr, bytes)
                                else tr
                            )
                            if tr_str and f"&tr={quote(tr_str)}" not in magnet:
                                magnet += f"&tr={quote(tr_str)}"
    except Exception:  # noqa: S110 - trackers are optional in a magnet
        pass
    return magnet


async def get_magnet_from_url(url: str):
    from niquests import AsyncSession

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept": "*/*",
    }
    async with AsyncSession(timeout=30) as session:
        resp = await session.get(url, headers=headers)
        if resp.status_code != 200:
            raise ValueError(f"Failed to fetch torrent URL (HTTP {resp.status_code})")
        return get_magnet_from_torrent(resp.content)
