import re
from contextlib import suppress
from dataclasses import dataclass
from difflib import SequenceMatcher
from logging import getLogger
from urllib.parse import quote

from bot.core.config_manager import Config

from .bot_utils import sync_to_async
from .http_client import get_client

LOGGER = getLogger(__name__)


_STOPWORDS = {
    "is",
    "the",
    "a",
    "an",
    "of",
    "and",
    "in",
    "on",
    "at",
    "by",
    "to",
    "for",
    "with",
    "or",
}


def _normalize_title(text: str) -> str:
    norm = re.sub(r"([a-z])([A-Z])", r"\1 \2", text)
    norm = re.sub(r"[^\w\s]", "", norm.lower()).strip()
    return re.sub(r"\s+", " ", norm)


def _extract_main_title(text: str) -> str:
    head = re.split(r"\s*:\s*|\s+[-–—]\s+", text.strip(), maxsplit=1)[0]
    return _normalize_title(head)


_SEQ_WORD_MAP = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "i": 1,
    "ii": 2,
    "iii": 3,
    "iv": 4,
    "v": 5,
    "vi": 6,
    "vii": 7,
    "viii": 8,
    "ix": 9,
    "x": 10,
}

_PART_SEQ_RE = re.compile(
    r"(?i)\b(?:part|vol(?:ume)?|chapter|book)\s+(\d{1,2}|one|two|three|four|five|six|seven|eight|nine|ten|i{1,3}|iv|vi{0,3}|ix|x)\b"
)
_TRAIL_NUM_SEQ_RE = re.compile(r"\s(\d{1,2})\s*$")
_TRAIL_ROMAN_SEQ_RE = re.compile(r"(?i)\s(ii|iii|iv|vi|vii|viii|ix)\s*$|\s+(I)\s*$")
_PART_ONE_TAIL_RE = re.compile(r"(?i)(?:\s*[:\-–—]\s*|\s+)part\s+(?:one|1|i)\s*$")


def _extract_sequel_num(text: str) -> int | None:
    """Extract small sequel/part number (1..15) if explicitly present."""
    if m := _PART_SEQ_RE.search(text):
        tok = m.group(1).lower()
        val = int(tok) if tok.isdigit() else _SEQ_WORD_MAP.get(tok)
        if val and 1 <= val <= 15:
            return val
    if m := _TRAIL_NUM_SEQ_RE.search(text.strip()):
        val = int(m.group(1))
        if 1 <= val <= 15:
            return val
    if m := _TRAIL_ROMAN_SEQ_RE.search(text.strip()):
        tok = (m.group(1) or m.group(2) or "").lower()
        return _SEQ_WORD_MAP.get(tok)
    return None


def _strip_part_one_tail(text: str) -> str | None:
    stripped = _PART_ONE_TAIL_RE.sub("", text.strip()).strip(" :-–—")
    if stripped and stripped != text.strip():
        return stripped
    return None


def title_match_score(
    query: str,
    res_title: str,
    year: str | None = None,
    res_year: str | None = None,
    min_ratio: float = 0.55,
    strict_year: bool = False,
) -> tuple[int, int, float]:
    """Score candidate title similarity: higher tuple means a stronger match."""
    if not query or not res_title:
        return (0, 0, 0.0)

    q_norm = _normalize_title(query)
    r_norm = _normalize_title(res_title)

    if not q_norm or not r_norm:
        return (0, 0, 0.0)

    q_seq = _extract_sequel_num(query)
    r_seq = _extract_sequel_num(res_title)
    if q_seq is not None and r_seq is not None and q_seq != r_seq:
        return (0, 0, 0.0)

    year_bonus = 0
    if year and res_year:
        q_y_str = str(year)[:4]
        r_y_str = str(res_year)[:4]
        if q_y_str.isdigit() and r_y_str.isdigit():
            diff = abs(int(q_y_str) - int(r_y_str))
            if strict_year and diff > 1:
                return (0, 0, 0.0)
            year_bonus = 2 if diff == 0 else (1 if diff == 1 else 0)

    if q_norm == r_norm:
        return (4, year_bonus, 1.0)

    r_main = _extract_main_title(res_title)
    seq_ratio = SequenceMatcher(None, q_norm, r_norm).ratio()
    if r_main and q_norm == r_main:
        return (3, year_bonus, seq_ratio)

    if q_base_raw := _strip_part_one_tail(query):
        q_base_norm = _normalize_title(q_base_raw)
        if q_base_norm and q_base_norm == r_norm:
            return (2, year_bonus, seq_ratio)

    q_words = [w for w in q_norm.split() if w not in _STOPWORDS] or q_norm.split()
    r_words = [w for w in r_norm.split() if w not in _STOPWORDS] or r_norm.split()

    q_set = set(q_words)
    r_set = set(r_words)

    if not q_set or not r_set:
        return (0, 0, 0.0)

    intersection = q_set & r_set
    overlap_q = len(intersection) / len(q_set)
    overlap_r = len(intersection) / len(r_set)

    if len(q_norm) >= 3 and r_norm.startswith(f"{q_norm} ") and overlap_q == 1.0:
        return (2, year_bonus, seq_ratio)

    if seq_ratio >= min_ratio or (overlap_q >= 0.5 and overlap_r >= 0.5):
        return (1, year_bonus, seq_ratio)

    return (0, 0, 0.0)


