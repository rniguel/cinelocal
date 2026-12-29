# -*- coding: utf-8 -*-
"""
Script de atualização do catálogo e legendas para o CineLocal.
Escaneia as pastas media/filmes e media/series, extrai metadados e compila o catalogo.js.
Higieniza tags de legendas (eliminando tags indesejadas como <font>, {y:i}, etc.).
"""

import os
import json
import re
import subprocess
import sys
import shutil
import time

try:
    sys.stdout.reconfigure(line_buffering=True, encoding='utf-8')
except Exception:
    pass

# Ensure APP_DIR is in sys.path
APP_DIR = os.path.dirname(os.path.abspath(__file__))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from metadata_db import get_movie_info, get_series_info, get_episode_info
ROOT_DIR = os.path.dirname(APP_DIR)
MEDIA_DIR = os.path.join(ROOT_DIR, 'media')
FILMES_DIR = os.path.join(MEDIA_DIR, 'filmes')
SERIES_DIR = os.path.join(MEDIA_DIR, 'series')
AUDIO_CACHE_FILE = os.path.join(APP_DIR, '.audio_cache.json')

def get_ffmpeg_bin():
    """Localiza o FFmpeg na pasta app/bin, no PATH do sistema ou em caminhos padroes."""
    local_bin = os.path.join(APP_DIR, 'bin', 'ffmpeg.exe')
    if os.path.exists(local_bin):
        return local_bin
    system_bin = shutil.which('ffmpeg')
    if system_bin:
        return system_bin
    for candidate in [
        r'C:\ffmpeg\bin\ffmpeg.exe',
        r'C:\Program Files\ffmpeg\bin\ffmpeg.exe',
        os.path.expandvars(r'%LOCALAPPDATA%\Microsoft\WinGet\Links\ffmpeg.exe'),
        '/usr/bin/ffmpeg',
        '/usr/local/bin/ffmpeg',
        '/opt/homebrew/bin/ffmpeg',
        '/snap/bin/ffmpeg'
    ]:
        if os.path.exists(candidate):
            return candidate
    return None

TMDB_CACHE_FILE = os.path.join(APP_DIR, 'tmdb_metadata_cache.json')
_TMDB_CACHE = None

TMDB_GENRES_MAP = {
    28: 'Ação', 12: 'Aventura', 16: 'Animação', 35: 'Comédia', 80: 'Crime',
    99: 'Documentário', 18: 'Drama', 10751: 'Família', 14: 'Fantasia',
    36: 'História', 27: 'Terror', 10402: 'Música', 9648: 'Mistério',
    10749: 'Romance', 878: 'Ficção Científica', 10770: 'Cinema TV',
    53: 'Thriller', 10752: 'Guerra', 37: 'Faroeste',
    10759: 'Ação & Aventura', 10762: 'Kids', 10763: 'Notícias',
    10764: 'Reality', 10765: 'Ficção & Fantasia', 10766: 'Novela',
    10767: 'Talk', 10768: 'Guerra & Política'
}

def get_tmdb_cache():
    global _TMDB_CACHE
    if _TMDB_CACHE is not None:
        return _TMDB_CACHE
    if os.path.exists(TMDB_CACHE_FILE):
        try:
            with open(TMDB_CACHE_FILE, 'r', encoding='utf-8') as f:
                _TMDB_CACHE = json.load(f)
                return _TMDB_CACHE
        except Exception:
            _TMDB_CACHE = {}
    else:
        _TMDB_CACHE = {}
    return _TMDB_CACHE

def find_tmdb_fallback(title, year=None, is_series=False):
    """Localiza metadados oficiais do TMDb em cache para preenchimento automático (Issue #11)."""
    cache = get_tmdb_cache()
    if not cache:
        return None
    
    clean_target = re.sub(r'[^a-zA-Z0-9]', '', title.lower())
    matched_entry = None
    
    # 1. Busca por chave direta (movie_nome_ano / series_nome_ano)
    prefix = 'series_' if is_series else 'movie_'
    for k, v in cache.items():
        if not isinstance(v, dict):
            continue
        if k.startswith(prefix):
            clean_k = re.sub(r'[^a-zA-Z0-9]', '', k.replace(prefix, '').lower())
            if clean_target in clean_k or clean_k in clean_target:
                matched_entry = v
                break
                
    # 2. Busca por título / nome interno
    if not matched_entry:
        for k, v in cache.items():
            if not isinstance(v, dict):
                continue
            v_title = v.get('title') or v.get('name') or v.get('original_title') or ''
            clean_v = re.sub(r'[^a-zA-Z0-9]', '', v_title.lower())
            if clean_target == clean_v or (len(clean_target) > 4 and clean_target in clean_v):
                matched_entry = v
                break
                
    if not matched_entry:
        return None
        
    overview = matched_entry.get('overview') or ''
    rating = round(float(matched_entry.get('vote_average', 0)), 1)
    genre_ids = matched_entry.get('genre_ids', [])
    genres = [TMDB_GENRES_MAP[gid] for gid in genre_ids if gid in TMDB_GENRES_MAP]
    tmdb_id = matched_entry.get('id')
    
    res = {}
    if overview.strip():
        res['overview'] = overview.strip()
    if rating > 0:
        res['rating'] = rating
    if genres:
        res['genres'] = genres
    if tmdb_id:
        res['tmdbUrl'] = f"https://www.themoviedb.org/{'tv' if is_series else 'movie'}/{tmdb_id}"
    return res if res else None


