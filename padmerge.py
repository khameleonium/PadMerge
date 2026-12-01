# PadMerge — объединяет несколько Xbox-контроллеров в один виртуальный геймпад.
#
# Как это работает:
#   * читает физические контроллеры через XInput;
#   * собирает из них один "выход" по таблице назначений (config.ini);
#   * отправляет результат в виртуальный Xbox 360 геймпад (драйвер ViGEmBus);
#   * прячет физические контроллеры от всех программ, кроме самого себя (HidHide),
#     чтобы игра видела только виртуальный геймпад.
#
# Запускать через play.bat (он сам попросит права администратора).

import configparser
import ctypes
import json
import msvcrt
import os
import re
import subprocess
import sys
import threading
import time
from ctypes import (POINTER, Structure, byref, c_short, c_ubyte, c_uint,
                    c_ulong, c_ushort, c_void_p, wintypes)

ROOT = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(ROOT, "config.ini")
STATE_PATH = os.path.join(ROOT, "state.json")
VIGEM_DLL = os.path.join(ROOT, "bin", "ViGEmClient.dll")
DRIVERS_DIR = os.path.join(ROOT, "drivers")

# ---------------------------------------------------------------------------
# Элементы геймпада
# ---------------------------------------------------------------------------

BUTTONS = {
    "UP": 0x0001, "DOWN": 0x0002, "LEFT": 0x0004, "RIGHT": 0x0008,
    "START": 0x0010, "BACK": 0x0020, "LSB": 0x0040, "RSB": 0x0080,
    "LB": 0x0100, "RB": 0x0200, "GUIDE": 0x0400,
    "A": 0x1000, "B": 0x2000, "X": 0x4000, "Y": 0x8000,
}
TRIGGERS = ("LT", "RT")
STICKS = ("LS", "RS")

TARGET_ORDER = ["LS", "RS", "LT", "RT", "LB", "RB", "A", "B", "X", "Y",
                "UP", "DOWN", "LEFT", "RIGHT", "LSB", "RSB",
                "START", "BACK", "GUIDE"]

DESCRIPTIONS = {
    "LS": "левый стик", "RS": "правый стик",
    "LT": "левый курок", "RT": "правый курок",
    "LB": "левый бампер", "RB": "правый бампер",
    "A": "кнопка A", "B": "кнопка B", "X": "кнопка X", "Y": "кнопка Y",
    "UP": "крестовина вверх", "DOWN": "крестовина вниз",
    "LEFT": "крестовина влево", "RIGHT": "крестовина вправо",
    "LSB": "нажатие левого стика", "RSB": "нажатие правого стика",
    "START": "Start (Menu)", "BACK": "Back (View)", "GUIDE": "кнопка Xbox",
}

# По умолчанию оба контроллера управляют всем: нажатия складываются.
DEFAULT_MAPPING = {t: [f"1.{t}", f"2.{t}"] for t in TARGET_ORDER if t != "GUIDE"}
DEFAULT_MAPPING["GUIDE"] = []

KNOWN_VENDORS = {
    "045E": "Microsoft", "046D": "Logitech", "2DC8": "8BitDo", "0E6F": "PDP",
    "24C6": "PowerA", "0F0D": "Hori", "1532": "Razer", "0738": "Mad Catz",
    "20D6": "PowerA", "2F24": "GameSir", "3537": "GameSir", "11C0": "Betop",
    "2563": "ShanWan", "0079": "DragonRise", "1BAD": "Harmonix",
}


def kind(name):
    if name in BUTTONS:
        return "button"
    if name in TRIGGERS:
        return "trigger"
    if name in STICKS:
        return "stick"
    return None


def compatible(target, source):
    t, s = kind(target), kind(source)
    if t == "stick":
        return s == "stick"
    return s in ("button", "trigger")


# ---------------------------------------------------------------------------
# Консоль
# ---------------------------------------------------------------------------

def say(text=""):
    print(text, flush=True)


def header(text):
    say()
    say("=" * 70)
    say("  " + text)
    say("=" * 70)


def ask_yes(question, default=True):
    hint = "[Д/н]" if default else "[д/Н]"
    while True:
        ans = input(f"{question} {hint}: ").strip().lower()
        if not ans:
            return default
        if ans in ("д", "да", "y", "yes"):
            return True
        if ans in ("н", "нет", "n", "no"):
            return False
        say("  Ответьте «д» (да) или «н» (нет).")


def flush_keys():
    while msvcrt.kbhit():
        msvcrt.getwch()


def read_key():
    """Нажатая клавиша без ожидания или None."""
    if not msvcrt.kbhit():
        return None
    ch = msvcrt.getwch()
    if ch in ("\x00", "\xe0"):
        msvcrt.getwch()
        return None
    return ch


def pause_exit(code=0):
    say()
    try:
        input("Нажмите Enter, чтобы закрыть окно...")
    except EOFError:
        pass
    sys.exit(code)


