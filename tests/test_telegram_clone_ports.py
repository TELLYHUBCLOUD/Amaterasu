import asyncio
from types import SimpleNamespace

import pytest

from bot.helper.ext_utils.auto_leech_helper import extract_media_links, is_direct_media_url
from bot.helper.ext_utils.filter_utils import MessageFilter, compile_pattern
from bot.helper.ext_utils.task_manager import check_blacklisted_keywords
from bot.helper.ext_utils.telegram_destinations import resolve_clone_destinations
from bot.helper.mirror_leech_utils.telegram_utils.clone import (
    FilteredStream,
    UnitStream,
    group_runs,
    restricted_runs,
)
from bot.helper.telegram_helper.message_utils import TgLink


def msg(mid, *, group=None, document=None, video=None, caption=None, text=None):
    return SimpleNamespace(
        id=mid,
        media_group_id=group,
        document=document,
        video=video,
        audio=None,
        photo=None,
        animation=None,
        voice=None,
        video_note=None,
        caption=caption,
        text=text,
        empty=False,
        service=None,
    )


def doc(name, size=10):
    return SimpleNamespace(file_name=name, file_size=size)


def test_message_filter_content_type_extension_and_regex():
    film = msg(1, video=doc("Show.S01E01.1080p.mkv"), caption="sample cut")
    paper = msg(2, document=doc("notes.pdf"))
    chat = msg(3, text="hello")

    assert MessageFilter().keep(film) and MessageFilter().keep(chat)
    assert MessageFilter("doc").verdict(film) == "type"
    assert MessageFilter("med").verdict(paper) == "type"
    assert MessageFilter(exts=".MKV srt").verdict(film) == "ext"
    assert MessageFilter(patterns={"mn": "[S01 -e 1080p]"}).verdict(film) == "name"
    assert MessageFilter(patterns={"mn": r"S01E\d+"}).keep(film)
    assert MessageFilter(patterns={"xn": "1080P"}).verdict(film) == "name"
    assert MessageFilter(patterns={"xc": "sample"}).verdict(film) == "caption"
    # A message without a file name never matches an include pattern.
    assert not MessageFilter(patterns={"mn": "x"}).keep(chat)
    assert MessageFilter().verdict(None) == "empty"
    assert not MessageFilter().active and MessageFilter("med").active


def test_message_filter_rejects_bad_input():
    with pytest.raises(ValueError):
        MessageFilter("video")
    with pytest.raises(ValueError):
        compile_pattern("(", "-mn")
    with pytest.raises(ValueError):
        compile_pattern("a" * 501, "-mn")
    assert compile_pattern("[]", "-mn") is None


def test_group_runs_keeps_albums_together_and_restricted_runs_ranges():
    units = group_runs([msg(1), msg(2, group="a"), msg(3, group="a"), msg(4, group="b"), msg(5)])
    assert [[m.id for m in unit] for unit in units] == [[1], [2, 3], [4], [5]]
    runs, total = restricted_runs([9, 3, 4, 5, 7, 4, 12], cap=2)
    assert runs == [(3, 5), (7, 7)]
    assert total == 4
    assert restricted_runs([]) == ([], 0)


class _Client:
    def __init__(self, albums):
        self.albums = albums

    async def get_media_group(self, _chat, mid):
        return self.albums[mid]


async def _batches(*batches):
    for batch in batches:
        yield batch


def _collect(stream):
    async def run():
        return [[m.id for m in unit] async for unit in stream.units()]

    return asyncio.run(run())


def test_unit_stream_carries_albums_across_fetch_batches_and_filters():
    a1, a2, a3 = (msg(i, group="g", video=doc(f"{i}.mp4")) for i in (2, 3, 4))
    first, last = msg(1, document=doc("a.mkv")), msg(5, document=doc("b.srt"))
    client = _Client({2: [a1, a2, a3]})
    raw = UnitStream(client, -100, _batches([first, a1, a2], [a3, last]))
    assert _collect(raw) == [[1], [2, 3, 4], [5]]
    assert raw.fetched == 5

    raw = UnitStream(client, -100, _batches([first, a1, a2], [a3, last]))
    filtered = FilteredStream(raw, MessageFilter(exts="srt").keep)
    assert _collect(filtered) == [[1], [2, 3, 4]]
    assert filtered.dropped == 1


def test_unit_stream_splits_an_incomplete_edge_album():
    a1, a2 = msg(1, group="g"), msg(2, group="g")
    # Telegram reports three album items, only two are inside the range.
    client = _Client({1: [a1, a2, msg(0, group="g")]})
    raw = UnitStream(client, -100, _batches([a1, a2]))
    assert _collect(raw) == [[1], [2]]


def test_telegram_link_parsing_ranges_topics_and_private_links():
    link = TgLink.parse("https://t.me/c/1234567/120-100")
    assert (link.chat, link.start_id, link.end_id, link.count) == (-1001234567, 100, 120, 21)
    assert list(link.ids(cap=3)) == [100, 101, 102]
    topic = TgLink.parse("https://t.me/somechannel/7/55")
    assert (topic.chat, topic.thread_id, topic.start_id) == ("somechannel", 7, 55)
    private = TgLink.parse("tg://openmessage?user_id=42&message_id=5-6")
    assert private.private and private.chat == 42 and private.count == 2
    assert TgLink.parse("https://example.com/c/1/2") is None


