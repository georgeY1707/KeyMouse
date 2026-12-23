import getpass
import json
import os
import queue
import selectors
import shlex
import shutil
import subprocess
import sys
import threading
import time

# Принудительно используем AppIndicator на Linux до импорта pystray,
# чтобы не откатываться на сломанный в Wayland/GNOME бэкенд _xorg.py
os.environ.setdefault("PYSTRAY_BACKEND", "appindicator")

import customtkinter as ctk
from evdev import InputDevice, UInput, ecodes, list_devices
from PIL import Image, ImageDraw
import pystray

APP_DIR = (
    os.path.dirname(sys.executable)
    if getattr(sys, "frozen", False)
    else os.path.dirname(os.path.abspath(__file__))
)
if getattr(sys, "frozen", False) and sys.platform.startswith("linux"):
    _cfg_base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    CONFIG_PATH = os.path.join(_cfg_base, "keymouse", "config_linux.json")
else:
    CONFIG_PATH = os.path.join(APP_DIR, "config_linux.json")

IS_WAYLAND = (
        os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland"
        or bool(os.environ.get("WAYLAND_DISPLAY"))
)

# Для XWayland/GNOME с дробным скейлингом задаём явный масштаб, если переменные окружения пусты
if not os.environ.get("GDK_DPI_SCALE") and not os.environ.get("GDK_SCALE"):
    _default_scale = 1.25 if IS_WAYLAND else 1.0
    ctk.set_window_scaling(_default_scale)
    ctk.set_widget_scaling(_default_scale)

ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("blue")

VIRTUAL_PREFIX = "KeyMouse Virtual"
VIRTUAL_KBD_NAME = f"{VIRTUAL_PREFIX} Keyboard"
VIRTUAL_MOUSE_NAME = f"{VIRTUAL_PREFIX} Mouse"

DEFAULT_CONFIG = {
    "bindings": {
        "mod": ecodes.KEY_RIGHTALT,          # AltGr (правый Alt)
        "slow": ecodes.KEY_RIGHTCTRL,        # Правый Ctrl
        "scroll_mod": ecodes.KEY_RIGHTSHIFT, # Правый Shift (режим колёсика)
        "up": ecodes.KEY_UP,                 # ↑
        "down": ecodes.KEY_DOWN,             # ↓
        "left": ecodes.KEY_LEFT,             # ←
        "right": ecodes.KEY_RIGHT,           # →
        "left_click": ecodes.KEY_COMMA,      # , / б
        "right_click": ecodes.KEY_DOT,       # . / ю
    },
    "toggle_mod": True,                      # True = вкл/выкл по нажатию, False = удержание
    "slow_speed": 2,
    "start_speed": 3,
    "max_speed": 10,
    "accel_time": 0.35,
    "scroll_speed": 4,                       # 1..30
}

ACTION_LABELS = [
    ("mod", "Активатор"),
    ("slow", "Замедление"),
    ("scroll_mod", "Режим скролла"),
    ("up", "Вверх"),
    ("down", "Вниз"),
    ("left", "Влево"),
    ("right", "Вправо"),
    ("left_click", "ЛКМ"),
    ("right_click", "ПКМ"),
]

SHORT_LABELS = {
    "mod": "Активатор",
    "slow": "Замедление",
    "scroll_mod": "Скролл",
    "up": "Вверх",
    "down": "Вниз",
    "left": "Влево",
    "right": "Вправо",
    "left_click": "ЛКМ",
    "right_click": "ПКМ",
}

KEY_NAMES = {
    ecodes.KEY_BACKSPACE: "Backspace",
    ecodes.KEY_TAB: "Tab",
    ecodes.KEY_ENTER: "Enter",
    ecodes.KEY_PAUSE: "Pause",
    ecodes.KEY_CAPSLOCK: "CapsLock",
    ecodes.KEY_ESC: "Esc",
    ecodes.KEY_SPACE: "Space",
    ecodes.KEY_PAGEUP: "PageUp",
    ecodes.KEY_PAGEDOWN: "PageDown",
    ecodes.KEY_END: "End",
    ecodes.KEY_HOME: "Home",
    ecodes.KEY_LEFT: "← Left",
    ecodes.KEY_UP: "↑ Up",
    ecodes.KEY_RIGHT: "→ Right",
    ecodes.KEY_DOWN: "↓ Down",
    ecodes.KEY_INSERT: "Insert",
    ecodes.KEY_DELETE: "Delete",
    ecodes.KEY_LEFTMETA: "LSuper",
    ecodes.KEY_RIGHTMETA: "RSuper",
    ecodes.KEY_COMPOSE: "Menu",
    ecodes.KEY_LEFTSHIFT: "LShift",
    ecodes.KEY_RIGHTSHIFT: "RShift",
    ecodes.KEY_LEFTCTRL: "LCtrl",
    ecodes.KEY_RIGHTCTRL: "RCtrl",
    ecodes.KEY_LEFTALT: "LAlt",
    ecodes.KEY_RIGHTALT: "AltGr",
    ecodes.KEY_SEMICOLON: "; / ж",
    ecodes.KEY_EQUAL: "= / +",
    ecodes.KEY_COMMA: ", / б",
    ecodes.KEY_MINUS: "- / _",
    ecodes.KEY_DOT: ". / ю",
    ecodes.KEY_SLASH: "/ / .",
    ecodes.KEY_GRAVE: "` / ё",
    ecodes.KEY_LEFTBRACE: "[ / х",
    ecodes.KEY_BACKSLASH: "\\ / \\",
    ecodes.KEY_RIGHTBRACE: "] / ъ",
    ecodes.KEY_APOSTROPHE: "' / э",
}

WHEEL_DELTA = 120
TICK = 0.008          # ~125 Гц для мелких плавных шагов без рывков
BASE_TICK = 0.015     # базовый интервал, к которому привязаны слайдеры скорости
MAX_DT = 0.025        # защита от прыжка курсора после микрофриза
RESCAN_INTERVAL = 2.0
SELECT_TIMEOUT = 0.05 # таймаут проверки потерянных KEY_UP (watchdog)
DIAG_SCALE = 0.70710678


