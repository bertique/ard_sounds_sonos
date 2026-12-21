"""End-to-end check against the live ARD API, validating every SOAP response
against the schema in the official Sonos WSDL.

    python tests/live_check.py path/to/Sonos.wsdl [http://localhost:8099/smapi/<token>]

Without a URL it starts the service in-process on a free port.
"""

from __future__ import annotations

import asyncio
import sys
import urllib.parse
import urllib.request

from lxml import etree

SOAP = "http://schemas.xmlsoap.org/soap/envelope/"
NS = "http://www.sonos.com/Services/1.1"
UA = "Linux UPnP/1.0 Sonos/85.0-64200 (ZPS1)"


def load_schema(wsdl_path: str) -> etree.XMLSchema:
    wsdl = etree.parse(wsdl_path)
    schema_el = wsdl.find(".//{http://www.w3.org/2001/XMLSchema}schema")
    # the prefixes used in type="tns:..." are declared on the WSDL root, carry them over
    nsmap = {**wsdl.getroot().nsmap, **schema_el.nsmap}
    copy = etree.Element(schema_el.tag, attrib=dict(schema_el.attrib), nsmap=nsmap)
    copy.extend(list(schema_el))
    return etree.XMLSchema(copy)


def call(url: str, op: str, **params) -> etree._Element:
    inner = "".join(f"<{k}>{v}</{k}>" for k, v in params.items())
    body = (
        f'<s:Envelope xmlns:s="{SOAP}"><s:Header><credentials xmlns="{NS}">'
        "<deviceId>00-00-00-00-00-00:0</deviceId><deviceProvider>Sonos</deviceProvider>"
        f'</credentials></s:Header><s:Body><{op} xmlns="{NS}">{inner}</{op}></s:Body></s:Envelope>'
    ).encode()
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "text/xml; charset=utf-8", "SOAPAction": f'"{NS}#{op}"', "User-Agent": UA},
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            doc = etree.fromstring(resp.read())
    except urllib.error.HTTPError as err:
        doc = etree.fromstring(err.read())
    return doc.find(f"{{{SOAP}}}Body")[0]


def check(schema, url, op, **params):
    result = call(url, op, **params)
    if result.tag.endswith("Fault"):
        raise AssertionError(f"{op} {params}: {etree.tostring(result).decode()}")
    if not schema.validate(etree.ElementTree(result)):
        raise AssertionError(f"{op} {params} schema errors: {schema.error_log}")
    return result


def ids(result, kind):
    return [
        (m.findtext(f"{{{NS}}}id"), m.findtext(f"{{{NS}}}title"))
        for m in result.iter(f"{{{NS}}}{kind}")
    ]


