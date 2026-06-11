import asyncio
import struct
import time
import threading
import pygame
from bleak import BleakScanner, BleakClient
import pydirectinput
import ctypes

# ==========================================
# KONFIGURACJA WINDOWS I MYSZY
# ==========================================
pydirectinput.PAUSE = 0.0  # Wyłącza sztuczne opóźnienia biblioteki
MOUSEEVENTF_WHEEL = 0x0800


def win32_scroll(clicks):
    """Natywne scrollowanie dla systemu Windows (omija blokady Minecrafta)"""
    ctypes.windll.user32.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, clicks * 120, 0)


# ==========================================
# KONFIGURACJA BLE
# ==========================================
UART_TX_CHAR_UUID = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"
UART_RX_CHAR_UUID = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"
START_STREAM_BYTES = bytearray([0x20, 0x10, 0x00, 0xD0, 0x07, 0x68, 0x00, 0x01])

# ==========================================
# WSPÓŁDZIELONA PAMIĘĆ (WĄTKI)
# ==========================================
data_lock = threading.Lock()
current_raw_channels = [0] * 6
filtered_channels = [0.0] * 6
p3_history = []
last_time = time.time()
rx_buffer = bytearray()

# Stan Menedżera Bluetooth (GUI <-> Asyncio)
ble_state = {
    'status': 'DISCONNECTED',  # DISCONNECTED, SCANNING, SCANNED, CONNECTING, CONNECTED
    'devices': [],
    'target_device': None,
    'command': None  # SCAN, CONNECT, DISCONNECT
}

# Stan Tablicy Rozdzielczej (Dashboardu Minecraft)
mc_dashboard = {
    'ruch': 'STOI',
    'kamera': 'STOP',
    'akcja_lewa': 'BRAK',
    'akcja_prawa': 'BRAK',
    'kucanie': 'NIE',
    'ekwipunek': 'ZAMKNIĘTY',
    'hotbar': 'BRAK'
}


def notification_handler(sender, data):
    global rx_buffer, last_time, current_raw_channels, filtered_channels
    rx_buffer.extend(data)

    while len(rx_buffer) >= 20:
        header_idx = rx_buffer.find(b'\x22\x00')
        if header_idx == -1:
            rx_buffer.clear()
            break
        if header_idx > 0:
            del rx_buffer[:header_idx]

        if len(rx_buffer) >= 20:
            frame = rx_buffer[:20]
            del rx_buffer[:20]
            payload = frame[2:]

            try:
                values = struct.unpack('<hhhhhhhhh', payload[:18])
                with data_lock:
                    for i in range(6):
                        current_raw_channels[i] = values[i]
                        if filtered_channels[i] == 0.0:
                            filtered_channels[i] = values[i]
                        else:
                            filtered_channels[i] = (filtered_channels[i] * 0.85) + (values[i] * 0.15)
            except struct.error:
                pass


async def ble_task():
    global ble_state
    active_client = None

    while True:
        if ble_state['command'] == 'SCAN':
            ble_state['status'] = 'SCANNING'
            ble_state['command'] = None
            try:
                found = await BleakScanner.discover(timeout=5.0)
                # Filtrujemy, żeby pokazać tylko urządzenia posiadające nazwę
                ble_state['devices'] = [d for d in found if d.name is not None]
                ble_state['status'] = 'SCANNED'
            except Exception as e:
                print("Błąd skanowania:", e)
                ble_state['status'] = 'DISCONNECTED'

        elif ble_state['command'] == 'CONNECT' and ble_state['target_device']:
            ble_state['status'] = 'CONNECTING'
            ble_state['command'] = None
            try:
                active_client = BleakClient(ble_state['target_device'])
                await active_client.connect()
                ble_state['status'] = 'CONNECTED'

                await active_client.start_notify(UART_TX_CHAR_UUID, notification_handler)
                for _ in range(3):
                    await active_client.write_gatt_char(UART_RX_CHAR_UUID, START_STREAM_BYTES, response=False)
                    await asyncio.sleep(0.1)

                # Pętla podtrzymująca połączenie
                while ble_state['command'] != 'DISCONNECT':
                    if not active_client.is_connected:
                        break
                    await asyncio.sleep(0.5)

            except Exception as e:
                print("Błąd połączenia:", e)
            finally:
                if active_client and active_client.is_connected:
                    try:
                        await active_client.stop_notify(UART_TX_CHAR_UUID)
                        await active_client.disconnect()
                    except:
                        pass
                ble_state['status'] = 'DISCONNECTED'
                ble_state['command'] = None
                ble_state['target_device'] = None

        elif ble_state['command'] == 'DISCONNECT':
            ble_state['command'] = None  # Obsłużone wyżej

        await asyncio.sleep(0.1)