# ---------------------------------------------------------------------------
# XInput — чтение физических контроллеров
# ---------------------------------------------------------------------------

class XINPUT_GAMEPAD(Structure):
    _fields_ = [("wButtons", c_ushort), ("bLeftTrigger", c_ubyte),
                ("bRightTrigger", c_ubyte), ("sThumbLX", c_short),
                ("sThumbLY", c_short), ("sThumbRX", c_short),
                ("sThumbRY", c_short)]


class XINPUT_STATE(Structure):
    # Лишнее поле в конце — запас для XInputGetStateEx.
    _fields_ = [("dwPacketNumber", wintypes.DWORD), ("Gamepad", XINPUT_GAMEPAD),
                ("dwPadding", wintypes.DWORD)]


class XINPUT_VIBRATION(Structure):
    _fields_ = [("wLeftMotorSpeed", c_ushort), ("wRightMotorSpeed", c_ushort)]


# Снимок состояния: (кнопки, LT, RT, LX, LY, RX, RY)
EMPTY = (0, 0, 0, 0, 0, 0, 0)


class XInput:
    def __init__(self):
        dll = None
        for name in ("xinput1_4.dll", "xinput1_3.dll", "xinput9_1_0.dll"):
            try:
                dll = ctypes.WinDLL(name)
                break
            except OSError:
                continue
        if dll is None:
            raise RuntimeError("в системе не найден XInput")
        try:
            # XInputGetStateEx (ординал 100) дополнительно отдаёт кнопку Xbox.
            self._get = dll[100]
        except (AttributeError, OSError):
            self._get = dll.XInputGetState
        self._get.argtypes = (wintypes.DWORD, POINTER(XINPUT_STATE))
        self._get.restype = wintypes.DWORD
        self._set = dll.XInputSetState
        self._set.argtypes = (wintypes.DWORD, POINTER(XINPUT_VIBRATION))
        self._set.restype = wintypes.DWORD
        self._state = XINPUT_STATE()

    def get(self, slot):
        if self._get(slot, byref(self._state)) != 0:
            return None
        g = self._state.Gamepad
        return (g.wButtons, g.bLeftTrigger, g.bRightTrigger,
                g.sThumbLX, g.sThumbLY, g.sThumbRX, g.sThumbRY)

    def connected(self):
        return [s for s in range(4) if self.get(s) is not None]

    def vibrate(self, slot, left, right):
        self._set(slot, byref(XINPUT_VIBRATION(left, right)))


def source_button(snap, name):
    if name in BUTTONS:
        return bool(snap[0] & BUTTONS[name])
    if name == "LT":
        return snap[1] > 64
    if name == "RT":
        return snap[2] > 64
    return False


def source_trigger(snap, name):
    if name == "LT":
        return snap[1]
    if name == "RT":
        return snap[2]
    if name in BUTTONS:
        return 255 if snap[0] & BUTTONS[name] else 0
    return 0


def source_stick(snap, name):
    return (snap[3], snap[4]) if name == "LS" else (snap[5], snap[6])


def activated(prev, cur):
    """Что на контроллере только что нажали / сдвинули (для мастера назначений)."""
    events = []
    for name, bit in BUTTONS.items():
        if cur[0] & bit and not prev[0] & bit:
            events.append(name)
    for name, i in (("LT", 1), ("RT", 2)):
        if cur[i] > 160 >= prev[i]:
            events.append(name)
    for name, i in (("LS", 3), ("RS", 5)):
        now = (cur[i] ** 2 + cur[i + 1] ** 2) ** 0.5
        before = (prev[i] ** 2 + prev[i + 1] ** 2) ** 0.5
        if now > 24000 >= before:
            events.append(name)
    return events


# ---------------------------------------------------------------------------
# ViGEm — виртуальный геймпад
# ---------------------------------------------------------------------------

class XUSB_REPORT(Structure):
    _fields_ = [("wButtons", c_ushort), ("bLeftTrigger", c_ubyte),
                ("bRightTrigger", c_ubyte), ("sThumbLX", c_short),
                ("sThumbLY", c_short), ("sThumbRX", c_short),
                ("sThumbRY", c_short)]


VIGEM_OK = 0x20000000
VIGEM_ERRORS = {
    0xE0000001: "драйвер ViGEmBus не найден",
    0xE0000003: "версия драйвера ViGEmBus не подходит",
    0xE0000002: "нет свободных слотов для виртуального геймпада",
}

X360_NOTIFICATION = ctypes.CFUNCTYPE(None, c_void_p, c_void_p, c_ubyte,
                                     c_ubyte, c_ubyte, c_void_p)


class ViGEmError(Exception):
    def __init__(self, code):
        self.code = code
        text = VIGEM_ERRORS.get(code, "неизвестная ошибка")
        super().__init__(f"{text} (код 0x{code:08X})")


