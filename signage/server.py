"""Sinalização digital local para a TV da igreja.

Servidor que:
  * guarda a playlist (vídeos, imagens, páginas web, YouTube) e a agenda;
  * serve a página /player, que roda a playlist na TV;
  * transmite o /player para a TV via Chromecast (app DashCast);
  * liga/desliga a TV pelo protocolo de controle remoto do Android TV;
  * oferece um painel de administração em /.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import threading
import time
import uuid
import warnings
from datetime import datetime
from pathlib import Path
from typing import Optional

warnings.filterwarnings("ignore", message=".*OpenSSL.*")

import pychromecast  # noqa: E402
from pychromecast.controllers.dashcast import DashCastController  # noqa: E402
from androidtvremote2 import AndroidTVRemote, CannotConnect, ConnectionClosed, InvalidAuth  # noqa: E402
from fastapi import FastAPI, File, HTTPException, UploadFile  # noqa: E402
from fastapi.responses import FileResponse  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402
from pydantic import BaseModel  # noqa: E402

import sys  # noqa: E402

# Arquivos do programa (no .exe ficam dentro do pacote do PyInstaller)
BASE = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
# Dados do usuário: no Windows em %LOCALAPPDATA%\ItaFlix; fora dele, ao lado do código
if os.environ.get("ITAFLIX_DATA"):
    DATA = Path(os.environ["ITAFLIX_DATA"])
elif os.name == "nt":
    DATA = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "ItaFlix"
else:
    DATA = Path(__file__).resolve().parent / "data"
MEDIA = DATA / "media"
CONFIG_FILE = DATA / "config.json"
CERT = DATA / "remote_cert.pem"
KEY = DATA / "remote_key.pem"
PORT = int(os.environ.get("SIGNAGE_PORT", "8090"))

MEDIA.mkdir(parents=True, exist_ok=True)
LOG_FILE = DATA / "itaflix.log"
_handlers = [logging.FileHandler(LOG_FILE, encoding="utf-8")]
if sys.stderr:
    _handlers.append(logging.StreamHandler())
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=_handlers)
log = logging.getLogger("signage")

DEFAULT_CONFIG = {
    "tv_host": "",  # vazio = procura a TV na rede ao iniciar
    "playlist": [],
    # Cada regra: dias (0=segunda ... 6=domingo), hora de ligar e de desligar.
    "schedule": {"enabled": False, "rules": [{"days": [0, 1, 2, 3, 4, 5, 6], "on": "08:00", "off": "21:00"}]},
    "version": 1,
}

_lock = threading.RLock()


# ---------------------------------------------------------------- configuração
def load_config() -> dict:
    if CONFIG_FILE.exists():
        cfg = json.loads(CONFIG_FILE.read_text("utf-8"))
        for k, v in DEFAULT_CONFIG.items():
            cfg.setdefault(k, v)
        return cfg
    return json.loads(json.dumps(DEFAULT_CONFIG))


def save_config(cfg: dict, bump: bool = True) -> None:
    if bump:
        cfg["version"] = int(cfg.get("version", 0)) + 1
    text = json.dumps(cfg, ensure_ascii=False, indent=2)
    tmp = CONFIG_FILE.with_suffix(".tmp")
    try:
        tmp.write_text(text, "utf-8")
        tmp.replace(CONFIG_FILE)
    except OSError as e:
        # Alguns Windows (antivírus, pastas sincronizadas/virtualizadas) recusam a troca
        # de nome com WinError 17. Nesse caso grava direto no arquivo final.
        log.warning("Troca atômica do config falhou (%s); gravando direto", e)
        CONFIG_FILE.write_text(text, "utf-8")
        try:
            tmp.unlink()
        except OSError:
            pass


config = load_config()
save_config(config, bump=False)


def server_ip(tv_host: str) -> str:
    """IP deste computador visto pela TV."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((tv_host, 9))
        return s.getsockname()[0]
    finally:
        s.close()


def base_url() -> str:
    return f"http://{server_ip(config['tv_host'] or '192.0.2.1')}:{PORT}"


