#!/usr/bin/env python3
"""Verify and migrate a supported FurrOS installation from a signed release bundle."""

import argparse
import codecs
import fcntl
import json
import logging
import os
from pathlib import Path, PurePosixPath
import pwd
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from mirrors import rank_mirrors
from repo_urls import mirrorlist_text, repository_urls


CONF = Path("/etc/pacman.conf")
KEYRINGS = Path("/usr/share/pacman/keyrings")
MIRRORLIST = Path("/etc/pacman.d/furros-mirrorlist")
STATE = Path("/var/lib/furros-migration/4.3")
TARGET_VERSION = "1.0-beta.4.3"
BUILD_VERSION = "usr/share/furros/build-version"
PREVIOUS_BOOT_STATE = Path("/var/lib/furros-migration/4.2/legacy-boot")
LOG_DIR = Path("/var/log/furros-migration")
FURROS_SETTINGS = Path("/etc/furros/settings.conf")
EFI = Path("/sys/firmware/efi")
LOG = logging.getLogger("furros.migration")
REVOKED = "6D7CF8FE1B59637ACAA90BF66FA5E284DD02E46E"
PACKAGES = (
    "furros-keyring", "furros-mirrorlist", "furros-branding", "furros-wallpapers",
    "furros-staya", "furros-academy", "furros-drivers",
)
ARCH_REPOS = {"core", "extra", "multilib"}
ARCH_MIRRORS = (
    "https://fastly.mirror.pkgbuild.com/$repo/os/$arch",
    "https://mirror.yandex.ru/archlinux/$repo/os/$arch",
    "https://berlin.mirror.pkgbuild.com/$repo/os/$arch",
    "https://warsaw.mirror.pkgbuild.com/$repo/os/$arch",
    "https://geo.mirror.pkgbuild.com/$repo/os/$arch",
)
LEGACY_BOOT_PACKAGES = re.compile(r"^(furrboot|linux-furros|linux-cachyos)")
UNTESTED_PACKAGES = re.compile(r"^(deepin|dde-)")
NVIDIA_PACKAGES = re.compile(r"^(?:lib32-)?nvidia(?:$|-)")
NVIDIA_USERSPACE_PACKAGES = {"nvidia-utils", "nvidia-settings", "nvidia-prime", "lib32-nvidia-utils"}
NVIDIA_DKMS_PACKAGE = re.compile(r"nvidia(?:-[a-z0-9]+)*-dkms")
NVIDIA_RUNTIME_PACKAGE = re.compile(r"(?:lib32-)?nvidia(?:-[a-z0-9]+)*-utils")
DESKTOP_PREFERENCES = {"etc/xdg/kcminputrc", "etc/xdg/konsolerc", "etc/xdg/ksplashrc"}
FIREFOX_POLICIES = "etc/firefox/policies/policies.json"
SECTION = re.compile(r"(?m)^[ \t]*\[([^\]\n]+)\][ \t]*(?:\#.*)?$")


class MigrationError(Exception):
    pass


GUIDED = False
COLOR = sys.stdout.isatty() and os.environ.get("TERM") != "dumb" and "NO_COLOR" not in os.environ


def progress(stage, percent, message):
    if not GUIDED:
        return
    filled = percent // 5
    bar = "█" * filled + "░" * (20 - filled)
    bar = f"\033[38;5;213m{bar}\033[0m" if COLOR else bar
    print(f"🐾 {stage:<11} {bar} {percent:3}%  {message}", flush=True)


def report(message):
    if GUIDED:
        LOG.info("%s", message)
    else:
        print(message, flush=True)


def guided_backup():
    snapshot = STATE / "guided-snapshot"
    if snapshot.is_file():
        print(f"🐾 Ранее созданный снимок Snapper №{snapshot.read_text().strip()}.", flush=True)
        return
    root = run("findmnt", "-rn", "--target", "/", "--output", "SOURCE,FSTYPE").strip()
    database = run("findmnt", "-rn", "--target", "/var/lib/pacman", "--output", "SOURCE,FSTYPE").strip()
    config = Path("/etc/snapper/configs/root")
    if (root == database and root.endswith(" btrfs") and shutil.which("snapper")
            and config.is_file() and re.search(r'(?m)^SUBVOLUME="/"\s*$', config.read_text())):
        number = run("snapper", "-c", "root", "create", "--print-number",
                     "--description", "Before FurrOS 4.3 migration").strip()
        if not number.isdecimal():
            raise MigrationError("Snapper did not return a snapshot number.")
        atomic_text(snapshot, number + "\n")
        print(f"🐾 Создан снимок Snapper №{number}.", flush=True)
    else:
        answer = input("Автоснимок недоступен. Есть полная резервная копия системы? [д/Н] ")
        if answer.strip().lower() not in {"д", "да", "y", "yes"}:
            raise MigrationError("Создайте резервную копию и повторите запуск.")


def apply_packages(config, operation, *packages, total=0):
    if GUIDED:
        run("env", "LC_ALL=C", "pacman", "--config", str(config), "--noconfirm",
            operation, *packages, capture=False, package_total=total)
    else:
        run("pacman", "--config", str(config), operation, *packages, capture=False)