def normalize_cache_key(path_str):
    if not path_str:
        return ''
    norm = str(path_str).replace('\\', '/')
    idx = norm.lower().find('media/')
    if idx != -1:
        return norm[idx:]
    return norm

def get_cache_key(filepath):
    try:
        rel = os.path.relpath(filepath, ROOT_DIR).replace('\\', '/')
        return normalize_cache_key(rel)
    except Exception:
        return normalize_cache_key(filepath)

def load_audio_cache():
    if os.path.exists(AUDIO_CACHE_FILE):
        try:
            with open(AUDIO_CACHE_FILE, 'r', encoding='utf-8') as f:
                raw_data = json.load(f)
            cache = {}
            for k, v in raw_data.items():
                rel_k = normalize_cache_key(k)
                cache[rel_k] = v
                cache[k] = v
                cache[os.path.normpath(k)] = v
            return cache
        except Exception:
            return {}
    return {}

def save_audio_cache(cache):
    try:
        # Salva apenas chaves relativas para portabilidade total entre computadores
        cleaned = {}
        for k, v in cache.items():
            rel_k = normalize_cache_key(k)
            cleaned[rel_k] = v
        with open(AUDIO_CACHE_FILE, 'w', encoding='utf-8') as f:
            json.dump(cleaned, f, ensure_ascii=False, indent=2)
    except Exception:
        pass

def probe_audio_and_subs(filepath, cache, stats=None):
    try:
        mtime = os.path.getmtime(filepath)
    except Exception:
        return {'audio': 'DUB', 'audioLabel': 'Dublado', 'hasEmbeddedSubtitles': False}
    
    norm_path = os.path.normpath(filepath)
    rel_key = get_cache_key(filepath)
    
    cached_item = cache.get(rel_key) or cache.get(norm_path) or cache.get(filepath)
    if cached_item and cached_item.get('mtime') == mtime:
        if stats is not None:
            stats['cache_hits'] += 1
        return cached_item
    
    if stats is not None:
        stats['new_probes'] += 1
        print(f"      🔊 [FFmpeg Probe] {os.path.basename(filepath)}")
    
    audio_langs = []
    has_sub = False
    video_height = 0
    lower_name = os.path.basename(filepath).lower()
    
    ffmpeg_bin = get_ffmpeg_bin()
    if ffmpeg_bin:
        try:
            cmd = [ffmpeg_bin, '-i', filepath]
            proc = subprocess.run(
                cmd,
                stderr=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                text=True,
                encoding='utf-8',
                errors='ignore',
                timeout=25
            )
            for line in proc.stderr.splitlines():
                if 'Video:' in line and video_height == 0:
                    m_res = re.search(r'(\d{3,4})x(\d{3,4})', line)
                    if m_res:
                        video_height = int(m_res.group(2))
                if 'Audio:' in line:
                    m = re.search(r'Stream #0:\d+(?:\[0x[0-9a-fA-F]+\])?(?:\(([a-zA-Z]{2,4})\))?: Audio:', line)
                    lang = m.group(1).lower() if (m and m.group(1)) else 'und'
                    audio_langs.append(lang)
                if 'Subtitle:' in line:
                    has_sub = True
        except subprocess.TimeoutExpired:
            print(f"      ⚠️ [Timeout] FFmpeg excedeu o limite de 25s ao analisar '{os.path.basename(filepath)}'")
        except Exception:
            pass
            
    has_por = any(l in ('por', 'pob', 'pt', 'bra', 'portuguese') for l in audio_langs)
    has_other = any(l in ('eng', 'und', 'jpn', 'fre', 'spa', 'ger', 'ita', 'english') for l in audio_langs)
    
    if 'dual' in lower_name or (has_por and has_other) or len(audio_langs) > 1:
        audio_type = 'DUAL'
        audio_label = 'Dual Áudio'
    elif has_por or 'dub' in lower_name:
        audio_type = 'DUB'
        audio_label = 'Dublado'
    elif has_other or 'leg' in lower_name:
        audio_type = 'LEG'
        audio_label = 'Legendado'
    else:
        audio_type = 'DUB'
        audio_label = 'Dublado'
        
    info = {
        'mtime': mtime,
        'audio': audio_type,
        'audioLabel': audio_label,
        'audioTracks': audio_langs,
        'hasEmbeddedSubtitles': has_sub,
        'videoHeight': video_height
    }
    cache[rel_key] = info
    cache[norm_path] = info
    return info


