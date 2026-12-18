"""Run MQTT provisioning in a temporary filesystem with simulated Debian commands."""
import subprocess
import tempfile
import unittest
from pathlib import Path

script = (Path(__file__).resolve().parents[1] / "install.sh").read_text()
section = script[script.index('ENV_FILE='):script.index('echo "=== 3.')]
mock = r'''
set -eu -o pipefail
TARGET_USER=debian
TARGET_GROUP=debian
sudo() {
    case "$1" in
        systemctl) echo "$*" >> calls ;;
        systemd-run) python3 -c 'import sys; compile(sys.stdin.read(), "probe", "exec")'
                    test "$fail" = no ;;
        mosquitto_passwd) echo "magicair:mock-hash" > "$3" ;;
        install) cp "$8" "$9"; chmod "$7" "$9" ;;
        *) "$@" ;;
    esac
}
'''


class Install(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "mosquitto/conf.d").mkdir(parents=True)
        (self.root / "mosquitto/mosquitto.conf").write_text(
            "persistence true\ninclude_dir /etc/mosquitto/conf.d\n")
        self.env = self.root / "magicair.env"
        self.pw = self.root / "mosquitto/passwd"
        self.conf = self.root / "mosquitto/conf.d/magicair.conf"

    def provision(self, fail="no"):
        code = section.replace('/etc/', './').replace('/run/', './')
        code = code.replace('$2=="./mosquitto/conf.d"', '$2=="/etc/mosquitto/conf.d"')
        return subprocess.run(["bash", "-c", mock + "fail=" + fail + "\n" + code],
                              cwd=self.root, capture_output=True, text=True)

    def test_new_and_repeat(self):
        result = self.provision()
        self.assertEqual(result.returncode, 0, result.stderr)
        initial = self.env.read_text()
        self.assertRegex(initial, r'MQTT_PASS=[A-Za-z0-9_-]{24}\n$')
        self.assertEqual(self.env.stat().st_mode & 0o777, 0o640)
        self.assertIn("allow_anonymous false", self.conf.read_text())
        calls = (self.root / "calls").read_text()
        self.assertEqual(self.provision().returncode, 0)
        self.assertEqual(initial, self.env.read_text())
        self.assertEqual(calls, (self.root / "calls").read_text())

    def test_custom(self):
        self.pw.write_text("existing")
        self.assertNotEqual(self.provision().returncode, 0)
        self.assertEqual(self.pw.read_text(), "existing")
        self.assertFalse(self.env.exists())

    def test_existing_listener(self):
        config = self.root / "mosquitto/mosquitto.conf"
        config.write_text("listener 1883\nallow_anonymous false\npassword_file /custom\n")
        self.assertNotEqual(self.provision().returncode, 0)
        self.assertFalse(self.env.exists())
        self.assertFalse(self.pw.exists())

    def test_rollback(self):
        self.assertNotEqual(self.provision("yes").returncode, 0)
        self.assertTrue((self.root / "calls").exists())
        for path in (self.env, self.pw, self.conf):
            self.assertFalse(path.exists())

    def test_invalid_existing(self):
        self.env.write_text("existing")
        self.assertNotEqual(self.provision("yes").returncode, 0)
        self.assertEqual(self.env.read_text(), "existing")
        self.assertFalse((self.root / "calls").exists())


if __name__ == "__main__":
    unittest.main()
