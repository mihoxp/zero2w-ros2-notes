#!/usr/bin/env python3
"""Show the Zero's network status on an SSD1306 I2C OLED (0x3C, 128x32 or 128x64).

  line 1  IP address of wlan0, or "No WiFi"
  line 2  SSID and signal (dBm)
  line 3  CPU temperature, load, UPS-Lite battery %
  (128x64 adds the hostname on top and the uptime at the bottom)

Usage: oled_status.py [--height 32|64] [--flip] [--interval 2]
Runs as root (wpa_cli). On SIGTERM (shutdown) it shows a message and leaves it on screen:
the OLED stays powered after the Pi halts.
"""
import argparse
import fcntl
import os
import signal
import socket
import subprocess
import sys
import time

from PIL import Image, ImageDraw, ImageFont

I2C_SLAVE = 0x0703
FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"


class SSD1306:
    def __init__(self, height, flip=False, bus=1, addr=0x3C):
        self.width, self.height = 128, height
        self.fd = os.open(f"/dev/i2c-{bus}", os.O_RDWR)
        fcntl.ioctl(self.fd, I2C_SLAVE, addr)
        seg, com = (0xA0, 0xC0) if flip else (0xA1, 0xC8)
        self.cmd(0xAE, 0xD5, 0x80, 0xA8, height - 1, 0xD3, 0x00, 0x40, 0x8D, 0x14, 0x20, 0x00,
                 seg, com, 0xDA, 0x02 if height == 32 else 0x12, 0x81, 0x8F, 0xD9, 0xF1,
                 0xDB, 0x40, 0xA4, 0xA6, 0xAF)
        self.last = None

    def cmd(self, *c):
        for b in c:
            os.write(self.fd, bytes([0x00, b]))

    def show(self, image):
        px = image.load()
        buf = bytearray()
        for page in range(self.height // 8):
            for x in range(self.width):
                b = 0
                for bit in range(8):
                    if px[x, page * 8 + bit]:
                        b |= 1 << bit
                buf.append(b)
        if buf == self.last:
            return
        self.cmd(0x21, 0, self.width - 1, 0x22, 0, self.height // 8 - 1)
        for i in range(0, len(buf), 16):
            os.write(self.fd, bytes([0x40]) + buf[i:i + 16])
        self.last = buf


def wlan_ip():
    out = subprocess.run(["ip", "-4", "-o", "addr", "show", "wlan0"], capture_output=True, text=True).stdout
    for word in out.split():
        if "/" in word and word[0].isdigit():
            return word.split("/")[0]
    return None


def wifi():
    try:
        out = subprocess.run(["wpa_cli", "-i", "wlan0", "status"], capture_output=True, text=True,
                             timeout=2).stdout
        status = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    except Exception:
        status = {}
    dbm = None
    try:
        with open("/proc/net/wireless") as f:
            for line in f:
                if line.strip().startswith("wlan0:"):
                    dbm = int(float(line.split()[3]))
    except (OSError, ValueError, IndexError):
        pass
    return status.get("ssid"), status.get("wpa_state", "?"), dbm


def battery():
    """UPS-Lite v1.3 (CW2015 at 0x62) percent, or None when the gauge does not answer."""
    try:
        fd = os.open("/dev/i2c-1", os.O_RDWR)
        try:
            fcntl.ioctl(fd, I2C_SLAVE, 0x62)
            os.write(fd, bytes([0x04]))
            return os.read(fd, 1)[0]
        finally:
            os.close(fd)
    except OSError:
        return None


def cpu_temp():
    with open("/sys/class/thermal/thermal_zone0/temp") as f:
        return int(f.read()) / 1000


def status_lines(height):
    ip = wlan_ip()
    ssid, state, dbm = wifi()
    bat = battery()
    line1 = ip if ip else ("No WiFi" if state != "COMPLETED" else "WiFi: no IP")
    line2 = f"{ssid or state} {dbm} dBm" if dbm is not None and ssid else (ssid or state)
    line3 = f"{cpu_temp():.0f}°C  L{os.getloadavg()[0]:.1f}  " + (f"B{bat}%" if bat is not None else "B--")
    lines = [line1, line2, line3]
    if height == 64:
        with open("/proc/uptime") as f:
            up = int(float(f.read().split()[0]))
        lines = [socket.gethostname()] + lines + [f"up {up // 3600}h{up % 3600 // 60:02d}m"]
    return lines


def render(oled, lines, size):
    font = ImageFont.truetype(FONT, size)
    img = Image.new("1", (oled.width, oled.height))
    draw = ImageDraw.Draw(img)
    step = oled.height // len(lines)
    for i, text in enumerate(lines):
        draw.text((0, i * step - 1), text, font=font, fill=1)
    oled.show(img)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--height", type=int, choices=(32, 64), default=32)
    ap.add_argument("--flip", action="store_true", help="rotate 180 degrees")
    ap.add_argument("--interval", type=float, default=2.0)
    args = ap.parse_args()
    oled = SSD1306(args.height, args.flip)
    size = 10 if args.height == 32 else 11

    def on_term(*_):
        render(oled, ["Shutting down", "wait for green", "LED off"], size)
        sys.exit(0)

    signal.signal(signal.SIGTERM, on_term)
    while True:
        try:
            render(oled, status_lines(args.height), size)
        except OSError as e:  # I2C glitch: try again next round
            print(f"oled: {e}", file=sys.stderr)
            oled.last = None
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
