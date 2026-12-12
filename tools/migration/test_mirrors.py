import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/installer"))

import migrate
import mirrors


CORE = "[core]\nInclude = /etc/pacman.d/mirrorlist\n"
EXTRA = "[extra]\nSigLevel = PackageRequired\n"
STOCK_CONFIG = "[options]\nArchitecture = auto\n" + CORE + EXTRA


class ArchMirrorTests(unittest.TestCase):
    def test_stalled_repository_falls_back_and_verifies_next_mirror(self):
        calls = []

        def run(*cmd):
            if cmd[0] == "bsdtar":
                return migrate.TARGET_VERSION
            self.assertEqual(cmd[0], "curl")
            self.assertIn("--speed-time", cmd)
            self.assertIn("--speed-limit", cmd)
            self.assertIn("--max-time", cmd)
            calls.append(cmd[-1])
            if cmd[-1].startswith("https://slow/"):
                raise migrate.MigrationError("transfer stalled")

        targets = {"furros-branding": ("1", "branding.pkg.tar.zst")}
        with (tempfile.TemporaryDirectory() as directory,
              patch.object(migrate, "run", side_effect=run),
              patch.object(migrate, "read_database", return_value=targets),
              patch.object(migrate, "verify") as verify):
            url, repo, _ = migrate.download_repository(
                ["https://slow", "https://fast"], Path(directory), "keys", "fingerprint")
            self.assertEqual(url, "https://fast")
            self.assertEqual(calls[0], "https://slow/furros.db")
            self.assertEqual([call.args[-1] for call in verify.call_args_list],
                             [repo / "furros.db", repo / "branding.pkg.tar.zst"])

    def test_installer_and_migrator_rank_reachable_mirrors(self):
        fastly, yandex, berlin, warsaw, geo = migrate.ARCH_MIRRORS
        times = {fastly: 0.30, yandex: 0.16, berlin: None, warsaw: 0.42, geo: None}
        with patch.object(mirrors, "probe", side_effect=times.get):
            ranked = mirrors.rank_mirrors(migrate.ARCH_MIRRORS)
            self.assertEqual(ranked, [yandex, fastly, warsaw])
            with tempfile.TemporaryDirectory() as directory:
                mirrorlist = Path(directory) / "mirrorlist"
                mirrorlist.write_text(
                    f"Server = {geo}\nServer = {fastly}\nServer = {yandex}\n", encoding="utf-8"
                )
                self.assertEqual(mirrors.prioritize_mirrorlist(mirrorlist), 2)
                self.assertEqual(
                    mirrorlist.read_text(encoding="utf-8").splitlines(),
                    [f"Server = {yandex}", f"Server = {fastly}", "", f"Server = {geo}"],
                )

    def test_stock_config_retains_its_sources_and_signature_policy(self):
        fastly, yandex, _, _, geo = migrate.ARCH_MIRRORS
        config = migrate.arch_mirror_config(STOCK_CONFIG, [yandex, fastly], [geo])
        self.assertIn(f"[core]\nServer = {yandex}\nServer = {fastly}\n"
                      f"Include = /etc/pacman.d/mirrorlist\nServer = {geo}\n", config)
        self.assertIn(f"[extra]\nServer = {yandex}\nServer = {fastly}\n"
                      f"SigLevel = PackageRequired\nServer = {geo}\n", config)

    def test_legacy_config_keeps_all_candidates_when_probes_fail(self):
        with patch.object(mirrors, "probe", return_value=None):
            self.assertEqual(mirrors.rank_mirrors(migrate.ARCH_MIRRORS), [])
        config = migrate.legacy_arch_config(STOCK_CONFIG + "[multilib]\n")
        servers = "".join(f"Server = {server}\n" for server in migrate.ARCH_MIRRORS)
        for repo in ("core", "extra", "multilib"):
            self.assertIn(f"[{repo}]\n{servers}", config)
        self.assertNotIn("[multilib]", migrate.legacy_arch_config(STOCK_CONFIG))


class MigrationOutputTests(unittest.TestCase):
    def test_command_output_can_contain_an_old_locale(self):
        output = migrate.run(sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'uid: \\xdf')")
        self.assertEqual(output, "uid: �")

    def test_revoked_key_search_reads_fingerprint_records(self):
        with patch.object(migrate, "run", return_value=f"uid:::::::::{migrate.REVOKED}:\n"):
            self.assertFalse(migrate.has_system_key(migrate.REVOKED))
        with patch.object(migrate, "run", return_value=f"fpr:::::::::{migrate.REVOKED}:\n"):
            self.assertTrue(migrate.has_system_key(migrate.REVOKED))


if __name__ == "__main__":
    unittest.main()
