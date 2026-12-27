"""Expose Casambi scenes to Apple Home as HomeKit switches, without Home Assistant.

Each scene becomes a switch that turns itself off right after the scene fires,
so "Hey Siri, turn on <scene name>" triggers it. When a Hue Bridge is paired
(--pair-hue), Hue scenes with the same name fire too.
"""
import argparse
import asyncio
import getpass
import json
import logging
import os
import signal
import sys
from dataclasses import dataclass
from pathlib import Path

from pyhap.accessory import Accessory, Bridge
from pyhap.accessory_driver import AccessoryDriver
from pyhap.const import CATEGORY_SWITCH

log = logging.getLogger("casambi-homekit")

CONFIG_FILE = Path(__file__).with_name("bridge_config.json")
STATE_FILE = str(Path(__file__).with_name("accessory.state"))
RESET_DELAY = 1.5
WATCHDOG_INTERVAL = 15
DISCONNECT_TIMEOUT = 10
CONNECT_TIMEOUT = 10
MAX_RECONNECT_FAILURES = 10
FIRST_SCENE_AID = 10


@dataclass
class DemoScene:
    sceneId: int
    name: str


class DemoCasambi:
    """Stands in for the Casambi network so the HomeKit side can be tried without lights."""

    connected = True
    scenes = [DemoScene(1, "Demo Bright"), DemoScene(2, "Demo Movie"), DemoScene(3, "Demo Off")]

    async def switchToScene(self, scene):
        log.info("[demo] scene fired: %s", scene.name)


class CasambiLink:
    """Keeps one Bluetooth connection to the Casambi network alive."""

    def __init__(self, address, password):
        from CasambiBt import Casambi

        self.address = address.upper()
        self.password = password
        self.casa = Casambi()
        self._lock = asyncio.Lock()

    @property
    def scenes(self):
        return self.casa.scenes

    async def _connect(self):
        from CasambiBt import discover

        devices = await discover()
        device = next((d for d in devices if d.address.upper() == self.address), None)
        if device is None:
            raise ConnectionError(f"Casambi device {self.address} not found over Bluetooth")
        # The scan above takes about 5s on its own, so time only the connect.
        # If the link drops during key exchange, CasambiBt waits forever for a
        # reply. Give up so the watchdog can retry and scene taps aren't stuck.
        try:
            await asyncio.wait_for(self.casa.connect(device, self.password), CONNECT_TIMEOUT)
        except asyncio.TimeoutError:
            raise ConnectionError(f"Connecting took longer than {CONNECT_TIMEOUT}s") from None

    async def ensure_connected(self):
        from CasambiBt import Casambi

        async with self._lock:
            if self.casa.connected:
                return
            log.info("Connecting to Casambi network...")
            try:
                await self.casa.disconnect()
            except Exception:
                pass
            # disconnect() closes the Casambi object's HTTP client for good, so a
            # reused instance fails every login. Start each attempt from a fresh one.
            self.casa = Casambi()
            await self._connect()
            log.info("Connected.")

    async def switchToScene(self, scene):
        await self.ensure_connected()
        await self.casa.switchToScene(scene)

    async def close(self):
        try:
            await asyncio.wait_for(self.casa.disconnect(), DISCONNECT_TIMEOUT)
        except Exception as err:
            log.warning("Could not disconnect cleanly: %s", err)

    async def watchdog(self, give_up):
        failures = 0
        while True:
            await asyncio.sleep(WATCHDOG_INTERVAL)
            try:
                await self.ensure_connected()
                failures = 0
            except Exception as err:
                failures += 1
                if failures >= MAX_RECONNECT_FAILURES:
                    # Once the process's link to BlueZ breaks (bleak raises EOFError),
                    # no retry from inside it succeeds. Exit so systemd starts afresh.
                    log.error("Reconnect failed %d times in a row, exiting: %s", failures, err)
                    give_up()
                    return
                log.warning("Reconnect failed, will retry: %s", err)


class SceneSwitch(Accessory):
    category = CATEGORY_SWITCH

    def __init__(self, driver, scene, network, hue=None):
        super().__init__(driver, scene.name, aid=FIRST_SCENE_AID + scene.sceneId)
        self._scene = scene
        self._network = network
        self._hue = hue
        service = self.add_preload_service("Switch")
        self._on = service.configure_char("On", setter_callback=self._set_on)

    def _set_on(self, value):
        if value:
            asyncio.run_coroutine_threadsafe(self._fire(), self.driver.loop)

    async def _fire_hue(self):
        if self._hue:
            count = await self._hue.recall(self._scene.name)
            if count:
                log.info("Hue: recalled %d scene(s) named %s", count, self._scene.name)

    async def _fire(self):
        try:
            # Run both at once, so a slow or missing side doesn't hold up the other.
            results = await asyncio.gather(
                self._network.switchToScene(self._scene), self._fire_hue(), return_exceptions=True
            )
            for side, result in zip(("Casambi", "Hue"), results):
                if isinstance(result, Exception):
                    log.error("%s: could not switch to scene %s", side, self._scene.name, exc_info=result)
        finally:
            await asyncio.sleep(RESET_DELAY)
            self._on.set_value(False)


