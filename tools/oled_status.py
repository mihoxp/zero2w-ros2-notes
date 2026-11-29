#!/usr/bin/env python3
"""Show the Zero's network status on an SSD1306 I2C OLED (0x3C, 128x32 or 128x64).

  line 1  IP address of wlan0, or "No WiFi"
  line 2  SSID and signal (dBm)
  line 3  CPU temperature, load, UPS-Lite battery %
  (128x64 adds the hostname on top and the uptime at the bottom)

Boot diagnostics: while systemd is still starting, the screen shows instead
  BOOT <seconds> <IP or "no IP">
  the unit systemd is waiting on right now
  ROS services P(an-tilt) C(olor-vision) V(7rc-car), + = active, - = not yet
and every change of the waited-on unit is logged to /var/log/boot-progress.log. When the boot is
over it shows "Boot OK <seconds>" for 30 s, or alternates with "FAILED <unit>" while a unit has failed.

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


ROS_UNITS = (("P", "pan-tilt"), ("C", "color-vision"), ("V", "v7rc-car"))
BOOT_LOG = "/var/log/boot-progress.log"


def uptime_s():
    with open("/proc/uptime") as f:
        return float(f.read().split()[0])


def run(*cmd):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=3).stdout.strip()
    except Exception:
        return ""


class BootWatch:
    """While systemd is still starting: show elapsed time, the unit it is waiting on and the ROS
    services; log every change of the waited-on unit to BOOT_LOG. Afterwards: show the total boot
    time for a while, and any failed units."""

    def __init__(self):
        self.done_at = None
        self.last_job = None
        self.log = open(BOOT_LOG, "w", buffering=1)
        self.note(f"oled_status started (kernel + initramfs + early systemd took {uptime_s():.1f}s)")

    def note(self, text):
        self.log.write(f"{uptime_s():7.1f}s  {text}\n")

    def running_job(self):
        jobs = [line.split() for line in run("systemctl", "list-jobs", "--no-legend").splitlines()]
        running = [j[1] for j in jobs if len(j) >= 4 and j[3] == "running"]
        return running[0] if running else (jobs[0][1] if jobs and len(jobs[0]) > 1 else "")

    def lines(self):
        """Lines to show, or None for the normal status screen."""
        state = run("systemctl", "is-system-running") or "?"
        up = uptime_s()
        if state in ("initializing", "starting"):
            job = self.running_job()
            if job != self.last_job:
                self.note(f"waiting on {job or '-'}")
                self.last_job = job
            ip = wlan_ip()
            ros = " ".join(f"{k}{'+' if run('systemctl', 'is-active', u) == 'active' else '-'}"
                           for k, u in ROS_UNITS)
            return [f"BOOT {up:.0f}s {ip or 'no IP'}", (job or "...").replace(".service", ""), ros]
        if self.done_at is None:
            self.done_at = up
            self.note(f"boot finished: {state}")
            self.log.close()
        failed = run("systemctl", "list-units", "--failed", "--plain", "--no-legend").split()
        if failed:
            return None if int(up) % 6 < 3 else [f"FAILED ({state})", failed[0].replace(".service", ""),
                                                  f"boot {self.done_at:.0f}s"]
        if up - self.done_at < 30:
            return [wlan_ip() or "No WiFi", f"Boot OK {self.done_at:.0f}s",
                    f"{cpu_temp():.0f}°C  L{os.getloadavg()[0]:.1f}"]
        return None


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
    boot = BootWatch()
    while True:
        try:
            diag = boot.lines()
            render(oled, diag or status_lines(args.height), size)
            if diag and boot.done_at is None:  # booting: refresh every second
                time.sleep(1.0)
                continue
        except OSError as e:  # I2C glitch: try again next round
            print(f"oled: {e}", file=sys.stderr)
            oled.last = None
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
