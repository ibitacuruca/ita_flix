"""Sinalização digital local para as TVs da igreja.

Servidor que:
  * guarda as TVs; cada uma com sua playlist (vídeos, imagens, páginas web,
    YouTube), sua agenda e seu pareamento;
  * serve a página /player?tv=<id>, que roda a playlist daquela TV;
  * transmite o /player para cada TV via Chromecast (app DashCast);
  * liga/desliga cada TV: Google TV / Android TV pelo controle remoto de rede;
    LG webOS por Wake-on-LAN (ligar) e pela API do webOS (desligar);
  * mantém as LG acordadas: tira do protetor de tela durante a transmissão;
  * oferece um painel de administração em /.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import socket
import subprocess
import threading
import time
import uuid
import warnings
from datetime import datetime
from pathlib import Path
from typing import Optional

warnings.filterwarnings("ignore", message=".*OpenSSL.*")

import pychromecast  # noqa: E402
from pychromecast.config import APP_DASHCAST  # noqa: E402
from pychromecast.controllers.dashcast import DashCastController  # noqa: E402
from androidtvremote2 import AndroidTVRemote, CannotConnect, ConnectionClosed, InvalidAuth  # noqa: E402
from aiowebostv import WebOsClient  # noqa: E402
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
CERT = DATA / "remote_cert.pem"   # identidade deste computador no controle remoto
KEY = DATA / "remote_key.pem"     # (a mesma serve para todas as TVs)
PORT = int(os.environ.get("SIGNAGE_PORT", "8090"))

MEDIA.mkdir(parents=True, exist_ok=True)
LOG_FILE = DATA / "itaflix.log"
_handlers = [logging.FileHandler(LOG_FILE, encoding="utf-8")]
if sys.stderr:
    _handlers.append(logging.StreamHandler())
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=_handlers)
log = logging.getLogger("signage")

# Cada regra: dias (0=segunda ... 6=domingo), hora de ligar e de desligar.
DEFAULT_SCHEDULE = {"enabled": False, "rules": [{"days": [0, 1, 2, 3, 4, 5, 6], "on": "08:00", "off": "21:00"}]}

_lock = threading.RLock()  # protege a configuração


def _copy(obj):
    return json.loads(json.dumps(obj))


# ---------------------------------------------------------------- configuração
def new_tv(host: str = "", name: str = "", uuid_: str = "") -> dict:
    return {
        "id": uuid.uuid4().hex[:8],
        "name": name,          # vazio = usa o nome que a TV informa na rede
        "host": host,          # IP atual
        "uuid": uuid_,         # identificador do Chromecast (acha a TV se o IP mudar)
        "paired": False,       # pareada para ligar/desligar?
        "playlist": [],
        "schedule": _copy(DEFAULT_SCHEDULE),
        "version": 1,          # muda quando a playlist muda (o player recarrega)
        "live_mode": "auto",   # culto ao vivo: off | auto (quando houver sinal) | on (sempre)
        "rotation": 0,         # TV na vertical: 90 ou 270 (o player inteiro gira)
    }


def load_config() -> dict:
    cfg = json.loads(CONFIG_FILE.read_text("utf-8")) if CONFIG_FILE.exists() else {}
    if "tvs" in cfg:
        for tv in cfg["tvs"]:
            for k, v in new_tv().items():
                if k != "id":
                    tv.setdefault(k, _copy(v))
        return cfg
    # formato antigo (versões 1.0.x): uma TV só, com a playlist na raiz
    tvs = []
    if cfg.get("tv_host") or cfg.get("playlist"):
        if CONFIG_FILE.exists():
            (DATA / "config.v1.bak.json").write_text(CONFIG_FILE.read_text("utf-8"), "utf-8")
        tv = new_tv(cfg.get("tv_host", ""))
        tv["playlist"] = cfg.get("playlist", [])
        tv["schedule"] = cfg.get("schedule", _copy(DEFAULT_SCHEDULE))
        tv["version"] = int(cfg.get("version", 1))
        tv["paired"] = (DATA / "paired").exists()
        tv["legacy"] = True  # sem identificador ainda: pode ser achada pela regra da TV única
        tvs.append(tv)
        log.info("Configuração antiga migrada para o formato de várias TVs (cópia em config.v1.bak.json)")
    return {"schema": 2, "tvs": tvs}


def save_config() -> None:
    text = json.dumps(config, ensure_ascii=False, indent=2)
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
config.setdefault("live", {})
for _k, _v in {"youtube": "", "webrtc": True}.items():
    config["live"].setdefault(_k, _v)
save_config()


def find_tv(tv_id: str) -> Optional[dict]:
    return next((t for t in config["tvs"] if t["id"] == tv_id), None)


def tv_or_404(tv_id: str) -> dict:
    tv = find_tv(tv_id)
    if tv is None:
        raise HTTPException(404, "TV não encontrada")
    return tv


def tv_label(tv: dict) -> str:
    return tv.get("name") or tv.get("host") or tv["id"]


def touch(tv: dict) -> None:
    """Marca que a playlist da TV mudou (o player dela recarrega) e salva."""
    tv["version"] = int(tv.get("version", 0)) + 1
    save_config()


def server_ip(tv_host: str) -> str:
    """IP deste computador visto pela TV."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((tv_host or "192.0.2.1", 9))
        return s.getsockname()[0]
    finally:
        s.close()


def _server_ips() -> list:
    """IPs deste computador: rede local primeiro, depois a VPN (WireGuard 10.x)."""
    ips = []
    try:
        out = subprocess.run(["hostname", "-I"], capture_output=True, timeout=3).stdout.decode()
        ips = [i for i in out.split() if "." in i and not i.startswith(("172.", "127."))]
    except Exception:
        pass
    main = server_ip("")
    return [main] + [i for i in ips if i != main]