class ViGEm:
    def __init__(self):
        d = ctypes.WinDLL(VIGEM_DLL)
        sig = {
            "vigem_alloc": ((), c_void_p),
            "vigem_free": ((c_void_p,), None),
            "vigem_connect": ((c_void_p,), c_uint),
            "vigem_disconnect": ((c_void_p,), None),
            "vigem_target_x360_alloc": ((), c_void_p),
            "vigem_target_free": ((c_void_p,), None),
            "vigem_target_add": ((c_void_p, c_void_p), c_uint),
            "vigem_target_remove": ((c_void_p, c_void_p), c_uint),
            "vigem_target_x360_update": ((c_void_p, c_void_p, XUSB_REPORT), c_uint),
            "vigem_target_x360_get_user_index": ((c_void_p, c_void_p, POINTER(c_ulong)), c_uint),
            "vigem_target_x360_register_notification": ((c_void_p, c_void_p, X360_NOTIFICATION, c_void_p), c_uint),
            "vigem_target_x360_unregister_notification": ((c_void_p,), None),
        }
        for name, (args, res) in sig.items():
            f = getattr(d, name)
            f.argtypes = args
            f.restype = res
        self.d = d
        self.client = d.vigem_alloc()
        if not self.client:
            raise RuntimeError("не удалось инициализировать ViGEmClient")
        err = d.vigem_connect(self.client)
        if err != VIGEM_OK:
            d.vigem_free(self.client)
            self.client = None
            raise ViGEmError(err)
        self.target = None
        self._callback = None

    def plug(self):
        self.target = self.d.vigem_target_x360_alloc()
        err = self.d.vigem_target_add(self.client, self.target)
        if err != VIGEM_OK:
            self.d.vigem_target_free(self.target)
            self.target = None
            raise ViGEmError(err)

    def user_index(self):
        idx = c_ulong()
        for _ in range(40):
            if self.d.vigem_target_x360_get_user_index(self.client, self.target, byref(idx)) == VIGEM_OK:
                return idx.value
            time.sleep(0.05)
        return None

    def update(self, report):
        self.d.vigem_target_x360_update(self.client, self.target, report)

    def on_vibration(self, func):
        def cb(client, target, large, small, led, user):
            try:
                func(large, small)
            except Exception:
                pass
        self._callback = X360_NOTIFICATION(cb)
        self.d.vigem_target_x360_register_notification(self.client, self.target, self._callback, None)

    def close(self):
        if self.target:
            if self._callback:
                self.d.vigem_target_x360_unregister_notification(self.target)
            self.d.vigem_target_remove(self.client, self.target)
            self.d.vigem_target_free(self.target)
            self.target = None
        if self.client:
            self.d.vigem_disconnect(self.client)
            self.d.vigem_free(self.client)
            self.client = None


# ---------------------------------------------------------------------------
# HidHide — скрываем физические контроллеры от игр
# ---------------------------------------------------------------------------

def find_hidhide_cli():
    bases = [os.environ.get("ProgramFiles", r"C:\Program Files"),
             os.environ.get("ProgramW6432", r"C:\Program Files")]
    for base in bases:
        root = os.path.join(base, "Nefarius Software Solutions")
        if not os.path.isdir(root):
            continue
        for dirpath, _, files in os.walk(root):
            for f in files:
                if f.lower() == "hidhidecli.exe":
                    return os.path.join(dirpath, f)
    return None


class HidHide:
    def __init__(self, cli):
        self.cli = cli

    def run(self, *args):
        p = subprocess.run([self.cli, *args], capture_output=True, text=True,
                           encoding="mbcs", errors="replace",
                           creationflags=subprocess.CREATE_NO_WINDOW)
        return p.returncode, (p.stdout or "") + (p.stderr or "")

    def _quoted(self, cmd):
        _, out = self.run(cmd)
        return re.findall(r'"([^"]+)"', out)

    def hidden(self):
        return self._quoted("--dev-list")

    def apps(self):
        return self._quoted("--app-list")

    def cloak(self):
        return "--cloak-on" in self.run("--cloak-state")[1]

    def inverse(self):
        return "--inv-on" in self.run("--inv-state")[1]


def save_state(state):
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def hide_devices(hh, ids):
    """Прячет устройства. Всё, что поменяли, записывается в state.json для отката."""
    state = {"cli": hh.cli, "cloak": hh.cloak(), "inverse": hh.inverse(),
             "hidden_added": [], "app_added": None}
    save_state(state)

    exe = os.path.realpath(sys.executable)
    if exe.lower() not in (a.lower() for a in hh.apps()):
        rc, out = hh.run("--app-reg", exe)
        if rc != 0:
            raise RuntimeError(f"HidHide не принял программу в белый список: {out.strip()}")
        state["app_added"] = exe
        save_state(state)

    already = {h.lower() for h in hh.hidden()}
    failed = []
    for dev in ids:
        if dev.lower() in already:
            continue
        rc, out = hh.run("--dev-hide", dev)
        if rc == 0:
            state["hidden_added"].append(dev)
            save_state(state)
        else:
            failed.append(dev)

    if state["inverse"]:
        hh.run("--inv-off")
    if not state["cloak"]:
        hh.run("--cloak-on")
    return failed


