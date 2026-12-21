"""Sonos Music API (SMAPI 1.1) for ARD Sounds.

Element order follows the Sonos WSDL (AbstractMedia -> mediaCollection /
mediaMetadata), because Sonos players validate sequences strictly.

Id scheme
  root                      top menu
  radio                     all live radio stations (A-Z)
  categories                ARD editorial categories
  orgs                      broadcasters (BR, NDR, WDR, ...)
  org:<coreId>              publication services of one broadcaster
  pub:<coreId>              live streams + shows of one publication service
  cat:<coreId>              shows in a category
  show:<coreId>             podcast/show container -> episodes (newest first)
  ep:<coreId>               playable episode
  live:<coreId>             playable live stream
  search:shows / search:stations   search categories (see presentationmap.xml)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable
from xml.sax.saxutils import escape

from .ard import (
    ArdClient,
    ArdNotFound,
    best_audio,
    category_image_url,
    fix_url,
    image_url,
    stream_mime,
)

LOGGER = logging.getLogger(__name__)
NS = "http://www.sonos.com/Services/1.1"
SOAP_NS = "http://schemas.xmlsoap.org/soap/envelope/"
MAX_COUNT = 100


class SmapiFault(Exception):
    """Becomes a SOAP fault with a Sonos fault code."""

    def __init__(self, code: str, message: str, detail: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail  # inner XML of the fault's <detail>, if any


def item_not_found(item_id: str) -> SmapiFault:
    return SmapiFault("Client.ItemNotFound", f"Unknown id {item_id}")


# ------------------------------------------------------------------ XML


def el(name: str, value: Any) -> str:
    if value is None or value == "":
        return ""
    if isinstance(value, bool):
        value = "true" if value else "false"
    return f"<{name}>{escape(str(value))}</{name}>"


def raw(name: str, inner: str) -> str:
    return f"<{name}>{inner}</{name}>"


def collection(
    id: str,
    title: str,
    *,
    item_type: str = "container",
    semantic_type: str | None = None,
    summary: str | None = None,
    producer: str | None = None,
    can_play: bool = False,
    can_enumerate: bool = True,
    can_favorite: bool = True,
    art: str | None = None,
) -> str:
    return raw(
        "mediaCollection",
        el("id", id)
        + el("itemType", item_type)
        + el("semanticType", semantic_type)
        + el("title", title)
        + el("summary", _short(summary))
        + el("producer", producer)
        + el("canPlay", can_play)
        + el("canEnumerate", can_enumerate)
        + el("canAddToFavorites", can_favorite)
        + el("albumArtURI", art),
    )


def episode_metadata(ep: dict[str, Any], show_id: str | None, show_title: str | None) -> str:
    audio = best_audio(ep.get("audioList"))
    title = ep["title"]
    date = _date(ep.get("publishDate"))
    if date:
        title = f"{title} · {date.strftime('%d.%m.%Y')}"
    track = (
        el("producer", show_title)
        + el("podcastId", f"show:{show_id}" if show_id else None)
        + el("podcast", show_title)
        + el("duration", int(ep["duration"]) if ep.get("duration") else None)
        + el("albumArtURI", image_url(ep.get("imagesList")))
        + el("canPlay", audio is not None)
        + el("canSkip", True)
        + el("canAddToFavorites", True)
        + el("canResume", False)
        + el("canSeek", True)
    )
    return raw(
        "mediaMetadata",
        el("id", f"ep:{ep['coreId']}")
        + el("itemType", "track")
        + el("semanticType", "episode.podcast")
        + el("title", title)
        + el("summary", _short(ep.get("summary")))
        + el("releaseDate", date.isoformat() if date else None)
        + el("mimeType", stream_mime(audio) if audio else "audio/mpeg")
        + raw("trackMetadata", track),
    )


def live_metadata(live: dict[str, Any]) -> str:
    audio = best_audio(live.get("audioList"))
    pub = live.get("publicationService") or {}
    logo = image_url(live.get("imagesList"))
    stream = (
        el("currentShow", pub.get("title"))
        + el("bitrate", int(audio["audioBitrate"]) if audio and audio.get("audioBitrate") else None)
        + el("logo", logo)
        + el("description", _short(pub.get("synopsis")))
    )
    return raw(
        "mediaMetadata",
        el("id", f"live:{live['coreId']}")
        + el("itemType", "stream")
        + el("title", live["title"])
        + el("mimeType", stream_mime(audio) if audio else "audio/mpeg")
        + raw("streamMetadata", stream),
    )


def live_listing(live: dict[str, Any]) -> str:
    """A station in a list. Lists don't carry audioList, so the mime type is a guess
    that getMediaMetadata/getMediaURI correct at play time."""
    return live_metadata({**live, "audioList": live.get("audioList") or []})


def show_collection(show: dict[str, Any]) -> str:
    pub = show.get("publicationService") or {}
    return collection(
        f"show:{show['coreId']}",
        show["title"],
        item_type="show",
        semantic_type="podcast",
        summary=show.get("synopsis"),
        producer=pub.get("title"),
        art=image_url(show.get("imagesList")),
    )


def _short(text: str | None, limit: int = 400) -> str | None:
    if not text:
        return None
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _date(raw_date: str | None) -> datetime | None:
    if not raw_date:
        return None
    try:
        return datetime.fromisoformat(raw_date)
    except ValueError:
        return None


# ------------------------------------------------------------------ service


@dataclass
class Page:
    items: list[str]
    total: int


def _slice(items: list[Any], index: int, count: int, render: Callable[[Any], str]) -> Page:
    return Page([render(i) for i in items[index : index + count]], len(items))


ROOT = [
    ("radio", "Live Radio", "Alle Radiosender der ARD"),
    ("categories", "Kategorien", "Hörspiel, Doku, Comedy, Wissen …"),
    ("orgs", "Sender", "BR, HR, MDR, NDR, RB, RBB, SR, SWR, WDR, Deutschlandfunk …"),
]


class SmapiService:
    def __init__(self, ard: ArdClient) -> None:
        self.ard = ard

    # ---------------------------------------------------------- browse

    async def browse(self, item_id: str, index: int, count: int) -> Page:
        count = max(0, min(count or MAX_COUNT, MAX_COUNT))
        index = max(0, index)
        kind, _, ref = item_id.partition(":")

        if item_id == "root":
            return _slice(
                ROOT, index, count, lambda r: collection(r[0], r[1], summary=r[2], can_favorite=False)
            )
        if item_id == "radio":
            return _slice(await self.ard.livestreams(), index, count, live_listing)
        if item_id == "categories":
            return _slice(
                await self.ard.categories(),
                index,
                count,
                lambda c: collection(
                    f"cat:{c['coreId']}", c["title"].strip(), art=category_image_url(c.get("image"))
                ),
            )
        if item_id == "orgs":
            return _slice(
                await self.ard.organizations(),
                index,
                count,
                lambda o: collection(f"org:{o['coreId']}", o["title"], art=_org_art(o)),
            )
        if kind == "org":
            org = await self.ard.organization(ref)
            pubs = [p for p in org["publicationServicesByOrganizationName"]["nodes"] if p["coreId"]]
            return _slice(
                pubs,
                index,
                count,
                lambda p: collection(
                    f"pub:{p['coreId']}", p["title"], art=image_url(p.get("imagesList"))
                ),
            )
        if kind == "pub":
            pub = await self.ard.publications(ref)
            entries = [("live", n) for n in pub["permanentLivestreams"]["nodes"] if n["coreId"]]
            entries += [
                ("show", n) for n in pub["shows"]["nodes"] if n["coreId"] and n["items"]["totalCount"]
            ]
            return _slice(
                entries,
                index,
                count,
                lambda e: live_listing(e[1]) if e[0] == "live" else show_collection(e[1]),
            )
        if kind == "cat":
            cat = await self.ard.category(ref)
            return _slice(cat["shows"], index, count, show_collection)
        if kind == "show":
            show = await self.ard.show(ref, first=count, offset=index)
            episodes = [
                e
                for e in show["items"]["nodes"]
                if e.get("audioList") and e.get("status") != "DEPUBLISHED"
            ]
            return Page(
                [episode_metadata(e, ref, show["title"]) for e in episodes],
                show["items"]["totalCount"],
            )
        raise item_not_found(item_id)

    async def search(self, category: str, term: str, index: int, count: int) -> Page:
        count = max(0, min(count or MAX_COUNT, MAX_COUNT))
        term = (term or "").strip()
        if not term:
            return Page([], 0)
        if category in ("search:shows", "podcasts", "shows"):
            shows = [s for s in await self.ard.search_shows(term, 50) if s["items"]["totalCount"]]
            return _slice(shows, index, count, show_collection)
        if category in ("search:stations", "stations"):
            return _slice(await self.ard.livestreams(term, 100), index, count, live_listing)
        raise item_not_found(category)

    # ---------------------------------------------------------- items

    async def media_metadata(self, item_id: str) -> str:
        kind, _, ref = item_id.partition(":")
        if kind == "ep":
            ep = await self.ard.episode(ref)
            return episode_metadata(ep, ep.get("showId"), (ep.get("show") or {}).get("title"))
        if kind == "live":
            return live_metadata(await self.ard.livestream(ref))
        raise item_not_found(item_id)

    async def extended_metadata(self, item_id: str) -> str:
        kind, _, ref = item_id.partition(":")
        if kind in ("ep", "live"):
            return await self.media_metadata(item_id)
        if kind == "show":
            show = await self.ard.show(ref)
            return show_collection({**show, "coreId": ref})
        if kind == "cat":
            cat = await self.ard.category(ref)
            return collection(item_id, cat["title"])
        if kind == "pub":
            pub = await self.ard.publications(ref)
            return collection(item_id, pub["title"])
        if kind == "org":
            org = await self.ard.organization(ref)
            return collection(item_id, org["title"], art=_org_art(org))
        for rid, title, summary in ROOT:
            if rid == item_id:
                return collection(rid, title, summary=summary, can_favorite=False)
        if item_id == "root":
            return collection("root", "ARD Sounds", can_favorite=False)
        raise item_not_found(item_id)

    async def media_uri(self, item_id: str) -> str:
        kind, _, ref = item_id.partition(":")
        try:
            if kind == "ep":
                audio = best_audio((await self.ard.episode(ref)).get("audioList"))
            elif kind == "live":
                audio = best_audio((await self.ard.livestream(ref)).get("audioList"))
            else:
                raise item_not_found(item_id)
        except ArdNotFound as err:
            raise item_not_found(item_id) from err
        if not audio:
            raise SmapiFault("Client.ItemNotFound", "No audio available for this item")
        return fix_url(audio["href"])


def _org_art(org: dict[str, Any]) -> str | None:
    """The publication service named like its broadcaster carries the logo."""
    name = (org.get("name") or "").lower()
    title = (org.get("title") or "").lower()
    for pub in org["publicationServicesByOrganizationName"]["nodes"]:
        ptitle = (pub.get("title") or "").lower()
        if ptitle in (name, title) or ptitle.replace(" ", "") == name:
            return image_url(pub.get("imagesList"))
    return None