def is_title_similar(query: str, res_title: str, min_ratio: float = 0.55) -> bool:
    return title_match_score(query, res_title, min_ratio=min_ratio)[0] > 0


_IMDB_ID_RE = re.compile(r"(?i)\b(tt\d{5,10})\b")
_TMDB_URL_RE = re.compile(r"(?i)(?:themoviedb\.org/|tmdb:)(?:(movie|tv)/)?(\d+)")
_TMDB_KIND_ID_RE = re.compile(r"(?i)^(movie|tv)[/:](\d+)$")


def parse_media_id_override(raw_id: str | None) -> dict | None:
    """Parse an IMDb/TMDb ID or URL into normalized override info."""
    if not raw_id:
        return None
    text = str(raw_id).strip()
    if not text:
        return None

    if m_imdb := _IMDB_ID_RE.search(text):
        imdb_id = f"tt{m_imdb.group(1)[2:]}"
        imdb_url = f"https://www.imdb.com/title/{imdb_id}/"
        return {
            "provider": "imdb",
            "imdb_id": imdb_id,
            "imdb_url": imdb_url,
            "tmdb_id": None,
            "tmdb_url": None,
            "media_kind": None,
            "label": "IMDB",
            "url": imdb_url,
        }

    m_tmdb = _TMDB_URL_RE.search(text) or _TMDB_KIND_ID_RE.match(text)
    if m_tmdb:
        kind = m_tmdb.group(1).lower() if m_tmdb.group(1) else None
        tmdb_id = m_tmdb.group(2)
        url_kind = kind or "movie"
        tmdb_url = f"https://www.themoviedb.org/{url_kind}/{tmdb_id}"
        return {
            "provider": "tmdb",
            "imdb_id": None,
            "imdb_url": None,
            "tmdb_id": tmdb_id,
            "tmdb_url": tmdb_url,
            "media_kind": kind,
            "label": "TMDB",
            "url": tmdb_url,
        }

    return None


def _select_best_candidate(
    query: str,
    items: list,
    get_title,
    get_year=None,
    year: str | None = None,
    strict_year: bool = False,
):
    """Pick the highest-scoring candidate matching query, breaking early on exact hit."""
    best_item = None
    best_score = (0, 0, 0.0)
    for item in items:
        cand_title = get_title(item)
        if not cand_title:
            continue
        cand_year = get_year(item) if get_year else None
        score = title_match_score(
            query,
            cand_title,
            year=year,
            res_year=cand_year,
            strict_year=strict_year,
        )
        if score[0] > 0 and score > best_score:
            best_score = score
            best_item = item
            if score[0] == 4 and (not year or score[1] == 2):
                break
    return best_item


@dataclass
class CanonicalMetadata:
    title: str | None = None
    year: str | None = None
    series_title: str | None = None
    episode_title: str | None = None
    provider: str | None = None
    provider_id: str | None = None
    ott: str | None = None
    season: int | None = None
    episode: int | None = None


