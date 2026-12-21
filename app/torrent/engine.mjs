import os from 'os';
import http from 'http';
import fs from 'fs';
import path from 'path';
import { fileURLToPath } from 'url';
import WebTorrent from './node_modules/webtorrent/index.js';
import {
  formatBytes,
  extractInfoHash,
  selectPrimaryVideoFile,
  isPathInside,
  sanitizeFolderName,
  getTorrentEntryStatus
} from './helpers.mjs';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const APP_DIR = path.resolve(__dirname, '..');
const ROOT_DIR = path.resolve(APP_DIR, '..');
const localAppData = process.env.LOCALAPPDATA || process.env.APPDATA || path.join(APP_DIR, 'data');
function getSystemVideosDir() {
  const home = os.homedir();
  if (process.platform === 'win32') {
    return path.join(process.env.USERPROFILE || home, 'Videos');
  } else if (process.platform === 'darwin') {
    return path.join(home, 'Movies');
  } else {
    return process.env.XDG_VIDEOS_DIR || path.join(home, 'Videos');
  }
}
const SYSTEM_VIDEOS_DIR = getSystemVideosDir();
const USER_CINELOCAL_DIR = path.join(SYSTEM_VIDEOS_DIR, 'CineLocal');
const CACHE_DIR = path.join(USER_CINELOCAL_DIR, '.cache');

if (!fs.existsSync(CACHE_DIR)) {
  fs.mkdirSync(CACHE_DIR, { recursive: true });
}

const PORT = parseInt(process.env.TORRENT_PORT || '8888', 10);
const HOST = '0.0.0.0';

const DEFAULT_TRACKERS = [
  'udp://tracker.opentrackr.org:1337/announce',
  'udp://open.stealth.si:80/announce',
  'udp://tracker.torrent.eu.org:451/announce',
  'udp://explodie.org:6969/announce',
  'udp://tracker.coppersurfer.tk:6969/announce',
  'wss://tracker.openwebtorrent.com',
  'wss://tracker.webtorrent.dev',
  'wss://tracker.btorrent.xyz'
];

const client = new WebTorrent();
const torrentServer = client.createServer({ pathname: '/webtorrent' });

// Mapa de múltiplos torrents ativos (Issue #18)
const torrentsMap = new Map();

function getAllTorrentsStatus() {
  const list = [];
  let totalSpeed = 0;
  if (torrentsMap.has(undefined)) torrentsMap.delete(undefined);
  if (torrentsMap.has('undefined')) torrentsMap.delete('undefined');
  for (const item of torrentsMap.values()) {
    if (!item) continue;
    const s = getTorrentEntryStatus(item, PORT);
    totalSpeed += s.downloadSpeed;
    list.push(s);
  }
  // Ordena por data de adição (mais recente primeiro)
  list.sort((a, b) => (b.addedAt || 0) - (a.addedAt || 0));

  return {
    activeCount: list.filter(i => i.active).length,
    totalCount: list.length,
    totalDownloadSpeedFormatted: formatBytes(totalSpeed) + '/s',
    torrents: list
  };
}

