# -*- coding: utf-8 -*-
"""
Servidor local leve CineLocal com streaming de alta velocidade (HTTP 206 Range Requests)
e integração com VLC para reprodução de formatos avançados (Dolby TrueHD, AC3 5.1, DTS).
"""

import http.server
import socketserver
import atexit
import copy
import gzip
import hashlib
import io
import ipaddress
import math
import os
import sys
import socket
import webbrowser
import json
import urllib.parse
import urllib.request
import subprocess
import re
import shutil
import time
import threading
import queue
from datetime import datetime

PORT = 8000
APP_DIR = os.path.dirname(os.path.abspath(__file__))
MOVIES_DIR = os.path.dirname(APP_DIR)
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from atualizar_catalogo import build_catalog, parse_srt
from tools_manager import TOOLS_STATE, run_catalog_update, run_tmdb_enricher, run_audio_optimizer
import m3u_catalog

PORTABLE_VLC = os.path.join(APP_DIR, "vlc", "vlc.exe")
SYSTEM_VLC = r"C:\Program Files\VideoLAN\VLC\vlc.exe"

TORRENT_PROC = None

def ensure_torrent_engine():
    """Garante que a engine de streaming BitTorrent/WebTorrent em Node.js esteja ativa na porta 8888."""
    global TORRENT_PROC
    try:
        req = urllib.request.Request("http://127.0.0.1:8888/api/torrent/health")
        with urllib.request.urlopen(req, timeout=0.8) as res:
            if res.status == 200:
                return True
    except Exception:
        pass

    node_bin = shutil.which("node")
    if not node_bin:
        log_event("⚠️", "TORRENT", "Node.js não encontrado no PATH para executar a engine de torrent")
        return False

    script_path = os.path.join(APP_DIR, "torrent", "engine.mjs")
    if not os.path.exists(script_path):
        log_event("⚠️", "TORRENT", f"Arquivo não encontrado: {script_path}")
        return False

    try:
        TORRENT_PROC = subprocess.Popen(
            [node_bin, script_path],
            cwd=APP_DIR,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL
        )
        log_event("⚡", "TORRENT", "Engine de Streaming BitTorrent iniciada em segundo plano (porta 8888)")
        for _ in range(15):
            time.sleep(0.2)
            try:
                req = urllib.request.Request("http://127.0.0.1:8888/api/torrent/health")
                with urllib.request.urlopen(req, timeout=0.8) as res:
                    if res.status == 200:
                        return True
            except Exception:
                pass
        return True
    except Exception as e:
        log_event("❌", "TORRENT", f"Falha ao iniciar engine de torrent: {e}")
        return False

def cleanup_torrent_engine():
    """Encerra a engine de torrent ao fechar o servidor CineLocal."""
    global TORRENT_PROC
    if TORRENT_PROC and TORRENT_PROC.poll() is None:
        try:
            TORRENT_PROC.terminate()
            TORRENT_PROC.wait(timeout=2)
        except Exception:
            pass

atexit.register(cleanup_torrent_engine)

AUDIO_CACHE = {}
AUDIO_INFO_CACHE = {}
_CLIENT_ACTIVITY_CACHE = {}

def should_log_activity(key, window_seconds=12):
    """Evita flooding de logs em requisições repetidas num intervalo curto."""
    now = time.time()
    last = _CLIENT_ACTIVITY_CACHE.get(key, 0)
    if now - last > window_seconds:
        _CLIENT_ACTIVITY_CACHE[key] = now
        return True
    return False

def log_event(icon, tag, message):
    """Exibe logs limpos e padronizados com timestamp e emojis."""
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] {icon}  {tag:<13} {message}")

def get_system_videos_dir():
    """Retorna a pasta padrao de Videos do sistema operacional (Windows, Linux, macOS)."""
    home = os.path.expanduser("~")
    if sys.platform == "win32":
        user_profile = os.environ.get("USERPROFILE", home)
        return os.path.join(user_profile, "Videos")
    elif sys.platform == "darwin":
        return os.path.join(home, "Movies")
    else:
        return os.environ.get("XDG_VIDEOS_DIR", os.path.join(home, "Videos"))

USER_CINELOCAL_DIR = os.path.join(get_system_videos_dir(), "CineLocal")

def ensure_videos_junction():
    """Garante que a pasta 'Vídeos' dentro de media/filmes aponte para a pasta nativa de Vídeos do usuário."""
    try:
        videos_sys = USER_CINELOCAL_DIR
        os.makedirs(videos_sys, exist_ok=True)
        junction_path = os.path.join(MOVIES_DIR, "media", "filmes", "Vídeos")
        if not os.path.exists(junction_path):
            if sys.platform == "win32":
                import _winapi
                _winapi.CreateJunction(videos_sys, junction_path)
            else:
                os.symlink(videos_sys, junction_path)
    except Exception:
        pass

def safe_resolve_media_path(base_dir, req_path):
    """
    Resolve com segurança um caminho de mídia relativo garantindo que ele
    permaneça estritamente contido dentro do diretório 'media' (proteção contra Path Traversal).
    Retorna o caminho canônico absoluto ou None se for inválido/malicioso.
    """
    if not req_path:
        return None
    try:
        unquoted = urllib.parse.unquote(str(req_path)).strip()
        normalized = unquoted.replace('\\', '/')
        parts = [p for p in normalized.split('/') if p and p != '.']
        
        # Remove prefixo legítimo '../' gerado pelo frontend em /app/
        if parts and parts[0] == '..':
            parts.pop(0)
            
        # Todo caminho de mídia deve obrigatoriamente iniciar com a pasta 'media'
        if not parts or parts[0] != 'media':
            return None
            
        # Bloqueia se houver '..' ou pontos extras/colons em qualquer segmento
        for p in parts:
            if '..' in p or ':' in p or '\x00' in p:
                return None
                
        safe_rel = os.path.join(*parts)
        real_media_base = os.path.realpath(os.path.join(base_dir, 'media'))
        real_videos_base = os.path.realpath(USER_CINELOCAL_DIR)
        full_path = os.path.realpath(os.path.abspath(os.path.join(base_dir, safe_rel)))
        
        # Garante que o caminho final resolvido está estritamente dentro de media/ ou da pasta CineLocal de Vídeos do SO
        if (full_path == real_media_base or full_path.startswith(real_media_base + os.sep) or
            full_path == real_videos_base or full_path.startswith(real_videos_base + os.sep)):
            return full_path
        return None
    except Exception as e:
        log_event("⚠️", "SEGURANÇA", f"Tentativa de path traversal rejeitada: {req_path} ({e})")
        return None

def _is_blocked_ip(ip_obj):
    """Retorna True se o endereço IP for privado, loopback, link-local, multicast ou reservado."""
    mapped = getattr(ip_obj, "ipv4_mapped", None)
    if mapped is not None:
        ip_obj = mapped
    return (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )

def is_safe_url(raw_url, allow_local_torrent=False):
    """
    Valida URLs externas contra SSRF e protocolos perigosos (file://, pipe:, etc.).
    Quando allow_local_torrent=True, permite exclusivamente o endpoint local /webtorrent/ nas portas esperadas.
    Retorna (ok, mensagem_erro, status_http).
    """
    if not isinstance(raw_url, str):
        return (False, "URL inválida", 400)
    cleaned = raw_url.strip()
    if not cleaned or any(ch in cleaned for ch in ("\r", "\n", "\x00")) or cleaned.startswith("-"):
        return (False, "URL inválida", 400)

    try:
        parsed = urllib.parse.urlparse(cleaned)
    except Exception:
        return (False, "URL inválida", 400)

    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        return (False, "Protocolo não permitido", 403)

    hostname = (parsed.hostname or "").strip().lower()
    if not hostname:
        return (False, "Host ausente na URL", 400)

    try:
        port = parsed.port
    except ValueError:
        return (False, "Porta inválida na URL", 400)
    if port is None:
        port = 443 if scheme == "https" else 80

    if allow_local_torrent:
        allowed_hosts = {"localhost", "127.0.0.1", "::1"}
        try:
            allowed_hosts.add(get_local_ip().lower())
        except Exception:
            pass
        if hostname in allowed_hosts and port in (8888, PORT) and parsed.path.startswith("/webtorrent/"):
            return (True, "", 200)

    if hostname == "localhost" or hostname.endswith(".local") or hostname.endswith(".internal"):
        return (False, "Acesso a hosts locais não permitido", 403)

    try:
        ip_obj = ipaddress.ip_address(hostname)
        if _is_blocked_ip(ip_obj):
            return (False, "Acesso a endereços privados/locais bloqueado", 403)
        return (True, "", 200)
    except ValueError:
        pass

    dns_key = (hostname, port)
    now_dns = time.time()
    with _DNS_SAFE_LOCK:
        cached_dns = _DNS_SAFE_CACHE.get(dns_key)
        if cached_dns and (now_dns - cached_dns["ts"]) < 300:
            return cached_dns["val"]

    try:
        infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, OSError):
        return (False, "Host não resolvido", 502)

    if not infos:
        return (False, "Host não resolvido", 502)

    for info in infos:
        ip_str = info[4][0].split("%")[0]
        try:
            ip_obj = ipaddress.ip_address(ip_str)
        except ValueError:
            return (False, "Endereço IP inválido", 403)
        if _is_blocked_ip(ip_obj):
            res_dns = (False, "Acesso a endereços privados/locais bloqueado", 403)
            with _DNS_SAFE_LOCK:
                if len(_DNS_SAFE_CACHE) >= 512:
                    _DNS_SAFE_CACHE.pop(next(iter(_DNS_SAFE_CACHE)))
                _DNS_SAFE_CACHE[dns_key] = {"ts": now_dns, "val": res_dns}
            return res_dns

    res_dns = (True, "", 200)
    with _DNS_SAFE_LOCK:
        if len(_DNS_SAFE_CACHE) >= 512:
            _DNS_SAFE_CACHE.pop(next(iter(_DNS_SAFE_CACHE)))
        _DNS_SAFE_CACHE[dns_key] = {"ts": now_dns, "val": res_dns}
    return res_dns

class SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Bloqueia redirecionamentos HTTP para protocolos não permitidos ou IPs internos."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved_url = urllib.parse.urljoin(req.full_url, newurl)
        ok, err_msg, _ = is_safe_url(resolved_url, allow_local_torrent=False)
        if not ok:
            raise urllib.error.URLError(f"BLOQUEADO: {err_msg}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)

def resolve_allowed_folder(folder_path=""):
    """Garante que o diretório solicitado pertence estritamente às pastas permitidas do CineLocal."""
    real_videos = os.path.realpath(USER_CINELOCAL_DIR)
    real_media = os.path.realpath(os.path.join(MOVIES_DIR, "media"))

    if not folder_path:
        os.makedirs(USER_CINELOCAL_DIR, exist_ok=True)
        return os.path.realpath(USER_CINELOCAL_DIR)

    if not isinstance(folder_path, str) or "\x00" in folder_path or not folder_path.strip():
        log_event("⚠️", "SEGURANÇA", "Caminho de pasta inválido rejeitado")
        return None

    try:
        real_target = os.path.realpath(os.path.abspath(folder_path))
    except Exception:
        return None

    in_videos = real_target == real_videos or real_target.startswith(real_videos + os.sep)
    in_media = real_target == real_media or real_target.startswith(real_media + os.sep)
    if (in_videos or in_media) and os.path.isdir(real_target):
        return real_target

    log_event("⚠️", "SEGURANÇA", f"Acesso a pasta fora da biblioteca bloqueado: {folder_path}")
    return None

def _is_under_dir(real_target, real_base):
    return real_target == real_base or real_target.startswith(real_base + os.sep)

def is_allowed_static_path(real_target, raw_req_path):
    """Restringe arquivos estáticos servidos pelo SimpleHTTPRequestHandler (bloqueia .git, código-fonte e dados privados)."""
    if not isinstance(raw_req_path, str) or "\x00" in raw_req_path:
        return False

    clean_path = urllib.parse.unquote(raw_req_path.split("?", 1)[0]).replace("\\", "/")
    if "\x00" in clean_path:
        return False

    raw_segments = [s for s in clean_path.split("/") if s]
    if any(seg == ".." or seg.startswith(".") for seg in raw_segments):
        return False

    real_media = os.path.realpath(os.path.join(MOVIES_DIR, "media"))
    real_user_videos = os.path.realpath(USER_CINELOCAL_DIR)
    real_app = os.path.realpath(APP_DIR)
    real_torrent_cache = os.path.realpath(os.path.join(APP_DIR, "data", "torrent_cache"))

    for root_dir in (real_media, real_user_videos):
        if _is_under_dir(real_target, root_dir):
            rel = os.path.relpath(real_target, root_dir)
            if rel == ".":
                return False
            if any(part.startswith(".") for part in rel.split(os.sep)):
                return False
            return True

    if _is_under_dir(real_target, real_torrent_cache):
        rel = os.path.relpath(real_target, real_torrent_cache)
        if rel == "." or any(part.startswith(".") for part in rel.split(os.sep)):
            return False
        ext = os.path.splitext(real_target)[1].lower()
        return ext in {".srt", ".vtt"}

    if os.path.dirname(real_target) == real_app:
        basename = os.path.basename(real_target).lower()
        if basename.startswith("."):
            return False
        ext = os.path.splitext(basename)[1]
        allowed_exts = {
            ".html", ".css", ".js", ".png", ".jpg", ".jpeg",
            ".webp", ".ico", ".svg", ".woff", ".woff2", ".ttf"
        }
        return ext in allowed_exts or basename in {"manifest.json", "iptv_verified.json"}

    return False

def get_ffmpeg_bin():
    """Localiza o FFmpeg na pasta app/bin, no PATH do sistema ou em caminhos padroes."""
    local_bin = os.path.join(APP_DIR, "bin", "ffmpeg.exe")
    if os.path.exists(local_bin):
        return local_bin
    system_bin = shutil.which("ffmpeg")
    if system_bin:
        return system_bin
    for candidate in [
        r"C:\ffmpeg\bin\ffmpeg.exe",
        r"C:\Program Files\ffmpeg\bin\ffmpeg.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet\Links\ffmpeg.exe"),
        "/usr/bin/ffmpeg",
        "/usr/local/bin/ffmpeg",
        "/opt/homebrew/bin/ffmpeg",
        "/snap/bin/ffmpeg"
    ]:
        if os.path.exists(candidate):
            return candidate
    return None

_H264_ENCODER_LOCK = threading.Lock()
_H264_ENCODER_CACHE = {}
_SCALE_1080P_FILTER = "scale='trunc(min(1920,iw)/2)*2':-2"
_LIBX264_ARGS = [
    "-vf", _SCALE_1080P_FILTER,
    "-c:v", "libx264",
    "-preset", "ultrafast",
    "-tune", "zerolatency",
    "-crf", "23",
    "-pix_fmt", "yuv420p",
]

def get_best_h264_encoder_args(ffmpeg_bin):
    """Seleciona e cacheia o melhor encoder H.264 funcional (GPU NVENC/QSV/AMF ou libx264)."""
    if not ffmpeg_bin:
        return ("libx264", list(_LIBX264_ARGS))
    with _H264_ENCODER_LOCK:
        cached = _H264_ENCODER_CACHE.get(ffmpeg_bin)
        if cached is not None:
            return (cached[0], list(cached[1]))

    candidates = [
        ("h264_nvenc", ["-vf", _SCALE_1080P_FILTER, "-c:v", "h264_nvenc", "-preset", "p1", "-tune", "ll", "-rc", "vbr", "-b:v", "6M", "-maxrate", "8M", "-pix_fmt", "yuv420p"]),
        ("h264_qsv", ["-vf", _SCALE_1080P_FILTER, "-c:v", "h264_qsv", "-preset", "veryfast", "-b:v", "6M", "-maxrate", "8M", "-pix_fmt", "yuv420p"]),
        ("h264_amf", ["-vf", _SCALE_1080P_FILTER, "-c:v", "h264_amf", "-quality", "speed", "-rc", "vbr_peak", "-b:v", "6M", "-maxrate", "8M", "-pix_fmt", "yuv420p"]),
    ]

    selected = ("libx264", _LIBX264_ARGS)
    for name, args in candidates:
        test_cmd = [
            ffmpeg_bin,
            "-hide_banner",
            "-loglevel", "error",
            "-f", "lavfi",
            "-i", "color=c=black:s=256x144:d=0.1:r=24",
            "-frames:v", "2",
            *args,
            "-f", "mp4",
            "-movflags", "frag_keyframe+empty_moov+default_base_moof",
            "pipe:1",
        ]
        try:
            res = subprocess.run(test_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5)
            if res.returncode == 0 and len(res.stdout) > 0:
                selected = (name, args)
                break
        except Exception:
            continue

    with _H264_ENCODER_LOCK:
        _H264_ENCODER_CACHE[ffmpeg_bin] = (selected[0], list(selected[1]))
    return (selected[0], list(selected[1]))

def _cleanup_proc(proc):
    if not proc:
        return
    try:
        proc.kill()
    except Exception:
        pass
    try:
        proc.wait(timeout=1)
    except Exception:
        pass