class KitsuProvider:
    KITSU_BASE = "https://kitsu.io/api/edge"

    async def _request(self, path: str, params: dict | None = None):
        try:
            client = await get_client()
            headers = {
                "Accept": "application/vnd.api+json",
                "Content-Type": "application/vnd.api+json",
            }
            resp = await client.get(
                timeout=10, url=f"{self.KITSU_BASE}{path}", params=params, headers=headers
            )
            if resp.status_code != 200:
                return None
            return resp.json()
        except Exception as exc:
            LOGGER.warning(f"Kitsu request failed: {exc}")
            return None

    async def find_title(
        self,
        title: str,
        year: str | None = None,
        media_type: str | None = None,
    ) -> CanonicalMetadata | None:
        params = {"filter[text]": title, "page[limit]": "5"}
        data = await self._request("/anime", params)
        if not data or "data" not in data or not data["data"]:
            return None

        best_match = None
        for item in data["data"]:
            attrs = item.get("attributes", {})
            titles = attrs.get("titles", {})
            canonical = (
                attrs.get("canonicalTitle")
                or titles.get("en")
                or titles.get("en_jp")
                or titles.get("ja_jp")
            )

            if not canonical:
                continue

            q_clean = title.strip().lower()
            c_clean = canonical.strip().lower()
            if q_clean == c_clean:
                start_date = attrs.get("startDate") or ""
                disp_year = start_date[:4] if len(start_date) >= 4 else year
                item_id = str(item.get("id"))
                return CanonicalMetadata(
                    title=canonical,
                    year=disp_year,
                    series_title=canonical
                    if media_type in ("single_episode", "episode_range", "season_pack")
                    else None,
                    provider="kitsu",
                    provider_id=item_id,
                )

            if not best_match and is_title_similar(title, canonical):
                start_date = attrs.get("startDate") or ""
                disp_year = start_date[:4] if len(start_date) >= 4 else year
                item_id = str(item.get("id"))
                best_match = CanonicalMetadata(
                    title=canonical,
                    year=disp_year,
                    series_title=canonical
                    if media_type in ("single_episode", "episode_range", "season_pack")
                    else None,
                    provider="kitsu",
                    provider_id=item_id,
                )

        return best_match

    async def find_episode(
        self,
        series_title: str,
        season: int,
        episode: int,
        year: str | None = None,
    ) -> CanonicalMetadata | None:
        anime_meta = await self.find_title(series_title, year=year, media_type="single_episode")
        if not anime_meta or not anime_meta.provider_id:
            return None

        anime_id = anime_meta.provider_id
        ep_data = await self._request(
            f"/anime/{anime_id}/episodes",
            params={"filter[number]": str(episode)},
        )

        ep_title = None
        if ep_data and ep_data.get("data"):
            ep_attrs = ep_data["data"][0].get("attributes", {})
            ep_titles = ep_attrs.get("titles", {})
            candidate = (
                ep_attrs.get("canonicalTitle")
                or ep_titles.get("en_us")
                or ep_titles.get("en")
                or ep_titles.get("en_jp")
            )
            if candidate and not re.match(r"(?i)^episode\s*\d+$", candidate.strip()):
                ep_title = candidate

        return CanonicalMetadata(
            series_title=anime_meta.series_title,
            year=anime_meta.year,
            episode_title=ep_title,
            provider="kitsu",
            provider_id=anime_id,
        )


class CinemetaProvider:
    CINEMETA_BASE = "https://v3-cinemeta.strem.io"

    async def _request(self, path: str):
        try:
            client = await get_client()
            resp = await client.get(timeout=10, url=f"{self.CINEMETA_BASE}{path}")
            if resp.status_code != 200:
                return None
            return resp.json()
        except Exception as exc:
            LOGGER.warning(f"Cinemeta request failed: {exc}")
            return None

    async def find_title(
        self,
        title: str,
        year: str | None = None,
        media_type: str | None = None,
    ) -> CanonicalMetadata | None:
        stype = "movie" if media_type == "movie" else "series"
        q_encoded = quote(title.strip())
        data = await self._request(f"/catalog/{stype}/top/search={q_encoded}.json")
        if not data or "metas" not in data or not data["metas"]:
            return None

        def _cinemeta_year(it):
            val = it.get("releaseInfo") or it.get("year")
            return str(val)[:4] if val else None

        best_item = _select_best_candidate(
            title,
            data["metas"],
            lambda it: it.get("name"),
            _cinemeta_year,
            year=year,
            strict_year=(media_type == "movie"),
        )
        if not best_item and (base_q := _strip_part_one_tail(title)):
            fallback_data = await self._request(f"/catalog/{stype}/top/search={quote(base_q)}.json")
            if fallback_data and fallback_data.get("metas"):
                best_item = _select_best_candidate(
                    title,
                    fallback_data["metas"],
                    lambda it: it.get("name"),
                    _cinemeta_year,
                    year=year,
                    strict_year=(media_type == "movie"),
                )
        if best_item:
            item_name = best_item.get("name")
            item_year = _cinemeta_year(best_item) or year
            return CanonicalMetadata(
                title=item_name,
                year=item_year,
                series_title=item_name
                if media_type in ("single_episode", "episode_range", "season_pack")
                else None,
                provider="cinemeta",
                provider_id=best_item.get("id"),
            )

        return None

    async def find_episode(
        self,
        series_title: str,
        season: int,
        episode: int,
        year: str | None = None,
    ) -> CanonicalMetadata | None:
        meta = await self.find_title(series_title, year=year, media_type="single_episode")
        if not meta or not meta.provider_id:
            return None

        detail = await self._request(f"/meta/series/{meta.provider_id}.json")
        ep_title = None
        mapped_season = None
        mapped_ep = None

        if detail and "meta" in detail:
            videos = detail["meta"].get("videos", [])
            for vid in videos:
                if vid.get("season") == season and vid.get("episode") == episode:
                    candidate = vid.get("title") or vid.get("name")
                    if candidate and not re.match(r"(?i)^episode\s*\d+$", candidate.strip()):
                        ep_title = candidate
                    mapped_season = vid.get("season")
                    mapped_ep = vid.get("episode")
                    break

            if not ep_title and episode > 20:
                for idx, vid in enumerate(videos):
                    if vid.get("number") == episode or (idx + 1) == episode:
                        candidate = vid.get("title") or vid.get("name")
                        if candidate and not re.match(r"(?i)^episode\s*\d+$", candidate.strip()):
                            ep_title = candidate
                        mapped_season = vid.get("season")
                        mapped_ep = vid.get("episode")
                        break

        return CanonicalMetadata(
            series_title=meta.series_title,
            year=meta.year,
            episode_title=ep_title,
            season=mapped_season,
            episode=mapped_ep,
            provider="cinemeta",
            provider_id=meta.provider_id,
        )

    async def get_by_imdb_id(
        self,
        imdb_id: str,
        media_type: str | None = None,
        season: int | None = None,
        episode: int | None = None,
    ) -> CanonicalMetadata | None:
        is_series = season is not None or media_type in (
            "single_episode",
            "episode_range",
            "season_pack",
        )
        types_to_try = ["series", "movie"] if is_series else ["movie", "series"]

        for stype in types_to_try:
            detail = await self._request(f"/meta/{stype}/{imdb_id}.json")
            meta = detail.get("meta") if detail else None
            if not meta or not meta.get("name"):
                continue

            name = meta["name"]
            rel_info = meta.get("releaseInfo") or meta.get("year")
            disp_year = str(rel_info)[:4] if rel_info else None
            ep_title = None
            mapped_season = None
            mapped_ep = None

            if stype == "series" and season is not None and episode is not None:
                videos = meta.get("videos", [])
                for vid in videos:
                    if vid.get("season") == season and vid.get("episode") == episode:
                        candidate = vid.get("title") or vid.get("name")
                        if candidate and not re.match(r"(?i)^episode\s*\d+$", candidate.strip()):
                            ep_title = candidate
                        mapped_season = vid.get("season")
                        mapped_ep = vid.get("episode")
                        break

                if not ep_title and episode > 20:
                    for idx, vid in enumerate(videos):
                        if vid.get("number") == episode or (idx + 1) == episode:
                            candidate = vid.get("title") or vid.get("name")
                            if candidate and not re.match(
                                r"(?i)^episode\s*\d+$", candidate.strip()
                            ):
                                ep_title = candidate
                            mapped_season = vid.get("season")
                            mapped_ep = vid.get("episode")
                            break

            return CanonicalMetadata(
                title=name,
                year=disp_year,
                series_title=name if stype == "series" else None,
                episode_title=ep_title,
                season=mapped_season,
                episode=mapped_ep,
                provider="cinemeta",
                provider_id=imdb_id,
            )

        return None


