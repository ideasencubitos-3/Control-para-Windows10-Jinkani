"""
Jinkani 0.1 - versión para Windows 10
Mismos endpoints que la versión de Lubuntu, así que index.html no cambia.
Teclado, mouse y teclas multimedia se envían con pynput (SendInput de Windows).

NUEVO: gamepad virtual Xbox 360 con vgamepad (driver ViGEmBus) para el modo
gaming. Endpoint nuevo: POST /gamepad. Todo lo demás queda igual.
"""
import secrets, hmac, time
from flask import session, redirect, jsonify, render_template_string
import atexit
import io
import os
import queue
import shutil
import socket
import subprocess
import sys
import threading
import time
import tkinter as tk
import os
import webbrowser
from tkinter import ttk, PhotoImage, font

import qrcode
from flask import Flask, jsonify, request, render_template
from flask_cors import CORS
from PIL import Image, ImageTk
from pynput.keyboard import Controller as KeyboardController, Key, KeyCode
from pynput.mouse import Controller as MouseController, Button

# ---- NUEVO: gamepad virtual ----
# Si vgamepad o ViGEmBus no están instalados, el programa sigue funcionando
# (TV, retro y touchpad) y solo el modo gaming queda deshabilitado.
try:
    import vgamepad as vg
except Exception as exc:
    vg = None
    print("vgamepad no disponible:", exc)


def resource_path(rel):
    """Ruta a recursos; funciona en desarrollo y empaquetado con PyInstaller."""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, rel)


# =========================================================
# TECLADO Y MOUSE (pynput)
# =========================================================
import ctypes
from ctypes import wintypes

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_ULONG_PTR = ctypes.c_size_t


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG),
                ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", _ULONG_PTR)]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("dwExtraInfo", _ULONG_PTR)]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD),
                ("wParamH", wintypes.WORD)]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]


class _INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUT_UNION)]


_KEYEVENTF_EXTENDEDKEY = 0x0001
_KEYEVENTF_KEYUP = 0x0002
_KEYEVENTF_SCANCODE = 0x0008
_MOUSEEVENTF_MOVE = 0x0001
# Teclas que Windows marca como "extendidas" (flechas, etc.)
_VK_EXTENDIDAS = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x5B, 0x5C, 0xA3, 0xA5}


def _enviar(inp):
    _user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))


class TecladoScan:
    """Mismo uso que el KeyboardController de pynput (press/release), pero envía
    SCANCODES. Muchos juegos (Unreal con Raw Input) ignoran las teclas que solo
    traen código virtual. Las teclas multimedia siguen yendo por código virtual."""

    def _vk(self, key):
        if isinstance(key, Key):
            return key.value.vk
        return key.vk

    def _evento(self, key, soltar):
        vk = self._vk(key)
        if 0xAD <= vk <= 0xB7:  # multimedia / volumen: sin scancode
            flags = _KEYEVENTF_KEYUP if soltar else 0
            _enviar(_INPUT(type=1, ki=_KEYBDINPUT(vk, 0, flags, 0, 0)))
            return
        scan = _user32.MapVirtualKeyW(vk, 0)
        flags = _KEYEVENTF_SCANCODE
        if vk in _VK_EXTENDIDAS:
            flags |= _KEYEVENTF_EXTENDEDKEY
        if soltar:
            flags |= _KEYEVENTF_KEYUP
        _enviar(_INPUT(type=1, ki=_KEYBDINPUT(0, scan, flags, 0, 0)))

    def press(self, key):
        self._evento(key, False)

    def release(self, key):
        self._evento(key, True)


def mover_mouse_relativo(dx, dy):
    """Movimiento relativo real (como un mouse físico). pynput mouse.move usa
    SetCursorPos, que los juegos con Raw Input no ven."""
    if dx or dy:
        _enviar(_INPUT(type=0, mi=_MOUSEINPUT(int(dx), int(dy), 0, _MOUSEEVENTF_MOVE, 0, 0)))


keyboard = TecladoScan()   # antes: KeyboardController()
mouse = MouseController()

SPECIAL_MAP = {
    "enter": Key.enter,
    "shift": Key.shift,
    "space": Key.space,
    "backspace": Key.backspace,
    "up": Key.up,
    "down": Key.down,
    "left": Key.left,
    "right": Key.right,
    "esc": Key.esc,
}

