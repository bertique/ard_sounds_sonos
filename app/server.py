"""HTTP/SOAP front end of the ARD Sounds SMAPI service."""

from __future__ import annotations

import hmac
import json
import logging
import os
import time
from pathlib import Path

import aiohttp
from aiohttp import web
from defusedxml import ElementTree as ET

from .ard import ArdClient, ArdError, ArdNotFound
from .smapi import NS, SOAP_NS, SmapiFault, SmapiService, el, item_not_found

LOGGER = logging.getLogger("ard_sounds_sonos")
STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
OPTIONS_FILE = Path("/data/options.json")  # Home Assistant add-on options
MAX_BODY = 64 * 1024

# Reporting calls Sonos may send; we keep no per-user state, so we acknowledge them.
ACK_OPERATIONS = {
    "reportPlaySeconds",
    "reportPlayStatus",
    "reportStatus",
    "setPlayedSeconds",
    "reportAccountAction",
}


def load_config() -> dict[str, str]:
    cfg = {
        "path_token": os.environ.get("SMAPI_PATH_TOKEN", ""),
        "port": os.environ.get("PORT", "8099"),
        "log_level": os.environ.get("LOG_LEVEL", "info"),
    }
    if OPTIONS_FILE.exists():
        opts = json.loads(OPTIONS_FILE.read_text(encoding="utf-8"))
        cfg.update({k: str(v) for k, v in opts.items() if v not in (None, "")})
    return cfg


def envelope(body: str) -> str:
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        f'<soap:Envelope xmlns:soap="{SOAP_NS}"><soap:Body>{body}</soap:Body></soap:Envelope>'
    )


def soap_response(op: str, inner: str) -> web.Response:
    body = envelope(f'<{op}Response xmlns="{NS}">{inner}</{op}Response>')
    return web.Response(text=body, content_type="text/xml", charset="utf-8")


def soap_fault(code: str, message: str, status: int = 500) -> web.Response:
    body = envelope(
        "<soap:Fault>"
        f"{el('faultcode', 'soap:' + code)}{el('faultstring', message)}"
        "</soap:Fault>"
    )
    return web.Response(text=body, status=status, content_type="text/xml", charset="utf-8")


def _child(node, name: str) -> str | None:
    found = node.find(f"{{{NS}}}{name}")
    if found is None:
        found = node.find(name)
    return found.text if found is not None else None


def _int(node, name: str, default: int = 0) -> int:
    try:
        return int(_child(node, name) or default)
    except ValueError:
        return default


def media_list(op: str, page, index: int) -> web.Response:
    inner = (
        f"<{op}Result>"
        f"{el('index', index)}{el('count', len(page.items))}{el('total', page.total)}"
        + "".join(page.items)
        + f"</{op}Result>"
    )
    return soap_response(op, inner)


