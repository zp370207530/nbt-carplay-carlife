#!/usr/bin/env python3
"""NBT Android Auto installer.

Writes the Android Auto package (service + iDrive's "CarPlay / Android Auto" page, opened by holding BACK) to a BMW NBT head unit over
SSH. The user only enters the head unit's IP address and the root password; nothing is stored on the computer.

What install/uninstall change on the head unit (and nothing else):
  /var/opt/hmi/data/rw/NbtAndroidAutoRT/        settings, vid.dpi, logs/, snapshots/, the slot file, and the
                                                two slots slot-a/ and slot-b/: each a complete version (the real
                                                plugin, its XML and texts, boot.sh, the programs, the certificates)
  /var/opt/hmi/data/rw/Plugins/NbtAndroidAuto/  the loader libNbtAndroidAuto.so and the manifest: iDrive loads the
                                                loader, which loads the plugin of a slot (src/idrive/aa_loader.c)
The separate, explicitly confirmed "USB网卡兼容补丁" action can additionally replace /fs/sda0/bin/io-usb after exact
version/signature verification and backup. It never runs as part of install/uninstall.
Slots (user 2026-12-06): an install goes into one slot, by default the one not running, so the running version stays
as the fallback; --slot a|b (or the window's Slot field) chooses. The slot's "unproven" mark is set first, then the
files are written, then the mark is removed and the slot file names the slot: the loader never starts a half-written
slot, and a slot whose start did not run 2 minutes (a crash) is not started again; once it has run 2 minutes, the
plugin leaves "proven" in it and its starts are no longer checked (user 2026-12-11), until the next install into it
removes "proven". Every file is written as
<name>.tmp, read back and compared byte by byte, and only then renamed into place. The loader and the manifest change
together: written into NbtAndroidAutoRT/plugin.new and swapped in with two renames. Uninstall removes exactly these
two directories. In memory only (gone at the next reboot): the loader's link /fs/ram3/nbt-aa-slot, boot.sh's link of
the CarPlay call library for natp (/opt/speech/lib/liba2i_client.so), /fs/ram3, /dev/shmem.

GUI:  python3 nbt_aa_installer.py
CLI:  python3 nbt_aa_installer.py --cli install|uninstall|logs|reboot|patch-usb [--host 169.254.199.99] [--slot a|b] [--dry-run]
Needs: Python 3.8+ with tkinter (GUI) and paramiko (pip install paramiko). The release builds bundle both.
"""
import argparse
import getpass
import hashlib
import io
import json
import locale
import os
import posixpath
import re
import queue
import shlex
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

try:
    import paramiko
except ImportError:  # shown nicely by the GUI / CLI below
    paramiko = None

APP_NAME = '旅途NBT Carplay Carlife安装器 v3.0'
APP_VERSION = 'v3.0'
NEWLINE = chr(10)
# 用户在安装器里选的东西（GUI 与命令行都写这里，install() / 制作 U 盘时读）
OPTS = {'mode': '原厂', 'axis': '选择器', 'menu': '互联驾驶', 'order': '靠前', 'wcarlife': False}
# 入口在 iDrive 菜单里的位置：pluginApp 的 applicationType / applicationWeight
MENU_PLACES = {'互联驾驶': 'OnlineServices', '多媒体': 'Multimedia', '车辆信息': 'VehicleInformation'}
MENU_WEIGHTS = {'靠前': 200, '靠后': 9999}
DEFAULT_HOST = '169.254.199.99'
# 默认还是车机标准的 22（用户原则：车机的地址和默认端口都不改）。2026-12-27 实测这台 NBT 的 sshd 有时以
# `/bin/sshd -p 31` 启动、22 一时拒连，所以 22 连不上时自动再试一次 31：车上两个端口都能登录（两个都实测通）。
DEFAULT_PORT = 22
PORT_FALLBACK = 31
RT_DIR = '/var/opt/hmi/data/rw/NbtAndroidAutoRT'
PLUGIN_DIR = '/var/opt/hmi/data/rw/Plugins/NbtAndroidAuto'
SLOT_FILE = RT_DIR + '/slot'                    # "a" / "b": the slot the loader starts
SLOT_INFO = '/fs/ram3/nbt-aa-slot-info'         # the loader, this boot: running=a|b|none|disabled
SLOT_LINK = '/fs/ram3/nbt-aa-slot'              # the loader's link to the running slot
NATIVE_DIR = '/fs/ram3/nbt-aa-native'           # native_service's folder in RAM: its programs' logs of this boot
SLOT_MARK = 'unproven'
SLOT_PROVEN = 'proven'                          # the plugin, after the slot's 2 minutes: no mark from then on
PLUGIN_DIR_CP = '/var/opt/hmi/data/rw/Plugins/NbtCarPlay'   # 另一种 flat 布局的插件目录，装本版前要一起清掉

# 旅途 v1.0 的 U 盘模式：车机「软件升级」认的 SWIP 更新包。格式取自 2026.12.24 版实测产物——一个 tar，
# 第一项是把 SWIP 目录链到 /var 的符号链接，第二项是同名空文件，其余文件放在该前缀下（路径相对 /var）。
SWIP_NAME = 'SWIP_000014AF_002_255_077.xml'
SWIP_LEVEL = '423/114'
SWIP_FILE = 'UPD12345.BIN'
SWIP_MTIME = 1735689600                          # the plugin, after the slot's first 2 minutes: no mark from then on

# Optional compatibility patch for composite Wi-Fi+Bluetooth sticks such as 0bda:0823. It is never run as part of
# install: the GUI/CLI action must be chosen explicitly, and the exact original file and instruction bytes must match.
IO_USB_TARGET = '/fs/sda0/bin/io-usb'
IO_USB_ORIG_CK = (2694648875, 109364)
IO_USB_PATCH_CK = (1455107246, 109364)
IO_USB_PATCH_OFFSET = 0xacd5
IO_USB_SIG = bytes.fromhex('d80fb740046685c0752ec744240c6c060608c74424080100')
IO_USB_SIG_OFFSET = IO_USB_PATCH_OFFSET - 8
IO_USB_MV = "mv '%s/io-usb.patched.new' '%s'" % (RT_DIR, IO_USB_TARGET)
IO_USB_MOUNT_RW = 'mount -uw /fs/sda0'
IO_USB_MOUNT_RO = 'mount -ur /fs/sda0'
IO_USB_SYSTEM_COMMANDS = (IO_USB_MOUNT_RW, IO_USB_MOUNT_RO, IO_USB_MV)

# --------------------------------------------------------------------------------------------------------------------
# The safety net (user 2026-12-07, after the slot cleanup ran rm -rf on <slot>/. and <slot>/..): every command is
# checked before it is sent. A command that changes files may name only paths inside our two folders (and the
# loader's two RAM files); no '.' or '..' in a path, no wildcards, no variables, a relative path only after a cd into
# our folders; slay only for our own programs. Anything else is refused and nothing of that command reaches the head
# unit. The dry run (--dry-run) sends only the commands that read (READS) and prints the others.
# Also refused (2026-12-11; each of these got through before, test_installer_guard.py): a program the installer does
# not run (reboot, dd, ... were not looked at, only the programs in CHANGES and slay were), a command substitution
# (` or $( outside single quotes), a quoted operator ('&&' is a word to the shell, a separator to shlex: it hid
# "rm -rf '<ours>/x' '&&' cat /opt" as cat), an operator shlex returns as one run (');' and '&&(' hid the rm after them
# among the words before them; '>|' and '&>' write to a file), a slay naming any program not ours (only the last name
# was looked at); a cd counts only for what follows it with && (cd x || rm y, (cd x); rm y run rm elsewhere).
CHANGES = {'rm', 'rmdir', 'mv', 'cp', 'touch', 'mkdir', 'chmod', 'ln'}
READS = {'uname', 'test', 'ls', 'cksum', 'cat', 'pidin', 'grep', 'sed', 'true', 'sloginfo', 'tail',
         'ifconfig', 'uaputl'}                 # v1.3: the Wi-Fi hardware check only reads (no up, no channel set)
OTHERS = {'cd', 'echo', 'slay'}                 # the only other programs the installer runs (checked below)
OUR_PROGRAMS = {'native_service', 'nbt_cluster', 'nbt_remote', 'nbt_carplay', 'nbt_carlife', 'oneplus_native',
                'nbt_wifi', 'nbt_decoder', 'nbt_remote', 'nbt_knob', 'nbt_hwvideo'}
SEPARATORS = {'&&', '||', ';', '(', ')', '|', '&'}
OPERATOR_CHARS = '();<>|&'                      # shlex's punctuation_chars


def simple_commands(command):
    """[(words, redirect targets, the separator after it)] of a shell command line, split at && || ; ( ) | &.
    ValueError for an operator the check does not know."""
    lex = shlex.shlex(command, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    result, words, targets, redirect = [], [], [], None
    for token in list(lex) + [';']:
        if token in SEPARATORS:
            if words or targets:
                result.append((words, targets, token))
            words, targets = [], []
        elif token in ('>', '>>', '>&'):
            redirect = token
        elif redirect:
            if not (redirect == '>&' and (token.isdigit() or token == '-')):   # 2>&1: a descriptor, no file
                targets.append(token)
            redirect = None
        elif token and all(c in OPERATOR_CHARS for c in token):
            raise ValueError('a shell operator the check does not follow: %s' % token)
        else:
            words.append(token)
    return result


def live_syntax(command):
    """A command substitution (` or $( outside single quotes) or a quoted operator in command, or None."""
    state, start, i = None, 0, 0
    while i < len(command):
        c = command[i]
        if state != "'" and c == '\\':
            i += 2
            continue
        if state != "'" and (c == '`' or command.startswith('$(', i)):
            return 'a command substitution'
        if c in '\'"' and state in (None, c):
            if state and command[start:i] and all(p in OPERATOR_CHARS for p in command[start:i]):
                return 'a quoted shell operator: %s' % command[start - 1:i + 1]
            state, start = (None if state else c), i + 1
        i += 1
    return None


def refused(command, root=''):
    """Why command must not be sent, or None."""
    allowed = [RT_DIR, PLUGIN_DIR, PLUGIN_DIR_CP, SLOT_LINK, SLOT_INFO, '/fs/ram3/nbt-cp-bt-mode',
               '/fs/ram3/nbt-aa-native', '/fs/ram3/nbt-aa-hidden', '/fs/ram3/nbt-aa-leave', '/fs/ram3/nbt-aa-tuikey',
               '/fs/ram3/nbt-aa-rekey', '/fs/ram3/nbt-aa-show', '/fs/ram3/nbt-aa-oem', '/fs/ram3/nbt-aa-phone-back',
               '/fs/ram3/nbt-cp-ui', '/fs/ram3/core'] + ([root + RT_DIR, root + PLUGIN_DIR] if root else [])   # CN: the ram3 runtime files are ours (cleanup button)
    problem = live_syntax(command)
    if problem:
        return problem
    try:
        commands = simple_commands(command)
    except ValueError as exc:
        return 'cannot read the command (%s)' % exc
    cwd = None

    def outside(path):
        if any(c in path for c in '*?[$`~'):
            return 'a wildcard or variable in %s' % path
        if not path.startswith('/'):
            if cwd is None:
                return 'a relative path without a cd into our folders: %s' % path
            path = cwd + '/' + path
        if any(part in ('.', '..') for part in path.split('/')):
            return "'.' or '..' in %s" % path
        path = posixpath.normpath(path)
        if not any(path == a or path.startswith(a + '/') for a in allowed):
            return 'outside our folders: %s' % path
        return None

    last = '&&'
    for words, targets, after in commands:
        if last != '&&':
            cwd = None                             # a cd holds only for what follows it with &&
        last = after
        while words and '=' in words[0] and not words[0].startswith('/'):
            words = words[1:]                      # VAR=value before the program
        for target in targets:
            if target == '/dev/null':
                continue
            problem = outside(target)
            if problem:
                return 'writes ' + problem
        if not words:
            continue
        verb, args = posixpath.basename(words[0]), [w for w in words[1:] if not w.startswith('-')]
        if verb not in CHANGES | READS | OTHERS:
            return 'a program the installer does not run: %s' % verb
        if verb == 'cd':
            problem = outside(args[0]) if args else 'cd without a folder'
            if problem:
                return problem
            cwd = posixpath.normpath(args[0] if args[0].startswith('/') else (cwd or '') + '/' + args[0])
        elif verb in CHANGES:
            if verb == 'chmod':
                args = args[1:]                    # the mode
            if not args:
                return '%s without a path' % verb
            for arg in args:
                if arg == '2':                     # the 2 of 2>/dev/null
                    continue
                problem = outside(arg)
                if problem:
                    return '%s: %s' % (verb, problem)
        elif verb == 'slay':
            names = [w for i, w in enumerate(words[1:], 1) if not w.startswith('-') and words[i - 1] != '-s']
            if not names or any(n not in OUR_PROGRAMS for n in names):
                return 'slay of a program that is not ours: %s' % ' '.join(words)
    return None


def reads_only(command):
    """True when every part of command only reads (the dry run sends these)."""
    try:
        commands = simple_commands(command)
    except ValueError:
        return False
    for words, targets, _ in commands:
        if any(t not in ('/dev/null',) for t in targets):
            return False
        if words and posixpath.basename(words[0]) not in READS:
            return False
    return True


def payload_dir():
    base = Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parent))
    return base / 'payload'


# --------------------------------------------------------------------------------------------------------------------
# texts
def _is_german():
    names = [os.environ.get(k, '') for k in ('LC_ALL', 'LC_MESSAGES', 'LANG')]
    try:
        names.append(locale.getlocale()[0] or '')
    except ValueError:
        pass
    if sys.platform == 'win32':
        try:
            import ctypes
            if ctypes.windll.kernel32.GetUserDefaultUILanguage() & 0x3ff == 0x07:
                return True
        except Exception:
            pass
    return any(n.lower().startswith(('de', 'german')) for n in names)