def start_ble_thread():
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    loop.run_until_complete(ble_task())


# ==========================================
# GŁÓWNA APLIKACJA PYGAME
# ==========================================
def main_gui():
    global current_raw_channels, filtered_channels
    pygame.init()
    pygame.font.init()

    screen = pygame.display.set_mode((1200, 800))
    pygame.display.set_caption("Tracker Kapsla - Minecraft Controller")
    clock = pygame.time.Clock()

    font_small = pygame.font.SysFont('Consolas', 14, bold=True)
    font_mid = pygame.font.SysFont('Consolas', 18, bold=True)
    font_large = pygame.font.SysFont('Consolas', 24, bold=True)

    history_len = 300
    charts_history = [[0] * history_len for _ in range(6)]

    graph_meta = [
        ("P1: Żyroskop Pitch (Czerwony)", (255, 50, 50)),
        ("P2: Żyroskop Roll (Jasnoniebieski)", (50, 200, 255)),
        ("P3: Żyroskop Yaw (Żółty) [Kamera]", (255, 255, 50)),
        ("P4: Akcel. Boki (Szary) [Hotbar, PPM]", (150, 150, 150)),
        ("P5: Akcel. Przód-Tył (Granat) [W, E, LPM]", (50, 50, 200)),
        ("P6: Akcel. Góra-Dół (Fiolet) [Shift]", (200, 50, 200))
    ]

    # Predefiniowane prostokąty przycisków dla poprawnego klikania w GUI
    btn_reset = pygame.Rect(30, 30, 160, 40)
    btn_scan = pygame.Rect(30, 80, 250, 40)
    btn_disc = pygame.Rect(400, 30, 150, 35)

    running = True

    # Zmienne dla trybu Minecraft
    minecraft_mode = False
    hold_timers = {'w': 0, 'e_hold': 0, 'sprint': 0, 'hotbar': 0}
    active_keys = set()
    action_cooldowns = {'e': 0}

    shake_start = {'left': 0, 'right': 0}
    shake_last = {'left': 0, 'right': 0}
    is_mouse_down = {'left': False, 'right': False}

    is_e_down = False
    e_release_time = 0
    is_shift_down = False
    shift_last_valid_time = 0
    is_ctrl_down = False

    hotbar_last_trigger = 0
    hotbar_scrolling = False
    last_raw_channels = [0] * 6  # Poprawka: Przeniesione przed pętlę while, by nie resetować delt co klatkę

    device_rects = []  # Do klikania w listę urządzeń

    def press_key(key):
        if key not in active_keys:
            pydirectinput.keyDown(key)
            active_keys.add(key)

    def release_key(key):
        if key in active_keys:
            pydirectinput.keyUp(key)
            active_keys.remove(key)

    while running:
        clock.tick(60)
        screen.fill((15, 15, 15))
        now_game = time.time()

        # ==========================================
        # OBSŁUGA ZDARZEŃ
        # ==========================================
        for event in pygame.event.get():
            if event.type == pygame.QUIT:
                running = False

            elif event.type == pygame.MOUSEBUTTONDOWN:
                if event.button == 1:
                    pos = event.pos
                    # Obsługa przycisków BLE przy użyciu dokładnych obiektów Rect
                    if ble_state['status'] in ['DISCONNECTED', 'SCANNED']:
                        if btn_scan.collidepoint(pos):
                            ble_state['command'] = 'SCAN'

                    if ble_state['status'] == 'CONNECTED':
                        if btn_disc.collidepoint(pos):
                            ble_state['command'] = 'DISCONNECT'
                            minecraft_mode = False
                        elif btn_reset.collidepoint(pos):
                            # Obsługa kliknięcia przycisku resetu
                            with data_lock:
                                current_raw_channels = [0] * 6
                                filtered_channels = [0.0] * 6

                    # Kliknięcie w urządzenie na liście
                    if ble_state['status'] == 'SCANNED':
                        for rect, dev in device_rects:
                            if rect.collidepoint(pos):
                                ble_state['target_device'] = dev
                                ble_state['command'] = 'CONNECT'

            elif event.type == pygame.KEYDOWN:
                if event.key == pygame.K_r and ble_state['status'] == 'CONNECTED':
                    minecraft_mode = not minecraft_mode
                    if not minecraft_mode:
                        # Awaryjne czyszczenie przycisków
                        for k in list(active_keys): release_key(k)
                        if is_mouse_down['left']: pydirectinput.mouseUp(button='left'); is_mouse_down['left'] = False
                        if is_mouse_down['right']: pydirectinput.mouseUp(button='right'); is_mouse_down['right'] = False
                        if is_ctrl_down: pydirectinput.keyUp('ctrl'); is_ctrl_down = False

        # ==========================================
        # LOGIKA DANYCH I MINECRAFTA
        # ==========================================
        with data_lock:
            # Rejestracja wykresów
            if ble_state['status'] == 'CONNECTED':
                for i in range(6):
                    charts_history[i].append(current_raw_channels[i])
                    if len(charts_history[i]) > history_len:
                        charts_history[i].pop(0)

                if minecraft_mode:
                    raw_4 = current_raw_channels[3]
                    raw_5 = current_raw_channels[4]
                    raw_3 = current_raw_channels[2]

                    filt_4 = filtered_channels[3]
                    filt_5 = filtered_channels[4]
                    filt_6 = filtered_channels[5]

                    delta_4 = abs(raw_4 - last_raw_channels[3])
                    delta_5 = abs(raw_5 - last_raw_channels[4])
                    last_raw_channels = list(current_raw_channels)

                    if is_e_down and now_game >= e_release_time:
                        pydirectinput.keyUp('e');
                        is_e_down = False

                    is_moving = ('w' in active_keys)

                    # --- 1. RUCH DO PRZODU (W) I SPRINT ---
                    if filt_5 > 1800:
                        if hold_timers['w'] == 0:
                            hold_timers['w'] = now_game
                        elif now_game - hold_timers['w'] > 0.2:
                            press_key('w')
                            if hold_timers['sprint'] == 0:
                                hold_timers['sprint'] = now_game
                            elif now_game - hold_timers['sprint'] >= 4.0:
                                if not is_ctrl_down: pydirectinput.keyDown('ctrl'); is_ctrl_down = True
                    else:
                        hold_timers['w'] = 0;
                        hold_timers['sprint'] = 0
                        release_key('w')
                        if is_ctrl_down: pydirectinput.keyUp('ctrl'); is_ctrl_down = False

                    # --- 2. EKWIPUNEK (E) ---
                    if filt_5 < -1800:
                        if hold_timers['e_hold'] == 0:
                            hold_timers['e_hold'] = now_game
                        elif now_game - hold_timers['e_hold'] >= 2.0:
                            if now_game - action_cooldowns['e'] > 5.0:
                                pydirectinput.keyDown('e')
                                is_e_down = True;
                                e_release_time = now_game + 0.1;
                                action_cooldowns['e'] = now_game
                    else:
                        hold_timers['e_hold'] = 0

                        # --- 3. PRZEWIJANIE HOTBARU ---
                    if filt_4 > 1800:
                        if hold_timers['hotbar'] == 0:
                            hold_timers['hotbar'] = now_game;
                            hotbar_scrolling = False
                        else:
                            elapsed_hotbar = now_game - hold_timers['hotbar']
                            if not hotbar_scrolling and elapsed_hotbar >= 2.0:
                                win32_scroll(-1)
                                hotbar_last_trigger = now_game;
                                hotbar_scrolling = True
                            elif hotbar_scrolling and (now_game - hotbar_last_trigger >= 1.0):
                                win32_scroll(-1)
                                hotbar_last_trigger = now_game
                    else:
                        hold_timers['hotbar'] = 0;
                        hotbar_scrolling = False

                    # --- 4. SHIFT (Kucanie) ---
                    if filt_6 < -1000:
                        shift_last_valid_time = now_game
                        if not is_shift_down: pydirectinput.keyDown('shift'); is_shift_down = True
                    else:
                        if is_shift_down and (now_game - shift_last_valid_time > 0.4):
                            pydirectinput.keyUp('shift');
                            is_shift_down = False

                    # --- 5. AKCJE IMPULSOWE (Bicie / Budowanie) ---
                    SPIKE_THRESHOLD = 2800

                    if not is_moving:
                        if delta_5 > SPIKE_THRESHOLD:
                            if shake_start['left'] == 0: shake_start['left'] = now_game
                            shake_last['left'] = now_game

                        if delta_4 > SPIKE_THRESHOLD:
                            if shake_start['right'] == 0: shake_start['right'] = now_game
                            shake_last['right'] = now_game

                        if now_game - shake_last['left'] < 0.4:
                            if now_game - shake_start['left'] >= 0.3:
                                if not is_mouse_down['left']: pydirectinput.mouseDown(button='left'); is_mouse_down[
                                    'left'] = True
                        else:
                            shake_start['left'] = 0
                            if is_mouse_down['left']: pydirectinput.mouseUp(button='left'); is_mouse_down[
                                'left'] = False

                        if now_game - shake_last['right'] < 0.4:
                            if now_game - shake_start['right'] >= 0.3:
                                if not is_mouse_down['right']: pydirectinput.mouseDown(button='right'); is_mouse_down[
                                    'right'] = True
                        else:
                            shake_start['right'] = 0
                            if is_mouse_down['right']: pydirectinput.mouseUp(button='right'); is_mouse_down[
                                'right'] = False
                    else:
                        shake_start['left'] = 0;
                        shake_start['right'] = 0
                        if is_mouse_down['left']: pydirectinput.mouseUp(button='left'); is_mouse_down['left'] = False
                        if is_mouse_down['right']: pydirectinput.mouseUp(button='right'); is_mouse_down['right'] = False

                    # --- 6. KAMERA (Filtr Głosowania) ---
                    cam_deadzone = 120
                    cam_dx = 0

                    if raw_3 > cam_deadzone:
                        cam_state = "LEWO"
                    elif raw_3 < -cam_deadzone:
                        cam_state = "PRAWO"
                    else:
                        cam_state = "STOP"

                    p3_history.append(cam_state)
                    if len(p3_history) > 8: p3_history.pop(0)

                    confirmed_cam_state = "STOP"
                    if len(p3_history) == 8:
                        counts = {"LEWO": p3_history.count("LEWO"), "PRAWO": p3_history.count("PRAWO"),
                                  "STOP": p3_history.count("STOP")}
                        winner = max(counts, key=counts.get)
                        if counts[winner] >= 5: confirmed_cam_state = winner

                    if confirmed_cam_state != "STOP":
                        cam_dx = int(raw_3 / 300)
                        if cam_dx != 0:
                            if is_shift_down:
                                pydirectinput.move(0, cam_dx)  # Shift: Góra/Dół
                            else:
                                pydirectinput.move(-cam_dx, 0)  # Normal: Lewo/Prawo

                    # ==========================================
                    # AKTUALIZACJA DASHBOARDU (Teksty UI)
                    # ==========================================
                    mc_dashboard['ruch'] = "STOI"
                    if is_moving:
                        if is_ctrl_down:
                            mc_dashboard['ruch'] = "SPRINT (BIEG)"
                        elif hold_timers['sprint'] > 0:
                            mc_dashboard[
                                'ruch'] = f"IDZIE (Sprint za: {max(0, 4.0 - (now_game - hold_timers['sprint'])):.1f}s)"

                    mc_dashboard['kamera'] = "STOP"
                    if cam_dx != 0 and confirmed_cam_state != "STOP":
                        if is_shift_down:
                            mc_dashboard['kamera'] = "W DÓŁ" if cam_dx > 0 else "W GÓRĘ"
                        else:
                            mc_dashboard['kamera'] = "W LEWO" if cam_dx > 0 else "W PRAWO"

                    mc_dashboard['akcja_lewa'] = "BRAK"
                    if is_mouse_down['left']:
                        mc_dashboard['akcja_lewa'] = "NISZCZENIE BLOKU (LPM)"
                    elif shake_start['left'] > 0:
                        mc_dashboard['akcja_lewa'] = f"Rozgrzewka... ({now_game - shake_start['left']:.1f}s)"

                    mc_dashboard['akcja_prawa'] = "BRAK"
                    if is_mouse_down['right']:
                        mc_dashboard['akcja_prawa'] = "BUDOWANIE / INTERAKCJA (PPM)"
                    elif shake_start['right'] > 0:
                        mc_dashboard['akcja_prawa'] = f"Rozgrzewka... ({now_game - shake_start['right']:.1f}s)"

                    mc_dashboard['kucanie'] = "Kuca (SHIFT)" if is_shift_down else "NIE"

                    mc_dashboard['ekwipunek'] = "ZAMKNIĘTY"
                    if is_e_down:
                        mc_dashboard['ekwipunek'] = "OTWIERANIE..."
                    elif hold_timers['e_hold'] > 0:
                        mc_dashboard['ekwipunek'] = f"Wychylono ({now_game - hold_timers['e_hold']:.1f}s / 2.0s)"
                    elif now_game - action_cooldowns['e'] < 5.0:
                        mc_dashboard['ekwipunek'] = f"Cooldown ({5.0 - (now_game - action_cooldowns['e']):.1f}s)"

                    mc_dashboard['hotbar'] = "BRAK"
                    if hotbar_scrolling:
                        mc_dashboard['hotbar'] = "PRZEWIJANIE W TOKU"
                    elif hold_timers['hotbar'] > 0:
                        mc_dashboard['hotbar'] = f"Wychylono ({now_game - hold_timers['hotbar']:.1f}s / 2.0s)"

        # ==========================================
        # RENDEROWANIE LEWEGO PANELU (GUI)
        # ==========================================
        # Pionowa linia podziału
        pygame.draw.line(screen, (50, 50, 50), (600, 0), (600, 800), 2)

        status = ble_state['status']

        if status != 'CONNECTED':
            # --- WIDOK WYSZUKIWANIA BLUETOOTH ---
            title_text = font_large.render("Menedżer Bluetooth", True, (255, 255, 255))
            screen.blit(title_text, (30, 30))

            pygame.draw.rect(screen, (0, 120, 200), btn_scan, border_radius=5)
            screen.blit(font_mid.render("SKANUJ URZĄDZENIA", True, (255, 255, 255)), (60, 90))

            if status == 'SCANNING':
                screen.blit(font_mid.render("Szukam urządzeń BLE (5s)...", True, (255, 200, 0)), (30, 140))
            elif status == 'CONNECTING':
                screen.blit(font_mid.render("Łączenie z urządzeniem...", True, (0, 255, 0)), (30, 140))
            elif status == 'SCANNED':
                screen.blit(font_mid.render("Znalezione urządzenia (Kliknij by połączyć):", True, (200, 200, 200)),
                            (30, 140))
                device_rects.clear()
                y_offset = 180
                for dev in ble_state['devices']:
                    d_rect = pygame.Rect(30, y_offset, 500, 40)
                    device_rects.append((d_rect, dev))
                    pygame.draw.rect(screen, (40, 40, 40), d_rect, border_radius=4)
                    pygame.draw.rect(screen, (80, 80, 80), d_rect, 1, border_radius=4)
                    dev_text = font_mid.render(f"{dev.name} [{dev.address}]", True, (200, 255, 200))
                    screen.blit(dev_text, (45, y_offset + 10))
                    y_offset += 50

        else:
            # --- WIDOK DASHBOARDU MINECRAFT ---
            title_text = font_large.render("Dashboard Kontrolera Minecraft", True, (0, 255, 255))
            screen.blit(title_text, (30, 30))

            pygame.draw.rect(screen, (200, 50, 50), btn_disc, border_radius=5)
            screen.blit(font_small.render("ROZŁĄCZ", True, (255, 255, 255)), (440, 40))

            mode_color = (0, 255, 0) if minecraft_mode else (150, 150, 150)
            mode_text = font_large.render(
                f"Sterowanie Grą (Klawisz R): {'WŁĄCZONE' if minecraft_mode else 'WYŁĄCZONE'}", True, mode_color)
            screen.blit(mode_text, (30, 90))

            if minecraft_mode:
                # Wyświetlanie telemetrii na żywo!
                y_pos = 150

                def draw_status(label, value, val_color=(255, 255, 255)):
                    nonlocal y_pos
                    screen.blit(font_mid.render(label, True, (150, 150, 150)), (30, y_pos))
                    screen.blit(font_mid.render(value, True, val_color), (280, y_pos))
                    y_pos += 45

                draw_status("Ruch Postaci (Przód):", mc_dashboard['ruch'],
                            (0, 255, 0) if "IDZIE" in mc_dashboard['ruch'] or "SPRINT" in mc_dashboard['ruch'] else (
                            200, 200, 200))
                draw_status("Ruch Kamery:", mc_dashboard['kamera'],
                            (0, 255, 255) if mc_dashboard['kamera'] != "STOP" else (200, 200, 200))
                draw_status("Kucanie (Shift):", mc_dashboard['kucanie'],
                            (255, 100, 255) if "Kuca" in mc_dashboard['kucanie'] else (200, 200, 200))
                draw_status("Lewa Ręka (Kopanie):", mc_dashboard['akcja_lewa'],
                            (255, 50, 50) if mc_dashboard['akcja_lewa'] != "BRAK" else (200, 200, 200))
                draw_status("Prawa Ręka (Bloki):", mc_dashboard['akcja_prawa'],
                            (255, 150, 50) if mc_dashboard['akcja_prawa'] != "BRAK" else (200, 200, 200))
                draw_status("Ekwipunek (E):", mc_dashboard['ekwipunek'],
                            (100, 150, 255) if mc_dashboard['ekwipunek'] != "ZAMKNIĘTY" else (200, 200, 200))
                draw_status("Przewijanie Paska:", mc_dashboard['hotbar'],
                            (255, 255, 0) if mc_dashboard['hotbar'] != "BRAK" else (200, 200, 200))

        # ==========================================
        # RENDEROWANIE PRAWEGO PANELU (WYKRESY)
        # ==========================================
        chart_w, chart_h = 540, 95
        start_x = 630

        for i in range(6):
            start_y = 25 + (i * 125)
            pygame.draw.rect(screen, (22, 22, 22), (start_x, start_y, chart_w, chart_h))
            pygame.draw.rect(screen, (40, 40, 40), (start_x, start_y, chart_w, chart_h), 1)

            history = charts_history[i]
            min_v, max_v = min(history), max(history)
            spread = max_v - min_v
            if spread < 100: spread = 100; min_v -= 50

            points_2d = []
            for idx, val in enumerate(history):
                px = start_x + int((idx / (history_len - 1)) * chart_w)
                py = start_y + chart_h - int(((val - min_v) / spread) * chart_h)
                points_2d.append((px, py))

            if len(points_2d) > 1:
                pygame.draw.lines(screen, graph_meta[i][1], False, points_2d, 2)

            current_exact_value = history[-1]
            lbl_text = f"{graph_meta[i][0]} | WART: {int(current_exact_value)}"
            screen.blit(font_small.render(lbl_text, True, (230, 230, 230)), (start_x + 5, start_y - 18))

        pygame.display.flip()

    pygame.quit()


if __name__ == "__main__":
    ble_thread = threading.Thread(target=start_ble_thread, daemon=True)
    ble_thread.start()
    main_gui()