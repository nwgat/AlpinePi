import argparse
import os
import sys
import subprocess
import platform

# --- CONFIGURATION -----------------------------------------------------------
DEFAULT_TARGET = "zero2w"
ALPINE_BRANCH = "v3.25"
ALPINE_MIRROR = "https://cdn.alpinelinux.org"
ALPINE_IMAGE = f"alpine:{ALPINE_BRANCH.lstrip('v')}"
ROOTFS = "/tmp/alpine-build"
BOOTFS = "/tmp/alpine-boot"

TARGETS = {
    "pi1": {
        "arch": "armhf",
        "description": "Raspberry Pi 1 (A/B/A+/B+)",
        "dtoverlay": "vc4-kms-v3d",
        "has_eth": True,
        "has_wifi": False,
        "image_size_mb": 512,
    },
    "zero": {
        "arch": "armhf",
        "description": "Raspberry Pi Zero / Zero W",
        "dtoverlay": "vc4-kms-v3d",
        "has_eth": False,
        "has_wifi": True,
        "image_size_mb": 512,
    },
    "pi2": {
        "arch": "armv7",
        "description": "Raspberry Pi 2 Model B",
        "dtoverlay": "vc4-kms-v3d",
        "has_eth": True,
        "has_wifi": False,
        "image_size_mb": 768,
    },
    "zero2w": {
        "arch": "aarch64",
        "description": "Raspberry Pi Zero 2 W",
        "dtoverlay": "vc4-kms-v3d",
        "has_eth": False,
        "has_wifi": True,
        "image_size_mb": 768,
    },
    "pi3": {
        "arch": "aarch64",
        "description": "Raspberry Pi 3 (A+/B/B+)",
        "dtoverlay": "vc4-kms-v3d",
        "has_eth": True,
        "has_wifi": True,
        "image_size_mb": 768,
    },
    "pi4": {
        "arch": "aarch64",
        "description": "Raspberry Pi 4 (B/400/CM4)",
        "dtoverlay": "vc4-kms-v3d",
        "has_eth": True,
        "has_wifi": True,
        "image_size_mb": 768,
    },
    "pi5": {
        "arch": "aarch64",
        "description": "Raspberry Pi 5 (5/500/CM5)",
        "dtoverlay": "vc4-kms-v3d-pi5",
        "has_eth": True,
        "has_wifi": True,
        "image_size_mb": 768,
    },
}

DOCKER_PLATFORMS = {
    "aarch64": "linux/arm64",
    "armv7": "linux/arm/v7",
    "armhf": "linux/arm/v6",
}


