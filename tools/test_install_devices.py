import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src/installer"))
import backend


class InstallationDeviceTests(unittest.TestCase):
    def setUp(self):
        dry = patch.object(backend, "DRY", False)
        dry.start()
        self.addCleanup(dry.stop)
        self.info = {"maj:min": "8:0", "partuuid": None, "size": 107374182400, "type": "disk"}

    def test_decimal_20gb_stops_before_wipe(self):
        plan = {"mode": "whole", "disk": "/dev/sda"}
        info = {**self.info, "size": 20_000_000_000}
        with (patch.object(backend, "device_info", return_value=info),
              patch.object(backend, "run", return_value="44"),
              patch.object(backend, "release_disk") as release_disk):
            backend.capture_installation_devices(plan)
            with self.assertRaises(backend.InstallError):
                backend.partition(plan)
        release_disk.assert_not_called()

    def test_replacement_at_same_disk_path_stops_before_wipe(self):
        plan = {"mode": "whole", "disk": "/dev/sda"}
        with (patch.object(backend, "device_info", return_value=self.info),
              patch.object(backend, "run", side_effect=["44", "45"]),
              patch.object(backend, "release_disk") as release_disk):
            backend.capture_installation_devices(plan)
            with self.assertRaisesRegex(backend.InstallError, "/dev/sda"):
                backend.partition(plan)
        release_disk.assert_not_called()

    def test_manual_replacement_of_boot_partition_is_rejected(self):
        plan = {"mode": "manual", "root_part": "/dev/sda1", "esp": "/dev/sdb1",
                "boot_part": "/dev/sda2", "encrypt": True}
        def info(device):
            return {**self.info, "type": "part", "partuuid": partitions[device]}

        partitions = {"/dev/sda1": "root", "/dev/sdb1": "efi", "/dev/sda2": "boot"}
        with (patch.object(backend, "device_info", side_effect=info),
              patch.object(backend, "run", return_value="44")):
            backend.capture_installation_devices(plan)
            backend.verify_installation_devices(plan)
            partitions["/dev/sda2"] = "replacement"
            with self.assertRaisesRegex(backend.InstallError, "/dev/sda2"):
                backend.verify_installation_devices(plan)

    def test_alongside_checks_the_windows_partition(self):
        plan = {"mode": "alongside", "disk": "/dev/sda", "esp": "/dev/sda1",
                "shrink": {"part": "/dev/sda3"}}
        with patch.object(backend, "installation_device_identity", return_value=(44,)):
            backend.capture_installation_devices(plan)
        self.assertEqual(list(plan["_target_identities"]), ["/dev/sda", "/dev/sda1", "/dev/sda3"])

    def test_disappeared_device_gets_a_specific_error(self):
        with patch.object(backend, "run", side_effect=OSError("device is gone")):
            with self.assertRaisesRegex(backend.InstallError, "/dev/sda"):
                backend.installation_device_identity("/dev/sda")

    def test_dry_run_does_not_inspect_devices(self):
        with (patch.object(backend, "DRY", True),
              patch.object(backend, "installation_device_identity") as identity):
            backend.capture_installation_devices({"mode": "whole", "disk": "/dev/fake"})
            backend.verify_installation_devices({})
        identity.assert_not_called()


if __name__ == "__main__":
    unittest.main()
