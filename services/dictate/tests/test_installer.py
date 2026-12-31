import hashlib
import json
from pathlib import Path
import os
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "install.sh"


class InstallerTests(unittest.TestCase):
    def run_installer(
        self,
        home: Path,
        model: Path,
        *arguments: str,
        install_root_override: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        environment = {
            **os.environ,
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "PI_DICTATE_INSTALL_ROOT": install_root_override or str(
                home / ".local/share/pi-dictate"
            ),
        }
        command = [str(SCRIPT), *arguments, "--dry-run"]
        if not any(action in arguments for action in ("uninstall", "check")):
            command.extend(("--model-source", str(model), "--model-sha256", hashlib.sha256(model.read_bytes()).hexdigest()))
        return subprocess.run(
            command,
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_dry_run_seeds_dictionary_and_installs_owned_unit_copies(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            model = home / "model.nemo"
            model.write_bytes(b"model")

            result = self.run_installer(home, model)

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("coding-terms.txt", result.stdout)
            self.assertIn("pi-dictate.socket", result.stdout)
            self.assertIn("install -m 0644", result.stdout)
            self.assertNotIn("ln -s", result.stdout)
            self.assertIn(".nemo.install.", result.stdout)
            self.assertIn("mv -f", result.stdout)
            self.assertIn("uv venv --relocatable", result.stdout)
            self.assertIn("uv sync --frozen --no-dev --no-editable", result.stdout)
            self.assertIn("--reinstall-package pi-dictate-service", result.stdout)
            self.assertIn("Would install pi-dictate", result.stdout)
            self.assertFalse((home / ".local/share/pi-dictate").exists())

    def test_ignores_dangerous_install_root_environment_override(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            model = home / "model.nemo"
            model.write_bytes(b"model")

            result = self.run_installer(
                home,
                model,
                "uninstall",
                install_root_override="/",
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(str(home / ".local/share/pi-dictate"), result.stdout)
            self.assertNotIn("rm -rf / ", result.stdout)

    def test_uninstall_refuses_to_disable_an_unmanaged_same_named_unit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            model = home / "model.nemo"
            model.write_bytes(b"model")
            unit = home / ".config/systemd/user/pi-dictate.socket"
            unit.parent.mkdir(parents=True)
            unit.write_text("[Socket]\nListenStream=/tmp/unrelated.sock\n", encoding="utf-8")

            result = self.run_installer(home, model, "uninstall")

            self.assertEqual(result.returncode, 1)
            self.assertIn("unmanaged systemd unit", result.stderr)
            self.assertNotIn("systemctl --user disable", result.stdout)
            self.assertEqual(
                unit.read_text(encoding="utf-8"),
                "[Socket]\nListenStream=/tmp/unrelated.sock\n",
            )

    def test_uninstall_refuses_a_modified_managed_unit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            model = home / "model.nemo"
            model.write_bytes(b"model")
            unit = home / ".config/systemd/user/pi-dictate.socket"
            unit.parent.mkdir(parents=True)
            unit.write_text(
                "# Managed by pi-dictate install.sh\n[Socket]\nListenStream=/tmp/tampered.sock\n",
                encoding="utf-8",
            )

            result = self.run_installer(home, model, "uninstall")

            self.assertEqual(result.returncode, 1)
            self.assertIn("unmanaged systemd unit", result.stderr)
            self.assertNotIn("systemctl --user disable", result.stdout)
            self.assertTrue(unit.exists())

    def test_reinstall_preserves_an_existing_host_dictionary(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            model = home / "model.nemo"
            model.write_bytes(b"model")
            dictionary = home / ".local/share/pi-dictate/config/coding-terms.txt"
            dictionary.parent.mkdir(parents=True)
            dictionary.write_text("my private term\n", encoding="utf-8")

            result = self.run_installer(home, model)

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Keeping existing coding dictionary", result.stdout)
            self.assertEqual(dictionary.read_text(encoding="utf-8"), "my private term\n")

    def test_tinyasr_dry_run_builds_the_runtime_without_nemo(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run(
                [str(SCRIPT), "install", "--adapter", "tinyasr", "--dry-run"],
                env={**os.environ, "HOME": directory},
                capture_output=True,
                text=True,
                check=False,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("with cargo", result.stdout)
            self.assertIn("models/tinyasr", result.stdout)
            self.assertNotIn("--extra local", result.stdout)
            self.assertNotIn("parakeet", result.stdout)

    def dry_run(self, home: str, *arguments: str) -> str:
        result = subprocess.run(
            [str(SCRIPT), "install", *arguments, "--dry-run"],
            env={**os.environ, "HOME": home},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_a_fresh_install_defaults_to_tinyasr(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            self.assertIn("models/tinyasr", self.dry_run(directory))

    def test_a_language_choice_selects_its_pack(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            self.assertIn("download the fr-de language pack", self.dry_run(directory, "--language", "fr"))

    def test_an_earlier_parakeet_archive_keeps_parakeet_without_a_configuration(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / ".local/share/pi-dictate/models/parakeet-tdt-0.6b-v3/parakeet-tdt-0.6b-v3.nemo"
            archive.parent.mkdir(parents=True)
            archive.write_bytes(b"model")

            output = self.dry_run(directory)

            self.assertNotIn("tinyasr", output)
            self.assertIn("--extra local", output)

    def test_check_and_uninstall_refuse_install_only_options(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            for arguments in (["check", "--mode", "clip"], ["uninstall", "--adapter", "tinyasr", "--dry-run"]):
                result = subprocess.run(
                    [str(SCRIPT), *arguments],
                    env={**os.environ, "HOME": directory},
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("is not valid for", result.stderr)

    def test_adapter_is_refused_for_cloud_backends(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            model = home / "model.nemo"
            model.write_bytes(b"model")

            result = self.run_installer(home, model, "--backend", "openai", "--adapter", "tinyasr")

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("only valid for the local backend", result.stderr)

    def test_switching_adapters_replaces_the_model_but_keeps_shared_settings(self) -> None:
        # Dry runs never write configuration, so run the installer's writer itself.
        writer = SCRIPT.read_text(encoding="utf-8").split("write_config() {", 1)[1]
        writer = writer.split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"

            def write(adapter: str) -> dict:
                subprocess.run(
                    ["python3", "-c", writer],
                    env={
                        **os.environ,
                        "HOME": directory,
                        "CONFIG_TO_WRITE": str(path),
                        "CONFIG_BACKEND": "local",
                        "CONFIG_ADAPTER": adapter,
                        "CONFIG_MODE": "clip" if adapter == "tinyasr" else "",
                        "CONFIG_LANGUAGE": "fr" if adapter == "tinyasr" else "",
                        "CONFIG_TINYASR_PACK": "fr-de" if adapter == "tinyasr" else "",
                        "CONFIG_MODEL_SHA256": ("a" if adapter == "tinyasr" else "b") * 64,
                    },
                    check=True,
                )
                written = json.loads(path.read_text(encoding="utf-8"))
                modes.append(written["mode"])
                return written["local"]

            modes: list[str] = []

            parakeet = write("nemo-parakeet")
            tinyasr = write("tinyasr")
            restored = write("nemo-parakeet")

            self.assertTrue(tinyasr["modelPath"].endswith("fr-de.tzf"))
            self.assertEqual(tinyasr["language"], "fr")
            self.assertNotIn("language", restored)
            self.assertEqual(tinyasr["modelSha256"], "a" * 64)
            self.assertEqual(tinyasr["termsPath"], parakeet["termsPath"])
            self.assertEqual(restored, parakeet)
            # Realtime unless chosen otherwise, and a choice survives reinstalls.
            self.assertEqual(modes, ["realtime", "clip", "clip"])


if __name__ == "__main__":
    unittest.main()
