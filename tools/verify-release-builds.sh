#!/usr/bin/env bash
# Verify the two independently built copies of each ISO before signing a release.
set -euo pipefail

if [[ $# != 4 ]]; then
    echo "Usage: bash $0 LITE_BUILD LITE_REBUILD OFFLINE_BUILD OFFLINE_REBUILD" >&2
    exit 2
fi

verify_edition() {
    local edition=$1 prefix=$2 first second environment version image output actual digest filename
    first=$(realpath -e -- "$3")
    second=$(realpath -e -- "$4")
    if [[ $first == "$second" ]]; then
        echo "$edition: provide outputs from two separate builds." >&2
        return 1
    fi

    environment="$first/build-environment.txt"
    cmp -- "$environment" "$second/build-environment.txt"
    cmp -- "$first/source-files.sha256" "$second/source-files.sha256"
    cmp -- "$first/wallpapers.sha256" "$second/wallpapers.sha256"
    if ! grep -Fxq -- "FURROS_ISO_EDITION=$edition" "$environment" ||
       ! grep -Eq '^FURROS_ARCH_SNAPSHOT=[0-9]{4}/[0-9]{2}/[0-9]{2}$' "$environment" ||
       ! grep -Eq '^SOURCE_DATE_EPOCH=[0-9]+$' "$environment"; then
        echo "$edition: expected the correct edition, a dated Arch snapshot and SOURCE_DATE_EPOCH." >&2
        return 1
    fi
    # Lite and Offline use different compressors. Within each pair the
    # complete environment (including compression) was compared above.
    local compression=squashfs-xz
    if [[ $edition == offline ]]; then
        compression=squashfs-zstd
    fi
    grep -Fxq "FURROS_ISO_COMPRESSION=$compression" "$environment" || {
        echo "$edition: unexpected ISO compression." >&2
        return 1
    }
    version=$(sed -n 's/^FURROS_BUILD_VERSION=//p' "$environment")
    if [[ ! $version =~ ^[0-9]+([.][0-9]+){1,2}(-[a-zA-Z0-9][a-zA-Z0-9.-]*)?$ ]]; then
        echo "$edition: invalid build version." >&2
        return 1
    fi
    image="${prefix}-${version}-x86_64.iso"
    cmp -- "$first/$image.sha256" "$second/$image.sha256"
    read -r digest filename < "$first/$image.sha256"
    if [[ ! $digest =~ ^[0-9a-f]{64}$ || ${filename#\*} != "$image" ]]; then
        echo "$edition: invalid ISO checksum manifest." >&2
        return 1
    fi
    for output in "$first" "$second"; do
        (
            cd "$output"
            actual=$(sha256sum -- "$image")
            if [[ ${actual%% *} != "$digest" ]]; then
                echo "$output/$image does not match its SHA-256 manifest." >&2
                exit 1
            fi
        )
    done
    printf '%s: %s\n' "$edition" "$(<"$first/$image.sha256")"
}

verify_edition lite furros "$1" "$2"
verify_edition offline furros-offline "$3" "$4"

cmp -- "$1/source-files.sha256" "$3/source-files.sha256"
cmp -- "$1/wallpapers.sha256" "$3/wallpapers.sha256"
lite_environment=$(sed -E '/^FURROS_ISO_(EDITION|COMPRESSION)=/d' "$1/build-environment.txt")
offline_environment=$(sed -E '/^FURROS_ISO_(EDITION|COMPRESSION)=/d' "$3/build-environment.txt")
if [[ $lite_environment != "$offline_environment" ]]; then
    echo "Lite and offline must use the same release build environment." >&2
    exit 1
fi