GERMAN = _is_german()
T = {
    'host': ('IP-Adresse des NBT',
        'NBT 主机 IP 地址'),
    'port': ('Port',
        '端口'),
    'user': ('Benutzer',
        '用户名'),
    'password': ('Passwort',
        '密码'),
    'install': ('Installieren / Aktualisieren',
        '安装 / 更新'),
    'uninstall': ('Deinstallieren',
        '卸载'),
    'logs': ('Diagnose-Logs speichern',
        '保存诊断日志'),
    'reboot': ('Head Unit neu starten',
        '重启 NBT'),
    'patch_usb': ('USB-WLAN-Kompatibilitaetspatch',
        'USB网卡兼容补丁'),
    'confirm_patch_usb': ('Den io-usb-Kompatibilitaetspatch wirklich anwenden?',
        '只在 Wi-Fi + 蓝牙一体的复合 USB 网卡（0bda:0820 / 0821 / 0823 / 8822）上需要。此操作会修改车机 /fs/sda0/bin/io-usb 的 1 个字节：先读取本车文件、校验版本与指令签名、备份原文件，任何不匹配都会拒绝写入；补丁重启后生效。确定继续吗？'),
    'intro': ('Laptop per Ethernet (ENET) ans NBT, Zuendung an, IP und root-Passwort eingeben.',
        '旅途 NBT CarPlay / CarLife 安装器 ' + APP_VERSION + '  ·  作者：旅途  ·  完全免费，不得用于商业用途\n'
        '\n'
        '一、U 盘安装：插 FAT32 U 盘 → 刷新 U 盘 → 槽位「自动」→ 制作安装 U 盘 →\n'
        '     U 盘插车上 USB 口，iDrive「软件升级」→ 重启车机。\n'
        '二、SSH 安装：ENET 网线接车机，点火开关打开 → 车机 ' + DEFAULT_HOST + ' / root / 密码 →\n'
        '     安装 / 更新 → 重启车机。\n'
        '三、车上装过别的版本：选「先彻底卸载旧版再装」，装完重启车机再验收。\n'
        '四、装了什么：无线 CarPlay + 有线 CarPlay + 有线 CarLife + 无线 CarLife（v2.0 可选）；\n'
        '     菜单入口在「互联驾驶 / 多媒体 / 车辆信息」三选一。\n'
        '五、可选设置：CarLife 旋钮（原厂 / 反转）、入口菜单、入口排序、无线 CarLife；改完重装一次生效。\n'
        '六、本机工具：网卡支持检测（62 个型号）、车机 Wi-Fi 检测（只读）、\n'
        '     网卡兼容补丁（Wi-Fi + 蓝牙复合卡必须装）。\n'
        '七、无线 CarLife：勾上后车机自己起热点“LT-NBT-CarLife”，密码 lutu88888888；\n'
        '     手机第一次输一次密码，之后自动连接。用原车自带 Wi-Fi 模块，不用 USB 网卡。\n'
        '八、风险自担：刷写车机有风险，出问题按备份还原；完整说明见发布包《旅途安装器-使用说明.txt》。'),
    'confirm_uninstall': ('Android Auto wirklich vom NBT entfernen?',
        '确定要从 NBT 上卸载吗？'),
    'confirm_reboot': ('Head Unit wirklich neu starten?',
        '确定要重启 NBT 吗？'),
    'done_install': ('Fertig. Jetzt das iDrive neu starten (Knopf "Head Unit neu starten" oder Ein/Aus-Knopf ca. 30 s halten). Danach: BACK gedrueckt halten oeffnet CarPlay / Android Auto.',
        '完成。现在重启车机（点「重启车机」按钮，或长按中控音量旋钮约 30 秒）。重启后在 iDrive 里：按住 BACK 键打开 CarPlay / CarLife 入口。'),
    'done_uninstall': ('Entfernt. Nach dem naechsten iDrive-Neustart ist alles weg.',
        '已卸载。下次重启 NBT 后菜单入口消失。'),
    'busy': ('Bitte warten ...',
        '请稍候 ...'),
    'rebooting': ('Starte die Head Unit neu (nbt_reset) ...',
        '正在重启车机（nbt_reset）...'),
    'reboot_no_bin': ('nbt_reset ist auf der Head Unit noch nicht installiert, versuche direkten Reset ueber ENET ...',
        '车机上还没有 nbt_reset，改用笔记本直连重启...'),
    'gateway_searching': ('Suche das Gateway des Autos (HSFZ) ...',
        '正在搜索车辆网关 ...'),
    'gateway_found': ('Gateway gefunden: %s',
        '已找到并保存车辆网关（用于「重启 NBT」）：%s'),
    'gateway_none': ('Kein Gateway gefunden: ENET-Kabel und Zuendung pruefen, oder Passwort fuer SSH eingeben.',
        '广播未找到网关，改为直连车机重启。'),
    'reboot_via_gateway': ('Sende den Reset ueber das Gateway %s (direkt vom Laptop) ...',
        '正在通过 %s 发送重启...'),
    'rebooted': ('Die Head Unit startet neu.',
        '重启命令已被接受，车机正在重启。'),
    'no_paramiko': ('Das Python-Paket "paramiko" fehlt: pip install paramiko',
        '缺少 Python 包 "paramiko"：pip install "paramiko>=3.4,<4"'),
    'error': ('Fehler',
        '错误'),
    'slot': ('Slot',
        '槽位'),
    'slot_auto': ('der nicht laufende (Standard)',
        '自动（装到非运行槽，推荐）'),
    'slot_target': ('Installiere in Slot %s (laeuft gerade: %s)',
        '安装到槽位 %s（当前运行：%s）'),
    'slot_none': ('keiner',
        '无'),
    'slot_done': ('Slot %s ist komplett und wird ab dem naechsten Start verwendet.',
        '槽位 %s 已完整写入，下次启动生效。'),
    'logs_pending': ('Achtung: Version %s ist installiert, laeuft aber noch nicht, diese Logs sind von der alten. Erst die Head Unit neu starten (Knopf "Head Unit neu starten"), dann die Logs erneut speichern.',
        '注意：版本 %s 已安装但尚未重启生效，这些日志来自旧版本，请先重启再看新问题。'),
    'old_payload': ('Das Paket ist von vor den Slots (2026-12-06): mit make_payload.py neu bauen.',
        '安装包是槽位布局之前的格式（2026-12-06），请重新打包。'),
    'restart_direct': ('NBT direkt neu starten',
        '备用重启（直连车机）'),
    'restart_direct_sending': ('Sende den Neustart direkt an das NBT %s (ohne Gateway) ...',
        '正在直连车机 %s 发送重启指令（绕过网关） ...'),
    'credits': ('Credits / Lizenzen',
        '致谢 / 许可'),
    'clean': ('Cache und Reste loeschen',
        '一键清理缓存碎片'),
    'confirm_clean': ('Wirklich die Laufzeit-Dateien und Logs auf dem NBT loeschen? Einstellungen bleiben.',
        '确定清理车机里的运行时碎片、老日志和残留状态吗？（设置和槽位文件保留，清完建议重启一次）'),
    'done_clean': ('Cache geloescht. Ein Neustart ist empfohlen.',
        '清理完成。建议点「重启NBT」让车机干净启动一次。'),
}


def tr(key):
    return T[key][0 if GERMAN else 1]


SOURCE_URL = 'https://github.com/valinet/nbt-aacp'
CREDITS = ('旅途 NBT CarPlay / CarLife 安装器 ' + APP_VERSION + '  ·  作者：旅途  ·  完全免费，不得用于商业用途' + '\n' +
           'Built on open source: valinet/nbt-aacp, JayJay3071/nbt-android-auto.' + '\n' +
           'Required Notice: Copyright (c) 2026 Valentin Radu <valentin.radu@valinet.ro>')


def credits_text():
    """CREDITS plus the full text of Valentin Radu's permission from the payload."""
    path = payload_dir() / 'rt' / 'PERMISSION-valinet-binary-releases.txt'
    try:
        permission = path.read_text(encoding='utf-8')
    except OSError:
        permission = '(PERMISSION-valinet-binary-releases.txt is missing in the payload; see %s)' % SOURCE_URL
    return ('%s\n\nRequired Notice: Copyright (c) 2026 Valentin Radu <valentin.radu@valinet.ro>\n\n%s\n'
            'Source: %s (his programs in source form under GPL-3.0-only)' % (CREDITS, permission, SOURCE_URL))


class InstallError(Exception):
    pass


# --------------------------------------------------------------------------------------------------------------------
# SSH access (exec channels only: the NBT's sshd has no reliable SFTP)
class Nbt:
    def __init__(self, host, port, user, password=None, key_file=None, log=print, dry_run=False):
        self.log = log
        self.host = host        # 重启时要拿它推本机对着车机的 ENET 源地址（找网关用）
        self.root = ''          # install / uninstall / save_logs set it (a test directory below which they work)
        self.dry_run = dry_run
        self.client = paramiko.SSHClient()
        # Lay users cannot verify host keys; the link is a direct cable to the car. The fingerprint is logged.
        self.client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        try:
            pkey = paramiko.RSAKey.from_private_key_file(key_file) if key_file else None
            ports = [port]
            if port in (22, PORT_FALLBACK):
                ports.append(PORT_FALLBACK if port == 22 else 22)   # 车上 sshd 两个端口都可能开，22 拒连时再试 31
            last = None
            for one in ports:
                try:
                    self.client.connect(host, port=one, username=user, password=password, pkey=pkey,
                                        disabled_algorithms={'pubkeys': ['rsa-sha2-512', 'rsa-sha2-256']} if pkey else None,
                                        look_for_keys=False, allow_agent=False, timeout=20, banner_timeout=60,
                                        auth_timeout=60)
                except (socket.timeout, OSError) as exc:
                    last = (one, exc)
                    if one == ports[-1]:
                        raise
                    if port in (22, PORT_FALLBACK):
                        self.log('SSH %d 端口不通（%s），改试 %d …' % (one, exc, ports[1]))
                    continue
                port = one
                break
        except paramiko.AuthenticationException:
            raise InstallError('Login failed: wrong user or password.' if not GERMAN else
                               'Anmeldung fehlgeschlagen: Benutzer oder Passwort falsch.')
        except paramiko.SSHException as exc:
            if 'host key' in str(exc).lower():
                raise InstallError('The NBT only offers ssh-rsa host keys, which paramiko %s no longer supports. '
                                   'Use paramiko 3.x: pip install "paramiko>=3.4,<4"' % paramiko.__version__)
            raise InstallError('SSH error: %s' % exc)
        except (socket.timeout, OSError) as exc:
            raise InstallError(('No connection to %s:%d (%s). Cable, IP address and ignition?' if not GERMAN else
                                'Keine Verbindung zu %s:%d (%s). Kabel, IP-Adresse und Zuendung pruefen.')
                               % (host, port, exc))
        key = self.client.get_transport().get_remote_server_key()
        self.log('SSH %s@%s:%d  host key %s %s' % (user, host, port, key.get_name(),
                                                   hashlib.sha256(key.asbytes()).hexdigest()[:32]))
        self.client.get_transport().set_keepalive(15)

    def close(self):
        self.client.close()

    def run(self, command, stdin=b'', timeout=120, check=True, allow_system_patch=False):
        problem = refused(command, self.root)
        exact_patch_command = allow_system_patch and command in IO_USB_SYSTEM_COMMANDS
        if problem and not exact_patch_command:
            raise InstallError('Refused, nothing of it sent to the head unit (%s): %s' % (problem, command))
        if self.dry_run and not reads_only(command):
            self.log('  dry run, not sent: %s' % command)
            return 0, b'', b''
        return self.execute(command, stdin, timeout, check)

    def execute(self, command, stdin, timeout, check):
        """The command over an exec channel (only through run, which checks it first)."""
        channel = self.client.get_transport().open_session(timeout=20)
        channel.settimeout(timeout)
        channel.exec_command(command)
        if stdin:
            view = memoryview(stdin)
            for offset in range(0, len(view), 32768):
                channel.sendall(view[offset:offset + 32768])
        channel.shutdown_write()
        out, err = bytearray(), bytearray()
        deadline = time.monotonic() + timeout
        while True:
            while channel.recv_ready():
                out.extend(channel.recv(65536))
            while channel.recv_stderr_ready():
                err.extend(channel.recv_stderr(65536))
            # done at EOF, not at the exit status: OpenSSH sends that as soon as the command exits, ahead of output
            # still in its buffer (session.c, session_exit_message), so a 1 MB read-back came back short whenever
            # the link was slower than the head unit (against a local OpenSSH behind 100 Mbit: every time)
            if (channel.eof_received or channel.closed) and channel.exit_status_ready() \
                    and not channel.recv_ready() and not channel.recv_stderr_ready():
                break
            if time.monotonic() > deadline:
                channel.close()
                raise InstallError('Timeout: ' + command)
            time.sleep(0.02)
        code = channel.recv_exit_status()
        channel.close()
        if check and code != 0:
            raise InstallError('Command failed (%d): %s\n%s' % (code, command, (err or out).decode('utf-8', 'replace')))
        return code, bytes(out), bytes(err)

    def put(self, data, target, mode):
        """Write data to target atomically: target.tmp, read back, compare, chmod, rename."""
        tmp = target + '.tmp'
        if self.dry_run:
            problem = refused("cat > '%s'" % tmp, self.root)
            if problem:
                raise InstallError('Refused (%s): %s' % (problem, target))
            self.log('  dry run, not written: %s (%d bytes)' % (target, len(data)))
            return
        self.run("cat > '%s'" % tmp, stdin=data)
        _, back, _ = self.run("cat '%s'" % tmp)
        if back != data:
            self.run("rm -f '%s'" % tmp, check=False)
            raise InstallError('Read-back mismatch: %s (%d of %d bytes back)' % (target, len(back), len(data)))
        self.run("chmod %s '%s' && mv '%s' '%s'" % (mode, tmp, tmp, target))


# --------------------------------------------------------------------------------------------------------------------
def _crc_table():
    table = []
    for i in range(256):
        c = i << 24
        for _ in range(8):
            c = ((c << 1) ^ 0x04C11DB7) if c & 0x80000000 else (c << 1)
        table.append(c & 0xFFFFFFFF)
    return table


_CRC_TABLE = _crc_table()


def posix_cksum(data):
    """The POSIX cksum CRC (what `cksum` prints first): CRC-32/CKSUM over the data and its length."""
    crc = 0
    for b in data:
        crc = ((crc << 8) & 0xFFFFFFFF) ^ _CRC_TABLE[((crc >> 24) ^ b) & 0xFF]
    n = len(data)
    while n:
        crc = ((crc << 8) & 0xFFFFFFFF) ^ _CRC_TABLE[((crc >> 24) ^ (n & 0xFF)) & 0xFF]
        n >>= 8
    return (~crc) & 0xFFFFFFFF


def installed_sums(nbt, targets):
    """{target: (crc, size)} of the files already on the head unit, from one `cksum` call. Empty when the head unit has
    no cksum or its output is not the POSIX form: then every file is written, as before."""
    code, out, _ = nbt.run('cksum ' + ' '.join("'%s'" % t for t in targets) + ' 2>/dev/null', check=False)
    sums = {}
    for line in out.decode('utf-8', 'replace').splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            sums[parts[2]] = (int(parts[0]), int(parts[1]))
    return sums


def io_usb_patch_bytes(data):
    """The original io-usb with the zero-bandwidth-endpoint rejection branch changed to a jump.

    No BMW/QNX bytes are embedded in this installer: the original is read from that head unit, the exact size, POSIX
    cksum and instruction bytes are checked, and one byte is changed in memory. Anything else is refused."""
    if len(data) != IO_USB_ORIG_CK[1] or posix_cksum(data) != IO_USB_ORIG_CK[0]:
        raise InstallError('io-usb 版本不匹配：不是已知的 QNX 6.5 原版，拒绝写入')
    sig = data[IO_USB_SIG_OFFSET:IO_USB_SIG_OFFSET + len(IO_USB_SIG)]
    if sig != IO_USB_SIG or data[IO_USB_PATCH_OFFSET] != 0x75:
        raise InstallError('io-usb 补丁点指令签名不匹配，拒绝写入')
    patched = bytearray(data)
    patched[IO_USB_PATCH_OFFSET] = 0xeb
    patched = bytes(patched)
    if len(patched) != IO_USB_PATCH_CK[1] or posix_cksum(patched) != IO_USB_PATCH_CK[0]:
        raise InstallError('内部错误：生成的 io-usb 补丁校验失败，未写入')
    return patched


