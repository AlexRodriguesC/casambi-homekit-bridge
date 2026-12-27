"""Fire Philips Hue scenes alongside Casambi scenes, through the Hue Bridge's local API.

The Casambi app drives Hue lights itself, over Wi-Fi, so a scene fired over
Bluetooth from this bridge never reaches them. HueLink fills that gap: when a
Casambi scene fires, every Hue scene with the same name is recalled too.
"""
import asyncio
import logging

import httpx

log = logging.getLogger("casambi-homekit")

DISCOVERY_URL = "https://discovery.meethue.com"
REQUEST_TIMEOUT = 5
PAIR_WAIT = 60


def _same_name(a, b):
    return a.strip().casefold() == b.strip().casefold()


def _client(**kwargs):
    # The Hue Bridge serves a certificate from Signify's own CA, issued to its
    # bridge id rather than its IP, so a normal check always fails on the LAN.
    return httpx.AsyncClient(verify=False, timeout=REQUEST_TIMEOUT, **kwargs)


class HueLink:
    def __init__(self, ip, key):
        self.ip = ip
        self._http = _client(base_url=f"https://{ip}", headers={"hue-application-key": key})

    async def _scenes(self):
        resp = await self._http.get("/clip/v2/resource/scene")
        resp.raise_for_status()
        return resp.json()["data"]

    async def recall(self, name):
        """Recall every Hue scene called `name` (one per room or zone). Returns how many."""
        # Read the scene list each time, so Hue scenes added or renamed later
        # are picked up without restarting the bridge.
        matches = [s for s in await self._scenes() if _same_name(s["metadata"]["name"], name)]
        for scene in matches:
            resp = await self._http.put(
                f"/clip/v2/resource/scene/{scene['id']}", json={"recall": {"action": "active"}}
            )
            resp.raise_for_status()
        return len(matches)

    async def scene_names(self):
        return sorted({s["metadata"]["name"] for s in await self._scenes()})

    async def close(self):
        await self._http.aclose()


async def discover_bridge():
    async with _client() as http:
        resp = await http.get(DISCOVERY_URL)
        resp.raise_for_status()
        bridges = resp.json()
    if not bridges:
        raise SystemExit("No Hue Bridge found on your network. Pass its address with --hue-ip.")
    return bridges[0]["internalipaddress"]


async def pair(ip=None):
    """Ask the Hue Bridge for an application key. The user presses its link button."""
    ip = ip or await discover_bridge()
    print(f"Hue Bridge at {ip}. Press the round button on top of it now...", flush=True)
    async with _client() as http:
        for _ in range(PAIR_WAIT):
            resp = await http.post(f"https://{ip}/api", json={"devicetype": "casambi_homekit#bridge"})
            resp.raise_for_status()
            reply = resp.json()[0]
            if "success" in reply:
                print("Paired with the Hue Bridge.", flush=True)
                return {"ip": ip, "key": reply["success"]["username"]}
            if reply.get("error", {}).get("type") != 101:  # 101: button not pressed yet
                raise SystemExit(f"Hue Bridge refused pairing: {reply['error'].get('description')}")
            await asyncio.sleep(1)
    raise SystemExit(f"The button wasn't pressed within {PAIR_WAIT} seconds. Run --pair-hue again.")
