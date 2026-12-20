"""Client for the ARD Sounds (ARD Audiothek) GraphQL API.

The queries mirror the ones Music Assistant's "ARD Sounds" provider uses
(music_assistant/providers/ard_audiothek), so both see the same catalogue.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

import aiohttp

GRAPHQL_URL = "https://api.ardaudiothek.de/graphql"
LOGGER = logging.getLogger(__name__)

IMAGES = "imagesList { url width aspectRatio }"
AUDIO = "audioList { audioBitrate href audioCodec }"
PUB_SERVICE = "publicationService { title genre synopsis }"
# Only published episodes count: many shows list hundreds of items that are all
# unpublished, and Sonos rejects a show that opens empty.
SHOW_FIELDS = (
    "coreId title synopsis items(filter: {isPublished: {equalTo: true}}) { totalCount } "
    f"{PUB_SERVICE} {IMAGES}"
)

Q_ORGANIZATIONS = f"""
query Organizations {{
  organizations {{ nodes {{
    coreId name title
    publicationServicesByOrganizationName {{ nodes {{
      coreId title {IMAGES}
      permanentLivestreams {{ totalCount }}
      shows {{ totalCount }}
    }} }}
  }} }}
}}"""

Q_PUBLICATIONS = f"""
query Publications($coreId: String!) {{
  publicationServiceByCoreId(coreId: $coreId) {{
    title
    permanentLivestreams {{ nodes {{ coreId title {PUB_SERVICE} {IMAGES} }} }}
    shows {{ nodes {{ {SHOW_FIELDS} }} }}
  }}
}}"""

Q_ALL_LIVESTREAMS = f"""
query Livestreams($filter: PermanentLivestreamFilter, $first: Int) {{
  permanentLivestreams(filter: $filter, first: $first) {{
    nodes {{ coreId title {PUB_SERVICE} {IMAGES} }}
  }}
}}"""

Q_LIVESTREAM = f"""
query Livestream($coreId: String!) {{
  permanentLivestreamByCoreId(coreId: $coreId) {{
    coreId title {PUB_SERVICE} {IMAGES} {AUDIO}
  }}
}}"""

# without the id field ARD answers with an empty list of categories
Q_CATEGORIES = """
query EditorialCategories {
  editorialCategories { nodes { id coreId title image { url url1X1 } } }
}"""

Q_CATEGORY_SHOWS = f"""
query EditorialCategoryShows($coreId: String!, $first: Int!) {{
  editorialCategoryByCoreId(coreId: $coreId) {{
    title
    programSets(first: $first) {{ nodes {{ {SHOW_FIELDS} }} }}
  }}
}}"""

Q_SHOW = f"""
query Show($showId: ID!, $first: Int, $offset: Int, $filter: ItemFilter) {{
  show(id: $showId) {{
    coreId title synopsis {PUB_SERVICE} {IMAGES}
    items(first: $first, offset: $offset, filter: $filter) {{
      totalCount
      nodes {{ coreId title duration publishDate summary status {AUDIO} {IMAGES} }}
    }}
  }}
}}"""

Q_EPISODE = f"""
query Episode($coreId: String!) {{
  itemByCoreId(coreId: $coreId) {{
    coreId title duration publishDate summary showId
    show {{ title }}
    {AUDIO} {IMAGES}
  }}
}}"""

Q_SEARCH_SHOWS = f"""
query Search($query: String, $limit: Int) {{
  search(query: $query, limit: $limit) {{ shows {{ totalCount nodes {{ {SHOW_FIELDS} }} }} }}
}}"""

PUBLISHED = {"isPublished": {"equalTo": True}}

DAY = 24 * 3600


class ArdError(Exception):
    """The ARD API failed or returned an error."""


class ArdNotFound(ArdError):
    """The requested item does not exist (anymore)."""


class ArdClient:
    """Small cached GraphQL client."""

    def __init__(self, session: aiohttp.ClientSession) -> None:
        self._session = session
        self._cache: dict[str, tuple[float, Any]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def _query(self, query: str, variables: dict[str, Any], ttl: int) -> dict[str, Any]:
        key = query + json.dumps(variables, sort_keys=True)
        hit = self._cache.get(key)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            hit = self._cache.get(key)
            if hit and hit[0] > time.monotonic():
                return hit[1]
            try:
                async with self._session.post(
                    GRAPHQL_URL,
                    json={"query": query, "variables": variables},
                    timeout=aiohttp.ClientTimeout(total=20),
                ) as resp:
                    resp.raise_for_status()
                    payload = await resp.json()
            except (aiohttp.ClientError, asyncio.TimeoutError) as err:
                raise ArdError(f"ARD API unreachable: {err}") from err
            if payload.get("errors"):
                raise ArdError(f"ARD API error: {payload['errors'][0].get('message')}")
            data = payload.get("data") or {}
            if len(self._cache) > 5000:
                self._cache.clear()
            self._cache[key] = (time.monotonic() + ttl, data)
            self._locks.pop(key, None)
            return data

    async def organizations(self) -> list[dict[str, Any]]:
        """Broadcasters with the publication services that have something in them.

        About a fifth of ARD's publication services (regional variants such as
        "Bayern 1 Schwaben") have no livestream and no shows. Sonos rejects empty
        containers, so those are left out, and so is a broadcaster left with none.
        """
        data = await self._query(Q_ORGANIZATIONS, {}, 7 * DAY)
        orgs = []
        for org in data["organizations"]["nodes"]:
            pubs = [
                p
                for p in org["publicationServicesByOrganizationName"]["nodes"]
                if p["coreId"]
                and (p["permanentLivestreams"]["totalCount"] or p["shows"]["totalCount"])
            ]
            if pubs:
                orgs.append({**org, "publicationServicesByOrganizationName": {"nodes": pubs}})
        return orgs

    async def organization(self, core_id: str) -> dict[str, Any]:
        for org in await self.organizations():
            if org["coreId"] == core_id:
                return org
        raise ArdNotFound(core_id)

    async def publications(self, core_id: str) -> dict[str, Any]:
        data = await self._query(Q_PUBLICATIONS, {"coreId": core_id}, DAY)
        if not data.get("publicationServiceByCoreId"):
            raise ArdNotFound(core_id)
        return data["publicationServiceByCoreId"]

    async def livestreams(self, term: str | None = None, first: int = 500) -> list[dict[str, Any]]:
        variables: dict[str, Any] = {"first": first}
        if term:
            variables["filter"] = {"title": {"includesInsensitive": term}}
        data = await self._query(Q_ALL_LIVESTREAMS, variables, DAY if not term else 600)
        nodes = [n for n in data["permanentLivestreams"]["nodes"] if n["coreId"]]
        return sorted(nodes, key=lambda n: n["title"].lstrip(" \"'„“»«").casefold())

    async def livestream(self, core_id: str) -> dict[str, Any]:
        data = await self._query(Q_LIVESTREAM, {"coreId": core_id}, 3600)
        if not data.get("permanentLivestreamByCoreId"):
            raise ArdNotFound(core_id)
        return data["permanentLivestreamByCoreId"]

    async def categories(self) -> list[dict[str, Any]]:
        data = await self._query(Q_CATEGORIES, {}, 7 * DAY)
        return [
            c
            for c in data["editorialCategories"]["nodes"]
            if c["coreId"] and (c["title"] or "").strip()
        ]

    async def category(self, core_id: str) -> dict[str, Any]:
        data = await self._query(Q_CATEGORY_SHOWS, {"coreId": core_id, "first": 500}, DAY)
        cat = data.get("editorialCategoryByCoreId")
        if not cat:
            raise ArdNotFound(core_id)
        cat["shows"] = [
            s for s in cat["programSets"]["nodes"] if s["coreId"] and s["items"]["totalCount"]
        ]
        return cat

    async def show(self, show_id: str, first: int = 1, offset: int = 0) -> dict[str, Any]:
        """A show with one page of its published episodes, newest first."""
        data = await self._query(
            Q_SHOW,
            {"showId": show_id, "first": first, "offset": offset, "filter": PUBLISHED},
            900,
        )
        if not data.get("show"):
            raise ArdNotFound(show_id)
        return data["show"]

    async def episode(self, core_id: str) -> dict[str, Any]:
        data = await self._query(Q_EPISODE, {"coreId": core_id}, 3600)
        if not data.get("itemByCoreId"):
            raise ArdNotFound(core_id)
        return data["itemByCoreId"]

    async def search_shows(self, term: str, limit: int = 50) -> list[dict[str, Any]]:
        data = await self._query(Q_SEARCH_SHOWS, {"query": term, "limit": limit}, 600)
        shows = (data.get("search") or {}).get("shows") or {}
        return [s for s in shows.get("nodes") or [] if s["coreId"]]


# ---------------------------------------------------------------- helpers


def fix_url(url: str) -> str:
    return "https:" + url if url.startswith("//") else url


def image_url(images: list[dict[str, Any]] | None, width: int = 600) -> str | None:
    """Pick the square picture when there is one, as Music Assistant does."""
    if not images:
        return None
    chosen = next((i for i in images if i.get("aspectRatio") == "1x1"), images[0])
    if not chosen.get("url"):
        return None
    return chosen["url"].replace("{width}", str(width))


def category_image_url(image: dict[str, Any] | None, width: int = 600) -> str | None:
    if not image:
        return None
    url = image.get("url1X1") or image.get("url")
    return url.replace("{width}", str(width)) if url else None


MIME_BY_CODEC = {
    "MP3": "audio/mpeg",
    "AAC": "audio/aac",
    "MP4": "audio/mp4",
    "M4A": "audio/mp4",
    "OGG": "audio/ogg",
    "OPUS": "audio/ogg",
    "FLAC": "audio/flac",
}
HLS_MIME = "application/vnd.apple.mpegurl"


def stream_mime(audio: dict[str, Any]) -> str:
    href = audio.get("href") or ""
    codec = (audio.get("audioCodec") or "").upper()
    if ".m3u8" in href or codec in ("HLS", "M3U8"):
        return HLS_MIME
    return MIME_BY_CODEC.get(codec, "audio/mpeg")


def best_audio(audio_list: list[dict[str, Any]] | None) -> dict[str, Any] | None:
    """Prefer progressive (MP3/AAC) over HLS, then the highest bitrate."""
    candidates = [a for a in audio_list or [] if a.get("href")]
    if not candidates:
        return None
    return max(
        candidates,
        key=lambda a: (stream_mime(a) != HLS_MIME, int(a.get("audioBitrate") or 0)),
    )
