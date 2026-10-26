#!/bin/bash
# Сеть по USB-C проводу с маком: Pi видна маку как сетевая карта (CDC NCM).
# Только локальные адреса (169.254.x.x и fe80::): без раздачи адресов, без шлюза
# и DNS — интернет мака остаётся на его Wi-Fi. Wi-Fi самой Pi не трогается.
# NCM, а не ECM (g_ether): с ECM macOS 26 видит Pi, но его пакеты до Pi не доходят.
#
#   sudo bash usb-net.sh       включить сразу и при каждом старте Pi
#   sudo bash usb-net.sh off   убрать всё обратно
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "Нужен sudo: sudo bash $0 ${1:-}"; exit 1; }

CFG=/boot/firmware/config.txt
OVERLAY='dtoverlay=dwc2,dr_mode=peripheral'
BIN=/usr/local/sbin/vpc-usb-net
UNIT=/etc/systemd/system/vpc-usb-net.service
RULE=/etc/udev/rules.d/86-vpc-usb-net.rules
CONN=/etc/NetworkManager/system-connections/usb-mac.nmconnection
G=/sys/kernel/config/usb_gadget/vpc
# остались от первой версии на g_ether
OLD="/etc/modules-load.d/vpc-usb-net.conf /etc/modprobe.d/vpc-usb-net.conf"

gadget_down() {
    [ -d $G ] || return 0
    echo "" > $G/UDC 2>/dev/null || true
    rm -f $G/configs/c.1/ncm.usb0
    rmdir $G/configs/c.1/strings/0x409 $G/configs/c.1 $G/functions/ncm.usb0 \
          $G/strings/0x409 $G 2>/dev/null || true
}

gadget_up() {
    modprobe libcomposite
    mountpoint -q /sys/kernel/config || mount -t configfs none /sys/kernel/config
    for _ in $(seq 20); do [ -n "$(ls /sys/class/udc)" ] && break; sleep 0.5; done
    gadget_down
    mkdir -p $G/strings/0x409 $G/configs/c.1/strings/0x409 $G/functions/ncm.usb0
    echo 0x1d6b > $G/idVendor     # Linux Foundation
    echo 0x0104 > $G/idProduct    # Multifunction Composite Gadget
    echo 0x0100 > $G/bcdDevice
    echo 0x0200 > $G/bcdUSB
    hostname > $G/strings/0x409/serialnumber
    echo "Raspberry Pi" > $G/strings/0x409/manufacturer
    echo "vpc-robot USB network" > $G/strings/0x409/product
    echo "NCM" > $G/configs/c.1/strings/0x409/configuration
    echo 500 > $G/configs/c.1/MaxPower
    # постоянные MAC-адреса, иначе мак при каждой загрузке видит «новую» сетевую карту
    echo 02:76:70:63:00:01 > $G/functions/ncm.usb0/dev_addr
    echo 02:76:70:63:00:02 > $G/functions/ncm.usb0/host_addr
    ln -s $G/functions/ncm.usb0 $G/configs/c.1/
    ls /sys/class/udc | head -n1 > $G/UDC
}

case "${1:-on}" in
up)   gadget_up ;;
down) gadget_down ;;
off)
    systemctl disable --now vpc-usb-net.service 2>/dev/null || true
    gadget_down
    sed -i "\|^$OVERLAY\$|d" "$CFG"
    rm -f $BIN $UNIT $RULE $CONN $OLD
    systemctl daemon-reload
    nmcli connection reload || true
    echo "Убрано. Перезагрузите Pi: sudo reboot"
    ;;
on)
    [ -f "$CFG.before-usb-net" ] || cp "$CFG" "$CFG.before-usb-net"
    grep -qx "$OVERLAY" "$CFG" || printf '\n[all]\n%s\n' "$OVERLAY" >> "$CFG"
    rm -f $OLD
    modprobe -r g_ether 2>/dev/null || true
    install -m 755 "$0" $BIN

    # NetworkManager по умолчанию не трогает USB-гаджеты (85-nm-unmanaged.rules)
    echo 'SUBSYSTEM=="net", KERNEL=="usb0", ENV{NM_UNMANAGED}="0"' > $RULE
    cat > $CONN <<'EOF'
[connection]
id=usb-mac
type=ethernet
interface-name=usb0
autoconnect=true
autoconnect-priority=100

[ipv4]
method=link-local
never-default=true

[ipv6]
method=link-local
never-default=true
EOF
    chmod 600 $CONN
    cat > $UNIT <<EOF
[Unit]
Description=Сеть по USB-C проводу с маком (NCM)
After=sys-kernel-config.mount

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=$BIN up
ExecStop=$BIN down

[Install]
WantedBy=multi-user.target
EOF
    udevadm control --reload
    nmcli connection reload
    systemctl daemon-reload
    systemctl enable vpc-usb-net.service
    systemctl restart vpc-usb-net.service
    echo "Готово: сеть по проводу включена (NCM), перезагрузка не нужна."
    ;;
*) echo "Использование: sudo bash $0 [on|off]"; exit 1 ;;
esac
