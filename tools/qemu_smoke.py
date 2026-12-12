"""UEFI release checks. Run with --help for inputs. Each run uses a new directory."""
import argparse
import json
from pathlib import Path
import re
import secrets
import shutil
import subprocess

UNIT = """[Unit]
ConditionPathExists=!/etc/initrd-release
[Service]
ExecStart=/bin/bash -c "modprobe qemu_fw_cfg && bash /sys/firmware/qemu_fw_cfg/by_name/opt/furros/check/raw >/dev/ttyS0 2>&1"
"""
HEADER = """set -eu
echo QA_STARTED
trap 'echo QA_FAILED; systemctl poweroff' ERR
test -d /sys/firmware/efi
"""
CHECK = """
test ! -d /run/archiso
test -s /boot/vmlinuz-linux
test "$(cat /usr/lib/modules/$(uname -r)/pkgbase)" = linux
for attempt in {1..120}; do
    if systemctl is-active --quiet display-manager && loginctl list-sessions --no-legend | grep -Eq 'sddm|lightdm|gdm|greeter'; then
        break
    fi
    sleep 2
done
systemctl is-active display-manager
loginctl list-sessions --no-legend | grep -E 'sddm|lightdm|gdm|greeter'
"""


def install(offline):
    plan = dict(mode="whole", disk="/dev/vda", filesystem="ext4", username="furqa",
                password=secrets.token_hex(16), hostname="furqa", desktop="xfce",
                offline=offline, kernel="linux", apps=[], locale="en_US.UTF-8",
                ui_lang="en", timezone="UTC", layouts=["us"], autologin=False)
    network = 'test -z "$(ip route show default)"' if offline else "nm-online -q -t 120\nip route show default | grep default"
    return f"""
test -d /run/archiso
test "$(lsblk -dn -o SERIAL /dev/vda)" = FURROSQA
test "$(lsblk -nr -o NAME /dev/vda)" = vda
test -z "$(wipefs -n /dev/vda)"
{network}
python /usr/lib/furros/installer/backend.py <<'PLAN'
{json.dumps(plan)}
PLAN
"""


def boot(args, phase, script, iso=None):
    log = Path(phase + ".log")
    Path("guest.sh").write_text(HEADER + script + "\necho QA_OK\nsystemctl poweroff\n", newline="\n")
    cmd = ["qemu-system-x86_64", "-machine", "q35", "-accel", args.accel,
           "-cpu", "max" if args.accel == "tcg" else "host", "-smp", "2", "-m", "4096",
           "-display", "none", "-no-reboot", "-serial", "file:" + str(log),
           "-drive", f"if=pflash,format=raw,readonly=on,file={args.code}",
           "-drive", "if=pflash,format=raw,file=vars.fd",
           "-drive", "if=none,id=target,format=qcow2,file=disk.qcow2",
           "-device", "virtio-blk-pci,drive=target,serial=FURROSQA",
           "-nic", "none" if args.mode == "offline" else "user,model=virtio-net-pci",
           "-fw_cfg", "name=opt/furros/check,file=guest.sh"]
    if iso:
        cmd.extend(["-cdrom", str(iso), "-boot", "order=d"])
    if args.mode == "migration":
        cmd.extend(["-fw_cfg", f"name=opt/furros/migrate,file={args.migrator}"])
    for key, value in [("systemd.extra-unit.furros-qa.service", UNIT),
                       ("systemd.unit-dropin.multi-user.target", "[Unit]\nWants=furros-qa.service\n")]:
        Path(key).write_text(f"io.systemd.credential:{key}={value}", newline="\n")
        cmd.extend(["-smbios", f"type=11,path={key}"])
    print(phase, log.absolute(), flush=True)
    try:
        subprocess.run(cmd, check=True, timeout=args.timeout)
    except subprocess.TimeoutExpired:
        raise SystemExit(f"{phase} timed out. See {log}") from None
    finally:
        Path("guest.sh").unlink(missing_ok=True)
    console = log.read_text(encoding="utf-8", errors="replace")
    console = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", console)
    if "QA_OK" not in console.splitlines():
        raise SystemExit(f"{phase} failed. See {log}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["lite", "offline", "migration"])
    parser.add_argument("image", type=Path, help="release ISO or installed legacy FurrBoot qcow2")
    parser.add_argument("--code", required=True, type=Path, help="OVMF code")
    parser.add_argument("--vars", required=True, type=Path, help="matching template or legacy VM NVRAM")
    parser.add_argument("--migrator", type=Path, help="trusted standalone guided migration script")
    parser.add_argument("--accel", choices=["kvm", "tcg"], default="kvm")
    parser.add_argument("--timeout", type=int, default=5400, help="seconds per boot")
    args = parser.parse_args()
    if args.timeout <= 0:
        parser.error("--timeout must be positive")
    if args.mode == "migration" and not args.migrator:
        parser.error("migration requires --migrator")
    for path in (args.image, args.code, args.vars, args.migrator):
        if path and (not path.is_file() or "," in str(path)):
            parser.error(f"Expected a regular file without commas: {path}")
    if any(Path.cwd().iterdir()):
        parser.error("start in an empty directory")
    shutil.copyfile(args.vars, "vars.fd")
    create = ["qemu-img", "create", "-f", "qcow2"]
    if args.mode == "migration":
        subprocess.run(create + ["-F", "qcow2", "-b", str(args.image.resolve()), "disk.qcow2"], check=True)
        migrate = """
test ! -d /run/archiso
nm-online -q -t 120
cp /sys/firmware/qemu_fw_cfg/by_name/opt/furros/migrate/raw /run/migrate.sh
printf 'y\\ny\\n' | bash /run/migrate.sh
"""
        preflight = """
nm-online -q -t 120
pacman -Q furrboot
test ! -e /var/lib/furros-migration/4.3/guided-complete
bash /sys/firmware/qemu_fw_cfg/by_name/opt/furros/migrate/raw --check
"""
        boot(args, "migration-1", preflight + migrate)
        boot(args, "migration-2", migrate)
    else:
        subprocess.run(create + ["disk.qcow2", "40G"], check=True)
        boot(args, "install", install(args.mode == "offline"), args.image)
    checks = CHECK
    if args.mode == "offline":
        checks += "pacman -Q firefox xfce4-session\n"
    if args.mode == "migration":
        checks += "test -s /var/lib/furros-migration/4.3/guided-complete\npacman -Q furrboot\n"
    boot(args, "installed", checks)


if __name__ == "__main__":
    main()