def base_url(tv_host: str = "") -> str:
    return f"http://{server_ip(tv_host)}:{PORT}"


# ---------------------------------------------------------------- busca de TVs na rede
CAST_PORT = 8009      # Chromecast (transmitir)
REMOTE_PORT = 6466    # controle remoto Android TV (ligar/desligar)
WEBOS_PORTS = (3001, 3000)  # API de rede das TVs LG webOS


def _remote_kind(host: str) -> Optional[str]:
    """Tipo de controle de energia que a TV aceita pela rede."""
    if not host:
        return None
    if _port_open(host, REMOTE_PORT):
        return "androidtv"
    if any(_port_open(host, p) for p in WEBOS_PORTS):
        return "webos"
    return None


def _mac_of(host: str) -> str:
    """MAC da TV pela tabela ARP deste computador (precisa ter falado com ela antes)."""
    try:
        _port_open(host, CAST_PORT, timeout=1)  # garante a entrada na tabela ARP
        if sys.platform.startswith("linux"):  # servidor: não tem o comando "arp"
            for line in Path("/proc/net/arp").read_text().splitlines()[1:]:
                c = line.split()
                if len(c) > 3 and c[0] == host and c[3] != "00:00:00:00:00:00":
                    return c[3].lower()
            return ""
        flags = 0x08000000 if os.name == "nt" else 0  # sem janela de console no .exe
        # bytes: o Windows em português escreve "dinâmico" na página de código do console
        out = subprocess.run(["arp", "-a", host], capture_output=True,
                             timeout=5, creationflags=flags).stdout.decode("ascii", "ignore")
    except Exception:
        return ""
    m = re.search(r"([0-9a-fA-F]{2}[-:]){5}[0-9a-fA-F]{2}", out)
    return m.group(0).replace("-", ":").lower() if m else ""


def _port_open(host: str, port: int, timeout: float = 0.8) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _norm_uuid(u) -> str:
    try:
        return str(uuid.UUID(str(u)))
    except (ValueError, TypeError):
        return ""


def _eureka(host: str) -> dict:
    """Nome e identificador que o Chromecast informa."""
    import urllib.request
    try:
        url = f"http://{host}:8008/setup/eureka_info?params=name,ssdp_udn"
        with urllib.request.urlopen(url, timeout=2) as r:
            j = json.loads(r.read().decode("utf-8"))
            return {"name": j.get("name", ""), "uuid": _norm_uuid(j.get("ssdp_udn"))}
    except Exception:
        return {"name": "", "uuid": ""}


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
            found[ci.host] = {"host": ci.host, "name": name, "model": model, "uuid": _norm_uuid(ci.uuid)}
    except Exception as e:  # noqa: BLE001
        log.warning("Busca mDNS falhou: %s", e)
    return found


def _discover_scan() -> dict:
    """Reserva: testa a porta do Chromecast em todos os IPs da rede local (/24).
    Útil quando o Firewall ou o roteador bloqueia o mDNS."""
    from concurrent.futures import ThreadPoolExecutor
    try:
        prefix = server_ip("").rsplit(".", 1)[0]
    except OSError:
        return {}
    hosts = [f"{prefix}.{i}" for i in range(1, 255)]
    with ThreadPoolExecutor(max_workers=64) as ex:
        hits = [h for h, ok in zip(hosts, ex.map(lambda h: _port_open(h, CAST_PORT), hosts)) if ok]
    return {h: {"host": h, "model": "", **_eureka(h)} for h in hits}


def _match(found: dict, tvs: list) -> Optional[dict]:
    """A TV cadastrada que corresponde a uma TV encontrada na rede."""
    if found.get("uuid"):
        tv = next((t for t in tvs if t.get("uuid") == found["uuid"]), None)
        if tv:
            return tv
    return next((t for t in tvs if t.get("host") == found["host"] and not t.get("uuid")), None)


def discover_tvs(timeout: float = 5) -> list:
    """Lista as TVs (Chromecast/Google TV) encontradas na rede."""
    found = _discover_mdns(timeout)
    if not found:
        found = _discover_scan()
    tvs = []
    for tv in found.values():
        tv["remote_kind"] = _remote_kind(tv["host"])
        tv["remote"] = tv["remote_kind"] is not None  # dá para ligar/desligar?
        known = _match(tv, config["tvs"])
        tv["tv_id"] = known["id"] if known else None
        tv["tv_name"] = tv_label(known) if known else None
        tvs.append(tv)
    # TVs com controle remoto (Android TV) primeiro
    tvs.sort(key=lambda t: (not t["remote"], t["name"].lower(), t["host"]))
    log.info("Busca de TVs: %s", ", ".join(f"{t['name'] or '?'} ({t['host']})" for t in tvs) or "nenhuma")
    return tvs