def apply_io_usb_patch(nbt, log):
    """Apply the optional one-byte io-usb compatibility patch. Explicit action only; never part of install."""
    if nbt.root:
        raise InstallError('io-usb 补丁只能用于真实车机，不能用于测试 root 目录')
    if nbt.dry_run:
        raise InstallError('dry-run 不支持 io-usb 补丁演练')
    log('检查车机 io-usb（不内嵌任何 BMW/QNX 文件，只读取本车原版）...')
    code, original, err = nbt.run("cat '%s'" % IO_USB_TARGET, check=False)
    if code != 0:
        raise InstallError('无法读取 %s：%s' % (IO_USB_TARGET, err.decode('utf-8', 'replace').strip()))
    if len(original) == IO_USB_PATCH_CK[1] and posix_cksum(original) == IO_USB_PATCH_CK[0]:
        log('io-usb 已经是补丁版，无需写入；重启后生效')
        return False
    patched = io_usb_patch_bytes(original)
    log('io-usb 原版校验通过：cksum %d，大小 %d' % IO_USB_ORIG_CK)

    backup_path = RT_DIR + '/io-usb.orig'
    code, backup, _ = nbt.run("cat '%s'" % backup_path, check=False)
    if code == 0:
        if backup != original:
            raise InstallError('已有 io-usb.orig 备份与本车原版不一致，拒绝覆盖')
        log('原版备份已存在并一致：' + backup_path)
    else:
        log('先备份原版到 ' + backup_path)
        nbt.put(original, backup_path, '664')

    log('写入并校验补丁副本（仍在普通数据分区）...')
    nbt.put(patched, RT_DIR + '/io-usb.patched.new', '775')
    nbt.put(patched, RT_DIR + '/io-usb.patched.keep', '775')
    rollback = '\n'.join([
        '#!/bin/sh',
        'mount -uw /fs/sda0',
        'cp %s/io-usb.orig %s/io-usb.restore' % (RT_DIR, RT_DIR),
        'mv %s/io-usb.restore %s' % (RT_DIR, IO_USB_TARGET),
        'mount -ur /fs/sda0',
        'echo io-usb original restored',
        '',
    ]).encode('ascii')
    nbt.put(rollback, RT_DIR + '/io-usb-rollback.sh', '700')

    log('校验完成，临时恢复 /fs/sda0 写入并原子替换 io-usb；不会结束正在运行的 USB 进程')
    nbt.run(IO_USB_MOUNT_RW, allow_system_patch=True)
    try:
        nbt.run(IO_USB_MV, allow_system_patch=True)
    finally:
        nbt.run(IO_USB_MOUNT_RO, allow_system_patch=True)
    code, final, err = nbt.run("cat '%s'" % IO_USB_TARGET, check=False)
    if code != 0 or len(final) != IO_USB_PATCH_CK[1] or posix_cksum(final) != IO_USB_PATCH_CK[0]:
        raise InstallError('替换后校验失败：请立即用 %s/io-usb-rollback.sh 回滚' % RT_DIR)
    log('io-usb 补丁写入成功：重启 NBT 后生效；回滚脚本：%s/io-usb-rollback.sh' % RT_DIR)
    return True


def load_manifest():
    directory = payload_dir()
    manifest_path = directory / 'manifest.json'
    if not manifest_path.exists():
        raise InstallError('Payload missing: ' + str(manifest_path))
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    for entry in manifest['files']:
        data = (directory / entry['source']).read_bytes()
        if hashlib.sha256(data).hexdigest() != entry['sha256']:
            raise InstallError('Payload damaged: ' + entry['source'])
        entry['data'] = data
    return manifest



def load_package():
    """读 payload 并把显示版本定为 v1.0（安装日志、车机「关于」里的版本号都用它）。"""
    manifest = load_manifest()
    manifest['version'] = APP_VERSION
    return manifest


def customize(manifest=None, menu=None, order=None):
    """按「入口菜单位置 / 排序」改写入口描述（pluginApp 的 applicationType / applicationWeight）。

    与同行的做法一致：applicationType 决定挂在哪个菜单，applicationWeight 数字越大越靠后。
    """
    manifest = manifest if manifest is not None else load_package()
    place = MENU_PLACES.get(menu or OPTS['menu'], 'OnlineServices')
    weight = MENU_WEIGHTS.get(order or OPTS['order'], 200)
    for entry in manifest['files']:
        if not entry['target'].endswith('/NbtAndroidAuto.xml'):
            continue
        xml = entry['data'].decode('utf-8')
        xml = re.sub(r'(<pluginApp[^>]*applicationType=")[^"]*(")', lambda m: m.group(1) + place + m.group(2), xml, count=1)
        xml = re.sub(r'(<pluginApp[^>]*applicationWeight=")[^"]*(")', lambda m: m.group(1) + str(weight) + m.group(2), xml, count=1)
        entry['data'] = xml.encode('utf-8')
    return manifest


def fix_about(manifest=None):
    """车机「关于」页：版本号跟安装器一致，版权行去掉旧署名（用户 2026-12-27 要求）。

    车机上的关于页文字来自 slot/NbtAndroidAuto.xml 与 cn-texts/<语言>.txt 里的第 145 条，
    包里原本写死「旅途 NBT CarPlay / CarLife v1.0」，装任何新版本都还是 v1.0，所以这里按 APP_VERSION 改写。
    """
    manifest = manifest if manifest is not None else load_package()
    version = re.compile(r'旅途 NBT CarPlay / CarLife v[\d.]+')
    for entry in manifest['files']:
        target = entry['target']
        if not (target.endswith('/NbtAndroidAuto.xml') or '/cn-texts/' in target):
            continue
        try:
            text = entry['data'].decode('utf-8')
        except UnicodeDecodeError:
            continue
        new = version.sub('旅途 NBT CarPlay / CarLife ' + APP_VERSION, text)
        new = new.replace('© 2026 旅途；基于 valinet /  开源工程。',
                          '© 2026 旅途 · 完全免费，不得用于商业用途。')
        if new != text:
            entry['data'] = new.encode('utf-8')
    # v2.7（用户 2026-12-27：车上「关于」还是 v1.0）：车机看到的关于页文字是插件资源包里的第 145 条
    # （NbtAndroidAuto_ALL_Texts.zip，build 时从 src/idrive/cn-texts/*.txt 打出来的），XML 里的 text= 只是
    # 静态回退。只改 XML 不改这个包，装多少版都显示 v1.0。这里把包里每个语言的 145= 行按版本号重写。
    for entry in manifest['files']:
        if not entry['target'].endswith('NbtAndroidAuto_ALL_Texts.zip'):
            continue
        raw = entry['data']
        out = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(raw)) as zin, \
                zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED) as zout:
            for info in zin.infolist():
                data = zin.read(info.filename)
                if info.filename.endswith('.txt'):
                    try:
                        text = data.decode('utf-8')
                    except UnicodeDecodeError:
                        text = None
                    if text is not None:
                        lines = []
                        for line in text.splitlines(True):
                            if line.startswith('145='):
                                line = '145=旅途 NBT CarPlay / CarLife %s\n' % APP_VERSION
                            lines.append(line)
                        data = ''.join(lines).encode('utf-8')
                zout.writestr(info, data)
        if out.getvalue() != raw:
            entry['data'] = out.getvalue()
            entry['size'] = len(entry['data'])
    return manifest


# v3.0：车机自带 Wi-Fi 热点的配置（装无线 CarLife 时写进 NBTAndroidAutoRT/wifi.conf）
# open=1 -> 开放网络，无密码；改回 passphrase= 加 8~63 位密码并去掉 open=1 就是 WPA2
WIFI_CONF_WPA = """ssid=LT-NBT-CarLife
passphrase=lutu88888888
country=DE
channel=3
"""


def option_files():
    """用户在「可选设置」里选的开关，落成车上的两个标记文件（外加版本文件）。

    knob-invert            -> boot.sh 导出 NBT_KNOB_INVERT=1，native_service 给 nbt_carlife 追加 --knob-invert
    carlife.knob-axis      -> nbt_carlife 读的走位（selector = CarLife 选择键，vertical = 上下，horizontal = 左右网格）
    """
    out = []
    out = []
    if OPTS.get('mode') == '反转':
        out.append((RT_DIR + '/knob-invert', b'1' + NEWLINE.encode('ascii'), '644'))
    axis = 'selector'   # 2026-12-27 定稿：旋钮一律走 CarLife 选择键，全部可选项都能转到
    out.append((RT_DIR + '/carlife.knob-axis', (axis + NEWLINE).encode('ascii'), '644'))
    if OPTS.get('wcarlife'):
        # v2.0：手机连车机热点走 CarLife（native_service 起 nbt_wifi + nbt_carlife --wifi）
        out.append((RT_DIR + '/carlife.wireless', b'1' + NEWLINE.encode('ascii'), '644'))
        # v3.0：热点自己起（车机自带模块），并且**不设密码**——手机搜到直接连，不用输密码
        out.append((RT_DIR + '/wifi-onboard.on', b'', '644'))
        out.append((RT_DIR + '/wifi.conf', WIFI_CONF_WPA.encode('ascii'), '644'))
    out.append((RT_DIR + '/VERSION', (APP_VERSION + NEWLINE).encode('ascii'), '644'))
    # 有线 CarLife 默认开：boot.sh 认的是「包目录」里的 carlife.on（槽位布局就是 slot-a / slot-b），
    # 少了它 boot.sh 把 CarLife 标成 off，插上安卓手机只走 Android Auto。三个位置都写，两种布局都覆盖。
    on = b'1' + NEWLINE.encode('ascii')
    for slot in ('a', 'b'):
        out.append((RT_DIR + '/slot-' + slot + '/carlife.on', on, '644'))
    out.append((RT_DIR + '/carlife.on', on, '644'))
    return out


def apply_options(nbt, log, root=''):
    """SSH 安装的最后一步写这两个标记（必须放在 install() 清 flat 之后，否则会被当成旧文件删掉）。"""
    nbt.run("rm -f '%s' '%s'" % (root + RT_DIR + '/knob-invert', root + RT_DIR + '/carlife.wireless'),
            check=False)
    for target, data, mode in option_files():
        parent = target.rsplit('/', 1)[0] if '/' in target else ''
        if parent and nbt.run("test -d '%s'" % (root + parent), check=False)[0] != 0:
            continue            # 只装了一个槽位：不存在的槽位目录跳过，别让 put 报 No such file or directory
        nbt.put(data, root + target, mode)
        log('  设置 %-26s %s' % (target.rsplit('/', 1)[-1], data.decode('ascii', 'replace').strip() or '开'))
    log('  设置 旋钮方向=%s  CarLife 旋钮=%s  入口=%s（%s）  无线 CarLife=%s' % (
        OPTS['mode'], OPTS['axis'], OPTS['menu'], OPTS['order'], '开' if OPTS.get('wcarlife') else '关'))
    if OPTS.get('wcarlife'):
        log('  无线 CarLife 热点：LT-NBT-CarLife（车机自带 Wi-Fi，密码 lutu88888888；手机记住一次后自动连）')


def preflight(nbt, log, root):
    code, out, _ = nbt.run('uname -s; uname -m; uname -r', check=False)
    info = out.decode('utf-8', 'replace').split()
    log('System: ' + ' '.join(info))
    if not info or info[0] != 'QNX':
        raise InstallError('This is not a QNX head unit (uname: %s).' % ' '.join(info))
    checks = [
        ("test -d '%s/var/opt/hmi/data/rw'" % root, 'HMI data directory /var/opt/hmi/data/rw', True),
        ("test -x '%s/opt/mm/bin/NmeCmdLine'" % root, 'Cinemo NmeCmdLine (video decoder)', True),
        ("test -f '%s/opt/mm/lib/cinemo/cinemo_classes.xml'" % root, 'Cinemo configuration', True),
        ("test -f '%s/opt/sys/lib/libsys_dsi_colibry.so.3'" % root, 'DSI library (iDrive controller)', False),
        ("test -e '%s/dev/DisplayManager:0'" % root, 'DisplayManager', False),
    ]
    for command, what, required in checks:
        ok = nbt.run(command, check=False)[0] == 0
        log(('  ok      ' if ok else ('  MISSING ' if required else '  warning ')) + what)
        if required and not ok:
            raise InstallError('Unsupported head unit: %s not found. Only the original NBT is supported.' % what)
    if nbt.run('test -d /opt/hmi/ID5/data/ro/Plugins/NbtAad -o -d /var/opt/hmi/data/rw/Plugins/NbtAad',
               check=False)[0] == 0:
        log('  warning another Android Auto solution (NbtAad) is installed - do not run both at once')
    probe = root + RT_DIR + '/.write-test'
    nbt.run("mkdir -p '%s' '%s'" % (root + RT_DIR, root + PLUGIN_DIR))
    if nbt.run("touch '%s' && rm -f '%s'" % (probe, probe), check=False)[0] != 0:
        raise InstallError('The HMI data directory is read-only.')


def slot_state(nbt, root=''):
    """(running, selected): the slot the loader started at this boot ('a', 'b' or None, from its info file in RAM) and
    the one the slot file names ('a' when it is missing, as the loader reads it)."""
    running = None
    if not root:
        _, out, _ = nbt.run("cat '%s'" % SLOT_INFO, check=False)
        for line in out.decode('ascii', 'replace').splitlines():
            if line.startswith('running=') and line[8:9] in ('a', 'b'):
                running = line[8]
    _, out, _ = nbt.run("cat '%s'" % (root + SLOT_FILE), check=False)
    selected = 'b' if out.decode('ascii', 'replace').strip().lower().startswith('b') else 'a'
    return running, selected


def listing(nbt, folder):
    """The names in a folder on the head unit, without '.' and '..': its ls lists them for root (car 2026-12-07: the
    slot cleanup took them for old files, and 'rm -rf <slot>/.' removed the slot just written)."""
    _, out, _ = nbt.run("ls '%s'" % folder, check=False)
    return [n for n in out.decode('utf-8', 'replace').split() if n not in ('.', '..') and '/' not in n]


def write_files(nbt, log, entries, force):
    """entries with 'path' (where it goes): written unless the head unit has the same content (CRC and size as
    `cksum` reports; force writes everything)."""
    sums = {} if force else installed_sums(nbt, [e['path'] for e in entries])
    skipped = 0
    for entry in entries:
        name = entry['path'].split('/')[-1]
        if sums.get(entry['path']) == (posix_cksum(entry['data']), len(entry['data'])):
            nbt.run("chmod %s '%s'" % (entry['mode'], entry['path']))
            log('  same  %-46s %8d bytes' % (name, len(entry['data'])))
            skipped += 1
            continue
        log('  write %-46s %8d bytes' % (name, len(entry['data'])))
        nbt.put(entry['data'], entry['path'], entry['mode'])
    return skipped


def install_plugin_folder(nbt, log, root, entries, force):
    """Plugins/NbtAndroidAuto: the loader and the manifest, nothing else. Left alone when it holds exactly these with
    the same content; else both are written into NbtAndroidAutoRT/plugin.new and swapped in with one command (two
    renames), so iDrive finds the old pair, no folder (it loads nothing) or the new pair, never one of each."""
    folder = root + PLUGIN_DIR
    names = sorted(e['path'].split('/')[-1] for e in entries)
    present = listing(nbt, folder)
    sums = {} if force else installed_sums(nbt, [e['path'] for e in entries])
    if sorted(present) == names and all(
            sums.get(e['path']) == (posix_cksum(e['data']), len(e['data'])) for e in entries):
        for name in names:
            log('  same  %-46s' % name)
        return
    staging, old = root + RT_DIR + '/plugin.new', root + RT_DIR + '/plugin.old'
    nbt.run("rm -rf '%s' '%s' && mkdir -p '%s'" % (staging, old, staging))
    for entry in entries:
        name = entry['path'].split('/')[-1]
        log('  write %-46s %8d bytes' % (name, len(entry['data'])))
        nbt.put(entry['data'], staging + '/' + name, entry['mode'])
    # one command: the head unit finishes it even if the connection drops right after
    nbt.run("(test ! -d '%s' || mv '%s' '%s') && mv '%s' '%s' && rm -rf '%s'" % (folder, folder, old, staging, folder, old))
    log('  %s: the loader and the manifest swapped in' % PLUGIN_DIR)