class TVDBProvider:
    """Uses Cinemeta TVDB catalogue and lookup endpoints as TVDB proxy."""

    async def find_title(
        self,
        title: str,
        year: str | None = None,
        media_type: str | None = None,
    ) -> CanonicalMetadata | None:
        cinemeta = CinemetaProvider()
        res = await cinemeta.find_title(title, year=year, media_type=media_type)
        if res:
            res.provider = "tvdb"
        return res

    async def find_episode(
        self,
        series_title: str,
        season: int,
        episode: int,
        year: str | None = None,
    ) -> CanonicalMetadata | None:
        cinemeta = CinemetaProvider()
        res = await cinemeta.find_episode(series_title, season=season, episode=episode, year=year)
        if res:
            res.provider = "tvdb"
        return res


class IMDbProvider:
    async def find_title(
        self,
        title: str,
        year: str | None = None,
        media_type: str | None = None,
    ) -> CanonicalMetadata | None:
        def lookup():
            try:
                from imdbio import get_movie, search_title
            except ImportError:
                return None

            clean_q = title.strip().lower()
            if not clean_q:
                return None

            res = search_title(clean_q)
            results = getattr(res, "titles", []) or []
            if not results:
                return None

            if year:
                matched_year = [
                    item for item in results if str(getattr(item, "year", "") or "") == str(year)
                ]
                if matched_year:
                    results = matched_year

            if media_type == "movie":
                preferred = [item for item in results if getattr(item, "kind", None) == "movie"]
            elif media_type in ("single_episode", "episode_range", "season_pack"):
                preferred = [
                    item
                    for item in results
                    if getattr(item, "kind", None) in ("tvSeries", "tvMiniSeries", "tvShow")
                ]
            else:
                preferred = [
                    item
                    for item in results
                    if getattr(item, "kind", None) in ("movie", "tvSeries", "tvMiniSeries")
                ]

            targets = preferred or results
            target = _select_best_candidate(
                title,
                targets,
                lambda it: getattr(it, "title", None),
                lambda it: str(getattr(it, "year", "") or "") or None,
                year=year,
                strict_year=(media_type == "movie"),
            )

            if not target:
                return None

            item_id = getattr(target, "id", None)
            if not item_id:
                return None

            m = get_movie(item_id)
            if not m:
                return None

            disp_title = getattr(m, "title", None) or getattr(target, "title", None)
            if not disp_title or not is_title_similar(title, disp_title):
                return None

            disp_year = str(getattr(m, "year", None) or getattr(target, "year", None) or "") or None

            return CanonicalMetadata(
                title=disp_title,
                year=disp_year,
                series_title=disp_title
                if media_type in ("single_episode", "episode_range", "season_pack")
                else None,
                provider="imdb",
                provider_id=f"tt{item_id}",
            )

        try:
            return await sync_to_async(lookup)
        except Exception as exc:
            LOGGER.warning(f"IMDb Smart Rename lookup failed: {exc}")
            return None

    async def find_episode(
        self,
        series_title: str,
        season: int,
        episode: int,
        year: str | None = None,
    ) -> CanonicalMetadata | None:
        def lookup():
            try:
                from imdbio import get_movie, search_title
            except ImportError:
                return None

            clean_q = series_title.strip().lower()
            if not clean_q:
                return None

            res = search_title(clean_q)
            results = getattr(res, "titles", []) or []
            if not results:
                return None

            if year:
                matched_year = [
                    item for item in results if str(getattr(item, "year", "") or "") == str(year)
                ]
                if matched_year:
                    results = matched_year

            series_matches = [
                item
                for item in results
                if getattr(item, "kind", None) in ("tvSeries", "tvMiniSeries", "tvShow")
            ] or results

            target = _select_best_candidate(
                series_title,
                series_matches,
                lambda it: getattr(it, "title", None),
                lambda it: str(getattr(it, "year", "") or "") or None,
                year=year,
            )

            if not target:
                return None

            series_id = getattr(target, "id", None)
            if not series_id:
                return None

            s_obj = get_movie(series_id)
            series_disp = getattr(s_obj, "title", None) if s_obj else getattr(target, "title", None)

            if not series_disp or not is_title_similar(series_title, series_disp):
                return None

            ep_title = None
            if s_obj and hasattr(s_obj, "episodes"):
                with suppress(Exception):
                    episodes_data = getattr(s_obj, "episodes", None)
                    if episodes_data:
                        se_eps = episodes_data.get(season, {})
                        ep_obj = se_eps.get(episode)
                        if ep_obj:
                            ep_title = getattr(ep_obj, "title", None)

            return CanonicalMetadata(
                series_title=series_disp,
                episode_title=ep_title,
                provider="imdb",
                provider_id=f"tt{series_id}",
            )

        try:
            return await sync_to_async(lookup)
        except Exception as exc:
            LOGGER.warning(f"IMDb episode lookup failed: {exc}")
            return None

    async def get_by_imdb_id(
        self,
        imdb_id: str,
        media_type: str | None = None,
        season: int | None = None,
        episode: int | None = None,
    ) -> CanonicalMetadata | None:
        def lookup():
            try:
                from imdbio import get_movie
            except ImportError:
                return None

            numeric_id = imdb_id[2:] if imdb_id.lower().startswith("tt") else imdb_id
            m = get_movie(numeric_id)
            if not m:
                return None

            disp_title = getattr(m, "title", None)
            if not disp_title:
                return None
            disp_year = str(getattr(m, "year", None) or "") or None
            is_series = (
                season is not None
                or media_type in ("single_episode", "episode_range", "season_pack")
                or (hasattr(m, "is_series") and m.is_series())
            )
            ep_title = None
            if is_series and season is not None and episode is not None and hasattr(m, "episodes"):
                with suppress(Exception):
                    episodes_data = getattr(m, "episodes", None)
                    if episodes_data:
                        ep_obj = episodes_data.get(season, {}).get(episode)
                        if ep_obj:
                            ep_title = getattr(ep_obj, "title", None)

            return CanonicalMetadata(
                title=disp_title,
                year=disp_year,
                series_title=disp_title if is_series else None,
                episode_title=ep_title,
                provider="imdb",
                provider_id=imdb_id,
            )

        try:
            return await sync_to_async(lookup)
        except Exception as exc:
            LOGGER.warning(f"IMDb direct ID lookup failed for {imdb_id}: {exc}")
            return None


