"""ItaFlix: ponto de entrada do programa (Windows .exe ou execução direta).

Sobe o servidor de sinalização, abre o painel no navegador e fica como
ícone na bandeja do sistema (perto do relógio) com as opções do programa.
"""
import os
import socket
import sys
import threading
import time
import webbrowser

PORT = int(os.environ.get("SIGNAGE_PORT", "8090"))
URL = f"http://localhost:{PORT}"
APP_NAME = "ItaFlix"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def already_running() -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", PORT)) == 0


# ------------------------------------------------ iniciar com o Windows
def _exe_command() -> str:
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}" --minimizado'
    return f'"{sys.executable}" "{os.path.abspath(__file__)}" --minimizado'


def autostart_enabled() -> bool:
    if os.name != "nt":
        return False
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, APP_NAME)
            return True
    except OSError:
        return False


def set_autostart(enable: bool) -> None:
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if enable:
            winreg.SetValueEx(k, APP_NAME, 0, winreg.REG_SZ, _exe_command())
        else:
            try:
                winreg.DeleteValue(k, APP_NAME)
            except OSError:
                pass


# ------------------------------------------------ ícone
def make_icon_image(size: int = 64):
    from PIL import Image, ImageDraw

    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    s = size / 64
    d.rounded_rectangle([2 * s, 8 * s, 62 * s, 50 * s], radius=6 * s, fill=(47, 93, 80, 255))
    d.rectangle([24 * s, 50 * s, 40 * s, 56 * s], fill=(47, 93, 80, 255))
    d.rounded_rectangle([16 * s, 55 * s, 48 * s, 60 * s], radius=2 * s, fill=(47, 93, 80, 255))
    d.polygon([(26 * s, 18 * s), (26 * s, 40 * s), (44 * s, 29 * s)], fill=(255, 255, 255, 255))
    return img


# ------------------------------------------------ servidor
def start_server():
    import uvicorn
    from signage.server import app

    config = uvicorn.Config(app, host="0.0.0.0", port=PORT, log_config=None, access_log=False)
    server = uvicorn.Server(config)
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(100):
        if already_running():
            break
        time.sleep(0.1)
    return server


def main():
    minimized = "--minimizado" in sys.argv
    no_tray = "--sem-bandeja" in sys.argv

    if already_running():
        webbrowser.open(URL)
        return

    server = start_server()
    if not minimized:
        webbrowser.open(URL)

    if no_tray:
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            return

    import pystray

    def on_open(icon, item):
        webbrowser.open(URL)

    def on_toggle_autostart(icon, item):
        set_autostart(not autostart_enabled())

    def on_quit(icon, item):
        server.should_exit = True
        icon.stop()

    items = [pystray.MenuItem("Abrir painel", on_open, default=True)]
    if os.name == "nt":
        items.append(pystray.MenuItem("Iniciar com o Windows", on_toggle_autostart,
                                      checked=lambda item: autostart_enabled()))
    items += [pystray.Menu.SEPARATOR, pystray.MenuItem("Sair", on_quit)]

    icon = pystray.Icon(APP_NAME, make_icon_image(), f"{APP_NAME}: sinalização da TV", pystray.Menu(*items))
    icon.run()


if __name__ == "__main__":
    main()