class SmapiHandler:
    def __init__(self, service: SmapiService, token: str) -> None:
        self.service = service
        self.token = token
        self.catalog_version = str(int(time.time() // 3600))

    async def handle(self, request: web.Request) -> web.Response:
        if self.token and not hmac.compare_digest(request.match_info.get("token", ""), self.token):
            raise web.HTTPNotFound()
        if request.content_length and request.content_length > MAX_BODY:
            raise web.HTTPRequestEntityTooLarge(MAX_BODY, request.content_length)
        raw_body = await request.read()
        if len(raw_body) > MAX_BODY:
            raise web.HTTPRequestEntityTooLarge(MAX_BODY, len(raw_body))
        try:
            root = ET.fromstring(raw_body)
            body = root.find(f"{{{SOAP_NS}}}Body")
            call = next(iter(body)) if body is not None else None
        except Exception:  # noqa: BLE001 - malformed or hostile XML
            return soap_fault("Client.InvalidRequest", "Malformed SOAP request", 400)
        if call is None:
            return soap_fault("Client.InvalidRequest", "Empty SOAP body", 400)

        op = call.tag.split("}")[-1]
        started = time.monotonic()
        try:
            response = await self.dispatch(op, call)
        except SmapiFault as fault:
            LOGGER.info("%s -> fault %s: %s", op, fault.code, fault.message)
            return soap_fault(fault.code, fault.message)
        except ArdNotFound as err:
            LOGGER.info("%s -> not found: %s", op, err)
            return soap_fault("Client.ItemNotFound", f"Not found: {err}")
        except ArdError as err:
            LOGGER.warning("%s -> ARD error: %s", op, err)
            return soap_fault("Server.ServiceUnavailable", "ARD Sounds is not reachable right now")
        LOGGER.debug("%s %s (%.0f ms)", op, _child(call, "id") or "", (time.monotonic() - started) * 1000)
        return response

    async def dispatch(self, op: str, call) -> web.Response:
        svc = self.service
        if op == "getMetadata":
            item_id = _child(call, "id") or "root"
            index = _int(call, "index")
            page = await svc.browse(item_id, index, _int(call, "count", 100))
            return media_list(op, page, index)
        if op == "search":
            index = _int(call, "index")
            page = await svc.search(
                _child(call, "id") or "", _child(call, "term") or "", index, _int(call, "count", 100)
            )
            return media_list(op, page, index)
        if op == "getMediaMetadata":
            inner = await svc.media_metadata(_child(call, "id") or "")
            # the result element *is* the mediaMetadata, so rename the wrapper
            inner = inner.replace("<mediaMetadata>", "<getMediaMetadataResult>", 1)
            inner = inner[: inner.rfind("</mediaMetadata>")] + "</getMediaMetadataResult>"
            return soap_response(op, inner)
        if op == "getExtendedMetadata":
            inner = await svc.extended_metadata(_child(call, "id") or "")
            return soap_response(op, f"<getExtendedMetadataResult>{inner}</getExtendedMetadataResult>")
        if op == "getExtendedMetadataText":
            return soap_response(op, "<getExtendedMetadataTextResult></getExtendedMetadataTextResult>")
        if op == "getMediaURI":
            uri = await svc.media_uri(_child(call, "id") or "")
            return soap_response(op, el("getMediaURIResult", uri))
        if op == "getLastUpdate":
            return soap_response(
                op,
                "<getLastUpdateResult>"
                f"{el('catalog', self.catalog_version)}{el('favorites', '0')}"
                f"{el('pollInterval', 3600)}"
                "</getLastUpdateResult>",
            )
        if op == "getScrollIndices":
            return soap_response(op, "<getScrollIndicesResult></getScrollIndicesResult>")
        if op in ACK_OPERATIONS:
            return soap_response(op, "")
        if op in ("getSessionId", "getDeviceLinkCode", "getAppLink", "getDeviceAuthToken"):
            raise SmapiFault("Client.UnsupportedOperation", "This service is anonymous")
        raise SmapiFault("Client.UnsupportedOperation", f"{op} is not supported")


async def health(_: web.Request) -> web.Response:
    return web.json_response({"status": "ok"})


def build_app(token: str) -> web.Application:
    app = web.Application(client_max_size=MAX_BODY)

    async def on_startup(app: web.Application) -> None:
        app["http"] = aiohttp.ClientSession(
            headers={"User-Agent": "ard-sounds-sonos/1.0 (+personal SMAPI bridge)"}
        )
        app["handler"] = SmapiHandler(SmapiService(ArdClient(app["http"])), token)

    async def on_cleanup(app: web.Application) -> None:
        await app["http"].close()

    async def smapi(request: web.Request) -> web.Response:
        return await request.app["handler"].handle(request)

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    if token:
        # The Sonos portal caps the SMAPI endpoint at 72 characters, so the short form
        # https://<host>/<token> is accepted next to /smapi/<token>.
        app.router.add_post("/smapi/{token}", smapi)
        app.router.add_post("/{token}", smapi)
    else:
        app.router.add_post("/smapi", smapi)
    app.router.add_get("/health", health)
    app.router.add_static("/static", STATIC_DIR, show_index=False)
    return app


def main() -> None:
    cfg = load_config()
    logging.basicConfig(
        level=cfg["log_level"].upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    token = cfg["path_token"].strip()
    if not token:
        LOGGER.warning(
            "No path_token set: the SOAP endpoint is /smapi and anyone who finds your public "
            "URL can use it. Set a long random path_token."
        )
    LOGGER.info("SMAPI endpoint: %s", "/<path_token> (or /smapi/<path_token>)" if token else "/smapi")
    web.run_app(build_app(token), port=int(cfg["port"]), access_log=None)


__all__ = ["build_app", "main", "item_not_found"]