def code_to_name(code: int) -> str:
    if code in KEY_NAMES:
        return KEY_NAMES[code]
    raw = ecodes.KEY.get(code)
    if isinstance(raw, (list, tuple)):
        raw = raw[0] if raw else None
    if isinstance(raw, str):
        name = raw.removeprefix("KEY_")
        if name.startswith("KP"):
            return f"Num {name[2:]}"
        return name if len(name) <= 3 else name.title()
    return f"KEY {code}"


def load_config():
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                saved = json.load(f)
            if isinstance(saved.get("bindings"), dict):
                for action, val in saved["bindings"].items():
                    if action in cfg["bindings"]:
                        cfg["bindings"][action] = int(val)
            for k in ("slow_speed", "start_speed", "max_speed", "accel_time", "scroll_speed"):
                if k in saved:
                    cfg[k] = saved[k]
            if "toggle_mod" in saved:
                cfg["toggle_mod"] = bool(saved["toggle_mod"])
        except Exception:
            pass
    return cfg


def save_config(cfg):
    cfg_dir = os.path.dirname(CONFIG_PATH)
    if cfg_dir:
        os.makedirs(cfg_dir, exist_ok=True)
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)


def create_tray_icon(active: bool = False, size: int = 64) -> Image.Image:
    s = size / 64.0
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    box = [round(14 * s), round(8 * s), round(50 * s), round(56 * s)]
    radius = round(16 * s)
    wheel = [round(32 * s), round(16 * s), round(32 * s), round(28 * s)]
    if active:
        outline = "#2cc985"
        draw.rounded_rectangle(
            box, radius=radius, fill="#194d37", outline=outline, width=max(1, round(4 * s))
        )
        draw.line(wheel, fill=outline, width=max(1, round(5 * s)))
    else:
        outline = "#8fb3ab"
        draw.rounded_rectangle(
            box, radius=radius, outline=outline, width=max(1, round(4 * s))
        )
        draw.line(wheel, fill=outline, width=max(1, round(4 * s)))
    return img


def is_keyboard_device(dev: InputDevice) -> bool:
    if dev.name.startswith(VIRTUAL_PREFIX):
        return False
    caps = dev.capabilities()
    keys = set(caps.get(ecodes.EV_KEY, []))
    if not {ecodes.KEY_A, ecodes.KEY_SPACE, ecodes.KEY_ENTER}.issubset(keys):
        return False
    rels = set(caps.get(ecodes.EV_REL, []))
    if {ecodes.REL_X, ecodes.REL_Y}.issubset(rels):
        return False
    return True


def _tray_backend_available() -> bool:
    if not IS_WAYLAND:
        return True
    try:
        import gi

        gi.require_version("AyatanaAppIndicator3", "0.1")
        return True
    except Exception:
        try:
            import gi

            gi.require_version("AppIndicator3", "0.1")
            return True
        except Exception:
            return False