def run(schema, url):
    ok = lambda msg: print("  ok", msg)  # noqa: E731
    root = check(schema, url, "getMetadata", id="root", index=0, count=100)
    ok(f"root: {[t for _, t in ids(root, 'mediaCollection')]}")

    radio = check(schema, url, "getMetadata", id="radio", index=0, count=100)
    total = radio.findtext(f".//{{{NS}}}total")
    stations = ids(radio, "mediaMetadata")
    ok(f"radio: {len(stations)} of {total} stations, first {stations[0][1]!r}")
    live_id = stations[0][0]
    check(schema, url, "getMediaMetadata", id=live_id)
    uri = check(schema, url, "getMediaURI", id=live_id).findtext(f"{{{NS}}}getMediaURIResult")
    ok(f"live stream URI {uri}")

    cats = ids(check(schema, url, "getMetadata", id="categories", index=0, count=100), "mediaCollection")
    ok(f"categories: {len(cats)} e.g. {[t for _, t in cats[:4]]}")
    shows = ids(check(schema, url, "getMetadata", id=cats[0][0], index=0, count=20), "mediaCollection")
    ok(f"{cats[0][1]}: {len(shows)} shows, first {shows[0][1]!r}")

    eps_page = check(schema, url, "getMetadata", id=shows[0][0], index=0, count=5)
    eps = ids(eps_page, "mediaMetadata")
    ok(f"episodes page: {len(eps)} of {eps_page.findtext(f'.//{{{NS}}}total')}: {eps[0][1]!r}")
    page2 = ids(check(schema, url, "getMetadata", id=shows[0][0], index=5, count=5), "mediaMetadata")
    assert page2 and page2[0][0] != eps[0][0], "paging returned the same episodes"
    ok("paging works")
    check(schema, url, "getMediaMetadata", id=eps[0][0])
    check(schema, url, "getExtendedMetadata", id=eps[0][0])
    check(schema, url, "getExtendedMetadata", id=shows[0][0])
    uri = check(schema, url, "getMediaURI", id=eps[0][0]).findtext(f"{{{NS}}}getMediaURIResult")
    ok(f"episode URI {uri}")
    with urllib.request.urlopen(urllib.request.Request(uri, method="HEAD"), timeout=30) as r:
        ok(f"episode audio reachable: HTTP {r.status} {r.headers.get('Content-Type')}")

    orgs = ids(check(schema, url, "getMetadata", id="orgs", index=0, count=100), "mediaCollection")
    ok(f"broadcasters: {len(orgs)}")
    pubs = ids(check(schema, url, "getMetadata", id=orgs[1][0], index=0, count=100), "mediaCollection")
    ok(f"{orgs[1][1]}: {len(pubs)} publication services")
    pub = check(schema, url, "getMetadata", id=pubs[0][0], index=0, count=100)
    ok(f"{pubs[0][1]}: {len(ids(pub, 'mediaMetadata'))} live, {len(ids(pub, 'mediaCollection'))} shows")

    found = ids(check(schema, url, "search", id="search:shows", term="tagesschau", index=0, count=10), "mediaCollection")
    ok(f"search shows 'tagesschau': {[t for _, t in found[:3]]}")
    found = ids(check(schema, url, "search", id="search:stations", term="bayern", index=0, count=10), "mediaMetadata")
    ok(f"search stations 'bayern': {[t for _, t in found[:3]]}")

    check(schema, url, "getLastUpdate")
    ok("getLastUpdate")
    fault = call(url, "getMetadata", id="show:urn:ard:show:doesnotexist", index=0, count=10)
    assert fault.tag.endswith("Fault") and "ItemNotFound" in fault.findtext("faultcode"), fault
    ok("unknown id -> Client.ItemNotFound fault")

    link = check(schema, url, "getAppLink", householdId="Sonos_test", hardware="test", osVersion="1", sonosAppName="test")
    reg_url = link.findtext(f".//{{{NS}}}regUrl")
    code = link.findtext(f".//{{{NS}}}linkCode")
    assert reg_url and code, etree.tostring(link)
    with urllib.request.urlopen(reg_url.replace("https://127.0.0.1", "http://127.0.0.1"), timeout=30) as resp:
        assert resp.status == 200
    ok(f"getAppLink -> link page answers")
    wait = call(url, "getDeviceAuthToken", householdId="Sonos_test", linkCode=code)
    assert wait.tag.endswith("Fault") and "NOT_LINKED_RETRY" in wait.findtext("faultcode"), etree.tostring(wait)
    ok("getDeviceAuthToken before tapping Link -> NOT_LINKED_RETRY")
    form = urllib.parse.urlencode({"code": code}).encode()
    link_post = reg_url.split("?")[0].replace("https://127.0.0.1", "http://127.0.0.1")
    with urllib.request.urlopen(link_post, data=form, timeout=30) as resp:
        assert resp.status == 200
    ok("tapping Link approves the code")
    tok = check(schema, url, "getDeviceAuthToken", householdId="Sonos_test", linkCode=code)
    assert tok.findtext(f".//{{{NS}}}authToken"), etree.tostring(tok)
    ok("getDeviceAuthToken with the issued link code -> token")
    bad = call(url, "getDeviceAuthToken", householdId="Sonos_test", linkCode="forged.0000")
    assert bad.tag.endswith("Fault"), etree.tostring(bad)
    ok("getDeviceAuthToken with a forged link code -> fault")
    check(schema, url, "refreshAuthToken")
    ok("refreshAuthToken")
    info = check(schema, url, "getUserInfo")
    assert info.findtext(f".//{{{NS}}}userIdHashCode"), etree.tostring(info)
    ok("getUserInfo")
    print("ALL CHECKS PASSED")


async def run_in_process(schema):
    import socket
    sys.path.insert(0, ".")
    from aiohttp import web

    from app.server import build_app

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    runner = web.AppRunner(build_app("testtoken"))
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    try:
        await asyncio.to_thread(run, schema, f"http://127.0.0.1:{port}/smapi/testtoken")
        # wrong token must not reach the service
        def wrong_token() -> None:
            try:
                urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/smapi/wrong", data=b"x"))
                raise AssertionError("wrong token accepted")
            except urllib.error.HTTPError as err:
                assert err.code == 404
                print("  ok wrong path token -> 404")

        await asyncio.to_thread(wrong_token)
    finally:
        await runner.cleanup()


if __name__ == "__main__":
    schema = load_schema(sys.argv[1])
    if len(sys.argv) > 2:
        run(schema, sys.argv[2])
    else:
        asyncio.run(run_in_process(schema))