def _start_ffmpeg_and_read_first(cmd):
    """Inicia FFmpeg, drena stderr em background (sem deadlock de pipe) e lê o primeiro bloco."""
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL)
    err_chunks = []
    err_len = [0]

    def _drain_stderr():
        try:
            while True:
                data = proc.stderr.read(1024)
                if not data:
                    break
                if err_len[0] < 4096:
                    take = data[: 4096 - err_len[0]]
                    err_chunks.append(take)
                    err_len[0] += len(take)
        except Exception:
            pass

    t_err = threading.Thread(target=_drain_stderr, daemon=True)
    t_err.start()
    first_chunk = proc.stdout.read(65536) if proc.stdout else b""
    return proc, first_chunk, err_chunks, t_err

def get_best_audio_stream(movie_path):
    if movie_path in AUDIO_CACHE:
        return AUDIO_CACHE[movie_path]
    ffmpeg_bin = get_ffmpeg_bin()
    if not ffmpeg_bin:
        return "1"
    try:
        res = subprocess.run([ffmpeg_bin, "-i", movie_path], capture_output=True, text=True, encoding="utf-8", errors="ignore", timeout=15)
        lines = res.stderr.split("\n")
        por_streams = []
        all_audio_streams = []
        for l in lines:
            m = re.search(r"Stream #0:(\d+)(?:\(([a-zA-Z]+)\))?.*?: Audio:", l)
            if m:
                idx = m.group(1)
                lang = (m.group(2) or "und").lower()
                all_audio_streams.append(idx)
                if lang in ("por", "pob", "pt", "bra"):
                    por_streams.append(idx)
        best = por_streams[0] if por_streams else (all_audio_streams[0] if all_audio_streams else "1")
        AUDIO_CACHE[movie_path] = best
        return best
    except Exception:
        return "1"

def get_audio_streams_info(movie_path):
    """Detecta as faixas de áudio disponíveis no vídeo via FFmpeg e calcula a duração total em segundos."""
    if movie_path in AUDIO_INFO_CACHE:
        return AUDIO_INFO_CACHE[movie_path]
    ffmpeg_bin = get_ffmpeg_bin()
    if not ffmpeg_bin or not os.path.exists(movie_path):
        return {"streams": [], "duration": 0}
    try:
        res = subprocess.run(
            [ffmpeg_bin, "-i", movie_path],
            capture_output=True, text=True, encoding="utf-8", errors="ignore",
            timeout=15
        )
        duration_sec = 0.0
        dur_match = re.search(r"Duration:\s*(\d+):(\d+):(\d+\.?\d*)", res.stderr)
        if dur_match:
            h, m, s = int(dur_match.group(1)), int(dur_match.group(2)), float(dur_match.group(3))
            duration_sec = round(h * 3600 + m * 60 + s, 2)

        streams = []
        for line in res.stderr.split("\n"):
            m = re.search(r"Stream #0:(\d+)(?:\(([a-zA-Z]+)\))?.*?: Audio: (.*)", line)
            if m:
                idx = int(m.group(1))
                lang = (m.group(2) or "und").lower()
                details = m.group(3).strip()
                
                if lang in ("por", "pob", "pt", "bra"):
                    lang_label = "Português (Dublado)"
                elif lang in ("eng", "en"):
                    lang_label = "Inglês (Original)"
                elif lang in ("spa", "es"):
                    lang_label = "Espanhol"
                elif lang in ("jpn", "ja"):
                    lang_label = "Japonês"
                elif lang in ("fra", "fr"):
                    lang_label = "Francês"
                else:
                    lang_label = f"Áudio ({lang.upper()})"
                
                channels = "Estéreo"
                if "5.1" in details or "6 channels" in details:
                    channels = "5.1 Surround"
                elif "7.1" in details or "8 channels" in details:
                    channels = "7.1 Surround"
                
                streams.append({
                    "index": idx,
                    "language": lang,
                    "label": f"{lang_label} • {channels}",
                    "details": details
                })
        result = {"streams": streams, "duration": duration_sec}
        if duration_sec > 0:
            AUDIO_INFO_CACHE[movie_path] = result
        return result
    except Exception as e:
        print(f"Erro ao extrair audio_info: {e}")
        return {"streams": [], "duration": 0}

def download_online_subtitle(video_rel, query_title, imdb_id=None, season=None, episode=None):
    """Busca e baixa automaticamente legendas em pt-BR via OpenSubtitles/Cinemeta (suporta arquivos locais e streams de torrent)."""
    is_torrent = not video_rel or video_rel.startswith('webtorrent') or video_rel.startswith('torrent') or not safe_resolve_media_path(MOVIES_DIR, video_rel)
    
    if is_torrent:
        target_dir = os.path.join(APP_DIR, "data", "torrent_cache")
        os.makedirs(target_dir, exist_ok=True)
        safe_name = re.sub(r'[^\w\s-]', '', query_title or 'torrent_stream').strip()
        base_name = safe_name or 'torrent_stream'
        sub_filename = f"{base_name}.pt.srt"
        sub_path = os.path.join(target_dir, sub_filename)
    else:
        full_video_path = safe_resolve_media_path(MOVIES_DIR, video_rel)
        if not full_video_path or not os.path.exists(full_video_path):
            return {"success": False, "message": "Arquivo de vídeo não encontrado no disco"}
        target_dir = os.path.dirname(full_video_path)
        base_name = os.path.splitext(os.path.basename(full_video_path))[0]
        sub_filename = f"{base_name}.pt.srt"
        sub_path = os.path.join(target_dir, sub_filename)

    # 1. Tenta identificar IMDb ID caso não venha informado ou venha como URL
    if imdb_id:
        m = re.search(r'(tt\d+)', str(imdb_id))
        imdb_id = m.group(1) if m else None

    if not imdb_id:
        try:
            clean_title = re.sub(r'\s*\(\d{4}\).*', '', query_title).strip()
            search_type = "series" if (season is not None and episode is not None) else "movie"
            search_url = f"https://v3-cinemeta.strem.io/catalog/{search_type}/top/search={urllib.parse.quote(clean_title)}.json"
            req = urllib.request.Request(search_url, headers={'User-Agent': 'Mozilla/5.0 (CineLocal/2.4)'})
            with urllib.request.urlopen(req, timeout=6) as res:
                data = json.loads(res.read().decode('utf-8'))
                metas = data.get('metas', [])
                if metas:
                    imdb_id = metas[0].get('id')
        except Exception as e:
            print(f"Erro ao buscar IMDb ID: {e}")

    if not imdb_id:
        return {"success": False, "status": "error", "message": f"Não foi possível identificar '{query_title}' online para buscar legendas"}

    # 2. Busca legendas no OpenSubtitles v3
    try:
        if season is not None and episode is not None:
            sub_query_id = f"{imdb_id}:{season}:{episode}"
            sub_url = f"https://opensubtitles-v3.strem.io/subtitles/series/{sub_query_id}.json"
        else:
            sub_url = f"https://opensubtitles-v3.strem.io/subtitles/movie/{imdb_id}.json"
        
        req = urllib.request.Request(sub_url, headers={'User-Agent': 'Mozilla/5.0 (CineLocal/2.4)'})
        with urllib.request.urlopen(req, timeout=8) as res:
            sub_data = json.loads(res.read().decode('utf-8'))
            subs = sub_data.get('subtitles', [])
            
        por_subs = [s for s in subs if s.get('lang') in ('pob', 'por', 'pt-br', 'pt')]
        if not por_subs:
            return {"success": False, "status": "error", "message": "Nenhuma legenda em português encontrada online"}
        
        # Pega a melhor legenda em português
        download_url = por_subs[0].get('url')
        if not download_url:
            return {"success": False, "status": "error", "message": "URL de download da legenda indisponível"}
        
        # Baixa a legenda
        req_dl = urllib.request.Request(download_url, headers={'User-Agent': 'Mozilla/5.0 (CineLocal/2.4)'})
        with urllib.request.urlopen(req_dl, timeout=10) as dl_res:
            content_bytes = dl_res.read()
            text_str = content_bytes.decode('utf-8', errors='ignore')
            with open(sub_path, 'w', encoding='utf-8-sig') as f:
                f.write(text_str)
        
        if is_torrent:
            rel_sub_path = f"/app/data/torrent_cache/{sub_filename}"
        else:
            rel_sub_path = os.path.relpath(sub_path, MOVIES_DIR).replace('\\', '/')
            if not rel_sub_path.startswith('../'):
                rel_sub_path = f"../{rel_sub_path}"
        
        cues = parse_srt(text_str)
        log_event("📥", "LEGENDA", f"Legenda pt-BR baixada com sucesso para '{base_name}'")
        sub_info = {
            "filename": sub_filename,
            "name": sub_filename,
            "path": rel_sub_path,
            "relative_path": rel_sub_path,
            "label": "Português (Brasil)",
            "cues": cues
        }
        return {
            "success": True,
            "status": "ok",
            "filename": sub_filename,
            "path": rel_sub_path,
            "relative_path": rel_sub_path,
            "label": "Português (Brasil)",
            "cues": cues,
            "subtitle": sub_info
        }
    except Exception as e:
        print(f"Erro ao baixar legenda: {e}")
        return {"success": False, "status": "error", "message": f"Erro ao baixar legenda: {e}"}

def get_disk_space_info():
    """Calcula e retorna informacoes de espaco em disco do projeto e da pasta de videos."""
    disks = {}
    try:
        proj_dir = MOVIES_DIR
        proj_usage = shutil.disk_usage(proj_dir)
        proj_drive = os.path.splitdrive(os.path.abspath(proj_dir))[0] or "/"
        disks["project"] = {
            "drive": proj_drive,
            "path": proj_dir,
            "total_gb": round(proj_usage.total / (1024**3), 1),
            "used_gb": round(proj_usage.used / (1024**3), 1),
            "free_gb": round(proj_usage.free / (1024**3), 1),
            "percent_used": round((proj_usage.used / proj_usage.total) * 100, 1),
            "warning": (proj_usage.free / (1024**3)) < 5.0
        }
    except Exception as e:
        disks["project"] = {"error": str(e)}

    try:
        vid_dir = USER_CINELOCAL_DIR
        os.makedirs(vid_dir, exist_ok=True)
        vid_usage = shutil.disk_usage(vid_dir)
        vid_drive = os.path.splitdrive(os.path.abspath(vid_dir))[0] or "/"
        disks["videos"] = {
            "drive": vid_drive,
            "path": vid_dir,
            "total_gb": round(vid_usage.total / (1024**3), 1),
            "used_gb": round(vid_usage.used / (1024**3), 1),
            "free_gb": round(vid_usage.free / (1024**3), 1),
            "percent_used": round((vid_usage.used / vid_usage.total) * 100, 1),
            "warning": (vid_usage.free / (1024**3)) < 5.0
        }
    except Exception as e:
        disks["videos"] = {"error": str(e)}

    return disks

def search_online_movies(query):
    """Busca filmes e metadados no Cinemeta/Stremio por titulo."""
    if not query or len(query.strip()) < 2:
        return []
    try:
        q_enc = urllib.parse.quote(query.strip())
        url = f"https://v3-cinemeta.strem.io/catalog/movie/top/search={q_enc}.json"
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0 (CineLocal/2.5)'})
        with urllib.request.urlopen(req, timeout=7) as res:
            data = json.loads(res.read().decode('utf-8'))
            metas = data.get('metas', [])
            results = []
            for m in metas[:12]:
                results.append({
                    "id": m.get("id"),
                    "name": m.get("name"),
                    "year": m.get("releaseInfo") or "",
                    "poster": m.get("poster") or "",
                    "description": m.get("description") or "",
                    "genres": m.get("genres") or [],
                    "imdbRating": m.get("imdbRating") or ""
                })
            return results
    except Exception as e:
        print(f"Erro ao buscar filmes no Cinemeta: {e}")
        return []

def get_torrent_streams_by_imdb(imdb_id, movie_title=""):
    """Busca fontes de torrent para o IMDb ID especificado via Torrentio."""
    if not imdb_id:
        return []
    try:
        m = re.search(r'(tt\d+)', str(imdb_id))
        clean_imdb = m.group(1) if m else imdb_id
        url = f"https://torrentio.strem.fun/stream/movie/{clean_imdb}.json"
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0 (CineLocal/2.5)'})
        with urllib.request.urlopen(req, timeout=8) as res:
            data = json.loads(res.read().decode('utf-8'))
            streams = data.get('streams', [])
            parsed_streams = []
            
            trackers = [
                "udp://tracker.opentrackr.org:1337/announce",
                "udp://open.tracker.cl:1337/announce",
                "udp://tracker.torrent.eu.org:451/announce",
                "udp://open.stealth.si:80/announce",
                "udp://tracker.moeking.me:6969/announce",
                "udp://explodie.org:6969/announce"
            ]
            tr_params = "&".join([f"tr={urllib.parse.quote(t)}" for t in trackers])

            for s in streams:
                info_hash = s.get('infoHash')
                if not info_hash:
                    continue
                raw_title = s.get('title', '')
                raw_name = s.get('name', '')
                
                res_match = re.search(r'(4320p|2160p|4k|1080p|720p|480p)', f"{raw_name} {raw_title}", re.IGNORECASE)
                resolution = res_match.group(1).upper() if res_match else "HD"
                
                seeds_match = re.search(r'[👤👥]\s*(\d+)', raw_title)
                seeds = int(seeds_match.group(1)) if seeds_match else 0
                
                size_match = re.search(r'[💾⚙️]\s*([\d\.]+\s*(?:GB|MB))', raw_title, re.IGNORECASE)
                size_str = size_match.group(1) if size_match else ""
                
                file_dn = s.get('behaviorHints', {}).get('filename') or movie_title or f"Filme {info_hash[:8]}"
                dn = urllib.parse.quote(file_dn)
                magnet = f"magnet:?xt=urn:btih:{info_hash}&dn={dn}&{tr_params}"

                parsed_streams.append({
                    "infoHash": info_hash,
                    "resolution": resolution,
                    "seeds": seeds,
                    "size": size_str,
                    "name": raw_name.replace('\n', ' • '),
                    "details": raw_title.split('\n')[0] if raw_title else "",
                    "magnet": magnet
                })

            parsed_streams.sort(key=lambda x: x["seeds"], reverse=True)
            return parsed_streams[:15]
    except Exception as e:
        print(f"Erro ao buscar streams no Torrentio: {e}")
        return []

def get_saved_library_torrents():
    """Lista filmes salvos na pasta nativa de Videos do CineLocal."""
    items = []
    if not os.path.exists(USER_CINELOCAL_DIR):
        return items
    
    video_exts = {'.mp4', '.mkv', '.avi', '.mov', '.webm', '.ts', '.m4v'}
    try:
        for entry in os.scandir(USER_CINELOCAL_DIR):
            if entry.is_dir():
                folder_path = entry.path
                folder_name = entry.name
                v_files = []
                poster_path = None
                total_size = 0
                for root, _, files in os.walk(folder_path):
                    for f in files:
                        ext = os.path.splitext(f)[1].lower()
                        fp = os.path.join(root, f)
                        try:
                            fsize = os.path.getsize(fp)
                            total_size += fsize
                        except Exception:
                            fsize = 0
                        if ext in video_exts:
                            v_files.append((fp, fsize))
                        elif f.lower().startswith('poster.') and ext in {'.jpg', '.jpeg', '.png', '.webp'}:
                            poster_path = fp

                if v_files:
                    v_files.sort(key=lambda x: x[1], reverse=True)
                    main_video = v_files[0][0]
                    rel_video = f"media/filmes/Vídeos/{folder_name}/{os.path.basename(main_video)}"
                    rel_poster = f"/media/filmes/Vídeos/{folder_name}/{os.path.basename(poster_path)}" if poster_path else ""
                    
                    items.append({
                        "name": folder_name,
                        "title": re.sub(r'\s*\(\d{4}\)', '', folder_name).strip(),
                        "folder": folder_path,
                        "video_path": rel_video,
                        "poster": rel_poster,
                        "size_gb": round(total_size / (1024**3), 2),
                        "size_formatted": f"{round(total_size / (1024**3), 2)} GB" if total_size >= 1024**3 else f"{round(total_size / (1024**2), 1)} MB",
                        "date": datetime.fromtimestamp(entry.stat().st_mtime).strftime("%d/%m/%Y %H:%M")
                    })
    except Exception as e:
        print(f"Erro ao listar biblioteca de videos salvos: {e}")
    
    items.sort(key=lambda x: x["name"])
    return items

def open_system_folder(folder_path=""):
    """Abre pasta permitida no gerenciador de arquivos nativo do sistema operacional."""
    target = resolve_allowed_folder(folder_path)
    if not target:
        return False
    try:
        if sys.platform.startswith('win'):
            subprocess.Popen(['explorer', os.path.normpath(target)])
        elif sys.platform.startswith('darwin'):
            subprocess.Popen(['open', target])
        else:
            subprocess.Popen(['xdg-open', target])
        return True
    except Exception as e:
        print(f"Erro ao abrir pasta nativa: {e}")
        return False