def restore_devices(quiet=False):
    """Возвращает HidHide в состояние до запуска скрипта."""
    if not os.path.exists(STATE_PATH):
        return
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, ValueError):
        os.remove(STATE_PATH)
        return
    cli = state.get("cli") or find_hidhide_cli()
    if not cli or not os.path.exists(cli):
        return
    hh = HidHide(cli)
    for dev in state.get("hidden_added", []):
        hh.run("--dev-unhide", dev)
    if state.get("app_added"):
        hh.run("--app-unreg", state["app_added"])
    if state.get("inverse"):
        hh.run("--inv-on")
    if not state.get("cloak", True):
        hh.run("--cloak-off")
    os.remove(STATE_PATH)
    if not quiet:
        say("Контроллеры снова видны всем программам.")


# ---------------------------------------------------------------------------
# Поиск физических контроллеров в системе (для HidHide)
# ---------------------------------------------------------------------------

PS_LIST_DEVICES = r"""
$ErrorActionPreference = 'SilentlyContinue'
$list = foreach ($d in Get-PnpDevice -PresentOnly -Class XnaComposite,XboxComposite,HIDClass) {
  if ($d.Class -eq 'HIDClass' -and $d.InstanceId -notmatch '&IG_') { continue }
  $p = (Get-PnpDeviceProperty -InstanceId $d.InstanceId -KeyName DEVPKEY_Device_Parent).Data
  $g = $null
  if ($p) { $g = (Get-PnpDeviceProperty -InstanceId $p -KeyName DEVPKEY_Device_Parent).Data }
  $s = (Get-PnpDeviceProperty -InstanceId $d.InstanceId -KeyName DEVPKEY_Device_Stack).Data -join ','
  [pscustomobject]@{ id = $d.InstanceId; parent = "$p"; grand = "$g"; stack = "$s" }
}
ConvertTo-Json -Compress -InputObject @($list)
"""


def list_gamepad_groups():
    """Физические Xbox-совместимые контроллеры, сгруппированные по VID:PID.

    Возвращает {"046D:C21F": {"name": "...", "ids": [...]}}.
    Виртуальные геймпады (в т.ч. от других программ) пропускаются.
    """
    p = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                        "-Command", PS_LIST_DEVICES],
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        items = json.loads(p.stdout.strip() or "[]")
    except ValueError:
        items = []
    if isinstance(items, dict):
        items = [items]
    groups = {}
    for it in items:
        dev = it.get("id") or ""
        parents = (it.get("parent") or "") + "|" + (it.get("grand") or "")
        if "ROOT\\" in parents.upper():
            continue
        m = re.search(r"VID_([0-9A-F]{4}).*?PID_([0-9A-F]{4})", dev.upper())
        if not m:
            continue
        key = f"{m.group(1)}:{m.group(2)}"
        vendor = KNOWN_VENDORS.get(m.group(1), "Контроллер")
        g = groups.setdefault(key, {"name": f"{vendor} ({key})", "ids": [], "filtered": True})
        g["ids"].append(dev)
        # Фильтр HidHide встаёт в драйвер устройства только после перезагрузки
        # (или переподключения). Без него скрытие не работает.
        if "hidhide" not in (it.get("stack") or "").lower():
            g["filtered"] = False
    return groups


# ---------------------------------------------------------------------------
# Настройки
# ---------------------------------------------------------------------------

def default_config():
    return {"players": 2, "vibration": "all",
            "mapping": {k: list(v) for k, v in DEFAULT_MAPPING.items()},
            "keep": []}


def load_config():
    cfg = default_config()
    if not os.path.exists(CONFIG_PATH):
        save_config(cfg)
        return cfg, []
    errors = []
    cp = configparser.ConfigParser(comment_prefixes=(";", "#"),
                                   inline_comment_prefixes=(";", "#"))
    cp.optionxform = str
    try:
        cp.read(CONFIG_PATH, encoding="utf-8-sig")
    except configparser.Error as e:
        return cfg, [f"config.ini не читается ({e}); использую стандартные настройки"]

    try:
        cfg["players"] = max(1, min(4, int(cp.get("general", "players", fallback="2"))))
    except ValueError:
        errors.append("players: нужно число")
    cfg["vibration"] = cp.get("general", "vibration", fallback="all").strip().lower() or "all"

    if cp.has_section("mapping"):
        for key, value in cp.items("mapping"):
            target = key.strip().upper()
            if target not in TARGET_ORDER:
                errors.append(f"[mapping] неизвестный выход «{key}»")
                continue
            sources = []
            for raw in value.split(","):
                raw = raw.strip().upper()
                if not raw:
                    continue
                m = re.fullmatch(r"(\d)\.([A-Z]+)", raw)
                if not m or kind(m.group(2)) is None:
                    errors.append(f"{target} = …{raw}: не понял (пример: 2.A)")
                    continue
                if not compatible(target, m.group(2)):
                    errors.append(f"{target} = …{raw}: стик можно назначить только со стика")
                    continue
                sources.append(raw)
            cfg["mapping"][target] = sources

    keep = cp.get("hide", "keep", fallback="")
    cfg["keep"] = [k.strip().upper() for k in keep.split(",") if k.strip()]
    return cfg, errors