TMDB_API_BASE = "https://api.themoviedb.org/3"


class TMDbProvider:
    async def _request(self, path: str, params: dict | None = None):
        token = str(Config.TMDB_ACCESS_TOKEN or "").strip()
        if not token:
            return None

        params = dict(params or {})
        headers = {"accept": "application/json"}

        if len(token) < 50:
            params["api_key"] = token
        else:
            headers["Authorization"] = f"Bearer {token}"

        try:
            client = await get_client()
            resp = await client.get(
                timeout=15,
                url=f"{TMDB_API_BASE}{path}",
                params=params,
                headers=headers,
            )
            if resp.status_code != 200:
                return None
            return resp.json()
        except Exception as exc:
            LOGGER.warning(f"TMDb Smart Rename request failed: {exc}")
            return None

    async def find_title(
        self,
        title: str,
        year: str | None = None,
        media_type: str | None = None,
    ) -> CanonicalMetadata | None:
        if not str(Config.TMDB_ACCESS_TOKEN or "").strip():
            return None

        endpoint = (
            "/search/movie"
            if media_type == "movie"
            else "/search/tv"
            if media_type in ("single_episode", "episode_range", "season_pack")
            else "/search/multi"
        )
        params = {"query": title, "include_adult": "false", "language": "en-US"}
        if year and media_type == "movie":
            params["year"] = str(year)
        elif year and media_type != "movie":
            params["first_air_date_year"] = str(year)

        def _tmdb_title(r):
            return (
                r.get("title") or r.get("name") or r.get("original_title") or r.get("original_name")
            )

        def _tmdb_year(r):
            rel = r.get("release_date") or r.get("first_air_date") or ""
            return rel[:4] if len(rel) >= 4 else None

        item = None
        queries_to_try = [title]
        if base_q := _strip_part_one_tail(title):
            queries_to_try.append(base_q)

        for q in queries_to_try:
            data = await self._request(endpoint, dict(params, query=q))
            results = [
                r
                for r in (data.get("results", []) if data else [])
                if r.get("media_type") != "person"
            ]
            if results:
                item = _select_best_candidate(
                    title,
                    results,
                    _tmdb_title,
                    _tmdb_year,
                    year=year,
                    strict_year=(media_type == "movie"),
                )
                if item:
                    break

        if not item:
            return None

        disp_title = (
            item.get("title")
            or item.get("name")
            or item.get("original_title")
            or item.get("original_name")
        )
        rel_date = item.get("release_date") or item.get("first_air_date") or ""
        disp_year = rel_date[:4] if len(rel_date) >= 4 else None

        networks = None
        if item.get("media_type") == "tv" or media_type in (
            "single_episode",
            "episode_range",
            "season_pack",
        ):
            tv_details = await self._request(f"/tv/{item['id']}")
            if tv_details and tv_details.get("networks"):
                nets = [n.get("name") for n in tv_details.get("networks", []) if n.get("name")]
                if nets:
                    networks = nets[0]

        return CanonicalMetadata(
            title=disp_title,
            year=disp_year,
            series_title=disp_title
            if media_type in ("single_episode", "episode_range", "season_pack")
            else None,
            provider="tmdb",
            provider_id=str(item.get("id")),
            ott=networks,
        )

    async def find_episode(
        self,
        series_title: str,
        season: int,
        episode: int,
        year: str | None = None,
    ) -> CanonicalMetadata | None:
        if not str(Config.TMDB_ACCESS_TOKEN or "").strip():
            return None

        params = {"query": series_title, "include_adult": "false", "language": "en-US"}
        if year:
            params["first_air_date_year"] = str(year)

        search_data = await self._request("/search/tv", params)
        if not search_data or not search_data.get("results"):
            return None

        def _tmdb_tv_year(r):
            rel = r.get("first_air_date") or ""
            return rel[:4] if len(rel) >= 4 else None

        tv_item = _select_best_candidate(
            series_title,
            search_data["results"],
            lambda r: r.get("name") or r.get("original_name"),
            _tmdb_tv_year,
            year=year,
        )

        if not tv_item:
            return None

        tv_id = tv_item["id"]
        series_disp = tv_item.get("name") or tv_item.get("original_name")

        ep_data = await self._request(f"/tv/{tv_id}/season/{season}/episode/{episode}")
        ep_title = None
        if ep_data and ep_data.get("name"):
            ep_title = ep_data.get("name")

        return CanonicalMetadata(
            series_title=series_disp,
            episode_title=ep_title,
            provider="tmdb",
            provider_id=str(tv_id),
        )

    async def get_external_imdb_id(
        self,
        tmdb_id: str,
        media_kind: str | None = None,
        prefer_tv: bool = False,
    ) -> tuple[str | None, str | None]:
        """Resolve TMDb external IMDb ID when TMDB_ACCESS_TOKEN is configured."""
        if not str(Config.TMDB_ACCESS_TOKEN or "").strip():
            return media_kind, None

        kinds = (
            [media_kind]
            if media_kind in ("movie", "tv")
            else (["tv", "movie"] if prefer_tv else ["movie", "tv"])
        )
        for kind in kinds:
            ext_data = await self._request(f"/{kind}/{tmdb_id}/external_ids")
            if ext_data and isinstance(ext_data, dict):
                imdb_val = str(ext_data.get("imdb_id") or "").strip()
                if imdb_val.startswith("tt"):
                    return kind, imdb_val
                if ext_data.get("id") is not None:
                    return kind, None
        return media_kind, None

    async def get_by_id(
        self,
        tmdb_id: str,
        media_kind: str | None = None,
        media_type: str | None = None,
        season: int | None = None,
        episode: int | None = None,
    ) -> CanonicalMetadata | None:
        if not str(Config.TMDB_ACCESS_TOKEN or "").strip():
            return None

        prefer_tv = season is not None or media_type in (
            "single_episode",
            "episode_range",
            "season_pack",
        )
        kinds = (
            [media_kind]
            if media_kind in ("movie", "tv")
            else (["tv", "movie"] if prefer_tv else ["movie", "tv"])
        )

        for kind in kinds:
            data = await self._request(f"/{kind}/{tmdb_id}", {"language": "en-US"})
            if not data or not isinstance(data, dict):
                continue

            disp_title = (
                data.get("name")
                or data.get("title")
                or data.get("original_name")
                or data.get("original_title")
            )
            if not disp_title:
                continue

            rel = data.get("first_air_date") or data.get("release_date") or ""
            disp_year = rel[:4] if len(rel) >= 4 else None
            networks = None
            if kind == "tv" and data.get("networks"):
                nets = [n.get("name") for n in data["networks"] if n.get("name")]
                if nets:
                    networks = nets[0]

            ep_title = None
            if kind == "tv" and season is not None and episode is not None:
                ep_data = await self._request(
                    f"/tv/{tmdb_id}/season/{season}/episode/{episode}",
                    {"language": "en-US"},
                )
                if ep_data and ep_data.get("name"):
                    ep_title = ep_data.get("name")

            return CanonicalMetadata(
                title=disp_title,
                year=disp_year,
                series_title=disp_title if kind == "tv" else None,
                episode_title=ep_title,
                provider="tmdb",
                provider_id=str(tmdb_id),
                ott=networks,
            )

        return None

    async def find_by_imdb_id(
        self,
        imdb_id: str,
        media_type: str | None = None,
        season: int | None = None,
        episode: int | None = None,
    ) -> CanonicalMetadata | None:
        if not str(Config.TMDB_ACCESS_TOKEN or "").strip():
            return None

        data = await self._request(
            f"/find/{imdb_id}",
            {"external_source": "imdb_id", "language": "en-US"},
        )
        if not data or not isinstance(data, dict):
            return None

        prefer_tv = season is not None or media_type in (
            "single_episode",
            "episode_range",
            "season_pack",
        )
        tv_results = data.get("tv_results") or []
        movie_results = data.get("movie_results") or []

        if prefer_tv and tv_results:
            return await self.get_by_id(
                str(tv_results[0]["id"]),
                media_kind="tv",
                media_type=media_type,
                season=season,
                episode=episode,
            )
        if not prefer_tv and movie_results:
            return await self.get_by_id(
                str(movie_results[0]["id"]),
                media_kind="movie",
                media_type=media_type,
            )
        if tv_results:
            return await self.get_by_id(
                str(tv_results[0]["id"]),
                media_kind="tv",
                media_type=media_type,
                season=season,
                episode=episode,
            )
        if movie_results:
            return await self.get_by_id(
                str(movie_results[0]["id"]),
                media_kind="movie",
                media_type=media_type,
            )
        return None