def relocate(tv: dict, found: Optional[list] = None) -> Optional[str]:
    """Garante que o IP da TV está certo. Se ela não responde no IP salvo, procura
    na rede pelo identificador (o IP pode mudar quando o roteador reinicia)."""
    if tv.get("screen"):
        return None  # computador com o player no navegador: não há Chromecast para achar
    host = tv.get("host", "")
    if host and _port_open(host, CAST_PORT, timeout=2):
        if not tv.get("uuid") or not tv.get("name"):
            info = _eureka(host)
            with _lock:
                tv["uuid"] = tv.get("uuid") or info["uuid"]
                tv["name"] = tv.get("name") or info["name"]
                if tv["uuid"]:
                    tv.pop("legacy", None)
                save_config()
        return host
    if found is None:
        found = discover_tvs()
    match = None
    if tv.get("uuid"):
        match = next((f for f in found if f.get("uuid") == tv["uuid"]), None)
    elif tv.get("legacy"):
        # TV vinda da versão antiga (sem identificador): só adota se sobrar
        # exatamente uma TV na rede que não é de outro cadastro (ou uma só com
        # controle remoto Android TV). TVs cadastradas à mão não são trocadas
        # sozinhas por outra.
        others = [t for t in config["tvs"] if t is not tv]
        free = [f for f in found if not _match(f, others) and f["host"] not in {t["host"] for t in others}]
        with_remote = [f for f in free if f.get("remote")]
        if len(free) == 1:
            match = free[0]
        elif len(with_remote) == 1:
            match = with_remote[0]
    if not match:
        log.warning("TV %s não respondeu em %s e não foi achada na rede", tv_label(tv), host or "(sem IP)")
        return None
    with _lock:
        tv["host"] = match["host"]
        tv["uuid"] = tv.get("uuid") or match.get("uuid", "")
        tv["name"] = tv.get("name") or match.get("name", "")
        if tv["uuid"]:
            tv.pop("legacy", None)
        save_config()
    log.info("TV %s: IP %s -> %s", tv_label(tv), host or "(sem IP)", match["host"])
    if tv["id"] in _runtimes:
        _runtimes[tv["id"]].reset()
    return match["host"]


# ---------------------------------------------------------------- Chromecast
class Caster:
    def __init__(self, tv_id: str) -> None:
        self.tv_id = tv_id
        self.lock = threading.RLock()  # um comando por vez em cada TV
        self.cast: Optional[pychromecast.Chromecast] = None
        self.dash: Optional[DashCastController] = None
        self.browser = None
        self.casting = False
        self.last_error = ""
        self._direct_timer: Optional[threading.Timer] = None

    @property
    def tv(self) -> dict:
        tv = find_tv(self.tv_id)
        if tv is None:
            raise RuntimeError("TV removida")
        return tv

    @staticmethod
    def _find(host: str):
        casts, browser = pychromecast.get_chromecasts(known_hosts=[host], timeout=10)
        casts = [c for c in casts if c.cast_info.host == host]
        if not casts:
            browser.stop_discovery()
            return None, None
        return casts[0], browser

    def _connect(self):
        if self.cast is not None:
            return self.cast
        tv = self.tv
        host = tv["host"] or relocate(tv)
        if not host:
            raise RuntimeError(f"{tv_label(tv)}: TV sem IP. Use 'Buscar TVs' no painel.")
        cast, browser = self._find(host)
        if cast is None:
            new = relocate(tv)  # o IP pode ter mudado
            if not new or new == host:
                raise RuntimeError(f"Chromecast não encontrado em {host}")
            cast, browser = self._find(new)
            if cast is None:
                raise RuntimeError(f"Chromecast não encontrado em {new}")
        self.browser = browser
        self.cast = cast
        try:
            self.cast.wait(timeout=15)
            self.dash = DashCastController()
            self.cast.register_handler(self.dash)
        except Exception:
            self._reset()
            raise
        return self.cast

    def _reset(self):
        cast, browser = self.cast, self.browser
        self.cast = self.dash = self.browser = None
        # Encerra a conexão ANTES da busca: sem isso, a thread do pychromecast fica
        # tentando reconectar sem parar (enche o log, a memória e a CPU).
        try:
            if cast:
                cast.disconnect(timeout=5)
        except Exception:
            pass
        try:
            if browser:
                browser.stop_discovery()
        except Exception:
            pass

    def _close_dashcast(self):
        """Fecha o DashCast se ele já estiver aberto. A página carregada com force=True
        toma o lugar do receptor, que deixa de ouvir: um segundo load_url se perderia e
        a TV ficaria com a tela preta."""
        if self.cast.app_id != APP_DASHCAST:
            return
        self.cast.quit_app()
        for _ in range(50):
            if self.cast.app_id != APP_DASHCAST:
                return
            time.sleep(0.1)
        log.warning("%s: o DashCast não fechou a tempo", tv_label(self.tv))

    def _open(self, url: str, reload_seconds: int):
        self._connect()
        self._close_dashcast()
        self.dash.load_url(url, force=True, reload_seconds=reload_seconds)

    def _load(self, url: str, reload_seconds: int = 0):
        try:
            self._open(url, reload_seconds)
        except Exception:
            # conexão caiu? tenta de novo do zero
            self._reset()
            self._open(url, reload_seconds)

    def play(self, start: int = 0):
        with self.lock:
            self._cancel_direct()
            try:
                self._connect()
                tv = self.tv
                self._load(f"{base_url(tv['host'])}/player?tv={tv['id']}&start={start}&t={int(time.time())}")
                self.casting = True
                self.last_error = ""
                log.info("%s: transmitindo player (início no item %s)", tv_label(tv), start)
            except Exception as e:  # noqa: BLE001
                self.last_error = str(e)
                log.exception("Falha ao transmitir")
                raise

    def open_direct(self, url: str, seconds: int, next_index: int):
        """Abre uma página diretamente na TV (para sites que não aceitam iframe)
        e volta para o player depois de `seconds`."""
        with self.lock:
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
        with self.lock:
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


# ---------------------------------------------------------------- controle remoto (energia)
_remote_loop = asyncio.new_event_loop()
threading.Thread(target=_remote_loop.run_forever, daemon=True).start()


