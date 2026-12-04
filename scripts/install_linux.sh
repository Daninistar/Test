#!/usr/bin/env bash
# rnforge - instalador para Linux (Arch/Fedora/Ubuntu/Debian). Ejecutar con sudo.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
VENDOR="$ROOT/vendor"
mkdir -p "$VENDOR"
[[ $EUID -eq 0 ]] || { echo "Ejecuta con sudo"; exit 1; }

echo "==> dependencias de compilación"
if command -v pacman >/dev/null; then pacman -S --needed --noconfirm cmake gcc pciutils python-pip git
elif command -v dnf >/dev/null; then dnf install -y cmake gcc-c++ pciutils-devel python3-pip git
elif command -v apt-get >/dev/null; then apt-get install -y cmake g++ libpci-dev python3-pip python3-venv git
fi

echo "==> RyzenAdj (libryzenadj.so)"
if [[ ! -d "$VENDOR/RyzenAdj" ]]; then git clone --depth 1 https://github.com/FlyGoat/RyzenAdj "$VENDOR/RyzenAdj"; fi
cmake -S "$VENDOR/RyzenAdj" -B "$VENDOR/RyzenAdj/build" -DCMAKE_BUILD_TYPE=Release
cmake --build "$VENDOR/RyzenAdj/build" -j"$(nproc)"
install -m 755 "$VENDOR/RyzenAdj/build/libryzenadj.so" /usr/local/lib/
install -m 755 "$VENDOR/RyzenAdj/build/ryzenadj" /usr/local/bin/
ldconfig

echo "==> rnforge en /opt/rnforge (venv)"
python3 -m venv /opt/rnforge
/opt/rnforge/bin/pip install --upgrade pip >/dev/null
/opt/rnforge/bin/pip install -e "$ROOT[tui]"
ln -sf /opt/rnforge/bin/rnforge /usr/local/bin/rnforge

echo "==> servicio systemd"
install -m 644 "$ROOT/scripts/rnforge.service" /etc/systemd/system/rnforge.service
systemctl daemon-reload
systemctl enable rnforge.service

cat <<'EOF'

Parámetros de kernel recomendados (añádelos tú a GRUB_CMDLINE_LINUX o a tu bootloader):
    amd_pstate=active                 # EPP por hardware (CPPC) en Rembrandt
    amdgpu.ppfeaturemask=0xffffffff   # Overdrive de la RX 6550M (undervolt, clocks, límite potencia)
Acceso al SMU para RyzenAdj, una de las dos:
    * módulo ryzen_smu (DKMS):  https://github.com/amkillam/ryzen_smu   (recomendado)
    * o el parámetro  iomem=relaxed  (usa /dev/mem)

Después:  sudo rnforge diagnose   y   sudo systemctl start rnforge
EOF