DATA_DIR = os.path.join(APP_DIR, "data")
USER_STATE_FILE = os.path.join(DATA_DIR, "user_state.json")
USER_STATE_LOCK = threading.RLock()

class RemoteControllerHub:
    """Distribui comandos do controle remoto virtual via Server-Sent Events (SSE) e polling."""
    def __init__(self):
        self.listeners = []
        self.lock = threading.Lock()
        self.history = []
        self._last_id = 0

    def subscribe(self):
        q = queue.Queue(maxsize=40)
        with self.lock:
            self.listeners.append(q)
        return q

    def unsubscribe(self, q):
        with self.lock:
            if q in self.listeners:
                self.listeners.remove(q)

    def dispatch(self, action, payload=None, target=None):
        target_val = target or (payload.get('target') if isinstance(payload, dict) else '') or ''
        with self.lock:
            now_ms = int(time.time() * 1000)
            self._last_id = max(now_ms, self._last_id + 1)
            event = {
                "action": action,
                "payload": payload or {},
                "target": target_val,
                "id": self._last_id
            }
            self.history.append(event)
            if len(self.history) > 60:
                self.history.pop(0)
            for q in list(self.listeners):
                try:
                    q.put_nowait(event)
                except queue.Full:
                    pass
        return event

    def get_events_since(self, since_id):
        with self.lock:
            return [e for e in self.history if e["id"] > since_id]

REMOTE_HUB = RemoteControllerHub()

CINEMA_CACHE_FILE = os.path.join(DATA_DIR, "cinema_releases.json")
DEFAULT_TMDB_API_KEY = "1cf50e6248dc270629e802686245c2c8"
TMDB_API_KEY = os.environ.get("TMDB_API_KEY") or os.environ.get("CINELOCAL_TMDB_API_KEY") or DEFAULT_TMDB_API_KEY

def get_tmdb_api_key():
    """Retorna a chave da API TMDb via variável de ambiente, com fallback padrão."""
    return (
        os.environ.get("TMDB_API_KEY")
        or os.environ.get("CINELOCAL_TMDB_API_KEY")
        or TMDB_API_KEY
        or DEFAULT_TMDB_API_KEY
    ).strip()

_USER_STATE_CACHE = None
_USER_STATE_PATH = None
_USER_STATE_MTIME = None