class Remote:
    """Liga/desliga uma TV pelo protocolo Android TV Remote v2 (portas 6466/6467)."""

    kind = "androidtv"

    def __init__(self, tv_id: str) -> None:
        self.tv_id = tv_id
        self.remote: Optional[AndroidTVRemote] = None
        self.connected = False
        self.last_error = ""

    @property
    def tv(self) -> dict:
        tv = find_tv(self.tv_id)
        if tv is None:
            raise RuntimeError("TV removida")
        return tv

    def _run(self, coro, timeout=20):
        return asyncio.run_coroutine_threadsafe(coro, _remote_loop).result(timeout)

    def _new(self) -> AndroidTVRemote:
        return AndroidTVRemote("Sinalizacao Igreja", str(CERT), str(KEY), self.tv["host"], loop=_remote_loop)

    @property
    def paired(self) -> bool:
        tv = find_tv(self.tv_id)
        return bool(tv and tv.get("paired")) and CERT.exists() and KEY.exists()

    def disconnect(self):
        r, self.remote, self.connected = self.remote, None, False
        if r:
            try:
                _remote_loop.call_soon_threadsafe(r.disconnect)
            except Exception:
                pass

    async def _start_pairing(self):
        self.remote = self._new()
        await self.remote.async_generate_cert_if_missing()
        await self.remote.async_start_pairing()

    async def _finish_pairing(self, code: str):
        await self.remote.async_finish_pairing(code)
        with _lock:
            self.tv["paired"] = True
            save_config()
        self.remote.disconnect()
        self.remote = None

    def start_pairing(self):
        self.disconnect()
        self._run(self._start_pairing())

    def finish_pairing(self, code: str):
        self._run(self._finish_pairing(code.strip()))

    async def _ensure(self):
        if self.remote and self.connected:
            return self.remote
        if self.remote:
            self.remote.disconnect()  # não deixa a conexão velha tentando reconectar
        self.remote = self._new()
        await self.remote.async_generate_cert_if_missing()
        await self.remote.async_connect()
        self.remote.keep_reconnecting()
        self.connected = True
        return self.remote

    def is_on(self) -> Optional[bool]:
        if not self.paired:
            return None
        tv = self.tv
        # Em espera profunda a TV some da rede, mas a biblioteca guarda o último estado
        if not _port_open(tv["host"], REMOTE_PORT, timeout=1):
            self.connected = False
            self.last_error = "TV fora da rede (desligada ou em espera profunda)"
            return None
        try:
            r = self._run(self._ensure(), timeout=10)
            self.last_error = ""
            self._learn_mac(tv)
            return r.is_on
        except Exception as e:  # noqa: BLE001
            self.connected = False
            self.last_error = str(e)
            return None

    @staticmethod
    def _learn_mac(tv: dict):
        """Guarda o MAC com a TV ligada, para acordá-la depois por Wake-on-LAN."""
        if _tv_macs(tv):
            return
        mac = _mac_of(tv["host"])
        if mac:
            with _lock:
                tv["macs"] = [mac]
                save_config()

    def _wake(self) -> Optional[bool]:
        """Acorda a TV que saiu da rede. Devolve o estado dela (None = não acordou)."""
        for i in range(30):
            if i % 5 == 0:
                send_wol(self.tv)
            time.sleep(1)
            state = self.is_on()
            if state is not None:
                return state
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
        if state is None:
            if not on:
                return  # já está fora da rede
            state = self._wake()
            if state is None:
                raise RuntimeError("A TV está fora da rede e não acordou pelo Wake-on-LAN. Ligue pelo "
                                   "controle e confira a opção de manter a rede ativa em espera")
        if state != on:
            self._press("KEYCODE_WAKEUP" if on else "KEYCODE_SLEEP")
            time.sleep(3)
            # alguns modelos ignoram WAKEUP/SLEEP; usa POWER como reserva
            if self.is_on() not in (None, on):
                self._press("KEYCODE_POWER")
        log.info("%s %s", tv_label(self.tv), "ligada" if on else "desligada")


def _tv_macs(tv: dict) -> list:
    """MACs conhecidos da TV (o campo antigo "mac" também vale)."""
    macs = list(tv.get("macs") or [])
    if tv.get("mac") and tv["mac"] not in macs:
        macs.append(tv["mac"])
    return macs


def send_wol(tv: dict):
    """Wake-on-LAN para todos os MACs conhecidos da TV."""
    try:
        from wakeonlan import wake as _send  # wakeonlan 4+
    except ImportError:
        from wakeonlan import send_magic_packet

        def _send(mac, host, port):
            send_magic_packet(mac, ip_address=host, port=port)
    macs = _tv_macs(tv) or [m for m in [_mac_of(tv["host"])] if m]
    if not macs:
        raise RuntimeError("MAC da TV desconhecido: ligue a TV uma vez e pareie de novo")
    bcasts = ["255.255.255.255"]
    try:
        bcasts.append(server_ip(tv["host"]).rsplit(".", 1)[0] + ".255")
    except OSError:
        pass
    for _ in range(3):
        for b in bcasts:
            for mac in macs:
                try:
                    _send(mac, host=b, port=9)
                except OSError as e:
                    log.warning("Wake-on-LAN para %s via %s falhou: %s", mac, b, e)
        time.sleep(0.3)