# ---------------------------------------------------------------- busca de TVs na rede
CAST_PORT = 8009      # Chromecast (transmitir)
REMOTE_PORT = 6466    # controle remoto Android TV (ligar/desligar)


def _port_open(host: str, port: int, timeout: float = 0.8) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _eureka_name(host: str) -> str:
    """Nome que o Chromecast informa (ex.: 'Smart TV da recepção')."""
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://{host}:8008/setup/eureka_info?params=name", timeout=2) as r:
            return json.loads(r.read().decode("utf-8")).get("name", "")
    except Exception:
        return ""


def _discover_mdns(timeout: float) -> dict:
    """Busca pelo anúncio do Chromecast na rede (mDNS)."""
    found = {}
    try:
        import zeroconf
        from pychromecast.discovery import CastBrowser, SimpleCastListener
        zc = zeroconf.Zeroconf()
        try:
            browser = CastBrowser(SimpleCastListener(), zc)
            browser.start_discovery()
            time.sleep(timeout)
            browser.stop_discovery()
            infos = list(browser.devices.values())
        finally:
            zc.close()
        for ci in infos:
            if not ci.host or ci.cast_type in ("audio", "group"):
                continue
            name = ci.friendly_name or ""
            model = " ".join(x for x in (ci.manufacturer, ci.model_name) if x and x != name)
            found[ci.host] = {"host": ci.host, "name": name, "model": model}
    except Exception as e:  # noqa: BLE001
        log.warning("Busca mDNS falhou: %s", e)
    return found


def _discover_scan() -> dict:
    """Reserva: testa a porta do Chromecast em todos os IPs da rede local (/24).
    Útil quando o Firewall ou o roteador bloqueia o mDNS."""
    from concurrent.futures import ThreadPoolExecutor
    try:
        prefix = server_ip("192.0.2.1").rsplit(".", 1)[0]
    except OSError:
        return {}
    hosts = [f"{prefix}.{i}" for i in range(1, 255)]
    with ThreadPoolExecutor(max_workers=64) as ex:
        hits = [h for h, ok in zip(hosts, ex.map(lambda h: _port_open(h, CAST_PORT), hosts)) if ok]
    return {h: {"host": h, "name": _eureka_name(h), "model": ""} for h in hits}


def discover_tvs(timeout: float = 5) -> list:
    """Lista as TVs (Chromecast/Google TV) encontradas na rede."""
    found = _discover_mdns(timeout)
    if not found:
        found = _discover_scan()
    tvs = []
    for tv in found.values():
        tv["remote"] = _port_open(tv["host"], REMOTE_PORT)  # dá para ligar/desligar?
        tv["current"] = tv["host"] == config["tv_host"]
        tvs.append(tv)
    # TVs com controle remoto (Android TV) primeiro
    tvs.sort(key=lambda t: (not t["remote"], t["name"].lower(), t["host"]))
    log.info("Busca de TVs: %s", ", ".join(f"{t['name'] or '?'} ({t['host']})" for t in tvs) or "nenhuma")
    return tvs


def auto_select_tv() -> Optional[str]:
    """Se a TV configurada não responde e há uma única TV na rede, passa a usá-la.
    (O IP da TV pode mudar quando o roteador reinicia.)"""
    host = config.get("tv_host", "")
    if host and _port_open(host, CAST_PORT, timeout=2):
        return host
    tvs = discover_tvs()
    if len(tvs) == 1 or (tvs and tvs[0]["remote"] and not any(t["remote"] for t in tvs[1:])):
        new = tvs[0]["host"]
        with _lock:
            config["tv_host"] = new
            save_config(config, bump=False)
        log.info("TV configurada (%s) não respondeu; usando %s encontrada na rede", host or "nenhuma", new)
        return new
    if tvs:
        log.warning("TV configurada (%s) não respondeu e há %d TVs na rede; escolha no painel", host, len(tvs))
    return None