def install(nbt, log, root='', force=False, slot=None, purge_first=False):
    nbt.root = root
    if purge_first:
        log('先彻底卸载车上现有的旧版本（任何第三方版本 / 本安装器旧版）')
        purge(nbt, log, root)
    manifest = fix_about(customize())
    log('  入口：%s（applicationType=%s）  排序：%s' % (
        OPTS['menu'], MENU_PLACES.get(OPTS['menu'], 'OnlineServices'), OPTS['order']))
    if manifest.get('layout') != 'slots':
        raise InstallError(tr('old_payload'))
    log('Package %s, %d files' % (manifest.get('version', '?'), len(manifest['files'])))
    preflight(nbt, log, root)
    nbt.run("chmod 700 '%s'" % (root + RT_DIR))
    running, selected = slot_state(nbt, root)
    # by default the slot not running: the running version stays as the fallback (nothing running from a slot, as
    # before the first install with slots: the slot file's, a)
    target = slot or ('b' if running == 'a' else 'a' if running == 'b' else selected)
    log(tr('slot_target') % (target.upper(), running.upper() if running else tr('slot_none')))
    slot_dir = '%s%s/slot-%s' % (root, RT_DIR, target)
    plugin, rest = [], []
    for entry in manifest['files']:
        entry = dict(entry, path=root + entry['target'].replace('{slot}', '%s/slot-%s' % (RT_DIR, target)))
        (plugin if entry['path'].startswith(root + PLUGIN_DIR + '/') else rest).append(entry)
    # 1. the mark first: from here until the slot is complete, the loader does not start it; "proven" goes, the new
    #    version proves itself again (2 minutes, aa_loader.c)
    nbt.run("mkdir -p '%s' && touch '%s/%s' && rm -f '%s/%s'" % (slot_dir, slot_dir, SLOT_MARK, slot_dir, SLOT_PROVEN))
    for directory in sorted({e['path'].rsplit('/', 1)[0] for e in rest}):
        nbt.run("mkdir -p '%s'" % directory)     # every target directory exists before the first write
    skipped = write_files(nbt, log, rest, force)
    log('  %d of %d files unchanged, not written again' % (skipped, len(rest)))
    # files of an older version that this package does not have (boot.sh would still start a program it finds)
    keep = {e['path'].split('/')[-1] for e in rest if e['path'].startswith(slot_dir + '/')} | {SLOT_MARK, 'version'}
    for name in listing(nbt, slot_dir):
        if name not in keep:
            log('  remove %s (not in this package)' % name)
            nbt.run("rm -rf '%s/%s'" % (slot_dir, name), check=False)
    # the package version alone (user 2026-12-07: the commit says more than the install date); About shows it
    nbt.put(('%s\n' % manifest.get('version', '?')).encode('ascii'), slot_dir + '/version', '644')
    # 2. complete: the mark goes, then the slot file names the slot (the last step of the slot)
    nbt.run("rm -f '%s/%s'" % (slot_dir, SLOT_MARK))
    nbt.put((target + '\n').encode('ascii'), root + SLOT_FILE, '644')
    # CN 2026-12-14：装完直接把槽位标为 proven——12.12 装载器的 unproven 机制在2分钟短启动后
    # 会把入口标没（车主反馈最多的丢入口故障）；boot.guard 已有崩溃循环保护，unproven 对我们是纯副作用。
    nbt.run("rm -f '%s/%s' && touch '%s/%s'" % (slot_dir, SLOT_MARK, slot_dir, SLOT_PROVEN))
    log(tr('slot_done') % target.upper())
    # 3. the loader and the manifest (unchanged after the first install with slots)
    install_plugin_folder(nbt, log, root, plugin, force)
    # 4. before the slots (until 2026-12-06) the programs, boot.sh and the plugin's files were in the package folder
    #    itself: gone now that the loader is in place (settings and logs stay)
    moved = sorted({e['path'].split('/')[-1] for e in rest if e['path'].startswith(slot_dir + '/')} | {'VERSION'})
    nbt.run("cd '%s' && rm -f %s" % (root + RT_DIR, ' '.join("'%s'" % n for n in moved)), check=False)
    apply_options(nbt, log, root)
    # the running slot: this install and the reboot after it are no crash (as nbt_reset does before its reset)
    if not root:
        nbt.run("rm -f '%s/%s'" % (SLOT_LINK, SLOT_MARK), check=False)
    dpi = root + RT_DIR + '/vid.dpi'
    nbt.run("test -f '%s' || echo 100 > '%s'" % (dpi, dpi))
    nbt.run("rm -f '%s/disabled'" % (root + RT_DIR))
    # 车的网关地址：nbt_reset 用它（和旅途基线一样走「$R/gateway + nbt_reset <ip>」那条路），装完就写进包里持久保存。
    # 找不到（网关坏了 / 没上电）就保留车上原有的文件，不删——删了「重启车机」就只剩广播去猜。
    if not root:
        gateway = _discover_gateway(_enet_source(nbt.host))
        if gateway:
            nbt.put((gateway + NEWLINE).encode('ascii'), RT_DIR + '/gateway', '644')
            log('  设置 车网关地址（重启车机用） %s' % gateway)
        else:
            log('  警告 没搜到车网关（重启车机将改用广播搜索），车机上原有的地址保留不动')
    _, out, _ = nbt.run("ls -l '%s' '%s' '%s'" % (root + RT_DIR, slot_dir, root + PLUGIN_DIR), check=False)
    log(out.decode('utf-8', 'replace').rstrip())
    log(tr('done_install'))


def uninstall(nbt, log, root=''):
    nbt.root = root
    preflight_root = root + '/var/opt/hmi/data/rw'
    if nbt.run("test -d '%s'" % preflight_root, check=False)[0] != 0:
        raise InstallError('HMI data directory not found.')
    nbt.run("test -d '%s' && touch '%s/disabled'" % (root + RT_DIR, root + RT_DIR), check=False)
    if not root:
        log('  stopping the Android Auto service')
        nbt.run('slay -f -Q -s TERM native_service', check=False)
        nbt.run('slay -f -Q -s TERM nbt_cluster', check=False)     # hides its cluster graphics on exit
        nbt.run('slay -f -Q -s TERM nbt_remote', check=False)      # the web server (Advanced > Enable web server)
        time.sleep(3)
    if not root:
        nbt.run("rm -f '%s' '%s'" % (SLOT_LINK, SLOT_INFO), check=False)   # the loader's, in RAM
    for directory in (PLUGIN_DIR, RT_DIR):
        nbt.run("rm -r '%s'" % (root + directory), check=False)
        still = nbt.run("test -e '%s'" % (root + directory), check=False)[0] == 0
        log('  %s %s' % ('NOT removed' if still else 'removed', directory))
        if still:
            raise InstallError('Could not remove ' + directory)
    log(tr('done_uninstall'))


# --------------------------------------------------------------------------------------------------------------------
# 旅途 v1.0：彻底卸载。不论车上是 flat 布局（程序直接摊在 NbtAndroidAutoRT 里）、slots 布局（slot-a / slot-b +
# 装载器插件）还是半截装坏的残留，这里一律清干净，再由 install() 写新的。设置与日志留在原地。
PURGE_PROGRAMS = ('native_service', 'nbt_cluster', 'nbt_carplay', 'nbt_carlife', 'oneplus_native', 'nbt_wifi')
PURGE_FLAT = ('native_service', 'oneplus_native', 'nbt_carplay', 'nbt_carlife', 'nbt_decoder', 'nbt_cluster',
              'nbt_knob', 'nbt_hwvideo', 'nbt_reset', 'nbt_wifi', 'nbt_iapgate', 'nbt_remote', 'nbt_keygen',
              'nbt_carplay_probe', 'nbt_hmi_peek', 'nbt_a2i_beep', 'decode_runner', 'accessory_window', 'fifo_http',
              'libnbt_a2i_shim.so', 'a2i-shim.sh', 'boot.sh', 'boot-aa.sh', 'boot-carplay.sh', 'boot-carlife.sh',
              'carlife-mode.sh', 'restart.sh', 'tone-kernels.bin', 'VERSION', 'version', 'boot.guard',
              'knob-invert', 'carlife.knob-axis')


def purge(nbt, log, root=''):
    """把车上任何一套旧安装清空（程序、槽位、插件、RAM 里的运行状态），保留设置与日志。"""
    nbt.root = root
    base = root + '/var/opt/hmi/data/rw'
    if nbt.run("test -d '%s'" % base, check=False)[0] != 0:
        raise InstallError('找不到车机数据目录 /var/opt/hmi/data/rw')
    log('  停止车机上正在跑的相关进程')
    for program in PURGE_PROGRAMS:
        nbt.run('slay -f -Q -s TERM %s' % program, check=False)
    time.sleep(3)
    if not root:
        nbt.run("rm -f '%s' '%s'" % (SLOT_LINK, SLOT_INFO), check=False)
    # 两个槽位（装载器布局）
    for name in ('slot-a', 'slot-b'):
        nbt.run("rm -r '%s/%s'" % (root + RT_DIR, name), check=False)
    # flat 布局：程序与启动脚本直接躺在 NbtAndroidAutoRT 里
    for name in PURGE_FLAT:
        nbt.run("rm -f '%s/%s'" % (root + RT_DIR, name), check=False)
    # 插件目录（两套都清）
    nbt.run("rm -r '%s'" % (root + PLUGIN_DIR), check=False)
    nbt.run("rm -r '%s'" % (root + PLUGIN_DIR_CP), check=False)
    # RAM 里的运行状态（下一次启动会重建）
    for name in ('nbt-aa-native', 'nbt-aa-hidden', 'nbt-aa-leave', 'nbt-aa-tuikey', 'nbt-aa-rekey', 'nbt-aa-show',
                 'nbt-aa-oem', 'nbt-aa-phone-back', 'nbt-aa-slot', 'nbt-aa-slot-info', 'nbt-cp-bt-mode', 'nbt-cp-ui'):
        nbt.run("rm -r '/fs/ram3/%s'" % name, check=False)
    nbt.run("mkdir -p '%s'" % (root + RT_DIR))
    log('  已清空：槽位 slot-a/slot-b、flat 程序与 boot 脚本、两个插件目录、RAM 运行状态')


# --------------------------------------------------------------------------------------------------------------------
# 旅途 v1.0：U 盘模式。生成车机「设置 > 软件升级」认的 SWIP 更新包，文件直接落到最终路径（不依赖车上已有服务），
# 因此一台只装过任何版本的 NBT 都能用它覆盖成 v1.0。
def usb_entries(manifest, slot='auto'):
    """U 盘包的文件清单。slot='auto'：A、B 两槽都铺，车机在哪个槽都能直接用（不动车上的槽位文件）。"""
    if str(slot).lower() != 'auto':
        return _usb_slot_entries(manifest, slot)
    out, seen = [], set()
    for one in ('a', 'b'):
        for path, data, mode in _usb_slot_entries(manifest, one, write_slot=False):
            if path in seen:
                continue
            seen.add(path)
            out.append((path, data, mode))
    return out


def _usb_slot_entries(manifest, slot='a', write_slot=True):
    """[(最终路径, bytes, 权限)]：槽位里的程序、共享设置、装载器插件，外加 slot / version / proven。"""
    slot_dir = RT_DIR + '/slot-' + slot
    out = []
    for entry in manifest['files']:
        out.append((entry['target'].replace('{slot}', slot_dir), entry['data'], entry['mode']))
    if write_slot:
        out.append((RT_DIR + '/slot', ('%s' + NEWLINE).encode('ascii'), '644'))
    out.append((slot_dir + '/version', ('%s\n' % manifest.get('version', '?')).encode('ascii'), '644'))
    out.append((slot_dir + '/proven', b'', '644'))     # 直接标 proven：不让 2 分钟验证把入口标没
    out.extend(option_files())                          # 旋钮方向 / CarLife 走位 / 版本，跟着 U 盘包一起装
    return out


def _swip_bytes(entries):
    """SWIP 包的字节：tar，符号链接 SWIP_<id>.xml/423/114 -> /var，然后同名空文件，再是相对 /var 的文件。"""
    import tarfile
    buf = io.BytesIO()
    tar = tarfile.open(fileobj=buf, mode='w', format=tarfile.USTAR_FORMAT)

    def add(name, data, mode, kind=tarfile.REGTYPE, link=''):
        info = tarfile.TarInfo(name)
        info.type = kind
        info.mode = mode
        info.uid = info.gid = 0
        info.uname = info.gname = 'root'
        info.mtime = SWIP_MTIME
        info.linkname = link
        info.size = len(data) if kind == tarfile.REGTYPE else 0
        tar.addfile(info, io.BytesIO(data) if kind == tarfile.REGTYPE else None)

    add(SWIP_NAME + '/' + SWIP_LEVEL, b'', 0o777, tarfile.SYMTYPE, '/var')
    add(SWIP_NAME, b'', 0o644)
    for path, data, mode in entries:
        relative = path.lstrip('/')
        if relative.startswith('var/'):
            relative = relative[4:]        # 符号链接已经把 SWIP 目录指到 /var
        add(SWIP_NAME + '/' + SWIP_LEVEL + '/' + relative, data, int(mode, 8))
    tar.close()
    return buf.getvalue()


def usb_update_bytes(manifest, slot='auto'):
    return _swip_bytes(usb_entries(manifest, slot))


def uninstall_entries(manifest):
    """U 盘卸载包：停掉启动脚本、把入口改成 CarSharing（主菜单不再通到这一页）、置 disabled。

    SWIP 只能写入不能删除，所以"卸载"= 让它不再启动、入口消失；重启后生效。
    之后要恢复，用正常安装包再装一次即可（会自动删掉 disabled）。
    """
    out = [(RT_DIR + '/disabled', b'', '644')]
    stop = b'#!/bin/sh' + NEWLINE.encode('ascii') + b'exit 0' + NEWLINE.encode('ascii')
    for entry in manifest['files']:
        name = entry['target'].rsplit('/', 1)[-1]
        if name == 'boot.sh':
            for one in ('a', 'b'):
                out.append((entry['target'].replace('{slot}', RT_DIR + '/slot-' + one), stop, '700'))
        elif name == 'NbtAndroidAuto.xml':
            xml = entry['data'].decode('utf-8')
            xml = re.sub(r'(<pluginApp[^>]*applicationType=")[^"]*(")',
                         lambda m: m.group(1) + 'CarSharing' + m.group(2), xml, count=1)
            for one in ('a', 'b'):
                out.append((entry['target'].replace('{slot}', RT_DIR + '/slot-' + one),
                            xml.encode('utf-8'), entry['mode']))
    return out


def write_usb_uninstall(folder, log=print):
    """在 U 盘上生成卸载包（覆盖同名文件，一个 U 盘只能放一个更新包）。"""
    manifest = load_package()
    folder = Path(folder)
    if not folder.is_dir():
        raise InstallError('目标不存在：%s（请先插好 U 盘并选对盘符）' % folder)
    entries = uninstall_entries(manifest)
    data = _swip_bytes(entries)
    target = folder / SWIP_FILE
    tmp = folder / (SWIP_FILE + '.tmp')
    log('  卸载包：停启动脚本 + 入口改 CarSharing + disabled 标记，共 %d 项' % len(entries))
    tmp.write_bytes(data)
    if tmp.read_bytes() != data:
        tmp.unlink()
        raise InstallError('写入后读回不一致：%s' % tmp)
    if target.exists():
        target.unlink()
    os.replace(tmp, target)
    log('  已完成：%s  %d 字节' % (target, len(data)))
    log('  下一步：插车上 USB 口 → iDrive「设置 > 软件升级」→ 走完重启车机，入口即消失')
    return target


USB_LEFTOVERS = ('UPD12345.BIN', 'UPD12345.BIN.tmp')


