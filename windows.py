import ctypes
from ctypes import wintypes
import json
import os
import queue
import threading
import time
import customtkinter as ctk
from PIL import Image, ImageDraw
import pystray

ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("blue")

CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
TRANS_COLOR = "#010203"  # ключевой цвет для прозрачных углов на Windows

DEFAULT_CONFIG = {
    "bindings": {
        "mod": 0xA5,          # AltGr (правый Alt)
        "slow": 0xA3,         # Правый Ctrl
        "scroll_mod": 0xA1,   # Правый Shift (режим колёсика)
        "up": 0x26,           # ↑
        "down": 0x28,         # ↓
        "left": 0x25,         # ←
        "right": 0x27,        # →
        "left_click": 0xBC,   # , / б
        "right_click": 0xBE,  # . / ю
    },
    "slow_speed": 2,
    "start_speed": 3,
    "max_speed": 10,
    "accel_time": 0.35,
    "scroll_speed": 4,        # 1..10
}

ACTION_LABELS = [
    ("mod", "Активатор (зажать)"),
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

VK_NAMES = {
    0x08: "Backspace", 0x09: "Tab", 0x0D: "Enter", 0x10: "Shift",
    0x11: "Ctrl", 0x12: "Alt", 0x13: "Pause", 0x14: "CapsLock",
    0x1B: "Esc", 0x20: "Space", 0x21: "PageUp", 0x22: "PageDown",
    0x23: "End", 0x24: "Home", 0x25: "← Left", 0x26: "↑ Up",
    0x27: "→ Right", 0x28: "↓ Down", 0x2D: "Insert", 0x2E: "Delete",
    0x5B: "LWin", 0x5C: "RWin", 0x5D: "Menu",
    0xA0: "LShift", 0xA1: "RShift", 0xA2: "LCtrl", 0xA3: "RCtrl",
    0xA4: "LAlt", 0xA5: "AltGr",
    0xBA: "; / ж", 0xBB: "= / +", 0xBC: ", / б", 0xBD: "- / _",
    0xBE: ". / ю", 0xBF: "/ / .", 0xC0: "` / ё", 0xDB: "[ / х",
    0xDC: "\\ / \\", 0xDD: "] / ъ", 0xDE: "' / э",
}

# --- Win32 API (с явными типами под 64-bit) ---
user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

LRESULT = ctypes.c_ssize_t
HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)

user32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
user32.CallNextHookEx.restype = LRESULT
user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
user32.SetWindowsHookExW.restype = wintypes.HHOOK
user32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
user32.UnhookWindowsHookEx.restype = wintypes.BOOL
user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.PostThreadMessageW.restype = wintypes.BOOL
user32.mouse_event.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_size_t]
user32.SystemParametersInfoW.argtypes = [wintypes.UINT, wintypes.UINT, ctypes.c_void_p, wintypes.UINT]
user32.SystemParametersInfoW.restype = wintypes.BOOL
kernel32.GetCurrentThreadId.restype = wintypes.DWORD

WH_KEYBOARD_LL = 13
WM_KEYDOWN, WM_KEYUP = 0x0100, 0x0101
WM_SYSKEYDOWN, WM_SYSKEYUP = 0x0104, 0x0105
WM_QUIT = 0x0012
SPI_GETWORKAREA = 0x0030
LLKHF_EXTENDED = 0x01

VK_ESCAPE = 0x1B
VK_LCONTROL = 0xA2
VK_RMENU = 0xA5
SC_ALTGR_FAKE_LCTRL = 0x21D  # 541: служебный LCtrl, который Windows шлёт перед AltGr

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP = 0x0002, 0x0004
MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP = 0x0008, 0x0010
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
WHEEL_DELTA = 120

TICK = 0.015
LCTRL_CAPTURE_WAIT = 0.08  # сек ожидания парного AltGr для нестандартных драйверов


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


def vk_to_name(vk: int) -> str:
    if vk in VK_NAMES:
        return VK_NAMES[vk]
    if 0x30 <= vk <= 0x39 or 0x41 <= vk <= 0x5A:
        return chr(vk)
    if 0x70 <= vk <= 0x87:
        return f"F{vk - 0x6F}"
    if 0x60 <= vk <= 0x69:
        return f"Num {vk - 0x60}"
    return f"VK 0x{vk:02X}"