MEDIA_MAP = {
    "playpause": Key.media_play_pause,
    "next": Key.media_next,
    "prev": Key.media_previous,
    "volup": Key.media_volume_up,
    "voldown": Key.media_volume_down,
    "mute": Key.media_volume_mute,
}


def tecla_de_caracter(c):
    """Letras y números como códigos virtuales (VK), más compatibles con juegos
    y emuladores que enviar el carácter Unicode."""
    c = c.upper()
    if len(c) == 1 and c.isalnum() and c.isascii():
        return KeyCode.from_vk(ord(c))  # VK_A..VK_Z = 0x41..0x5A, VK_0..VK_9 = 0x30..0x39
    return None


def send_real_key(key):
    """Presionar y soltar una tecla."""
    try:
        keyboard.press(key)
        time.sleep(0.02)
        keyboard.release(key)
        time.sleep(0.01)
    except Exception as exc:
        print("Error al enviar tecla:", exc)


# --------------------------
# HOLD KEY + REPETIDOR
# --------------------------
# Windows no repite solo las teclas simuladas: hay que reenviar "presionar"
# mientras la tecla siga sostenida, igual que haría el teclado físico.
REPEAT_DELAY = 0.4      # espera antes de empezar a repetir
REPEAT_INTERVAL = 0.05  # intervalo entre repeticiones
NO_REPEAT = {Key.shift}

teclas_presionadas = {}  # tecla -> momento en que se presionó
teclas_lock = threading.Lock()


def hold_key(key, estado):
    try:
        with teclas_lock:
            activa = key in teclas_presionadas
            if estado == "down":
                if not activa:
                    teclas_presionadas[key] = time.time()
                    keyboard.press(key)
            else:
                if activa:
                    del teclas_presionadas[key]
                    keyboard.release(key)
    except Exception as exc:
        print("Error en hold_key:", exc)


def repetir_teclas():
    while True:
        ahora = time.time()
        with teclas_lock:
            for key, t0 in list(teclas_presionadas.items()):
                if key in NO_REPEAT:
                    continue
                if ahora - t0 >= REPEAT_DELAY:
                    try:
                        keyboard.press(key)
                    except Exception:
                        pass
        time.sleep(REPEAT_INTERVAL)


threading.Thread(target=repetir_teclas, daemon=True).start()


def soltar_todo():
    """Al cerrar el programa, suelta cualquier tecla que haya quedado presionada."""
    with teclas_lock:
        for key in list(teclas_presionadas):
            try:
                keyboard.release(key)
            except Exception:
                pass
        teclas_presionadas.clear()


atexit.register(soltar_todo)


# =========================================================
# GAMEPAD VIRTUAL XBOX 360 (vgamepad + ViGEmBus)  -- NUEVO
# =========================================================
# Se crea UNA sola vez al iniciar y se mantiene vivo mientras el programa corra;
# si el objeto se destruye, el control desaparece de joy.cpl.
pad = None
pad_lock = threading.Lock()  # Flask atiende varias peticiones a la vez

# nombre que manda el celular -> botón Xbox 360
GAMEPAD_BUTTONS = {}
if vg is not None:
    _B = vg.XUSB_BUTTON
    GAMEPAD_BUTTONS = {
        "a": _B.XUSB_GAMEPAD_A,
        "b": _B.XUSB_GAMEPAD_B,
        "x": _B.XUSB_GAMEPAD_X,
        "y": _B.XUSB_GAMEPAD_Y,
        "lb": _B.XUSB_GAMEPAD_LEFT_SHOULDER,
        "rb": _B.XUSB_GAMEPAD_RIGHT_SHOULDER,
        "start": _B.XUSB_GAMEPAD_START,
        "back": _B.XUSB_GAMEPAD_BACK,
        "guide": _B.XUSB_GAMEPAD_GUIDE,
        "l3": _B.XUSB_GAMEPAD_LEFT_THUMB,
        "r3": _B.XUSB_GAMEPAD_RIGHT_THUMB,
        "dpad_up": _B.XUSB_GAMEPAD_DPAD_UP,
        "dpad_down": _B.XUSB_GAMEPAD_DPAD_DOWN,
        "dpad_left": _B.XUSB_GAMEPAD_DPAD_LEFT,
        "dpad_right": _B.XUSB_GAMEPAD_DPAD_RIGHT,
    }


