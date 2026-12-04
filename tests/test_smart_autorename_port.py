"""Smart Auto Rename, TMDb thumbnail, binary split and nested extraction ports."""

from os import path as ospath
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.core.config_manager import Config
from bot.helper import common
from bot.helper.ext_utils import smart_autorename_providers as providers
from bot.helper.ext_utils import tmdb_utils
from bot.helper.ext_utils.bot_utils import arg_parser
from bot.helper.ext_utils.smart_autorename import (
    SmartFilenameBuilder,
    SmartMediaMetadata,
    SmartMediaType,
    parse_smart_filename,
    smart_caption_context,
    split_media_filename,
)
from bot.helper.ext_utils.split_parts import part_key, part_series, split_trims


@pytest.mark.parametrize(
    ("name", "media_type", "title", "season", "start", "end"),
    [
        ("The.Matrix.1999.1080p.BluRay.x264-GRP.mkv", SmartMediaType.MOVIE, "The Matrix", None, None, None),
        ("Breaking.Bad.S01E02.720p.WEB-DL.mkv", SmartMediaType.SINGLE_EPISODE, "Breaking Bad", 1, 2, None),
        ("Show.Name.S02E01-E04.1080p.mkv", SmartMediaType.EPISODE_RANGE, "Show Name", 2, 1, 4),
        ("Show.Name.S03.Complete.1080p.WEB-DL.mkv", SmartMediaType.SEASON_PACK, "Show Name", 3, None, None),
    ],
)
def test_filename_classification(name, media_type, title, season, start, end):
    ctx = parse_smart_filename(name)
    assert ctx.media_type == media_type
    assert ctx.title == title
    assert ctx.season == season
    assert ctx.episode_start == start
    assert ctx.episode_end == end


def test_movie_year_and_renderers():
    name = "The.Matrix.1999.1080p.BluRay.x264-GRP.mkv"
    ctx = parse_smart_filename(name)
    assert ctx.year == "1999"
    builder = SmartFilenameBuilder()
    snapshot = builder.build_snapshot(name, ctx, None, SmartMediaMetadata())
    assert builder.render_v1(snapshot) == "The.Matrix.1999.1080p.BluRay.x264.mkv"
    assert builder.render_v2(snapshot) == "The.Matrix.1999.1080p.BluRay.x264.mkv"
    season = parse_smart_filename("Show.Name.S03.Complete.1080p.WEB-DL.mkv")
    snap = builder.build_snapshot("x.mkv", season, None, SmartMediaMetadata())
    assert builder.render_v2(snap).startswith("Show.Name.S03")


def test_split_media_filename_handles_both_split_styles():
    assert split_media_filename("Movie.2020.mkv.001") == ("Movie.2020", ".mkv", ".001")
    assert split_media_filename("Movie.2020.part002.mkv") == ("Movie.2020", ".mkv", ".part002.mkv")
    assert split_media_filename("Movie.2020.mkv") == ("Movie.2020", ".mkv", "")


def test_caption_context_inherits_parent_metadata_for_binary_parts():
    details = {
        "orig_filenames": {"M (2020).mkv": "Movie.2020.1080p.mkv"},
        "smart_metadata": {"M (2020).mkv": {"smartcaption": "M (2020) 1080p.mkv", "year": "2020"}},
    }
    ctx = smart_caption_context(details, "M (2020).mkv.002", True)
    assert ctx["display_orig"] == "Movie.2020.1080p.mkv"
    assert ctx["smart_meta"]["year"] == "2020"
    assert ctx["smartcaption"] == "M (2020) 1080p.mkv.002"


def test_caption_context_without_smart_rename_keeps_file_name():
    ctx = smart_caption_context({}, "notes.txt", False)
    assert ctx["smartcaption"] == "notes.txt"
    assert ctx["smart_meta"] == {}


def test_part_naming_helpers():
    assert part_key("Movie.part001.mkv") == ("Movie", 1, ".mkv")
    assert part_key("Movie.mkv.001") is None
    names = ["Movie.part001.mkv", "Movie.part002.mkv", "Movie.part004.mkv"]
    assert [k[1] for k in part_series(names)] == [1, 2, 4]
    assert split_trims(names) == [0, 3, 0]
    assert part_series(["Movie.part001.mkv"]) is None
    assert part_series(["A.part001.mkv", "B.part002.mkv"]) is None
    assert part_series(["A.part001.mkv", "A.part001.mkv"]) is None
    assert split_trims(["A.part002.mkv", "A.part001.mkv"]) is None


