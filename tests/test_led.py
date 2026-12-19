import json
import runpy
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

with patch.dict(sys.modules, {name: MagicMock() for name in ("paho", "paho.mqtt", "paho.mqtt.client")}):
    bridge = runpy.run_path(str(Path(__file__).resolve().parents[1] / "magicair_mqtt.py"))

MAC = "aa:bb:cc:dd:ee:01"
KEY = "tion_co2plus_aabbccddee01"


class TestLed(unittest.TestCase):
    def setUp(self):
        bridge["discovered_co2plus"].clear()
        self.client = MagicMock()
        self.led = bridge["LedControl"]()
        self.now = bridge["time"].monotonic()

    def observe(self, idx, mac=MAC, bright=1):
        line = (f"dev CO2+_1001: f 0x0107,  {idx}, la  4, {mac}: "
                f" val: 241 469 681, bright {bright}, flags 1 1 1")
        self.led.observe(self.client, line, self.now)

    def send(self, key=KEY, payload=b"OFF", retained=False):
        msg = SimpleNamespace(topic=f"tion/{key}/led/set", payload=payload, retain=retained)
        self.led.on_message(self.client, None, msg)
        with patch("os.write", return_value=65) as write:
            self.led.send_next(42, self.now)
        return write

    def test_remap(self):
        self.observe(2)
        self.observe(5)
        self.assertTrue(self.send().call_args.args[1].startswith(b"\0dpupdate 5 76 0 "))
        self.observe(5, "aa:bb:cc:dd:ee:02")
        self.send().assert_not_called()

    def test_state_and_discovery(self):
        self.observe(2, bright=0)
        data = {c.args[0]: c.args[1] for c in self.client.publish.call_args_list}
        self.assertEqual(data[f"tion/{KEY}/led/state"], "OFF")
        self.assertEqual(json.loads(data[f"tion/{KEY}/diagnostics"]),
                         {"idx": 2, "fw": "0x0107", "la": 4, "mac": MAC.upper()})
        config = json.loads(data[f"homeassistant/switch/{KEY}_led/config"])
        self.assertEqual(config["state_topic"], f"tion/{KEY}/led/state")
        for field in ("idx", "fw", "la", "mac"):
            sensor = json.loads(data[f"homeassistant/sensor/{KEY}_{field}/config"])
            self.assertEqual(sensor["state_topic"], f"tion/{KEY}/diagnostics")

    def test_irda_inventory_discovery(self):
        key = "tion_irda_aabbccddee01"
        topic = f"tion/{key}/diagnostics"
        inventory = f"dev    IRT_8001:  1, la  2, t 0x8001, st 0x0000, f 0x00DF, {MAC},"
        self.led.observe(self.client, inventory, self.now)
        self.assertEqual(self.client.publish.call_args.args[0], topic)
        self.assertEqual(json.loads(self.client.publish.call_args.args[1])["idx"], 1)
        stream = f"dev  IRT_8001: f 0x00DF,  5, la  2, {MAC}:  wr 0, er 0x00, tm 0, cmdId 0"
        self.led.observe(self.client, stream, self.now)
        messages = {call.args[0]: call for call in self.client.publish.call_args_list}
        state = messages[topic]
        self.assertFalse(state.kwargs.get("retain", False))
        self.assertEqual(json.loads(state.args[1]),
                         {"idx": 5, "la": 2, "mac": MAC.upper(), "fw": "0x00DF", "model": "IRT_8001"})
        for field in ("idx", "la", "mac", "fw", "model"):
            config = json.loads(messages[f"homeassistant/sensor/{key}_{field}/config"].args[1])
            self.assertEqual(config["state_topic"], topic)
            self.assertEqual(config["entity_category"], "diagnostic")
            self.assertEqual(config["device"]["via_device"], bridge["BASE_ID"])
        self.assertFalse(any(name.startswith("homeassistant/switch/") for name in messages))

    def test_invalid(self):
        self.send().assert_not_called()
        self.observe(2)
        self.send(retained=True).assert_not_called()
        self.send(payload=b"reboot").assert_not_called()
        self.led.addresses[KEY] = (2, self.now - 31)
        self.send().assert_not_called()

    def test_base_feedback(self):
        for line in ("Logic : DP_UPDATE_REQUEST: 76=0", "Shell : 110=10", "FSd : P: write INT item 111 val 1"):
            self.led.observe(self.client, line, self.now)
        self.client.publish.assert_not_called()
        for line, state in (("Shell       : 110=1", "ON"),
                            ("FSd         : P: write INT item 110 val 0 time 3", "OFF")):
            self.led.observe(self.client, line, self.now)
            self.client.publish.assert_called_with("tion/tion_magicair_bs310/led/state", state, retain=True)

    def test_base(self):
        write = self.send("tion_magicair_bs310", b"ON")
        self.assertTrue(write.call_args.args[1].startswith(b"\0dpupdate 0 76 1 "))
        with patch("os.write", return_value=65) as readback:
            self.led.send_next(42, self.now + 1)
        self.assertTrue(readback.call_args.args[1].startswith(b"\0getparam 110\n"))


if __name__ == "__main__":
    unittest.main()