class CanonicalMetadataResolver:
    def __init__(self):
        self.kitsu = KitsuProvider()
        self.tvdb = TVDBProvider()
        self.tmdb = TMDbProvider()
        self.imdb = IMDbProvider()
        self.cinemeta = CinemetaProvider()
        self.cache: dict[tuple, CanonicalMetadata] = {}

    def _get_provider_chain(self, media_type: str | None, is_anime: bool = False) -> list:
        has_tmdb = bool(str(Config.TMDB_ACCESS_TOKEN or "").strip())

        if is_anime:
            # 🇯🇵 Anime: Kitsu > TVDB > TMDB (if token) > IMDb > Cinemeta
            chain = [self.kitsu, self.tvdb]
            if has_tmdb:
                chain.append(self.tmdb)
            chain.extend([self.imdb, self.cinemeta])
            return chain

        if media_type == "movie":
            # 🎬 Movies: TMDB (if token) > IMDb > Cinemeta
            chain = []
            if has_tmdb:
                chain.append(self.tmdb)
            chain.extend([self.imdb, self.cinemeta])
            return chain

        # 📺 Series: TVDB > TMDB (if token) > IMDb > Cinemeta
        chain = [self.tvdb]
        if has_tmdb:
            chain.append(self.tmdb)
        chain.extend([self.imdb, self.cinemeta])
        return chain

    async def resolve_title(
        self,
        title: str,
        year: str | None = None,
        media_type: str | None = None,
        is_anime: bool = False,
    ) -> CanonicalMetadata | None:
        cache_key = (
            title.strip().lower(),
            str(year or ""),
            str(media_type or ""),
            bool(is_anime),
            "title",
        )
        if cache_key in self.cache:
            return self.cache[cache_key]

        providers = self._get_provider_chain(media_type, is_anime)
        res = None
        best_score = (0, 0, 0.0)
        for provider in providers:
            cand = await provider.find_title(title, year, media_type)
            if cand and cand.title:
                score = title_match_score(
                    title,
                    cand.title,
                    year=year,
                    res_year=cand.year,
                    strict_year=(media_type == "movie"),
                )
                if not res or score > best_score:
                    res = cand
                    best_score = score
                    if score[0] >= 3 and (not year or score[1] == 2):
                        break

        if res:
            if len(self.cache) > 200:
                self.cache.clear()
            self.cache[cache_key] = res
        return res

    async def resolve_episode(
        self,
        series_title: str,
        season: int,
        episode: int,
        year: str | None = None,
        is_anime: bool = False,
    ) -> CanonicalMetadata | None:
        cache_key = (
            series_title.strip().lower(),
            season,
            episode,
            str(year or ""),
            bool(is_anime),
            "episode",
        )
        if cache_key in self.cache:
            return self.cache[cache_key]

        providers = self._get_provider_chain("single_episode", is_anime)
        res = None
        best_score = (0, 0, 0.0)
        for provider in providers:
            cand = await provider.find_episode(series_title, season, episode, year)
            if not cand or not cand.series_title:
                continue

            cand_score = title_match_score(
                series_title, cand.series_title, year=year, res_year=cand.year
            )
            if not res:
                res = cand
                best_score = cand_score
            else:
                if cand_score > best_score and (cand.episode_title or not res.episode_title):
                    res = cand
                    best_score = cand_score
                elif (
                    cand.episode_title
                    and not res.episode_title
                    and is_title_similar(res.series_title, cand.series_title)
                ):
                    res.episode_title = cand.episode_title
                    if (
                        cand.season is not None
                        and cand.episode is not None
                        and (res.season is None or res.episode is None)
                    ):
                        res.season = cand.season
                        res.episode = cand.episode

            if (
                res.episode_title
                and res.season is not None
                and res.episode is not None
                and best_score[0] >= 3
            ):
                break

        if res:
            if len(self.cache) > 200:
                self.cache.clear()
            self.cache[cache_key] = res
        return res

    async def resolve_media_id_info(
        self, raw_id: str | None, prefer_tv: bool = False
    ) -> dict | None:
        """Parse an ID override and upgrade TMDb -> IMDb link when TMDB_ACCESS_TOKEN is set."""
        info = parse_media_id_override(raw_id)
        if not info:
            return None

        if info["provider"] == "tmdb" and info["tmdb_id"]:
            resolved_kind, imdb_id = await self.tmdb.get_external_imdb_id(
                info["tmdb_id"],
                media_kind=info.get("media_kind"),
                prefer_tv=prefer_tv,
            )
            if resolved_kind and not info.get("media_kind"):
                info["media_kind"] = resolved_kind
                info["tmdb_url"] = f"https://www.themoviedb.org/{resolved_kind}/{info['tmdb_id']}"
                if not imdb_id:
                    info["url"] = info["tmdb_url"]
            if imdb_id:
                info["imdb_id"] = imdb_id
                info["imdb_url"] = f"https://www.imdb.com/title/{imdb_id}/"
                info["label"] = "IMDB"
                info["url"] = info["imdb_url"]

        return info

    async def resolve_by_id(
        self,
        raw_id: str | None,
        media_type: str | None = None,
        season: int | None = None,
        episode: int | None = None,
    ) -> CanonicalMetadata | None:
        """Resolve canonical metadata directly from an explicit IMDb/TMDb ID or URL."""
        prefer_tv = season is not None or media_type in (
            "single_episode",
            "episode_range",
            "season_pack",
        )
        info = await self.resolve_media_id_info(raw_id, prefer_tv=prefer_tv)
        if not info:
            return None

        cache_key = (
            info.get("imdb_id") or "",
            info.get("tmdb_id") or "",
            info.get("media_kind") or "",
            str(media_type or ""),
            season,
            episode,
            "by_id",
        )
        if cache_key in self.cache:
            return self.cache[cache_key]

        res = None
        imdb_id = info.get("imdb_id")
        tmdb_id = info.get("tmdb_id")
        media_kind = info.get("media_kind")

        if imdb_id:
            tmdb_cand = await self.tmdb.find_by_imdb_id(
                imdb_id, media_type=media_type, season=season, episode=episode
            )
            cinemeta_cand = await self.cinemeta.get_by_imdb_id(
                imdb_id, media_type=media_type, season=season, episode=episode
            )
            res = tmdb_cand or cinemeta_cand
            if res and cinemeta_cand and not res.episode_title:
                res.episode_title = cinemeta_cand.episode_title
            if not res:
                res = await self.imdb.get_by_imdb_id(
                    imdb_id, media_type=media_type, season=season, episode=episode
                )
        elif tmdb_id:
            res = await self.tmdb.get_by_id(
                tmdb_id,
                media_kind=media_kind,
                media_type=media_type,
                season=season,
                episode=episode,
            )

        if res:
            if len(self.cache) > 200:
                self.cache.clear()
            self.cache[cache_key] = res
        return res