class WebOsRemote:
    """Liga/desliga uma TV LG webOS: liga por Wake-on-LAN (com "Ligar via Wi-Fi"
    ativo na TV) e desliga pela API de rede do webOS. O pareamento é um aviso
    na tela da TV, aceito uma vez com o controle."""

    kind = "webos"

    def __init__(self, tv_id: str) -> None:
        self.tv_id = tv_id
        self.client: Optional[WebOsClient] = None
        self.last_error = ""

    @property
    def tv(self) -> dict:
        tv = find_tv(self.tv_id)
        if tv is None:
            raise RuntimeError("TV removida")
        return tv

    def _run(self, coro, timeout=20):
        return asyncio.run_coroutine_threadsafe(coro, _remote_loop).result(timeout)

    @property
    def paired(self) -> bool:
        tv = find_tv(self.tv_id)
        return bool(tv and tv.get("webos_key"))

    def _learn(self, c: WebOsClient):
        """Guarda a chave do pareamento e os MACs (para ligar por Wake-on-LAN).
        A TV pode ter dois (cabo e Wi-Fi), cada um com o seu IP: guarda todos."""
        tv = self.tv
        macs = _tv_macs(tv)
        for m in list(getattr(c, "_mac_addresses", {}).values()) + [_mac_of(tv["host"])]:
            m = (m or "").replace("-", ":").lower()
            if m and m not in macs:
                macs.append(m)
        if c.client_key != tv.get("webos_key") or macs != _tv_macs(tv):
            with _lock:
                tv["webos_key"] = c.client_key
                tv["macs"] = macs
                tv.pop("mac", None)
                tv["kind"] = "webos"
                save_config()

    async def _connect(self, key: Optional[str]) -> WebOsClient:
        host = self.tv["host"]
        if self.client is not None and (self.client.host != host or self.client.client_key != key):
            await self.client.disconnect()
            self.client = None
        if self.client is None:
            self.client = WebOsClient(host, client_key=key)
        await self.client.connect()
        self._learn(self.client)
        return self.client

    def disconnect(self):
        c, self.client = self.client, None
        if c:
            try:
                asyncio.run_coroutine_threadsafe(c.disconnect(), _remote_loop)
            except Exception:
                pass

    def start_pairing(self):
        """Pede o pareamento: a TV mostra um aviso; espera até ele ser aceito."""
        self.disconnect()
        try:
            self._run(self._connect(None), timeout=140)
        except Exception as e:  # noqa: BLE001
            self.disconnect()
            raise RuntimeError(f"Pareamento não aceito na TV ({e or 'tempo esgotado'})") from e
        log.info("%s pareada (LG webOS)", tv_label(self.tv))

    def finish_pairing(self, code: str):
        raise RuntimeError("TVs LG não usam código: aceite o aviso na tela da TV")

    def is_on(self) -> Optional[bool]:
        if not self.paired:
            return None
        host = self.tv["host"]
        if not any(_port_open(host, p, timeout=1) for p in WEBOS_PORTS):
            return False  # em espera, a rede da TV fica desligada
        try:
            c = self._run(self._connect(self.tv["webos_key"]), timeout=15)
            self.last_error = ""
            return bool(c.tv_state.is_on)
        except Exception as e:  # noqa: BLE001
            self.last_error = str(e)
            self.disconnect()
            return None

    def power(self, on: bool):
        if not self.paired:
            raise RuntimeError("TV ainda não pareada para ligar/desligar")
        name = tv_label(self.tv)
        if on:
            if self.is_on():
                return
            send_wol(self.tv)
            for _ in range(30):  # a TV leva alguns segundos para ligar a rede
                time.sleep(1)
                if self.is_on():
                    log.info("%s ligada (Wake-on-LAN)", name)
                    return
            raise RuntimeError("A TV não ligou pelo Wake-on-LAN. Confira se 'Ligar via Wi-Fi' "
                               "(ou 'Ligar via rede') está ativo nas configurações da LG")
        if self.is_on() is False:
            return
        c = self._run(self._connect(self.tv["webos_key"]), timeout=20)
        self._run(c.power_off(), timeout=20)
        self.disconnect()
        log.info("%s desligada (webOS)", name)

    def keep_awake(self) -> bool:
        """Tira a TV do protetor de tela. A LG trata a página transmitida como TV
        parada e liga o protetor em 2-3 min; uma tecla pela rede a acorda.
        Volume + e depois - deixa o volume como estava. True se acordou."""
        if not self.paired:
            return False
        host = self.tv["host"]
        if not any(_port_open(host, p, timeout=1) for p in WEBOS_PORTS):
            return False  # desligada/em espera: não é com o protetor
        c = self._run(self._connect(self.tv["webos_key"]), timeout=15)
        state = (c.tv_state.power_state or {}).get("state")
        if state != "Screen Saver":
            return False

        async def press():
            await c.button("VOLUMEUP")
            await asyncio.sleep(0.4)
            await c.button("VOLUMEDOWN")
        self._run(press(), timeout=15)
        log.info("%s: saiu do protetor de tela", tv_label(self.tv))
        return True


def tv_remote_kind(tv: dict) -> Optional[str]:
    """Tipo de controle de energia da TV (guardado depois da primeira vez)."""
    if tv.get("screen"):
        return None
    if tv.get("webos_key"):
        return "webos"
    if tv.get("paired"):
        return "androidtv"
    if tv.get("kind"):
        return tv["kind"]
    kind = _remote_kind(tv.get("host", ""))
    if kind:
        with _lock:
            tv["kind"] = kind
            save_config()
    return kind


class Runtime:
    """Conexões de uma TV (transmissão e controle de energia)."""

    def __init__(self, tv_id: str) -> None:
        self.tv_id = tv_id
        self.caster = Caster(tv_id)
        self._remote = None

    @property
    def remote(self):
        tv = find_tv(self.tv_id)
        kind = (tv_remote_kind(tv) if tv else None) or "androidtv"
        if self._remote is None or self._remote.kind != kind:
            if self._remote is not None:
                self._remote.disconnect()
            self._remote = WebOsRemote(self.tv_id) if kind == "webos" else Remote(self.tv_id)
        return self._remote

    def reset(self):
        self.caster._reset()
        if self._remote is not None:
            self._remote.disconnect()


_runtimes: dict = {}


def rt(tv_id: str) -> Runtime:
    with _lock:
        tv = find_tv(tv_id)
        if tv is None:
            raise HTTPException(404, "TV não encontrada")
        if tv.get("screen"):
            raise HTTPException(400, "Esta tela é um computador: abra o link do player nele, em tela cheia")
        if tv_id not in _runtimes:
            _runtimes[tv_id] = Runtime(tv_id)
        return _runtimes[tv_id]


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