def test_clone_destinations_resolve_names_raw_targets_and_fallbacks():
    dumps = [("Movies HD", -1001, None), ("Series", -1002, 9)]
    assert resolve_clone_destinations("movies hd", dumps) == [(-1001, None)]
    assert resolve_clone_destinations("Series, -1003|4", dumps) == [(-1002, 9), (-1003, 4)]
    assert resolve_clone_destinations("Series -1003|4 @chan pm", dumps, user_id=7) == [
        (-1002, 9),
        (-1003, 4),
        ("@chan", None),
        (7, None),
    ]
    assert resolve_clone_destinations("all", dumps) == [(-1001, None), (-1002, 9)]
    assert resolve_clone_destinations("Series -1002|9", dumps) == [(-1002, 9)]
    assert resolve_clone_destinations("", dumps, {"A": -1005}) == [(-1005, None)]
    assert resolve_clone_destinations("", dumps, "", "-1006|2") == [(-1006, 2)]
    with pytest.raises(ValueError, match="No clone destination"):
        resolve_clone_destinations("", dumps)
    with pytest.raises(ValueError, match="Unknown clone destination"):
        resolve_clone_destinations("Nope", dumps)


def test_blacklisted_keywords_match_whole_tokens_in_names_and_links():
    listener = SimpleNamespace(blacklisted_keywords=["hdcam", "cam"], name="", link="")
    check = lambda value: asyncio.run(check_blacklisted_keywords(listener, value))  # noqa: E731
    assert check("Movie.2024.HDCAM.x264.mkv") == (True, "hdcam")
    assert check("https://x.example/Movie%20CAM%20rip.mp4") == (True, "cam")
    assert check("Camera.Obscura.2024.mkv") == (False, None)
    listener.blacklisted_keywords = []
    assert check("Movie.HDCAM.mkv") == (False, None)


def test_auto_leech_extracts_only_direct_media_links():
    text = (
        "see https://cdn.example/a.mkv, https://cdn.example/page.html "
        "https://s3.example/obj?response-content-disposition=attachment%3B%20filename%3Dclip.mp4 "
        "https://cdn.example/a.mkv magnet:?xt=urn:btih:abc https://f.example/pack.zip"
    )
    assert extract_media_links(text) == [
        "https://cdn.example/a.mkv",
        "https://s3.example/obj?response-content-disposition=attachment%3B%20filename%3Dclip.mp4",
    ]
    assert extract_media_links(text, custom_patterns=("zip",))[-1] == "https://f.example/pack.zip"
    assert extract_media_links(text, max_links=1) == ["https://cdn.example/a.mkv"]
    assert is_direct_media_url("https://dl.example/x", ("dl.example",))
    assert not is_direct_media_url("magnet:?xt=urn:btih:abc.mkv")


def test_clone_flags_parse_multi_destinations_regex_and_forward_switch():
    from bot.helper.ext_utils.bot_utils import arg_parser

    args = {
        "link": "", "-i": 0, "-b": False, "-n": "", "-up": "", "-ud": "", "-ct": "",
        "-ex": "", "-mn": "", "-xn": "", "-mc": "", "-xc": "", "-fwd": False,
    }
    arg_parser(
        "https://t.me/c/1/2-5 -ud A -100123 -ct med -mn [S01 -e 720p] -fwd".split(),
        args,
    )
    assert args["link"] == "https://t.me/c/1/2-5"
    assert args["-ud"] == "A -100123"
    assert args["-ct"] == "med"
    assert args["-mn"] == "[S01 -e 720p]"
    assert args["-fwd"] is True


def test_relay_copies_drops_dead_chats_and_records_protected_messages():
    from pyrogram.errors import ChatWriteForbidden

    from bot.helper.mirror_leech_utils.telegram_utils.clone import TelegramClone

    chat = SimpleNamespace(id=-100777, username="src")
    sent = []

    class Client:
        async def copy_message(self, chat_id, from_chat_id, message_id, **_kwargs):
            if chat_id == -2:
                raise ChatWriteForbidden()
            sent.append((chat_id, message_id))
            return SimpleNamespace(id=900 + message_id, chat=SimpleNamespace(id=chat_id, username="dst"))

    class Stream:
        async def units(self):
            for mid in (1, 2, 3):
                one = msg(mid, document=doc(f"{mid}.mkv", 5))
                one.chat = chat
                one.has_protected_content = mid == 2
                yield [one]

    listener = SimpleNamespace(
        is_cancelled=False, size=0, subname="", subsize=0, proceed_count=0, name="x"
    )
    worker = TelegramClone(listener, Client(), Stream(), [(-1, None), (-2, None)], 3)
    assert asyncio.run(worker.relay()) == 2
    assert sent == [(-1, 1), (-1, 3)]
    assert worker.restricted == [2]
    assert worker.dead_dests == [(-2, "ChatWriteForbidden")]
    assert worker.first_link == "https://t.me/dst/901"
    assert listener.proceed_count == 3 and worker.processed_bytes == 10