def clean_usb(folder, log=print):
    """恢复 U 盘容量：删掉本安装器写进去的更新包与暂存目录（别人的文件一律不动）。"""
    folder = Path(folder)
    if not folder.is_dir():
        raise InstallError('目标不存在：%s' % folder)
    freed = 0
    for name in USB_LEFTOVERS:
        path = folder / name
        if path.is_file():
            size = path.stat().st_size
            path.unlink()
            freed += size
            log('  删除 %-18s %7.1f MB' % (name, size / 1048576))
    for name in ('NbtAndroidAutoUpdate', 'NbtAndroidAutoUpdate.tmp'):
        path = folder / name
        if path.is_dir():
            size = sum(f.stat().st_size for f in path.rglob('*') if f.is_file())
            shutil.rmtree(path, ignore_errors=True)
            freed += size
            log('  删除目录 %-14s %7.1f MB' % (name, size / 1048576))
    if freed:
        log('  已恢复约 %.1f MB' % (freed / 1048576))
    else:
        log('  这个盘上没有本安装器写的文件，容量本来就是满的')


def removable_drives():
    """本机可移动盘（U 盘）：[(盘符, 总容量, 可用, 是否 FAT32, 是否已有更新包)]。"""
    import ctypes
    out = []
    for letter in 'DEFGHIJKLMNOPQRSTUVWXYZ':
        path = letter + ':\\'
        try:
            if not os.path.exists(path):
                continue
            if ctypes.windll.kernel32.GetDriveTypeW(ctypes.c_wchar_p(path)) != 2:   # 2 = DRIVE_REMOVABLE
                continue
            total = free = 0
            try:
                usage = shutil.disk_usage(path)
                total, free = usage.total, usage.free
            except OSError:
                pass
            out.append((letter + ':', total, free, _fat32(letter + ':'), (Path(path) / SWIP_FILE).exists()))
        except OSError:
            continue
    return out


def drive_line(info):
    """一条给人看的 U 盘说明。"""
    drive, total, free, fat32, packed = info
    parts = [drive]
    if total:
        parts.append('总 %.1f GB / 可用 %.1f GB' % (total / 2 ** 30, free / 2 ** 30))
    parts.append('FAT32' if fat32 else '不是 FAT32（车机可能读不到）')
    if packed:
        parts.append('已有更新包 UPD12345.BIN')
    return '，'.join(parts)


NIC_KNOWN = (
    ('2357:011e', 'TP-Link Archer T2U Nano（RTL8821AU） · 本车已验证'),
    ('2357:011f', 'TP-Link Archer T2U（RTL8821AU）'),
    ('2357:0120', 'TP-Link Archer T2U Plus（RTL8821AU）'),
    ('0bda:0811', 'Realtek RTL8811AU generic（RTL8821AU）'),
    ('0bda:a811', 'Realtek RTL8811AU generic（RTL8821AU）'),
    ('0bda:0820', 'Realtek RTL8821AU composite（RTL8821AU） · 复合卡，需 io-usb 补丁'),
    ('0bda:0821', 'Realtek RTL8821AU composite（RTL8821AU） · 复合卡，需 io-usb 补丁'),
    ('0bda:0823', 'Realtek RTL8821AU composite（RTL8821AU） · 本车已验证 · 复合卡，需 io-usb 补丁'),
    ('0bda:8822', 'Realtek RTL8821AU composite（RTL8821AU） · 复合卡，需 io-usb 补丁'),
    ('0411:0242', 'Buffalo WI-U2-433DHP（RTL8821AU）'),
    ('0411:029b', 'Buffalo（RTL8821AU）'),
    ('04bb:0953', 'I-O DATA（RTL8821AU）'),
    ('056e:4007', 'ELECOM（RTL8821AU）'),
    ('056e:400e', 'ELECOM（RTL8821AU）'),
    ('056e:400f', 'ELECOM（RTL8821AU）'),
    ('0846:9052', 'Netgear A6100（RTL8821AU）'),
    ('0e66:0023', 'Hawking（RTL8821AU）'),
    ('2001:3314', 'D-Link DWA-171（RTL8821AU）'),
    ('2001:3318', 'D-Link DWA-171（RTL8821AU）'),
    ('2019:ab32', 'Planex GW-USB-03（RTL8821AU）'),
    ('20f4:804b', 'TRENDnet TEW-804UB（RTL8821AU）'),
    ('3823:6249', 'Obihai（RTL8821AU）'),
    ('7392:a811', 'Edimax（RTL8821AU）'),
    ('7392:a812', 'Edimax（RTL8821AU）'),
    ('7392:a813', 'Edimax（RTL8821AU）'),
    ('7392:b611', 'Edimax（RTL8821AU）'),
    ('2357:012d', 'TP-Link Archer T3U（RTL8812BU）'),
    ('2357:012e', 'TP-Link Archer T3U Nano（RTL8812BU）'),
    ('2357:0138', 'TP-Link Archer T3U Plus（RTL8812BU）'),
    ('2357:0115', 'TP-Link Archer T4U v3（RTL8812BU）'),
    ('2357:0116', 'TP-Link（RTL8812BU）'),
    ('2357:0117', 'TP-Link（RTL8812BU）'),
    ('0bda:b812', 'Realtek RTL8812BU generic（RTL8812BU）'),
    ('0bda:b82c', 'Realtek RTL8822BU generic（RTL8812BU）'),
    ('0bda:b81a', 'Realtek default ID（RTL8812BU）'),
    ('0bda:2102', 'CCNC（RTL8812BU）'),
    ('0b05:1841', 'ASUS USB-AC55 B1（RTL8812BU）'),
    ('0b05:184c', 'ASUS U2（RTL8812BU）'),
    ('0b05:1870', 'ASUS（RTL8812BU）'),
    ('0b05:1874', 'ASUS（RTL8812BU）'),
    ('0b05:19aa', 'ASUS USB-AC58（RTL8812BU）'),
    ('2001:331c', 'D-Link DWA-182 D1（RTL8812BU）'),
    ('2001:331e', 'D-Link DWA-181（RTL8812BU）'),
    ('2001:331f', 'D-Link DWA-183（RTL8812BU）'),
    ('2001:3322', 'D-Link DWA-T185（RTL8812BU）'),
    ('13b1:0043', 'Linksys WUSB6400M（RTL8812BU）'),
    ('13b1:0045', 'Linksys WUSB3600 v2（RTL8812BU）'),
    ('0846:9055', 'Netgear A6150（RTL8812BU）'),
    ('0e66:0025', 'Hawking HW12ACU（RTL8812BU）'),
    ('04ca:8602', 'LiteOn（RTL8812BU）'),
    ('20f4:808a', 'TRENDnet TEW-808UBM（RTL8812BU）'),
    ('20f4:805a', 'TRENDnet TEW-805UBH（RTL8812BU）'),
    ('056e:4011', 'ELECOM WDB-867DU3S（RTL8812BU）'),
    ('2c4e:0107', 'Mercusys MA30H（RTL8812BU）'),
    ('2c4e:010a', 'Mercusys MA30N（RTL8812BU）'),
    ('0411:03d0', 'Buffalo WI-U3-866DHP（RTL8812BU）'),
    ('0411:03d1', 'Buffalo WI-U2-866DM（RTL8812BU）'),
    ('7392:b822', 'Edimax EW-7822ULC（RTL8812BU）'),
    ('7392:c822', 'Edimax EW-7822UTC（RTL8812BU）'),
    ('7392:d822', 'Edimax（RTL8812BU）'),
    ('7392:e822', 'Edimax（RTL8812BU）'),
    ('7392:f822', 'Edimax EW-7822UAD（RTL8812BU）'))
NIC_TOTAL = len(NIC_KNOWN)      # 车机主程序 WUSB_IDS 的条目数（安装包侧同源）


def nic_report():
    """本机 USB 无线网卡清单与支持结论（给「网卡支持检测」按钮用）。"""
    raw = b''
    try:
        raw = subprocess.run(
            ['powershell', '-NoProfile', '-Command',
             "Get-PnpDevice -Class Net -ErrorAction SilentlyContinue | "
             "Where-Object { $_.InstanceId -like 'USB*' } | "
             "ForEach-Object { $_.FriendlyName + '|' + $_.InstanceId }"],
            capture_output=True, timeout=40).stdout
    except Exception as exc:
        return ['网卡检测失败：%s（可手动到设备管理器看硬件 ID）' % exc]
    text = ''
    for codec in ('utf-8', 'mbcs', 'gbk'):
        try:
            text = raw.decode(codec)
            break
        except UnicodeDecodeError:
            continue
    rows = [line.strip() for line in text.splitlines() if '|' in line]
    if not rows:
        return ['没找到 USB 网卡：这台笔记本当前没插 USB 无线网卡（检测的是本机，不是车机）']
    lines = []
    for row in rows:
        name, _, ident = row.partition('|')
        match = re.search(r'VID_([0-9A-Fa-f]{4})&PID_([0-9A-Fa-f]{4})', ident)
        vidpid = ('%s:%s' % (match.group(1), match.group(2))).lower() if match else '?'
        verdict = next((note for key, note in NIC_KNOWN if key == vidpid), None)
        port = re.search(r'&MI_([0-9A-Fa-f]{2})', ident)
        if verdict:
            lines.append('  %s  [%s]  支持：%s' % (name.strip(), vidpid, verdict))
        elif vidpid.startswith('0bda:'):
            lines.append('  %s  [%s]  不在支持列表（Realtek 芯片但型号没收录，把这个 ID 发我加进去）'
                         % (name.strip(), vidpid))
        else:
            lines.append('  %s  [%s]  不在支持列表（不是 RTL8821AU / RTL8812BU 系）' % (name.strip(), vidpid))
        if port and port.group(1).lower() == '00' and verdict and '复合卡' in verdict:
            lines.append('      这一项是复合卡的蓝牙部分，Wi-Fi 在 MI_02，正常')
    lines.insert(0, '本机 USB 网卡 %d 个 · 支持列表 %d 个型号：' % (len(rows), NIC_TOTAL))
    return lines


def _fat32(drive):
    """盘符是不是 FAT32（车机只认 FAT32；不是也能写，只是要提醒）。"""
    try:
        import ctypes
        name = ctypes.create_unicode_buffer(64)
        ok = ctypes.windll.kernel32.GetVolumeInformationW(
            ctypes.c_wchar_p(drive.rstrip('\\') + '\\'), None, 0, None, None, None, name, 64)
        return ok and name.value.upper() == 'FAT32'
    except Exception:
        return False


def write_usb_update(folder, log=print, slot='auto'):
    """把安装包写成 U 盘根目录下的 SWIP 更新文件，读回校验。"""
    manifest = fix_about(customize())
    log('  入口：%s（applicationType=%s）  排序：%s' % (
        OPTS['menu'], MENU_PLACES.get(OPTS['menu'], 'OnlineServices'), OPTS['order']))
    if manifest.get('layout') != 'slots':
        raise InstallError('安装包格式不对（不是 slots 布局），请重新生成 payload。')
    folder = Path(folder)
    if not folder.is_dir():
        raise InstallError('目标不存在：%s（请先插好 U 盘并选对盘符）' % folder)
    files = usb_entries(manifest, slot)
    data = usb_update_bytes(manifest, slot)
    if str(slot).lower() == 'auto':
        log('  自动：A、B 两槽都写入，车机正在用哪个槽都能直接用（共 %d 个文件）' % len(files))
    else:
        log('  说明：本包只安装到 %s 槽，共 %d 个文件' % (slot.upper(), len(files)))
    if re.match(r'^[A-Za-z]:$', str(folder).rstrip('\\')):
        if not _fat32(str(folder)):
            log('  提醒：这个盘不是 FAT32，车机可能读不到更新文件（FAT32 最稳）。')
    target = folder / SWIP_FILE
    tmp = folder / (SWIP_FILE + '.tmp')
    log('  写入 %s  %d 字节' % (target, len(data)))
    tmp.write_bytes(data)
    if tmp.read_bytes() != data:
        tmp.unlink()
        raise InstallError('写入后读回不一致：%s' % tmp)
    if target.exists():
        target.unlink()
    os.replace(tmp, target)
    digest = hashlib.sha256(data).hexdigest()
    log('  已完成并校验：%s' % target)
    log('  SWIP 包内容 %d 项，SHA-256 %s' % (len(files) + 2, digest))
    log('  下一步：U 盘插车上 USB 口 → iDrive「设置 > 软件升级」→ 走完后重启车机')
    return target

def clean(nbt, log, root=''):
    """CN (user 2026-12-15): one-click cleanup of runtime debris - stale state/flag files, rotated logs, core
    dumps, leftovers of older installs. Settings (NbtAndroidAutoRT) and the slots stay. Reboot advised."""
    targets = [
        '/fs/ram3/nbt-aa-hidden', '/fs/ram3/nbt-aa-leave', '/fs/ram3/nbt-aa-tuikey', '/fs/ram3/nbt-aa-rekey',
        '/fs/ram3/nbt-aa-show', '/fs/ram3/nbt-aa-oem', '/fs/ram3/nbt-cp-ui', '/fs/ram3/nbt-aa-phone-back',
        '/fs/ram3/nbt-aa-native/knob.log', '/fs/ram3/nbt-aa-native/carplay-0.log', '/fs/ram3/nbt-aa-native/carplay-1.log',
        '/fs/ram3/nbt-aa-native/carplay-2.log', '/fs/ram3/nbt-aa-native/carplay-3.log',
        '/fs/ram3/nbt-aa-native/aa-proxy.log', '/fs/ram3/nbt-aa-native/core', '/fs/ram3/core',
    ]
    for path in targets:
        nbt.run('rm -f %s 2>/dev/null; echo done' % path, timeout=10, check=False)
    log('运行碎片已清：隐藏/离开/重发等状态标志、滚动日志、崩溃转储')
    log(tr('done_clean'))


def newest_logs(names, kind, count=2):
    """The count newest session logs of a kind among names: <kind>-<session>.log, the session counting up."""
    found = sorted((int(n[len(kind) + 1:-4]), n) for n in names
                   if n.startswith(kind + '-') and n.endswith('.log') and n[len(kind) + 1:-4].isdigit())
    return [n for _, n in found[-count:]]


def pending_version(slot_info, slot_file, boot_log, slot_versions):
    """The version installed since this boot began, which only a reboot starts; None when the one running is the one
    installed. slot_info: the loader's file of this boot (running=, selected=; missing: no loader ran, as with a
    package from before the slots); slot_file: the slot file now; boot_log: boot.sh's log of this boot ("version V
    (slot-x)" at each start of it); slot_versions: the text of each slot's version file, by slot letter.
    (2026-12-13, issue 147 downstream: .31 installed without a reboot, so the saved logs were all of the old package.)"""
    info = dict(line.split('=', 1) for line in slot_info.splitlines() if '=' in line)
    now = 'b' if slot_file.strip().lower().startswith('b') else 'a'
    installed = (slot_versions.get(now) or '').strip().split('\n')[0].strip()
    if not installed:
        return None
    if 'running' not in info or info.get('selected') != now:
        return installed                 # no loader at this boot, or the slot file changed since: an install since
    started = [line.split()[1] for line in boot_log.splitlines() if line.startswith('version ') and len(line.split()) > 1]
    if info.get('running') == now and started and started[-1] != installed:
        return installed                 # the running slot was written again since
    return None                          # (running another slot than the selected one: the loader's fallback)