function addTorrent(torrentId, title = '', year = '', poster = '', overview = '', imdbId = '') {
  return new Promise((resolve, reject) => {
    try {
      const opts = {
        path: CACHE_DIR,
        destroyStoreOnDestroy: false,
        announce: DEFAULT_TRACKERS
      };

      const torrent = client.add(torrentId, opts);
      let currentHash = (torrent.infoHash || extractInfoHash(torrentId) || ('torrent_' + Date.now())).toLowerCase();

      let item = torrentsMap.get(currentHash);
      if (!item) {
        item = {
          infoHash: currentHash,
          name: title || 'Carregando metadados...',
          title: title,
          year: year,
          poster: poster,
          overview: overview,
          imdbId: imdbId,
          torrent: torrent,
          ready: false,
          error: null,
          addedAt: Date.now()
        };
        torrentsMap.set(currentHash, item);
      } else {
        item.torrent = torrent;
        if (title) item.title = title;
        if (year) item.year = year;
        if (poster) item.poster = poster;
        if (overview) item.overview = overview;
      }

      torrent.on('infoHash', () => {
        const realHash = torrent.infoHash.toLowerCase();
        if (currentHash !== realHash) {
          torrentsMap.delete(currentHash);
          currentHash = realHash;
          item.infoHash = realHash;
          torrentsMap.set(realHash, item);
        } else {
          item.infoHash = realHash;
        }
      });

      torrent.on('metadata', () => {
        item.name = torrent.name;
        if (!item.title || item.title === 'Carregando metadados...') {
          item.title = torrent.name;
        }
        item.ready = true;
      });

      torrent.on('ready', () => {
        item.ready = true;
        item.name = torrent.name;
        if (!item.title) item.title = torrent.name;

        // Identifica e seleciona o maior arquivo de vídeo
        const primaryFile = selectPrimaryVideoFile(torrent.files || []);
        if (primaryFile) {
          try {
            primaryFile.select();
          } catch (e) {}
        }

        // Prioridade máxima nas peças iniciais para buffer instantâneo (sem deselect para não parar o download)
        if (torrent.pieces && torrent.pieces.length > 0) {
          const headPieces = Math.min(30, torrent.pieces.length - 1);
          try {
            torrent.critical(0, headPieces);
          } catch (e) {}

          const tailPieces = Math.max(0, torrent.pieces.length - 15);
          try {
            torrent.critical(tailPieces, torrent.pieces.length - 1);
          } catch (e) {}
        }

        console.log(`[Torrent Ready] "${torrent.name}" (${formatBytes(torrent.length)}) - Arquivo principal: "${primaryFile?.name}"`);
      });

      torrent.on('error', (err) => {
        console.error(`[Torrent Error] ${currentHash}:`, err);
        item.error = err.message || String(err);
      });

      resolve({
        success: true,
        message: 'Torrent adicionado à fila de downloads',
        infoHash: torrent.infoHash,
        title: item.title
      });
    } catch (err) {
      console.error('Erro ao adicionar torrent:', err);
      reject(err);
    }
  });
}

function findTorrentItem(infoHash) {
  const target = String(infoHash || '').toLowerCase().trim();
  if (target && torrentsMap.has(target)) {
    return { key: target, item: torrentsMap.get(target) };
  }
  for (const [k, v] of torrentsMap.entries()) {
    const kStr = String(k || '').toLowerCase();
    const vHash = String((v && v.infoHash) || '').toLowerCase();
    const tHash = String((v && v.torrent && v.torrent.infoHash) || '').toLowerCase();
    if (target && (kStr === target || vHash === target || tHash === target || kStr.includes(target) || vHash.includes(target))) {
      return { key: k, item: v };
    }
  }
  if (!target && torrentsMap.size > 0) {
    const lastKey = Array.from(torrentsMap.keys()).pop();
    return { key: lastKey, item: torrentsMap.get(lastKey) };
  }
  return { key: null, item: null };
}

function removeTorrent(infoHash, deleteCache = false) {
  return new Promise((resolve) => {
    const target = String(infoHash || '').toLowerCase().trim();
    const { key: foundKey, item } = findTorrentItem(target);

    if (!item) {
      if (torrentsMap.has(undefined)) torrentsMap.delete(undefined);
      if (torrentsMap.has('undefined')) torrentsMap.delete('undefined');
      return resolve({ success: true, message: 'Torrent já não está mais na fila' });
    }

    // Remove imediatamente de todas as referências do mapa
    if (foundKey !== null && foundKey !== undefined) torrentsMap.delete(foundKey);
    if (target) torrentsMap.delete(target);
    if (item.infoHash) torrentsMap.delete(item.infoHash.toLowerCase());
    if (torrentsMap.has(undefined)) torrentsMap.delete(undefined);
    if (torrentsMap.has('undefined')) torrentsMap.delete('undefined');

    try {
      if (item.torrent) {
        item.torrent.destroy({ destroyStore: false }, () => {
          if (deleteCache && item.name) {
            setTimeout(() => {
              try {
                const cacheFolder = path.join(CACHE_DIR, item.name);
                if (isPathInside(CACHE_DIR, cacheFolder) && fs.existsSync(cacheFolder)) {
                  fs.rmSync(cacheFolder, { recursive: true, force: true });
                }
              } catch (e) {}
            }, 500);
          }
        });
      }
    } catch (e) {
      try { client.remove(item.infoHash || target); } catch (e2) {}
    }

    resolve({ success: true, message: 'Torrent removido com sucesso' });
  });
}