def clean_sub_text(raw_text):
    if not raw_text:
        return ''
    # Normaliza quebras de linha
    t = raw_text.replace('\r\n', '\n').replace('\r', '\n')
    # Remove tags de posicionamento ASS/SSA como {\an8}, {y:i}, etc.
    t = re.sub(r'\{[^}]+\}', '', t)
    # Remove tags <font ...> e </font>
    t = re.sub(r'</?font[^>]*>', '', t, flags=re.IGNORECASE)
    # Converte <br/> para \n para padronizar
    t = re.sub(r'<br\s*/?>', '\n', t, flags=re.IGNORECASE)
    # Limpa tags HTML residuais (mantendo apenas i, b, u)
    t = re.sub(r'</?(?!i\b|b\b|u\b)[a-z0-9_-]+[^>]*>', '', t, flags=re.IGNORECASE)
    # Remove espaços extras por linha preservando quebras de linha limpas
    lines = [re.sub(r'[ \t]+', ' ', line).strip() for line in t.split('\n')]
    lines = [line for line in lines if line]
    return '\n'.join(lines)

def parse_srt(content):
    blocks = re.split(r'\r?\n\r?\n+', content.strip())
    cues = []
    for b in blocks:
        lines = b.strip().split('\n')
        if len(lines) < 2:
            continue
        idx = 1 if lines[0].strip().isdigit() else 0
        if idx >= len(lines) or '-->' not in lines[idx]:
            continue
        m = re.match(r'(\d{1,2}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(\d{1,2}):(\d{2}):(\d{2})[,.](\d{3})', lines[idx])
        if not m:
            continue
        s = int(m.group(1))*3600 + int(m.group(2))*60 + int(m.group(3)) + int(m.group(4))/1000.0
        e = int(m.group(5))*3600 + int(m.group(6))*60 + int(m.group(7)) + int(m.group(8))/1000.0
        raw_txt = '\n'.join(lines[idx+1:]).strip()
        cleaned_txt = clean_sub_text(raw_txt)
        if cleaned_txt:
            cues.append([round(s, 2), round(e, 2), cleaned_txt])
    return cues

def get_resolution(name, video_height=0):
    if '2160p' in name or '4K' in name or video_height >= 2000:
        return '4K UHD'
    elif '1080p' in name or video_height >= 1000:
        return '1080p'
    elif '720p' in name or video_height >= 700:
        return '720p'
    return 'HD'

def get_year(name):
    m = re.search(r'\((\d{4})\)', name)
    return int(m.group(1)) if m else 0

def clean_title(name):
    stem = os.path.splitext(name)[0]
    stem = re.sub(r'\s*\[.*?\]', '', stem)
    stem = re.sub(r'\s*\(\d{4}\)', '', stem)
    stem = re.sub(r'^\d{2}\s*-\s*', '', stem)
    return stem.strip()

def parse_subtitles_for_dir(dir_path, rel_prefix, subtitles_db):
    srts = [f for f in sorted(os.listdir(dir_path)) if f.lower().endswith('.srt') and os.path.getsize(os.path.join(dir_path, f)) > 0]
    subtitles = []
    for s in srts:
        srel = f'{rel_prefix}/{s}'.replace('\\', '/')
        low = s.lower()
        label = 'Português'
        lang = 'pt'
        if '.forced' in low:
            label = 'Português (Forçada)'
            lang = 'pt-forced'
        elif '.en.' in low or low.endswith('.en.srt'):
            label = 'Inglês'
            lang = 'en'
        elif '.pt-br.' in low or '.pt.' in low or low.endswith(('.pt-br.srt', '.pt.srt')):
            label = 'Português (Brasil)'
            lang = 'pt'
        
        subtitles.append({
            'filename': s,
            'path': srel,
            'label': label,
            'lang': lang
        })
        content = None
        for enc in ('utf-8-sig', 'utf-8', 'cp1252', 'latin-1'):
            try:
                with open(os.path.join(dir_path, s), 'r', encoding=enc) as sf:
                    content = sf.read()
                    break
            except Exception:
                continue
        if content:
            subtitles_db[srel] = parse_srt(content)
        else:
            print(f'Erro ao ler legenda {srel}')
    return subtitles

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