def crear_gamepad():
    """Crea el control virtual. Devuelve True si quedó listo."""
    global pad
    if pad is not None:
        return True
    if vg is None:
        return False
    try:
        pad = vg.VX360Gamepad()
        pad.update()
        print("Gamepad virtual Xbox 360 creado")
        return True
    except Exception as exc:
        pad = None
        print("No se pudo crear el gamepad virtual (¿ViGEmBus instalado?):", exc)
        return False


def soltar_gamepad():
    """Al cerrar el programa, deja el control virtual en reposo."""
    if pad is None:
        return
    try:
        with pad_lock:
            pad.reset()
            pad.update()
    except Exception:
        pass


def _limitar(valor, minimo, maximo):
    try:
        v = float(valor)
    except (TypeError, ValueError):
        return 0.0
    return max(minimo, min(maximo, v))


crear_gamepad()
atexit.register(soltar_gamepad)


# =========================================================
# SERVIDOR FLASK - JINKANI
# =========================================================
app = Flask(
    __name__,
    static_folder=resource_path("static"),
    template_folder=resource_path("templates"),
)
# CORS(app)
# ======PIN DE SEGURIDAD============
PIN = f"{secrets.randbelow(10**6):06d}"   # 6 dígitos; esto es lo que muestras en Tkinter
app.secret_key = secrets.token_hex(32)
app.config.update(
    SESSION_COOKIE_NAME="jinkani_session",
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=60 * 60 * 12,   # 12 horas
)

_intentos = {}   # ip -> (fallos, bloqueado_hasta)

LOGIN_HTML = """
<!doctype html>
<html lang="es"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, user-scalable=no">
<title>Jinkani</title>
<style>
  body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
       background:#111;color:#eee;font-family:sans-serif}
  form{text-align:center;padding:24px}
  input{font-size:2rem;width:9ch;text-align:center;letter-spacing:.3em;padding:.4em;
        border-radius:12px;border:2px solid #444;background:#222;color:#fff}
  button{display:block;margin:20px auto 0;font-size:1.2rem;padding:.7em 2em;
         border:0;border-radius:12px;background:#2d7ef7;color:#fff}
  .err{color:#ff6b6b;margin-top:12px}
</style></head>
<body><form method="post">
  <h2>Jinkani</h2>
  <p>Escribe el PIN que aparece en la PC</p>
  <input name="pin" type="password" inputmode="numeric" pattern="[0-9]*"
         maxlength="6" autofocus autocomplete="off">
  <button type="submit">Entrar</button>
  {% if error %}<div class="err">{{ error }}</div>{% endif %}
</form></body></html>
"""


@app.before_request
def proteger():
    if request.endpoint in ("login", "static"):
        return
    if session.get("ok"):
        return
    if request.method == "GET" and request.endpoint == "home":
        return redirect("/login")
    return jsonify(error="no autorizado"), 401


@app.route("/login", methods=["GET", "POST"])
def login():
    ip = request.remote_addr
    fallos, hasta = _intentos.get(ip, (0, 0))
    if time.time() < hasta:
        espera = int(hasta - time.time()) + 1
        return render_template_string(LOGIN_HTML, error=f"Espera {espera} s"), 429

    if request.method == "POST":
        pin = request.form.get("pin", "")
        if hmac.compare_digest(pin, PIN):
            _intentos.pop(ip, None)
            session.permanent = True
            session["ok"] = True
            return redirect("/")
        fallos += 1
        bloqueo = time.time() + 30 if fallos >= 5 else 0
        _intentos[ip] = (fallos, bloqueo)
        return render_template_string(LOGIN_HTML, error="PIN incorrecto")

    return render_template_string(LOGIN_HTML, error=None)
# =====FIN PIN DE SEGURIDAD=========

@app.route("/")
def home():
    return render_template("index.html")


especiales_presionados = {}          # acción -> momento del último "hold"
especiales_lock = threading.Lock()