def save_config(cfg):
    lines = [
        "; Настройки PadMerge. Можно править в блокноте, а можно через меню скрипта.",
        "",
        "[general]",
        "; Сколько физических контроллеров объединяется.",
        f"players = {cfg['players']}",
        "; Вибрация из игры: all — на все контроллеры, none — выключить,",
        ";                  или номера игроков через запятую, например: 1",
        f"vibration = {cfg['vibration']}",
        "",
        "[mapping]",
        "; Слева — кнопка ВИРТУАЛЬНОГО геймпада (её видит игра).",
        "; Справа — откуда её брать: <номер игрока>.<кнопка>. Можно несколько через запятую.",
        ";   A = 2.A          кнопка A второго игрока",
        ";   A = 1.A, 2.A     кнопку A могут жать оба",
        ";   RT = 2.RB        правый курок нажимается бампером RB второго игрока",
        ";   LS = 1.RS        левый стик берётся с правого стика первого игрока",
        ";   GUIDE =          пусто — никто не нажимает",
        "; Названия: A B X Y LB RB LT RT LS RS LSB RSB UP DOWN LEFT RIGHT START BACK GUIDE",
        ";   LS/RS — стики, LT/RT — курки, LSB/RSB — нажатие стика, UP..RIGHT — крестовина.",
        "; Стик можно назначить только со стика.",
    ]
    for t in TARGET_ORDER:
        lines.append(f"{t:<6}= {', '.join(cfg['mapping'].get(t, []))}".rstrip())
    lines += [
        "",
        "[hide]",
        "; Контроллеры, которые НЕ надо прятать от игр (VID:PID через запятую).",
        "; По умолчанию прячутся все физические Xbox-совместимые контроллеры.",
        f"keep = {', '.join(cfg['keep'])}",
        "",
    ]
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))


def describe_source(src):
    p, name = src.split(".")
    return f"Игрок {p}: {name}"


def show_mapping(cfg):
    say()
    say("  Кнопка в игре             Откуда берётся")
    say("  " + "-" * 60)
    for t in TARGET_ORDER:
        srcs = cfg["mapping"].get(t, [])
        text = ", ".join(describe_source(s) for s in srcs) if srcs else "— (никто)"
        say(f"  {t:<6} {DESCRIPTIONS[t]:<20}{text}")


# ---------------------------------------------------------------------------
# Сведение нескольких контроллеров в один отчёт
# ---------------------------------------------------------------------------

class Mixer:
    def __init__(self, mapping, players):
        self.buttons, self.triggers, self.sticks = [], [], []
        for target, srcs in mapping.items():
            parsed = []
            for s in srcs:
                p, name = s.split(".")
                if 1 <= int(p) <= players:
                    parsed.append((int(p) - 1, name))
            if not parsed:
                continue
            k = kind(target)
            if k == "button":
                self.buttons.append((BUTTONS[target], parsed))
            elif k == "trigger":
                self.triggers.append((target, parsed))
            else:
                self.sticks.append((target, parsed))

    def mix(self, snaps):
        r = XUSB_REPORT()
        buttons = 0
        for bit, srcs in self.buttons:
            if any(source_button(snaps[p], n) for p, n in srcs):
                buttons |= bit
        r.wButtons = buttons
        for target, srcs in self.triggers:
            v = max(source_trigger(snaps[p], n) for p, n in srcs)
            if target == "LT":
                r.bLeftTrigger = v
            else:
                r.bRightTrigger = v
        for target, srcs in self.sticks:
            x, y = max((source_stick(snaps[p], n) for p, n in srcs),
                       key=lambda v: v[0] * v[0] + v[1] * v[1])
            if target == "LS":
                r.sThumbLX, r.sThumbLY = x, y
            else:
                r.sThumbRX, r.sThumbRY = x, y
        return r


def report_key(r):
    return (r.wButtons, r.bLeftTrigger, r.bRightTrigger,
            r.sThumbLX, r.sThumbLY, r.sThumbRX, r.sThumbRY)


def report_text(r):
    parts = [n for n, b in BUTTONS.items() if r.wButtons & b]
    if r.bLeftTrigger:
        parts.append(f"LT{r.bLeftTrigger * 100 // 255}%")
    if r.bRightTrigger:
        parts.append(f"RT{r.bRightTrigger * 100 // 255}%")
    for name, x, y in (("LS", r.sThumbLX, r.sThumbLY), ("RS", r.sThumbRX, r.sThumbRY)):
        if abs(x) > 8000 or abs(y) > 8000:
            parts.append(f"{name}({x / 32767:+.1f},{y / 32767:+.1f})")
    return " ".join(parts) or "—"