def save_logs(nbt, log, target_zip, root=''):
    nbt.root = root
    sources = []
    for directory in (root + RT_DIR + '/logs', root + RT_DIR + '/logs.prev', root + RT_DIR + '/snapshots'):
        if nbt.run("test -d '%s'" % directory, check=False)[0] == 0:
            sources += [directory + '/' + name for name in listing(nbt, directory)]
    sources += ['/fs/ram3/nbt-aa-plugin.log', '/fs/ram3/nbt-aa-boot.log', '/fs/ram3/nbt-aa-state', '/fs/ram3/nbt-cluster.log',
                NATIVE_DIR + '/native.log', NATIVE_DIR + '/wifi.log', NATIVE_DIR + '/iapgate.log', '/fs/ram3/nbt-keygen.log', SLOT_INFO, root + SLOT_FILE, root + RT_DIR + '/slot-a/version',
                root + RT_DIR + '/slot-b/version', root + RT_DIR + '/vid.dpi', '/fs/ram3/nbt-reboot.log']
    # this boot's session logs as they are now, from RAM (2026-12-13): logs/ has only the copy boot.sh makes when the
    # state changes (<kind>-last.log: not the end of a session still running, and of two sessions only the last), and
    # knob-tail.log 200 lines, often only MOST traffic. The two newest of each kind and the end of knob.log. (With
    # persistent logging they are in logs/ and none is in RAM.)
    if not root:
        names = listing(nbt, NATIVE_DIR)
        for kind in ('carplay', 'nbt_decoder', 'capture'):
            sources += [NATIVE_DIR + '/' + name for name in newest_logs(names, kind)]
    # after a restart (car 2026-12-15: "no signal", then a restart, none of it in the zip), what stays on flash: the
    # watchdog's report (wd_err_*: CPU use and every thread) in /var/dump, whose cores overview.txt only lists, and the
    # first and last snapshot of gpu-watch.sh's newest freeze folder (the graphics hang)
    for folder in ('/var/dump', '/var/dump/save'):
        sources += [folder + '/' + name for name in listing(nbt, folder) if name.endswith('.log')]
    freezes = sorted(n for n in listing(nbt, root + RT_DIR) if n.startswith('freeze-'))
    if freezes:
        folder = root + RT_DIR + '/' + freezes[-1]
        snaps = sorted(listing(nbt, folder))
        for snap in sorted({snaps[0], snaps[-1]}) if snaps else []:
            sources += [folder + '/' + snap + '/' + name for name in listing(nbt, folder + '/' + snap)]
    count = 0
    texts = {}
    # under another name until it is complete: a zip copied off halfway is no zip (upstream 2026-12-17)
    with zipfile.ZipFile(target_zip + '.part', 'w', zipfile.ZIP_DEFLATED) as archive:
        for path in sources:
            code, data, _ = nbt.run("cat '%s'" % path, check=False)
            if code == 0:
                archive.writestr(path.lstrip('/'), data)
                texts[path] = data.decode('utf-8', 'replace')
                count += 1
        if not root:
            code, data, _ = nbt.run("tail -4000 '%s/knob.log'" % NATIVE_DIR, check=False)
            if code == 0 and data:
                archive.writestr(NATIVE_DIR.lstrip('/') + '/knob.log', data)
                count += 1
        pending = None if root else pending_version(
            texts.get(SLOT_INFO, ''), texts.get(SLOT_FILE, ''), texts.get('/fs/ram3/nbt-aa-boot.log', ''),
            {s: texts.get(RT_DIR + '/slot-%s/version' % s, '') for s in 'ab'})
        _, data, _ = nbt.run('uname -a; ls -l %s %s/slot-a %s/slot-b %s /var/dump /var/dump/save; pidin 2>&1 | '
                             'grep -e native_service -e nbt_ -e NmeCmdLine'
                             % (root + RT_DIR, root + RT_DIR, root + RT_DIR, root + PLUGIN_DIR),
                             check=False)
        if pending:
            data = ('installed, not running yet: %s\n' % pending).encode() + data
        archive.writestr('overview.txt', data)
        # the system log as it is now, unfiltered: logs/slog-tail.txt keeps only display and audio lines, so the USB
        # (io-usb, vdev-medialaunch) and camera lines (DECODER.md: "missed frame mode on" before "NEW STREAM") were
        # never in a ZIP
        _, data, _ = nbt.run('sloginfo 2>/dev/null | tail -3000', check=False)
        archive.writestr('slog.txt', data)
    os.replace(target_zip + '.part', target_zip)
    log('%d files saved: %s' % (count, target_zip))
    if pending:
        log(tr('logs_pending') % pending)


def _enet_source(nbt_host):
    """Local 169.254.x.x address facing the NBT (None if the route points elsewhere, e.g. a VPN), so direct ENET
    packets leave through the ENET adapter rather than Wi-Fi."""
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.connect((nbt_host, 9))
        ip = probe.getsockname()[0]
        probe.close()
        if ip.startswith('169.254.'):
            return ip
    except OSError:
        pass
    return None