def vigilante_special():
    while True:
        time.sleep(0.1)
        ahora = time.time()
        with especiales_lock:
            for action, t in list(especiales_presionados.items()):
                if ahora - t > 0.4:
                    try:
                        hold_key(SPECIAL_MAP[action], "up")
                    except Exception as e:
                        print("Error soltando", action, e)
                    del especiales_presionados[action]

threading.Thread(target=vigilante_special, daemon=True).start()

@app.route("/special", methods=["POST"])
def special():
    data = request.json or {}
    action = data.get("action")
    estado = data.get("state", None)  # "hold", "down", "up" o None

    if action in SPECIAL_MAP:
        keycode = SPECIAL_MAP[action]
        if estado == "hold":
            with especiales_lock:
                if action not in especiales_presionados:
                    hold_key(keycode, "down")
                especiales_presionados[action] = time.time()
        elif estado == "up":
            with especiales_lock:
                if action in especiales_presionados:
                    del especiales_presionados[action]
            hold_key(keycode, "up")
        elif estado == "down":
            hold_key(keycode, "down")
        else:
            send_real_key(keycode)
    return "ok"  

@app.route("/key", methods=["POST"])
def key():
    data = request.json or {}
    k = data.get("key")
    estado = data.get("state", None)

    if not k:
        return "missing key", 400

    keycode = tecla_de_caracter(k)
    if keycode is not None:
        if estado in ("down", "up"):
            hold_key(keycode, estado)
        else:
            send_real_key(keycode)
    return "ok"


# --------------------------
# MOUSE
# --------------------------
mouse_queue = queue.Queue()


def mouse_worker():
    presionados = {}   # botón -> momento del último "hold"
    while True:
        try:
            item = mouse_queue.get(timeout=0.05)
        except queue.Empty:
            item = "tick"
        if item is None:
            break
        try:
            if item == "tick":
                pass
            elif isinstance(item, tuple):
                accion, btn = item
                if accion == "hold":
                    if btn not in presionados:
                        mouse.press(btn)
                    presionados[btn] = time.time()
                elif accion == "up":
                    if btn in presionados:
                        mouse.release(btn)
                        del presionados[btn]
            else:
                # click normal, igual que antes
                mouse.press(item)
                time.sleep(0.02)
                mouse.release(item)

            # Seguro: si dejan de llegar "hold", suelta el botón solo
            ahora = time.time()
            for b, t in list(presionados.items()):
                if ahora - t > 0.4:
                    mouse.release(b)
                    del presionados[b]
        except Exception as e:
            print("Error en mouse_worker:", e)


threading.Thread(target=mouse_worker, daemon=True).start()


@app.route("/moveMouse", methods=["POST"])
def move_mouse():
    data = request.json or {}
    dx = int(data.get("dx", 0))
    dy = int(data.get("dy", 0))
    mover_mouse_relativo(dx, dy)
    return "ok"


@app.route("/click", methods=["POST"])
def click():
    data = request.json or {}
    button = data.get("button")
    state = data.get("state")   # 'hold', 'up' o None

    b = Button.left if button == "left" else Button.right if button == "right" else None
    if b is None:
        return "ok"

    if state == "hold":
        mouse_queue.put(("hold", b))
    elif state == "up":
        mouse_queue.put(("up", b))
    else:
        mouse_queue.put(b)   # click normal (OK de la TV, etc.)
    return "ok"