# ---------------------------------------------------------------------------
# Шаги работы
# ---------------------------------------------------------------------------

def run_installer(filename_part, what):
    for f in sorted(os.listdir(DRIVERS_DIR)):
        if filename_part.lower() in f.lower() and f.lower().endswith(".exe"):
            say(f"Запускаю установщик {what}. Пройдите его до конца (Далее → Установить)...")
            subprocess.run([os.path.join(DRIVERS_DIR, f)])
            return True
    say(f"Установщик {what} не найден в папке drivers.")
    return False


def check_vigem():
    while True:
        try:
            v = ViGEm()
            v.close()
            say("  [ок] Драйвер виртуального геймпада (ViGEmBus) работает.")
            return
        except ViGEmError as e:
            say(f"  [!!] ViGEmBus: {e}.")
            if e.code == 0xE0000001 and ask_yes("Установить ViGEmBus сейчас?"):
                run_installer("ViGEmBus", "ViGEmBus")
                continue
            say("Без ViGEmBus виртуальный геймпад создать нельзя.")
            pause_exit(1)


def check_hidhide():
    while True:
        cli = find_hidhide_cli()
        if cli:
            say("  [ок] HidHide установлен — физические контроллеры будут скрыты от игр.")
            return HidHide(cli)
        say("  [!!] HidHide не установлен. Без него игра увидит и настоящие контроллеры,")
        say("       и виртуальный — управление будет сбиваться.")
        if ask_yes("Установить HidHide сейчас?"):
            run_installer("HidHide", "HidHide")
            if not find_hidhide_cli():
                say("Если установщик попросил перезагрузку — перезагрузите ПК и запустите play.bat снова.")
            continue
        if ask_yes("Продолжить без скрытия контроллеров?", default=False):
            return None
        pause_exit(1)


def wait_controllers(xi, need):
    """Ждёт, пока подключится нужное число контроллеров."""
    flush_keys()
    shown = -1
    while True:
        n = len(xi.connected())
        if n >= need:
            return True
        if n != shown:
            say(f"  Сейчас подключено контроллеров: {n} из {need}. Включите остальные "
                f"(или нажмите Esc для выхода)...")
            shown = n
        if read_key() == "\x1b":
            return False
        time.sleep(0.1)


def identify_players(xi, count, exclude=()):
    """Просит каждого игрока нажать A и запоминает слот XInput его контроллера."""
    header("Кто есть кто")
    say("Сейчас нужно показать скрипту, какой контроллер у какого игрока.")
    if not wait_controllers(xi, count):
        return None
    slots = []
    for p in range(count):
        say(f"\n  >>> Игрок {p + 1}: нажмите кнопку A на СВОЁМ контроллере.")
        prev = {s: xi.get(s) or EMPTY for s in range(4)}
        flush_keys()
        while True:
            if read_key() == "\x1b":
                return None
            found = None
            for s in range(4):
                if s in slots or s in exclude:
                    continue
                cur = xi.get(s)
                if cur is None:
                    continue
                if cur[0] & BUTTONS["A"] and not prev[s][0] & BUTTONS["A"]:
                    found = s
                prev[s] = cur
            if found is not None:
                slots.append(found)
                say(f"      Готово: игрок {p + 1} — контроллер №{found + 1} в системе.")
                xi.vibrate(found, 30000, 30000)
                time.sleep(0.25)
                xi.vibrate(found, 0, 0)
                break
            time.sleep(0.01)
    return slots


def remap_wizard(xi, cfg, slots):
    while True:
        show_mapping(cfg)
        say()
        say("Введите кнопку виртуального геймпада, которую хотите переназначить")
        target = input("(например A, LT, LS; пусто — назад): ").strip().upper()
        if not target:
            return
        if target not in TARGET_ORDER:
            say(f"  Не знаю такой кнопки «{target}». Доступно: {' '.join(TARGET_ORDER)}")
            continue
        say()
        say(f"  Назначаем «{target}» ({DESCRIPTIONS[target]}).")
        say("  Нажмите на контроллерах всё, что должно работать как эта кнопка (можно несколько).")
        say("  Enter — сохранить,  Esc — отмена,  Backspace — сделать «никто».")
        chosen = []
        prev = [xi.get(s) or EMPTY for s in slots]
        flush_keys()
        while True:
            key = read_key()
            if key == "\r":
                cfg["mapping"][target] = chosen
                save_config(cfg)
                say(f"  Сохранено: {target} = {', '.join(chosen) or '—'}")
                break
            if key == "\x1b":
                say("  Отменено.")
                break
            if key == "\x08":
                chosen = []
                say("  Список очищен (Enter — сохранить пустым).")
            for p, s in enumerate(slots):
                cur = xi.get(s) or EMPTY
                for name in activated(prev[p], cur):
                    src = f"{p + 1}.{name}"
                    if not compatible(target, name):
                        say(f"    {describe_source(src)} — нельзя: {DESCRIPTIONS[target]} "
                            f"назначается только со стика.")
                    elif src not in chosen:
                        chosen.append(src)
                        say(f"    + {describe_source(src)}")
                prev[p] = cur
            time.sleep(0.01)