def test_parse_media_id_override():
    imdb = providers.parse_media_id_override("https://www.imdb.com/title/tt11912196/")
    assert imdb["imdb_id"] == "tt11912196"
    assert imdb["url"] == "https://www.imdb.com/title/tt11912196/"
    tmdb = providers.parse_media_id_override("https://www.themoviedb.org/tv/12345")
    assert (tmdb["tmdb_id"], tmdb["media_kind"]) == ("12345", "tv")
    assert providers.parse_media_id_override("hello") is None
    assert providers.parse_media_id_override("") is None


def test_ssar_and_id_flags_parse():
    args = {"link": "", "-ssar": False, "-id": "", "-n": ""}
    arg_parser(["-id", "tt0133093", "https://example.com/a.mkv", "-ssar"], args)
    assert args["-ssar"] is True
    assert args["-id"] == "tt0133093"
    assert args["link"] == "https://example.com/a.mkv"


class _Resp:
    def __init__(self, data, status=200):
        self._data = data
        self.status_code = status

    def json(self):
        return self._data


class _Client:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    async def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        for suffix, data in self.routes.items():
            if url.endswith(suffix):
                return _Resp(data)
        return _Resp({}, 404)


@pytest.mark.asyncio
async def test_tmdb_provider_parses_search_results(monkeypatch):
    client = _Client(
        {
            "/search/movie": {
                "results": [
                    {"id": 1, "title": "The Matrix Reloaded", "release_date": "2003-05-15"},
                    {"id": 603, "title": "The Matrix", "release_date": "1999-03-30"},
                ]
            }
        }
    )
    monkeypatch.setattr(providers, "get_client", AsyncMock(return_value=client))
    monkeypatch.setattr(Config, "TMDB_ACCESS_TOKEN", "k" * 32)
    meta = await providers.TMDbProvider().find_title("The Matrix", "1999", "movie")
    assert (meta.title, meta.year, meta.provider_id) == ("The Matrix", "1999", "603")
    assert client.calls[0][1]["params"]["api_key"] == "k" * 32


@pytest.mark.asyncio
async def test_tmdb_provider_is_skipped_without_token(monkeypatch):
    client = _Client({})
    monkeypatch.setattr(providers, "get_client", AsyncMock(return_value=client))
    monkeypatch.setattr(Config, "TMDB_ACCESS_TOKEN", "")
    assert await providers.TMDbProvider().find_title("The Matrix") is None
    assert client.calls == []


@pytest.mark.asyncio
async def test_kitsu_provider_exact_match(monkeypatch):
    client = _Client(
        {
            "/anime": {
                "data": [
                    {"id": "11", "attributes": {"canonicalTitle": "Naruto", "startDate": "2002-10-03"}}
                ]
            }
        }
    )
    monkeypatch.setattr(providers, "get_client", AsyncMock(return_value=client))
    meta = await providers.KitsuProvider().find_title("naruto", media_type="single_episode")
    assert (meta.title, meta.year, meta.provider, meta.series_title) == (
        "Naruto",
        "2002",
        "kitsu",
        "Naruto",
    )


def test_clean_poster_title():
    assert tmdb_utils.clean_poster_title("www.site.com - The.Matrix.1999.1080p.mkv") == (
        "The Matrix",
        "1999",
    )
    assert tmdb_utils.clean_poster_title("Breaking.Bad.S01E02.720p.mkv")[0] == "Breaking Bad"


@pytest.mark.asyncio
async def test_tmdb_poster_link_prefers_backdrop_for_media(monkeypatch):
    client = _Client(
        {
            "/search/multi": {"results": [{"id": 603, "media_type": "movie", "release_date": "1999-03-30"}]},
            "/movie/603/images": {
                "backdrops": [{"iso_639_1": None, "file_path": "/b.jpg"}],
                "posters": [{"iso_639_1": "en", "file_path": "/p.jpg"}],
            },
        }
    )
    monkeypatch.setattr(tmdb_utils, "get_client", AsyncMock(return_value=client))
    monkeypatch.setattr(Config, "TMDB_ACCESS_TOKEN", "k" * 32)
    assert await tmdb_utils.get_tmdb_poster_link("The Matrix", "1999") == f"{tmdb_utils.TMDB_IMAGE_URL}/b.jpg"
    assert await tmdb_utils.get_tmdb_poster_link("The Matrix", "1999", as_doc=True) == f"{tmdb_utils.TMDB_IMAGE_URL}/p.jpg"


