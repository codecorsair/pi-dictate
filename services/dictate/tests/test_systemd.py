from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from pi_dictate_service.config import ConfigError
from pi_dictate_service.startup import validate_startup


REPOSITORY_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPOSITORY_ROOT / "services/dictate/install.sh"


class SystemdProfileTests(unittest.TestCase):
    def run_install(self, home: Path, fake_bin: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
        environment = {
            **os.environ,
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "PATH": f"{fake_bin}:{os.environ['PATH']}",
        }
        return subprocess.run(
            [str(SCRIPT), *arguments],
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )

    def make_fake_bin(self, root: Path) -> Path:
        fake_bin = root / "bin"
        fake_bin.mkdir()
        uv = fake_bin / "uv"
        # Match uv sync's contract so transactional environment swapping is
        # exercised without installing dependencies.
        uv.write_text(
            "#!/bin/sh\nmkdir -p \"$UV_PROJECT_ENVIRONMENT\"\nexit 0\n",
            encoding="utf-8",
        )
        uv.chmod(0o755)
        systemctl = fake_bin / "systemctl"
        systemctl.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        systemctl.chmod(0o755)
        return fake_bin

    def test_generated_cloud_dropin_replaces_offline_network_restrictions(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            home.mkdir()
            fake_bin = self.make_fake_bin(root)
            key = root / "key"
            key.write_text("test-key", encoding="utf-8")

            result = self.run_install(
                home, fake_bin, "install", "--backend", "openai", "--api-key-file", str(key)
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            dropin = (
                home / ".config/systemd/user/pi-dictate.service.d/"
                "10-pi-dictate-network.conf"
            ).read_text(encoding="utf-8")
            self.assertIn("Environment=PI_DICTATE_NETWORK_MODE=cloud", dropin)
            self.assertIn(
                "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6", dropin
            )
            self.assertIn("IPAddressDeny=", dropin)
            self.assertNotIn("IPAddressDeny=any", dropin)
            self.assertNotIn("HF_HUB_OFFLINE=1", dropin)
            self.assertIn(
                f'BindReadOnlyPaths="{home}/.config/pi-dictate/credentials/openai-api-key"',
                dropin,
            )
            self.assertIn(
                f'BindReadOnlyPaths="{home}/.local/share/pi-dictate/config/coding-terms.txt"',
                dropin,
            )

    def test_cloud_policy_rejects_network_and_syscall_tampering(self) -> None:
        for backend in ("meta", "openai"):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                home = root / "home"
                home.mkdir()
                fake_bin = self.make_fake_bin(root)
                key = root / "key"
                key.write_text("test-key", encoding="utf-8")
                result = self.run_install(
                    home, fake_bin, "install", "--backend", backend, "--api-key-file", str(key)
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                dropin = (
                    home / ".config/systemd/user/pi-dictate.service.d/"
                    "10-pi-dictate-network.conf"
                )
                policy = dropin.read_text(encoding="utf-8")
                environment = {
                    "HOME": str(home),
                    "XDG_CONFIG_HOME": str(home / ".config"),
                    "PI_DICTATE_CONFIG_PATH": str(home / ".config/pi-dictate/config.json"),
                    "PI_DICTATE_DEPENDENCY_PROFILE_PATH": str(
                        home / ".local/share/pi-dictate/.dependency-profile"
                    ),
                    "PI_DICTATE_NETWORK_MODE": "cloud",
                }
                with patch.dict(os.environ, environment, clear=False):
                    validate_startup()
                    result = self.run_install(home, fake_bin, "check")
                    self.assertEqual(result.returncode, 0, result.stderr)
                    for addition in (
                        "IPAddressAllow=any\n",
                        "SystemCallFilter=\nSystemCallFilter=~listen\n",
                        "SystemCallFilter=\nSystemCallFilter=~bind\n",
                        "SystemCallFilter=\n",
                        "SystemCallFilter=\nPrivateNetwork=yes\n",
                    ):
                        with self.subTest(addition=addition):
                            dropin.write_text(policy + addition, encoding="utf-8")
                            result = self.run_install(home, fake_bin, "check")
                            self.assertNotEqual(result.returncode, 0)
                            self.assertIn("expected managed policy", result.stderr)
                            with self.assertRaisesRegex(ConfigError, "expected managed policy"):
                                validate_startup()

    def test_startup_requires_the_exact_validation_command(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            home.mkdir()
            fake_bin = self.make_fake_bin(root)
            key = root / "key"
            key.write_text("test-key", encoding="utf-8")
            result = self.run_install(
                home, fake_bin, "install", "--backend", "meta", "--api-key-file", str(key)
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            environment = {
                "HOME": str(home),
                "XDG_CONFIG_HOME": str(home / ".config"),
                "PI_DICTATE_CONFIG_PATH": str(home / ".config/pi-dictate/config.json"),
                "PI_DICTATE_DEPENDENCY_PROFILE_PATH": str(
                    home / ".local/share/pi-dictate/.dependency-profile"
                ),
                "PI_DICTATE_NETWORK_MODE": "cloud",
            }
            with patch.dict(os.environ, environment, clear=False):
                validate_startup()
                service = home / ".config/systemd/user/pi-dictate.service"
                text = service.read_text(encoding="utf-8")
                service.write_text(
                    "\n".join(
                        "ExecStartPre=/bin/true" if line.startswith("ExecStartPre=") else line
                        for line in text.splitlines()
                    ) + "\n",
                    encoding="utf-8",
                )
                with self.assertRaisesRegex(ConfigError, "hardening"):
                    validate_startup()

    def test_startup_rejects_a_world_writable_socket_unit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            home.mkdir()
            fake_bin = self.make_fake_bin(root)
            key = root / "key"
            key.write_text("test-key", encoding="utf-8")
            result = self.run_install(
                home, fake_bin, "install", "--backend", "meta", "--api-key-file", str(key)
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            environment = {
                "HOME": str(home),
                "XDG_CONFIG_HOME": str(home / ".config"),
                "PI_DICTATE_CONFIG_PATH": str(home / ".config/pi-dictate/config.json"),
                "PI_DICTATE_DEPENDENCY_PROFILE_PATH": str(
                    home / ".local/share/pi-dictate/.dependency-profile"
                ),
                "PI_DICTATE_NETWORK_MODE": "cloud",
            }
            socket_unit = home / ".config/systemd/user/pi-dictate.socket"
            socket_unit.write_text(
                socket_unit.read_text(encoding="utf-8").replace(
                    "SocketMode=0600", "SocketMode=0666"
                ),
                encoding="utf-8",
            )

            with patch.dict(os.environ, environment, clear=False):
                with self.assertRaisesRegex(ConfigError, "socket systemd policy"):
                    validate_startup()

    def test_configured_local_policy_and_custom_paths_are_validated(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            home.mkdir()
            fake_bin = self.make_fake_bin(root)
            source = root / "source.nemo"
            source.write_bytes(b"model")
            digest = hashlib.sha256(source.read_bytes()).hexdigest()
            result = self.run_install(
                home,
                fake_bin,
                "install",
                "--backend",
                "local",
                "--model-source",
                str(source),
                "--model-sha256",
                digest,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            custom_model = home / "custom model.nemo"
            custom_terms = home / "custom terms.txt"
            custom_model.write_bytes(source.read_bytes())
            custom_terms.write_text("JSON\n", encoding="utf-8")
            config_path = home / ".config/pi-dictate/config.json"
            config = json.loads(config_path.read_text(encoding="utf-8"))
            config["local"]["modelPath"] = str(custom_model)
            config["local"]["termsPath"] = str(custom_terms)
            config_path.write_text(json.dumps(config), encoding="utf-8")
            config_path.chmod(0o600)

            result = self.run_install(home, fake_bin, "configure", "--backend", "local")

            self.assertEqual(result.returncode, 0, result.stderr)
            dropin_path = (
                home / ".config/systemd/user/pi-dictate.service.d/"
                "10-pi-dictate-network.conf"
            )
            dropin = dropin_path.read_text(encoding="utf-8")
            self.assertEqual(
                [line for line in dropin.splitlines() if line.startswith("SystemCallFilter=")],
                ["SystemCallFilter="],
            )
            self.assertIn("PrivateNetwork=yes", dropin.splitlines())
            self.assertIn(f'BindReadOnlyPaths="{custom_model}"', dropin)
            self.assertIn(f'BindReadOnlyPaths="{custom_terms}"', dropin)
            environment = {
                "HOME": str(home),
                "XDG_CONFIG_HOME": str(home / ".config"),
                "PI_DICTATE_CONFIG_PATH": str(config_path),
                "PI_DICTATE_DEPENDENCY_PROFILE_PATH": str(
                    home / ".local/share/pi-dictate/.dependency-profile"
                ),
                "PI_DICTATE_NETWORK_MODE": "offline",
            }
            with patch.dict(os.environ, environment, clear=False):
                validate_startup()
                result = self.run_install(home, fake_bin, "check")
                self.assertEqual(result.returncode, 0, result.stderr)
                mutations = {
                    "legacy local policy": dropin.replace(
                        "SystemCallFilter=\nPrivateNetwork=yes\n", ""
                    ),
                    "missing inherited filter reset": dropin.replace(
                        "SystemCallFilter=\n", ""
                    ),
                    "bind and listen denial reintroduced": dropin.replace(
                        "SystemCallFilter=\n",
                        "SystemCallFilter=\nSystemCallFilter=~bind listen\n",
                    ),
                    "listen denial reintroduced": dropin.replace(
                        "SystemCallFilter=\n", "SystemCallFilter=\nSystemCallFilter=~listen\n"
                    ),
                    "network isolation removed": dropin.replace("PrivateNetwork=yes\n", ""),
                    "network isolation disabled": dropin.replace(
                        "PrivateNetwork=yes\n", "PrivateNetwork=no\n"
                    ),
                    "appended isolation override": dropin + "PrivateNetwork=no\n",
                    "IP networking permitted": dropin.replace("IPAddressDeny=any\n", "IPAddressDeny=\n"),
                    "IP sockets permitted": dropin.replace(
                        "RestrictAddressFamilies=AF_UNIX\n",
                        "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6\n",
                    ),
                }
                for name, policy in mutations.items():
                    with self.subTest(policy=name):
                        dropin_path.write_text(policy, encoding="utf-8")
                        result = self.run_install(home, fake_bin, "check")
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn("expected managed policy", result.stderr)
                        with self.assertRaisesRegex(ConfigError, "expected managed policy"):
                            validate_startup()
                dropin_path.write_text(dropin, encoding="utf-8")
                extra_dropin = dropin_path.parent / "20-disable-isolation.conf"
                extra_dropin.write_text("[Service]\nPrivateNetwork=no\n", encoding="utf-8")
                with self.assertRaisesRegex(ConfigError, "unexpected systemd drop-in"):
                    validate_startup()


if __name__ == "__main__":
    unittest.main()