function readJsonBody(req, maxBytes = 1024 * 1024) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let totalBytes = 0;
    let settled = false;

    req.on('data', (chunk) => {
      if (settled) return;
      totalBytes += chunk.length;
      if (totalBytes > maxBytes) {
        settled = true;
        const err = new Error('Payload excede o limite máximo permitido');
        err.statusCode = 413;
        req.destroy();
        reject(err);
        return;
      }
      chunks.push(chunk);
    });

    req.on('end', () => {
      if (settled) return;
      settled = true;
      const raw = Buffer.concat(chunks).toString('utf-8').trim();
      if (!raw) {
        resolve({});
        return;
      }
      try {
        resolve(JSON.parse(raw));
      } catch (e) {
        const err = new Error('JSON inválido no corpo da requisição');
        err.statusCode = 400;
        reject(err);
      }
    });

    req.on('error', (err) => {
      if (settled) return;
      settled = true;
      reject(err);
    });
  });
}

const server = http.createServer(async (req, res) => {
  res.setHeader('Access-Control-Allow-Origin', '*');
  res.setHeader('Access-Control-Allow-Methods', 'GET, POST, OPTIONS');
  res.setHeader('Access-Control-Allow-Headers', 'Content-Type, Range, Authorization');

  if (req.method === 'OPTIONS') {
    res.writeHead(204);
    res.end();
    return;
  }

  const url = new URL(req.url, `http://${req.headers.host || 'localhost'}`);
  const pathname = url.pathname;

  // Roteamento WebTorrent (Range Requests HTTP 206)
  if (pathname.startsWith('/webtorrent')) {
    return torrentServer.wrapRequest(req, res);
  }

  // API: Listar Todos os Torrents (Multi-Torrent Issue #18)
  if (pathname === '/api/torrent/list' && req.method === 'GET') {
    const list = getAllTorrentsStatus();
    res.writeHead(200, { 'Content-Type': 'application/json; charset=utf-8' });
    res.end(JSON.stringify(list));
    return;
  }

  // API: Status de um torrent específico ou ativo
  if (pathname === '/api/torrent/status' && req.method === 'GET') {
    const infoHash = url.searchParams.get('infoHash');
    const { item } = findTorrentItem(infoHash);

    if (!item) {
      const empty = { active: false, ready: false, name: '', infoHash: '', title: '', downloadSpeedFormatted: '0 B/s', progressPercent: '0.0%', numPeers: 0, files: [], videoFile: null, streamUrl: '' };
      res.writeHead(200, { 'Content-Type': 'application/json; charset=utf-8' });
      res.end(JSON.stringify(empty));
      return;
    }

    res.writeHead(200, { 'Content-Type': 'application/json; charset=utf-8' });
    res.end(JSON.stringify(getTorrentEntryStatus(item, PORT)));
    return;
  }

  // API: Iniciar/Adicionar Torrent
  if (pathname === '/api/torrent/start' && req.method === 'POST') {
    try {
      const data = await readJsonBody(req);
      const magnet = data.magnet || data.torrentUrl || data.url;
      const title = data.title || '';
      const year = data.year || '';
      const poster = data.poster || '';
      const overview = data.overview || '';
      const imdbId = data.imdbId || '';

      if (!magnet) {
        res.writeHead(400, { 'Content-Type': 'application/json; charset=utf-8' });
        res.end(JSON.stringify({ success: false, error: 'Magnet link não fornecido' }));
        return;
      }

      const result = await addTorrent(magnet, title, year, poster, overview, imdbId);
      res.writeHead(200, { 'Content-Type': 'application/json; charset=utf-8' });
      res.end(JSON.stringify(result));
    } catch (err) {
      res.writeHead(err.statusCode || 500, { 'Content-Type': 'application/json; charset=utf-8' });
      res.end(JSON.stringify({ success: false, error: err.message }));
    }
    return;
  }

  // API: Remover Torrent da fila
  if ((pathname === '/api/torrent/remove' || pathname === '/api/torrent/stop') && req.method === 'POST') {
    try {
      const data = await readJsonBody(req);
      const infoHash = data.infoHash;
      const deleteCache = Boolean(data.deleteCache);

      if (infoHash) {
        const result = await removeTorrent(infoHash, deleteCache);
        res.writeHead(200, { 'Content-Type': 'application/json; charset=utf-8' });
        res.end(JSON.stringify(result));
      } else {
        // Remove todos
        for (const hash of Array.from(torrentsMap.keys())) {
          await removeTorrent(hash, deleteCache);
        }
        res.writeHead(200, { 'Content-Type': 'application/json; charset=utf-8' });
        res.end(JSON.stringify({ success: true, message: 'Todos os torrents encerrados' }));
      }
    } catch (err) {
      res.writeHead(err.statusCode || 500, { 'Content-Type': 'application/json; charset=utf-8' });
      res.end(JSON.stringify({ success: false, error: err.message }));
    }
    return;
  }

  // API: Salvar na Coleção Permanente
  if (pathname === '/api/torrent/save' && req.method === 'POST') {
    try {
      const data = await readJsonBody(req);
      const infoHash = data.infoHash;
      const { item } = findTorrentItem(infoHash);

      if (!item || !item.torrent) {
        res.writeHead(404, { 'Content-Type': 'application/json; charset=utf-8' });
        res.end(JSON.stringify({ success: false, error: 'Torrent não encontrado para salvar' }));
        return;
      }

      const title = data.title || item.title || item.name || 'Filme Torrent';
      const year = data.year || item.year || '';
      const safeFolderName = sanitizeFolderName(title, year);

      // Salva diretamente na pasta de Vídeos nativa do usuário (Windows: %USERPROFILE%\Videos\CineLocal, Linux: ~/Videos/CineLocal)
      const destDir = path.join(USER_CINELOCAL_DIR, safeFolderName);
      if (!isPathInside(USER_CINELOCAL_DIR, destDir)) {
        res.writeHead(400, { 'Content-Type': 'application/json; charset=utf-8' });
        res.end(JSON.stringify({ success: false, error: 'Caminho de destino inválido' }));
        return;
      }

      // Procura maior arquivo de vídeo
      const t = item.torrent;
      const vFile = selectPrimaryVideoFile(t.files || []);

      if (!vFile) {
        res.writeHead(400, { 'Content-Type': 'application/json; charset=utf-8' });
        res.end(JSON.stringify({ success: false, error: 'Nenhum arquivo de vídeo encontrado' }));
        return;
      }

      const ext = path.extname(vFile.name) || '.mp4';
      const finalFilePath = path.join(destDir, `${safeFolderName}${ext}`);
      const cacheFilePath = path.join(CACHE_DIR, vFile.path);

      if (!isPathInside(destDir, finalFilePath) || !isPathInside(CACHE_DIR, cacheFilePath)) {
        res.writeHead(400, { 'Content-Type': 'application/json; charset=utf-8' });
        res.end(JSON.stringify({ success: false, error: 'Caminho de arquivo inválido' }));
        return;
      }

      if (fs.existsSync(cacheFilePath)) {
        await fs.promises.mkdir(destDir, { recursive: true });
        await fs.promises.copyFile(cacheFilePath, finalFilePath);
        console.log(`[Torrent Save] Salvo em "${finalFilePath}"`);
        res.writeHead(200, { 'Content-Type': 'application/json; charset=utf-8' });
        res.end(JSON.stringify({
          success: true,
          message: `Filme salvo com sucesso na sua pasta de Vídeos (${safeFolderName})!`,
          savedPath: finalFilePath
        }));
      } else {
        res.writeHead(400, { 'Content-Type': 'application/json; charset=utf-8' });
        res.end(JSON.stringify({
          success: false,
          error: 'Arquivo ainda não foi suficientemente baixado no disco para ser copiado'
        }));
      }
    } catch (err) {
      res.writeHead(err.statusCode || 500, { 'Content-Type': 'application/json; charset=utf-8' });
      res.end(JSON.stringify({ success: false, error: err.message }));
    }
    return;
  }

  // Health
  if (pathname === '/api/torrent/health' || pathname === '/health') {
    res.writeHead(200, { 'Content-Type': 'application/json; charset=utf-8' });
    res.end(JSON.stringify({ status: 'ok', version: '2.5.0', engine: 'WebTorrent Multi', count: torrentsMap.size }));
    return;
  }

  res.writeHead(404, { 'Content-Type': 'text/plain; charset=utf-8' });
  res.end('CineLocal Multi-Torrent Engine');
});

server.listen(PORT, HOST, () => {
  console.log(`🚀 CineLocal Multi-Torrent Engine ativo na porta ${PORT}`);
});