def load_user_state():
    """Carrega o progresso e favoritos globais sincronizados entre dispositivos com cache em memória e thread-lock."""
    global _USER_STATE_CACHE, _USER_STATE_PATH, _USER_STATE_MTIME
    if not os.path.exists(DATA_DIR):
        os.makedirs(DATA_DIR, exist_ok=True)
    with USER_STATE_LOCK:
        if os.path.exists(USER_STATE_FILE):
            try:
                st = os.stat(USER_STATE_FILE)
                stat_key = (st.st_mtime_ns, st.st_size)
                if (
                    _USER_STATE_CACHE is not None
                    and _USER_STATE_PATH == USER_STATE_FILE
                    and _USER_STATE_MTIME == stat_key
                ):
                    return copy.deepcopy(_USER_STATE_CACHE)

                with open(USER_STATE_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if not isinstance(data, dict):
                        data = {}
                    if "watchProgress" not in data:
                        data["watchProgress"] = {}
                    if "favorites" not in data:
                        data["favorites"] = []
                    if "watchedList" not in data:
                        data["watchedList"] = {}
                    _USER_STATE_CACHE = copy.deepcopy(data)
                    _USER_STATE_PATH = USER_STATE_FILE
                    _USER_STATE_MTIME = stat_key
                    return data
            except Exception:
                pass
        return {"watchProgress": {}, "favorites": [], "watchedList": {}}

def get_cinema_releases():
    """Obtém lançamentos de cinema e filmes em cartaz (com cache local de 6h)."""
    now = time.time()
    if os.path.exists(CINEMA_CACHE_FILE):
        try:
            mtime = os.path.getmtime(CINEMA_CACHE_FILE)
            if now - mtime < 21600:  # 6 horas
                with open(CINEMA_CACHE_FILE, "r", encoding="utf-8") as f:
                    cached = json.load(f)
                    if cached.get("releases"):
                        return cached
        except Exception:
            pass

    # Busca no TMDb oficial com região Brasil e idioma pt-BR
    url = f"https://api.themoviedb.org/3/movie/now_playing?api_key={get_tmdb_api_key()}&language=pt-BR&page=1&region=BR"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "CineLocal/2.0"})
        with urllib.request.urlopen(req, timeout=12) as response:
            raw = response.read().decode("utf-8")
            data = json.loads(raw)
            results = data.get("results", [])
            clean_results = []
            for m in results:
                poster_path = m.get("poster_path")
                backdrop_path = m.get("backdrop_path")
                clean_results.append({
                    "id": m.get("id"),
                    "title": m.get("title") or m.get("original_title", "Sem título"),
                    "originalTitle": m.get("original_title", ""),
                    "overview": m.get("overview") or "Em exibição nos cinemas.",
                    "releaseDate": m.get("release_date", ""),
                    "rating": round(float(m.get("vote_average", 0)), 1),
                    "voteCount": m.get("vote_count", 0),
                    "posterPath": f"https://image.tmdb.org/t/p/w500{poster_path}" if poster_path else None,
                    "backdropPath": f"https://image.tmdb.org/t/p/original{backdrop_path}" if backdrop_path else None,
                    "popularity": m.get("popularity", 0)
                })
            output = {
                "status": "ok",
                "updatedAt": int(now),
                "releases": clean_results
            }
            if not os.path.exists(DATA_DIR):
                os.makedirs(DATA_DIR, exist_ok=True)
            with open(CINEMA_CACHE_FILE, "w", encoding="utf-8") as f:
                json.dump(output, f, ensure_ascii=False, indent=2)
            log_event("🎟️", "CINEMA_RELEASES", f"{len(clean_results)} filmes em cartaz atualizados via TMDb.")
            return output
    except Exception as e:
        log_event("⚠️", "CINEMA_API", f"Falha ao consultar TMDb: {e}")
        if os.path.exists(CINEMA_CACHE_FILE):
            try:
                with open(CINEMA_CACHE_FILE, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return {"status": "error", "releases": []}

def save_user_state(state_data):
    """Persiste o progresso e favoritos globais em disco de forma atômica, atualizando o cache em memória."""
    global _USER_STATE_CACHE, _USER_STATE_PATH, _USER_STATE_MTIME
    if not os.path.exists(DATA_DIR):
        os.makedirs(DATA_DIR, exist_ok=True)
    with USER_STATE_LOCK:
        try:
            temp_file = USER_STATE_FILE + f".tmp.{os.getpid()}_{threading.get_ident()}"
            with open(temp_file, "w", encoding="utf-8") as f:
                json.dump(state_data, f, ensure_ascii=False, indent=2)
            os.replace(temp_file, USER_STATE_FILE)
            st = os.stat(USER_STATE_FILE)
            _USER_STATE_CACHE = copy.deepcopy(state_data)
            _USER_STATE_PATH = USER_STATE_FILE
            _USER_STATE_MTIME = (st.st_mtime_ns, st.st_size)
        except Exception as e:
            print(f"Erro ao salvar user_state: {e}")

def get_vlc_path():
    """Detecta o VLC Media Player de forma dinamica e agnostica de sistema."""
    if os.path.exists(PORTABLE_VLC):
        return PORTABLE_VLC
    if os.path.exists(SYSTEM_VLC):
        return SYSTEM_VLC
    for p in [
        r"C:\Program Files (x86)\VideoLAN\VLC\vlc.exe",
        r"D:\Program Files\VideoLAN\VLC\vlc.exe",
        os.path.expandvars(r"%ProgramFiles%\VideoLAN\VLC\vlc.exe"),
        os.path.expandvars(r"%ProgramFiles(x86)%\VideoLAN\VLC\vlc.exe"),
    ]:
        if os.path.exists(p):
            return p
    system_vlc = shutil.which("vlc")
    if system_vlc:
        return system_vlc
    for unix_candidate in [
        "/Applications/VLC.app/Contents/MacOS/VLC",
        "/usr/bin/vlc",
        "/usr/local/bin/vlc",
        "/snap/bin/vlc",
        "/var/lib/flatpak/exports/bin/org.videolan.VLC"
    ]:
        if os.path.exists(unix_candidate):
            return unix_candidate
    return None


def get_local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(('8.8.8.8', 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return '127.0.0.1'

CATALOG_LOCK = threading.Lock()
CACHED_CATALOG_DATA = None
CACHED_CATALOG_BYTES = None
CACHED_CATALOG_GZIP = None
CACHED_CATALOG_ETAG = None
_LAST_CATALOG_SCAN_TIME = 0
_CATALOG_MTIME = 0
_M3U_MTIME = 0

_RUNTIME_CAP_LOCK = threading.Lock()
_RUNTIME_CAP_CACHE = {"ts": 0.0, "data": None}
_STATIC_ASSET_LOCK = threading.Lock()
_STATIC_ASSET_CACHE = {}
_DNS_SAFE_LOCK = threading.Lock()
_DNS_SAFE_CACHE = {}
_RESOLVED_VOD_LOCK = threading.Lock()
_RESOLVED_VOD_CACHE = {}
_COMPRESSIBLE_EXTS = {'.html', '.js', '.json', '.css', '.svg', '.srt', '.vtt'}
_IMAGE_EXTS = {'.jpg', '.jpeg', '.png', '.webp', '.ico', '.gif'}

def clear_runtime_caches():
    """Limpa caches em memória do servidor (útil em testes ou após alterações externas)."""
    global _USER_STATE_CACHE, _USER_STATE_PATH, _USER_STATE_MTIME
    global CACHED_CATALOG_DATA, CACHED_CATALOG_BYTES, CACHED_CATALOG_GZIP, CACHED_CATALOG_ETAG, _CATALOG_MTIME, _M3U_MTIME
    with USER_STATE_LOCK:
        _USER_STATE_CACHE = None
        _USER_STATE_PATH = None
        _USER_STATE_MTIME = None
    with CATALOG_LOCK:
        CACHED_CATALOG_DATA = None
        CACHED_CATALOG_BYTES = None
        CACHED_CATALOG_GZIP = None
        CACHED_CATALOG_ETAG = None
        _CATALOG_MTIME = 0
        _M3U_MTIME = 0
    with _RUNTIME_CAP_LOCK:
        _RUNTIME_CAP_CACHE["ts"] = 0.0
        _RUNTIME_CAP_CACHE["data"] = None
    with _STATIC_ASSET_LOCK:
        _STATIC_ASSET_CACHE.clear()
    with _DNS_SAFE_LOCK:
        _DNS_SAFE_CACHE.clear()
    with _RESOLVED_VOD_LOCK:
        _RESOLVED_VOD_CACHE.clear()
    m3u_catalog.clear_query_cache()

def invalidate_catalog_cache():
    """Invalida o cache do catálogo em memória (ex.: após importar ou remover lista M3U)."""
    global CACHED_CATALOG_DATA, CACHED_CATALOG_BYTES, CACHED_CATALOG_GZIP, CACHED_CATALOG_ETAG, _CATALOG_MTIME, _M3U_MTIME
    with CATALOG_LOCK:
        CACHED_CATALOG_DATA = None
        CACHED_CATALOG_BYTES = None
        CACHED_CATALOG_GZIP = None
        CACHED_CATALOG_ETAG = None
        _CATALOG_MTIME = 0
        _M3U_MTIME = 0

def get_cached_capabilities(ttl_seconds=60):
    """Retorna capacidades de ambiente (VLC, FFmpeg, Node, IP LAN) com cache TTL para evitar I/O repetido."""
    now = time.time()
    with _RUNTIME_CAP_LOCK:
        cached = _RUNTIME_CAP_CACHE["data"]
        if cached is not None and (now - _RUNTIME_CAP_CACHE["ts"]) < ttl_seconds:
            return cached

    vlc_bin = get_vlc_path()
    ffmpeg_bin = get_ffmpeg_bin()
    local_ip = get_local_ip()
    node_available = bool(shutil.which('node'))
    hostname = socket.gethostname().lower()
    cap_data = {
        "vlcAvailable": bool(vlc_bin),
        "vlcPath": vlc_bin or "",
        "ffmpegAvailable": bool(ffmpeg_bin),
        "ffmpegPath": ffmpeg_bin or "",
        "nodeAvailable": node_available,
        "localIp": local_ip,
        "localUrl": f"http://{local_ip}:{PORT}/",
        "genericUrl": f"http://cinelocal.local:{PORT}/",
        "hostname": hostname,
        "hostnameUrl": f"http://{hostname}.local:{PORT}/"
    }
    with _RUNTIME_CAP_LOCK:
        _RUNTIME_CAP_CACHE["ts"] = now
        _RUNTIME_CAP_CACHE["data"] = cap_data
    return cap_data

def _get_cached_static_asset(file_path, precompress=True):
    """Lê e pré-comprime assets textuais em cache indexado por (realpath, mtime_ns, size)."""
    real_p = os.path.realpath(file_path)
    st = os.stat(real_p)
    stat_key = (st.st_mtime_ns, st.st_size)
    with _STATIC_ASSET_LOCK:
        entry = _STATIC_ASSET_CACHE.get(real_p)
        if entry and entry["key"] == stat_key:
            return entry["raw"], entry["gz"], entry["etag"]

    with open(real_p, 'rb') as f:
        raw_bytes = f.read()
    etag = f'"{st.st_mtime_ns:x}-{st.st_size:x}"'
    gz_bytes = gzip.compress(raw_bytes, compresslevel=5) if (precompress and len(raw_bytes) >= 1024) else None

    with _STATIC_ASSET_LOCK:
        if len(_STATIC_ASSET_CACHE) >= 64:
            _STATIC_ASSET_CACHE.pop(next(iter(_STATIC_ASSET_CACHE)))
        _STATIC_ASSET_CACHE[real_p] = {
            "key": stat_key,
            "raw": raw_bytes,
            "gz": gz_bytes,
            "etag": etag,
        }
    return raw_bytes, gz_bytes, etag

def _update_catalog_cache_blobs(data):
    global CACHED_CATALOG_BYTES, CACHED_CATALOG_GZIP, CACHED_CATALOG_ETAG
    raw = json.dumps(data, ensure_ascii=False).encode('utf-8')
    CACHED_CATALOG_BYTES = raw
    CACHED_CATALOG_GZIP = gzip.compress(raw, compresslevel=5) if len(raw) >= 1024 else raw
    CACHED_CATALOG_ETAG = f'"{hashlib.md5(raw).hexdigest()}"'

def get_cached_catalog_payload(force_refresh=False):
    """Retorna (catalog_dict, json_bytes, gzip_bytes, etag) com pré-serialização e cache em memória."""
    get_cached_catalog(force_refresh=force_refresh)
    with CATALOG_LOCK:
        if CACHED_CATALOG_BYTES is None and CACHED_CATALOG_DATA is not None:
            _update_catalog_cache_blobs(CACHED_CATALOG_DATA)
        return CACHED_CATALOG_DATA, CACHED_CATALOG_BYTES, CACHED_CATALOG_GZIP, CACHED_CATALOG_ETAG

def _merge_m3u_into_catalog(base_data):
    """Anexa apenas contadores resumidos do banco SQLite M3U ao payload leve de /api/filmes."""
    stats = m3u_catalog.get_vod_totals(DATA_DIR)
    out = dict(base_data)
    out["m3uStats"] = stats
    return out

def _fetch_m3u_url_to_file(target_url, dest_path, max_bytes=200 * 1024 * 1024):
    """Baixa lista M3U/M3U8 remota via streaming para arquivo temporário com proteção SSRF e limite de tamanho."""
    ok, err_msg, status_code = is_safe_url(target_url, allow_local_torrent=False)
    if not ok:
        return err_msg, status_code
    req = urllib.request.Request(
        target_url.strip(),
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
            "Accept": "*/*",
        },
    )
    opener = urllib.request.build_opener(SafeRedirectHandler())
    total = 0
    try:
        with opener.open(req, timeout=45) as resp, open(dest_path, "wb") as out_f:
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    return "Lista M3U8 excede o limite máximo de 200 MB", 413
                out_f.write(chunk)
        return None, 200
    except urllib.error.URLError as e:
        reason_str = str(getattr(e, "reason", e))
        status = 403 if "BLOQUEADO:" in reason_str else 502
        return f"Falha ao baixar lista M3U8: {reason_str}", status
    except Exception as e:
        return f"Falha ao baixar lista M3U8: {e}", 502

def get_cached_catalog(force_refresh=False):
    """Carrega o catálogo compilado em cache na memória para resposta instantânea em < 2ms com proteção concorrente."""
    global CACHED_CATALOG_DATA, _LAST_CATALOG_SCAN_TIME, _CATALOG_MTIME, _M3U_MTIME
    catalog_json_path = os.path.join(DATA_DIR, 'catalog.json')
    now = time.time()
    
    with CATALOG_LOCK:
        current_m3u_mtime = m3u_catalog.get_store_mtime(DATA_DIR)

        # Se force_refresh foi solicitado recentemente (< 10s), reutiliza cache para prevenir DoS
        if force_refresh and (now - _LAST_CATALOG_SCAN_TIME < 10) and CACHED_CATALOG_DATA is not None and current_m3u_mtime <= _M3U_MTIME:
            return CACHED_CATALOG_DATA
            
        # Se não for force_refresh e já tiver cache em memória, verifica se o arquivo em disco ou M3U foi atualizado
        if not force_refresh and CACHED_CATALOG_DATA is not None:
            m3u_fresh = current_m3u_mtime <= _M3U_MTIME
            if os.path.exists(catalog_json_path):
                try:
                    current_mtime = os.path.getmtime(catalog_json_path)
                    if current_mtime <= _CATALOG_MTIME and m3u_fresh:
                        return CACHED_CATALOG_DATA
                except Exception:
                    if m3u_fresh:
                        return CACHED_CATALOG_DATA
            elif m3u_fresh:
                return CACHED_CATALOG_DATA

        # Tenta carregar do arquivo catalog.json compilado sem re-escanear disco
        if not force_refresh and os.path.exists(catalog_json_path):
            try:
                with open(catalog_json_path, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                    if data and 'catalog' in data:
                        merged = _merge_m3u_into_catalog(data)
                        CACHED_CATALOG_DATA = merged
                        _CATALOG_MTIME = os.path.getmtime(catalog_json_path)
                        _M3U_MTIME = current_m3u_mtime
                        _update_catalog_cache_blobs(merged)
                        return CACHED_CATALOG_DATA
            except Exception:
                pass
                
        # Compila catálogo sob demanda com lock garantindo execução única
        try:
            _LAST_CATALOG_SCAN_TIME = now
            data = build_catalog()
            merged = _merge_m3u_into_catalog(data)
            CACHED_CATALOG_DATA = merged
            if os.path.exists(catalog_json_path):
                _CATALOG_MTIME = os.path.getmtime(catalog_json_path)
            _M3U_MTIME = current_m3u_mtime
            _update_catalog_cache_blobs(merged)
            return merged
        except Exception as e:
            log_event("⚠️", "CATÁLOGO", f"Erro ao compilar catálogo: {e}")
            if CACHED_CATALOG_DATA is not None:
                return CACHED_CATALOG_DATA
            fallback = _merge_m3u_into_catalog({"catalog": [], "movies": [], "series": []})
            _M3U_MTIME = current_m3u_mtime
            _update_catalog_cache_blobs(fallback)
            return fallback

def extract_embedded_subtitles(video_rel):
    """Extrai legendas embutidas em formato SRT de arquivos MKV/MP4 via FFmpeg."""
    full_video_path = safe_resolve_media_path(MOVIES_DIR, video_rel)
    if not full_video_path or not os.path.exists(full_video_path):
        return {"success": False, "message": "Arquivo de vídeo não encontrado"}
    
    ffmpeg_bin = get_ffmpeg_bin()
    if not ffmpeg_bin:
        return {"success": False, "message": "FFmpeg não disponível para extração"}
    
    try:
        res = subprocess.run([ffmpeg_bin, "-i", full_video_path], capture_output=True, text=True, encoding="utf-8", errors="ignore", timeout=15)
        lines = res.stderr.split("\n")
        
        extracted_subs = []
        target_dir = os.path.dirname(full_video_path)
        base_name = os.path.splitext(os.path.basename(full_video_path))[0]
        
        for l in lines:
            m = re.search(r"Stream #0:(\d+)(?:\(([a-zA-Z]+)\))?.*?: Subtitle: (subrip|srt|text)", l, re.IGNORECASE)
            if m:
                stream_id = m.group(1)
                lang = (m.group(2) or "und").lower()
                is_forced = "forced" in l.lower()
                
                if lang in ("por", "pob", "pt", "bra") or lang in ("eng", "en"):
                    suffix = ".forced.srt" if is_forced else (".en.srt" if lang.startswith("en") else ".srt")
                    out_filename = f"{base_name}{suffix}"
                    out_path = os.path.join(target_dir, out_filename)
                    
                    extract_cmd = [
                        ffmpeg_bin, "-y", "-i", full_video_path,
                        "-map", f"0:{stream_id}",
                        "-c:s", "srt",
                        out_path
                    ]
                    subprocess.run(extract_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20)
                    
                    if os.path.exists(out_path) and os.path.getsize(out_path) > 100:
                        rel_sub_path = os.path.relpath(out_path, MOVIES_DIR).replace('\\', '/')
                        if not rel_sub_path.startswith('../'):
                            rel_sub_path = f"../{rel_sub_path}"
                        extracted_subs.append({
                            "stream": stream_id,
                            "lang": lang,
                            "filename": out_filename,
                            "path": rel_sub_path,
                            "label": ("Português (Forçada)" if is_forced else "Português (Oficial)") if lang in ("por", "pob", "pt", "bra") else "Inglês (Oficial)"
                        })
        return {
            "success": len(extracted_subs) > 0,
            "status": "ok" if len(extracted_subs) > 0 else "empty",
            "extracted": extracted_subs,
            "subtitles": extracted_subs
        }
    except Exception as e:
        return {"success": False, "message": f"Erro na extração: {e}"}

def record_watch_for_path(full_path):
    """Grava o início de reprodução no user_state para que exiba em Últimos Assistidos mesmo ao abrir no VLC."""
    try:
        catalog_data = get_cached_catalog()
        all_items = catalog_data.get('catalog', [])
        norm_target = os.path.normpath(full_path)
        
        matched_item = None
        matched_ep = None
        matched_series = None
        matched_s_idx = 0
        
        for item in all_items:
            vpath = item.get('videoPath', '')
            if vpath:
                v_res = safe_resolve_media_path(MOVIES_DIR, vpath)
                if v_res and os.path.normpath(v_res) == norm_target:
                    matched_item = item
                    break
            for s_idx, season in enumerate(item.get('seasons', [])):
                for ep in season.get('episodes', []):
                    ep_vpath = ep.get('videoPath', '')
                    if ep_vpath:
                        ep_res = safe_resolve_media_path(MOVIES_DIR, ep_vpath)
                        if ep_res and os.path.normpath(ep_res) == norm_target:
                            matched_ep = ep
                            matched_series = item
                            matched_s_idx = s_idx
                            break
                if matched_ep:
                    break
            if matched_ep:
                break
                
        with USER_STATE_LOCK:
            state_data = load_user_state()
            wp = state_data.get('watchProgress', {})
            now_ts = int(time.time() * 1000)
            
            if matched_ep and matched_series:
                ep_id = matched_ep.get('id')
                ep_num = matched_ep.get('episodeNumber', 1)
                wp[str(ep_id)] = {
                    "id": str(ep_id),
                    "currentTime": 60,
                    "duration": matched_ep.get('duration', 3000),
                    "pct": 10,
                    "completed": False,
                    "timestamp": now_ts,
                    "updatedAt": int(time.time()),
                    "title": f"{matched_series.get('title')}: E{ep_num:02d}",
                    "posterPath": matched_series.get('posterPath', ''),
                    "type": 'episode',
                    "isEpisode": True,
                    "seriesId": matched_series.get('id'),
                    "seriesTitle": matched_series.get('title'),
                    "seasonIdx": matched_s_idx,
                    "epNum": ep_num,
                    "episodeNumber": ep_num
                }
                state_data['watchProgress'] = wp
                save_user_state(state_data)
            elif matched_item:
                m_id = matched_item.get('id')
                wp[str(m_id)] = {
                    "id": str(m_id),
                    "currentTime": 60,
                    "duration": matched_item.get('duration', 7200),
                    "pct": 10,
                    "completed": False,
                    "timestamp": now_ts,
                    "updatedAt": int(time.time()),
                    "title": matched_item.get('title', ''),
                    "posterPath": matched_item.get('posterPath', ''),
                    "type": 'movie',
                    "isEpisode": False
                }
                state_data['watchProgress'] = wp
                save_user_state(state_data)
    except Exception as e:
        log_event("⚠️", "VLC WATCH", f"Aviso ao registrar progresso VLC: {e}")

def start_mdns_responder(ip_address, host="cinelocal"):
    """Responde a consultas mDNS na rede local para permitir acesso via http://cinelocal.local:8000/"""
    def _mdns_worker():
        MCAST_GRP = '224.0.0.251'
        MCAST_PORT = 5353
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if hasattr(socket, "SO_REUSEPORT"):
                try:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
                except Exception:
                    pass
            sock.bind(('', MCAST_PORT))
            mreq = socket.inet_aton(MCAST_GRP) + socket.inet_aton(ip_address)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
        except Exception:
            return

        encoded_name = b"".join([bytes([len(part)]) + part.encode('ascii') for part in [host, 'local']]) + b'\x00'
        ip_bytes = socket.inet_aton(ip_address)
        response_packet = (
            b'\x00\x00'
            b'\x84\x00'
            b'\x00\x00'
            b'\x00\x01'
            b'\x00\x00'
            b'\x00\x00'
            + encoded_name
            + b'\x00\x01'
            + b'\x80\x01'
            + b'\x00\x00\x00\x78'
            + b'\x00\x04'
            + ip_bytes
        )

        while True:
            try:
                data, addr = sock.recvfrom(1024)
                if encoded_name in data or host.encode('ascii') in data.lower():
                    sock.sendto(response_packet, (MCAST_GRP, MCAST_PORT))
            except Exception:
                time.sleep(1)

    t = threading.Thread(target=_mdns_worker, daemon=True)
    t.start()

def _get_cached_resolved_vod(target_url, referer="", user_agent=""):
    key = (target_url, referer or "", user_agent or "")
    now = time.time()
    with _RESOLVED_VOD_LOCK:
        entry = _RESOLVED_VOD_CACHE.get(key)
        if not entry:
            return None
        ttl = 60 if entry.get("status_http", 200) >= 400 else 900
        if (now - entry["ts"]) < ttl:
            return entry
        _RESOLVED_VOD_CACHE.pop(key, None)
    return None

def _set_cached_resolved_vod(target_url, referer, user_agent, payload, status_http):
    key = (target_url, referer or "", user_agent or "")
    with _RESOLVED_VOD_LOCK:
        if len(_RESOLVED_VOD_CACHE) >= 512:
            _RESOLVED_VOD_CACHE.pop(next(iter(_RESOLVED_VOD_CACHE)))
        _RESOLVED_VOD_CACHE[key] = {
            "ts": time.time(),
            "payload": dict(payload),
            "status_http": status_http,
        }

def resolve_m3u_vod_url(target_url, referer=None, user_agent=None):
    """Resolve redirecionamentos, cabeçalhos CORS, disponibilidade HTTP e codec HEVC dos primeiros 64 KB."""
    ok, err_msg, status_code = is_safe_url(target_url, allow_local_torrent=False)
    if not ok:
        return {"status": "error", "httpStatus": status_code, "message": err_msg}, status_code

    ref_clean = re.sub(r'[\r\n\x00]', '', referer or '').strip() if referer else ""
    if ref_clean and not ref_clean.lower().startswith(('http://', 'https://')):
        ref_clean = ""
    ua_clean = re.sub(r'[\r\n\x00]', '', user_agent or '').strip() if user_agent else ""

    cached = _get_cached_resolved_vod(target_url, ref_clean, ua_clean)
    if cached is not None:
        out = dict(cached["payload"])
        out["cached"] = True
        return out, cached["status_http"]

    parsed_target = urllib.parse.urlparse(target_url)
    origin_target = f"{parsed_target.scheme}://{parsed_target.netloc}"
    req_headers = {
        'User-Agent': ua_clean or 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36',
        'Accept': '*/*',
        'Referer': ref_clean or (origin_target + '/'),
        'Origin': origin_target,
        'Range': 'bytes=0-65535',
    }
    req = urllib.request.Request(target_url, headers=req_headers)
    opener = urllib.request.build_opener(SafeRedirectHandler())
    try:
        with opener.open(req, timeout=12) as resp:
            final_url = resp.geturl()
            content_type = resp.headers.get('Content-Type', '')
            acao = (resp.headers.get('Access-Control-Allow-Origin') or '').strip()
            accept_ranges = 'bytes' in (resp.headers.get('Accept-Ranges', '') or '').lower() or resp.status == 206
            head_buf = resp.read(65536)
            is_hls = (
                'mpegurl' in content_type.lower()
                or '.m3u8' in target_url.lower()
                or '.m3u8' in final_url.lower()
                or head_buf.startswith(b'#EXTM3U')
            )
            is_hevc = any(tag in head_buf for tag in (b'hvc1', b'hev1', b'dvh1', b'dvhe'))
            is_legacy_codec = any(tag in head_buf for tag in (b'mp4v', b'divx', b'xvid', b'mpg2', b'wmv3'))
            if b'ftyp' in head_buf[:16]:
                moov_idx = head_buf.find(b'moov')
                mdat_idx = head_buf.find(b'mdat')
                is_faststart = (moov_idx != -1) and (mdat_idx == -1 or moov_idx < mdat_idx)
            else:
                is_faststart = True
            payload = {
                "status": "ok",
                "httpStatus": resp.status,
                "finalUrl": final_url,
                "contentType": content_type,
                "corsAllowed": (acao == '*'),
                "acceptRanges": accept_ranges,
                "isHls": is_hls,
                "isHevc": is_hevc,
                "needsTranscode": is_hevc or is_legacy_codec,
                "faststart": is_faststart,
                "cached": False,
            }
            _set_cached_resolved_vod(target_url, ref_clean, ua_clean, payload, 200)
            return payload, 200
    except urllib.error.HTTPError as he:
        err_payload = {
            "status": "error",
            "httpStatus": he.code,
            "message": f"Vídeo indisponível na origem (HTTP {he.code})",
            "cached": False,
        }
        if he.code in (403, 404, 410):
            _set_cached_resolved_vod(target_url, ref_clean, ua_clean, err_payload, he.code)
        return err_payload, he.code
    except urllib.error.URLError as ue:
        reason_str = str(getattr(ue, 'reason', ue))
        st = 403 if 'BLOQUEADO:' in reason_str else 502
        return {"status": "error", "httpStatus": st, "message": f"Falha ao conectar ao vídeo: {reason_str}"}, st
    except Exception as e:
        return {"status": "error", "httpStatus": 502, "message": f"Falha ao conectar ao vídeo: {e}"}, 502

class CineLocalStreamingHandler(http.server.SimpleHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def __init__(self, *args, **kwargs):
        self._range_remaining = None
        super().__init__(*args, directory=MOVIES_DIR, **kwargs)

    def setup(self):
        super().setup()
        try:
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        try:
            self.connection.settimeout(15)
        except OSError:
            pass

    def log_message(self, format, *args):
        # Silencia o spam das requisições HTTP 200/206/304 rotineiras
        pass

    def log_error(self, format, *args):
        # Ignora ruídos comuns de desconexão rápida durante seek de vídeo
        msg = format % args
        if any(err in msg for err in ['10054', '10053', 'Broken pipe', 'ConnectionResetError']):
            return
        log_event("⚠️", "AVISO", msg)

    def copyfile(self, source, outputfile):
        remaining = getattr(self, '_range_remaining', None)
        self._range_remaining = None
        try:
            if remaining is None:
                super().copyfile(source, outputfile)
            else:
                while remaining > 0:
                    chunk = source.read(min(65536, remaining))
                    if not chunk:
                        break
                    outputfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def accepts_gzip(self):
        return 'gzip' in (self.headers.get('Accept-Encoding') or '').lower()

    def _etag_matches(self, etag):
        if not etag:
            return False
        inm = self.headers.get('If-None-Match')
        if not inm:
            return False
        target = etag.strip()
        for raw_tag in inm.split(','):
            tag = raw_tag.strip()
            if tag == '*':
                return True
            if tag.startswith('W/'):
                tag = tag[2:].strip()
            if tag == target:
                return True
        return False

    def send_304(self, etag, cache_control='no-cache, must-revalidate'):
        self.send_response(304)
        self.send_header('ETag', etag)
        self.send_header('Cache-Control', cache_control)
        self.send_header('Vary', 'Accept-Encoding')
        self.end_headers()

    def send_optimized_bytes(self, raw_bytes, content_type, status=200, is_head=False, etag=None, gzip_bytes=None, cache_control=None, compress=True, extra_headers=None):
        if status == 200 and etag and self._etag_matches(etag):
            self.send_304(etag, cache_control or 'no-cache, must-revalidate')
            return

        payload = raw_bytes
        use_gzip = False
        if compress and len(raw_bytes) >= 1024 and self.accepts_gzip():
            payload = gzip_bytes if gzip_bytes is not None else gzip.compress(raw_bytes, compresslevel=5)
            use_gzip = True

        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(payload)))
        if use_gzip:
            self.send_header('Content-Encoding', 'gzip')
            self.send_header('Vary', 'Accept-Encoding')
        if etag:
            self.send_header('ETag', etag)
        if cache_control:
            self.send_header('Cache-Control', cache_control)
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        if not is_head:
            self.wfile.write(payload)

    def send_json(self, payload, status=200, is_head=False, extra_headers=None, compress=True, etag=None, cache_control=None):
        data = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        self.send_optimized_bytes(
            data,
            'application/json; charset=utf-8',
            status=status,
            is_head=is_head,
            etag=etag,
            cache_control=cache_control,
            compress=compress,
            extra_headers=extra_headers,
        )

    def _handle_online_torrents_search(self, parsed, payload=None, is_head=False):
        query_params = urllib.parse.parse_qs(parsed.query)
        q = query_params.get('q', query_params.get('query', ['']))[0]
        if not q and isinstance(payload, dict):
            q = payload.get('q') or payload.get('query') or ''
        movies = search_online_movies(q) if not is_head else []
        self.send_json({"success": True, "movies": movies}, status=200, is_head=is_head)

    def _handle_online_torrents_streams(self, parsed, payload=None, is_head=False):
        query_params = urllib.parse.parse_qs(parsed.query)
        imdb = query_params.get('imdb', query_params.get('imdbId', ['']))[0]
        title = query_params.get('title', [''])[0]
        if isinstance(payload, dict):
            if not imdb:
                imdb = payload.get('imdb') or payload.get('imdbId') or ''
            if not title:
                title = payload.get('title') or ''
        streams = get_torrent_streams_by_imdb(imdb, title) if not is_head else []
        self.send_json({"success": True, "streams": streams}, status=200, is_head=is_head)

    def _handle_online_torrents_saved_files(self, is_head=False):
        items = get_saved_library_torrents()
        self.send_json({"success": True, "items": items}, status=200, is_head=is_head)

    def _handle_disk_space(self, is_head=False):
        disks = get_disk_space_info()
        self.send_json({"success": True, "disks": disks}, status=200, is_head=is_head)

    def end_headers(self):
        clean_path = self.path.split('?')[0].lower()
        has_cc = any(b'cache-control:' in h.lower() for h in getattr(self, '_headers_buffer', []))
        if not has_cc:
            if clean_path.endswith('.m3u8'):
                self.send_header('Cache-Control', 'no-cache, no-store, must-revalidate')
            elif clean_path.endswith(('.html', '.js', '.json', '.css')) or clean_path in ('/', '/app', '/app/', '/index.html', '/app/index.html'):
                self.send_header('Cache-Control', 'no-cache, must-revalidate')
        has_cors = any(b'access-control-allow-origin' in h.lower() for h in getattr(self, '_headers_buffer', []))
        if not has_cors:
            self.send_header('Access-Control-Allow-Origin', '*')
        super().end_headers()

    def proxy_torrent_api(self, method, body=None, is_head=False):
        """Encaminha requisições de controle para a engine BitTorrent local."""
        if not ensure_torrent_engine():
            self.send_json({"active": False, "error": "Motor BitTorrent/Node.js não disponível"}, status=503, is_head=is_head)
            return

        target_url = f"http://127.0.0.1:8888{self.path}"
        headers = {}
        if 'Content-Type' in self.headers:
            headers['Content-Type'] = self.headers['Content-Type']
        
        req = urllib.request.Request(target_url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=20) as res:
                res_body = res.read()
                self.send_response(res.status)
                for k, v in res.getheaders():
                    if k.lower() == 'content-type':
                        self.send_header(k, v)
                self.send_header('Content-Length', str(len(res_body)))
                self.send_header('Access-Control-Allow-Origin', '*')
                self.end_headers()
                if not is_head:
                    self.wfile.write(res_body)
        except urllib.error.HTTPError as e:
            err_body = e.read()
            self.send_response(e.code)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(err_body)))
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            if not is_head:
                self.wfile.write(err_body)
        except Exception as ex:
            self.send_json({"active": False, "error": f"Erro de comunicação com Torrent Engine: {ex}"}, status=502, is_head=is_head)

    def proxy_webtorrent_stream(self, is_head=False):
        """Transmite blocos de vídeo do torrent com Range Requests HTTP 206."""
        if not ensure_torrent_engine():
            self.send_error(503, "Motor BitTorrent não disponível")
            return

        target_url = f"http://127.0.0.1:8888{self.path}"
        headers = {}
        if 'Range' in self.headers:
            headers['Range'] = self.headers['Range']

        req = urllib.request.Request(target_url, headers=headers, method='HEAD' if is_head else 'GET')
        try:
            with urllib.request.urlopen(req, timeout=30) as res:
                self.send_response(res.status)
                has_len = False
                for k, v in res.getheaders():
                    kl = k.lower()
                    if kl in ('content-type', 'content-length', 'content-range', 'accept-ranges', 'content-disposition'):
                        if kl == 'content-length':
                            has_len = True
                        self.send_header(k, v)
                if not has_len:
                    if is_head:
                        self.send_header('Content-Length', '0')
                    else:
                        self.send_header('Connection', 'close')
                        self.close_connection = True
                self.send_header('Access-Control-Allow-Origin', '*')
                self.end_headers()
                if not is_head:
                    shutil.copyfileobj(res, self.wfile, length=64*1024)
        except urllib.error.HTTPError as e:
            self.send_response(e.code)
            has_len = False
            for k, v in e.headers.items():
                kl = k.lower()
                if kl in ('content-type', 'content-length', 'content-range', 'accept-ranges'):
                    if kl == 'content-length':
                        has_len = True
                    self.send_header(k, v)
            if not has_len:
                if is_head:
                    self.send_header('Content-Length', '0')
                else:
                    self.send_header('Connection', 'close')
                    self.close_connection = True
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            if not is_head:
                try:
                    shutil.copyfileobj(e, self.wfile, length=64*1024)
                except (BrokenPipeError, ConnectionResetError):
                    pass
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as ex:
            self.send_error(502, f"Erro ao transmitir dados do torrent: {ex}")

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header('Content-Length', '0')
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS, HEAD')
        self.send_header('Access-Control-Allow-Headers', '*')
        self.end_headers()

    def do_HEAD(self):
        # Suporte a requisições HEAD (verificação de streams e mídias)
        self.do_GET(is_head=True)

    def do_POST(self):
        client_ip = self.client_address[0]
        parsed = urllib.parse.urlparse(self.path)

        try:
            content_length = int(self.headers.get('Content-Length', 0))
        except (ValueError, TypeError):
            content_length = 0

        if content_length < 0:
            self.send_error(400, "Content-Length inválido")
            return

        # Upload streaming direto de arquivos .m3u/.m3u8 grandes (até 300 MB) sem carregar JSON na RAM
        if parsed.path == '/api/m3u/import_file':
            MAX_RAW_M3U_SIZE = 300 * 1024 * 1024
            if content_length <= 0:
                self.send_json({"status": "error", "message": "Arquivo vazio."}, status=400)
                return
            if content_length > MAX_RAW_M3U_SIZE:
                log_event("⚠️", "SEGURANÇA", f"Upload M3U rejeitado de {client_ip}: {content_length} bytes (limite 300MB)")
                self.send_json({"status": "error", "message": "Arquivo M3U8 excede o limite de 300 MB."}, status=413)
                return

            q_params = urllib.parse.parse_qs(parsed.query)
            pl_name = (q_params.get('name', [''])[0] or '').strip() or "Minha Lista M3U8"
            replace_id = (q_params.get('replaceId', [''])[0] or '').strip() or None

            os.makedirs(DATA_DIR, exist_ok=True)
            tmp_path = os.path.join(DATA_DIR, f".m3u_upload_{os.getpid()}_{threading.get_ident()}_{int(time.time() * 1000)}.tmp")
            try:
                remaining = content_length
                with open(tmp_path, "wb") as out_f:
                    while remaining > 0:
                        chunk = self.rfile.read(min(256 * 1024, remaining))
                        if not chunk:
                            break
                        out_f.write(chunk)
                        remaining -= len(chunk)
                if remaining > 0:
                    self.send_json({"status": "error", "message": "Upload interrompido antes do fim."}, status=400)
                    return

                summary, counts = m3u_catalog.import_playlist_file(
                    DATA_DIR,
                    name=pl_name,
                    file_path=tmp_path,
                    source_type='file',
                    replace_id=replace_id,
                )
                invalidate_catalog_cache()
                log_event("📥", "M3U VOD", f"Arquivo '{summary['name']}' importado por {client_ip}: {counts['movieCount']} filmes, {counts['seriesCount']} séries ({counts['episodeCount']} eps)")
                self.send_json({
                    "status": "ok",
                    "playlist": summary,
                    "counts": counts,
                    "playlists": m3u_catalog.list_playlists_summary(DATA_DIR),
                })
                return
            except ValueError as e:
                self.send_json({"status": "error", "message": str(e)}, status=400)
                return
            except Exception as e:
                self.send_json({"status": "error", "message": f"Falha ao importar arquivo M3U8: {e}"}, status=500)
                return
            finally:
                try:
                    if os.path.exists(tmp_path):
                        os.remove(tmp_path)
                except OSError:
                    pass

        # Limite de segurança de payload (5 MB padrão; até 50 MB apenas para importação M3U/M3U8 via JSON)
        MAX_PAYLOAD_SIZE = 50 * 1024 * 1024 if parsed.path == '/api/m3u/import' else 5 * 1024 * 1024
        if content_length > MAX_PAYLOAD_SIZE:
            limit_mb = MAX_PAYLOAD_SIZE // (1024 * 1024)
            log_event("⚠️", "SEGURANÇA", f"Payload rejeitado de {client_ip}: {content_length} bytes (limite de {limit_mb}MB excedido)")
            self.send_error(413, f"Payload Too Large: o corpo da requisição excede o limite máximo permitido de {limit_mb}MB")
            return

        body = self.rfile.read(content_length) if content_length > 0 else b'{}'
        try:
            payload = json.loads(body.decode('utf-8')) if body else {}
        except Exception:
            payload = {}

        # Rotas da Central de Ferramentas e Gerenciamento (Issue #17)
        if parsed.path == '/api/tools/atualizar_catalogo':
            res = run_catalog_update()
            self.send_json(res)
            return

        if parsed.path == '/api/tools/buscar_metadados':
            api_key = payload.get('apiKey', '') if isinstance(payload, dict) else ''
            res = run_tmdb_enricher(api_key=api_key)
            self.send_json(res)
            return

        if parsed.path == '/api/tools/otimizar_audio':
            res = run_audio_optimizer()
            self.send_json(res)
            return

        # Rotas de Buscador Online de Torrents & Biblioteca Salva (compatibilidade POST)
        if parsed.path == '/api/online_torrents/search':
            self._handle_online_torrents_search(parsed, payload=payload)
            return

        if parsed.path == '/api/online_torrents/streams':
            self._handle_online_torrents_streams(parsed, payload=payload)
            return

        if parsed.path == '/api/online_torrents/saved_files':
            self._handle_online_torrents_saved_files()
            return

        if parsed.path == '/api/disk_space':
            self._handle_disk_space()
            return

        # Rotas de Torrent Streaming (Issue #16)
        if parsed.path.startswith('/api/torrent/'):
            self.proxy_torrent_api('POST', body=body)
            return

        if parsed.path == '/api/open_folder':
            folder_path = payload.get('path', '') if isinstance(payload, dict) else ''
            real_target = resolve_allowed_folder(folder_path)
            if real_target is None:
                self.send_json({"success": False, "error": "Caminho de pasta não permitido"}, status=403)
                return
            ok = open_system_folder(real_target)
            self.send_json({"success": ok}, status=200)
            return

        # 1. Comando do Controle Remoto Virtual (com suporte a Sessão Alvo - Issue #19)
        if parsed.path == '/api/remote/action':
            action = payload.get('action') or urllib.parse.parse_qs(parsed.query).get('action', [''])[0]
            target = payload.get('target', '') or urllib.parse.parse_qs(parsed.query).get('target', [''])[0]
            if action:
                ev = REMOTE_HUB.dispatch(action, payload, target=target)
                if should_log_activity(('remote', client_ip, action, target), 2):
                    dest_info = f" -> tela [{target}]" if target else " -> todas as telas"
                    log_event("📱", "REMOTE ACTION", f"Comando '{action}'{dest_info} recebido de {client_ip}")
                self.send_json({"status": "ok", "action": action, "target": ev.get("target", ""), "id": ev["id"]}, compress=False)
                return
            self.send_error(400, 'Ação não informada')
            return

        # 2. Sincronização de Progresso de Reprodução (Continuar Assistindo)
        if parsed.path == '/api/progress':
            if not isinstance(payload, dict):
                self.send_json({"status": "error", "message": "Payload JSON inválido"}, status=400)
                return
            media_id = payload.get('id')
            try:
                current_time = float(payload.get('currentTime', 0))
                duration = float(payload.get('duration', 0))
            except (ValueError, TypeError):
                self.send_json({"status": "error", "message": "Valores numéricos inválidos"}, status=400)
                return
            if not (math.isfinite(current_time) and math.isfinite(duration)) or current_time < 0 or duration < 0:
                self.send_json({"status": "error", "message": "Valores de tempo inválidos"}, status=400)
                return
            item_info = payload.get('item') if isinstance(payload.get('item'), dict) else {}
            
            if media_id:
                with USER_STATE_LOCK:
                    state_data = load_user_state()
                    wp = state_data.get('watchProgress', {})
                    wl = state_data.get('watchedList', {})
                    
                    # Se duration for 0 ou desconhecida, estima com base no tipo
                    if duration <= 0:
                        duration = 3000.0 if item_info.get('isEpisode') else 7200.0
                    
                    pct = int(round((current_time / duration) * 100)) if duration > 0 else int(payload.get('pct', 0))
                    pct = max(0, min(100, pct))
                    completed = bool(duration > 0 and (pct >= 90 or (current_time / duration) > 0.90 or payload.get('completed')))
                    now_ts = int(time.time() * 1000)
                    
                    ep_num = item_info.get('epNum', item_info.get('episodeNumber', None))
                    
                    wp[str(media_id)] = {
                        "id": str(media_id),
                        "currentTime": current_time,
                        "duration": duration,
                        "pct": pct,
                        "completed": completed,
                        "timestamp": now_ts,
                        "updatedAt": int(time.time()),
                        "title": item_info.get('title', ''),
                        "posterPath": item_info.get('posterPath', ''),
                        "type": 'episode' if item_info.get('isEpisode') else 'movie',
                        "isEpisode": item_info.get('isEpisode', False),
                        "seriesId": item_info.get('seriesId', None),
                        "seriesTitle": item_info.get('seriesTitle', None),
                        "seasonIdx": item_info.get('seasonIdx', None),
                        "epNum": ep_num,
                        "episodeNumber": ep_num
                    }
                    if completed:
                        wl[str(media_id)] = True
                        
                    state_data['watchProgress'] = wp
                    state_data['watchedList'] = wl
                    save_user_state(state_data)
                
                self.send_json({"status": "ok", "id": media_id, "pct": pct, "completed": completed})
                return
            self.send_error(400, 'ID não informado')
            return

        # 2.1 Alternar Status de Assistido (Já Assistidos)
        if parsed.path == '/api/watched/toggle':
            media_id = str(payload.get('id', '')) if isinstance(payload, dict) else ''
            if media_id:
                with USER_STATE_LOCK:
                    state_data = load_user_state()
                    wl = state_data.get('watchedList', {})
                    wp = state_data.get('watchProgress', {})
                    is_watched = not bool(wl.get(media_id))
                    if is_watched:
                        wl[media_id] = True
                        if media_id in wp:
                            wp[media_id]['completed'] = True
                            wp[media_id]['pct'] = 100
                    else:
                        if media_id in wl:
                            del wl[media_id]
                        if media_id in wp:
                            wp[media_id]['completed'] = False
                    state_data['watchedList'] = wl
                    state_data['watchProgress'] = wp
                    save_user_state(state_data)
                self.send_json({"status": "ok", "id": media_id, "watched": is_watched})
                return
            self.send_error(400, 'ID não informado')
            return

        # 3. Alternar Favorito (Minha Lista)
        if parsed.path == '/api/favorite/toggle':
            media_id = str(payload.get('id', '')) if isinstance(payload, dict) else ''
            if media_id:
                with USER_STATE_LOCK:
                    state_data = load_user_state()
                    favs = state_data.get('favorites', [])
                    if media_id in favs:
                        favs.remove(media_id)
                        is_fav = False
                    else:
                        favs.append(media_id)
                        is_fav = True
                    state_data['favorites'] = favs
                    save_user_state(state_data)
                
                self.send_json({"status": "ok", "id": media_id, "isFavorite": is_fav, "favorites": favs})
                return
            self.send_error(400, 'ID não informado')
            return

        # 4. Importação e Restauração de Backup (Issue #14)
        if parsed.path == '/api/user_state/import':
            if not isinstance(payload, dict):
                self.send_error(400, 'Formato inválido de backup (esperado JSON objeto)')
                return
            
            if not any(k in payload for k in ('watchProgress', 'favorites', 'watchedList')):
                self.send_error(400, 'Arquivo de backup inválido: não contém dados do CineLocal')
                return
            
            with USER_STATE_LOCK:
                current_state = load_user_state()
                
                # Merge de favoritos
                new_favs = payload.get('favorites', [])
                if isinstance(new_favs, list):
                    curr_favs = current_state.get('favorites', [])
                    for f in new_favs:
                        if f not in curr_favs:
                            curr_favs.append(f)
                    current_state['favorites'] = curr_favs
                
                # Merge de watchProgress
                new_wp = payload.get('watchProgress', {})
                if isinstance(new_wp, dict):
                    curr_wp = current_state.get('watchProgress', {})
                    for m_id, wp_item in new_wp.items():
                        if isinstance(wp_item, dict):
                            if m_id in curr_wp and isinstance(curr_wp[m_id], dict):
                                curr_ts = curr_wp[m_id].get('updatedAt') or (curr_wp[m_id].get('timestamp', 0) / 1000)
                                new_ts = wp_item.get('updatedAt') or (wp_item.get('timestamp', 0) / 1000)
                                if new_ts >= curr_ts:
                                    curr_wp[m_id] = wp_item
                            else:
                                curr_wp[m_id] = wp_item
                    current_state['watchProgress'] = curr_wp
                
                # Merge de watchedList
                new_wl = payload.get('watchedList', {})
                if isinstance(new_wl, dict):
                    curr_wl = current_state.get('watchedList', {})
                    curr_wl.update(new_wl)
                    current_state['watchedList'] = curr_wl
                
                save_user_state(current_state)
            
            log_event("💾", "BACKUP IMPORT", f"Backup restaurado com sucesso por {client_ip}")
            self.send_json({
                "status": "ok",
                "message": "Backup restaurado com sucesso!",
                "favoritesCount": len(current_state.get('favorites', [])),
                "progressCount": len(current_state.get('watchProgress', {}))
            })
            return

        # 5. Gerenciamento de Listas M3U / M3U8 VOD (Filmes e Séries)
        if parsed.path == '/api/m3u/import':
            if not isinstance(payload, dict):
                self.send_json({"status": "error", "message": "Payload JSON inválido"}, status=400)
                return
            pl_name = str(payload.get('name', '') or '').strip()
            raw_content = payload.get('content', '')
            source_url = str(payload.get('url', '') or '').strip()
            replace_id = payload.get('replaceId') or None

            if isinstance(raw_content, str) and raw_content.strip():
                try:
                    summary, counts = m3u_catalog.import_playlist(
                        DATA_DIR,
                        name=pl_name or "Minha Lista M3U8",
                        content=raw_content,
                        source_type='file',
                        replace_id=replace_id,
                    )
                except ValueError as e:
                    self.send_json({"status": "error", "message": str(e)}, status=400)
                    return
                except Exception as e:
                    self.send_json({"status": "error", "message": f"Falha ao processar lista M3U8: {e}"}, status=500)
                    return
            elif source_url:
                if not pl_name:
                    try:
                        url_path = urllib.parse.urlparse(source_url).path
                        pl_name = os.path.basename(url_path) or urllib.parse.urlparse(source_url).netloc or "Lista M3U8"
                    except Exception:
                        pl_name = "Lista M3U8"
                os.makedirs(DATA_DIR, exist_ok=True)
                tmp_path = os.path.join(DATA_DIR, f".m3u_url_{os.getpid()}_{threading.get_ident()}_{int(time.time() * 1000)}.tmp")
                try:
                    err_msg, err_status = _fetch_m3u_url_to_file(source_url, tmp_path)
                    if err_msg:
                        if err_status == 403:
                            log_event("⚠️", "SEGURANÇA", f"SSRF bloqueado em /api/m3u/import: {source_url} ({err_msg})")
                        self.send_json({"status": "error", "message": err_msg}, status=err_status)
                        return
                    summary, counts = m3u_catalog.import_playlist_file(
                        DATA_DIR,
                        name=pl_name or "Minha Lista M3U8",
                        file_path=tmp_path,
                        source_type='url',
                        source_url=source_url,
                        replace_id=replace_id,
                    )
                except ValueError as e:
                    self.send_json({"status": "error", "message": str(e)}, status=400)
                    return
                except Exception as e:
                    self.send_json({"status": "error", "message": f"Falha ao processar lista M3U8: {e}"}, status=500)
                    return
                finally:
                    try:
                        if os.path.exists(tmp_path):
                            os.remove(tmp_path)
                    except OSError:
                        pass
            else:
                self.send_json({"status": "error", "message": "Envie o conteúdo do arquivo ou uma URL M3U/M3U8 válida."}, status=400)
                return

            invalidate_catalog_cache()
            log_event("📥", "M3U VOD", f"Lista '{summary['name']}' importada por {client_ip}: {counts['movieCount']} filmes, {counts['seriesCount']} séries ({counts['episodeCount']} eps)")
            self.send_json({
                "status": "ok",
                "playlist": summary,
                "counts": counts,
                "playlists": m3u_catalog.list_playlists_summary(DATA_DIR),
            })
            return

        if parsed.path == '/api/m3u/delete':
            if not isinstance(payload, dict):
                self.send_json({"status": "error", "message": "Payload JSON inválido"}, status=400)
                return
            pl_id = str(payload.get('id', '') or '').strip()
            delete_all = bool(payload.get('all', False))
            if not delete_all and not pl_id:
                self.send_json({"status": "error", "message": "Informe o ID da lista ou all=true."}, status=400)
                return
            removed = m3u_catalog.delete_playlist(DATA_DIR, playlist_id=pl_id or None, delete_all=delete_all)
            invalidate_catalog_cache()
            log_event("🗑️", "M3U VOD", f"{removed} lista(s) M3U removida(s) por {client_ip}")
            self.send_json({
                "status": "ok",
                "removed": removed,
                "playlists": m3u_catalog.list_playlists_summary(DATA_DIR),
            })
            return

        if parsed.path == '/api/m3u/refresh':
            if not isinstance(payload, dict):
                self.send_json({"status": "error", "message": "Payload JSON inválido"}, status=400)
                return
            pl_id = str(payload.get('id', '') or '').strip()
            if not pl_id:
                self.send_json({"status": "error", "message": "Informe o ID da lista."}, status=400)
                return
            pl_name, source_url = m3u_catalog.get_playlist_source_url(DATA_DIR, pl_id)
            if not source_url:
                self.send_json({"status": "error", "message": "Esta lista foi importada de um arquivo local e não possui URL para atualização automática."}, status=400)
                return
            os.makedirs(DATA_DIR, exist_ok=True)
            tmp_path = os.path.join(DATA_DIR, f".m3u_ref_{os.getpid()}_{threading.get_ident()}_{int(time.time() * 1000)}.tmp")
            try:
                err_msg, err_status = _fetch_m3u_url_to_file(source_url, tmp_path)
                if err_msg:
                    self.send_json({"status": "error", "message": err_msg}, status=err_status)
                    return
                summary, counts = m3u_catalog.import_playlist_file(
                    DATA_DIR,
                    name=pl_name or "Lista M3U8",
                    file_path=tmp_path,
                    source_type='url',
                    source_url=source_url,
                    replace_id=pl_id,
                )
            except ValueError as e:
                self.send_json({"status": "error", "message": str(e)}, status=400)
                return
            finally:
                try:
                    if os.path.exists(tmp_path):
                        os.remove(tmp_path)
                except OSError:
                    pass
            invalidate_catalog_cache()
            log_event("🔄", "M3U VOD", f"Lista '{summary['name']}' atualizada por {client_ip}")
            self.send_json({
                "status": "ok",
                "playlist": summary,
                "counts": counts,
                "playlists": m3u_catalog.list_playlists_summary(DATA_DIR),
            })
            return

        self.send_error(404, 'Rota POST não encontrada')

    def handle_live_proxy(self, parsed, is_head=False):
        """Proxy transparente e de alta velocidade para streams HLS ao vivo, eliminando bloqueios de CORS, Referer e travamentos de buffer."""
        query = urllib.parse.parse_qs(parsed.query)
        target_url = query.get('url', [None])[0]
        if not target_url:
            self.send_error(400, "Parâmetro 'url' obrigatório")
            return

        ok, err_msg, status_code = is_safe_url(target_url, allow_local_torrent=False)
        if not ok:
            log_event("⚠️", "SEGURANÇA", f"SSRF bloqueado em /api/live_proxy: {target_url} ({err_msg})")
            err_bytes = err_msg.encode('utf-8')
            self.send_response(status_code)
            self.send_header('Content-Type', 'text/plain; charset=utf-8')
            self.send_header('Content-Length', str(len(err_bytes)))
            self.end_headers()
            if not is_head:
                self.wfile.write(err_bytes)
            return

        ref_param = query.get('ref', [None])[0] or query.get('referer', [None])[0]
        ua_param = query.get('ua', [None])[0] or query.get('agent', [None])[0]
        if ref_param:
            ref_param = re.sub(r'[\r\n\x00]', '', ref_param).strip()
            if not ref_param.lower().startswith(('http://', 'https://')):
                ref_param = None
        if ua_param:
            ua_param = re.sub(r'[\r\n\x00]', '', ua_param).strip() or None

        try:
            effective_target_url = target_url
            cached_vod = _get_cached_resolved_vod(target_url, ref_param or "", ua_param or "")
            if cached_vod and cached_vod.get("status_http") == 200:
                c_payload = cached_vod.get("payload") or {}
                if c_payload.get("finalUrl") and not c_payload.get("isHls"):
                    ok_c, _, _ = is_safe_url(c_payload["finalUrl"], allow_local_torrent=False)
                    if ok_c:
                        effective_target_url = c_payload["finalUrl"]

            parsed_target = urllib.parse.urlparse(effective_target_url)
            origin_target = f"{parsed_target.scheme}://{parsed_target.netloc}"

            # Preserva ou atribui o Referer e Origin adequados para evitar 403 Forbidden em CDNs protegidos
            if ref_param:
                effective_referer = ref_param
            else:
                effective_referer = origin_target + '/'

            effective_ua = ua_param or 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36'

            req_headers = {
                'User-Agent': effective_ua,
                'Accept': '*/*',
                'Referer': effective_referer,
                'Origin': origin_target
            }
            if 'Range' in self.headers:
                req_headers['Range'] = self.headers['Range']

            req = urllib.request.Request(effective_target_url, headers=req_headers)
            opener = urllib.request.build_opener(SafeRedirectHandler())
            with opener.open(req, timeout=20) as resp:
                final_url = resp.geturl()
                content_type = resp.headers.get('Content-Type', '')

                is_m3u8 = (
                    'mpegurl' in content_type.lower() or
                    'application/x-mpegurl' in content_type.lower() or
                    '.m3u8' in effective_target_url.lower() or
                    '.m3u8' in final_url.lower()
                )
                if not is_m3u8 and final_url != target_url and resp.status in (200, 206):
                    acao = (resp.headers.get('Access-Control-Allow-Origin') or '').strip()
                    _set_cached_resolved_vod(
                        target_url,
                        ref_param or "",
                        ua_param or "",
                        {
                            "status": "ok",
                            "httpStatus": resp.status,
                            "finalUrl": final_url,
                            "contentType": content_type,
                            "corsAllowed": (acao == '*'),
                            "acceptRanges": 'bytes' in (resp.headers.get('Accept-Ranges', '') or '').lower() or resp.status == 206,
                            "isHls": False,
                            "isHevc": False,
                            "cached": False,
                        },
                        200,
                    )

                # Parâmetros de preservação de cabeçalho para reescrever em todas as URLs filhas
                extra_qs = ''
                if ref_param:
                    extra_qs += f"&ref={urllib.parse.quote(ref_param, safe='')}"
                if ua_param:
                    extra_qs += f"&ua={urllib.parse.quote(ua_param, safe='')}"

                if is_m3u8:
                    if is_head:
                        self.send_response(200)
                        self.send_header('Content-Type', 'application/vnd.apple.mpegurl; charset=utf-8')
                        self.send_header('Content-Length', '0')
                        self.send_header('Access-Control-Allow-Origin', '*')
                        self.send_header('Access-Control-Allow-Methods', 'GET, OPTIONS, HEAD')
                        self.send_header('Access-Control-Allow-Headers', '*')
                        self.send_header('Cache-Control', 'no-cache, no-store, must-revalidate')
                        self.end_headers()
                        return

                    raw_content = resp.read()
                    if raw_content.startswith(b'#EXTM3U') or b'#EXT' in raw_content[:120]:
                        text = raw_content.decode('utf-8', errors='ignore')
                        lines = text.splitlines()
                        rewritten = []
                        for line in lines:
                            l_str = line.strip()
                            if not l_str:
                                rewritten.append(line)
                                continue
                            if l_str.startswith('#'):
                                def replace_uri(match):
                                    inner = match.group(1)
                                    abs_u = urllib.parse.urljoin(final_url, inner)
                                    return f'URI="/api/live_proxy?url={urllib.parse.quote(abs_u, safe="")}{extra_qs}"'
                                l_str = re.sub(r'URI="([^"]+)"', replace_uri, l_str)
                                rewritten.append(l_str)
                            else:
                                abs_u = urllib.parse.urljoin(final_url, l_str)
                                rewritten.append(f'/api/live_proxy?url={urllib.parse.quote(abs_u, safe="")}{extra_qs}')

                        out_bytes = '\n'.join(rewritten).encode('utf-8')
                        self.send_optimized_bytes(
                            out_bytes,
                            'application/vnd.apple.mpegurl; charset=utf-8',
                            status=200,
                            is_head=is_head,
                            cache_control='no-cache, no-store, must-revalidate',
                            extra_headers={
                                'Access-Control-Allow-Methods': 'GET, OPTIONS, HEAD',
                                'Access-Control-Allow-Headers': '*',
                            },
                        )
                        return

                # Segmento binário ou stream VOD (.ts, .aac, .mp4, .mkv, etc.)
                url_path_low = (urllib.parse.urlparse(final_url).path or urllib.parse.urlparse(target_url).path).lower()
                effective_ct = content_type
                if not effective_ct or effective_ct.lower() == 'application/octet-stream':
                    if url_path_low.endswith('.mp4'):
                        effective_ct = 'video/mp4'
                    elif url_path_low.endswith('.mkv'):
                        effective_ct = 'video/x-matroska'
                    elif url_path_low.endswith('.webm'):
                        effective_ct = 'video/webm'
                    elif url_path_low.endswith('.avi'):
                        effective_ct = 'video/x-msvideo'
                    elif not effective_ct:
                        effective_ct = 'video/mp2t'

                is_vod_range = (
                    'Range' in self.headers
                    or 'Content-Range' in resp.headers
                    or url_path_low.endswith(('.mp4', '.mkv', '.webm', '.avi'))
                )
                self.send_response(resp.status)
                self.send_header('Content-Type', effective_ct)
                self.send_header('Access-Control-Allow-Origin', '*')
                self.send_header('Access-Control-Allow-Methods', 'GET, OPTIONS, HEAD')
                self.send_header('Access-Control-Allow-Headers', '*')
                self.send_header('Cache-Control', 'no-store' if is_vod_range else 'public, max-age=3600')
                if 'Accept-Ranges' in resp.headers:
                    self.send_header('Accept-Ranges', resp.headers['Accept-Ranges'])
                if 'Content-Range' in resp.headers:
                    self.send_header('Content-Range', resp.headers['Content-Range'])
                if 'Content-Length' in resp.headers:
                    self.send_header('Content-Length', resp.headers['Content-Length'])
                elif is_head:
                    self.send_header('Content-Length', '0')
                else:
                    self.send_header('Connection', 'close')
                    self.close_connection = True
                self.end_headers()
                if not is_head:
                    try:
                        self.connection.settimeout(30)
                    except OSError:
                        pass
                    try:
                        while True:
                            chunk = resp.read(65536)
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                        pass

        except urllib.error.URLError as e:
            reason_str = str(getattr(e, 'reason', e))
            status = 403 if 'BLOQUEADO:' in reason_str else 502
            try:
                err_bytes = f"Live proxy error: {reason_str}".encode('utf-8')
                self.send_response(status)
                self.send_header('Content-Type', 'text/plain; charset=utf-8')
                self.send_header('Content-Length', str(len(err_bytes)))
                self.end_headers()
                if not is_head:
                    self.wfile.write(err_bytes)
            except Exception:
                pass
        except Exception as e:
            try:
                err_bytes = f"Live proxy error: {str(e)}".encode('utf-8')
                self.send_response(502)
                self.send_header('Content-Type', 'text/plain; charset=utf-8')
                self.send_header('Content-Length', str(len(err_bytes)))
                self.end_headers()
                if not is_head:
                    self.wfile.write(err_bytes)
            except Exception:
                pass

    def do_GET(self, is_head=False):
        client_ip = self.client_address[0]
        parsed = urllib.parse.urlparse(self.path)

        # Alias para catalogo.js na raiz
        if parsed.path in ('/catalogo.js', '/catalogo.js/'):
            cat_file = os.path.join(APP_DIR, 'catalogo.js')
            if os.path.exists(cat_file):
                raw_data, gz_data, etag = _get_cached_static_asset(cat_file)
                self.send_optimized_bytes(
                    raw_data,
                    'application/javascript; charset=utf-8',
                    is_head=is_head,
                    etag=etag,
                    gzip_bytes=gz_data,
                    cache_control='no-cache, must-revalidate',
                )
                return

        # Alias para iptv_verified.json na raiz
        if parsed.path in ('/iptv_verified.json', '/app/iptv_verified.json'):
            iptv_file = os.path.join(APP_DIR, 'iptv_verified.json')
            if os.path.exists(iptv_file):
                raw_data, gz_data, etag = _get_cached_static_asset(iptv_file)
                self.send_optimized_bytes(
                    raw_data,
                    'application/json; charset=utf-8',
                    is_head=is_head,
                    etag=etag,
                    gzip_bytes=gz_data,
                    cache_control='no-cache, must-revalidate',
                )
                return

        # Proxy HLS de TV ao Vivo (Elimina bloqueios de CORS e travamentos de buffer)
        if parsed.path == '/api/live_proxy':
            self.handle_live_proxy(parsed, is_head=is_head)
            return

        # Rotas de Buscador Online de Torrents & Espaço em Disco
        if parsed.path == '/api/online_torrents/search':
            self._handle_online_torrents_search(parsed, is_head=is_head)
            return

        if parsed.path == '/api/online_torrents/streams':
            self._handle_online_torrents_streams(parsed, is_head=is_head)
            return

        if parsed.path == '/api/online_torrents/saved_files':
            self._handle_online_torrents_saved_files(is_head=is_head)
            return

        if parsed.path == '/api/disk_space':
            self._handle_disk_space(is_head=is_head)
            return

        # Rota de Status da Central de Ferramentas (Issue #17)
        if parsed.path == '/api/tools/status':
            caps = get_cached_capabilities()
            status_payload = {
                "success": True,
                "tools": TOOLS_STATE,
                "system": {
                    "vlcAvailable": caps["vlcAvailable"],
                    "ffmpegAvailable": caps["ffmpegAvailable"],
                    "nodeAvailable": caps["nodeAvailable"],
                    "localIp": caps["localIp"],
                    "port": PORT
                },
                "disks": get_disk_space_info()
            }
            self.send_json(status_payload, is_head=is_head)
            return

        # Rotas de Torrent Streaming (Issue #16)
        if parsed.path.startswith('/api/torrent/'):
            self.proxy_torrent_api('GET', is_head=is_head)
            return

        if parsed.path.startswith('/webtorrent/'):
            self.proxy_webtorrent_stream(is_head=is_head)
            return

        # Suporte a PWA Manifest e Service Worker
        if parsed.path == '/manifest.json':
            manifest_file = os.path.join(APP_DIR, 'manifest.json')
            if os.path.exists(manifest_file):
                raw_data, gz_data, etag = _get_cached_static_asset(manifest_file)
                self.send_optimized_bytes(
                    raw_data,
                    'application/manifest+json; charset=utf-8',
                    is_head=is_head,
                    etag=etag,
                    gzip_bytes=gz_data,
                    cache_control='no-cache, must-revalidate',
                )
                return

        if parsed.path == '/sw.js':
            sw_file = os.path.join(APP_DIR, 'sw.js')
            if os.path.exists(sw_file):
                raw_data, gz_data, etag = _get_cached_static_asset(sw_file)
                self.send_optimized_bytes(
                    raw_data,
                    'application/javascript; charset=utf-8',
                    is_head=is_head,
                    etag=etag,
                    gzip_bytes=gz_data,
                    cache_control='no-cache, must-revalidate',
                    extra_headers={'Service-Worker-Allowed': '/'},
                )
                return

        if parsed.path in ('/icon-192.png', '/icon-512.png'):
            icon_file = os.path.join(APP_DIR, os.path.basename(parsed.path))
            if os.path.exists(icon_file):
                raw_data, _, etag = _get_cached_static_asset(icon_file, precompress=False)
                self.send_optimized_bytes(
                    raw_data,
                    'image/png',
                    is_head=is_head,
                    etag=etag,
                    cache_control='public, max-age=86400',
                    compress=False,
                )
                return

        # Atalho para o Controle Remoto Virtual
        if parsed.path in ('/remote', '/remote/', '/controle', '/controle/'):
            self.send_response(302)
            self.send_header('Location', '/app/remote.html')
            self.send_header('Content-Length', '0')
            self.end_headers()
            return

        # API SSE para o Controle Remoto na TV/PC
        if parsed.path == '/api/remote/events':
            try:
                self.connection.settimeout(None)
                self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
            self.send_header('Cache-Control', 'no-cache')
            self.send_header('Connection', 'keep-alive')
            self.send_header('Access-Control-Allow-Origin', '*')
            if is_head:
                self.send_header('Content-Length', '0')
                self.end_headers()
                return
            self.close_connection = True
            self.end_headers()
            
            q = REMOTE_HUB.subscribe()
            try:
                self.wfile.write(b": connected\n\n")
                self.wfile.flush()
                while True:
                    try:
                        ev = q.get(timeout=25)
                        msg = f"data: {json.dumps(ev)}\n\n".encode('utf-8')
                        self.wfile.write(msg)
                        self.wfile.flush()
                    except queue.Empty:
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                REMOTE_HUB.unsubscribe(q)
            return

        # Fallback polling para o Controle Remoto
        if parsed.path == '/api/remote/poll':
            query_params = urllib.parse.parse_qs(parsed.query)
            try:
                since_id = int(query_params.get('since', ['0'])[0])
            except (ValueError, TypeError):
                self.send_json({"status": "error", "message": "Parâmetro 'since' inválido"}, status=400, is_head=is_head)
                return
            events = REMOTE_HUB.get_events_since(since_id)
            self.send_json({"events": events}, is_head=is_head)
            return

        # Listas M3U / M3U8 VOD importadas e consultas paginadas SQLite
        if parsed.path == '/api/m3u/playlists':
            self.send_json({"status": "ok", "playlists": m3u_catalog.list_playlists_summary(DATA_DIR)}, is_head=is_head)
            return

        if parsed.path == '/api/m3u/home':
            self.send_json({"status": "ok", **m3u_catalog.get_home_carousels(DATA_DIR)}, is_head=is_head)
            return

        if parsed.path == '/api/m3u/groups':
            q_params = urllib.parse.parse_qs(parsed.query)
            item_type = q_params.get('type', ['movie'])[0]
            self.send_json({"status": "ok", "groups": m3u_catalog.get_groups(DATA_DIR, item_type=item_type)}, is_head=is_head)
            return

        if parsed.path == '/api/m3u/browse':
            q_params = urllib.parse.parse_qs(parsed.query)
            item_type = q_params.get('type', ['movie'])[0]
            try:
                page = int(q_params.get('page', ['1'])[0])
                limit = int(q_params.get('limit', ['60'])[0])
            except (ValueError, TypeError):
                page, limit = 1, 60
            q_text = q_params.get('q', [''])[0]
            group = q_params.get('group', [''])[0]
            res_f = q_params.get('res', [''])[0]
            audio_f = q_params.get('audio', [''])[0]
            pl_f = q_params.get('playlist', [''])[0]
            kids_only = q_params.get('kids', ['0'])[0] in ('1', 'true', 'True')
            result = m3u_catalog.browse_vod(
                DATA_DIR,
                item_type=item_type,
                page=page,
                limit=limit,
                q=q_text,
                group=group,
                res=res_f,
                audio=audio_f,
                playlist_id=pl_f,
                kids_only=kids_only,
            )
            self.send_json({"status": "ok", **result}, is_head=is_head)
            return

        if parsed.path == '/api/m3u/item':
            q_params = urllib.parse.parse_qs(parsed.query)
            item_id = q_params.get('id', [''])[0].strip()
            item = m3u_catalog.get_item_by_id(DATA_DIR, item_id)
            if not item:
                self.send_json({"status": "error", "message": "Item não encontrado"}, status=404, is_head=is_head)
                return
            self.send_json({"status": "ok", "item": item}, is_head=is_head)
            return

        if parsed.path == '/api/m3u/resolve':
            q_params = urllib.parse.parse_qs(parsed.query)
            target_url = q_params.get('url', [''])[0].strip()
            if not target_url:
                self.send_json({"status": "error", "message": "Parâmetro 'url' obrigatório"}, status=400, is_head=is_head)
                return
            ref_param = q_params.get('ref', [None])[0] or q_params.get('referer', [None])[0]
            ua_param = q_params.get('ua', [None])[0] or q_params.get('agent', [None])[0]
            res_payload, res_status = resolve_m3u_vod_url(target_url, referer=ref_param, user_agent=ua_param)
            if res_status == 403 and 'httpStatus' in res_payload and 'bloqueado' in res_payload.get('message', '').lower():
                log_event("⚠️", "SEGURANÇA", f"SSRF bloqueado em /api/m3u/resolve: {target_url}")
            self.send_json(res_payload, status=res_status, is_head=is_head)
            return

        # Estado global do usuário (Progresso, Favoritos e Assistidos)
        if parsed.path == '/api/user_state':
            state_data = load_user_state()
            self.send_json(state_data, is_head=is_head)
            return

        # Exportação de Backup do Progresso e Favoritos (Issue #14)
        if parsed.path == '/api/user_state/export':
            state_data = load_user_state()
            data = json.dumps(state_data, ensure_ascii=False, indent=2).encode('utf-8')
            filename = datetime.now().strftime("cinelocal_backup_%Y%m%d_%H%M%S.json")
            self.send_response(200)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Disposition', f'attachment; filename="{filename}"')
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            if not is_head:
                self.wfile.write(data)
            log_event("💾", "BACKUP EXPORT", f"Backup gerado e exportado para {client_ip}")
            return

        # Filmes em Cartaz nos Cinemas (TMDb Now Playing)
        if parsed.path == '/api/cinema_releases':
            releases_data = get_cinema_releases()
            self.send_json(releases_data, is_head=is_head)
            return

        # Detecção de faixas de áudio do arquivo
        if parsed.path == '/api/audio_info':
            query_params = urllib.parse.parse_qs(parsed.query)
            video_rel = query_params.get('path', [''])[0]
            full_movie_path = safe_resolve_media_path(MOVIES_DIR, video_rel)
            if not full_movie_path or not os.path.exists(full_movie_path):
                self.send_error(404, 'Arquivo de vídeo não encontrado ou caminho inválido')
                return
            info_data = get_audio_streams_info(full_movie_path)
            self.send_json(info_data, is_head=is_head)
            return

        # Busca e download automático de legendas online
        if parsed.path == '/api/buscar_legendas':
            query_params = urllib.parse.parse_qs(parsed.query)
            video_rel = query_params.get('path', query_params.get('video', ['']))[0]
            title = query_params.get('title', [''])[0]
            imdb = query_params.get('imdb', query_params.get('imdb_id', query_params.get('imdbUrl', [''])))[0]
            season = query_params.get('season', [None])[0]
            episode = query_params.get('episode', [None])[0]
            
            if not video_rel and not title and not imdb:
                res_data = {"success": False, "status": "error", "message": "Identificador do vídeo ou título não fornecido"}
                self.send_json(res_data, status=400, is_head=is_head)
                return
            
            res_data = download_online_subtitle(
                video_rel=video_rel,
                query_title=title,
                imdb_id=imdb,
                season=season,
                episode=episode
            )
            status_code = 200 if res_data.get('success') else 404
            self.send_json(res_data, status=status_code, is_head=is_head)
            return
        
        # Redireciona a raiz e /app/ para a aplicação CineLocal
        if parsed.path in ('/', '', '/index.html', '/app', '/app/'):
            if should_log_activity(('ui', client_ip), 10):
                log_event("🌐", "INTERFACE", f"Cliente conectado ({client_ip})")
            self.send_response(302)
            self.send_header('Location', '/app/index.html')
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
            
        if parsed.path == '/app/index.html':
            if should_log_activity(('ui', client_ip), 10):
                log_event("🌐", "INTERFACE", f"Cliente conectado ({client_ip})")

        if parsed.path.startswith('/CineLocal/'):
            self.send_response(301)
            self.send_header('Location', parsed.path.replace('/CineLocal/', '/app/'))
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
            
        # API de recursos do ambiente (VLC e FFmpeg disponíveis com cache TTL)
        if parsed.path in ('/api/capabilities', '/api/status'):
            caps = get_cached_capabilities()
            self.send_json({
                "vlcAvailable": caps["vlcAvailable"],
                "vlcPath": caps["vlcPath"],
                "ffmpegAvailable": caps["ffmpegAvailable"],
                "ffmpegPath": caps["ffmpegPath"],
                "localIp": caps["localIp"],
                "localUrl": caps["localUrl"],
                "genericUrl": caps["genericUrl"],
                "hostname": caps["hostname"],
                "hostnameUrl": caps["hostnameUrl"]
            }, is_head=is_head)
            return

        # API para extrair legendas embutidas em MKV/MP4
        if parsed.path == '/api/extract_subtitles':
            try:
                query_params = urllib.parse.parse_qs(parsed.query)
                video_rel = query_params.get('path', [''])[0]
                if not video_rel or not safe_resolve_media_path(MOVIES_DIR, video_rel):
                    res = {"success": False, "message": "Caminho de vídeo inválido ou não fornecido"}
                else:
                    res = extract_embedded_subtitles(video_rel)
                self.send_json(res, is_head=is_head)
                return
            except Exception as e:
                self.send_error(500, f'Erro na extração de legendas: {e}')
                return

        # API para sincronizar catálogo dinamicamente (Cache pré-serializado + Gzip + ETag)
        if parsed.path == '/api/filmes':
            try:
                query_params = urllib.parse.parse_qs(parsed.query)
                force_refresh = query_params.get('refresh', ['0'])[0] in ('1', 'true', 'True')
                if force_refresh and should_log_activity(('catalog_refresh', client_ip), 5):
                    log_event("⚡", "CATÁLOGO", f"Recompilação de catálogo solicitada por {client_ip}")
                _, raw_bytes, gz_bytes, etag = get_cached_catalog_payload(force_refresh=force_refresh)
                self.send_optimized_bytes(
                    raw_bytes,
                    'application/json; charset=utf-8',
                    is_head=is_head,
                    etag=etag,
                    gzip_bytes=gz_bytes,
                    cache_control='no-cache, must-revalidate',
                )
                return
            except Exception as e:
                log_event("❌", "ERRO", f"Falha ao carregar catálogo: {e}")
                self.send_error(500, f'Erro ao carregar catálogo: {e}')
                return

        # API para abrir filme diretamente no VLC instalado no PC (suporta arquivo local e torrent stream)
        if parsed.path == '/api/open_vlc':
            try:
                query_params = urllib.parse.parse_qs(parsed.query)
                video_rel = query_params.get('path', [''])[0]
                stream_url = query_params.get('url', [''])[0]
                if not stream_url and video_rel.startswith(('http://', 'https://', 'file://', 'ftp://', 'gopher://', 'pipe:', '-')):
                    stream_url = video_rel

                if stream_url:
                    ok, err_msg, status_code = is_safe_url(stream_url, allow_local_torrent=True)
                    if not ok:
                        log_event("⚠️", "SEGURANÇA", f"URL bloqueada em /api/open_vlc: {stream_url} ({err_msg})")
                        self.send_json({"status": "error", "message": err_msg}, status=status_code, is_head=is_head)
                        return

                vlc_bin = get_vlc_path()
                if not vlc_bin or not os.path.exists(vlc_bin):
                    self.send_json({"status": "error", "message": "VLC Media Player não encontrado no computador"}, status=404, is_head=is_head)
                    return

                creation_flag = (subprocess.CREATE_NEW_PROCESS_GROUP | 0x00000008) if sys.platform == 'win32' else 0

                # 1. Reprodução de Stream HTTP (Torrent / Web Stream)
                if stream_url:
                    vlc_cmd = [vlc_bin, stream_url]
                    title_param = query_params.get('title', [''])[0]
                    safe_title = re.sub(r'[^\w\s-]', '', title_param).strip()
                    if safe_title:
                        cache_dir = os.path.realpath(os.path.join(APP_DIR, 'data', 'torrent_cache'))
                        sub_candidate = os.path.realpath(os.path.join(cache_dir, f"{safe_title}.pt.srt"))
                        if sub_candidate.startswith(cache_dir + os.sep) and os.path.exists(sub_candidate):
                            vlc_cmd.extend(['--sub-file', sub_candidate])
                    if not is_head:
                        subprocess.Popen(vlc_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True, creationflags=creation_flag)
                        log_event("🚀", "VLC TORRENT", f"Abrindo stream no VLC: {stream_url} ({client_ip})")
                    self.send_json({"status": "ok", "message": "VLC iniciado com streaming", "vlc": vlc_bin}, is_head=is_head)
                    return

                # 2. Reprodução de Arquivo Local em disco
                full_movie_path = safe_resolve_media_path(MOVIES_DIR, video_rel) if video_rel else None
                if full_movie_path and os.path.exists(full_movie_path):
                    if not is_head:
                        record_watch_for_path(full_movie_path)
                        vlc_cmd = [vlc_bin, full_movie_path]
                        base_no_ext = os.path.splitext(full_movie_path)[0]
                        candidate_srt = base_no_ext + '.srt'
                        if os.path.exists(candidate_srt):
                            vlc_cmd.extend(['--sub-file', candidate_srt])
                        subprocess.Popen(vlc_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True, creationflags=creation_flag)
                        movie_name = os.path.basename(full_movie_path)
                        log_event("🚀", "VLC EXTERNO", f"Abrindo '{movie_name}' ({client_ip})")
                    self.send_json({"status": "ok", "message": "VLC iniciado", "vlc": vlc_bin}, is_head=is_head)
                    return
                else:
                    self.send_json({"status": "error", "message": "Arquivo não encontrado no disco"}, status=404, is_head=is_head)
                    return
            except Exception as e:
                self.send_error(500, f'Erro ao abrir no VLC: {e}')
                return
        # API de streaming em tempo real com áudio compatível para navegador/TV
        if parsed.path == '/api/stream':
            try:
                query_params = urllib.parse.parse_qs(parsed.query)
                video_rel = query_params.get('path', [''])[0]
                stream_url = query_params.get('url', [''])[0]
                if not stream_url and video_rel.startswith(('http://', 'https://', 'file://', 'ftp://', 'gopher://', 'pipe:', '-')):
                    stream_url = video_rel

                if stream_url:
                    ok, err_msg, status_code = is_safe_url(stream_url, allow_local_torrent=True)
                    if not ok:
                        log_event("⚠️", "SEGURANÇA", f"URL bloqueada em /api/stream: {stream_url} ({err_msg})")
                        self.send_error(status_code, err_msg)
                        return

                ss_raw = query_params.get('ss', ['0'])[0]
                try:
                    seek_val = max(0.0, float(ss_raw))
                    if not math.isfinite(seek_val):
                        seek_val = 0.0
                except (ValueError, TypeError):
                    seek_val = 0.0
                
                ffmpeg_bin = get_ffmpeg_bin()
                if not ffmpeg_bin:
                    self.send_error(500, 'FFmpeg não disponível para streaming')
                    return

                transcode_video = query_params.get('transcode', ['0'])[0] in ('1', 'true', 'True')
                ref_param = query_params.get('ref', [''])[0]
                ua_param = query_params.get('ua', [''])[0]
                ref_clean = re.sub(r'[\r\n\x00]', '', ref_param or '').strip() if ref_param else ""
                if ref_clean and not ref_clean.lower().startswith(('http://', 'https://')):
                    ref_clean = ""
                ua_clean = re.sub(r'[\r\n\x00]', '', ua_param or '').strip() if ua_param else ""

                if stream_url:
                    input_source = stream_url
                    cached_vod = _get_cached_resolved_vod(stream_url, ref_clean, ua_clean) or _get_cached_resolved_vod(stream_url)
                    if cached_vod and cached_vod.get("status_http") == 200:
                        c_url = (cached_vod.get("payload") or {}).get("finalUrl")
                        if c_url:
                            ok_c, _, _ = is_safe_url(c_url, allow_local_torrent=True)
                            if ok_c:
                                input_source = c_url
                    movie_name = query_params.get('title', ['Stream de Torrent'])[0]
                    audio_idx = 0
                    map_audio = "0:a:0?"
                else:
                    full_movie_path = safe_resolve_media_path(MOVIES_DIR, video_rel)
                    if not full_movie_path or not os.path.exists(full_movie_path):
                        self.send_error(404, 'Arquivo de vídeo não encontrado')
                        return
                    input_source = full_movie_path
                    audio_idx = query_params.get('audio', [''])[0] or get_best_audio_stream(full_movie_path)
                    if not re.fullmatch(r'\d+', str(audio_idx)):
                        self.send_error(400, 'Parâmetro audio inválido')
                        return
                    map_audio = f"0:{audio_idx}"
                    movie_name = os.path.basename(full_movie_path)

                if is_head:
                    self.send_response(200)
                    self.send_header('Content-Type', 'video/mp4')
                    self.send_header('Content-Length', '0')
                    self.send_header('Access-Control-Allow-Origin', '*')
                    self.send_header('Cache-Control', 'no-cache')
                    self.end_headers()
                    return

                cmd_prefix = [
                    ffmpeg_bin,
                    "-nostdin",
                    "-nostats",
                    "-loglevel", "error",
                ]
                if seek_val > 0:
                    cmd_prefix.extend(["-ss", str(seek_val)])
                if stream_url:
                    cmd_prefix.extend([
                        "-user_agent", ua_clean or "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
                    ])
                    if ref_clean:
                        cmd_prefix.extend(["-headers", f"Referer: {ref_clean}\r\n"])
                    cmd_prefix.extend([
                        "-reconnect", "1",
                        "-reconnect_streamed", "1",
                        "-reconnect_delay_max", "2",
                        "-rw_timeout", "15000000",
                        "-probesize", "2000000",
                        "-analyzeduration", "2000000",
                        "-fflags", "+nobuffer+discardcorrupt",
                        "-protocol_whitelist", "http,https,tcp,tls,crypto",
                    ])

                if transcode_video:
                    enc_name, video_codec_args = get_best_h264_encoder_args(ffmpeg_bin)
                else:
                    enc_name, video_codec_args = ("copy", ["-c:v", "copy"])

                def _build_stream_cmd(codec_args):
                    return [
                        *cmd_prefix,
                        "-i", input_source,
                        "-map", "0:v:0",
                        "-map", map_audio,
                        *codec_args,
                        "-c:a", "aac",
                        "-b:a", "192k",
                        "-ac", "2",
                        "-f", "mp4",
                        "-movflags", "frag_keyframe+empty_moov+default_base_moof",
                        "pipe:1",
                    ]

                log_event("🔊", "DIRECT STREAM", f"{f'Transcodificando H264 ({enc_name})+AAC' if transcode_video else 'Remuxando stream AAC'} para '{movie_name}' ({client_ip})")

                proc, first_chunk, err_chunks, t_err = _start_ffmpeg_and_read_first(_build_stream_cmd(video_codec_args))

                if not first_chunk and transcode_video and enc_name != "libx264":
                    _cleanup_proc(proc)
                    t_err.join(timeout=0.5)
                    log_event("⚠️", "DIRECT STREAM", f"Encoder {enc_name} não produziu dados para '{movie_name}', tentando libx264 (CPU)")
                    proc, first_chunk, err_chunks, t_err = _start_ffmpeg_and_read_first(_build_stream_cmd(list(_LIBX264_ARGS)))

                if not first_chunk:
                    _cleanup_proc(proc)
                    t_err.join(timeout=0.5)
                    err_text = b"".join(err_chunks).decode("utf-8", errors="ignore").strip()
                    err_clean = re.sub(r'[\r\n]+', ' ', err_text).strip()
                    log_event("⚠️", "DIRECT STREAM", f"FFmpeg falhou para '{movie_name}': {err_clean[:300] or 'sem dados de vídeo'}")
                    self.send_error(502, f"Falha na conversão FFmpeg: {err_clean[:160] or 'sem dados de vídeo'}")
                    return

                try:
                    self.connection.settimeout(None)
                except OSError:
                    pass
                self.close_connection = True
                self.send_response(200)
                self.send_header('Content-Type', 'video/mp4')
                self.send_header('Connection', 'close')
                self.send_header('Access-Control-Allow-Origin', '*')
                self.send_header('Cache-Control', 'no-cache')
                self.end_headers()

                try:
                    self.wfile.write(first_chunk)
                    while True:
                        chunk = proc.stdout.read(65536)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                finally:
                    _cleanup_proc(proc)
                return
            except Exception as e:
                self.send_error(500, f'Erro no streaming: {e}')
                return
        
        if is_head:
            return super().do_HEAD()
        return super().do_GET()

    def send_head(self):
        """Suporte a HTTP 206 Partial Content / Range para seek rápido em vídeos"""
        self._range_remaining = None
        path = self.translate_path(self.path)
        real_base = os.path.realpath(MOVIES_DIR)
        real_videos = os.path.realpath(USER_CINELOCAL_DIR)
        real_target = os.path.realpath(path)
        is_in_movies = (real_target == real_base or real_target.startswith(real_base + os.sep))
        is_in_videos = (real_target == real_videos or real_target.startswith(real_videos + os.sep))
        if not (is_in_movies or is_in_videos) or not is_allowed_static_path(real_target, self.path):
            self.send_error(403, 'Acesso proibido')
            return None

        if os.path.isdir(path):
            self.send_error(403, 'Listagem de diretório não permitida')
            return None
            
        if not os.path.exists(path):
            self.send_error(404, 'Arquivo não encontrado')
            return None
        
        lower_path = path.lower()
        client_ip = self.client_address[0]
        if any(lower_path.endswith(ext) for ext in ('.mp4', '.mkv', '.avi', '.mov', '.webm', '.m4v')):
            fname = os.path.basename(path)
            if should_log_activity(('stream', client_ip, path), 12):
                log_event("🍿", "STREAMING", f"Reproduzindo '{fname}' para {client_ip}")
        elif lower_path.endswith('.srt'):
            fname = os.path.basename(path)
            if should_log_activity(('sub', client_ip, path), 10):
                log_event("💬", "LEGENDA", f"Carregando legenda: '{fname}' ({client_ip})")

        ctype = self.guess_type(path)
        if lower_path.endswith('.mkv'):
            ctype = 'video/x-matroska'
        elif lower_path.endswith(('.mp4', '.m4v')):
            ctype = 'video/mp4'
        elif lower_path.endswith('.srt'):
            ctype = 'text/plain; charset=utf-8'

        try:
            f = open(path, 'rb')
        except OSError:
            self.send_error(404, 'Erro ao abrir arquivo')
            return None

        fs = os.fstat(f.fileno())
        size = fs[6]
        ext = os.path.splitext(lower_path)[1]
        etag = f'"{fs.st_mtime_ns:x}-{size:x}"'
        is_image = ext in _IMAGE_EXTS
        is_compressible = ext in _COMPRESSIBLE_EXTS
        cache_control = 'public, max-age=86400' if is_image else ('no-cache, must-revalidate' if is_compressible else None)
        
        range_header = self.headers.get('Range')
        if range_header and range_header.lower().startswith('bytes='):
            spec = range_header[6:].split(',')[0].strip()
            if '-' in spec:
                start_str, end_str = [p.strip() for p in spec.split('-', 1)]
                if start_str != '' or end_str != '':
                    if size == 0:
                        self.send_response(416)
                        self.send_header('Content-Range', 'bytes */0')
                        self.send_header('Content-Length', '0')
                        self.end_headers()
                        f.close()
                        return None
                    try:
                        if start_str == '':
                            suffix = int(end_str)
                            if suffix <= 0:
                                raise IndexError("suffix <= 0")
                            start = max(0, size - suffix)
                            end = size - 1
                        else:
                            start = int(start_str)
                            end = int(end_str) if end_str != '' else size - 1
                            if start < 0 or start >= size or end < start:
                                raise IndexError("range out of bounds")
                            end = min(end, size - 1)
                    except IndexError:
                        self.send_response(416)
                        self.send_header('Content-Range', f'bytes */{size}')
                        self.send_header('Content-Length', '0')
                        self.end_headers()
                        f.close()
                        return None
                    except ValueError:
                        start = None

                    if start is not None:
                        length = end - start + 1
                        self._range_remaining = length
                        self.send_response(206)
                        self.send_header('Content-Type', ctype)
                        self.send_header('Content-Range', f'bytes {start}-{end}/{size}')
                        self.send_header('Content-Length', str(length))
                        self.send_header('Accept-Ranges', 'bytes')
                        self.send_header('Access-Control-Allow-Origin', '*')
                        self.end_headers()
                        f.seek(start)
                        return f

        if self._etag_matches(etag):
            self.send_304(etag, cache_control or 'no-cache, must-revalidate')
            f.close()
            return None

        if is_compressible and 1024 <= size <= 4 * 1024 * 1024 and self.accepts_gzip():
            try:
                _, gz_bytes, cached_etag = _get_cached_static_asset(path)
                if gz_bytes is not None:
                    f.close()
                    self.send_response(200)
                    self.send_header('Content-Type', ctype)
                    self.send_header('Content-Encoding', 'gzip')
                    self.send_header('Vary', 'Accept-Encoding')
                    self.send_header('ETag', cached_etag)
                    self.send_header('Cache-Control', cache_control or 'no-cache, must-revalidate')
                    self.send_header('Content-Length', str(len(gz_bytes)))
                    self.send_header('Accept-Ranges', 'bytes')
                    self.send_header('Access-Control-Allow-Origin', '*')
                    self.end_headers()
                    return io.BytesIO(gz_bytes)
            except Exception:
                pass
        
        self.send_response(200)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(size))
        self.send_header('ETag', etag)
        if cache_control:
            self.send_header('Cache-Control', cache_control)
        self.send_header('Accept-Ranges', 'bytes')
        self.send_header('Access-Control-Allow-Origin', '*')
        self.end_headers()
        return f

class ThreadingServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

def is_port_in_use(port):
    """Verifica se o servidor CineLocal já está em execução nesta porta."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex(('127.0.0.1', port)) == 0

def run(open_browser=None):
    ensure_videos_junction()
    if open_browser is None:
        open_browser = True
        if "--no-browser" in sys.argv:
            open_browser = False
        elif "--browser" in sys.argv:
            open_browser = True

    local_ip = get_local_ip()
    hostname = socket.gethostname().lower()
    local_url = f'http://localhost:{PORT}/'
    tv_url = f'http://{local_ip}:{PORT}/'
    generic_url = f'http://cinelocal.local:{PORT}/'
    hostname_url = f'http://{hostname}.local:{PORT}/'

    # Se o servidor já estiver rodando, não duplica nem trava com erro de socket
    if is_port_in_use(PORT):
        print("\n" + "=" * 76)
        print(f"  🍿 CINELOCAL • O SERVIDOR JÁ ESTÁ EM EXECUÇÃO NA PORTA {PORT}")
        print("=" * 76)
        print(f"\n  🌐 No seu Computador:   {local_url}")
        print(f"  📺 Endereço Genérico:   {generic_url}")
        print(f"  📱 Na sua Smart TV:     {tv_url}\n")
        if open_browser:
            print("  🚀 Abrindo o CineLocal no navegador...\n")
            try:
                webbrowser.open(local_url)
            except Exception:
                pass
        return

    # Inicia o responder mDNS em segundo plano para que cinelocal.local funcione na rede Wi-Fi
    try:
        start_mdns_responder(local_ip, host="cinelocal")
    except Exception:
        pass

    # Sincroniza o catálogo apenas se catalogo.js ou data/catalog.json ainda não existirem
    catalog_path = os.path.join(APP_DIR, 'catalogo.js')
    catalog_json = os.path.join(DATA_DIR, 'catalog.json')
    if not os.path.exists(catalog_path) or not os.path.exists(catalog_json):
        print("\n📦 Primeiro uso detectado: gerando catálogo inicial...")
        try:
            get_cached_catalog(force_refresh=True)
        except Exception as e:
            log_event("⚠️", "CATÁLOGO", f"Aviso ao compilar catálogo: {e}")
    else:
        # Carrega o catálogo na memória em < 2ms
        get_cached_catalog(force_refresh=False)
    
    vlc_bin = get_vlc_path()
    ffmpeg_bin = get_ffmpeg_bin()
    vlc_status = f"✅ Ativo ({os.path.basename(vlc_bin)})" if vlc_bin else "⚠️  Não detectado (Opcional - codecs TrueHD/DTS)"
    ffmpeg_status = f"✅ Ativo ({os.path.basename(ffmpeg_bin)})" if ffmpeg_bin else "⚠️  Não detectado (Opcional - áudio web)"

    banner = f"""
================================================================================
  🍿 CINELOCAL • SERVIDOR DE STREAMING ATIVO (MULTITHREAD)
================================================================================

  🌐 No seu Computador:   {local_url}
  📺 Endereço Genérico:   {generic_url}
  📱 Na Smart TV / Cel:   {tv_url} ou {hostname_url}
  🎮 Controle Remoto:     {generic_url}remote

  ⚡ HTTP 206 Streaming:  Ativo (seek instantâneo em 1080p e 4K)
  🚀 VLC Media Player:    {vlc_status}
  🎵 Motor FFmpeg:        {ffmpeg_status}

  💡 Pressione Ctrl + C no terminal para encerrar o servidor.
================================================================================
"""
    print(banner)
    print("📡 Aguardando conexões e reproduções de mídia...\n")
    
    if open_browser:
        def _open_single_tab():
            time.sleep(0.4)
            try:
                webbrowser.open(local_url)
            except Exception:
                pass
        threading.Thread(target=_open_single_tab, daemon=True).start()
    
    with ThreadingServer(('0.0.0.0', PORT), CineLocalStreamingHandler) as httpd:
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\n👋 Servidor CineLocal encerrado com sucesso. Bom filme!\n")

if __name__ == '__main__':
    run()