_sched_last: dict = {}
_sched_busy: set = set()
_sched_retry: dict = {}  # TV -> quando tentar ligar de novo
SCHED_RETRY_SECONDS = 120


def _apply_schedule(tv_id: str, want: bool):
    try:
        r = rt(tv_id)
        name = tv_label(r.caster.tv)
        log.info("Agenda %s: %s", name, "ligar e transmitir" if want else "parar e desligar")
        if want:
            try:
                r.remote.power(True)
            except Exception as e:  # noqa: BLE001
                log.warning("%s: não liguei pelo controle: %s (tentando só transmitir)", name, e)
            time.sleep(8)
            try:
                r.caster.play(0)
            except Exception:
                _sched_retry[tv_id] = time.monotonic() + SCHED_RETRY_SECONDS
                log.warning("%s: não transmiti; tento de novo em %s s", name, SCHED_RETRY_SECONDS)
        else:
            r.caster.stop()
            time.sleep(2)
            r.remote.power(False)
    except Exception:
        log.exception("Erro na agenda")
    finally:
        _sched_busy.discard(tv_id)


def scheduler_loop():
    while True:
        try:
            for tv in list(config["tvs"]):
                tid, sched = tv["id"], tv["schedule"]
                if not sched.get("enabled") or tv.get("screen"):
                    _sched_last.pop(tid, None)
                    _sched_retry.pop(tid, None)
                    continue
                want = scheduled_on(datetime.now(), sched)
                # age só nas mudanças; ajustes manuais ficam valendo.
                # Cada TV em paralelo, para uma não atrasar a outra.
                retry = want and time.monotonic() >= _sched_retry.get(tid, float("inf"))
                if (want != _sched_last.get(tid) or retry) and tid not in _sched_busy:
                    _sched_last[tid] = want
                    _sched_retry.pop(tid, None)
                    _sched_busy.add(tid)
                    threading.Thread(target=_apply_schedule, args=(tid, want), daemon=True).start()
        except Exception:
            log.exception("Erro na agenda")
        time.sleep(30)


threading.Thread(target=scheduler_loop, daemon=True).start()


KEEP_AWAKE_SECONDS = 30


def keep_awake_loop():
    """Durante a transmissão (ou no horário da agenda), não deixa as LG no protetor de tela."""
    while True:
        time.sleep(KEEP_AWAKE_SECONDS)
        for tv in list(config["tvs"]):
            if not tv.get("webos_key") or tv.get("keep_awake") is False:
                continue
            try:
                r = rt(tv["id"])
                sched = tv.get("schedule", {})
                in_schedule = bool(sched.get("enabled")) and scheduled_on(datetime.now(), sched)
                if (r.caster.casting or in_schedule) and isinstance(r.remote, WebOsRemote):
                    r.remote.keep_awake()
            except Exception as e:  # noqa: BLE001
                log.debug("Manter %s acordada: %s", tv_label(tv), e)


threading.Thread(target=keep_awake_loop, daemon=True).start()


def _startup_check_tvs():
    """Confere o IP de cada TV. Sem nenhuma cadastrada e uma só na rede, cadastra ela."""
    try:
        found = discover_tvs()
        if not config["tvs"]:
            if len(found) == 1:
                f = found[0]
                with _lock:
                    config["tvs"].append(new_tv(f["host"], f["name"], f.get("uuid", "")))
                    save_config()
                log.info("TV %s (%s) encontrada e cadastrada", f["name"], f["host"])
            return
        for tv in list(config["tvs"]):
            relocate(tv, found)
    except Exception:
        log.exception("Erro ao procurar as TVs na rede")


threading.Thread(target=_startup_check_tvs, daemon=True).start()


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
    return {"version": sum(int(t.get("version", 0)) for t in config["tvs"])}


# ------------------------------------------------ TVs
class NewTV(BaseModel):
    host: str
    name: str = ""
    uuid: str = ""


class EditTV(BaseModel):
    name: str
    host: str


@app.get("/api/discover")
def api_discover():
    return {"tvs": discover_tvs()}


@app.post("/api/tvs")
def add_tv(t: NewTV):
    host = t.host.strip()
    if not host:
        raise HTTPException(400, "Informe o IP da TV")
    u = _norm_uuid(t.uuid)
    with _lock:
        dup = next((x for x in config["tvs"] if x["host"] == host or (u and x.get("uuid") == u)), None)
        if dup:
            raise HTTPException(409, f"Essa TV já está cadastrada como {tv_label(dup)}")
        tv = new_tv(host, t.name.strip(), u)
        config["tvs"].append(tv)
        save_config()
    if not tv["uuid"] or not tv["name"]:
        threading.Thread(target=relocate, args=(tv,), daemon=True).start()
    log.info("TV cadastrada: %s (%s)", tv_label(tv), host)
    return tv


class NewScreen(BaseModel):
    name: str


@app.post("/api/screens")
def add_screen(t: NewScreen):
    """Tela de computador (telão, projetor): abre o player no navegador, sem Chromecast."""
    name = t.name.strip()
    if not name:
        raise HTTPException(400, "Dê um nome para a tela")
    with _lock:
        tv = new_tv("", name)
        tv["screen"] = True
        config["tvs"].append(tv)
        save_config()
    log.info("Tela de computador cadastrada: %s", name)
    return tv