def _discover_gateway(source, timeout=4.0):
    """HSFZ identification broadcast on UDP 6811 -> gateway IP, or None."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    if source:
        try:
            sock.bind((source, 0))
        except OSError:
            pass
    sock.settimeout(timeout)
    try:
        sock.sendto(struct.pack('>IH', 0, 0x0011), ('169.254.255.255', 6811))
        _, addr = sock.recvfrom(512)
        return addr[0]
    except OSError:
        return None
    finally:
        sock.close()


def _recv_exact(sock, n, deadline):
    data = b''
    while len(data) < n:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ConnectionError('timeout')
        sock.settimeout(remaining)
        try:
            chunk = sock.recv(n - len(data))
        except socket.timeout:
            raise ConnectionError('timeout')
        if not chunk:
            raise ConnectionError('the gateway closed the connection')
        data += chunk
    return data


def reset_from_laptop(host, log, kind=1, timeout=5.0, direct=False):
    """Fallback reboot when SSH or nbt_reset is unavailable: discover the car's gateway via HSFZ 6811 broadcast and
    send UDS 11 01 (hardReset) for ECU 0x63 to port 6801, matching scripts/nbt_reset.py."""
    source = _enet_source(host)
    if direct:   # CN：备用重启按钮——跳过网关搜索，直连车机 6801
        gateway = host
        log(tr('restart_direct_sending') % host)
    else:
        log(tr('gateway_searching'))
        gateway = _discover_gateway(source)
        if not gateway:   # CN：网关坏了的车照样能重启——找不到网关就直连车机（实测可用）
            log(tr('gateway_none'))
            gateway = host
            log(tr('restart_direct_sending') % host)
        else:
            log(tr('gateway_found') % gateway)
    log(tr('reboot_via_gateway') % gateway)
    try:
        sock = socket.create_connection((gateway, 6801), timeout=timeout,
                                        source_address=(source, 0) if source else None)
    except OSError as exc:
        raise InstallError('cannot reach the gateway %s: %s' % (gateway, exc))
    try:
        payload = bytes([0xF4, 0x63, 0x11, kind])
        frame = struct.pack('>IH', len(payload), 0x0001) + payload
        sock.sendall(frame)
        retries = 0
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                hdr = _recv_exact(sock, 6, deadline)
                length, ctrl = struct.unpack('>IH', hdr)
                if length > 4096:
                    raise InstallError('invalid HSFZ frame length (%d)' % length)
                body = _recv_exact(sock, length, deadline)
            except ConnectionError:
                break
            if ctrl == 0x0002:                    # gateway ack of our request
                continue
            if ctrl == 0x0012:                    # alive check -> reply with our tester address
                sock.sendall(struct.pack('>IHB', 1, 0x0013, 0xF4))
                continue
            if ctrl != 0x0001 or len(body) < 2:
                continue
            uds = body[2:]
            if uds[:2] == bytes([0x51, kind]):
                log('the head unit accepted the reset (51 %02X), it is rebooting now' % kind)
                return
            if len(uds) >= 3 and uds[0] == 0x7F and uds[1] == 0x11:
                if uds[2] == 0x78:                # responsePending: wait longer
                    deadline = time.monotonic() + timeout
                    continue
                if uds[2] == 0x21 and retries < 3:  # busyRepeatRequest: retry shortly
                    retries += 1
                    time.sleep(0.25)
                    sock.sendall(frame)
                    deadline = time.monotonic() + timeout
                    continue
                raise InstallError('the head unit refused the reset (7F 11 %02X)' % uds[2])
            raise InstallError('unexpected answer from the gateway: %s' % uds.hex(' '))
        raise InstallError('no answer from the gateway')
    finally:
        sock.close()


def ssh_reset(nbt, log):
    """重启车机：照旅途基线 4.0 的做法原样搬过来——车机上跑 nbt_reset `cat $R/gateway`，SSH 通道自己断掉就算成功。
    nbt_reset 给地址就用这个网关；$R/gateway 不存在时它自己用 UDP 6811 广播去找（169.254.255.255 / 255.255.255.255）。
    Returns True on success, False if nbt_reset is not installed yet (exit 127)."""
    log(tr('rebooting'))
    transport = nbt.client.get_transport()
    channel = transport.open_session(timeout=20)
    channel.exec_command("R='%s'; S='%s'; test -x $R/nbt_reset || S=$R/slot-`sed 1q $R/slot 2>/dev/null`; "
                         "test -x $S/nbt_reset || S=$R; test -x $S/nbt_reset || exit 127; "
                         "LD_LIBRARY_PATH=/opt/sys/lib:/lib:/usr/lib $S/nbt_reset `cat $R/gateway 2>/dev/null`"
                         % (RT_DIR, SLOT_LINK))
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if channel.exit_status_ready():
            code = channel.recv_exit_status()
            if code == 127:
                return False
            if code != 0:
                err = channel.recv_stderr(65536) if channel.recv_stderr_ready() else b''
                out = channel.recv(65536) if channel.recv_ready() else b''
                raise InstallError('nbt_reset failed (%d): %s' % (code, (out + err).decode('utf-8', 'replace')))
            break
        if channel.closed or not transport.is_active():
            break
        time.sleep(0.1)
    return True


def reboot(nbt, log, host=DEFAULT_HOST):
    """重启车机：和旅途基线 4.0 一样走车网关（HSFZ 6811 搜网关 → 6801 发 UDS 11 01），这条路不依赖 SSH 端口
    ——这台 NBT 的 sshd 监听的是 31 端口，22 本来就拒连（2026-12-27 实测）。
    SSH 能连上时再补一刀 nbt_reset（它顺手清掉运行槽位的 unproven 标记）。"""
    try:
        reset_from_laptop(host, log)
        log(tr('rebooted'))
        return
    except InstallError as exc:
        log('  网关重启没成功：%s' % exc)
    if nbt is not None:
        log(tr('rebooting'))
        if ssh_reset(nbt, log):
            log(tr('rebooted'))
            return
        log(tr('reboot_no_bin'))
    raise InstallError('重启没有发出：网关和 SSH 两条路都不通')


# --------------------------------------------------------------------------------------------------------------------
def run_cli(args):
    if args.cli == 'nic':
        for line in nic_report():
            print(line)
        return
    if args.cli == 'patch-info':
        for line in io_usb_patch_lines() + [''] + payload_nic_lines():
            print(line)
        return
    if args.dry_run and args.cli == 'reboot':
        print('  dry run, no reboot')
        return
    if args.cli == 'reboot' and paramiko is None:
        reboot(None, print, host=args.host)
        return
    if paramiko is None:
        sys.exit(tr('no_paramiko'))
    password = None if args.key else getpass.getpass('%s %s@%s: ' % (tr('password'), args.user, args.host))
    if args.cli == 'reboot' and not password and not args.key:
        reboot(None, print, host=args.host)
        return
    nbt = Nbt(args.host, args.port, args.user, password=password, key_file=args.key, dry_run=args.dry_run)
    try:
        if args.dry_run:
            print('DRY RUN: only commands that read are sent; everything else is printed')
        if args.cli == 'logs':
            save_logs(nbt, print, args.output or 'nbt-aa-logs-%s.zip' % time.strftime('%Y%m%d-%H%M%S'),
                      args.root)
        elif args.cli == 'install':
            install(nbt, print, args.root, force=args.force, slot=args.slot)
        elif args.cli == 'reboot':
            reboot(nbt, print, host=args.host)
        elif args.cli == 'patch-usb':
            apply_io_usb_patch(nbt, print)
        elif args.cli == 'wifi':
            for line in wifi_probe(nbt, print):
                print(line)
        else:
            uninstall(nbt, print, args.root)
    finally:
        nbt.close()


def probe_car(host, timeout=0.8):
    """ENET 插上后自动判断：车机 SSH 通没通；不通就再找一次车辆网关（结果写进黑框）。

    车机地址固定按 169.254.199.99 用（boot.sh 每次启动会把它钉回这个地址），安装器不改车机地址、也不换着地址乱连。
    """
    for one in (DEFAULT_PORT, PORT_FALLBACK):
        try:
            with socket.create_connection((host, one), timeout=timeout):
                return '车机 %s 已连通，SSH %d 端口开放' % (host, one)
        except OSError:
            continue
    gateway = None
    try:
        gateway = _discover_gateway(_enet_source(host))
    except Exception:
        gateway = None
    if gateway:
        return '车辆网关 %s 在线，但车机 %s 没响应（检查 ENET 线与点火开关）' % (gateway, host)
    return '未检测到车机，插好 ENET 线、打开点火开关后会自动识别'



# --------------------------------------------------------------------------------------------------------------------
# 车机 Wi-Fi 硬件检测（v1.3）。只读：ifconfig 看接口、ls 看 uaputl / BPF / iAP 节点、uaputl sys_cfg_channel 读信道。
# 不开热点、不改信道、不写任何文件；命令都过 refused() 的白名单（ifconfig、uaputl、ls 已在 READS 里）。
SHELL_ENV = 'LD_LIBRARY_PATH=/opt/sys/lib:/lib:/usr/lib '          # 这台 NBT 的 ifconfig/uaputl 要它，否则 ldd 直接失败
IFCONFIG_CANDIDATES = (SHELL_ENV + '/sbin/ifconfig -a', SHELL_ENV + '/bin/ifconfig -a',
                       SHELL_ENV + 'ifconfig -a',
                       '/sbin/ifconfig -a', '/bin/ifconfig -a', 'ifconfig -a')
UAPUTL_PATHS = ('/opt/conn/bin/uaputl', '/sbin/uaputl', '/bin/uaputl', '/usr/sbin/uaputl',
                '/usr/bin/uaputl', '/opt/sys/bin/uaputl')


def _first_ok(nbt, commands, timeout=25):
    """第一条能跑通的命令、它的输出，和最后一次的错误输出（车机上二进制的路径不一定在 PATH 里；
    另外这台 NBT 的 ifconfig/uaputl 要 LD_LIBRARY_PATH，不然 ldd 报错、一个字都不打印）。"""
    err = ''
    for command in commands:
        code, out, e = nbt.run(command, check=False, timeout=timeout)
        if code == 0 and out:
            return command, out.decode('utf-8', 'replace'), ''
        if not err and e:
            err = e.decode('utf-8', 'replace').strip().splitlines()[0] if e.strip() else ''
    return None, '', err


def _uap0_block(text):
    """ifconfig -a 里 uap0 那一段（它的续行是缩进的）。"""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if re.match(r'^uap0[:\s]', line):
            block = [line]
            for follow in lines[i + 1:]:
                if follow[:1] in (' ', '\t'):
                    block.append(follow)
                else:
                    break
            return '\n'.join(block)
    return ''


def _valid_unicast(mac):
    """单播、非全零的 MAC：组播位为 0。"""
    parts = mac.split(':')
    if len(parts) != 6:
        return False
    try:
        nums = [int(p, 16) for p in parts]
    except ValueError:
        return False
    return not (nums[0] & 1) and any(nums)


def wifi_probe(nbt, log=print):
    """车机内置 Wi-Fi（uap0）硬件检测，返回要写进黑框的行。"""
    log('车机 Wi-Fi 硬件检测（只读：不开热点、不改信道、不写文件）...')
    lines = []
    command, text, iferr = _first_ok(nbt, IFCONFIG_CANDIDATES)
    if not text:
        if iferr:
            lines.append('  ifconfig 跑不起来：%s' % iferr)
            lines.append('  这台车机的 ifconfig 要 LD_LIBRARY_PATH=/opt/sys/lib:/lib:/usr/lib，安装器已自动带上；'
                         '若仍失败，说明系统库不全')
        else:
            lines.append('  读不到接口列表（ifconfig 没有输出）：先确认车机完全启动，再点一次')
        return lines
    heads = [ln.split(':')[0].strip() for ln in text.splitlines() if ln and ln[:1] not in (' ', '\t')]
    lines.append('  接口 %d 个：%s' % (len(heads), '、'.join(heads)[:150]))
    block = _uap0_block(text)
    if block:
        lines.append('  内置热点接口 uap0：发现')
        mac = re.search(r'(?i)(?:address|ether|lladdr|hwaddr)[:\t ]+((?:[0-9a-f]{1,2}:){5}[0-9a-f]{1,2})', block)
        if mac:
            lines.append('  硬件地址：%s（%s）' % (mac.group(1), '有效单播' if _valid_unicast(mac.group(1)) else '无效/全零'))
        else:
            lines.append('  硬件地址：uap0 存在但没读到 MAC')
    else:
        lines.append('  内置热点接口 uap0：未见（原厂 Wi-Fi 未启用，或本车没有这块硬件）')
    code, out, _ = nbt.run('ls ' + ' '.join(UAPUTL_PATHS) + ' 2>/dev/null', check=False, timeout=20)
    tools = [p for p in out.decode('utf-8', 'replace').split() if p]
    if tools:
        lines.append('  原厂工具 uaputl：' + tools[0])
        code, chan, _ = nbt.run(SHELL_ENV + tools[0] + ' sys_cfg_channel', check=False, timeout=20)
        found = re.search(r'(?i)channel[:\t =]*(\d{1,3})', chan.decode('utf-8', 'replace'))
        if code == 0 and found:
            lines.append('  信道查询：已响应，信道 %s' % found.group(1))
        else:
            lines.append('  信道查询：未确认（热点关着时本来就可能没响应）')
    else:
        lines.append('  原厂工具 uaputl：未找到可执行的 uaputl（驱动或原厂组件不全）')
    code, nodes, _ = nbt.run('ls /dev/bpf0 /dev/bpf1 /dev/bpf2 /dev/bpf3 /dev/IAP1 2>/dev/null', check=False)
    found_nodes = nodes.decode('utf-8', 'replace')
    lines.append('  抓包节点 BPF：' + ('发现' if '/dev/bpf' in found_nodes else '未确认'))
    lines.append('  蓝牙 iAP1：' + ('可见' if '/dev/IAP1' in found_nodes else '未确认'))
    if block and tools:
        lines.append('  结论：原车 Wi-Fi 接口与原厂工具都有响应，硬件在位（天线与实际无线 CarPlay 连接未验证）')
    elif block:
        lines.append('  结论：找到 uap0 接口但缺原厂工具，无线 CarPlay 可能起不来，需要核实驱动')
    else:
        lines.append('  结论：没找到 uap0，无法确认内置 Wi-Fi（多半没装 Wi-Fi 硬件，也可能只是驱动没加载）')
    return lines


def io_usb_patch_lines():
    """io-usb 补丁的内容（本安装器内置的那一份）。"""
    return [
        '  io-usb 补丁（Wi-Fi + 蓝牙类复合网卡必须安装）',
        '    对象：%s（QNX 6.5 原版，%d 字节）' % (IO_USB_TARGET, IO_USB_ORIG_CK[1]),
        '    改动：偏移 0x%x 一个字节，0x75 改成 0xeb：跳过“零带宽端点”的拒绝分支，复合网卡才能被枚举'
        % IO_USB_PATCH_OFFSET,
        '    适用于：0bda:0820 / 0821 / 0823 / 8822 这类 Wi-Fi + 蓝牙一体的卡（Wi-Fi 在 interface 2）',
        '    校验：原版 cksum %d / %d 字节，补丁 cksum %d / %d 字节' % (IO_USB_ORIG_CK + IO_USB_PATCH_CK),
        '    写入：只读本车原版 → 内存改 1 字节 → 校验 → mount -uw /fs/sda0 原子替换 → mount -ur',
        '    回滚：' + RT_DIR + '/io-usb-rollback.sh（原版留一份 io-usb.orig）；打完要重启车机才生效',
    ]


def payload_nic_lines():
    """主程序（安装包）对 USB 无线网卡的支持情况：固件、默认配置、wifi 程序、复合网卡的补丁位。"""
    base = payload_dir()
    items = (('rt/wifi-firmware/rtl8821aufw.bin', 'RTL8821AU 固件（TP-Link T2U Nano 等）'),
             ('rt/wifi-firmware/rtw8822b_fw.bin', 'RTL8822B 固件（RTL8812BU 系）'),
             ('rt/wifi.conf.default', '无线网络默认配置'),
             ('slot/nbt_wifi', 'nbt_wifi 程序（车机侧无线链路）'))
    lines = ['  主程序支持情况（安装包 payload）：']
    missing = []
    for name, note in items:
        path = base / name
        ok = path.is_file() and path.stat().st_size > 0
        lines.append('    %s %s' % ('有 ' if ok else '缺 ', note))
        if not ok:
            missing.append(name)
    lines.append('    io-usb 补丁：本安装器内置（Wi-Fi + 蓝牙复合网卡必须安装）')
    if missing:
        lines.append('    结论：安装包缺件，无线 CarPlay 起不来；请重新生成 payload（%s）' % '、'.join(missing))
    else:
        lines.append('    结论：主程序支持 %d 个网卡型号；复合卡还要装 io-usb 补丁 + 重启车机' % NIC_TOTAL)
    return lines


def io_usb_check(host, port, user, password, log=print):
    """补丁内容 + 主程序支持情况 + （车机连得上时）车上 io-usb 是原版还是补丁版。"""
    lines = list(io_usb_patch_lines()) + [''] + list(payload_nic_lines()) + ['']
    log('检查车上 io-usb 状态（只读 cat，不写任何文件）...')
    nbt = None
    try:
        nbt = Nbt(host, int(port), user, password, log=log)
        code, out, err = nbt.run("cat '%s'" % IO_USB_TARGET, check=False, timeout=60)
        if code != 0 or not out:
            lines.append('  车上 io-usb：读不到 %s（%s）' % (IO_USB_TARGET, err.decode('utf-8', 'replace').strip()[:80]))
        elif len(out) == IO_USB_PATCH_CK[1] and posix_cksum(out) == IO_USB_PATCH_CK[0]:
            lines.append('  车上 io-usb：已经是补丁版（cksum %d，%d 字节）' % IO_USB_PATCH_CK)
        elif len(out) == IO_USB_ORIG_CK[1] and posix_cksum(out) == IO_USB_ORIG_CK[0]:
            lines.append('  车上 io-usb：原版（cksum %d，%d 字节），可以直接打补丁' % IO_USB_ORIG_CK)
        else:
            lines.append('  车上 io-usb：未知版本（cksum %d，%d 字节），补丁会拒绝写入'
                         % (posix_cksum(out), len(out)))
    except Exception as exc:
        lines.append('  车上 io-usb：车机没连上（%s），只做了安装包侧的检查' % exc)
    finally:
        if nbt is not None:
            try:
                nbt.close()
            except Exception:
                pass
    return lines


def run_gui(args):
    import tkinter as tk
    from tkinter import filedialog, messagebox, scrolledtext, ttk

    import queue as _queue
    queue = _queue.Queue()          # 后台线程 -> 界面 的消息队列

    # 高 DPI 下不让 Windows 把界面放大后糊成一片：先声明 DPI 感知，再建窗口
    try:
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

    NAVY, NAVY2, ACCENT = '#16324F', '#1E4A73', '#DD8A2E'
    BG, INK, MUT, LINE = '#EFF3F8', '#16202B', '#5C6B7A', '#D5DEE8'
    SOFT, SOFT2 = '#E6EDF5', '#D3DEEC'
    LOG_BG, LOG_FG = '#0B1622', '#D2E4F6'
    F = 'Microsoft YaHei UI'

    def asset(name):
        return os.path.join(getattr(sys, '_MEIPASS', os.path.dirname(os.path.abspath(__file__))), 'assets', name)

    root = tk.Tk()
    root.title(APP_NAME)
    screen_h = root.winfo_screenheight()
    win_h = 860 if screen_h - 100 >= 860 else max(760, screen_h - 100)
    root.geometry('1320x%d' % win_h)
    root.minsize(1200, 820)
    root.configure(bg=BG)
    try:
        root.iconphoto(True, tk.PhotoImage(file=asset('icon.png')))
    except Exception:
        pass

    style = ttk.Style(root)
    try:
        style.theme_use('clam')
    except Exception:
        pass
    style.configure('.', font=(F, 9), background='white', foreground=INK)
    style.configure('TFrame', background='white')
    style.configure('TLabel', background='white', foreground=INK)
    style.configure('Muted.TLabel', background='white', foreground=MUT, font=(F, 8))
    style.configure('TButton', padding=(8, 4), borderwidth=0, background=SOFT, foreground=INK, font=(F, 9))
    style.map('TButton', background=[('active', SOFT2), ('disabled', '#E3E8EE')],
              foreground=[('disabled', '#9FADBB')])
    style.configure('Go.TButton', background=NAVY, foreground='white', font=(F, 9, 'bold'))
    style.map('Go.TButton', background=[('active', NAVY2), ('disabled', '#A9BACB')])
    style.configure('Accent.TButton', background=ACCENT, foreground='white', font=(F, 9, 'bold'))
    style.map('Accent.TButton', background=[('active', '#EDA049'), ('disabled', '#DCC3A6')])
    style.configure('TEntry', padding=5, fieldbackground='white')
    style.configure('TCombobox', padding=4, arrowsize=13, arrowcolor='#3B4E60')

    head = tk.Frame(root, bg=NAVY, height=72)
    head.pack(fill='x')
    head.pack_propagate(False)
    try:
        logo = tk.PhotoImage(file=asset('logo.png'))
        tk.Label(head, image=logo, bg=NAVY).pack(side='left', padx=(15, 11))
    except Exception:
        logo = None
    title_box = tk.Frame(head, bg=NAVY)
    title_box.pack(side='left', pady=9)
    tk.Label(title_box, text='旅途 NBT CarPlay / CarLife 安装器', font=(F, 12, 'bold'),
             bg=NAVY, fg='white').pack(anchor='w')
    tk.Label(title_box, text='无线 / 有线 CarPlay  ·  有线 / 无线 CarLife  ·  ' + APP_VERSION,
             font=(F, 8), bg=NAVY, fg='#A9C6E0').pack(anchor='w')
    tk.Label(head, text='完全免费 · 不得商用', font=(F, 8), bg=NAVY, fg='#8FB3D2').pack(side='right', padx=18)
    tk.Frame(root, bg=ACCENT, height=2).pack(fill='x')

    # 状态栏先占底部：后 pack 的 body 只吃中间，黑框不会压到“准备就绪”上
    statusbar = tk.Frame(root, bg=BG, height=28)
    statusbar.pack(side='bottom', fill='x')
    statusbar.pack_propagate(False)
    status = tk.Label(statusbar, text='准备就绪', anchor='w', bg=BG, fg=MUT, font=(F, 8))
    status.pack(side='left', fill='y', padx=14)

    body = tk.Frame(root, bg=BG)
    body.pack(fill='both', expand=True, padx=10, pady=8)
    left = tk.Frame(body, bg=BG)
    left.pack(side='left', fill='both', expand=True)
    right = tk.Frame(body, bg=BG, width=320)
    right.pack(side='right', fill='y', padx=(9, 0))
    right.pack_propagate(False)

    def card(parent, title, fill='x', expand=False):
        box = tk.Frame(parent, bg='white', highlightbackground=LINE, highlightthickness=1, padx=12, pady=8)
        box.pack(fill=fill, expand=expand, pady=(0, 8))
        tk.Label(box, text=title, font=(F, 10, 'bold'), bg='white', fg=NAVY).pack(anchor='w')
        return box

    widgets = []

    def reg(widget):
        widgets.append(widget)
        return widget

    # ---------------- 方式一：U 盘
    c1 = card(left, '方式一 · U 盘安装')
    row1 = tk.Frame(c1, bg='white')
    row1.pack(fill='x', pady=(7, 0))
    drives = removable_drives()
    usb_var = tk.StringVar(value=drives[0][0] if drives else (args.drive or ''))
    drive_box = reg(ttk.Combobox(row1, textvariable=usb_var, width=9, state='normal'))
    drive_box.pack(side='left')
    reg(ttk.Button(row1, text='刷新 U 盘', command=lambda: refresh_drives(True))).pack(side='left', padx=5)
    tk.Label(row1, text='槽位', bg='white', fg=MUT, font=(F, 8)).pack(side='left', padx=(8, 4))
    slot_var = tk.StringVar(value='自动')
    reg(ttk.Combobox(row1, textvariable=slot_var, values=('自动', 'A', 'B'), state='readonly',
                     width=5)).pack(side='left')
    tk.Label(row1, text='推荐自动：自动识别车机未占用槽位。', bg='white', fg=MUT,
             font=(F, 8)).pack(side='left', padx=(10, 0))
    row1c = tk.Frame(c1, bg='white')
    row1c.pack(fill='x', pady=(8, 0))
    for i, (label, style_name, command) in enumerate([
            ('制作安装 U 盘', 'Accent.TButton', lambda: do_usb('install')),
            ('制作卸载 U 盘', 'TButton', lambda: do_usb('uninstall')),
            ('恢复 U 盘容量', 'TButton', lambda: do_clean_usb())]):
        row1c.columnconfigure(i, weight=1)
        reg(ttk.Button(row1c, text=label, style=style_name, command=command)).grid(
            row=0, column=i, sticky='ew', padx=(0, 7))

    # ---------------- 方式二：SSH
    c2 = card(left, '方式二 · SSH 直连安装')
    grid = tk.Frame(c2, bg='white')
    grid.pack(fill='x', pady=(7, 0))
    grid.columnconfigure(1, weight=1, uniform='f')
    grid.columnconfigure(3, weight=1, uniform='f')
    fields = {}
    for i, (key, label, default, show) in enumerate([
            ('host', '车机 IP', args.host, ''),
            ('port', '端口', str(args.port), ''),
            ('user', '用户名', args.user, ''),
            ('password', '密码', 'ts&SK412', '*')]):
        r, c = divmod(i, 2)
        tk.Label(grid, text=label, bg='white', fg=INK, font=(F, 9)).grid(row=r, column=c * 2, sticky='w', pady=3)
        var = tk.StringVar(value=default)
        fields[key] = var
        reg(ttk.Entry(grid, textvariable=var, show=show)).grid(
            row=r, column=c * 2 + 1, sticky='ew', padx=(5, 14), pady=3)

    purge_var = tk.StringVar(value='purge')
    rrow = tk.Frame(c2, bg='white')
    rrow.pack(fill='x', pady=(9, 0))
    for value, label in (('purge', '先彻底卸载旧版再装（推荐）'), ('keep', '直接覆盖安装（保留旧文件）')):
        tk.Radiobutton(rrow, text=label, value=value, variable=purge_var, bg='white', fg=INK,
                       activebackground='white', activeforeground=INK, selectcolor='white',
                       font=(F, 9), bd=0, highlightthickness=0, anchor='w').pack(side='left', padx=(0, 18))

    brow = tk.Frame(c2, bg='white')
    brow.pack(fill='x', pady=(9, 0))
    for i, (label, style_name, command) in enumerate([
            ('安装 / 更新', 'Go.TButton', lambda: start('install')),
            ('彻底卸载', 'TButton', lambda: do_uninstall()),
            ('重启车机', 'TButton', lambda: do_reboot()),
            ('导出日志', 'TButton', lambda: do_logs())]):
        brow.columnconfigure(i, weight=1)
        reg(ttk.Button(brow, text=label, style=style_name, command=command)).grid(
            row=0, column=i, sticky='ew', padx=(0, 7))

    # ---------------- 本机工具
    c3 = card(left, '本机工具')
    tools = (('网卡支持检测', lambda: do_nic(), '看插着的 USB 无线网卡在不在支持列表'),
             ('车机 Wi-Fi 检测', lambda: do_wifi(), '只读检测车机有没有内置 Wi-Fi 硬件'),
             ('网卡兼容补丁', lambda: do_io_usb(), 'Wi-Fi + 蓝牙类复合网卡必须安装'))
    tools_grid = tk.Frame(c3, bg='white')
    tools_grid.pack(fill='x', pady=(8, 0))
    tools_grid.columnconfigure(0, weight=1, uniform='tool')
    tools_grid.columnconfigure(1, weight=1, uniform='tool')
    for i, (label, command, note) in enumerate(tools):
        cell = tk.Frame(tools_grid, bg='white')
        cell.grid(row=i // 2, column=i % 2, sticky='ew', padx=(0, 14), pady=(0, 7))
        reg(ttk.Button(cell, text=label, command=command)).pack(fill='x')
        tk.Label(cell, text=note, bg='white', fg=MUT, font=(F, 8), anchor='w',
                 justify='left', wraplength=450).pack(anchor='w', pady=(5, 0))

    # ---------------- 右侧：可选设置
    c4 = card(right, '可选设置')
    knob_var = tk.StringVar(value='原厂')
    menu_var = tk.StringVar(value='互联驾驶')
    order_var = tk.StringVar(value='靠前')
    for label, var, values in (('CarLife 旋钮', knob_var, ('原厂', '反转')),
                               ('入口菜单', menu_var, ('互联驾驶', '多媒体', '车辆信息')),
                               ('入口排序', order_var, ('靠前', '靠后'))):
        row = tk.Frame(c4, bg='white')
        row.pack(fill='x', pady=(7, 0))
        tk.Label(row, text=label, bg='white', fg=MUT, font=(F, 8), width=10, anchor='w').pack(side='left')
        reg(ttk.Combobox(row, textvariable=var, values=values, state='readonly', width=12)).pack(side='right')
    tk.Label(c4, text='旋钮方向反了选「反转」，入口重装一次即可',
             bg='white', fg=MUT, font=(F, 8), justify='left', wraplength=232,
             anchor='w').pack(anchor='w', pady=(9, 0), fill='x')
    wc_var = tk.BooleanVar(value=False)
    reg(tk.Checkbutton(c4, text='无线 CarLife（手机连车机热点）', variable=wc_var, bg='white', fg=INK,
                       activebackground='white', font=(F, 8), bd=0, highlightthickness=0,
                       anchor='w')).pack(anchor='w', pady=(10, 0), fill='x')

    # ---------------- 关于
    c5 = card(right, '关于')
    tk.Label(c5, text='作者：旅途', bg='white', fg=INK, font=(F, 9, 'bold')).pack(anchor='w', pady=(4, 0))
    for line in ('版本 ' + APP_VERSION,
                 '完全免费发布，不得用于商业用途',
                 '开源：valinet/nbt-aacp',
                 'JayJay3071/nbt-android-auto',
                 '无线·有线 CarPlay + 有线·无线 CarLife'):
        tk.Label(c5, text=line, bg='white', fg=MUT, font=(F, 8), justify='left',
                 wraplength=232).pack(anchor='w')
    tk.Button(c5, text='使用说明', font=(F, 8), bg=SOFT, fg=NAVY, bd=0, relief='flat',
              activebackground=SOFT2, cursor='hand2',
              command=lambda: messagebox.showinfo('使用说明', tr('intro'))).pack(anchor='w', pady=(8, 0))

    # ---------------- 日志
    logbox = tk.Frame(left, bg=LOG_BG, highlightbackground=LINE, highlightthickness=1)
    logbox.pack(fill='both', expand=True)
    log = scrolledtext.ScrolledText(logbox, height=11, bg=LOG_BG, fg=LOG_FG, insertbackground=LOG_FG,
                                    font=('Consolas', 9), bd=0, relief='flat', padx=11, pady=9,
                                    state='disabled', wrap='word')
    log.pack(fill='both', expand=True)

    busy = [False]
    stop = [False]

    # ---------------- 逻辑
    def say(line):
        log.configure(state='normal')
        log.insert('end', line.rstrip() + '\n')
        log.see('end')
        log.configure(state='disabled')

    def sync_opts():
        OPTS['mode'] = knob_var.get()
        OPTS['menu'] = menu_var.get()
        OPTS['order'] = order_var.get()
        OPTS['wcarlife'] = bool(wc_var.get())

    def set_busy(value, note=''):
        for widget in widgets:
            try:
                widget.configure(state='disabled' if value else 'normal')
            except Exception:
                pass
        if not value:
            drive_box.configure(state='normal')
        status.configure(text=note or ('正在执行，请稍候…' if value else '准备就绪'))

    def refresh_drives(log_it=False):
        found = removable_drives()
        names = [d[0] for d in found]
        drive_box.configure(values=names)
        if names and usb_var.get() not in names:
            usb_var.set(names[0])
        if log_it:
            if found:
                for info in found:
                    say('  刷新 U 盘：' + drive_line(info))
            else:
                say('  刷新 U 盘：没找到可移动盘（U 盘要插好、盘符要能打开）')
        return found

    def do_usb(kind):
        drive = usb_var.get().strip()
        if not drive:
            messagebox.showwarning('选择 U 盘', '请先插好 U 盘，或点「刷新 U 盘」。')
            return
        slot = 'auto' if slot_var.get() == '自动' else slot_var.get().lower()
        start('usb' if kind == 'install' else 'usb-uninstall', extra=slot,
              note='制作安装 U 盘' if kind == 'install' else '制作卸载 U 盘')

    def do_clean_usb():
        drive = usb_var.get().strip()
        if not drive:
            messagebox.showwarning('选择 U 盘', '请先插好 U 盘，或点「刷新 U 盘」。')
            return
        if messagebox.askyesno('恢复 U 盘容量', '会删掉这个盘上的更新包文件 UPD12345.BIN 与暂存目录，\n'
                                            '你自己的其他文件不动。确定继续吗？'):
            start('clean-usb', note='恢复 U 盘容量')

    def do_nic():
        if busy[0]:
            return
        busy[0] = True
        set_busy(True, '网卡支持检测')

        def work():
            try:
                for line in nic_report():
                    queue.put(('log', line))
            except Exception as exc:
                queue.put(('log', '  [错误] %s' % exc))
            queue.put(('done', 0))

        threading.Thread(target=work, daemon=True).start()

    def ssh_fields():
        return (fields['host'].get().strip() or DEFAULT_HOST,
                fields['port'].get().strip() or str(DEFAULT_PORT),
                fields['user'].get().strip() or 'root', fields['password'].get())

    def do_wifi():
        if busy[0]:
            return
        busy[0] = True
        set_busy(True, '车机 Wi-Fi 检测')
        host, port, user, password = ssh_fields()

        def work():
            nbt = None
            try:
                queue.put(('log', '连接 %s:%s 做车机 Wi-Fi 硬件检测…' % (host, port)))
                nbt = Nbt(host, int(port), user, password, log=lambda m: queue.put(('log', '  ' + m)))
                for line in wifi_probe(nbt, lambda m: queue.put(('log', m))):
                    queue.put(('log', line))
            except Exception as exc:
                queue.put(('log', '  [错误] %s' % exc))
                queue.put(('log', '  车机没连上：先插好 ENET 线、打开点火开关，再点一次'))
            finally:
                if nbt is not None:
                    try:
                        nbt.close()
                    except Exception:
                        pass
            queue.put(('done', 0))

        threading.Thread(target=work, daemon=True).start()

    def do_io_usb():
        if busy[0]:
            return
        busy[0] = True
        set_busy(True, 'io-usb 补丁')
        host, port, user, password = ssh_fields()

        def work():
            try:
                state = probe_car(host)
                if '已连通' not in state:                 # 未连接不往下走
                    queue.put(('log', '  车机未连接：' + state))
                    queue.put(('done', 2))
                    return
                queue.put(('log', '  ' + state))
                for line in io_usb_check(host, port, user, password, log=lambda m: queue.put(('log', m))):
                    queue.put(('log', line))
            except Exception as exc:
                queue.put(('log', '  [错误] %s' % exc))
            queue.put(('done', 0))

        threading.Thread(target=work, daemon=True).start()

    action_log = []

    def dispatch(action, extra):
        host, port, user, password = fields['host'].get().strip(), fields['port'].get(), \
            fields['user'].get().strip(), fields['password'].get()

        def emit(message):
            action_log.append(message)
            queue.put(('log', message))
            print(message)

        if action == 'usb':
            return 0 if write_usb_update(usb_var.get().strip(), emit, slot=extra) else 1
        if action == 'usb-uninstall':
            return 0 if write_usb_uninstall(usb_var.get().strip(), emit) else 1
        if action == 'clean-usb':
            clean_usb(usb_var.get().strip(), emit)
            return 0
        if action in ('install', 'uninstall', 'logs', 'reboot'):
            emit('连接 %s:%s …' % (host, port))
            nbt = Nbt(host, int(port), user, password, log=emit)
            emit('已连接：' + nbt.run('uname -s', check=False)[1].decode('ascii', 'replace').strip())
            if action == 'install':
                install(nbt, emit, force=False, slot=(None if extra == 'auto' else extra),
                        purge_first=(purge_var.get() == 'purge'))
            elif action == 'uninstall':
                purge(nbt, emit)
            elif action == 'logs':
                return save_logs(nbt, emit, extra)
            else:
                reboot(nbt, emit)
            return 0
        return 1

    def start(action, extra=None, note=''):
        if busy[0]:
            return
        busy[0] = True
        set_busy(True, note)
        sync_opts()
        say('── %s ──' % note if note else '── 开始 ──')
        threading.Thread(target=run_task, args=(action, extra), daemon=True).start()

    def run_task(action, extra):
        code = 1
        try:
            code = dispatch(action, extra)
        except Exception as error:
            queue.put(('log', '  [错误] %s' % error))
        queue.put(('done', code))

    def do_uninstall():
        if messagebox.askyesno('彻底卸载', '将删除车机上现有的插件、槽位与全部程序文件（设置和日志保留），\n'
                                        '确定继续吗？'):
            start('uninstall', note='彻底卸载')

    def do_reboot():
        # 和旅途基线安装器一样，点按钮先弹确认：重启会黑屏、收音机和导航中断约一分钟
        if messagebox.askyesno('重启 NBT', '现在重启 NBT 吗？\n\n屏幕会短时间黑屏，收音机和导航会中断大约一分钟。\n'
                                         '重启指令直接发给车网关（6801 端口），不需要 SSH 能连上。'):
            start('reboot', note='重启车机')

    def do_logs():
        default = 'nbt-aa-logs-%s.zip' % time.strftime('%Y%m%d-%H%M%S')
        path = filedialog.asksaveasfilename(title='保存车机日志', defaultextension='.zip',
                                            initialfile=default, filetypes=[('Zip 压缩包', '*.zip')])
        if not path:
            return
        start('logs', extra=path, note='导出日志')

    def pump():
        try:
            while True:
                kind, payload = queue.get_nowait()
                if kind == 'log':
                    say(payload)
                elif kind == 'pick':
                    names = [d[0] for d in removable_drives()]
                    if names and usb_var.get() not in names:
                        drive_box.configure(values=names)
                        usb_var.set(names[0])
                else:
                    busy[0] = False
                    set_busy(False)
                    if payload == 0:
                        status.configure(text='完成 ✓')
                    elif payload == 2:
                        status.configure(text='车机未连接，未执行')
                root.update_idletasks()
        except _queue.Empty:
            pass
        root.after(120, pump)

    # ---------------- 自动扫描（U 盘 + 车机网关）
    def scanner():
        seen = {'usb': None, 'car': None}
        while not stop[0]:
            found = removable_drives()
            key = tuple((d[0], d[3], d[4]) for d in found)
            if key != seen['usb']:
                seen['usb'] = key
                if found:
                    queue.put(('log', '扫描 U 盘准备就绪：' + '；'.join(drive_line(d) for d in found)))
                    queue.put(('pick', found[0][0]))
                else:
                    queue.put(('log', '扫描 U 盘准备就绪：暂未检测到 U 盘，插上后自动识别'))
            host = (fields['host'].get().strip() or DEFAULT_HOST)
            state = probe_car(host)
            if state != seen['car']:
                seen['car'] = state
                queue.put(('log', '扫描车机网关准备就绪：' + state))
            time.sleep(5)

    root.after(120, pump)
    threading.Thread(target=scanner, daemon=True).start()

    def on_close():
        stop[0] = True
        root.destroy()

    root.protocol('WM_DELETE_WINDOW', on_close)
    root.mainloop()

def main():
    parser = argparse.ArgumentParser(description=APP_NAME)
    parser.add_argument('--cli', choices=['install', 'uninstall', 'logs', 'reboot', 'patch-usb',
                                          'wifi', 'nic', 'patch-info'], help='run without a window')
    parser.add_argument('--host', default=DEFAULT_HOST)
    parser.add_argument('--port', type=int, default=DEFAULT_PORT)
    parser.add_argument('--user', default='root')
    parser.add_argument('--output', help='logs: target zip file')
    parser.add_argument('--force', action='store_true', help='install: write every file, also the unchanged ones')
    parser.add_argument('--dry-run', action='store_true',
                        help='send only the commands that read; print the ones that would change something')
    parser.add_argument('--method', choices=['ssh', 'usb', 'usb-uninstall', 'clean-usb'], default='ssh',
                        help='install: 走 SSH 直连（默认）还是生成 U 盘更新包')
    parser.add_argument('--drive', help='usb: U 盘盘符（E:）或文件夹')
    parser.add_argument('--slot', type=str.lower, choices=['a', 'b', 'auto'],
                        help='install: into this slot (default: the one not running; the other keeps its version)')
    # development only: key login and installing below a test directory (e.g. in a QNX build VM)
    parser.add_argument('--knob', choices=('原厂', '反转'), default='原厂', help='车机旋钮方向')
    parser.add_argument('--axis', choices=('选择器', '上下', '左右'), default='选择器', help='兼容旧参数，已固定为选择器')
    parser.add_argument('--menu', choices=('互联驾驶', '多媒体', '车辆信息'), default='互联驾驶', help='入口菜单位置')
    parser.add_argument('--order', choices=('靠前', '靠后'), default='靠前', help='入口排序')
    parser.add_argument('--wifi-carlife', action='store_true', help='无线 CarLife（写 carlife.wireless）')
    parser.add_argument('--key', help=argparse.SUPPRESS)
    parser.add_argument('--root', default='', help=argparse.SUPPRESS)
    args = parser.parse_args()
    OPTS['mode'] = args.knob      # 命令行选项，与界面里选的走同一条路
    OPTS['menu'], OPTS['order'] = args.menu, args.order
    OPTS['wcarlife'] = bool(args.wifi_carlife)
    if args.method in ('usb', 'usb-uninstall', 'clean-usb'):
        try:
            if args.method == 'usb':
                write_usb_update(args.drive, print, slot=args.slot or 'auto')
            elif args.method == 'usb-uninstall':
                write_usb_uninstall(args.drive, print)
            else:
                clean_usb(args.drive, print)
        except InstallError as exc:
            sys.exit('出错：%s' % exc)
        return
    if args.cli:
        try:
            run_cli(args)
        except InstallError as exc:
            sys.exit('%s: %s' % (tr('error'), exc))
    else:
        run_gui(args)


if __name__ == '__main__':
    main()