def qr_art(qr_text, light_terminal=False, ascii_only=False):
    """Draw a QR code using plain characters, with no ANSI escape codes.

    qr_text is pyqrcode's text() output: rows of '1' (dark module) and '0' (light).
    On a dark terminal the light modules are drawn as filled blocks, so the
    quiet zone and background come out light and the code scans normally.
    """
    rows = [[c == "1" for c in line] for line in qr_text.splitlines()]

    def filled(dark):
        return dark if light_terminal else not dark

    if ascii_only:
        return "\n".join("".join("##" if filled(d) else "  " for d in row) for row in rows)
    if len(rows) % 2:
        rows.append([False] * len(rows[0]))
    glyphs = {(True, True): "█", (True, False): "▀", (False, True): "▄", (False, False): " "}
    return "\n".join(
        "".join(glyphs[filled(top), filled(bottom)] for top, bottom in zip(upper, lower))
        for upper, lower in zip(rows[0::2], rows[1::2])
    )


class QRBridge(Bridge):
    light_terminal = False

    def setup_message(self):
        pin = self.driver.state.pincode.decode()
        try:
            from pyqrcode import QRCode

            qr_text = QRCode(self.xhm_uri()).text(quiet_zone=2)
        except ImportError:
            print('For a scannable QR code: pip install "HAP-python[QRCode]"', flush=True)
        else:
            print("Scan this code with the Home app:", flush=True)
            try:
                print(qr_art(qr_text, self.light_terminal), flush=True)
            except UnicodeEncodeError:
                print(qr_art(qr_text, self.light_terminal, ascii_only=True), flush=True)
        print(f"Or enter this code in the Home app: {pin}", flush=True)


def load_config():
    try:
        return json.loads(CONFIG_FILE.read_text())
    except (OSError, ValueError):
        return {}


def save_config(**changes):
    config = {**load_config(), **changes}
    CONFIG_FILE.write_text(json.dumps(config, indent=2))
    # The file holds the Hue Bridge key once paired, so keep it to this user.
    CONFIG_FILE.chmod(0o600)


async def report_hue_matches(hue, scenes):
    """Log which Casambi scenes have a Hue scene of the same name, to help set them up."""
    try:
        names = await hue.scene_names()
    except Exception as err:
        log.warning("Hue Bridge at %s not reachable yet: %s", hue.ip, err)
        return
    folded = {n.strip().casefold() for n in names}
    for scene in scenes:
        found = scene.name.strip().casefold() in folded
        log.info("Hue: %s %s", "matched  " if found else "no match ", scene.name)


async def pick_device():
    from CasambiBt import discover

    if not sys.stdin.isatty():
        raise SystemExit("No saved Casambi device. Run once from a terminal, or pass --device ADDRESS.")
    print("Scanning for Casambi networks over Bluetooth...")
    devices = await discover()
    if not devices:
        raise SystemExit("No Casambi devices found. Check Bluetooth and close the Casambi phone app.")
    for i, dev in enumerate(devices):
        print(f"[{i}] {getattr(dev, 'name', '?')}  {dev.address}")
    return devices[int(input("Pick a device number: ") or 0)].address


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--demo", action="store_true", help="fake scenes, no Casambi needed")
    parser.add_argument("--device", help="Casambi Bluetooth address (remembered after the first run)")
    parser.add_argument("--ip", help="IP of this machine on your home network, if pairing can't find the bridge")
    parser.add_argument("--port", type=int, default=51826)
    parser.add_argument("--light-terminal", action="store_true", help="draw the pairing QR for a light terminal background")
    parser.add_argument("--pair-hue", action="store_true", help="pair with your Hue Bridge, then exit")
    parser.add_argument("--hue-ip", help="Hue Bridge IP, if --pair-hue can't find it")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    if args.pair_hue:
        import hue as hue_api

        save_config(hue=loop.run_until_complete(hue_api.pair(args.hue_ip)))
        print("Saved. Restart the bridge so Hue scenes fire with your Casambi scenes.")
        return 0

    hue = None
    hue_config = load_config().get("hue")
    if hue_config:
        from hue import HueLink

        hue = HueLink(hue_config["ip"], hue_config["key"])

    if args.demo:
        network = DemoCasambi()
        link = None
    else:
        address = args.device or load_config().get("device") or loop.run_until_complete(pick_device())
        password = os.environ.get("CASAMBI_PASSWORD")
        if not password:
            if not sys.stdin.isatty():
                raise SystemExit("Set CASAMBI_PASSWORD when running without a terminal.")
            password = getpass.getpass("Network password (typed hidden): ")
        link = network = CasambiLink(address, password)
        loop.run_until_complete(link.ensure_connected())
        save_config(device=address)

    driver = AccessoryDriver(address=args.ip, port=args.port, persist_file=STATE_FILE, loop=loop)
    QRBridge.light_terminal = args.light_terminal
    bridge = QRBridge(driver, "Casambi")
    if hue:
        loop.run_until_complete(report_hue_matches(hue, network.scenes))
    for scene in network.scenes:
        bridge.add_accessory(SceneSwitch(driver, scene, network, hue))
    driver.add_accessory(accessory=bridge)

    exit_code = 0
    watchdog = None

    # driver.signal_handler never stops a loop we passed in, so the process
    # would hang on SIGTERM until systemd killed it. Stop everything ourselves.
    async def shutdown():
        try:
            if watchdog:
                watchdog.cancel()
            await driver.async_stop()
            if link:
                await link.close()
            if hue:
                await hue.close()
        except Exception:
            log.exception("Error while shutting down")
        finally:
            loop.stop()

    def on_signal(_signal, _frame):
        log.info("Shutting down...")
        loop.call_soon_threadsafe(loop.create_task, shutdown())

    def give_up():
        nonlocal exit_code
        exit_code = 1
        loop.create_task(shutdown())

    if link:
        watchdog = loop.create_task(link.watchdog(give_up))

    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)

    pin = driver.state.pincode.decode()
    log.info("%d scenes exposed. Pair in the Home app with code %s", len(network.scenes), pin)
    driver.start()
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
