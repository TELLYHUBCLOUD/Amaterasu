"""Pure-logic tests for the Jackett search and rclone library ports.

Functions are extracted with ``ast`` so the bot package (Telegram clients,
config loading) is never imported; no network or rclone is used.
"""

import ast
import re
import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta
from html import escape
from pathlib import Path

from rapidfuzz import fuzz

ROOT = Path(__file__).parents[1]


def _load(relative, names, namespace):
    source = (ROOT / relative).read_text(encoding="utf-8")
    nodes = [
        node
        for node in ast.parse(source).body
        if (isinstance(node, ast.FunctionDef) and node.name in names)
        or (
            isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id in names for t in node.targets)
        )
    ]
    exec(compile(ast.Module(nodes, type_ignores=[]), relative, "exec"), namespace)
    return namespace


rc = _load(
    "bot/modules/rc_search.py",
    {
        "RESULTS_PER_PAGE",
        "parse_size",
        "format_size",
        "normalize",
        "highlight_match",
        "match_file",
        "parse_date_filter",
        "parse_search_args",
        "_mod_time",
        "apply_filters",
        "is_valid_query",
        "page_bounds",
    },
    {
        "re": re,
        "datetime": datetime,
        "timedelta": timedelta,
        "UTC": UTC,
        "Path": Path,
        "escape": escape,
        "fuzz": fuzz,
    },
)

js = _load(
    "bot/modules/search.py",
    {
        "JACKETT_PAGE_SIZE",
        "_TORZNAB_NS",
        "parse_season_info",
        "_result_entry",
        "jackett_api_url",
        "parse_torznab",
        "jackett_total_pages",
        "_distinct_seasons",
    },
    {"re": re, "ET": ET, "get_readable_file_size": lambda size: f"{size}B"},
)


# ---------------- rclone library ---------------- #
def test_parse_size_units_and_invalid():
    assert rc["parse_size"]("1GB") == 1024**3
    assert rc["parse_size"]("500 mb") == 500 * 1024**2
    assert rc["parse_size"]("1.5KB") == 1536
    assert rc["parse_size"]("10") is None
    assert rc["parse_size"]("1.2.3GB") is None


def test_parse_date_filter_is_timezone_aware():
    now = datetime.now(UTC)
    week = rc["parse_date_filter"]("1w")
    assert week.tzinfo is not None
    assert abs((now - week) - timedelta(days=7)) < timedelta(seconds=5)
    assert abs((now - rc["parse_date_filter"]("2m")) - timedelta(days=60)) < timedelta(seconds=5)
    assert rc["parse_date_filter"]("7x") is None


def test_parse_search_args_extracts_filters():
    query, ftype, mn, mx, date = rc["parse_search_args"](
        ["the", "movie", "--type", ".MKV", "--min", "1GB", "--max", "10GB", "--date", "7d"]
    )
    assert query == "the movie"
    assert ftype == "mkv"
    assert (mn, mx) == (1024**3, 10 * 1024**3)
    assert date is not None
    # A dangling flag stays part of the query.
    assert rc["parse_search_args"](["x", "--type"])[0] == "x --type"


def test_match_file_substring_and_strict_fuzzy():
    assert rc["match_file"]("the.office", "The Office S01E01.mkv")
    assert rc["match_file"]("ofice", "office")
    assert not rc["match_file"]("forza", "formant samples.zip")


def test_apply_filters_type_size_and_date():
    recent = (datetime.now(UTC) - timedelta(days=1)).isoformat().replace("+00:00", "Z")
    old = "2001-01-01T00:00:00.123456789Z"
    files = [
        {"Name": "Movie.2020.mkv", "Size": 2 * 1024**3, "ModTime": recent},
        {"Name": "Movie.2019.mkv", "Size": 2 * 1024**3, "ModTime": old},
        {"Name": "Movie.sample.mkv", "Size": 10 * 1024**2, "ModTime": recent},
        {"Name": "Movie.zip", "Size": 2 * 1024**3, "ModTime": recent},
        {"Name": "Movie", "IsDir": True, "Size": -1, "ModTime": recent},
    ]
    names = lambda result: [f["Name"] for f in result]  # noqa: E731
    assert len(rc["apply_filters"](files, "movie")) == 5
    assert names(rc["apply_filters"](files, "movie", file_type="mkv", min_size=1024**3)) == [
        "Movie.2020.mkv",
        "Movie.2019.mkv",
    ]
    assert names(
        rc["apply_filters"](files, "", file_type="mkv", date_filter=rc["parse_date_filter"]("7d"))
    ) == ["Movie.2020.mkv", "Movie.sample.mkv"]
    # Directories ignore size limits.
    assert "Movie" in names(rc["apply_filters"](files, "movie", max_size=1))