@app.put("/api/tvs/{tv_id}")
def edit_tv(tv_id: str, t: EditTV):
    with _lock:
        tv = tv_or_404(tv_id)
        tv["name"] = t.name.strip()
        host = "" if tv.get("screen") else t.host.strip()
        if host != tv["host"]:
            tv["host"], tv["uuid"] = host, ""  # outra TV? o identificador é lido de novo
            tv.pop("kind", None)
            tv.pop("macs", None)
            if tv_id in _runtimes:
                _runtimes[tv_id].reset()
            threading.Thread(target=relocate, args=(tv,), daemon=True).start()
        save_config()
    return tv


def _unused_media(srcs: set) -> None:
    """Apaga arquivos enviados que nenhuma TV usa mais."""
    used = {it["src"] for t in config["tvs"] for it in t["playlist"]}
    for src in srcs - used:
        if src.startswith("/media/"):
            f = MEDIA / src[len("/media/"):]
            if f.exists():
                f.unlink()


@app.delete("/api/tvs/{tv_id}")
def delete_tv(tv_id: str):
    with _lock:
        tv = tv_or_404(tv_id)
        r = _runtimes.pop(tv_id, None)
        if r:
            r.reset()
        config["tvs"].remove(tv)
        save_config()
        _unused_media({it["src"] for it in tv["playlist"]})
    log.info("TV removida: %s", tv_label(tv))
    return {"ok": True}


class CopyFrom(BaseModel):
    from_tv: str


@app.post("/api/tvs/{tv_id}/copy")
def copy_playlist(tv_id: str, c: CopyFrom):
    """Substitui a playlist desta TV por uma cópia da playlist de outra."""
    with _lock:
        tv, src = tv_or_404(tv_id), tv_or_404(c.from_tv)
        old = {it["src"] for it in tv["playlist"]}
        tv["playlist"] = [{**_copy(it), "id": uuid.uuid4().hex[:10]} for it in src["playlist"]]
        touch(tv)
        _unused_media(old)
    return tv


# ------------------------------------------------ playlist de cada TV
@app.get("/api/tvs/{tv_id}/playlist")
def get_playlist(tv_id: str):
    tv = tv_or_404(tv_id)
    return {"version": tv["version"], "playlist": tv["playlist"]}


@app.get("/api/tvs/{tv_id}/version")
def get_tv_version(tv_id: str):
    return {"version": tv_or_404(tv_id)["version"]}


class Item(BaseModel):
    type: str  # video | image | page | youtube
    src: str
    title: str = ""
    duration: int = 15
    direct: bool = False
    enabled: bool = True


@app.post("/api/tvs/{tv_id}/items")
def add_item(tv_id: str, item: Item):
    with _lock:
        tv = tv_or_404(tv_id)
        d = item.model_dump()
        d["id"] = uuid.uuid4().hex[:10]
        tv["playlist"].append(d)
        touch(tv)
    return d


@app.put("/api/tvs/{tv_id}/items/{item_id}")
def update_item(tv_id: str, item_id: str, item: Item):
    with _lock:
        tv = tv_or_404(tv_id)
        for i, it in enumerate(tv["playlist"]):
            if it["id"] == item_id:
                tv["playlist"][i] = {**item.model_dump(), "id": item_id}
                touch(tv)
                return tv["playlist"][i]
    raise HTTPException(404)


@app.delete("/api/tvs/{tv_id}/items/{item_id}")
def delete_item(tv_id: str, item_id: str):
    with _lock:
        tv = tv_or_404(tv_id)
        item = next((it for it in tv["playlist"] if it["id"] == item_id), None)
        if not item:
            raise HTTPException(404)
        tv["playlist"].remove(item)
        touch(tv)
        _unused_media({item["src"]})
    return {"ok": True}


class Order(BaseModel):
    ids: list


@app.post("/api/tvs/{tv_id}/order")
def reorder(tv_id: str, order: Order):
    with _lock:
        tv = tv_or_404(tv_id)
        by_id = {it["id"]: it for it in tv["playlist"]}
        tv["playlist"] = [by_id[i] for i in order.ids if i in by_id] + [
            it for it in tv["playlist"] if it["id"] not in order.ids
        ]
        touch(tv)
    return {"ok": True}


@app.post("/api/tvs/{tv_id}/upload")
async def upload(tv_id: str, file: UploadFile = File(...)):
    tv_or_404(tv_id)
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
        tv = tv_or_404(tv_id)
        d = {"id": uuid.uuid4().hex[:10], "type": kind, "src": f"/media/{safe}", "title": name,
             "duration": 10, "direct": False, "enabled": True}
        tv["playlist"].append(d)
        touch(tv)
    return d


class Schedule(BaseModel):
    enabled: bool
    rules: list


@app.put("/api/tvs/{tv_id}/schedule")
def set_schedule(tv_id: str, s: Schedule):
    with _lock:
        tv = tv_or_404(tv_id)
        tv["schedule"] = s.model_dump()
        save_config()
    return tv["schedule"]


# ------------------------------------------------ controle de cada TV
@app.get("/api/tvs/{tv_id}/status")
def status(tv_id: str):
    tv = tv_or_404(tv_id)
    if tv.get("screen"):
        ips = _server_ips()
        return {
            "screen": True,
            "server": base_url(),
            "links": [f"http://{ip}:{PORT}/player?tv={tv_id}&tela=1" for ip in ips],
            "live_mode": tv.get("live_mode", "auto"),
        }
    r = rt(tv_id)
    return {
        "tv_host": tv["host"],
        "server": base_url(tv["host"]),
        "paired": r.remote.paired,
        # controle de energia pela rede: "androidtv" (Google TV), "webos" (LG) ou None
        "remote_kind": tv_remote_kind(tv),
        "has_remote": r.remote.paired or tv_remote_kind(tv) is not None,
        "tv_on": r.remote.is_on(),
        "remote_error": r.remote.last_error,
        "cast": r.caster.status(),
        "schedule_now": scheduled_on(datetime.now(), tv["schedule"]),
        "schedule_enabled": tv["schedule"].get("enabled", False),
    }