# --------------------------
# GAMEPAD (NUEVO)
# --------------------------
# Formatos de entrada (JSON):
#   {"type": "button",  "name": "a", "state": "down" | "up" | "press"}
#   {"type": "stick",   "side": "left" | "right", "x": -1.0..1.0, "y": -1.0..1.0}
#   {"type": "trigger", "side": "left" | "right", "value": 0.0..1.0}
#   {"type": "reset"}
# "press" = presionar y soltar rápido (como un toque).
# Nombres de botón: a, b, x, y, lb, rb, start, back, guide, l3, r3,
#                   dpad_up, dpad_down, dpad_left, dpad_right
@app.route("/gamepad", methods=["POST"])
def gamepad():
    if not crear_gamepad():
        return jsonify(ok=False, msg="Gamepad virtual no disponible (ViGEmBus/vgamepad)"), 503

    data = request.json or {}
    tipo = data.get("type")

    try:
        with pad_lock:
            if tipo == "button":
                btn = GAMEPAD_BUTTONS.get(data.get("name"))
                if btn is None:
                    return "boton desconocido", 400
                estado = data.get("state", "press")
                if estado == "down":
                    pad.press_button(button=btn)
                    pad.update()
                elif estado == "up":
                    pad.release_button(button=btn)
                    pad.update()
                else:  # "press"
                    pad.press_button(button=btn)
                    pad.update()
                    time.sleep(0.05)
                    pad.release_button(button=btn)
                    pad.update()

            elif tipo == "stick":
                x = _limitar(data.get("x", 0), -1.0, 1.0)
                y = _limitar(data.get("y", 0), -1.0, 1.0)
                if data.get("side") == "right":
                    pad.right_joystick_float(x_value_float=x, y_value_float=y)
                else:
                    pad.left_joystick_float(x_value_float=x, y_value_float=y)
                pad.update()

            elif tipo == "trigger":
                v = _limitar(data.get("value", 0), 0.0, 1.0)
                if data.get("side") == "right":
                    pad.right_trigger_float(value_float=v)
                else:
                    pad.left_trigger_float(value_float=v)
                pad.update()

            elif tipo == "reset":
                pad.reset()
                pad.update()

            else:
                return "tipo desconocido", 400
    except Exception as exc:
        print("Error en gamepad:", exc)
        return jsonify(ok=False, msg=str(exc)), 500

    return "ok"


# --------------------------
# ACCIONES DEL SISTEMA
# --------------------------
def buscar_ejecutable(candidatos, nombre):
    for ruta in candidatos:
        if ruta and os.path.exists(ruta):
            return ruta
    return shutil.which(nombre)


def rutas_programa(*subrutas):
    bases = [
        os.environ.get("ProgramFiles"),
        os.environ.get("ProgramFiles(x86)"),
        os.environ.get("LOCALAPPDATA"),
    ]
    return [os.path.join(b, *subrutas) for b in bases if b]


@app.route("/action", methods=["POST"])
def action():
    data = request.json or {}
    act = data.get("action")

    if act == "brave":
        exe = buscar_ejecutable(
            rutas_programa("BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
            "brave",
        )
        if not exe:
            return "Brave no encontrado", 404
        subprocess.Popen([exe])
    elif act == "vlc":
        exe = buscar_ejecutable(rutas_programa("VideoLAN", "VLC", "vlc.exe"), "vlc")
        if not exe:
            return "VLC no encontrado", 404
        subprocess.Popen([exe])
    elif act == "netflix":
        r = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "$a = Get-StartApps | Where-Object Name -like '*Netflix*' | Select-Object -First 1; "
             "if ($a) { Start-Process ('shell:AppsFolder\\' + $a.AppID) } else { exit 1 }"],
            creationflags=subprocess.CREATE_NO_WINDOW
        )
        if r.returncode != 0:
            webbrowser.open("https://www.netflix.com")
    elif act == "spotify":
        r = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "$a = Get-StartApps | Where-Object Name -like '*Spotify*' | Select-Object -First 1; "
             "if ($a) { Start-Process ('shell:AppsFolder\\' + $a.AppID) } else { exit 1 }"],
            creationflags=subprocess.CREATE_NO_WINDOW
        )
        if r.returncode != 0:
            webbrowser.open("https://open.spotify.com")
    elif act == "shutdown":
        print("Apagar recibido")
        try:
            r = subprocess.run(
                ["shutdown", "/s", "/f", "/t", "15"],
                capture_output=True, text=True,
                creationflags=subprocess.CREATE_NO_WINDOW
            )
            print("shutdown ->", r.returncode, r.stdout, r.stderr)
        except Exception as e:
            print("Error shutdown:", e)
            return jsonify({"ok": False, "msg": str(e)}), 500
        return jsonify({"ok": True, "msg": "Apagando en 15 segundos"})

    elif act == "cancel_shutdown":
        try:
            r = subprocess.run(
                ["shutdown", "/a"],
                capture_output=True, text=True,
                creationflags=subprocess.CREATE_NO_WINDOW
            )
            print("cancel shutdown ->", r.returncode, r.stdout, r.stderr)
        except Exception as e:
            return jsonify({"ok": False, "msg": str(e)}), 500
        return jsonify({"ok": True, "msg": "Apagado cancelado"})
    return "ok"

