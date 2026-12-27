"""Send the Hue part of a Casambi scene to the Hue Bridge, the way the Casambi app does.

When Hue lights are added in the Casambi app, the app (not the Casambi
network) switches them, over Wi-Fi through the Hue Bridge. So a scene fired
over Bluetooth from this bridge never reaches them. The Casambi cloud data
that casambi-bt downloads and caches on disk holds everything needed to do the
same here: the Hue Bridge's MAC, the key the Casambi app was given, which
units are Hue lights, and each scene's setting for them.
"""
import asyncio
import json
import logging
from pathlib import Path

import httpx

log = logging.getLogger("casambi-homekit")

DISCOVERY_URL = "https://discovery.meethue.com"
REQUEST_TIMEOUT = 5

COLORMODE_XY = 0x02


def hue_state(code):
    """Turn a Casambi scene code for a Hue light into a Hue API light state.

    The code is 5 bytes: brightness, colour mode, one byte not decoded yet,
    then CIE y and x as 0-255. Worked out by comparing the codes against what
    the Hue Bridge reported with each scene on.
    """
    data = bytes.fromhex(code)
    if not data or data[0] == 0:
        return {"on": False}
    state = {"on": True, "bri": max(1, min(254, data[0]))}
    if len(data) >= 5 and data[1] == COLORMODE_XY:
        state["xy"] = [round(data[4] / 255, 4), round(data[3] / 255, 4)]
    return state


def find_network_file(network_id):
    from CasambiBt._cache import CACHE_PATH_DEFAULT

    return next(Path(str(CACHE_PATH_DEFAULT)).rglob(f"{network_id}.json"), None)


def bridge_id(mac):
    """The Hue Bridge id used by Hue's discovery service, from its MAC address."""
    mac = mac.lower().replace(":", "")
    return mac[:6] + "fffe" + mac[6:]


class HueLink:
    def __init__(self, network_file, ip=None):
        self.network_file = Path(network_file)
        self.ip = ip
        self._fixed_ip = ip is not None
        # The Hue Bridge's certificate comes from Signify's own CA and is issued
        # to its bridge id, not its IP, so a normal check always fails on the LAN.
        self._http = httpx.AsyncClient(verify=False, timeout=REQUEST_TIMEOUT)

    @classmethod
    def from_casambi(cls, network_id, ip=None):
        """A HueLink if the Casambi network has a Hue Bridge set up, otherwise None."""
        path = find_network_file(network_id)
        if path is None:
            return None
        network = json.loads(path.read_text())["network"]
        if not (network.get("hueMAC") and network.get("hueUsername")):
            return None
        return cls(path, ip)

    def _network(self):
        # Read it each time, so changes the bridge downloads on reconnect apply.
        return json.loads(self.network_file.read_text())["network"]

    def targets(self, scene_id):
        """(Hue light number, Hue state) for every Hue light in the scene."""
        network = self._network()
        hue_ids = {u["deviceID"]: u["hueID"] for u in network["units"] if u.get("hueID")}
        scene = next((s for s in network["scenes"] if s["sceneID"] == scene_id), None)
        if scene is None:
            return []
        return [
            (hue_ids[u["unit"]], hue_state(u["state"]))
            for u in scene["units"]
            if u["unit"] in hue_ids
        ]

    async def _find_bridge(self, mac):
        resp = await self._http.get(DISCOVERY_URL)
        resp.raise_for_status()
        wanted = bridge_id(mac)
        for bridge in resp.json():
            if bridge["id"].lower() == wanted:
                log.info("Hue: found the Hue Bridge at %s", bridge["internalipaddress"])
                return bridge["internalipaddress"]
        raise ConnectionError("Hue Bridge not found by Hue's discovery service. Pass --hue-ip.")

    async def apply(self, scene_id):
        """Set the scene's Hue lights. Returns how many were set."""
        targets = self.targets(scene_id)
        if not targets:
            return 0
        network = self._network()
        if self.ip is None:
            self.ip = await self._find_bridge(network["hueMAC"])
        base = f"https://{self.ip}/api/{network['hueUsername']}/lights"
        try:
            await asyncio.gather(*(self._set(base, n, s) for n, s in targets))
        except httpx.TransportError:
            # The Hue Bridge may have a new address. Look it up again next time.
            if not self._fixed_ip:
                self.ip = None
            raise
        return len(targets)

    async def _set(self, base, light, state):
        resp = await self._http.put(f"{base}/{light}/state", json=state)
        resp.raise_for_status()
        errors = [r["error"]["description"] for r in resp.json() if "error" in r]
        if errors:
            raise RuntimeError(f"Hue light {light}: {'; '.join(errors)}")

    async def close(self):
        await self._http.aclose()