def choose_hidden(cfg, groups):
    while True:
        header("Какие контроллеры прятать от игр")
        keys = list(groups)
        for i, k in enumerate(keys, 1):
            mark = "НЕ прятать" if k in cfg["keep"] else "прятать"
            say(f"  {i}. {groups[k]['name']:<32} → {mark}")
        say()
        ans = input("Номер, чтобы переключить (пусто — назад): ").strip()
        if not ans:
            return
        if ans.isdigit() and 1 <= int(ans) <= len(keys):
            k = keys[int(ans) - 1]
            if k in cfg["keep"]:
                cfg["keep"].remove(k)
            else:
                cfg["keep"].append(k)
            save_config(cfg)


def play(xi, cfg, slots, hh, groups):
    header("Запуск")
    lock = threading.Lock()
    done = {"flag": False}
    vigem = None

    def cleanup():
        with lock:
            if done["flag"]:
                return
            done["flag"] = True
            for s in slots:
                if s is not None:
                    xi.vibrate(s, 0, 0)
            if vigem:
                vigem.close()
            restore_devices(quiet=True)

    # Закрытие окна крестиком тоже должно вернуть контроллеры.
    handler_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)

    def on_console_event(event):
        if event in (2, 5, 6):  # закрытие окна, выход из системы, выключение
            cleanup()
        return False

    handler = handler_type(on_console_event)
    ctypes.windll.kernel32.SetConsoleCtrlHandler(handler, True)

    try:
        if hh:
            not_ready = [g["name"] for k, g in groups.items()
                         if k not in cfg["keep"] and not g.get("filtered", True)]
            if not_ready:
                say("  [!!] HidHide ещё не подключился к контроллерам: " + ", ".join(not_ready))
                say("       Спрятать их от игры сейчас НЕ получится — игра увидит все контроллеры,")
                say("       и управление будет сбиваться. Обычно помогает перезагрузка ПК")
                say("       (или переподключение адаптеров контроллеров к USB).")
                if not ask_yes("Всё равно продолжить?", default=False):
                    return
            ids = [d for k, g in groups.items() if k not in cfg["keep"] for d in g["ids"]]
            if ids:
                say("Прячу физические контроллеры от игр...")
                failed = hide_devices(hh, ids)
                for d in failed:
                    say(f"  Не удалось спрятать: {d}")
            else:
                say("Прятать нечего (все контроллеры в списке «не прятать»).")

        before = set(xi.connected())
        vigem = ViGEm()
        vigem.plug()
        vslot = vigem.user_index()
        if vslot is None:
            time.sleep(1)
            new = set(xi.connected()) - before
            vslot = new.pop() if new else None
        say(f"Виртуальный геймпад создан"
            + (f" (контроллер №{vslot + 1} в системе)." if vslot is not None else "."))

        targets = cfg["vibration"]
        if targets != "none":
            wanted = None if targets == "all" else {int(x) - 1 for x in re.findall(r"\d", targets)}

            def vibrate(large, small):
                for p, s in enumerate(slots):
                    if s is not None and (wanted is None or p in wanted):
                        xi.vibrate(s, large * 257, small * 257)
            vigem.on_vibration(vibrate)

        say()
        say("  ГОТОВО! Теперь запустите игру.")
        say("  Если игра уже была запущена — перезапустите её, иначе она может")
        say("  продолжать видеть старые контроллеры.")
        say("  Не закрывайте это окно, пока играете. Q — остановить.")
        say()

        mixer = Mixer(cfg["mapping"], len(slots))
        winmm = ctypes.windll.winmm
        winmm.timeBeginPeriod(1)
        last_key = None
        last_status = 0.0
        prev_free = {}
        flush_keys()
        while True:
            snaps = []
            missing = []
            for p, s in enumerate(slots):
                st = xi.get(s) if s is not None else None
                if st is None:
                    missing.append(p)
                    snaps.append(EMPTY)
                else:
                    snaps.append(st)

            # Контроллер переподключился в другой слот — ловим по нажатию A.
            if missing:
                for s in range(4):
                    if s == vslot or s in slots:
                        continue
                    cur = xi.get(s)
                    if cur is None:
                        prev_free.pop(s, None)
                        continue
                    was = prev_free.get(s, cur)
                    prev_free[s] = cur
                    if cur[0] & BUTTONS["A"] and not was[0] & BUTTONS["A"]:
                        p = missing.pop(0)
                        slots[p] = s
                        sys.stdout.write("\r" + " " * 100 + "\r")
                        say(f"Игрок {p + 1} снова в игре (контроллер №{s + 1}).")
                        if not missing:
                            break

            report = mixer.mix(snaps)
            key = report_key(report)
            if key != last_key:
                vigem.update(report)
                last_key = key

            now = time.monotonic()
            if now - last_status > 0.1:
                last_status = now
                who = "  ".join(
                    f"И{p + 1}:{'НЕТ — нажмите на нём A' if p in missing else 'ок'}"
                    for p in range(len(slots)))
                line = f"[Q — стоп] {who} | в игру: {report_text(report)}"
                width = max(40, (os.get_terminal_size().columns if sys.stdout.isatty() else 120) - 1)
                sys.stdout.write("\r" + line[:width].ljust(width))
                sys.stdout.flush()
                k = read_key()
                if k and k.lower() in ("q", "й"):
                    break
            time.sleep(0.002)
        winmm.timeEndPeriod(1)
        say()
    finally:
        cleanup()
        ctypes.windll.kernel32.SetConsoleCtrlHandler(handler, False)
    say("Остановлено. Виртуальный геймпад удалён, контроллеры снова видны всем программам.")