def load_config():
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                saved = json.load(f)
            if isinstance(saved.get("bindings"), dict):
                cfg["bindings"].update(saved["bindings"])
            for k in ("slow_speed", "start_speed", "max_speed", "accel_time", "scroll_speed"):
                if k in saved:
                    cfg[k] = saved[k]
        except Exception:
            pass
    return cfg


def save_config(cfg):
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)


def create_tray_icon(active: bool = True) -> Image.Image:
    size = 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    outline = "#2cc985" if active else "#7a7a7a"
    draw.rounded_rectangle([14, 8, 50, 56], radius=16, outline=outline, width=4)
    draw.line([32, 16, 32, 28], fill=outline, width=4)
    return img


class KeyMousePopup:
    def __init__(self):
        self.root = ctk.CTk()
        self.root.title("KeyMouse")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.configure(fg_color=TRANS_COLOR)
        self.root.wm_attributes("-transparentcolor", TRANS_COLOR)

        self.is_visible = True
        self._drag_x = 0
        self._drag_y = 0

        self.config = load_config()
        self.ui_queue = queue.Queue()

        # Состояния
        self.enabled = True
        self.capturing_action = None
        self._capture_lock = threading.Lock()
        self._pending_lctrl = None
        self._fake_lctrl_suppressed = False
        self._flash_job = None
        self._flash_action = None

        self.mod_pressed = False
        self.slow_mode = False
        self.scroll_mode = False
        self.pressed_arrows = set()
        self.move_start_time = None
        self.left_btn_down = False
        self.right_btn_down = False
        self.stop_event = threading.Event()
        self.key_buttons = {}

        # Хук (держим ссылку на callback, чтобы GC не удалил)
        self.hook_handle = None
        self.hook_thread_id = None
        self.kb_proc_cb = HOOKPROC(self.keyboard_proc)

        self.build_ui()
        self.position_near_tray()
        self.root.after(50, self.position_near_tray)

        threading.Thread(target=self.move_loop, daemon=True).start()
        threading.Thread(target=self.hook_loop, daemon=True).start()

        self.tray_icon = None
        self.start_tray()
        self.root.after(40, self.poll_queue)

    def position_near_tray(self):
        super(ctk.CTk, self.root).geometry("")
        self.root.update_idletasks()

        w = self.card.winfo_reqwidth()
        h = self.card.winfo_reqheight()

        rect = wintypes.RECT()
        if user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(rect), 0):
            left, top, right, bottom = rect.left, rect.top, rect.right, rect.bottom
        else:
            left, top = 0, 0
            right = self.root.winfo_screenwidth()
            bottom = self.root.winfo_screenheight() - 48

        x = max(left + 8, right - w - 12)
        y = max(top + 8, bottom - h - 12)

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
            corner_radius=14,
            fg_color="#181f1e",
            bg_color=TRANS_COLOR,
            border_width=1,
            border_color="#2a3533",
        )
        self.card.pack(fill="both", expand=True)

        # Шапка (за неё можно перетягивать окно)
        header = ctk.CTkFrame(self.card, fg_color="transparent")
        header.pack(fill="x", padx=14, pady=(12, 8))

        title = ctk.CTkLabel(
            header,
            text="KeyMouse",
            font=ctk.CTkFont(family="Segoe UI", size=15, weight="bold"),
            text_color="#e8f1ef",
            cursor="fleur",
        )
        title.pack(side="left")

        for w in (header, title):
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
        ).pack(side="right")

        self.enabled_switch = ctk.CTkSwitch(
            header,
            text="",
            width=40,
            progress_color="#2cc985",
            button_color="#e8f1ef",
            command=self.toggle_enabled,
        )
        self.enabled_switch.select()
        self.enabled_switch.pack(side="right", padx=(0, 6))

        # Секция клавиш
        keys_frame = ctk.CTkFrame(self.card, corner_radius=10, fg_color="#131918")
        keys_frame.pack(fill="x", padx=12, pady=(0, 10))

        for action, label in ACTION_LABELS:
            row = ctk.CTkFrame(keys_frame, fg_color="transparent")
            row.pack(fill="x", padx=10, pady=3)

            ctk.CTkLabel(
                row,
                text=label,
                font=ctk.CTkFont(family="Segoe UI", size=12),
                text_color="#c6d3d0",
            ).pack(side="left")

            btn = ctk.CTkButton(
                row,
                text=vk_to_name(self.config["bindings"][action]),
                width=112,
                height=26,
                corner_radius=7,
                font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
                fg_color="#232d2b",
                hover_color="#30403d",
                text_color="#e8f1ef",
                command=lambda a=action: self.start_capture(a),
            )
            btn.pack(side="right")
            self.key_buttons[action] = btn

        # Секция скорости
        speed_frame = ctk.CTkFrame(self.card, corner_radius=10, fg_color="#131918")
        speed_frame.pack(fill="x", padx=12, pady=(0, 10))

        slow_val = max(1, min(8, int(self.config["slow_speed"])))
        self.slow_label = ctk.CTkLabel(
            speed_frame,
            text=f"Медленная: {slow_val} пикс",
            font=ctk.CTkFont(family="Segoe UI", size=11),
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
            font=ctk.CTkFont(family="Segoe UI", size=11),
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

        scroll_val = max(1, min(10, int(self.config.get("scroll_speed", 4))))
        self.scroll_label = ctk.CTkLabel(
            speed_frame,
            text=f"Скорость скролла: {scroll_val}",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color="#9fb0ac",
        )
        self.scroll_label.pack(anchor="w", padx=12)
        self.scroll_slider = ctk.CTkSlider(
            speed_frame,
            from_=1,
            to=10,
            number_of_steps=9,
            progress_color="#2cc985",
            button_color="#e8f1ef",
            command=self.on_speed_change,
        )
        self.scroll_slider.set(scroll_val)
        self.scroll_slider.pack(fill="x", padx=12, pady=(2, 10))

        # Подвал
        footer = ctk.CTkFrame(self.card, fg_color="transparent")
        footer.pack(fill="x", padx=12, pady=(0, 12))

        self.hint_label = ctk.CTkLabel(
            footer,
            text="Кликни по кнопке для смены",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color="#7d8f8b",
        )
        self.hint_label.pack(side="left")

        ctk.CTkButton(
            footer,
            text="Сброс",
            width=60,
            height=26,
            corner_radius=6,
            font=ctk.CTkFont(family="Segoe UI", size=11),
            fg_color="#232d2b",
            hover_color="#30403d",
            command=self.reset_defaults,
        ).pack(side="right")

    def set_hint(self, text, color="#7d8f8b"):
        self.hint_label.configure(text=text, text_color=color)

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
        # Если ждали, не придёт ли следом за LCtrl парный AltGr — время вышло, фиксируем LCtrl
        pending_action = None
        with self._capture_lock:
            if self._pending_lctrl is not None:
                act, started_at = self._pending_lctrl
                if time.monotonic() - started_at >= LCTRL_CAPTURE_WAIT:
                    self._pending_lctrl = None
                    self.capturing_action = None
                    pending_action = act
        if pending_action is not None:
            self.finish_capture(pending_action, VK_LCONTROL)

        while not self.ui_queue.empty():
            kind, data = self.ui_queue.get_nowait()
            if kind == "captured":
                action, vk = data
                self.finish_capture(action, vk)
            elif kind == "hook_error":
                self.set_hint(data, "#e57373")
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

    def toggle_enabled(self):
        self.enabled = bool(self.enabled_switch.get())
        if not self.enabled:
            self.mod_pressed = False
            self.slow_mode = False
            self.scroll_mode = False
            self.pressed_arrows.clear()
            self.release_buttons()
            self.set_hint("Поставлено на паузу")
        else:
            self.set_hint("Активно", "#2cc985")
        if self.tray_icon:
            self.tray_icon.icon = create_tray_icon(self.enabled)

    def start_capture(self, action):
        self.clear_flash()
        with self._capture_lock:
            self._pending_lctrl = None
            if self.capturing_action:
                old = self.capturing_action
                self.key_buttons[old].configure(
                    text=vk_to_name(self.config["bindings"][old]),
                    fg_color="#232d2b",
                )
            self.capturing_action = action

        self.mod_pressed = False
        self.slow_mode = False
        self.scroll_mode = False
        self.pressed_arrows.clear()
        self.release_buttons()

        self.key_buttons[action].configure(text="Нажми...", fg_color="#2cc985")
        self.set_hint("Esc — отмена")

    def finish_capture(self, action, vk):
        if vk is None:
            self.set_hint("Отменено")
            self.key_buttons[action].configure(
                text=vk_to_name(self.config["bindings"][action]),
                fg_color="#232d2b",
            )
            return

        # Запрещаем назначать одну и ту же клавишу на разные действия
        conflict_action = next(
            (
                other
                for other, other_vk in self.config["bindings"].items()
                if other != action and other_vk == vk
            ),
            None,
        )
        if conflict_action is not None:
            conflict_name = SHORT_LABELS.get(conflict_action, conflict_action)
            self.set_hint(f"Занято: «{conflict_name}»", "#e57373")
            self.key_buttons[action].configure(
                text=vk_to_name(self.config["bindings"][action]),
                fg_color="#232d2b",
            )
            self.flash_button(conflict_action)
            return

        self.config["bindings"][action] = vk
        save_config(self.config)
        self.set_hint(f"Сохранено: {vk_to_name(vk)}", "#2cc985")
        self.key_buttons[action].configure(
            text=vk_to_name(vk),
            fg_color="#232d2b",
        )

    def reset_defaults(self):
        self.clear_flash()
        with self._capture_lock:
            self._pending_lctrl = None
            self.capturing_action = None

        self.config = json.loads(json.dumps(DEFAULT_CONFIG))
        save_config(self.config)
        for action, btn in self.key_buttons.items():
            btn.configure(text=vk_to_name(self.config["bindings"][action]), fg_color="#232d2b")
        self.slow_slider.set(self.config["slow_speed"])
        self.max_slider.set(self.config["max_speed"])
        self.scroll_slider.set(self.config["scroll_speed"])
        self.on_speed_change()
        self.set_hint("Сброшено по умолчанию")

    def release_buttons(self):
        if self.left_btn_down:
            user32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
            self.left_btn_down = False
        if self.right_btn_down:
            user32.mouse_event(MOUSEEVENTF_RIGHTUP, 0, 0, 0, 0)
            self.right_btn_down = False

    def move_loop(self):
        last_scroll_time = 0.0
        while not self.stop_event.is_set():
            if self.enabled and not self.capturing_action and self.mod_pressed and self.pressed_arrows:
                if self.scroll_mode:
                    # Сбрасываем разгон курсора, чтобы после отпускания скролла он не рванул
                    self.move_start_time = None
                    now = time.monotonic()

                    scroll_spd = max(1, int(self.config.get("scroll_speed", 4)))
                    interval = 0.35 if self.slow_mode else max(0.03, 0.45 / scroll_spd)
                    delta = 40 if self.slow_mode else WHEEL_DELTA

                    if now - last_scroll_time >= interval:
                        vy = (delta if "up" in self.pressed_arrows else 0) - (
                            delta if "down" in self.pressed_arrows else 0
                        )
                        vx = (delta if "right" in self.pressed_arrows else 0) - (
                            delta if "left" in self.pressed_arrows else 0
                        )
                        if vy:
                            user32.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, vy & 0xFFFFFFFF, 0)
                        if vx:
                            user32.mouse_event(MOUSEEVENTF_HWHEEL, 0, 0, vx & 0xFFFFFFFF, 0)
                        last_scroll_time = now
                else:
                    last_scroll_time = 0.0
                    if self.move_start_time is None:
                        self.move_start_time = time.monotonic()
                    if self.slow_mode:
                        speed = self.config["slow_speed"]
                    else:
                        elapsed = time.monotonic() - self.move_start_time
                        progress = min(elapsed / max(0.05, self.config["accel_time"]), 1.0)
                        start_s = self.config["start_speed"]
                        max_s = self.config["max_speed"]
                        speed = start_s + (max_s - start_s) * progress

                    step = max(1, round(speed))
                    dx = (step if "right" in self.pressed_arrows else 0) - (
                        step if "left" in self.pressed_arrows else 0
                    )
                    dy = (step if "down" in self.pressed_arrows else 0) - (
                        step if "up" in self.pressed_arrows else 0
                    )
                    if dx or dy:
                        user32.mouse_event(MOUSEEVENTF_MOVE, dx & 0xFFFFFFFF, dy & 0xFFFFFFFF, 0, 0)
            else:
                self.move_start_time = None
                last_scroll_time = 0.0
            time.sleep(TICK)

    def keyboard_proc(self, nCode, wParam, lParam):
        if nCode >= 0:
            is_down = wParam in (WM_KEYDOWN, WM_SYSKEYDOWN)
            is_up = wParam in (WM_KEYUP, WM_SYSKEYUP)
            if is_down or is_up:
                kb = ctypes.cast(lParam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                vk = kb.vkCode
                # Служебный LCtrl, который Windows генерирует в паре с AltGr
                is_fake_lctrl = (
                    vk == VK_LCONTROL
                    and (kb.scanCode == SC_ALTGR_FAKE_LCTRL or (kb.flags & LLKHF_EXTENDED) != 0)
                )

                with self._capture_lock:
                    if self.capturing_action:
                        if is_down:
                            if is_fake_lctrl:
                                return 1

                            if vk == VK_LCONTROL:
                                if self._pending_lctrl is None:
                                    self._pending_lctrl = (self.capturing_action, time.monotonic())
                                return 1

                            action = self.capturing_action
                            if self._pending_lctrl is not None:
                                action = self._pending_lctrl[0]
                                self._pending_lctrl = None

                            new_vk = None if vk == VK_ESCAPE else vk
                            self.capturing_action = None
                            self.ui_queue.put(("captured", (action, new_vk)))
                        return 1

                if self.enabled:
                    b = self.config["bindings"]

                    # Глушим фейковый LCtrl от AltGr, чтобы он не попадал в браузер и не залипал
                    if is_fake_lctrl:
                        if is_down and (
                            b["mod"] == VK_RMENU
                            or (self.mod_pressed and VK_RMENU in b.values())
                        ):
                            self._fake_lctrl_suppressed = True
                            return 1
                        if is_up and self._fake_lctrl_suppressed:
                            self._fake_lctrl_suppressed = False
                            return 1

                    if vk == b["mod"]:
                        if is_down:
                            self.mod_pressed = True
                        elif is_up:
                            self.mod_pressed = False
                            self.slow_mode = False
                            self.scroll_mode = False
                            self.pressed_arrows.clear()
                            self.release_buttons()
                        return 1

                    if self.mod_pressed:
                        if vk == b["slow"]:
                            self.slow_mode = is_down
                            return 1
                        if vk == b["scroll_mod"]:
                            self.scroll_mode = is_down
                            return 1
                        for d in ("up", "down", "left", "right"):
                            if vk == b[d]:
                                if is_down:
                                    self.pressed_arrows.add(d)
                                elif is_up:
                                    self.pressed_arrows.discard(d)
                                return 1
                        if vk == b["left_click"]:
                            if is_down and not self.left_btn_down:
                                user32.mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
                                self.left_btn_down = True
                            elif is_up and self.left_btn_down:
                                user32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
                                self.left_btn_down = False
                            return 1
                        if vk == b["right_click"]:
                            if is_down and not self.right_btn_down:
                                user32.mouse_event(MOUSEEVENTF_RIGHTDOWN, 0, 0, 0, 0)
                                self.right_btn_down = True
                            elif is_up and self.right_btn_down:
                                user32.mouse_event(MOUSEEVENTF_RIGHTUP, 0, 0, 0, 0)
                                self.right_btn_down = False
                            return 1

        return user32.CallNextHookEx(self.hook_handle, nCode, wParam, lParam)

    def hook_loop(self):
        self.hook_thread_id = kernel32.GetCurrentThreadId()
        self.hook_handle = user32.SetWindowsHookExW(WH_KEYBOARD_LL, self.kb_proc_cb, None, 0)
        if not self.hook_handle:
            self.ui_queue.put(("hook_error", "Ошибка хука клавиатуры"))
            return

        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

        if self.hook_handle:
            user32.UnhookWindowsHookEx(self.hook_handle)
            self.hook_handle = None

    def hide_window(self):
        self.root.withdraw()
        self.is_visible = False

    def show_window(self):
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
        self.stop_event.set()
        self.release_buttons()
        if self.hook_thread_id:
            user32.PostThreadMessageW(self.hook_thread_id, WM_QUIT, 0, 0)
        if self.tray_icon:
            self.tray_icon.stop()
        self.root.destroy()

    def start_tray(self):
        menu = pystray.Menu(
            pystray.MenuItem("Показать / скрыть", self.toggle_window, default=True),
            pystray.MenuItem("Выход", self.quit_app),
        )
        self.tray_icon = pystray.Icon(
            "KeyMouse",
            create_tray_icon(True),
            "KeyMouse",
            menu,
        )
        threading.Thread(target=self.tray_icon.run, daemon=True).start()

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    KeyMousePopup().run()