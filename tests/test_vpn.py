import base64
import io
import json
import os
import sys
import tempfile
import unittest
import zipfile
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "qbt_samba"))
import server  # noqa: E402
import vpn  # noqa: E402

TB_OVPN = """client
dev tun0
proto udp
remote ca.lazerpenguin.com 443
cipher AES-256-CBC
auth SHA256
resolv-retry infinite
nobind
persist-key
persist-tun
verb 3
reneg-sec 0
auth-user-pass
script-security 2
up /tmp/evil.sh
ca CACertificate.crt
cert UserCertificate.crt
key PrivateKey.key
"""


def tb_zip():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("openvpn/TunnelBear Canada.ovpn", TB_OVPN)
        z.writestr("openvpn/TunnelBear United States.ovpn", TB_OVPN.replace("ca.", "us."))
        z.writestr("openvpn/CACertificate.crt", "-----BEGIN CERTIFICATE-----\n")
        z.writestr("openvpn/UserCertificate.crt", "cert")
        z.writestr("openvpn/PrivateKey.key", "key")
        z.writestr("__MACOSX/openvpn/._TunnelBear Canada.ovpn", "junk")
        z.writestr("../../tmp/qbt-escape.crt", "x")  # folders are dropped, so it can't escape
    return {"filename": "openvpn.zip", "content": base64.b64encode(buf.getvalue()).decode()}


class FakeRunner:
    def __init__(self):
        self.calls = []
        self.active = "inactive"
        self.ip = None
        self.fail = set()

    def run(self, args, timeout=30):
        self.calls.append(args)
        out = ""
        if args[:2] == ["systemctl", "is-active"]:
            out = self.active + "\n"
        elif args[:2] == ["systemctl", "restart"]:
            self.active = "active"
        elif args[:2] == ["systemctl", "disable"]:
            self.active = "inactive"
        rc = 1 if args[0] in self.fail or (len(args) > 2 and args[2] == "-D") else 0
        return SimpleNamespace(returncode=rc, stdout=out, stderr="")

    def is_mounted(self, path):
        return False


class SanitizeTests(unittest.TestCase):
    def test_drops_scripts_and_our_directives(self):
        out = vpn.sanitize_config(TB_OVPN, {"CACertificate.crt", "UserCertificate.crt", "PrivateKey.key"})
        lines = [l for l in out.splitlines() if not l.startswith("#")]
        self.assertNotIn("up /tmp/evil.sh", lines)
        self.assertNotIn("script-security 2", lines)
        self.assertNotIn("dev tun0", lines)
        self.assertNotIn("auth-user-pass", lines)
        self.assertIn("remote ca.lazerpenguin.com 443", lines)
        self.assertIn("ca CACertificate.crt", lines)

    def test_rejects_missing_or_absolute_files(self):
        with self.assertRaises(ValueError):
            vpn.sanitize_config("ca CACertificate.crt\n", set())
        with self.assertRaises(ValueError):
            vpn.sanitize_config("key /etc/shadow\n", {"shadow"})

    def test_inline_blocks_kept(self):
        text = "client\n<ca>\nup /x\n</ca>\n--up /evil\n"
        out = vpn.sanitize_config(text, set())
        self.assertIn("<ca>\nup /x\n</ca>", out)  # inside a block it's certificate data
        self.assertNotIn("--up /evil", out)

    def test_location_names(self):
        self.assertEqual(vpn.location_name("TunnelBear United States.ovpn"), "United States")
        self.assertEqual(vpn.location_name("se-sto.ovpn"), "se-sto")


class ManagerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cfg = dict(server.DEFAULT_CONFIG, uid=1000, vpn_skip_checks=True,
                        vpn_log=os.path.join(self.tmp, "vpn.log"), vpn_status=os.path.join(self.tmp, "status"))
        self.runner = FakeRunner()
        self.v = vpn.VpnManager(self.cfg, self.tmp, self.runner)
        self.v._iface_ip = lambda: self.runner.ip

    def ready(self):
        self.v.upload(tb_zip())
        self.v.save_settings({"config": "TunnelBear Canada.ovpn", "username": "me@example.com", "password": "pw 1"})

    def test_upload_zip_lists_locations(self):
        out = self.v.upload(tb_zip())
        self.assertEqual([c["name"] for c in out["configs"]], ["Canada", "United States"])
        files = sorted(os.listdir(self.v.configs_dir))
        self.assertIn("qbt-escape.crt", files)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "..", "..", "tmp", "qbt-escape.crt")))
        self.assertIn("PrivateKey.key", files)

    def test_single_ovpn_needing_certs_is_refused(self):
        data = {"filename": "x.ovpn", "content": base64.b64encode(TB_OVPN.encode()).decode()}
        with self.assertRaises(server.ApiError) as cm:
            self.v.upload(data)
        self.assertIn("CACertificate.crt", cm.exception.message)

    def test_connect_writes_config_and_starts(self):
        self.ready()
        auth = open(self.v.auth_file).read()
        self.assertEqual(auth, "me@example.com\npw 1\n")
        self.assertEqual(os.stat(self.v.auth_file).st_mode & 0o777, 0o600)
        self.assertNotIn("pw 1", open(self.v.settings_file).read())
        st = self.v.connect()
        conf = open(self.v.active_file).read()
        self.assertIn("dev qbtvpn", conf)
        self.assertIn("auth-user-pass " + self.v.auth_file, conf)
        self.assertTrue(conf.splitlines()[1].startswith("cd "))
        # Local networks stay off the tunnel (other subnets, the NAS, the browser).
        self.assertIn("route 192.168.0.0 255.255.0.0 net_gateway", conf)
        self.assertIn("route 172.16.0.0 255.240.0.0 net_gateway", conf)
        self.assertIn("route 10.0.0.0 255.0.0.0 net_gateway", conf)
        self.assertIn(["systemctl", "restart", vpn.UNIT], self.runner.calls)
        self.assertEqual(st["state"], "connecting")
        self.runner.ip = "10.8.0.6"
        st = self.v.status()
        self.assertEqual((st["state"], st["vpn_ip"], st["location"]), ("connected", "10.8.0.6", "Canada"))
        self.assertFalse("password" in json.dumps(st["settings"]).lower().replace("has_password", ""))

    def test_auth_failure_reported(self):
        self.ready()
        self.v.connect()
        with open(self.cfg["vpn_log"], "w") as f:
            f.write("AUTH: Received control message: AUTH_FAILED\n")
        st = self.v.status()
        self.assertEqual(st["state"], "error")
        self.assertIn("username or password", st["error"])

    def test_disconnect(self):
        self.ready()
        self.v.connect()
        st = self.v.disconnect()
        self.assertEqual(st["state"], "disconnected")
        self.assertFalse(st["settings"]["enabled"])

    def test_connect_needs_settings(self):
        with self.assertRaises(server.ApiError):
            self.v.connect()

    def test_username_change_needs_password(self):
        self.ready()
        with self.assertRaises(server.ApiError):
            self.v.save_settings({"username": "other@example.com"})
        self.v.save_settings({"config": "TunnelBear United States.ovpn"})  # keeps password
        self.assertEqual(open(self.v.auth_file).read(), "me@example.com\npw 1\n")

    def test_killswitch_rules(self):
        self.v.save_settings({"killswitch": True})
        added = [c for c in self.runner.calls if c[0] == "iptables" and c[2] == "-A"]
        self.assertEqual(added[0][3:], ["QBT_VPN", "-m", "owner", "!", "--uid-owner", "1000", "-j", "RETURN"])
        self.assertEqual(added[-1][3:], ["QBT_VPN", "-j", "REJECT"])
        self.assertIn(["iptables", "-w", "-I", "OUTPUT", "1", "-j", "QBT_VPN"], self.runner.calls)
        rules = [c[3:] for c in added]
        self.assertIn(["QBT_VPN", "-p", "tcp", "--sport", "8090", "-j", "RETURN"], rules)  # WebUI answers
        self.assertIn(["QBT_VPN", "-d", "192.168.0.0/16", "-j", "RETURN"], rules)
        self.assertLess(rules.index(["QBT_VPN", "-d", "192.168.0.0/16", "-j", "RETURN"]),
                        rules.index(["QBT_VPN", "-j", "REJECT"]))
        self.runner.calls.clear()
        self.v.save_settings({"killswitch": False})
        self.assertIn(["iptables", "-w", "-X", "QBT_VPN"], self.runner.calls)
        self.assertFalse([c for c in self.runner.calls if c[2:3] == ["-A"]])

    def test_extra_lan_networks(self):
        self.v.config["lan_networks"] = ["100.64.0.0/10", "2001:db8::/48", "nonsense"]
        self.ready()
        self.v.save_settings({"killswitch": True})
        self.assertIn(["iptables", "-w", "-A", "QBT_VPN", "-d", "100.64.0.0/10", "-j", "RETURN"], self.runner.calls)
        self.assertIn(["ip6tables", "-w", "-A", "QBT_VPN", "-d", "2001:db8::/48", "-j", "RETURN"], self.runner.calls)
        self.v.connect()
        self.assertIn("route 100.64.0.0 255.192.0.0 net_gateway", open(self.v.active_file).read())

    def test_killswitch_refused_for_root(self):
        v = vpn.VpnManager(dict(self.cfg, uid=0), tempfile.mkdtemp(), self.runner)
        with self.assertRaises(server.ApiError):
            v.save_settings({"killswitch": True})


if __name__ == "__main__":
    unittest.main()