# --- INTERNAL BUILD SCRIPT (Runs inside the Docker container) ----------------
def render_internal_script(target, arch, alpine_branch, alpine_mirror, image_size_mb, dtoverlay, has_eth, has_wifi):
    interfaces_lines = ["auto lo", "iface lo inet loopback"]
    if has_eth:
        interfaces_lines.extend(["", "auto eth0", "iface eth0 inet dhcp"])
    if has_wifi:
        interfaces_lines.extend(["", "auto wlan0", "iface wlan0 inet dhcp"])
    interfaces_content = "\n".join(interfaces_lines)

    return f"""
set -e

# Redefine variables inside container
TARGET="{target}"
ARCH="{arch}"
ALPINE_BRANCH="{alpine_branch}"
ALPINE_MIRROR="{alpine_mirror}"
IMAGE_SIZE_MB={image_size_mb}
DTOVERLAY="{dtoverlay}"
ROOTFS="{ROOTFS}"
BOOTFS="{BOOTFS}"

# --- BUILD FUNCTIONS ---

setup_environment() {{
    echo "--> 1. Installing build tools and setting up directories..."
    apk add --no-cache apk-tools openrc dosfstools mtools parted e2fsprogs

    mkdir -p "$ROOTFS" "$BOOTFS"

    # Copy keys for package integrity checking
    mkdir -p "$ROOTFS/etc/apk/keys"
    cp /etc/apk/keys/* "$ROOTFS/etc/apk/keys/"
}}

install_packages() {{
    echo "--> 2. Installing base system and packages..."
    apk --root "$ROOTFS" --initdb --arch "$ARCH" \\
        --allow-untrusted \\
        --repository "$ALPINE_MIRROR/$ALPINE_BRANCH/main" \\
        --repository "$ALPINE_MIRROR/$ALPINE_BRANCH/community" \\
        add \\
        alpine-base \\
        alpine-conf \\
        linux-rpi \\
        raspberrypi-bootloader \\
        linux-firmware-brcm \\
        linux-firmware-cypress \\
        openresolv \\
        dbus \\
        openrc \\
        e2fsprogs \\
        e2fsprogs-extra \\
        cloud-utils-growpart \\
        parted \\
        nano \\
        dropbear \\
        kbd \\
        kbd-bkeymaps \\
        iwd \\
        wpa_supplicant \\
        iw

    # Ensure initramfs-rpi is generated (in case triggers were deferred)
    if [ ! -f "$ROOTFS/boot/initramfs-rpi" ]; then
        KVER=$(ls "$ROOTFS/lib/modules" | head -n 1)
        if [ -n "$KVER" ] && [ -x "$ROOTFS/sbin/mkinitfs" ]; then
            echo "--> Generating initramfs-rpi for kernel $KVER..."
            chroot "$ROOTFS" /sbin/mkinitfs -o /boot/initramfs-rpi "$KVER"
        fi
    fi
}}

configure_system() {{
    echo "--> 3. Configuring base services, Drivers, and Networking..."

    mkdir -p "$ROOTFS/etc/runlevels/boot" "$ROOTFS/etc/runlevels/sysinit" "$ROOTFS/etc/runlevels/default"

    # Basic boot/sysinit services
    for srv in bootmisc hostname syslog modules sysctl networking urandom; do
        ln -sf /etc/init.d/"$srv" "$ROOTFS/etc/runlevels/boot/$srv"
    done
    for srv in devfs dmesg mdev; do
        ln -sf /etc/init.d/"$srv" "$ROOTFS/etc/runlevels/sysinit/$srv"
    done

    # Default services (Networking, D-Bus, Dropbear, NTPD)
    ln -sf /etc/init.d/dbus "$ROOTFS/etc/runlevels/default/dbus"
    ln -sf /etc/init.d/dropbear "$ROOTFS/etc/runlevels/default/dropbear"
    ln -sf /etc/init.d/ntpd "$ROOTFS/etc/runlevels/default/ntpd"

    # --- CRITICAL FIX: ENABLE WIFI DRIVERS ---
    echo "brcmfmac" > "$ROOTFS/etc/modules"

    # Configure APK repositories for Alpine 3.25 default CDN mirror
    cat <<REPOS > "$ROOTFS/etc/apk/repositories"
$ALPINE_MIRROR/$ALPINE_BRANCH/main
$ALPINE_MIRROR/$ALPINE_BRANCH/community
REPOS

    # Hostname
    echo "alpine-pi" > "$ROOTFS/etc/hostname"

    # Network Interfaces
    cat <<NET > "$ROOTFS/etc/network/interfaces"
{interfaces_content}
NET

    # Configure Dropbear
    mkdir -p "$ROOTFS/etc/dropbear"
    
    # --- COPY CUSTOM SCRIPT ---
    echo "--> Installing custom setup-interfaces-iwd.sh..."
    if [ -f "/input/setup-interfaces-iwd.sh" ]; then
        cp /input/setup-interfaces-iwd.sh "$ROOTFS/usr/sbin/setup-interfaces-iwd.sh"
        chmod +x "$ROOTFS/usr/sbin/setup-interfaces-iwd.sh"
    else
        echo "WARNING: setup-interfaces-iwd.sh was not found inside the container."
    fi
}}

create_custom_services() {{
    echo "--> 4. Creating custom services..."

    # --- RESIZE ROOTFS SERVICE ---
    cat <<'RESIZE_SERVICE' > "$ROOTFS/etc/init.d/resize-rootfs"
#!/sbin/openrc-run
description="Expands the root partition and filesystem to fill the SD card on first boot."

depend() {{
    need localmount
    before dbus
}}

start() {{
    ebegin "Expanding root filesystem to fill SD card"
    ROOT_DEV=$(awk '$2 == "/" && $1 ~ "^/dev/" {{print $1; exit}}' /proc/mounts)
    [ -z "$ROOT_DEV" ] && ROOT_DEV="/dev/mmcblk0p2"

    case "$ROOT_DEV" in
        *p[0-9]*)
            DISK="${{ROOT_DEV%p*}}"
            PART="${{ROOT_DEV##*p}}"
            ;;
        *)
            DISK=$(echo "$ROOT_DEV" | sed 's/[0-9]*$//')
            PART=$(echo "$ROOT_DEV" | sed 's/^[^0-9]*//')
            ;;
    esac

    # 1. Expand Partition Table (growpart exits 0=changed, 1=nochange, 2=error)
    growpart "$DISK" "$PART"
    rc=$?
    if [ "$rc" -ne 0 ] && [ "$rc" -ne 1 ]; then
        eerror "growpart failed on $DISK partition $PART (exit $rc)"
        eend 1
        return 1
    fi

    # 2. Resize Filesystem online
    if ! resize2fs "$ROOT_DEV"; then
        eerror "resize2fs failed on $ROOT_DEV"
        eend 1
        return 1
    fi

    # 3. Remove this script only after successful resize
    rc-update del resize-rootfs default
    eend 0
}}
RESIZE_SERVICE
    chmod +x "$ROOTFS/etc/init.d/resize-rootfs"
    ln -sf /etc/init.d/resize-rootfs "$ROOTFS/etc/runlevels/default/resize-rootfs"

    # --- SHOW IP SERVICE ---
    cat <<'IP_SERVICE' > "$ROOTFS/etc/init.d/show-ip"
#!/sbin/openrc-run
description="Display network IP address on the console."
depend() {{
    need local
}}
start() {{
    ebegin "Synchronizing system clock and checking IP Address"
    rc-service ntpd restart
    sleep 5 
    IP_ETH=$(ip a show eth0 2>/dev/null | grep 'inet ' | awk '{{print $2}}' | cut -d/ -f1)
    IP_WLAN=$(ip a show wlan0 2>/dev/null | grep 'inet ' | awk '{{print $2}}' | cut -d/ -f1)

    echo -e "\\n\\n*************************************************************" > /dev/tty1
    if [ -n "$IP_ETH" ]; then
        echo -e "* IP ADDRESS (ETH0):  $IP_ETH" >> /dev/tty1
    fi
    if [ -n "$IP_WLAN" ]; then
        echo -e "* IP ADDRESS (WLAN0): $IP_WLAN" >> /dev/tty1
    fi
    if [ -z "$IP_ETH" ] && [ -z "$IP_WLAN" ]; then
        echo -e "* IP ADDRESS: Not found" >> /dev/tty1
    fi
    echo -e "* SSH ENABLED (Dropbear): Login as root" >> /dev/tty1
    echo -e "*************************************************************\\n\\n" >> /dev/tty1
    eend 0
}}
IP_SERVICE
    chmod +x "$ROOTFS/etc/init.d/show-ip"
    ln -sf /etc/init.d/show-ip "$ROOTFS/etc/runlevels/default/show-ip"

    # --- SETUP MIRRORS SERVICE (Run Once on Success) ---
    cat <<'MIRROR_SERVICE' > "$ROOTFS/etc/init.d/setup-mirrors"
#!/sbin/openrc-run
description="Finds and configures the fastest APK repositories."
depend() {{
    after show-ip
}}
start() {{
    ebegin "Checking for active network connection"

    # 1. Fast Fail: Check if any interface has a global IP.
    if ! ip -o addr show scope global | grep -q "inet"; then
        ewarn "No global IP address detected. Will retry next boot."
        eend 0
        return 0
    fi

    ebegin "Checking internet connectivity..."
    
    # 2. Wait loop: Try pinging Google DNS (8.8.8.8)
    count=0
    while [ $count -lt 15 ]; do
        if ping -c 1 -W 1 8.8.8.8 >/dev/null 2>&1; then
            break
        fi
        sleep 1
        count=$((count+1))
    done
    
    # 3. If ping failed, exit gracefully so we try again next boot
    if [ $count -ge 15 ]; then
        ewarn "Internet unreachable. Will retry next boot."
        eend 0
        return 0
    fi

    ebegin "Internet ONLINE. Setting up fastest APK repositories..."
    
    # 4. Run setup-apkrepos
    CMD="setup-apkrepos"
    if [ -x /sbin/setup-apkrepos ]; then CMD="/sbin/setup-apkrepos"; fi
    if [ -x /usr/sbin/setup-apkrepos ]; then CMD="/usr/sbin/setup-apkrepos"; fi

    # 5. Execute command and check success
    if $CMD -1 -c > /dev/tty1 2>&1; then
        einfo "Mirrors configured successfully."
        # SUCCESS: Disable this service so it does not run again
        rc-update del setup-mirrors default
        eend 0
    else
        eerror "Failed to setup mirrors. Will retry next boot."
        eend 1
    fi
}}
MIRROR_SERVICE
    chmod +x "$ROOTFS/etc/init.d/setup-mirrors"
    ln -sf /etc/init.d/setup-mirrors "$ROOTFS/etc/runlevels/default/setup-mirrors"
}}

configure_bootloader() {{
    echo "--> 5. Finalizing bootloader configuration..."

    # fstab
    cat <<FSTAB > "$ROOTFS/etc/fstab"
/dev/mmcblk0p1 /boot vfat defaults 0 2
/dev/mmcblk0p2 /    ext4 defaults,noatime 0 1
FSTAB

    # Copy cmdline.txt from host mount
    if [ -f "/input/cmdline.txt" ]; then
        cp /input/cmdline.txt "$ROOTFS/boot/cmdline.txt"
        echo "Copied custom cmdline.txt"
    else
        echo "WARNING: cmdline.txt not found, using default fallback"
        echo "modules=loop,squashfs,sd-mod,usb-storage quiet root=/dev/mmcblk0p2 rootfstype=ext4 rootwait console=tty1" > "$ROOTFS/boot/cmdline.txt"
    fi

    # Copy config.txt from host mount
    if [ -f "/input/config.txt" ]; then
        cp /input/config.txt "$ROOTFS/boot/config.txt"
        echo "Copied custom config.txt"
    else
        echo "WARNING: config.txt not found, using default fallback"
        cat <<CONF > "$ROOTFS/boot/config.txt"
kernel=vmlinuz-rpi
initramfs initramfs-rpi followkernel
dtoverlay=vc4-kms-v3d
disable_overscan=1
include usercfg.txt
CONF
    fi

    # Ensure arm_64bit matches target architecture (required on Pi Zero 2 W / Pi 3 for aarch64)
    if [ "$ARCH" = "aarch64" ]; then
        if ! grep -q '^arm_64bit=1' "$ROOTFS/boot/config.txt"; then
            sed -i '1i arm_64bit=1' "$ROOTFS/boot/config.txt"
        fi
    else
        sed -i '/^arm_64bit=1/d' "$ROOTFS/boot/config.txt"
    fi

    # Apply target-specific VC4 KMS overlay (e.g., vc4-kms-v3d-pi5 on Pi 5)
    if grep -q '^dtoverlay=vc4-kms-v3d' "$ROOTFS/boot/config.txt"; then
        sed -i "s|^dtoverlay=vc4-kms-v3d.*|dtoverlay=$DTOVERLAY|" "$ROOTFS/boot/config.txt"
    fi
}}

generate_image() {{
    echo "--> 6. Generating Disk Image ($IMAGE_SIZE_MB MB)..."

    mv "$ROOTFS/boot"/* "$BOOTFS/" 2>/dev/null || true

    # Verify critical boot files exist before assembling the image
    for req in vmlinuz-rpi initramfs-rpi config.txt cmdline.txt; do
        if [ ! -f "$BOOTFS/$req" ]; then
            echo "ERROR: Required boot file '$req' is missing from $BOOTFS!"
            ls -la "$BOOTFS"
            exit 1
        fi
    done

    # 1. BOOT PARTITION
    dd if=/dev/zero of=boot.img bs=1M count=256
    mkfs.vfat -n BOOT -F 32 boot.img
    mcopy -i boot.img -s "$BOOTFS"/* ::/

    # 2. ROOT PARTITION
    ROOT_SIZE=$(( $IMAGE_SIZE_MB - 260 ))

    # Force 4K blocks so online resize2fs works on large SD cards even when ROOT_SIZE < 512M
    mkfs.ext4 -b 4096 -L ROOT -d "$ROOTFS" root.img "${{ROOT_SIZE}}M"

    # 3. COMBINE
    dd if=/dev/zero of=alpine-rpi.img bs=1M count="$IMAGE_SIZE_MB"
    parted -s alpine-rpi.img mklabel msdos
    parted -s alpine-rpi.img mkpart primary fat32 4MiB 260MiB
    parted -s alpine-rpi.img mkpart primary ext4 260MiB 100%
    parted -s alpine-rpi.img set 1 boot on

    dd if=boot.img of=alpine-rpi.img bs=1M seek=4 conv=notrunc
    dd if=root.img of=alpine-rpi.img bs=1M seek=260 conv=notrunc

    # Calculated timestamp for filename (inside container)
    TIMESTAMP_FINAL=$(date +%Y%m%d-%H%M%S)

    # Double curly braces ensure shell expands target/arch/branch/timestamp
    FINAL_IMG_NAME_INNER="alpine-${{TARGET}}-${{ARCH}}-${{ALPINE_BRANCH}}-${{TIMESTAMP_FINAL}}.img.gz"

    echo "--> Compressing to $FINAL_IMG_NAME_INNER..."
    gzip -c alpine-rpi.img > /output/"$FINAL_IMG_NAME_INNER"

    echo ">>> Disk Image Build Complete. Output file: $FINAL_IMG_NAME_INNER"
}}

main() {{
    setup_environment
    install_packages
    configure_system
    create_custom_services
    configure_bootloader
    generate_image
}}

main
"""