def test_highlight_escapes_html_and_bolds_matches():
    assert rc["highlight_match"]("A<b>&Office.mkv", "office") == "A&lt;b&gt;&amp;<b>Office</b>.mkv"
    assert rc["highlight_match"]("x<y", "") == "x&lt;y"


def test_is_valid_query():
    assert rc["is_valid_query"]("movie")
    assert not rc["is_valid_query"]("  ")
    assert not rc["is_valid_query"]("*?")


def test_pagination_bounds():
    assert rc["RESULTS_PER_PAGE"] == 4
    assert rc["page_bounds"](10, 0) == (0, 4, 3)
    assert rc["page_bounds"](10, 2) == (8, 10, 3)
    assert rc["page_bounds"](10, 9) == (8, 10, 3)
    assert rc["page_bounds"](0, 0) == (0, 0, 1)


def test_format_size():
    assert rc["format_size"](0) == "-1.00B"
    assert rc["format_size"](1536) == "1.50KB"


# ---------------- Jackett ---------------- #
TORZNAB = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:torznab="http://torznab.com/schemas/2015/feed">
<channel>
  <item><title>Show.S01.1080p</title><size>100</size><link>http://x/1.torrent</link>
    <torznab:attr name="seeders" value="5"/></item>
  <item><title>Show.S02E03.720p</title><size>50</size><link>http://x/2.torrent</link>
    <torznab:attr name="seeders" value="40"/>
    <torznab:attr name="magneturl" value="magnet:?xt=urn:btih:abc&amp;dn=x"/></item>
  <item><title>No Link</title><size>1</size></item>
  <item><title>Movie.2020</title><size>bad</size><link>http://x/3.torrent</link>
    <torznab:attr name="seeders" value="n/a"/></item>
</channel></rss>"""


def test_parse_torznab_prefers_magnet_and_sorts_by_seeders():
    results = js["parse_torznab"](TORZNAB, 10)
    assert [r["title"] for r in results] == ["Show.S02E03.720p", "Show.S01.1080p", "Movie.2020"]
    assert results[0]["url"] == "magnet:?xt=urn:btih:abc&dn=x"
    assert results[1]["url"] == "http://x/1.torrent"
    # Glued SxxEyy episode tags are not detected as a season.
    assert results[0]["season"] is None
    assert (results[1]["season"], results[1]["is_pack"]) == (1, True)
    assert results[2]["size"] == 0 and results[2]["seeders"] == 0
    assert len(js["parse_torznab"](TORZNAB, 1)) == 1


def test_parse_torznab_without_channel():
    assert js["parse_torznab"]("<rss/>", 10) == []


def test_jackett_api_url_variants():
    url = js["jackett_api_url"]
    assert url("http://h:9117/") == "http://h:9117/api/v2.0/indexers/all/results/torznab/api"
    assert url("http://h:9696") == "http://h:9696/api/v1/indexer/all/torznab/api"
    assert url("http://h/torznab/all") == "http://h/torznab/all"


def test_season_detection_and_distinct_seasons():
    season = js["parse_season_info"]
    assert season("Show Complete Series 1080p") == (True, None, True)
    assert season("Show.Season 3.1080p") == (True, 3, True)
    assert season("Movie.2020.1080p") == (False, None, False)
    results = [{"season": 2, "t": "a"}, {"season": 1}, {"season": 2, "t": "b"}, {"season": None}]
    seasons = js["_distinct_seasons"](results)
    assert sorted(seasons) == [1, 2] and seasons[2]["t"] == "a"
    assert js["jackett_total_pages"]([0] * 17) == 3
    assert js["jackett_total_pages"]([]) == 1
