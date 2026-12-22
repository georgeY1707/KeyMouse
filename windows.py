import threading
import time
from pynput import keyboard, mouse

# Настройки скорости (пикселей за тик)
SLOW_SPEED = 2       # точный режим (с правым Ctrl)
START_SPEED = 3      # начальная скорость при обычном нажатии
MAX_SPEED = 10       # максимальная скорость после разгона
ACCEL_TIME = 0.35    # за сколько секунд разгоняется с START до MAX
TICK = 0.015         # интервал обновления (~66 Гц)

# Виртуальные коды клавиш Windows (не зависят от раскладки RU/EN)
VK_RMENU = 0xA5       # AltGr (правый Alt)
VK_RCONTROL = 0xA3    # Правый Ctrl (замедление)
VK_OEM_COMMA = 0xBC   # ',' (EN) / 'б' (RU)
VK_OEM_PERIOD = 0xBE  # '.' (EN) / 'ю' (RU)
VK_LEFT, VK_UP, VK_RIGHT, VK_DOWN = 0x25, 0x26, 0x27, 0x28

VK_LEFT_CLICK = VK_OEM_COMMA
VK_RIGHT_CLICK = VK_OEM_PERIOD
ARROW_VKS = {VK_LEFT, VK_UP, VK_RIGHT, VK_DOWN}

# Сообщения клавиатуры Windows
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105

mouse_ctrl = mouse.Controller()

alt_gr_pressed = False
slow_mode = False
pressed_arrows = set()
move_start_time = None
left_btn_down = False
right_btn_down = False
stop_event = threading.Event()
listener_ref = None


def move_loop():
    global move_start_time
    while not stop_event.is_set():
        if alt_gr_pressed and pressed_arrows:
            if move_start_time is None:
                move_start_time = time.monotonic()

            if slow_mode:
                speed = SLOW_SPEED
            else:
                elapsed = time.monotonic() - move_start_time
                progress = min(elapsed / ACCEL_TIME, 1.0)
                speed = START_SPEED + (MAX_SPEED - START_SPEED) * progress

            step = max(1, round(speed))
            dx = (step if VK_RIGHT in pressed_arrows else 0) - (
                step if VK_LEFT in pressed_arrows else 0
            )
            dy = (step if VK_DOWN in pressed_arrows else 0) - (
                step if VK_UP in pressed_arrows else 0
            )
            if dx or dy:
                mouse_ctrl.move(dx, dy)
        else:
            move_start_time = None

        time.sleep(TICK)


def release_buttons():
    global left_btn_down, right_btn_down
    if left_btn_down:
        mouse_ctrl.release(mouse.Button.left)
        left_btn_down = False
    if right_btn_down:
        mouse_ctrl.release(mouse.Button.right)
        right_btn_down = False


def win32_event_filter(msg, data):
    global alt_gr_pressed, slow_mode, left_btn_down, right_btn_down

    is_down = msg in (WM_KEYDOWN, WM_SYSKEYDOWN)
    is_up = msg in (WM_KEYUP, WM_SYSKEYUP)
    if not (is_down or is_up):
        return True

    vk = data.vkCode

    if vk == VK_RMENU:
        if is_down:
            alt_gr_pressed = True
        elif is_up:
            alt_gr_pressed = False
            slow_mode = False
            pressed_arrows.clear()
            release_buttons()
        listener_ref.suppress_event()
        return False

    if alt_gr_pressed:
        if vk == VK_RCONTROL:
            slow_mode = is_down
            listener_ref.suppress_event()
            return False

        if vk in ARROW_VKS:
            if is_down:
                pressed_arrows.add(vk)
            elif is_up:
                pressed_arrows.discard(vk)
            listener_ref.suppress_event()
            return False

        if vk == VK_LEFT_CLICK:
            if is_down and not left_btn_down:
                mouse_ctrl.press(mouse.Button.left)
                left_btn_down = True
            elif is_up and left_btn_down:
                mouse_ctrl.release(mouse.Button.left)
                left_btn_down = False
            listener_ref.suppress_event()
            return False

        if vk == VK_RIGHT_CLICK:
            if is_down and not right_btn_down:
                mouse_ctrl.press(mouse.Button.right)
                right_btn_down = True
            elif is_up and right_btn_down:
                mouse_ctrl.release(mouse.Button.right)
                right_btn_down = False
            listener_ref.suppress_event()
            return False

    return True


def main():
    global listener_ref
    t = threading.Thread(target=move_loop, daemon=True)
    t.start()

    print("Запущено (Windows).")
    print("AltGr + стрелки        = движение (с плавным разгоном)")
    print("AltGr + RCtrl + стрел  = медленное прицеливание")
    print("AltGr + , / б          = ЛКМ")
    print("AltGr + . / ю          = ПКМ")
    print("Выход: Ctrl+C в терминале.")

    try:
        with keyboard.Listener(win32_event_filter=win32_event_filter) as listener:
            listener_ref = listener
            listener.join()
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        release_buttons()
        print("\nОстановлено.")


if __name__ == "__main__":
    main()