def main():
    target_help = ", ".join(
        f"{name} ({cfg['arch']})" for name, cfg in TARGETS.items()
    )
    parser = argparse.ArgumentParser(
        description="Build a custom Alpine Linux Raspberry Pi disk image."
    )
    parser.add_argument(
        "-t", "--target",
        default=DEFAULT_TARGET,
        choices=list(TARGETS.keys()),
        help=f"Target Raspberry Pi model (default: {DEFAULT_TARGET}). Options: {target_help}.",
    )
    parser.add_argument(
        "--arch",
        default=None,
        choices=sorted(DOCKER_PLATFORMS.keys()),
        help="Override target architecture (defaults to the architecture for --target).",
    )
    parser.add_argument(
        "--size",
        type=int,
        default=None,
        help="Override initial disk image size in MB (defaults to the size for --target).",
    )
    args = parser.parse_args()

    target = args.target
    target_cfg = TARGETS[target]
    arch = args.arch or target_cfg["arch"]
    image_size_mb = args.size or target_cfg["image_size_mb"]
    docker_platform = DOCKER_PLATFORMS[arch]

    required_files = ["setup-interfaces-iwd.sh", "config.txt", "cmdline.txt"]
    current_dir = os.getcwd()

    # 1. Check for prerequisite files
    for f in required_files:
        if not os.path.exists(f):
            print(f"Error: Required file '{f}' not found in current directory.")
            sys.exit(1)

    print(
        f">>> Starting Alpine {ALPINE_BRANCH} Builder for {target} "
        f"({target_cfg['description']}, {arch} / {docker_platform}) on {platform.system()}..."
    )

    internal_script = render_internal_script(
        target=target,
        arch=arch,
        alpine_branch=ALPINE_BRANCH,
        alpine_mirror=ALPINE_MIRROR,
        image_size_mb=image_size_mb,
        dtoverlay=target_cfg["dtoverlay"],
        has_eth=target_cfg["has_eth"],
        has_wifi=target_cfg["has_wifi"],
    )

    # 2. Construct Docker Command
    docker_cmd = [
        "docker", "run", "-i", "--rm",
        "--platform", docker_platform,
        "-v", f"{current_dir}:/output",
        "-v", f"{os.path.join(current_dir, 'setup-interfaces-iwd.sh')}:/input/setup-interfaces-iwd.sh:ro",
        "-v", f"{os.path.join(current_dir, 'config.txt')}:/input/config.txt:ro",
        "-v", f"{os.path.join(current_dir, 'cmdline.txt')}:/input/cmdline.txt:ro",
        ALPINE_IMAGE,
        "/bin/sh"
    ]

    # 3. Execute Docker
    try:
        subprocess.run(
            docker_cmd,
            input=internal_script.encode("utf-8"),
            check=True,
        )
    except subprocess.CalledProcessError as e:
        print(f"\n!!! Build Failed with error code {e.returncode} !!!")
        sys.exit(e.returncode)
    except FileNotFoundError:
        print("\n!!! Error: Docker not found. Is it installed and in your PATH? !!!")
        sys.exit(1)


if __name__ == "__main__":
    main()