def _wrap(fn, *a):
    try:
        fn(*a)
        return {"ok": True}
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, str(e))


@app.post("/api/tvs/{tv_id}/play")
def api_play(tv_id: str, start: int = 0):
    return _wrap(rt(tv_id).caster.play, start)


@app.post("/api/tvs/{tv_id}/stop")
def api_stop(tv_id: str):
    _sched_retry.pop(tv_id, None)  # parou à mão: a agenda não insiste
    return _wrap(rt(tv_id).caster.stop)


@app.post("/api/tvs/{tv_id}/power/{state}")
def api_power(tv_id: str, state: str):
    if state != "on":
        _sched_retry.pop(tv_id, None)
    return _wrap(rt(tv_id).remote.power, state == "on")


@app.post("/api/tvs/{tv_id}/pair/start")
def pair_start(tv_id: str):
    return _wrap(rt(tv_id).remote.start_pairing)


class Code(BaseModel):
    code: str


@app.post("/api/tvs/{tv_id}/pair/finish")
def pair_finish(tv_id: str, c: Code):
    return _wrap(rt(tv_id).remote.finish_pairing, c.code)


class Direct(BaseModel):
    url: str
    seconds: int
    next_index: int



# ------------------------------------------------ culto ao vivo (servidor MediaMTX)
# O OBS manda uma segunda saída para o MediaMTX, que repassa o vídeo sem converter.
# O player da TV toca por WebRTC (menor atraso) ou LL-HLS e, sem sinal, pela live do YouTube.
LIVE_API = os.environ.get("ITAFLIX_LIVE_API", "http://127.0.0.1:9997")
LIVE_PATH = os.environ.get("ITAFLIX_LIVE_PATH", "ao-vivo")              # o que o OBS envia (AAC)
LIVE_PATH_TV = os.environ.get("ITAFLIX_LIVE_PATH_TV", "ao-vivo-tv")     # mesma imagem, áudio Opus (WebRTC)
LIVE_HLS_PORT = int(os.environ.get("ITAFLIX_LIVE_HLS_PORT", "8091"))
LIVE_WEBRTC_PORT = int(os.environ.get("ITAFLIX_LIVE_WEBRTC_PORT", "8092"))
LIVE_MODES = ("off", "auto", "on")
_live_cache = {"t": 0.0, "v": (False, False)}


def _path_ready(name: str) -> bool:
    import urllib.request
    try:
        with urllib.request.urlopen(f"{LIVE_API}/v3/paths/get/{name}", timeout=1) as r:
            return bool(json.loads(r.read().decode("utf-8")).get("ready"))
    except Exception:
        return False  # sem sinal, ou MediaMTX não instalado neste computador


def live_ready() -> tuple:
    """(sinal do OBS chegando?, versão para WebRTC pronta?), com cache de 2 s."""
    now = time.monotonic()
    if now - _live_cache["t"] > 2:
        main_ok = _path_ready(LIVE_PATH)
        _live_cache["v"] = (main_ok, main_ok and _path_ready(LIVE_PATH_TV))
        _live_cache["t"] = now
    return _live_cache["v"]


@app.get("/api/live")
def get_live(tv: str = ""):
    ready, tv_ready = live_ready()
    t = find_tv(tv) if tv else None
    return {
        "ready": ready,
        "webrtc_ready": tv_ready and bool(config["live"].get("webrtc", True)),
        "mode": (t or {}).get("live_mode", "auto"),
        "rotation": (t or {}).get("rotation", 0),
        "youtube": config["live"].get("youtube", ""),
        "path": LIVE_PATH,
        "path_tv": LIVE_PATH_TV,
        "hls_port": LIVE_HLS_PORT,
        "webrtc_port": LIVE_WEBRTC_PORT,
    }


class LiveSettings(BaseModel):
    youtube: str = ""
    webrtc: bool = True


@app.put("/api/live")
def put_live(s: LiveSettings):
    with _lock:
        config["live"]["youtube"] = s.youtube.strip()
        config["live"]["webrtc"] = s.webrtc
        save_config()
    return config["live"]


class LiveMode(BaseModel):
    mode: str


class Rotation(BaseModel):
    rotation: int


@app.put("/api/tvs/{tv_id}/rotation")
def put_rotation(tv_id: str, r: Rotation):
    if r.rotation not in (0, 90, 180, 270):
        raise HTTPException(400, "Orientação inválida")
    with _lock:
        tv = tv_or_404(tv_id)
        tv["rotation"] = r.rotation
        save_config()
    log.info("Orientação de %s: %s°", tv_label(tv), r.rotation)
    return {"ok": True}


@app.put("/api/live/all")
def put_all_live(m: LiveMode):
    """Chave geral: todas as TVs e telas de uma vez."""
    if m.mode not in LIVE_MODES:
        raise HTTPException(400, "Modo inválido")
    with _lock:
        for tv in config["tvs"]:
            tv["live_mode"] = m.mode
        save_config()
    log.info("Ao vivo em todas as telas: %s", m.mode)
    return {"ok": True}


@app.put("/api/tvs/{tv_id}/live")
def put_tv_live(tv_id: str, m: LiveMode):
    if m.mode not in LIVE_MODES:
        raise HTTPException(400, "Modo inválido")
    with _lock:
        tv = tv_or_404(tv_id)
        tv["live_mode"] = m.mode
        save_config()
    log.info("Ao vivo em %s: %s", tv_label(tv), m.mode)
    return {"ok": True}


@app.post("/api/tvs/{tv_id}/direct")
def api_direct(tv_id: str, d: Direct):
    return _wrap(rt(tv_id).caster.open_direct, d.url, d.seconds, d.next_index)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=PORT)