class _FakeSevenZ:
    """Writes the configured children of an archive into the destination."""

    children = {}
    calls = []

    def __init__(self, listener):
        pass

    async def extract(self, f_path, dest, pswd):
        type(self).calls.append(ospath.basename(f_path))
        made = type(self).children.get(ospath.basename(f_path))
        if made is None:
            return 2
        import os

        os.makedirs(dest, exist_ok=True)
        for child in made(ospath.basename(f_path)):
            with open(ospath.join(dest, child), "w") as handle:
                handle.write("x")
        return 0


def _extract_listener(task_dir, is_file=True):
    return SimpleNamespace(
        extract=True,
        is_file=is_file,
        up_dir="",
        dir=str(task_dir),
        name="task",
        mid=987654,
        message=None,
        is_cancelled=False,
        proceed_count=0,
        subname="",
        on_download_error=AsyncMock(),
    )


@pytest.fixture
def fake_extract(monkeypatch):
    _FakeSevenZ.calls = []
    monkeypatch.setattr(common, "SevenZ", _FakeSevenZ)
    monkeypatch.setattr(common, "SevenZStatus", lambda *args: None)

    async def run_inline(func, *args, **kwargs):
        return func(*args, **kwargs)

    monkeypatch.setattr(common, "sync_to_async", run_inline)
    sent = AsyncMock()
    monkeypatch.setattr(common, "send_message", sent)
    yield sent
    common.task_dict.pop(987654, None)


@pytest.mark.asyncio
async def test_nested_archives_are_extracted_in_one_task(tmp_path, fake_extract):
    _FakeSevenZ.children = {
        "outer.rar": lambda _n: ["inner.zip"],
        "inner.zip": lambda _n: ["movie.mkv"],
    }
    (tmp_path / "outer.rar").write_text("x")
    listener = _extract_listener(tmp_path)
    result = await common.TaskConfig.proceed_extract(listener, str(tmp_path / "outer.rar"), "gid")
    assert result == str(tmp_path / "outer")
    assert sorted(p.name for p in (tmp_path / "outer").iterdir()) == ["movie.mkv"]
    assert not (tmp_path / "outer.rar").exists()
    assert _FakeSevenZ.calls == ["outer.rar", "inner.zip"]


@pytest.mark.asyncio
async def test_endless_nested_archive_is_capped(tmp_path, fake_extract):
    def deeper(name):
        return [f"n{int(name[1:-4]) + 1}.zip"]

    _FakeSevenZ.children = {f"n{i}.zip": deeper for i in range(50)}
    (tmp_path / "n0.zip").write_text("x")
    listener = _extract_listener(tmp_path)
    await common.TaskConfig.proceed_extract(listener, str(tmp_path / "n0.zip"), "gid")
    assert len(_FakeSevenZ.calls) == common.MAX_EXTRACT_PASSES


@pytest.mark.asyncio
async def test_failed_nested_archive_is_kept_and_not_retried(tmp_path, fake_extract):
    _FakeSevenZ.children = {"outer.zip": lambda _n: ["broken.zip", "a.mkv"]}
    (tmp_path / "outer.zip").write_text("x")
    listener = _extract_listener(tmp_path)
    result = await common.TaskConfig.proceed_extract(listener, str(tmp_path / "outer.zip"), "gid")
    assert result == str(tmp_path / "outer")
    assert (tmp_path / "outer" / "broken.zip").exists()
    assert _FakeSevenZ.calls == ["outer.zip", "broken.zip"]
    fake_extract.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_outer_archive_still_uploads_original(tmp_path, fake_extract):
    _FakeSevenZ.children = {}
    (tmp_path / "bad.zip").write_text("x")
    listener = _extract_listener(tmp_path)
    result = await common.TaskConfig.proceed_extract(listener, str(tmp_path / "bad.zip"), "gid")
    assert result == str(tmp_path / "bad.zip")
    assert (tmp_path / "bad.zip").exists()
    assert _FakeSevenZ.calls == ["bad.zip"]