@app.route("/media", methods=["POST"])
def media():
    data = request.json or {}
    act = data.get("action")
    if act in MEDIA_MAP:
        send_real_key(MEDIA_MAP[act])
    return "ok"


# =========================================================
# AUXILIARES
# =========================================================
def obtener_ip_local():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


# =========================================================
# INTERFAZ TKINTER
# =========================================================
def lanzar_gui():
    root = tk.Tk()
    root.title("Jinkani 0.1")
    root.geometry("260x395")  # <- antes 260x350 (más alto para el PIN)
    root.configure(bg="#ffffff")
    root.resizable(False, False)
    # En Windows alpha 0.0 haría la ventana invisible, por eso se quitó.
    icono = PhotoImage(file=resource_path("static/images/logo.png"))
    root.iconphoto(True, icono)

    style = ttk.Style()
    style.theme_use("clam")
    style.configure("TLabel", background="#ffffff", foreground="#222", font=("Segoe UI", 10))
    style.configure("Title.TLabel", background="#ffffff", foreground="#0d6efd", font=("Segoe UI Semibold", 9))
    style.configure("Sub.TLabel", background="#ffffff", foreground="#6c757d", font=("Segoe UI", 9))
    style.configure("TButton", font=("Segoe UI", 10), padding=8, relief="flat",
                    background="#0d6efd", foreground="#ffffff")
    style.map("TButton",
              background=[("active", "#0b5ed7")],
              relief=[("pressed", "sunken")])

    bold_font = font.Font(family="Helvetica", size=11, weight="bold")
    style.configure("Bold.TLabel", font=bold_font)

    bold_font1 = font.Font(family="Helvetica", size=8, weight="bold")
    style.configure("BoldSmall.TLabel", font=bold_font1)

    # ---- NUEVO: estilo del PIN ----
    style.configure("Pin.TLabel", background="#ffffff", foreground="#dc3545",
                    font=("Segoe UI Semibold", 14))

    img = Image.open(resource_path("static/images/cubito1.png"))
    img = img.resize((23, 23))
    logo = ImageTk.PhotoImage(img)

    ip = obtener_ip_local()
    data_qr = f"http://{ip}:5000"

    qr = qrcode.make(data_qr)
    bio = io.BytesIO()
    qr.save(bio, format="PNG")
    bio.seek(0)
    img = Image.open(bio).resize((200, 200))
    qr_img = ImageTk.PhotoImage(img)

    ttk.Label(root, text="Jinkani", style="Title.TLabel").pack(pady=(1, 1))
    ttk.Label(root, text="Ingresa en tu navegador:", style="Sub.TLabel").pack(pady=(1, 1))
    ttk.Label(root, text=f"{ip}:5000", justify="center", style="Bold.TLabel").pack(pady=(0, 0))

    # ---- NUEVO: PIN de acceso ----
    ttk.Label(root, text="PIN de acceso:", style="Sub.TLabel").pack(pady=(4, 0))
    ttk.Label(root, text=PIN, style="Pin.TLabel").pack(pady=(0, 2))

    lbl_img = ttk.Label(root, image=qr_img, background="#ffffff")
    lbl_img.image = qr_img
    lbl_img.pack(pady=(0, 0))

    ttk.Label(
        root,
        text="Ó escanea el código QR desde tu móvil\npara usarlo como control remoto.",
        style="Sub.TLabel",
        justify="center",
        wraplength=400,
    ).pack(pady=(1, 1))

    ttk.Label(
        root,
        text="Ideas en cubitos ©",
        image=logo,
        compound="left",
        style="BoldSmall.TLabel",
        justify="center",
    ).pack(side="bottom", pady=(1, 1))

    root.mainloop()


# =========================================================
# LANZAMIENTO
# =========================================================
if __name__ == "__main__":
    threading.Thread(
        target=lambda: app.run(host="0.0.0.0", port=5000, threaded=True),
        daemon=True,
    ).start()

    lanzar_gui()