# ---------------------------------------------------------------- Chromecast
class Caster:
    def __init__(self) -> None:
        self.cast: Optional[pychromecast.Chromecast] = None
        self.dash: Optional[DashCastController] = None
        self.browser = None
        self.casting = False
        self.last_error = ""
        self._direct_timer: Optional[threading.Timer] = None

    def _connect(self):
        if self.cast is not None:
            return self.cast
        host = config["tv_host"] or auto_select_tv()
        if not host:
            raise RuntimeError("Nenhuma TV encontrada na rede. Use 'Buscar TVs' no painel.")
        casts, browser = pychromecast.get_chromecasts(known_hosts=[host], timeout=10)
        casts = [c for c in casts if c.cast_info.host == host]
        if not casts:
            browser.stop_discovery()
            # o IP da TV pode ter mudado: procura de novo na rede
            new = auto_select_tv()
            if not new or new == host:
                raise RuntimeError(f"Chromecast não encontrado em {host}")
            host = new
            remote.connected = False
            casts, browser = pychromecast.get_chromecasts(known_hosts=[host], timeout=10)
            casts = [c for c in casts if c.cast_info.host == host]
            if not casts:
                browser.stop_discovery()
                raise RuntimeError(f"Chromecast não encontrado em {host}")
        self.browser = browser
        self.cast = casts[0]
        self.cast.wait(timeout=15)
        self.dash = DashCastController()
        self.cast.register_handler(self.dash)
        return self.cast

    def _reset(self):
        try:
            if self.browser:
                self.browser.stop_discovery()
        except Exception:
            pass
        self.cast = self.dash = self.browser = None

    def _load(self, url: str, reload_seconds: int = 0):
        try:
            self._connect()
            self.dash.load_url(url, force=True, reload_seconds=reload_seconds)
        except Exception:
            # conexão caiu? tenta de novo do zero
            self._reset()
            self._connect()
            self.dash.load_url(url, force=True, reload_seconds=reload_seconds)

    def play(self, start: int = 0):
        with _lock:
            self._cancel_direct()
            try:
                self._load(f"{base_url()}/player?start={start}&t={int(time.time())}")
                self.casting = True
                self.last_error = ""
                log.info("Transmitindo player (início no item %s)", start)
            except Exception as e:  # noqa: BLE001
                self.last_error = str(e)
                log.exception("Falha ao transmitir")
                raise

    def open_direct(self, url: str, seconds: int, next_index: int):
        """Abre uma página diretamente na TV (para sites que não aceitam iframe)
        e volta para o player depois de `seconds`."""
        with _lock:
            self._cancel_direct()
            self._load(url)
            self._direct_timer = threading.Timer(max(5, seconds), self._back_to_player, args=(next_index,))
            self._direct_timer.daemon = True
            self._direct_timer.start()

    def _back_to_player(self, idx: int):
        if self.casting:
            try:
                self.play(idx)
            except Exception:
                pass

    def _cancel_direct(self):
        if self._direct_timer:
            self._direct_timer.cancel()
            self._direct_timer = None

    def stop(self):
        with _lock:
            self._cancel_direct()
            self.casting = False
            try:
                self._connect()
                self.cast.quit_app()
            except Exception as e:  # noqa: BLE001
                self.last_error = str(e)
                self._reset()

    def status(self) -> dict:
        app = None
        try:
            if self.cast and self.cast.status:
                app = self.cast.status.display_name
        except Exception:
            pass
        return {"casting": self.casting, "app": app, "error": self.last_error}


caster = Caster()