class KeyMousePopup:
    def __init__(self):
        self.root = ctk.CTk()
        self.root.title("KeyMouse")
        self._win_icon = None
        try:
            from PIL import ImageTk

            self._win_icon = ImageTk.PhotoImage(create_tray_icon(True, size=256))
            self.root.iconphoto(True, self._win_icon)
        except Exception:
            pass

        self.root.minsize(340, 560)
        if IS_WAYLAND:
            self.root.resizable(False, False)
            self.root.protocol("WM_DELETE_WINDOW", self.hide_window)
        else:
            self.root.overrideredirect(True)
            self.root.attributes("-topmost", True)
        self.root.configure(fg_color="#181f1e")

        self.is_visible = True
        self._drag_x = 0
        self._drag_y = 0

        self.config = load_config()
        self.ui_queue = queue.Queue()

        # Состояния
        self.enabled = True
        self._closing = False
        self.capturing_action = None
        self._capture_lock = threading.Lock()
        self._mouse_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._flash_job = None
        self._flash_action = None

        self.mod_pressed = False
        self._mod_key_held = False
        self.slow_mode = False
        self.scroll_mode = False
        self.pressed_arrows = set()
        self.move_start_time = None
        self.left_btn_down = False
        self.right_btn_down = False
        self.stop_event = threading.Event()
        self.key_buttons = {}
        self.tray_icon = None

        self.virt_mouse = None
        self.virt_kbd = None
        self.has_hi_res = hasattr(ecodes, "REL_WHEEL_HI_RES") and hasattr(
            ecodes, "REL_HWHEEL_HI_RES"
        )

        self.build_ui()
        if not IS_WAYLAND:
            self.position_near_tray()
            self.root.after(50, self.position_near_tray)

        self.input_thread = threading.Thread(target=self.input_loop, daemon=True)
        self.move_thread = threading.Thread(target=self.move_loop, daemon=True)
        self.input_thread.start()
        self.move_thread.start()

        self.start_tray()
        self.root.after(40, self.poll_queue)

    def position_near_tray(self):
        if IS_WAYLAND:
            return
        super(ctk.CTk, self.root).geometry("")
        self.root.update_idletasks()
        w = self.card.winfo_reqwidth()
        h = self.card.winfo_reqheight()
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        x = max(8, sw - w - 12)
        y = max(8, sh - h - 56)
        super(ctk.CTk, self.root).geometry(f"{w}x{h}+{x}+{y}")

    def start_drag(self, event):
        self._drag_x = event.x_root - self.root.winfo_x()
        self._drag_y = event.y_root - self.root.winfo_y()

    def do_drag(self, event):
        x = event.x_root - self._drag_x
        y = event.y_root - self._drag_y
        super(ctk.CTk, self.root).geometry(f"+{x}+{y}")

    def build_ui(self):
        self.card = ctk.CTkFrame(
            self.root,
            corner_radius=0,
            fg_color="#181f1e",
            border_width=0 if IS_WAYLAND else 1,
            border_color="#2a3533",
        )
        self.card.pack(fill="both", expand=True)

        header = ctk.CTkFrame(self.card, fg_color="transparent")
        header.pack(fill="x", padx=14, pady=(10, 8))

        if not IS_WAYLAND:
            title = ctk.CTkLabel(
                header,
                text="KeyMouse",
                font=ctk.CTkFont(size=15, weight="bold"),
                text_color="#e8f1ef",
                cursor="fleur",
            )
            title.pack(side="left", padx=(0, 10))
            title.bind("<ButtonPress-1>", self.start_drag)
            title.bind("<B1-Motion>", self.do_drag)

        self.mode_badge = ctk.CTkLabel(
            header,
            text="○ Ожидание",
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color="#7d8f8b",
            cursor="arrow" if IS_WAYLAND else "fleur",
        )
        self.mode_badge.pack(side="left", padx=(0, 16))

        if not IS_WAYLAND:
            for w in (header, self.mode_badge):
                w.bind("<ButtonPress-1>", self.start_drag)
                w.bind("<B1-Motion>", self.do_drag)

            ctk.CTkButton(
                header,
                text="✕",
                width=26,
                height=26,
                corner_radius=8,
                fg_color="transparent",
                hover_color="#2b3634",
                text_color="#9fb0ac",
                command=self.hide_window,
            ).pack(side="right", padx=(6, 0))

        self.power_switch = ctk.CTkSwitch(
            header,
            text="",
            width=40,
            progress_color="#2cc985",
            button_color="#e8f1ef",
            command=self.on_power_switch,
        )
        self.power_switch.select()
        self.power_switch.pack(side="right")

        keys_frame = ctk.CTkFrame(self.card, corner_radius=10, fg_color="#131918")
        keys_frame.pack(fill="x", padx=12, pady=(0, 10))

        for action, label in ACTION_LABELS:
            row = ctk.CTkFrame(keys_frame, fg_color="transparent")
            row.pack(fill="x", padx=10, pady=3)

            ctk.CTkLabel(
                row,
                text=label,
                font=ctk.CTkFont(size=12),
                text_color="#c6d3d0",
            ).pack(side="left", padx=(0, 16))

            btn = ctk.CTkButton(
                row,
                text=code_to_name(self.config["bindings"][action]),
                width=116,
                height=26,
                corner_radius=7,
                font=ctk.CTkFont(size=11, weight="bold"),
                fg_color="#232d2b",
                hover_color="#30403d",
                text_color="#e8f1ef",
                command=lambda a=action: self.start_capture(a),
            )
            btn.pack(side="right")
            self.key_buttons[action] = btn

        toggle_row = ctk.CTkFrame(keys_frame, fg_color="transparent")
        toggle_row.pack(fill="x", padx=10, pady=(6, 8))

        ctk.CTkLabel(
            toggle_row,
            text="Нажатие (вкл/выкл)",
            font=ctk.CTkFont(size=11),
            text_color="#9fb0ac",
        ).pack(side="left")

        self.toggle_mod_switch = ctk.CTkSwitch(
            toggle_row,
            text="",
            width=36,
            switch_width=34,
            switch_height=18,
            progress_color="#2cc985",
            button_color="#e8f1ef",
            command=self.on_toggle_mod_change,
        )
        if self.config.get("toggle_mod", True):
            self.toggle_mod_switch.select()
        else:
            self.toggle_mod_switch.deselect()
        self.toggle_mod_switch.pack(side="right")

        speed_frame = ctk.CTkFrame(self.card, corner_radius=10, fg_color="#131918")
        speed_frame.pack(fill="x", padx=12, pady=(0, 10))

        slow_val = max(1, min(8, int(self.config["slow_speed"])))
        self.slow_label = ctk.CTkLabel(
            speed_frame,
            text=f"Медленная: {slow_val} пикс",
            font=ctk.CTkFont(size=11),
            text_color="#9fb0ac",
        )
        self.slow_label.pack(anchor="w", padx=12, pady=(8, 0))
        self.slow_slider = ctk.CTkSlider(
            speed_frame,
            from_=1,
            to=8,
            number_of_steps=7,
            progress_color="#2cc985",
            button_color="#e8f1ef",
            command=self.on_speed_change,
        )
        self.slow_slider.set(slow_val)
        self.slow_slider.pack(fill="x", padx=12, pady=(2, 6))

        max_val = max(4, min(24, int(self.config["max_speed"])))
        self.max_label = ctk.CTkLabel(
            speed_frame,
            text=f"Максимальная: {max_val} пикс",
            font=ctk.CTkFont(size=11),
            text_color="#9fb0ac",
        )
        self.max_label.pack(anchor="w", padx=12)
        self.max_slider = ctk.CTkSlider(
            speed_frame,
            from_=4,
            to=24,
            number_of_steps=20,
            progress_color="#2cc985",
            button_color="#e8f1ef",
            command=self.on_speed_change,
        )
        self.max_slider.set(max_val)
        self.max_slider.pack(fill="x", padx=12, pady=(2, 6))

        scroll_val = max(1, min(30, int(self.config.get("scroll_speed", 4))))
        self.scroll_label = ctk.CTkLabel(
            speed_frame,
            text=f"Скорость скролла: {scroll_val}",
            font=ctk.CTkFont(size=11),
            text_color="#9fb0ac",
        )
        self.scroll_label.pack(anchor="w", padx=12)
        self.scroll_slider = ctk.CTkSlider(
            speed_frame,
            from_=1,
            to=30,
            number_of_steps=29,
            progress_color="#2cc985",
            button_color="#e8f1ef",
            command=self.on_speed_change,
        )
        self.scroll_slider.set(scroll_val)
        self.scroll_slider.pack(fill="x", padx=12, pady=(2, 10))

        self.perm_btn = ctk.CTkButton(
            self.card,
            text="Настроить доступ",
            height=30,
            corner_radius=8,
            font=ctk.CTkFont(size=11, weight="bold"),
            fg_color="#1d5f43",
            hover_color="#2cc985",
            text_color="#e8f1ef",
            command=self.request_permissions,
        )

        footer = ctk.CTkFrame(self.card, fg_color="transparent")
        footer.pack(fill="x", padx=12, pady=(0, 12))

        self.hint_label = ctk.CTkLabel(
            footer,
            text="Кликни по кнопке для смены",
            font=ctk.CTkFont(size=11),
            text_color="#7d8f8b",
        )
        self.hint_label.pack(side="left", padx=(0, 10))

        ctk.CTkButton(
            footer,
            text="Сброс",
            width=60,
            height=26,
            corner_radius=6,
            font=ctk.CTkFont(size=11),
            fg_color="#232d2b",
            hover_color="#30403d",
            command=self.reset_defaults,
        ).pack(side="right")

        self.footer = footer
        self.update_mode_indicator()

    def reset_runtime_state(self, disable_mod: bool = False):
        with self._state_lock:
            if disable_mod:
                self.mod_pressed = False
                self._mod_key_held = False
            self.slow_mode = False
            self.scroll_mode = False
            self.pressed_arrows.clear()
            self.move_start_time = None
        self.release_buttons()

    def show_perm_button(self, show: bool):
        if show and not self.perm_btn.winfo_ismapped():
            self.perm_btn.pack(fill="x", padx=12, pady=(0, 8), before=self.footer)
            if not IS_WAYLAND:
                self.position_near_tray()
        elif not show and self.perm_btn.winfo_ismapped():
            self.perm_btn.pack_forget()
            if not IS_WAYLAND:
                self.position_near_tray()

    def request_permissions(self):
        if not shutil.which("pkexec"):
            self.set_hint("pkexec не найден в системе", "#e57373")
            return
        self.perm_btn.configure(state="disabled", text="Настройка...")
        self.set_hint("Ожидание пароля...", "#9fb0ac")

        def worker():
            user = getpass.getuser()
            q_user = shlex.quote(user)
            cmd = (
                f"usermod -aG input {q_user} && "
                "echo 'KERNEL==\"uinput\", GROUP=\"input\", MODE=\"0660\", OPTIONS+=\"static_node=uinput\"' "
                "> /etc/udev/rules.d/99-keymouse-uinput.rules && "
                "echo uinput > /etc/modules-load.d/uinput.conf && "
                "modprobe uinput && "
                "udevadm control --reload-rules && "
                "udevadm trigger --subsystem-match=misc --sysname-match=uinput && "
                "chgrp input /dev/uinput && chmod 0660 /dev/uinput && "
                f"(command -v setfacl >/dev/null 2>&1 && setfacl -m u:{q_user}:rw /dev/uinput /dev/input/event* || true)"
            )
            try:
                res = subprocess.run(
                    ["pkexec", "sh", "-c", cmd],
                    capture_output=True,
                    text=True,
                )
            except Exception as e:
                self.ui_queue.put(("perm_result", (False, str(e))))
                return

            if res.returncode == 0:
                self.ui_queue.put(("perm_result", (True, "")))
            elif res.returncode in (126, 127):
                self.ui_queue.put(("perm_result", (False, "Отменено")))
            else:
                self.ui_queue.put(("perm_result", (False, "Ошибка настройки прав")))

        threading.Thread(target=worker, daemon=True).start()

    def set_hint(self, text, color="#7d8f8b"):
        self.hint_label.configure(text=text, text_color=color)

    def update_tray_icon(self):
        if self.tray_icon:
            try:
                self.tray_icon.icon = create_tray_icon(self.mod_pressed)
            except Exception:
                pass

    def update_mode_indicator(self):
        if self.mod_pressed:
            self.mode_badge.configure(text="● Мышь ВКЛ", text_color="#2cc985")
        else:
            self.mode_badge.configure(text="○ Ожидание", text_color="#7d8f8b")
        self.update_tray_icon()

    def on_power_switch(self):
        if not self.power_switch.get():
            self.enabled = False
            with self._capture_lock:
                self.capturing_action = None
            self.reset_runtime_state(disable_mod=True)
            self.power_switch.configure(state="disabled")
            self.mode_badge.configure(text="● Выход...", text_color="#7a7a7a")
            self.set_hint("Закрытие программы...")
            self.root.after(150, self._do_quit)

    def clear_flash(self):
        if self._flash_job is not None:
            try:
                self.root.after_cancel(self._flash_job)
            except Exception:
                pass
            self._flash_job = None
        if self._flash_action and self.capturing_action != self._flash_action:
            self.key_buttons[self._flash_action].configure(fg_color="#232d2b")
        self._flash_action = None

    def flash_button(self, action):
        self.clear_flash()
        self._flash_action = action
        self.key_buttons[action].configure(fg_color="#7f3333")

        def restore():
            if self._flash_action and self.capturing_action != self._flash_action:
                self.key_buttons[self._flash_action].configure(fg_color="#232d2b")
            self._flash_action = None
            self._flash_job = None

        self._flash_job = self.root.after(1200, restore)

    def poll_queue(self):
        if self._closing:
            return
        while not self.ui_queue.empty():
            kind, data = self.ui_queue.get_nowait()
            if kind == "captured":
                action, code = data
                self.finish_capture(action, code)
            elif kind == "mode_changed":
                self.update_mode_indicator()
            elif kind == "status":
                text, color = data
                self.set_hint(text, color)
            elif kind == "need_perm":
                self.set_hint(data, "#e57373")
                self.show_perm_button(True)
            elif kind == "perm_ok":
                self.show_perm_button(False)
                self.set_hint("Клавиатура подключена", "#2cc985")
            elif kind == "perm_result":
                ok, err = data
                self.perm_btn.configure(state="normal", text="Настроить доступ")
                if ok:
                    self.show_perm_button(False)
                    self.set_hint("Права выданы, запуск...", "#2cc985")
                    if not self.input_thread.is_alive():
                        self.input_thread = threading.Thread(
                            target=self.input_loop, daemon=True
                        )
                        self.input_thread.start()
                else:
                    self.set_hint(err, "#e57373")
            elif kind == "toggle_win":
                self.hide_window() if self.is_visible else self.show_window()
            elif kind == "quit":
                self._do_quit()
                return
        self.root.after(40, self.poll_queue)

    def on_speed_change(self, _=None):
        self.config["slow_speed"] = int(round(self.slow_slider.get()))
        self.config["max_speed"] = int(round(self.max_slider.get()))
        self.config["scroll_speed"] = int(round(self.scroll_slider.get()))
        self.slow_label.configure(text=f"Медленная: {self.config['slow_speed']} пикс")
        self.max_label.configure(text=f"Максимальная: {self.config['max_speed']} пикс")
        self.scroll_label.configure(text=f"Скорость скролла: {self.config['scroll_speed']}")
        save_config(self.config)

    def on_toggle_mod_change(self):
        is_toggle = bool(self.toggle_mod_switch.get())
        self.config["toggle_mod"] = is_toggle
        save_config(self.config)

        self.reset_runtime_state(disable_mod=True)
        self.update_mode_indicator()
        self.set_hint("Режим: вкл/выкл" if is_toggle else "Режим: удержание")

    def start_capture(self, action):
        self.clear_flash()
        with self._capture_lock:
            if self.capturing_action:
                old = self.capturing_action
                self.key_buttons[old].configure(
                    text=code_to_name(self.config["bindings"][old]),
                    fg_color="#232d2b",
                )
            self.capturing_action = action

        self.reset_runtime_state(disable_mod=True)
        self.update_mode_indicator()

        self.key_buttons[action].configure(text="Нажми...", fg_color="#2cc985")
        self.set_hint("Esc — отмена")

    def finish_capture(self, action, code):
        if code is None:
            self.set_hint("Отменено")
            self.key_buttons[action].configure(
                text=code_to_name(self.config["bindings"][action]),
                fg_color="#232d2b",
            )
            return

        conflict_action = next(
            (
                other
                for other, other_code in self.config["bindings"].items()
                if other != action and other_code == code
            ),
            None,
        )
        if conflict_action is not None:
            conflict_name = SHORT_LABELS.get(conflict_action, conflict_action)
            self.set_hint(f"Занято: «{conflict_name}»", "#e57373")
            self.key_buttons[action].configure(
                text=code_to_name(self.config["bindings"][action]),
                fg_color="#232d2b",
            )
            self.flash_button(conflict_action)
            return

        self.config["bindings"][action] = code
        save_config(self.config)
        self.set_hint(f"Сохранено: {code_to_name(code)}", "#2cc985")
        self.key_buttons[action].configure(
            text=code_to_name(code),
            fg_color="#232d2b",
        )

    def reset_defaults(self):
        self.clear_flash()
        with self._capture_lock:
            self.capturing_action = None

        self.reset_runtime_state(disable_mod=True)

        self.config = json.loads(json.dumps(DEFAULT_CONFIG))
        save_config(self.config)
        for action, btn in self.key_buttons.items():
            btn.configure(text=code_to_name(self.config["bindings"][action]), fg_color="#232d2b")
        if self.config["toggle_mod"]:
            self.toggle_mod_switch.select()
        else:
            self.toggle_mod_switch.deselect()
        self.update_mode_indicator()

        self.slow_slider.set(self.config["slow_speed"])
        self.max_slider.set(self.config["max_speed"])
        self.scroll_slider.set(self.config["scroll_speed"])
        self.on_speed_change()
        self.set_hint("Сброшено по умолчанию")

    def release_buttons(self):
        with self._mouse_lock:
            if self.virt_mouse is not None:
                need_syn = False
                if self.left_btn_down:
                    self.virt_mouse.write(ecodes.EV_KEY, ecodes.BTN_LEFT, 0)
                    need_syn = True
                if self.right_btn_down:
                    self.virt_mouse.write(ecodes.EV_KEY, ecodes.BTN_RIGHT, 0)
                    need_syn = True
                if need_syn:
                    self.virt_mouse.syn()
        self.left_btn_down = False
        self.right_btn_down = False

    def _press_mouse_btn(self, btn_code: int, is_left: bool, down: bool):
        current = self.left_btn_down if is_left else self.right_btn_down
        if down == current:
            return
        with self._mouse_lock:
            if self.virt_mouse is not None:
                self.virt_mouse.write(ecodes.EV_KEY, btn_code, 1 if down else 0)
                self.virt_mouse.syn()
        if is_left:
            self.left_btn_down = down
        else:
            self.right_btn_down = down

    def _release_swallowed_key(self, code: int, b: dict, remaining_swallowed):
        if any(code in s for s in remaining_swallowed):
            return
        if code == b["mod"]:
            need_release = False
            with self._state_lock:
                self._mod_key_held = False
                if not self.config.get("toggle_mod", True):
                    self.mod_pressed = False
                    self.slow_mode = False
                    self.scroll_mode = False
                    self.pressed_arrows.clear()
                    self.move_start_time = None
                    need_release = True
            if need_release:
                self.release_buttons()
                self.ui_queue.put(("mode_changed", False))
        elif code == b["slow"]:
            with self._state_lock:
                self.slow_mode = False
        elif code == b["scroll_mod"]:
            with self._state_lock:
                self.scroll_mode = False
        elif code == b["left_click"]:
            self._press_mouse_btn(ecodes.BTN_LEFT, True, False)
        elif code == b["right_click"]:
            self._press_mouse_btn(ecodes.BTN_RIGHT, False, False)
        else:
            for d in ("up", "down", "left", "right"):
                if code == b[d]:
                    with self._state_lock:
                        self.pressed_arrows.discard(d)
                    break

    def _discover_keyboards(self, scanned_paths: set):
        found = []
        perm_error = False
        for path in list_devices():
            if path in scanned_paths:
                continue
            dev = None
            try:
                dev = InputDevice(path)
                if is_keyboard_device(dev):
                    found.append(dev)
                else:
                    dev.close()
                    scanned_paths.add(path)
            except PermissionError:
                perm_error = True
                if dev:
                    dev.close()
            except OSError:
                if dev:
                    dev.close()
        return found, perm_error

    def _grab_device(self, dev: InputDevice) -> bool:
        deadline = time.monotonic() + 0.5
        while time.monotonic() < deadline and not self.stop_event.is_set():
            try:
                if not dev.active_keys():
                    break
            except OSError:
                return False
            time.sleep(0.02)
        try:
            dev.grab()
            return True
        except OSError as e:
            print(f"[KeyMouse] Не удалось захватить {dev.path} ({dev.name}): {e}", file=sys.stderr)
            return False

    def input_loop(self):
        rel_caps = [ecodes.REL_X, ecodes.REL_Y, ecodes.REL_WHEEL, ecodes.REL_HWHEEL]
        if self.has_hi_res:
            rel_caps.extend([ecodes.REL_WHEEL_HI_RES, ecodes.REL_HWHEEL_HI_RES])

        try:
            virt_mouse = UInput(
                events={
                    ecodes.EV_KEY: [ecodes.BTN_LEFT, ecodes.BTN_RIGHT, ecodes.BTN_MIDDLE],
                    ecodes.EV_REL: rel_caps,
                },
                name=VIRTUAL_MOUSE_NAME,
            )
        except Exception as e:
            print(f"[KeyMouse] Ошибка UInput мыши: {e}", file=sys.stderr)
            self.ui_queue.put(("need_perm", "Нет прав на /dev/uinput"))
            return

        scanned_paths = set()
        candidates, perm_error = self._discover_keyboards(scanned_paths)
        if not candidates and perm_error:
            virt_mouse.close()
            self.ui_queue.put(("need_perm", "Нет прав (перезайдите в систему)"))
            return

        key_codes = set(range(1, 249))
        for dev in candidates:
            for code in dev.capabilities().get(ecodes.EV_KEY, []):
                if 0 < code < 0x100 or 0x160 <= code <= ecodes.KEY_MAX:
                    key_codes.add(code)

        try:
            virt_kbd = UInput(
                events={ecodes.EV_KEY: sorted(key_codes)},
                name=VIRTUAL_KBD_NAME,
            )
        except Exception as e:
            print(f"[KeyMouse] Ошибка UInput клавиатуры: {e}", file=sys.stderr)
            for dev in candidates:
                dev.close()
            virt_mouse.close()
            self.ui_queue.put(("status", ("Ошибка виртуальной клавиатуры", "#e57373")))
            return

        with self._mouse_lock:
            self.virt_mouse = virt_mouse
            self.virt_kbd = virt_kbd

        sel = selectors.DefaultSelector()
        devices = {}
        swallowed = {}       # path -> set[int]
        forwarded_down = {}  # path -> set[int]

        def attach_device(dev: InputDevice):
            if self._grab_device(dev):
                sel.register(dev, selectors.EVENT_READ)
                devices[dev.path] = dev
                swallowed[dev.path] = set()
                forwarded_down[dev.path] = set()
                scanned_paths.add(dev.path)
                print(f"[KeyMouse] Подключена клавиатура: {dev.path} ({dev.name})")
            else:
                dev.close()

        def disconnect_device(path: str):
            dev = devices.pop(path, None)
            if dev is not None:
                try:
                    sel.unregister(dev)
                except Exception:
                    pass
                try:
                    dev.close()
                except Exception:
                    pass
            scanned_paths.discard(path)

            dev_fwd = forwarded_down.pop(path, set())
            if dev_fwd:
                need_syn = False
                for code in dev_fwd:
                    if not any(code in s for s in forwarded_down.values()):
                        try:
                            virt_kbd.write(ecodes.EV_KEY, code, 0)
                            need_syn = True
                        except Exception:
                            pass
                if need_syn:
                    try:
                        virt_kbd.syn()
                    except Exception:
                        pass

            dev_swal = swallowed.pop(path, set())
            b_cur = self.config["bindings"]
            for code in dev_swal:
                self._release_swallowed_key(code, b_cur, swallowed.values())

        def resync_device(dev: InputDevice, path: str, reason: str):
            dev_fwd = forwarded_down.get(path)
            dev_swal = swallowed.get(path)
            if not dev_fwd and not dev_swal:
                return
            try:
                hw_down = set(dev.active_keys())
            except OSError:
                disconnect_device(path)
                return

            need_syn = False
            if dev_fwd:
                for code in list(dev_fwd):
                    if code not in hw_down:
                        dev_fwd.discard(code)
                        if not any(code in s for s in forwarded_down.values()):
                            virt_kbd.write(ecodes.EV_KEY, code, 0)
                            need_syn = True
                        print(f"[KeyMouse] {reason}: отпущен залипший KEY {code}")
            if need_syn:
                virt_kbd.syn()

            if dev_swal:
                b_cur = self.config["bindings"]
                for code in list(dev_swal):
                    if code not in hw_down:
                        dev_swal.discard(code)
                        self._release_swallowed_key(code, b_cur, swallowed.values())

        for dev in candidates:
            attach_device(dev)

        if devices:
            self.ui_queue.put(("perm_ok", None))
        else:
            self.ui_queue.put(("status", ("Клавиатура не найдена", "#e57373")))

        last_scan = time.monotonic()

        try:
            while not self.stop_event.is_set():
                now = time.monotonic()
                if now - last_scan >= RESCAN_INTERVAL:
                    last_scan = now
                    try:
                        current_entries = {
                            f"/dev/input/{n}"
                            for n in os.listdir("/dev/input")
                            if n.startswith("event")
                        }
                    except OSError:
                        current_entries = set()
                    scanned_paths &= current_entries
                    new_paths = current_entries - scanned_paths
                    for p in sorted(new_paths):
                        dev = None
                        try:
                            dev = InputDevice(p)
                            if is_keyboard_device(dev):
                                attach_device(dev)
                            else:
                                dev.close()
                                scanned_paths.add(p)
                        except (PermissionError, OSError):
                            if dev:
                                dev.close()

                ready = sel.select(timeout=SELECT_TIMEOUT)
                if not ready:
                    for path in list(devices.keys()):
                        dev = devices.get(path)
                        if dev is not None:
                            resync_device(dev, path, "watchdog")
                    continue

                for key, _ in ready:
                    dev = key.fileobj
                    path = dev.path
                    if path not in devices:
                        continue
                    try:
                        events = list(dev.read())
                    except BlockingIOError:
                        continue
                    except OSError:
                        disconnect_device(path)
                        continue

                    forwarded = False
                    b = self.config["bindings"]
                    dev_swallowed = swallowed.get(path)
                    dev_fwd = forwarded_down.get(path)
                    if dev_swallowed is None or dev_fwd is None:
                        continue

                    for ev in events:
                        if ev.type == ecodes.EV_SYN:
                            if ev.code == ecodes.SYN_REPORT:
                                if forwarded:
                                    virt_kbd.syn()
                                    forwarded = False
                            elif ev.code == ecodes.SYN_DROPPED:
                                if forwarded:
                                    virt_kbd.syn()
                                    forwarded = False
                                resync_device(dev, path, "SYN_DROPPED")
                            continue

                        if ev.type != ecodes.EV_KEY:
                            continue

                        code = ev.code
                        val = ev.value

                        with self._capture_lock:
                            if self.capturing_action:
                                if val == 1:
                                    dev_swallowed.add(code)
                                    action = self.capturing_action
                                    new_code = None if code == ecodes.KEY_ESC else code
                                    self.capturing_action = None
                                    self.ui_queue.put(("captured", (action, new_code)))
                                elif val == 0:
                                    dev_swallowed.discard(code)
                                    if code in dev_fwd:
                                        dev_fwd.discard(code)
                                        if not any(code in s for s in forwarded_down.values()):
                                            virt_kbd.write(ecodes.EV_KEY, code, 0)
                                            forwarded = True
                                continue

                        # Автоповтор в Wayland/GNOME генерирует сам композитор — не дублируем
                        if val == 2:
                            continue

                        if val == 0:
                            if code in dev_swallowed:
                                dev_swallowed.discard(code)
                                self._release_swallowed_key(code, b, swallowed.values())
                            if code in dev_fwd:
                                dev_fwd.discard(code)
                                if not any(code in s for s in forwarded_down.values()):
                                    virt_kbd.write(ecodes.EV_KEY, code, 0)
                                    forwarded = True
                            continue

                        # val == 1 (нажатие)
                        if self.enabled:
                            if code == b["mod"]:
                                dev_swallowed.add(code)
                                if self.config.get("toggle_mod", True):
                                    need_release = False
                                    notify = None
                                    with self._state_lock:
                                        if not self._mod_key_held:
                                            self._mod_key_held = True
                                            self.mod_pressed = not self.mod_pressed
                                            notify = self.mod_pressed
                                            if not self.mod_pressed:
                                                self.slow_mode = False
                                                self.scroll_mode = False
                                                self.pressed_arrows.clear()
                                                self.move_start_time = None
                                                need_release = True
                                    if need_release:
                                        self.release_buttons()
                                    if notify is not None:
                                        self.ui_queue.put(("mode_changed", notify))
                                else:
                                    notify = False
                                    with self._state_lock:
                                        if not self.mod_pressed:
                                            self.mod_pressed = True
                                            notify = True
                                        self._mod_key_held = True
                                    if notify:
                                        self.ui_queue.put(("mode_changed", True))
                                continue

                            if self.mod_pressed:
                                if code == b["slow"]:
                                    dev_swallowed.add(code)
                                    with self._state_lock:
                                        self.slow_mode = True
                                    continue
                                if code == b["scroll_mod"]:
                                    dev_swallowed.add(code)
                                    with self._state_lock:
                                        self.scroll_mode = True
                                    continue
                                matched_dir = next(
                                    (d for d in ("up", "down", "left", "right") if code == b[d]),
                                    None,
                                )
                                if matched_dir is not None:
                                    dev_swallowed.add(code)
                                    with self._state_lock:
                                        self.pressed_arrows.add(matched_dir)
                                    continue
                                if code == b["left_click"]:
                                    dev_swallowed.add(code)
                                    self._press_mouse_btn(ecodes.BTN_LEFT, True, True)
                                    continue
                                if code == b["right_click"]:
                                    dev_swallowed.add(code)
                                    self._press_mouse_btn(ecodes.BTN_RIGHT, False, True)
                                    continue

                        if code not in dev_fwd:
                            already_down = any(code in s for s in forwarded_down.values())
                            dev_fwd.add(code)
                            if not already_down:
                                virt_kbd.write(ecodes.EV_KEY, code, 1)
                                forwarded = True

                    if forwarded:
                        virt_kbd.syn()
        finally:
            still_down = set()
            for s in forwarded_down.values():
                still_down.update(s)
            for code in still_down:
                try:
                    virt_kbd.write(ecodes.EV_KEY, code, 0)
                except Exception:
                    pass
            if still_down:
                try:
                    virt_kbd.syn()
                except Exception:
                    pass
            for dev in list(devices.values()):
                try:
                    sel.unregister(dev)
                except Exception:
                    pass
                try:
                    dev.ungrab()
                except Exception:
                    pass
                try:
                    dev.close()
                except Exception:
                    pass
            sel.close()
            with self._mouse_lock:
                self.virt_kbd = None
                self.virt_mouse = None
            try:
                virt_kbd.close()
            except Exception:
                pass
            try:
                virt_mouse.close()
            except Exception:
                pass

    def move_loop(self):
        last_scroll_time = 0.0
        acc_x = 0
        acc_y = 0
        rem_x = 0.0
        rem_y = 0.0
        prev_time = time.monotonic()

        while not self.stop_event.is_set():
            now = time.monotonic()
            dt = min(MAX_DT, max(0.0, now - prev_time))
            prev_time = now

            with self._state_lock:
                active_dirs = set(self.pressed_arrows)
                mod_on = self.mod_pressed
                slow_on = self.slow_mode
                scroll_on = self.scroll_mode

            if (
                    self.enabled
                    and not self.capturing_action
                    and mod_on
                    and active_dirs
                    and self.virt_mouse is not None
            ):
                if scroll_on:
                    self.move_start_time = None
                    rem_x = 0.0
                    rem_y = 0.0

                    scroll_spd = max(1, int(self.config.get("scroll_speed", 4)))
                    if slow_on:
                        interval = 0.35
                        delta = 40
                    elif scroll_spd <= 15:
                        interval = 0.45 / scroll_spd
                        delta = WHEEL_DELTA
                    else:
                        interval = 0.03
                        delta = round(WHEEL_DELTA * (scroll_spd / 15))

                    if now - last_scroll_time >= interval:
                        vy = (delta if "up" in active_dirs else 0) - (
                            delta if "down" in active_dirs else 0
                        )
                        vx = (delta if "right" in active_dirs else 0) - (
                            delta if "left" in active_dirs else 0
                        )
                        with self._mouse_lock:
                            if self.virt_mouse is not None:
                                need_syn = False
                                if vy:
                                    if self.has_hi_res:
                                        self.virt_mouse.write(
                                            ecodes.EV_REL, ecodes.REL_WHEEL_HI_RES, vy
                                        )
                                        need_syn = True
                                    acc_y += vy
                                    ticks_y = int(acc_y / WHEEL_DELTA)
                                    if ticks_y:
                                        self.virt_mouse.write(
                                            ecodes.EV_REL, ecodes.REL_WHEEL, ticks_y
                                        )
                                        acc_y -= ticks_y * WHEEL_DELTA
                                        need_syn = True
                                if vx:
                                    if self.has_hi_res:
                                        self.virt_mouse.write(
                                            ecodes.EV_REL, ecodes.REL_HWHEEL_HI_RES, vx
                                        )
                                        need_syn = True
                                    acc_x += vx
                                    ticks_x = int(acc_x / WHEEL_DELTA)
                                    if ticks_x:
                                        self.virt_mouse.write(
                                            ecodes.EV_REL, ecodes.REL_HWHEEL, ticks_x
                                        )
                                        acc_x -= ticks_x * WHEEL_DELTA
                                        need_syn = True
                                if need_syn:
                                    self.virt_mouse.syn()

                        if last_scroll_time == 0.0 or now - last_scroll_time > interval * 2:
                            last_scroll_time = now
                        else:
                            last_scroll_time += interval
                else:
                    last_scroll_time = 0.0
                    acc_x = 0
                    acc_y = 0
                    if self.move_start_time is None:
                        self.move_start_time = now
                    if slow_on:
                        speed = self.config["slow_speed"]
                    else:
                        elapsed = min(now - self.move_start_time, 2.0)
                        progress = min(elapsed / max(0.05, self.config["accel_time"]), 1.0)
                        start_s = self.config["start_speed"]
                        max_s = self.config["max_speed"]
                        speed = start_s + (max_s - start_s) * progress

                    ix = (1 if "right" in active_dirs else 0) - (1 if "left" in active_dirs else 0)
                    iy = (1 if "down" in active_dirs else 0) - (1 if "up" in active_dirs else 0)
                    scale = DIAG_SCALE if (ix and iy) else 1.0
                    step_f = speed * (dt / BASE_TICK) * scale

                    if ix == 0:
                        rem_x = 0.0
                    else:
                        rem_x += ix * step_f
                    if iy == 0:
                        rem_y = 0.0
                    else:
                        rem_y += iy * step_f

                    dx = int(rem_x)
                    dy = int(rem_y)
                    rem_x -= dx
                    rem_y -= dy

                    if dx or dy:
                        with self._mouse_lock:
                            if self.virt_mouse is not None:
                                if dx:
                                    self.virt_mouse.write(ecodes.EV_REL, ecodes.REL_X, dx)
                                if dy:
                                    self.virt_mouse.write(ecodes.EV_REL, ecodes.REL_Y, dy)
                                self.virt_mouse.syn()
            else:
                self.move_start_time = None
                last_scroll_time = 0.0
                acc_x = 0
                acc_y = 0
                rem_x = 0.0
                rem_y = 0.0
            time.sleep(TICK)

    def hide_window(self):
        if self.tray_icon is not None:
            self.root.withdraw()
        else:
            self.root.iconify()
        self.is_visible = False

    def show_window(self):
        if not IS_WAYLAND:
            self.position_near_tray()
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()
        self.is_visible = True

    def toggle_window(self, icon=None, item=None):
        self.ui_queue.put(("toggle_win", None))

    def quit_app(self, icon=None, item=None):
        self.ui_queue.put(("quit", None))

    def _do_quit(self):
        if self._closing:
            return
        self._closing = True
        self.enabled = False
        self.reset_runtime_state(disable_mod=True)
        self.stop_event.set()
        if self.input_thread.is_alive():
            self.input_thread.join(timeout=0.5)
        if self.tray_icon:
            try:
                self.tray_icon.stop()
            except Exception:
                pass
        try:
            self.root.destroy()
        except Exception:
            pass

    def _run_tray(self):
        if not _tray_backend_available():
            print("[KeyMouse] AppIndicator не найден — работа без иконки в трее.", file=sys.stderr)
            return
        try:
            menu = pystray.Menu(
                pystray.MenuItem("Показать / скрыть", self.toggle_window, default=True),
                pystray.MenuItem("Выход", self.quit_app),
            )
            self.tray_icon = pystray.Icon(
                "KeyMouse",
                create_tray_icon(self.mod_pressed),
                "KeyMouse",
                menu,
            )
            self.tray_icon.run()
        except Exception as e:
            self.tray_icon = None
            print(f"[KeyMouse] Трей недоступен: {e}", file=sys.stderr)

    def start_tray(self):
        threading.Thread(target=self._run_tray, daemon=True).start()

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    KeyMousePopup().run()