def selftest():
    """Быстрая проверка без скрытия устройств: XInput + создание виртуального геймпада."""
    xi = XInput()
    say(f"XInput: подключены слоты {[s + 1 for s in xi.connected()]}")
    v = ViGEm()
    v.plug()
    say(f"ViGEm: виртуальный геймпад создан, слот {v.user_index()}")
    r = XUSB_REPORT()
    r.wButtons = BUTTONS["A"]
    v.update(r)
    time.sleep(0.3)
    v.close()
    say("ViGEm: геймпад удалён. Самопроверка пройдена.")


def is_admin():
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except OSError:
        return False


def main():
    if "--selftest" in sys.argv:
        selftest()
        return
    if not is_admin():
        say("Нужны права администратора (для HidHide). Запускайте через play.bat.")
        pause_exit(1)
    if "--restore" in sys.argv:
        restore_devices()
        if not os.path.exists(STATE_PATH):
            say("Восстанавливать нечего или уже восстановлено.")
        pause_exit(0)

    ctypes.windll.kernel32.SetConsoleTitleW("PadMerge — несколько контроллеров как один")
    header("PadMerge — несколько контроллеров как один")

    if os.path.exists(STATE_PATH):
        say("Прошлый запуск завершился некорректно — возвращаю видимость контроллеров...")
        restore_devices()

    say("Проверяю драйверы:")
    check_vigem()
    hh = check_hidhide()

    cfg, errors = load_config()
    if errors:
        say()
        say("В config.ini есть ошибки (эти строки пропущены):")
        for e in errors:
            say("  - " + e)

    xi = XInput()
    say()
    ans = input(f"Сколько контроллеров объединяем? [Enter = {cfg['players']}]: ").strip()
    if ans.isdigit() and 1 <= int(ans) <= 3:
        cfg["players"] = int(ans)
        save_config(cfg)
    elif ans:
        say(f"  Можно от 1 до 3. Оставляю {cfg['players']}.")

    slots = identify_players(xi, cfg["players"])
    if slots is None:
        pause_exit(0)

    say("\nИщу контроллеры в системе...")
    groups = list_gamepad_groups() if hh else {}

    while True:
        header("Меню")
        if hh:
            hidden = [g["name"] for k, g in groups.items() if k not in cfg["keep"]]
            say("  От игр будут спрятаны: " + (", ".join(hidden) or "ничего"))
        show_mapping(cfg)
        say()
        say("  Enter — ИГРАТЬ")
        say("  1 — переназначить кнопку (нажатием на контроллере)")
        say("  2 — открыть config.ini в блокноте (ручная правка)")
        say("  3 — сбросить назначения на стандартные")
        say("  4 — заново определить, кто какой игрок")
        if hh:
            say("  5 — выбрать, какие контроллеры прятать от игр")
        say("  0 — выход")
        choice = input("> ").strip()
        if choice == "":
            play(xi, cfg, slots, hh, groups)
            return
        if choice == "1":
            remap_wizard(xi, cfg, slots)
        elif choice == "2":
            save_config(cfg)
            say("Открываю блокнот. Сохраните файл и закройте блокнот, чтобы продолжить.")
            subprocess.run(["notepad.exe", CONFIG_PATH])
            cfg, errors = load_config()
            for e in errors:
                say("  - " + e)
        elif choice == "3":
            if ask_yes("Сбросить все назначения кнопок?", default=False):
                cfg["mapping"] = {k: list(v) for k, v in DEFAULT_MAPPING.items()}
                save_config(cfg)
        elif choice == "4":
            new = identify_players(xi, cfg["players"])
            if new:
                slots = new
        elif choice == "5" and hh:
            choose_hidden(cfg, groups)
        elif choice == "0":
            return


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        restore_devices(quiet=True)
        say("\nПрервано.")
    except SystemExit:
        raise
    except Exception as e:
        restore_devices(quiet=True)
        say(f"\nОшибка: {e}")
        pause_exit(1)
    pause_exit(0)