# ---------------------------------------------------------------- controle remoto (energia)
class Remote:
    """Liga/desliga a TV pelo protocolo Android TV Remote v2 (portas 6466/6467)."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        self.remote: Optional[AndroidTVRemote] = None
        self.connected = False
        self.last_error = ""

    def _run(self, coro, timeout=20):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def _new(self) -> AndroidTVRemote:
        return AndroidTVRemote("Sinalizacao Igreja", str(CERT), str(KEY), config["tv_host"], loop=self.loop)

    @property
    def paired(self) -> bool:
        return CERT.exists() and KEY.exists() and (DATA / "paired").exists()

    async def _start_pairing(self):
        self.remote = self._new()
        await self.remote.async_generate_cert_if_missing()
        await self.remote.async_start_pairing()

    async def _finish_pairing(self, code: str):
        await self.remote.async_finish_pairing(code)
        (DATA / "paired").write_text(datetime.now().isoformat())
        self.remote.disconnect()
        self.remote = None

    def start_pairing(self):
        self._run(self._start_pairing())

    def finish_pairing(self, code: str):
        self._run(self._finish_pairing(code.strip()))

    async def _ensure(self):
        if self.remote and self.connected:
            return self.remote
        self.remote = self._new()
        await self.remote.async_generate_cert_if_missing()
        await self.remote.async_connect()
        self.remote.keep_reconnecting()
        self.connected = True
        return self.remote

    def is_on(self) -> Optional[bool]:
        if not self.paired:
            return None
        try:
            r = self._run(self._ensure(), timeout=10)
            return r.is_on
        except Exception as e:  # noqa: BLE001
            self.connected = False
            self.last_error = str(e)
            return None

    def _press(self, key: str):
        async def go():
            r = await self._ensure()
            r.send_key_command(key)
        try:
            self._run(go())
        except (ConnectionClosed, CannotConnect, InvalidAuth, OSError):
            self.connected = False
            self._run(go())

    def power(self, on: bool):
        if not self.paired:
            raise RuntimeError("TV ainda não pareada para ligar/desligar")
        state = self.is_on()
        if state is None or state != on:
            self._press("KEYCODE_WAKEUP" if on else "KEYCODE_SLEEP")
            time.sleep(3)
            # alguns modelos ignoram WAKEUP/SLEEP; usa POWER como reserva
            if self.is_on() not in (None, on):
                self._press("KEYCODE_POWER")
        log.info("TV %s", "ligada" if on else "desligada")


remote = Remote()


# ---------------------------------------------------------------- agenda
def scheduled_on(now: datetime, sched: dict) -> bool:
    t = now.strftime("%H:%M")
    wd = now.weekday()
    for r in sched.get("rules", []):
        on, off = r.get("on", "00:00"), r.get("off", "23:59")
        if on <= off:
            if wd in r.get("days", []) and on <= t < off:
                return True
        else:  # atravessa a meia-noite
            if (wd in r.get("days", []) and t >= on) or (((wd - 1) % 7) in r.get("days", []) and t < off):
                return True
    return False


def scheduler_loop():
    last: Optional[bool] = None
    while True:
        try:
            sched = config["schedule"]
            if sched.get("enabled"):
                want = scheduled_on(datetime.now(), sched)
                if want != last:  # age só nas mudanças; ajustes manuais ficam valendo
                    log.info("Agenda: %s", "ligar e transmitir" if want else "parar e desligar")
                    if want:
                        try:
                            remote.power(True)
                        except Exception as e:  # noqa: BLE001
                            log.warning("Não liguei a TV pelo controle: %s (tentando só transmitir)", e)
                        time.sleep(8)
                        caster.play(0)
                    else:
                        caster.stop()
                        time.sleep(2)
                        remote.power(False)
                    last = want
            else:
                last = None
        except Exception:
            log.exception("Erro na agenda")
        time.sleep(30)


threading.Thread(target=scheduler_loop, daemon=True).start()


def _startup_check_tv():
    try:
        auto_select_tv()
    except Exception:
        log.exception("Erro ao procurar a TV na rede")


threading.Thread(target=_startup_check_tv, daemon=True).start()


# ---------------------------------------------------------------- API
app = FastAPI(title="Sinalização Digital")
app.mount("/media", StaticFiles(directory=MEDIA), name="media")
app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")


@app.get("/")
def admin_page():
    return FileResponse(BASE / "static" / "admin.html")


@app.get("/player")
def player_page():
    return FileResponse(BASE / "static" / "player.html", headers={"Cache-Control": "no-store"})


@app.get("/api/config")
def get_config():
    return config


@app.get("/api/version")
def get_version():
    return {"version": config["version"]}


class Item(BaseModel):
    type: str  # video | image | page | youtube
    src: str
    title: str = ""
    duration: int = 15
    direct: bool = False
    enabled: bool = True


@app.post("/api/items")
def add_item(item: Item):
    with _lock:
        d = item.model_dump()
        d["id"] = uuid.uuid4().hex[:10]
        config["playlist"].append(d)
        save_config(config)
    return d


@app.put("/api/items/{item_id}")
def update_item(item_id: str, item: Item):
    with _lock:
        for i, it in enumerate(config["playlist"]):
            if it["id"] == item_id:
                config["playlist"][i] = {**item.model_dump(), "id": item_id}
                save_config(config)
                return config["playlist"][i]
    raise HTTPException(404)


@app.delete("/api/items/{item_id}")
def delete_item(item_id: str):
    with _lock:
        item = next((it for it in config["playlist"] if it["id"] == item_id), None)
        if not item:
            raise HTTPException(404)
        config["playlist"].remove(item)
        save_config(config)
        if item["src"].startswith("/media/"):
            still_used = any(it["src"] == item["src"] for it in config["playlist"])
            f = MEDIA / item["src"][len("/media/"):]
            if not still_used and f.exists():
                f.unlink()
    return {"ok": True}


class Order(BaseModel):
    ids: list


@app.post("/api/order")
def reorder(order: Order):
    with _lock:
        by_id = {it["id"]: it for it in config["playlist"]}
        config["playlist"] = [by_id[i] for i in order.ids if i in by_id] + [
            it for it in config["playlist"] if it["id"] not in order.ids
        ]
        save_config(config)
    return {"ok": True}


@app.post("/api/upload")
async def upload(file: UploadFile = File(...)):
    name = Path(file.filename or "arquivo").name
    ext = Path(name).suffix.lower()
    kind = "video" if ext in {".mp4", ".webm", ".mov", ".m4v"} else "image" if ext in {
        ".jpg", ".jpeg", ".png", ".gif", ".webp"} else None
    if not kind:
        raise HTTPException(400, "Formato não suportado (use mp4/webm ou jpg/png/gif/webp)")
    safe = f"{uuid.uuid4().hex[:8]}_{''.join(c if c.isalnum() or c in '._-' else '_' for c in name)}"
    with open(MEDIA / safe, "wb") as out:
        while chunk := await file.read(1 << 20):
            out.write(chunk)
    with _lock:
        d = {"id": uuid.uuid4().hex[:10], "type": kind, "src": f"/media/{safe}", "title": name,
             "duration": 10, "direct": False, "enabled": True}
        config["playlist"].append(d)
        save_config(config)
    return d


class Schedule(BaseModel):
    enabled: bool
    rules: list


@app.put("/api/schedule")
def set_schedule(s: Schedule):
    with _lock:
        config["schedule"] = s.model_dump()
        save_config(config, bump=False)
    return config["schedule"]


class TV(BaseModel):
    tv_host: str


@app.put("/api/tv")
def set_tv(tv: TV):
    with _lock:
        config["tv_host"] = tv.tv_host.strip()
        save_config(config, bump=False)
        caster._reset()
        remote.connected = False
    return {"ok": True}


@app.get("/api/discover")
def api_discover():
    return {"tvs": discover_tvs()}


@app.get("/api/status")
def status():
    return {
        "tv_host": config["tv_host"],
        "server": base_url(),
        "paired": remote.paired,
        "tv_on": remote.is_on(),
        "remote_error": remote.last_error,
        "cast": caster.status(),
        "schedule_now": scheduled_on(datetime.now(), config["schedule"]),
        "schedule_enabled": config["schedule"].get("enabled", False),
    }


def _wrap(fn, *a):
    try:
        fn(*a)
        return {"ok": True}
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, str(e))


@app.post("/api/play")
def api_play(start: int = 0):
    return _wrap(caster.play, start)


@app.post("/api/stop")
def api_stop():
    return _wrap(caster.stop)


@app.post("/api/power/{state}")
def api_power(state: str):
    return _wrap(remote.power, state == "on")


@app.post("/api/pair/start")
def pair_start():
    return _wrap(remote.start_pairing)


class Code(BaseModel):
    code: str


@app.post("/api/pair/finish")
def pair_finish(c: Code):
    return _wrap(remote.finish_pairing, c.code)


class Direct(BaseModel):
    url: str
    seconds: int
    next_index: int


@app.post("/api/direct")
def api_direct(d: Direct):
    return _wrap(caster.open_direct, d.url, d.seconds, d.next_index)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=PORT)