def ensure_videos_junction():
    """Garante que a pasta 'Vídeos' dentro de media/filmes aponte para a pasta nativa de Vídeos do usuário."""
    try:
        videos_sys = os.path.join(get_system_videos_dir(), "CineLocal")
        os.makedirs(videos_sys, exist_ok=True)
        junction_path = os.path.join(ROOT_DIR, "media", "filmes", "Vídeos")
        if not os.path.exists(junction_path):
            if sys.platform == "win32":
                import _winapi
                _winapi.CreateJunction(videos_sys, junction_path)
            else:
                os.symlink(videos_sys, junction_path)
    except Exception:
        pass

def build_catalog():
    t_start = time.time()
    movies_catalog = []
    series_catalog = []
    subtitles_db = {}
    audio_cache = load_audio_cache()
    stats = {'cache_hits': 0, 'new_probes': 0}
    
    # Garante que as pastas de mídia existam
    ensure_videos_junction()
    os.makedirs(FILMES_DIR, exist_ok=True)
    os.makedirs(SERIES_DIR, exist_ok=True)
    
    ffmpeg_bin = get_ffmpeg_bin()
    ffmpeg_label = f"Detectado ({ffmpeg_bin})" if ffmpeg_bin else "Não encontrado (modo rápido ativo)"

    print("\n" + "=" * 76)
    print("      🎬 CINELOCAL - ATUALIZADOR DE CATÁLOGO & MÍDIA")
    print("=" * 76)
    print(f"⚙️  FFmpeg:   {ffmpeg_label}")
    print(f"📁 Mídia:    {os.path.relpath(MEDIA_DIR, ROOT_DIR)} (filmes/ e series/)")
    print("-" * 76)
    print("🍿 [1/3] ESCANEANDO FILMES & FRANQUIAS...")
    
    franchises_summary = {}
    standalone_count = 0
    
    # -------------------------------------------------------------
    # 1. PROCESSAR FILMES (media/filmes)
    # -------------------------------------------------------------
    if os.path.exists(FILMES_DIR):
        for item in sorted(os.listdir(FILMES_DIR)):
            ipath = os.path.join(FILMES_DIR, item)
            if not os.path.isdir(ipath) or item.startswith('.'):
                continue
            
            subdirs = [d for d in sorted(os.listdir(ipath)) if os.path.isdir(os.path.join(ipath, d))]
            
            if subdirs:
                # Franquia ou pasta de Vídeos do Sistema
                is_videos_junction = item in ('Vídeos', 'Videos')
                franchise_name = None if is_videos_junction else item
                for sd in subdirs:
                    sd_path = os.path.join(ipath, sd)
                    files = sorted(os.listdir(sd_path))
                    videos = [f for f in files if f.lower().endswith(('.mkv', '.mp4', '.m4v'))]
                    posters = [f for f in files if f.lower() == 'poster.jpg']
                    
                    seq_match = re.match(r'^(\d{2})\s*-\s*(.*)', sd)
                    seq_num = int(seq_match.group(1)) if seq_match else None
                    
                    rel_prefix = f'../media/filmes/{item}/{sd}'
                    v_subtitles = parse_subtitles_for_dir(sd_path, rel_prefix, subtitles_db)
                    
                    for v in videos:
                        franchises_summary[franchise_name] = franchises_summary.get(franchise_name, 0) + 1
                        vrel = f'{rel_prefix}/{v}'.replace('\\', '/')
                        prel = f'{rel_prefix}/poster.jpg'.replace('\\', '/') if posters else ''
                        full_vpath = os.path.join(sd_path, v)
                        v_size = os.path.getsize(full_vpath)
                        v_mtime = int(os.path.getmtime(full_vpath))
                        v_audio = probe_audio_and_subs(full_vpath, audio_cache, stats)
                        has_subs = bool(len(v_subtitles) > 0 or v_audio.get('hasEmbeddedSubtitles'))
                        m_title = clean_title(v) or clean_title(sd)
                        m_year = get_year(v) or get_year(sd)
                        m_meta = get_movie_info(m_title, year=m_year, franchise=franchise_name)
                        
                        # Fallback inteligente do TMDb se não houver metadados dedicados em metadata_db.py (Issue #11)
                        if not m_meta.get('overview') or 'Filme completo em alta resolução' in m_meta.get('overview', ''):
                            tmdb_info = find_tmdb_fallback(m_title, m_year, is_series=False)
                            if tmdb_info:
                                if tmdb_info.get('overview'): m_meta['overview'] = tmdb_info['overview']
                                if tmdb_info.get('rating'): m_meta['rating'] = tmdb_info['rating']
                                if tmdb_info.get('genres'): m_meta['genres'] = tmdb_info['genres']
                                if tmdb_info.get('tmdbUrl'): m_meta['tmdbUrl'] = tmdb_info['tmdbUrl']

                        movies_catalog.append({
                            'id': f'mov_{len(movies_catalog)+1}',
                            'type': 'movie',
                            'title': m_title,
                            'rawName': v,
                            'franchise': franchise_name,
                            'sequence': seq_num,
                            'folder': sd,
                            'year': m_year,
                            'resolution': get_resolution(v),
                            'format': os.path.splitext(v)[1][1:].upper(),
                            'isExtended': 'Versão Estendida' in v or 'Estendida' in sd,
                            'videoPath': vrel,
                            'posterPath': prel,
                            'sizeBytes': v_size,
                            'sizeFormatted': f'{v_size / (1024**3):.2f} GB' if v_size > 1024**3 else f'{v_size / (1024**2):.0f} MB',
                            'addedAt': v_mtime,
                            'subtitles': v_subtitles,
                            'audio': v_audio['audio'],
                            'audioLabel': v_audio['audioLabel'],
                            'hasSubtitles': has_subs,
                            'overview': m_meta.get('overview', ''),
                            'cast': m_meta.get('cast', []),
                            'director': m_meta.get('director', ''),
                            'genres': m_meta.get('genres', []),
                            'rating': m_meta.get('rating', 7.5),
                            'tmdbUrl': m_meta.get('tmdbUrl', ''),
                            'imdbUrl': m_meta.get('imdbUrl', '')
                        })
            else:
                # Filme Avulso
                files = sorted(os.listdir(ipath))
                videos = [f for f in files if f.lower().endswith(('.mkv', '.mp4', '.m4v'))]
                posters = [f for f in files if f.lower() == 'poster.jpg']
                
                rel_prefix = f'../media/filmes/{item}'
                v_subtitles = parse_subtitles_for_dir(ipath, rel_prefix, subtitles_db)
                
                for v in videos:
                    standalone_count += 1
                    vrel = f'{rel_prefix}/{v}'.replace('\\', '/')
                    prel = f'{rel_prefix}/poster.jpg'.replace('\\', '/') if posters else ''
                    full_vpath = os.path.join(ipath, v)
                    v_size = os.path.getsize(full_vpath)
                    v_mtime = int(os.path.getmtime(full_vpath))
                    v_audio = probe_audio_and_subs(full_vpath, audio_cache, stats)
                    has_subs = bool(len(v_subtitles) > 0 or v_audio.get('hasEmbeddedSubtitles'))
                    m_title = clean_title(v) or clean_title(item)
                    m_year = get_year(v) or get_year(item)
                    m_meta = get_movie_info(m_title, year=m_year, franchise=None)
                    
                    # Fallback inteligente do TMDb se não houver metadados dedicados em metadata_db.py (Issue #11)
                    if not m_meta.get('overview') or 'Filme completo em alta resolução' in m_meta.get('overview', ''):
                        tmdb_info = find_tmdb_fallback(m_title, m_year, is_series=False)
                        if tmdb_info:
                            if tmdb_info.get('overview'): m_meta['overview'] = tmdb_info['overview']
                            if tmdb_info.get('rating'): m_meta['rating'] = tmdb_info['rating']
                            if tmdb_info.get('genres'): m_meta['genres'] = tmdb_info['genres']
                            if tmdb_info.get('tmdbUrl'): m_meta['tmdbUrl'] = tmdb_info['tmdbUrl']

                    movies_catalog.append({
                        'id': f'mov_{len(movies_catalog)+1}',
                        'type': 'movie',
                        'title': m_title,
                        'rawName': v,
                        'franchise': None,
                        'sequence': None,
                        'folder': item,
                        'year': m_year,
                        'resolution': get_resolution(v),
                        'format': os.path.splitext(v)[1][1:].upper(),
                        'isExtended': 'Versão Estendida' in v,
                        'videoPath': vrel,
                        'posterPath': prel,
                        'sizeBytes': v_size,
                        'sizeFormatted': f'{v_size / (1024**3):.2f} GB' if v_size > 1024**3 else f'{v_size / (1024**2):.0f} MB',
                        'addedAt': v_mtime,
                        'subtitles': v_subtitles,
                        'audio': v_audio['audio'],
                        'audioLabel': v_audio['audioLabel'],
                        'hasSubtitles': has_subs,
                        'overview': m_meta.get('overview', ''),
                        'cast': m_meta.get('cast', []),
                        'director': m_meta.get('director', ''),
                        'genres': m_meta.get('genres', []),
                        'rating': m_meta.get('rating', 7.5),
                        'tmdbUrl': m_meta.get('tmdbUrl', ''),
                        'imdbUrl': m_meta.get('imdbUrl', '')
                    })
                    
        if franchises_summary:
            print(f"   • Sagas & Franquias: {len(franchises_summary)} franquia(s) encontrada(s)")
            for f_name, f_cnt in sorted(franchises_summary.items()):
                print(f"     ↳ {f_name}: {f_cnt} título(s)")
        print(f"   • Filmes Avulsos:    {standalone_count} título(s)")
        if len(movies_catalog) == 0:
            print("   ↳ Nenhum filme encontrado em media/filmes/")

    # -------------------------------------------------------------
    # 2. PROCESSAR SÉRIES (media/series)
    # -------------------------------------------------------------
    print("\n📺 [2/3] ESCANEANDO SÉRIES DE TV...")
    if os.path.exists(SERIES_DIR):
        for item in sorted(os.listdir(SERIES_DIR)):
            ipath = os.path.join(SERIES_DIR, item)
            if not os.path.isdir(ipath) or item.startswith('.'):
                continue
            
            series_poster = f'../media/series/{item}/poster.jpg'.replace('\\', '/') if os.path.exists(os.path.join(ipath, 'poster.jpg')) else ''
            season_dirs = [d for d in sorted(os.listdir(ipath)) if os.path.isdir(os.path.join(ipath, d)) and ('season' in d.lower() or 'temporada' in d.lower())]
            
            seasons_data = []
            total_episodes_count = 0
            all_ep_mtimes = []
            
            for sd in season_dirs:
                sd_path = os.path.join(ipath, sd)
                season_poster = f'../media/series/{item}/{sd}/poster.jpg'.replace('\\', '/') if os.path.exists(os.path.join(sd_path, 'poster.jpg')) else series_poster
                
                m_season = re.search(r'(?:Season|Temporada)\s*0*(\d+)', sd, re.IGNORECASE)
                season_num = int(m_season.group(1)) if m_season else 1
                
                ep_files = [f for f in sorted(os.listdir(sd_path)) if f.lower().endswith(('.mkv', '.mp4', '.m4v'))]
                episodes = []
                
                rel_prefix = f'../media/series/{item}/{sd}'
                season_subs = parse_subtitles_for_dir(sd_path, rel_prefix, subtitles_db)
                
                for ep_file in ep_files:
                    total_episodes_count += 1
                    full_ep_path = os.path.join(sd_path, ep_file)
                    ep_size = os.path.getsize(full_ep_path)
                    ep_mtime = int(os.path.getmtime(full_ep_path))
                    all_ep_mtimes.append(ep_mtime)
                    m_ep = re.search(r'[eE](?:pisode)?\s*0*(\d+)', ep_file)
                    if not m_ep:
                        m_ep = re.search(r'(\d+)x(\d+)', ep_file)
                        ep_num = int(m_ep.group(2)) if m_ep else total_episodes_count
                    else:
                        ep_num = int(m_ep.group(1))
                    
                    # Legendas específicas do episódio (mesmo nome do arquivo de vídeo ou código de episódio)
                    ep_base = os.path.splitext(ep_file)[0]
                    ep_subs = [s for s in season_subs if ep_base in s['filename']]
                    if not ep_subs:
                        m_code = re.search(r'[sS]\d+[eE]\d+|[eE]\d+', ep_file)
                        if m_code:
                            code = m_code.group(0).lower()
                            ep_subs = [s for s in season_subs if code in s['filename'].lower()]
                    if not ep_subs and len(season_subs) == 1:
                        ep_subs = season_subs
                    
                    ep_audio = probe_audio_and_subs(full_ep_path, audio_cache, stats)
                    has_ep_subs = bool(len(ep_subs) > 0 or ep_audio.get('hasEmbeddedSubtitles'))
                    has_pt_sub = any(s.get('lang') == 'pt' for s in ep_subs)
                    has_en_sub = any(s.get('lang') == 'en' for s in ep_subs)
                    has_dual_subs = bool(has_pt_sub and has_en_sub)
                    
                    ep_meta = get_episode_info(item, season_num, ep_num)
                    if ep_meta:
                        ep_title = ep_meta.get('titlePt') or ep_meta.get('titleEn') or f'Episódio {ep_num}'
                        ep_title_en = ep_meta.get('titleEn', '')
                        ep_overview = ep_meta.get('overview', '')
                        ep_duration_fmt = f"{ep_meta['durationMin']} min" if ep_meta.get('durationMin') else ''
                    else:
                        m_fn_title = re.search(r'[sS]\d+[eE]\d+\s*[-–]\s*(.+)$', ep_base)
                        ep_title = clean_title(m_fn_title.group(1)) if m_fn_title else f'Episódio {ep_num}'
                        ep_title_en = ''
                        ep_overview = ''
                        ep_duration_fmt = ''
                    
                    episodes.append({
                        'id': f'ser_{len(series_catalog)+1}_s{season_num}_e{ep_num}',
                        'episodeNumber': ep_num,
                        'title': ep_title,
                        'titleEn': ep_title_en,
                        'overview': ep_overview,
                        'durationFormatted': ep_duration_fmt,
                        'rawName': ep_file,
                        'videoPath': f'{rel_prefix}/{ep_file}'.replace('\\', '/'),
                        'posterPath': season_poster or series_poster,
                        'resolution': get_resolution(ep_file, ep_audio.get('videoHeight', 0)),
                        'format': os.path.splitext(ep_file)[1][1:].upper(),
                        'sizeBytes': ep_size,
                        'sizeFormatted': f'{ep_size / (1024**3):.2f} GB' if ep_size > 1024**3 else f'{ep_size / (1024**2):.0f} MB',
                        'addedAt': ep_mtime,
                        'subtitles': ep_subs,
                        'audio': ep_audio['audio'],
                        'audioLabel': ep_audio['audioLabel'],
                        'hasSubtitles': has_ep_subs,
                        'hasDualSubtitles': has_dual_subs
                    })
                    
                seasons_data.append({
                    'seasonNumber': season_num,
                    'title': f'Temporada {season_num}',
                    'posterPath': season_poster,
                    'episodes': episodes
                })
                
            SERIES_YEARS = {
                'adolescence': 2025,
                'arcane': 2021,
                'chernobyl': 2019,
                'cyberpunk': 2022,
                'how i met your mother': 2005,
                'loki': 2021,
                'percy jackson': 2023,
                'pluribus': 2025,
                'severance': 2022,
                'the bear': 2022,
                'wandavision': 2021,
                'visionquest': 2026
            }
            s_info = get_series_info(item)
            
            # Fallback inteligente do TMDb para séries (Issue #11)
            if not s_info.get('overview') or 'Série completa disponível no CineLocal' in s_info.get('overview', ''):
                tmdb_s = find_tmdb_fallback(item, is_series=True)
                if tmdb_s:
                    if tmdb_s.get('overview'): s_info['overview'] = tmdb_s['overview']
                    if tmdb_s.get('rating'): s_info['rating'] = tmdb_s['rating']
                    if tmdb_s.get('genres'): s_info['genres'] = tmdb_s['genres']
                    if tmdb_s.get('tmdbUrl'): s_info['tmdbUrl'] = tmdb_s['tmdbUrl']

            s_year = s_info.get('year') or SERIES_YEARS.get(item.lower(), get_year(item))
            series_added_at = max(all_ep_mtimes) if all_ep_mtimes else int(os.path.getmtime(ipath))
            
            all_ep_audios = [ep['audio'] for s in seasons_data for ep in s['episodes']]
            all_ep_subs = [ep['hasSubtitles'] for s in seasons_data for ep in s['episodes']]
            if 'DUAL' in all_ep_audios:
                series_audio = 'DUAL'
                series_audio_label = 'Dual Áudio'
            elif 'DUB' in all_ep_audios and 'LEG' not in all_ep_audios:
                series_audio = 'DUB'
                series_audio_label = 'Dublado'
            elif 'LEG' in all_ep_audios:
                series_audio = 'LEG'
                series_audio_label = 'Legendado'
            else:
                series_audio = 'DUB'
                series_audio_label = 'Dublado'
            series_has_subs = any(all_ep_subs)
            series_has_dual_subs = any(ep.get('hasDualSubtitles') for s in seasons_data for ep in s['episodes'])
            SERIES_FRANCHISE = {
                'loki': ('Marvel', 9),
                'wandavision': ('Marvel', 10),
                'visionquest': ('Marvel', 17)
            }
            s_franchise = None
            s_sequence = None
            if item.lower() in SERIES_FRANCHISE:
                s_franchise, s_sequence = SERIES_FRANCHISE[item.lower()]
                
            series_catalog.append({
                'id': f'ser_{len(series_catalog)+1}',
                'type': 'series',
                'title': s_info.get('title') or item,
                'rawName': item,
                'folder': item,
                'franchise': s_franchise,
                'sequence': s_sequence,
                'year': s_year,
                'posterPath': series_poster,
                'totalSeasons': len(seasons_data),
                'totalEpisodes': total_episodes_count,
                'addedAt': series_added_at,
                'audio': series_audio,
                'audioLabel': series_audio_label,
                'hasSubtitles': series_has_subs,
                'hasDualSubtitles': series_has_dual_subs,
                'overview': s_info.get('overview', ''),
                'cast': s_info.get('cast', []),
                'creator': s_info.get('creator', ''),
                'genres': s_info.get('genres', []),
                'rating': s_info.get('rating', 8.0),
                'tmdbUrl': s_info.get('tmdbUrl', ''),
                'imdbUrl': s_info.get('imdbUrl', ''),
                'seasons': seasons_data
            })
            print(f"   ↳ {item}: {len(seasons_data)} Temporada(s) • {total_episodes_count} Episódio(s)")
            
        if len(series_catalog) == 0:
            print("   ↳ Nenhuma série encontrada em media/series/")
            
    # Salvar cache persistente de áudio para execuções instantâneas
    save_audio_cache(audio_cache)
    
    print("\n📝 [3/3] HIGIENIZANDO E INDEXANDO LEGENDAS...")
    print(f"   ↳ {len(subtitles_db)} faixa(s) de legenda .srt vinculadas")
    
    print(f"\n⚡ DESEMPENHO DO CACHE")
    print(f"   • {stats['cache_hits']} verificação(ões) instantânea(s) via cache mtime")
    if stats['new_probes'] > 0:
        print(f"   • {stats['new_probes']} novo(s) arquivo(s) analisado(s) via FFmpeg")
    else:
        print(f"   • 0 novas análises necessárias (100% em cache)")
        
    elapsed = time.time() - t_start
    total_episodes = sum(s.get('totalEpisodes', 0) for s in series_catalog)
    
    # Catálogo unificado para a Home (Filmes + Séries como cards de primeiro nível)
    unified_catalog = list(movies_catalog) + list(series_catalog)
    
    output_js = os.path.join(APP_DIR, 'catalogo.js')
    with open(output_js, 'w', encoding='utf-8') as out:
        out.write('// Catálogo gerado automaticamente pelo CineLocal\n')
        out.write('window.CATALOGO = ')
        json.dump(unified_catalog, out, ensure_ascii=False, indent=2)
        out.write(';\n\n')
        out.write('window.CATALOGO_FILMES = ')
        json.dump(movies_catalog, out, ensure_ascii=False, indent=2)
        out.write(';\n\n')
        out.write('window.CATALOGO_SERIES = ')
        json.dump(series_catalog, out, ensure_ascii=False, indent=2)
        out.write(';\n\n')
        out.write('window.LEGENDAS_DB = {};\n')

    # Salva banco de legendas separado em JSON para não sobrecarregar a memória RAM de Smart TVs
    data_dir = os.path.join(APP_DIR, 'data')
    os.makedirs(data_dir, exist_ok=True)
    subtitles_json_path = os.path.join(data_dir, 'subtitles.json')
    try:
        with open(subtitles_json_path, 'w', encoding='utf-8') as sf:
            json.dump(subtitles_db, sf, ensure_ascii=False)
    except Exception as e:
        print(f'Erro ao salvar subtitles.json: {e}')

    # Salva também versão compacta em JSON para leitura em milissegundos pelo servidor
    data_dir = os.path.join(APP_DIR, 'data')
    os.makedirs(data_dir, exist_ok=True)
    catalog_json_path = os.path.join(data_dir, 'catalog.json')
    try:
        with open(catalog_json_path, 'w', encoding='utf-8') as jf:
            json.dump({
                'catalog': unified_catalog,
                'movies': movies_catalog,
                'series': series_catalog
            }, jf, ensure_ascii=False)
    except Exception:
        pass
        
    print("\n" + "=" * 76)
    print(f"🎉 CATÁLOGO ATUALIZADO COM SUCESSO EM {elapsed:.2f}s!")
    print(f"   • Total na Home:     {len(unified_catalog)} produções (Filmes + Séries)")
    print(f"   • Longas-Metragens:  {len(movies_catalog)} filme(s)")
    print(f"   • Séries de TV:      {len(series_catalog)} série(s) ({total_episodes} episódios)")
    print(f"   • Base de Dados:     app/catalogo.js (Pronto para streaming)")
    print("=" * 76 + "\n")
    return {
        'catalog': unified_catalog,
        'movies': movies_catalog,
        'series': series_catalog
    }

if __name__ == '__main__':
    build_catalog()