def run(*args, capture=True, package_total=0):
    LOG.info("Run: %s", shlex.join(args))
    if not capture and LOG.handlers:
        # Keep prompts visible even when the child has not printed a newline.
        with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              stdin=subprocess.DEVNULL if GUIDED else None) as process:
            decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            handler = LOG.handlers[0]
            buffered = ""
            changed = previous = 0
            while chunk := process.stdout.read1(65536):
                output = decoder.decode(chunk)
                if not GUIDED:
                    sys.stdout.write(output)
                    sys.stdout.flush()
                handler.stream.write(output)
                handler.flush()
                if package_total:
                    *lines, buffered = (buffered + output).split("\n")
                    changed += sum(bool(re.match(
                        r"^\s*(?:\(\s*\d+/\s*\d+\)\s*)?(?:installing|upgrading|reinstalling|downgrading) ",
                        line,
                    )) for line in lines)
                    percent = min(99, 100 * changed // package_total)
                    if percent > previous and (percent >= previous + 5 or percent == 99):
                        progress("Установка", percent, f"Обработано пакетов: {changed}/{package_total}")
                        previous = percent
            tail = decoder.decode(b"", final=True)
            if tail:
                if not GUIDED:
                    sys.stdout.write(tail)
                handler.stream.write(tail)
            code = process.wait()
        LOG.info("Exit %d: %s", code, args[0])
        if code:
            raise MigrationError(f"{args[0]} failed ({code}). See the migration log.")
        return ""
    result = subprocess.run(args, encoding="utf-8", errors="replace", stdout=subprocess.PIPE if capture else None,
                            stderr=subprocess.PIPE if capture else None, check=False)
    if result.stdout:
        LOG.debug("stdout:\n%s", result.stdout.rstrip())
    if result.stderr:
        LOG.debug("stderr:\n%s", result.stderr.rstrip())
    LOG.info("Exit %d: %s", result.returncode, args[0])
    if result.returncode:
        raise MigrationError(f"{args[0]} failed ({result.returncode}): {(result.stderr or '').strip()}")
    return result.stdout or ""


def has_system_key(fingerprint):
    listing = run("gpg", "--no-options", "--batch", "--homedir", "/etc/pacman.d/gnupg",
                  "--with-colons", "--fingerprint", "--list-keys")
    return any(len(fields) > 9 and fields[0] == "fpr" and fields[9].upper() == fingerprint
               for fields in (line.split(":") for line in listing.splitlines()))


def fetch(url, target):
    run("curl", "--fail", "--silent", "--show-error", "--location", "--proto", "=https",
        "--proto-redir", "=https", "--connect-timeout", "15", "--speed-limit", "1024",
        "--speed-time", "60", "--max-time", "1800", "--retry", "2", "--retry-max-time", "1800",
        "--output", str(target), url)


def verify(gnupg, fingerprint, target):
    status = run("gpg", "--no-options", "--batch", "--homedir", str(gnupg), "--no-auto-key-retrieve",
                 "--assert-signer", fingerprint, "--status-fd", "1", "--verify", str(target) + ".sig", str(target))
    records = {line.split()[1] for line in status.splitlines() if line.startswith("[GNUPG:] ")}
    if "VALIDSIG" not in records or {"EXPSIG", "EXPKEYSIG", "REVKEYSIG"} & records:
        raise MigrationError(f"Expired, revoked or invalid signature for {target.name}.")


def repo_block(server):
    return f"\n[furros]\nSigLevel = PackageRequired DatabaseRequired TrustedOnly\nServer = {server}\n"


def clean_config(original):
    sections = list(SECTION.finditer(original))
    own = [i for i, match in enumerate(sections) if match[1] == "furros"]
    if len(own) > 1:
        raise MigrationError("More than one [furros] section in /etc/pacman.conf.")
    if not own:
        return original
    i = own[0]
    stop = sections[i + 1].start() if i + 1 < len(sections) else len(original)
    return original[:sections[i].start()] + original[stop:]


def arch_transaction_config(config):
    sections = list(SECTION.finditer(config))
    for index in range(len(sections) - 1, -1, -1):
        section = sections[index]
        if section[1] in ARCH_REPOS or section[1] == "options":
            continue
        LOG.info("Skipping third-party repository [%s] for this migration transaction", section[1])
        end = sections[index + 1].start() if index + 1 < len(sections) else len(config)
        config = config[:section.start()] + config[end:]
    return config


def arch_mirror_config(config, ranked, fallback):
    """Add candidates to the transaction while retaining the installed Arch sources."""
    preferred = "".join(f"Server = {server}\n" for server in ranked)
    remaining = "".join(f"Server = {server}\n" for server in fallback)
    sections = list(SECTION.finditer(config))
    for index in reversed(range(len(sections))):
        section = sections[index]
        if section[1] not in ARCH_REPOS:
            continue
        end = sections[index + 1].start() if index + 1 < len(sections) else len(config)
        body = config[section.end():end].strip("\n")
        config = config[:section.end()] + "\n" + preferred + body + "\n" + remaining + config[end:]
    return config


def migration_profile(installed, repositories, pending, force_legacy=False):
    legacy_boot = any(LEGACY_BOOT_PACKAGES.match(name) for name in installed)
    if force_legacy or pending or legacy_boot or any(name.startswith("cachyos") for name in repositories):
        return "legacy"
    return "arch"


def uses_nvidia_dkms(installed):
    return any(NVIDIA_DKMS_PACKAGE.fullmatch(name) for name in installed)


def nvidia_kernel_packages(installed):
    return {name for name in installed
            if NVIDIA_PACKAGES.match(name) and name not in NVIDIA_USERSPACE_PACKAGES
            and not NVIDIA_RUNTIME_PACKAGE.fullmatch(name)}


def verify_nvidia_kernel(installed, rebuild=False):
    drivers = nvidia_kernel_packages(installed)
    if not drivers:
        return False
    uses_dkms = uses_nvidia_dkms(installed)
    kernels = sorted(
        entry.parent.name for entry in Path("/usr/lib/modules").glob("*/pkgbase")
        if entry.read_text(encoding="utf-8").strip() == "linux"
        and run("pacman", "-Qqo", str(entry)).strip() == "linux"
    )
    if len(kernels) != 1:
        raise MigrationError("Could not identify one installed stock Arch linux kernel for NVIDIA.")
    kernel = kernels[0]
    if uses_dkms:
        headers = Path("/usr/lib/modules") / kernel / "build"
        if not (headers / "Makefile").is_file():
            raise MigrationError("NVIDIA DKMS requires the matching Arch linux-headers package.")

    def module_matches():
        try:
            vermagic = run("modinfo", "-k", kernel, "-F", "vermagic", "nvidia").split()
        except MigrationError:
            return False
        return bool(vermagic and vermagic[0] == kernel)

    rebuilt = not module_matches()
    if rebuilt:
        if not rebuild or not uses_dkms:
            raise MigrationError(f"NVIDIA has no matching module for Arch linux {kernel}. Keep the current kernel.")
        try:
            run("dkms", "autoinstall", "-k", kernel, capture=False)
        except MigrationError as error:
            raise MigrationError(f"DKMS failed for Arch linux {kernel}. Keep the current kernel. {error}") from error
        if not module_matches():
            raise MigrationError(f"DKMS did not produce an NVIDIA module for Arch linux {kernel}. Keep the current kernel.")
    LOG.info("Verified NVIDIA module for Arch linux %s: %s", kernel, ", ".join(sorted(drivers)))
    return rebuilt


def machine(from_legacy=False):
    release = Path("/etc/os-release").read_text(encoding="utf-8")
    for line in release.splitlines():
        if line.partition("=")[0] in {"ID", "VERSION", "VERSION_ID", "BUILD_ID", "IMAGE_VERSION"}:
            LOG.info("Installed release: %s", line)
    if os.uname().machine != "x86_64" or not re.search(r'(?m)^ID=(?:"furros"|furros)$', release):
        raise MigrationError("Only installed FurrOS on x86_64 is supported.")
    if Path("/run/archiso").exists() or Path("/var/lib/pacman/db.lck").exists():
        raise MigrationError("Use the installed system and close other Pacman processes first.")
    if PREVIOUS_BOOT_STATE.is_file() and PREVIOUS_BOOT_STATE.read_text(encoding="utf-8").strip() != "complete":
        raise MigrationError("Finish the in-progress FurrOS 4.2 boot transition before migrating to 4.3.")
    installed = dict(line.split(maxsplit=1) for line in run("pacman", "-Q").splitlines())
    unsupported = [name for name in installed if UNTESTED_PACKAGES.match(name)]
    repositories = run("pacman-conf", "--repo-list").splitlines()
    pending = (STATE / "legacy-boot").exists()
    legacy_profile = migration_profile(installed, repositories, pending, from_legacy) == "legacy"
    nvidia = {name for name in installed if NVIDIA_PACKAGES.match(name)}
    legacy = [name for name in installed if LEGACY_BOOT_PACKAGES.match(name)]
    if Path("/usr/local/bin/furrboot-update").exists() or Path("/usr/bin/furrboot-update").exists():
        legacy.append("FurrBoot")
    if not legacy_profile:
        unsupported.extend(legacy)
    if unsupported:
        raise MigrationError("Untested bootloader, kernel, desktop or driver: " + ", ".join(sorted(set(unsupported))))
    if not legacy_profile and not {"linux", "grub"} <= set(installed):
        raise MigrationError("This migration requires the stock Arch linux kernel and GRUB.")
    if nvidia_kernel_packages(installed):
        if uses_nvidia_dkms(installed):
            for command in ("dkms", "modinfo"):
                if not shutil.which(command):
                    raise MigrationError(f"NVIDIA DKMS migration needs {command}.")
            LOG.info("NVIDIA DKMS detected. The plan includes Arch linux-headers and verifies the module before reboot.")
        else:
            verify_nvidia_kernel(installed)
    elif Path("/sys/module/nvidia").is_dir():
        raise MigrationError("The NVIDIA kernel module is loaded without a supported driver package.")
    elif nvidia:
        LOG.info("Keeping NVIDIA userspace packages with no active NVIDIA kernel driver: %s", ", ".join(sorted(nvidia)))
    if legacy_profile:
        LOG.info("Legacy boot packages preserved for recovery: %s", ", ".join(sorted(set(legacy))) or "none")
    return installed, legacy_profile


def verify_stock_boot(boot_hint="Select Standard kernel in the FurrBoot menu and run migration again."):
    kernel = os.uname().release
    pkgbase = Path("/usr/lib/modules") / kernel / "pkgbase"
    if not pkgbase.is_file() or pkgbase.read_text(encoding="utf-8").strip() != "linux":
        raise MigrationError(boot_hint)
    if run("pacman", "-Qqo", str(pkgbase)).strip() != "linux":
        raise MigrationError("The running kernel's files do not belong to Arch's linux package.")
    LOG.info("Verified running stock linux kernel %s", kernel)


def firmware_boot_records():
    if not EFI.is_dir():
        raise MigrationError(
            "Linux does not expose UEFI firmware. Boot the installed system from its FurrBoot UEFI entry "
            "and check whether noefi or efi=noruntime is set in /proc/cmdline."
        )
    variables = EFI / "efivars"
    try:
        return run("efibootmgr", "-v")
    except MigrationError as error:
        if not variables.is_dir():
            raise MigrationError(
                "UEFI was detected, but the kernel did not expose efivarfs. "
                "Check whether noefi or efi=noruntime is set in /proc/cmdline."
            ) from error
        if variables.is_mount():
            raise MigrationError("UEFI was detected, but efibootmgr could not read its variables. "
                                 "See the migration log.") from error

    # A private, read-only mount also works in --check without changing the host's mount table.
    try:
        return run("unshare", "--mount", "--propagation", "private", "--", "/bin/sh", "-ec",
                   'mount -t efivarfs -o ro,nosuid,nodev,noexec efivarfs "$1" && exec efibootmgr -v',
                   "furros-efi", str(variables))
    except (MigrationError, OSError) as error:
        raise MigrationError("UEFI was detected, but efivarfs could not be read even with a temporary mount. "
                             "See the migration log.") from error


def legacy_esp():
    records = firmware_boot_records()
    current = re.search(r"(?m)^BootCurrent:\s*([0-9A-Fa-f]{4})\s*$", records)
    if not current:
        raise MigrationError("UEFI variables are readable, but the firmware did not report BootCurrent. "
                             "Boot the installed system from its FurrBoot UEFI entry.")
    entry = re.search(rf"(?im)^Boot{current[1]}\*?\s+([^\n]+)", records)
    if not entry or not re.search(r"(?i)\\EFI\\FurrOS\\furrboot\.efi(?=\)|\s|RC$|[0-9a-f]{8}|$)", entry[1]):
        raise MigrationError("Boot from your existing FurrBoot entry before running legacy migration.")
    partition = re.search(r"(?i)HD\(\d+,GPT,([0-9a-f-]{36}),", entry[1])
    esp = run("bootctl", "--print-esp-path").strip()
    if esp not in {"/boot", "/boot/efi", "/efi"}:
        raise MigrationError("Mount the existing FurrBoot EFI partition before migrating.")
    mount = run("findmnt", "-rn", "--mountpoint", esp, "--output", "FSTYPE,PARTUUID,OPTIONS").splitlines()
    fat = [line.split() for line in mount if line.split() and line.split()[0] == "vfat"]
    if (not partition or len(fat) != 1 or len(fat[0]) != 3
            or fat[0][1].lower() != partition[1].lower() or "rw" not in fat[0][2].split(",")):
        raise MigrationError("The writable FurrBoot ESP must match BootCurrent by GPT PARTUUID.")
    if not (Path(esp) / "EFI/FurrOS/furrboot.efi").is_file() or not shutil.which("furrboot-update"):
        raise MigrationError("FurrBoot's EFI file or menu updater is missing.")
    if FURROS_SETTINGS.is_symlink() or not FURROS_SETTINGS.parent.is_dir():
        raise MigrationError("Expected the existing /etc/furros settings directory.")
    LOG.info("Verified current FurrBoot UEFI entry %s on %s", current[1], esp)
    return Path(esp)


def backup_boot(esp):
    backup = STATE / "boot-recovery"
    backup.mkdir(mode=0o700, exist_ok=True)
    if (backup / "ready").is_file():
        return
    atomic_text(backup / "mounts.txt", run(
        "findmnt", "-rn", "--output", "TARGET,SOURCE,FSTYPE,UUID,PARTUUID"
    ))
    if esp is not None:
        atomic_text(backup / "efibootmgr.txt", firmware_boot_records())
    locations = {"boot": Path("/boot")}
    if esp is not None and esp != Path("/boot"):
        locations["esp"] = esp
    for name, location in locations.items():
        temporary = backup / f"{name}.tar.partial"
        archive = backup / f"{name}.tar"
        run("tar", "--one-file-system", "-cf", str(temporary), "-C", str(location), ".")
        run("tar", "-tf", str(temporary))
        temporary.replace(archive)
        atomic_text(backup / f"{name}.sha256", run("sha256sum", str(archive)))
    atomic_text(backup / "ready", "complete\n")


def legacy_resume():
    if STATE.is_symlink() or STATE.exists() and (STATE.stat().st_uid != 0 or STATE.stat().st_mode & 0o077):
        raise MigrationError(f"Expected a private root-owned backup directory: {STATE}.")
    marker = STATE / "legacy-boot"
    if marker.is_symlink():
        raise MigrationError("Unexpected symbolic link for the legacy migration state.")
    boot_id = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
    if not marker.exists():
        return marker, boot_id, False
    phase = marker.read_text(encoding="utf-8").strip()
    if phase == "complete":
        return marker, boot_id, "complete"
    if phase == "arch-installed":
        return marker, boot_id, "arch-installed"
    if phase == boot_id:
        raise MigrationError("Reboot into Standard kernel in FurrBoot, then run migration again.")
    verify_stock_boot()
    return marker, boot_id, True


def update_furrboot(esp, make_default=False):
    if make_default:
        settings = FURROS_SETTINGS.read_text(encoding="utf-8") if FURROS_SETTINGS.exists() else ""
        settings = [line for line in settings.splitlines() if not line.startswith("KERNEL=")]
        atomic_text(FURROS_SETTINGS, "\n".join([*settings, "KERNEL=linux", ""]))
    run("furrboot-update", "--boot", str(esp), capture=False)
    for entry in (esp / "loader/entries").glob("*.conf"):
        text = entry.read_text(encoding="utf-8")
        if (not make_default or re.search(r"(?m)^furrboot-kind main$", text)) and re.search(
            r"(?m)^linux\s+(?:\S*/vmlinuz-linux|/furrboot/kernels/linux/vmlinuz)\s*$", text
        ) and re.search(
            r"(?m)^initrd\s+(?:\S*/initramfs-linux\.img|/furrboot/kernels/linux/initramfs\.img)\s*$", text
        ):
            return
    raise MigrationError("FurrBoot did not generate the expected entry for the stock Arch kernel.")


def local_package_signature_options(config):
    sections = list(SECTION.finditer(config))
    for index, match in enumerate(sections):
        if match[1].casefold() == "options":
            end = sections[index + 1].start() if index + 1 < len(sections) else len(config)
            return [
                line.strip() for line in config[match.end():end].splitlines()
                if re.fullmatch(r"[ \t]*LocalFileSigLevel[ \t]*=[ \t]*[A-Za-z \t]+(?:#.*)?", line)
            ]
    return []


def legacy_arch_config(original, before=None, mirrors=ARCH_MIRRORS):
    matches = list(SECTION.finditer(original))
    sections = {match[1].casefold() for match in matches}
    names = ("core", "extra", "multilib") if "multilib" in sections else ("core", "extra")
    local_options = local_package_signature_options(original)
    if not local_options and before is not None and before.is_file() and not before.is_symlink():
        local_options = local_package_signature_options(before.read_text(encoding="utf-8"))
    options = ["[options]", "Architecture = auto", "SigLevel = Required DatabaseOptional", *local_options]
    servers = "".join(f"Server = {server}\n" for server in mirrors)
    official = "".join(f"\n[{name}]\n{servers}" for name in names)
    third_party = []
    for index, match in enumerate(matches):
        name = match[1].casefold()
        if name in ARCH_REPOS or name in {"options", "furros"} or name.startswith("cachyos"):
            continue
        end = matches[index + 1].start() if index + 1 < len(matches) else len(original)
        third_party.append("\n" + original[match.start():end].rstrip() + "\n")
    return "\n".join(options) + "\n" + official + "".join(third_party)


def legacy_arch_packages(pacman, repositories, installed):
    # Reuse the isolated keyring used to authenticate the synchronized databases.
    official = set(run("timeout", "60s", *pacman, "--noconfirm", "-Slq",
                       *sorted(repositories)).splitlines())
    if not {"linux", "grub", "archlinux-keyring", "pacman"} <= official:
        raise MigrationError("Unable to identify a complete Arch package base.")
    retained = set(installed) - official - set(PACKAGES)
    LOG.info("Packages outside the Arch/FurrOS repositories, retained: %s", ", ".join(sorted(retained)) or "none")
    overlays = sorted(name for name in retained if name.startswith("cachyos-")
                      and name not in {"cachyos-keyring", "cachyos-mirrorlist"})
    if overlays:
        raise MigrationError("CachyOS-specific packages need a replacement plan: " + ", ".join(overlays))
    return sorted((set(installed) & official) | {"linux", "archlinux-keyring"})


def release_bundle(bundle, stage):
    manifest = json.loads((bundle / "repository.json").read_text(encoding="utf-8"))
    mirrors = manifest.get("mirrors", [manifest.get("url")])
    try:
        if not isinstance(mirrors, list):
            raise ValueError("Expected a list of repository mirrors.")
        urls = repository_urls(mirrors)
    except ValueError as error:
        raise MigrationError(str(error)) from error
    fingerprint = manifest["fingerprint"].upper()
    if not re.fullmatch(r"[A-F0-9]{40}", fingerprint) or fingerprint == REVOKED:
        raise MigrationError("Invalid or revoked repository fingerprint.")
    key = stage / "repository.gpg"
    shutil.copyfile(bundle / "furros-repo-signing.gpg", key)
    gnupg = stage / "gnupg"
    gnupg.mkdir(mode=0o700)
    records = run("gpg", "--no-options", "--homedir", str(gnupg), "--with-colons", "--show-keys", str(key))
    rows = [line.split(":") for line in records.splitlines()]
    fingerprints = [row[9] for row in rows if row[0] == "fpr"]
    primary = [row for row in rows if row[0] == "pub"]
    if len(primary) != 1 or not fingerprints or fingerprints[0] != fingerprint:
        raise MigrationError("Repository key does not match the fingerprint in the release bundle.")
    if primary[0][1] in {"r", "e", "d", "i"}:
        raise MigrationError("Repository certificate is revoked, expired or unusable.")
    run("gpg", "--no-options", "--batch", "--no-autostart", "--homedir", str(gnupg), "--import", str(key))
    return urls, fingerprint, key, gnupg


def read_database(db):
    entries = {}
    for member in run("bsdtar", "-tf", str(db)).splitlines():
        if not re.fullmatch(r"[A-Za-z0-9@.+_-]+/desc", member):
            continue
        fields = {}
        blocks = run("bsdtar", "-xOf", str(db), member).strip().split("\n\n")
        for block in blocks:
            parts = block.splitlines()
            if len(parts) == 2:
                fields[parts[0]] = parts[1]
        name, version, filename = (fields.get(k, "") for k in ("%NAME%", "%VERSION%", "%FILENAME%"))
        architecture = fields.get("%ARCH%", "")
        if (not re.fullmatch(r"[A-Za-z0-9@.+_-]+", name)
                or not re.fullmatch(r"[A-Za-z0-9.+_-]+", version)
                or architecture not in {"any", "x86_64"}
                or filename != f"{name}-{version}-{architecture}.pkg.tar.zst"
                or name in entries):
            raise MigrationError(f"Unexpected package entry for {name}.")
        entries[name] = (version, filename)
    if not set(PACKAGES) <= entries.keys():
        raise MigrationError("The signed database does not contain every required FurrOS package.")
    return entries


def download_repository(urls, stage, gnupg, fingerprint):
    failures = []
    for index, url in enumerate(urls):
        LOG.info("Checking repository %s and signer %s", url, fingerprint)
        repo = stage / f"repo-{index}"
        repo.mkdir()
        try:
            for suffix in ("", ".sig"):
                fetch(f"{url}/furros.db{suffix}", repo / f"furros.db{suffix}")
            verify(gnupg, fingerprint, repo / "furros.db")
            targets = read_database(repo / "furros.db")
            for index, (_, filename) in enumerate(targets.values(), start=1):
                for suffix in ("", ".sig"):
                    fetch(f"{url}/{filename}{suffix}", repo / f"{filename}{suffix}")
                verify(gnupg, fingerprint, repo / filename)
                progress("Пакеты", 100 * index // len(targets), f"Подписи: {index}/{len(targets)}")
            branding = repo / targets["furros-branding"][1]
            if run("bsdtar", "-xOf", str(branding), BUILD_VERSION).strip() != TARGET_VERSION:
                raise MigrationError(f"The signed repository does not contain FurrOS {TARGET_VERSION}.")
            return url, repo, targets
        except MigrationError as error:
            LOG.warning("Repository %s failed: %s", url, error)
            failures.append(f"{url}: {error}")
    raise MigrationError("No repository mirror passed verification. " + " | ".join(failures))


def owners():
    found = {}
    for manifest in Path("/var/lib/pacman/local").glob("*/files"):
        owner = manifest.parent.name.rsplit("-", 2)[0]
        parts = manifest.read_text(encoding="utf-8").split("\n\n")
        for part in parts:
            lines = part.splitlines()
            if lines and lines[0] == "%FILES%":
                found.update((line, owner) for line in lines[1:] if line and not line.endswith("/"))
    return found


def package_paths(package, owner, ownership, overwrites, configs):
    for member in run("bsdtar", "-tf", str(package)).splitlines():
        path = PurePosixPath(member).as_posix()
        parts = PurePosixPath(path).parts
        if not parts or parts[0].startswith("."):
            continue
        if member.startswith("/") or ".." in parts or parts[0] not in {"etc", "usr"}:
            raise MigrationError(f"Unexpected path in {package.name}: {path}")
        local = Path("/") / path
        if not local.exists() and not local.is_symlink():
            continue
        if member.endswith("/"):
            if local.is_symlink() or not local.is_dir():
                raise MigrationError(f"Directory conflicts with existing file: {local}")
            continue
        if local.is_dir() or any(parent.is_symlink() for parent in local.parents):
            raise MigrationError(f"Unexpected directory geometry: {local}")
        old_owner = ownership.get(path)
        if old_owner and old_owner != owner:
            raise MigrationError(f"{local} belongs to {old_owner}, expected {owner}.")
        if not old_owner:
            if not re.fullmatch(r"[A-Za-z0-9._+@/ -]+", path):
                raise MigrationError(f"Unsafe overwrite pattern for {local}.")
            overwrites.add(path)
        if parts[0] == "etc" and local != MIRRORLIST:
            if local.is_symlink():
                # Unit enablement links can already exist on both ISO and packaged installations.
                # Compare the link itself so an unexpected target is never followed or overwritten.
                target = os.readlink(local)
                details = run("bsdtar", "-tvf", str(package), "--", member).splitlines()
                if len(details) != 1 or not details[0].startswith("l") or not details[0].endswith(
                    f" {member} -> {target}"
                ):
                    raise MigrationError(f"Existing configuration symlink differs from the package: {local}")
            elif not local.is_file():
                raise MigrationError(f"Unexpected configuration file type: {local}")
            configs.add(path)


def copy_once(path, relative):
    backup = STATE / relative
    if backup.exists() or backup.is_symlink() or not (path.is_file() or path.is_symlink()):
        return
    backup.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        backup.symlink_to(os.readlink(path))
        return
    with tempfile.NamedTemporaryFile(dir=backup.parent, delete=False) as out:
        temporary = Path(out.name)
    try:
        with path.open("rb") as source, temporary.open("wb") as target:
            shutil.copyfileobj(source, target)
            target.flush()
            os.fsync(target.fileno())
        shutil.copystat(path, temporary)
        temporary.replace(backup)
    finally:
        temporary.unlink(missing_ok=True)


def atomic_text(path, text):
    permissions = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o644
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as out:
        temporary = Path(out.name)
        try:
            out.write(text)
            out.flush()
            os.fsync(out.fileno())
        except OSError:
            out.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        temporary.chmod(permissions)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def preserve_preferences(configs):
    # Keep release versions of hooks, services and scripts active. Their old versions
    # stay in the private backup for manual review.
    for relative in sorted(configs & DESKTOP_PREFERENCES):
        path, backup = Path("/") / relative, STATE / relative
        if not (backup.is_file() and path.is_file()) or path.is_symlink():
            continue
        if path.read_bytes() != backup.read_bytes():
            candidate = path.with_name(path.name + ".furros-4.3")
            if not candidate.exists() and not candidate.is_symlink():
                shutil.copy2(path, candidate)
            shutil.copy2(backup, path)
    if FIREFOX_POLICIES not in configs:
        return
    path, backup = Path("/") / FIREFOX_POLICIES, STATE / FIREFOX_POLICIES
    if not (backup.is_file() and path.is_file()) or path.is_symlink():
        return
    try:
        previous = json.loads(backup.read_text(encoding="utf-8"))
    except ValueError:
        print(f"Existing Firefox policies could not be merged. Backup: {backup}.")
        return
    if not isinstance(previous, dict) or not isinstance(previous.get("policies"), dict):
        print(f"Existing Firefox policies could not be merged. Backup: {backup}.")
        return
    shipped = json.loads(path.read_text(encoding="utf-8"))
    merged = previous | shipped
    merged["policies"] = previous["policies"] | shipped["policies"]
    if merged != shipped:
        atomic_text(path, json.dumps(merged, ensure_ascii=False, indent=2) + "\n")


def migrate(bundle, check, from_legacy=False):
    LOG.info("Checking the installed system")
    progress("Проверка", 0, "Определяю систему")
    if GUIDED and (STATE / "guided-complete").is_file():
        print("🐾 Миграция 4.3 уже завершена.")
        return
    installed, from_legacy = machine(from_legacy)
    esp = None
    if CONF.is_symlink() or MIRRORLIST.is_symlink():
        raise MigrationError("Pacman config and the FurrOS mirrorlist must not be symbolic links.")
    if from_legacy:
        marker, boot_id, resume = legacy_resume()
        if resume == "complete":
            print("FurrOS 4.3 migration already completed.")
            return
        esp = legacy_esp()
        if resume == "arch-installed":
            print("Phase 1 packages installed. FurrBoot menu generation still pending.")
            if not check:
                verify_nvidia_kernel(installed, rebuild=True)
                run("mkinitcpio", "-p", "linux", capture=False)
                update_furrboot(esp)
                atomic_text(CONF, legacy_arch_config(
                    CONF.read_text(encoding="utf-8"), STATE / "pacman.conf.before"
                ))
                atomic_text(marker, boot_id + "\n")
                print("Reboot into Standard kernel in FurrBoot, then rerun the same command.")
            return
    if esp is None and Path("/sys/firmware/efi/efivars").is_dir():
        mounted = Path(run("bootctl", "--print-esp-path").strip())
        if not mounted.is_absolute() or run(
            "findmnt", "-rn", "--mountpoint", str(mounted), "--output", "FSTYPE"
        ).splitlines().count("vfat") != 1:
            raise MigrationError("Mount the EFI system partition before migrating.")
        esp = mounted
    original = CONF.read_text(encoding="utf-8")
    saved_config = (legacy_arch_config(original, STATE / "pacman.conf.before" if resume else None)
                    if from_legacy else clean_config(original))
    base = arch_transaction_config(saved_config)
    previous_repo = any(match[1] == "furros" for match in SECTION.finditer(original))
    LOG.info("Previous [furros]: %s", "configured" if previous_repo else "absent")
    with tempfile.TemporaryDirectory(prefix="furros-migration-") as directory:
        stage = Path(directory)
        urls, fingerprint, key, gnupg = release_bundle(bundle, stage)
        config = stage / "pacman.conf"
        config.write_text(base, encoding="utf-8")
        repos = set(run("pacman-conf", "--config", str(config), "--repo-list").splitlines())
        if not {"core", "extra"} <= repos <= ARCH_REPOS:
            raise MigrationError("Unsupported effective Pacman configuration: " + ", ".join(sorted(repos)))
        expected_paths = {"RootDir": "/", "DBPath": "/var/lib/pacman", "GPGDir": "/etc/pacman.d/gnupg"}
        for option, expected in expected_paths.items():
            path = run("pacman-conf", "--config", str(config), option).strip()
            if not path or Path(path) != Path(expected):
                raise MigrationError(f"Unexpected Pacman {option}: {path}")
        default_siglevel = set(run("pacman-conf", "--config", str(config), "SigLevel").split())
        for repository in sorted(repos):
            siglevel = set(run("pacman-conf", "--config", str(config), "--repo", repository, "SigLevel").split())
            if not {"PackageRequired", "PackageTrustedOnly"} <= (siglevel or default_siglevel):
                raise MigrationError(f"Pacman must require trusted package signatures for [{repository}].")
        ranked = rank_mirrors(ARCH_MIRRORS, lambda done, total: progress(
            "Зеркала", 100 * done // total, f"Проверяю скорость зеркал Arch ({done}/{total})"
        ))
        fallback = [server for server in ARCH_MIRRORS if server not in ranked]
        LOG.info("Arch mirrors passing the speed probe, fastest first: %s", ", ".join(ranked) or "none")
        if from_legacy:
            saved_config = legacy_arch_config(
                original, STATE / "pacman.conf.before" if resume else None, [*ranked, *fallback]
            )
            base = arch_transaction_config(saved_config)
        else:
            base = arch_mirror_config(base, ranked, fallback)
        progress("Пакеты", 0, "Загружаю и сверяю подписи")
        url, repo, targets = download_repository(urls, stage, gnupg, fingerprint)
        ownership, overwrites, configs = owners(), set(), set()
        for package in PACKAGES:
            version, filename = targets[package]
            old = installed.get(package)
            if old and int(run("vercmp", version, old)) < 0:
                raise MigrationError(f"{package}: installed {old} is newer than {version}.")
            package_paths(repo / filename, package, ownership, overwrites, configs)
            LOG.info("Verified %s: %s -> %s", package, old or "unpackaged/absent", version)
            report(f"{package}: {old or 'unpackaged/absent'} -> {version}")
        # Clone the local database so the dependency solver sees installed packages and reasons.
        database = stage / "plan-db"
        sync_database = database / "sync"
        sync_database.mkdir(parents=True)
        shutil.copytree(Path("/var/lib/pacman/local"), database / "local", symlinks=True)
        (database / "local").chmod(0o700)
        # Pacman creates its own writable download directory beneath sync for DownloadUser.
        stage.chmod(0o711)
        database.chmod(0o711)
        sync_database.chmod(0o711)
        repo.chmod(0o755)
        for file in repo.iterdir():
            file.chmod(0o644)
        plan_conf = stage / "plan.conf"
        plan_conf.write_text(base + repo_block(repo.as_uri()), encoding="utf-8")
        plan_keyring = stage / "pacman-keyring"
        plan_keyring.mkdir(mode=0o700)
        key_command = ("pacman-key", "--gpgdir", str(plan_keyring))
        try:
            run(*key_command, "--init")
            run(*key_command, "--populate", "archlinux")
            run(*key_command, "--add", str(key))
            run(*key_command, "--lsign-key", fingerprint)
        finally:
            run("gpgconf", "--homedir", str(plan_keyring), "--kill", "gpg-agent")
        plan = ("pacman", "--config", str(plan_conf), "--dbpath", str(database),
                "--gpgdir", str(plan_keyring))
        progress("Проверка", 50, "Проверяю зависимости Pacman")
        run(*plan, "-Sy")
        arch_packages = legacy_arch_packages(plan, repos, installed) if from_legacy and not resume else []
        dkms_targets = ["linux-headers"] if uses_nvidia_dkms(installed) else []
        updater_tools = [name for name in ("pacman-contrib", "fakeroot") if name not in installed]
        install_targets = [*PACKAGES, *dkms_targets, *updater_tools]
        if arch_packages:
            arch_packages = sorted(set(arch_packages + dkms_targets))
            config.write_text(base, encoding="utf-8")
            transaction = run("pacman", "--config", str(config), "--dbpath", str(database),
                "--gpgdir", str(plan_keyring), "-Suu",
                "--print", "--print-format", "%r/%n %v", *arch_packages)
        else:
            transaction = run(*plan, "-Su", "--print", "--print-format", "%r/%n %v", *install_targets)
        planned = {match[2]: match[1] for match in re.finditer(
            r"(?m)^([a-z0-9_-]+)/([^ \n]+) [^ \n]+$", transaction
        )}
        if dkms_targets and "linux" in planned and "linux-headers" not in planned:
            raise MigrationError("Pacman plans to update linux without matching linux-headers for DKMS.")
        if "nvidia-open" in installed:
            if any(repository not in ARCH_REPOS for name, repository in planned.items()
                   if name == "linux" or NVIDIA_PACKAGES.match(name)):
                raise MigrationError("The kernel and NVIDIA packages must come from the official Arch repositories.")
            if "linux" in planned and "nvidia-open" not in planned:
                raise MigrationError("Pacman plans to update linux without nvidia-open. Check held packages and mirrors.")
        total = len(planned)
        if arch_packages:
            LOG.info("Official Arch replacements: %s", ", ".join(arch_packages))
            report(f"Phase 1 will install the Arch base and stock kernel ({len(arch_packages)} packages).")
        elif from_legacy:
            report("Verified the reboot into the stock kernel. Phase 2 will update the FurrOS packages.")
        report(f"Verified {url} ({fingerprint}). Explicit unowned conflicts: {len(overwrites)}.")
        description = (f"Этап 1 из 2. База Arch и штатное ядро ({len(arch_packages)} пакетов)"
                       if arch_packages else "Этап 2 из 2. Пакеты FurrOS 4.3"
                       if from_legacy else "Переход с Arch на FurrOS 4.3")
        progress("Проверка", 100, description)
        if check:
            LOG.info("Preflight passed. No package or configuration changes were made.")
            return
        if GUIDED:
            answer = input("Начать обновление и создать резервную копию? [д/Н] ")
            if answer.strip().lower() not in {"д", "да", "y", "yes"}:
                print("🐾 Обновление отменено.")
                return

        LOG.info("Backing up %d configuration files and %d unowned conflicts", len(configs), len(overwrites))
        STATE.mkdir(parents=True, mode=0o700, exist_ok=True)
        if STATE.is_symlink() or STATE.stat().st_uid != 0 or STATE.stat().st_mode & 0o077:
            raise MigrationError(f"Expected a private root-owned backup directory: {STATE}.")
        progress("Копия", 0, "Сохраняю файлы загрузки")
        if GUIDED:
            guided_backup()
        backup_boot(esp)
        progress("Копия", 100, "Файлы загрузки сохранены")
        copy_once(CONF, "pacman.conf.before")
        copy_once(MIRRORLIST, "furros-mirrorlist.before")
        if from_legacy:
            copy_once(FURROS_SETTINGS, "settings.conf.before")
            for entry in (esp / "loader/entries").glob("*.conf"):
                copy_once(entry, Path("furrboot/entries") / entry.name)
            copy_once(esp / "loader/furrboot.conf", "furrboot/furrboot.conf")
        if arch_packages:
            progress("Установка", 0, "Pacman загружает и устанавливает пакеты")
            apply_packages(config, "-Syyuu", *arch_packages, total=total)
            progress("Установка", 100, "Пакеты Arch установлены")
            progress("Загрузка", 0, "Готовлю штатное ядро и FurrBoot")
            atomic_text(marker, "arch-installed\n")
            verify_nvidia_kernel(installed, rebuild=True)
            run("mkinitcpio", "-p", "linux", capture=False)
            update_furrboot(esp)
            atomic_text(CONF, saved_config)
            atomic_text(marker, boot_id + "\n")
            progress("Загрузка", 100, "Штатное ядро добавлено в меню")
            if GUIDED:
                print("🐾 Этап 1 завершён. Перезагрузитесь, выберите «Стандартное ядро» "
                      "и снова запустите этот же .sh.")
            else:
                print("Phase 1 complete. Reboot, select Standard kernel in FurrBoot, and rerun with --from-legacy.")
            return
        for path in configs:
            copy_once(Path("/") / path, path)
        for path in overwrites:
            copy_once(Path("/") / path, Path("unowned") / path)

        if has_system_key(REVOKED):
            run("pacman-key", "--delete", REVOKED)
        for name in ("furros.gpg", "furros-trusted", "furros-revoked"):
            path = KEYRINGS / name
            if path.exists() or path.is_symlink():
                # Keep the new keyring intact when retrying after a successful package transaction.
                if installed.get("furros-keyring") != targets["furros-keyring"][0]:
                    copy_once(path, "old-keyring" / Path(name))
                    path.unlink()
        run("pacman-key", "--add", str(key))
        run("pacman-key", "--lsign-key", fingerprint)
        config.write_text(base + repo_block(repo.as_uri()), encoding="utf-8")
        arguments = [item for path in sorted(overwrites) for item in ("--overwrite", path)]
        progress("Установка", 0, "Pacman загружает и устанавливает пакеты")
        apply_packages(config, "-Syyu", *arguments, *install_targets, total=total)
        if verify_nvidia_kernel(installed, rebuild=True):
            run("mkinitcpio", "-p", "linux", capture=False)
        progress("Установка", 100, "Пакеты FurrOS установлены")
        progress("Загрузка", 0, "Проверяю версии и сохраняю настройки")
        refreshed = dict(line.split(maxsplit=1) for line in run("pacman", "-Q", *PACKAGES).splitlines())
        if any(refreshed.get(name) != targets[name][0] for name in PACKAGES):
            raise MigrationError("Pacman did not install the verified package versions.")
        if (Path("/") / BUILD_VERSION).read_text(encoding="utf-8").strip() != TARGET_VERSION:
            raise MigrationError(f"The installed build version is not {TARGET_VERSION}.")
        preserve_preferences(configs)
        atomic_text(MIRRORLIST, mirrorlist_text(urls))
        atomic_text(CONF, saved_config + "\n[furros]\nSigLevel = PackageRequired DatabaseRequired TrustedOnly\n"
                    "Include = /etc/pacman.d/furros-mirrorlist\n")
        if from_legacy:
            update_furrboot(esp, make_default=True)
            atomic_text(marker, "complete\n")
        if GUIDED:
            atomic_text(STATE / "guided-complete", "4.3\n")
            progress("Загрузка", 100, "FurrOS 4.3 готова")
            print("🐾 Миграция завершена. Перезагрузитесь обычным способом.")
            print(f"   Резервные копии: {STATE}")
        else:
            print(f"Migration complete. Backups: {STATE}. Reboot before using furros-update.")


def create_log():
    LOG_DIR.mkdir(mode=0o700, exist_ok=True)
    directory = LOG_DIR.lstat()
    if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != 0 or directory.st_mode & 0o077:
        raise MigrationError(f"Expected a private root-owned log directory: {LOG_DIR}.")
    stream = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", prefix="migration-", suffix=".log", dir=LOG_DIR, delete=False,
    )
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    LOG.setLevel(logging.DEBUG)
    LOG.addHandler(handler)
    return stream, handler


def offer_report(log_path):
    if not GUIDED or not sys.stdin.isatty():
        return
    try:
        answer = input("🐾 Подготовить журнал ошибки для разработчиков? [д/Н] ")
    except (EOFError, KeyboardInterrupt):
        return
    if answer.strip().lower() not in {"д", "да", "y", "yes"}:
        return

    report_path = log_path
    try:
        uid = int(os.environ.get("SUDO_UID", "0"))
        if uid > 0:
            account = pwd.getpwuid(uid)
            # Open the private log as root, then let the invoking user create the copy.
            with log_path.open("rb") as source:
                result = subprocess.run(
                    [sys.executable, "-I", "-c", """
import shutil
import sys
import tempfile

with tempfile.NamedTemporaryFile(
    mode='wb', prefix='furros-migration-report-', suffix='.txt', dir='.', delete=False
) as report:
    shutil.copyfileobj(sys.stdin.buffer, report)
    print(report.name)
"""], stdin=source, cwd=account.pw_dir, user=uid, group=account.pw_gid,
                    extra_groups=[], capture_output=True, text=True, check=True,
                )
            report_path = Path(account.pw_dir) / Path(result.stdout.strip()).name
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        LOG.warning("Could not export a copy of the migration log: %s", error)
        print("Не удалось скопировать отчёт в домашнюю папку. Ниже путь к исходному журналу.")

    print(f"   Файл: {report_path}\n"
          "   Проверьте содержимое и уберите личные данные перед публикацией.\n"
          "   Создайте обращение и прикрепите файл к задаче на GitHub:\n"
          "   https://github.com/FurrOS-linux/FurrOS/issues/new?title=FurrOS%20migration%20error")


def main():
    global GUIDED
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="verify the release packages and print the plan")
    mode.add_argument("--inspect", action="store_true", help="identify the installed system and check basic compatibility without a repository")
    parser.add_argument("--from-legacy", action="store_true",
                        help="replace a legacy FurrOS package base with official Arch packages")
    parser.add_argument("--guided", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    GUIDED = args.guided
    if os.geteuid() != 0:
        parser.exit(1, "Run this utility through sudo.\n")
    try:
        stream, handler = create_log()
    except (MigrationError, OSError) as error:
        parser.exit(1, f"Could not open a migration log: {error}\n")
    print(f"🐾 FurrOS · переход на 4.3\n   Журнал: {stream.name}" if GUIDED
          else f"Migration log: {stream.name}", flush=True)
    operation = "inspection" if args.inspect else "preflight" if args.check else "migration"
    LOG.info("Started %s on %s (%s)", operation, os.uname().release, os.uname().machine)
    try:
        if args.inspect:
            _, from_legacy = machine(args.from_legacy)
            if from_legacy:
                _, _, resume = legacy_resume()
                if resume != "complete":
                    legacy_esp()
                print("Current phase:", "complete" if resume == "complete" else
                      "regenerate the FurrBoot menu" if resume == "arch-installed" else
                      "finish FurrOS upgrade" if resume else "prepare Arch base and stock kernel")
            else:
                print("Current profile: Arch and GRUB")
            print("Basic compatibility check passed. Run --check with a verified release bundle next.")
        elif args.check:
            migrate(Path(__file__).resolve().parent, True, args.from_legacy)
        else:
            with open("/run/lock/furros-migration.lock", "w", encoding="utf-8") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                migrate(Path(__file__).resolve().parent, False, args.from_legacy)
        LOG.info("Finished successfully")
        return 0
    except (MigrationError, OSError, ValueError, KeyError, EOFError) as error:
        LOG.exception("Migration stopped")
        print(f"FurrOS migration stopped: {error}", file=sys.stderr)
        offer_report(Path(stream.name))
        return 1
    except KeyboardInterrupt:
        LOG.warning("Interrupted by the operator")
        print("FurrOS migration interrupted.", file=sys.stderr)
        return 130
    finally:
        LOG.removeHandler(handler)
        handler.close()
        stream.close()


if __name__ == "__main__":
    raise SystemExit(main())
