import path from 'path';

export const VIDEO_EXTENSIONS = new Set([
  '.mp4',
  '.mkv',
  '.avi',
  '.webm',
  '.m4v',
  '.ts',
  '.mov',
  '.wmv'
]);

/**
 * Formata uma quantidade de bytes em unidade legível.
 */
export function formatBytes(bytes, decimals = 2) {
  if (!bytes || bytes <= 0) return '0 B';
  const k = 1024;
  const dm = decimals < 0 ? 0 : decimals;
  const sizes = ['B', 'KB', 'MB', 'GB', 'TB'];
  const i = Math.min(sizes.length - 1, Math.floor(Math.log(bytes) / Math.log(k)));
  return parseFloat((bytes / Math.pow(k, i)).toFixed(dm)) + ' ' + sizes[i];
}

/**
 * Indica se o nome de arquivo possui extensão de vídeo suportada.
 */
export function isVideoFile(fileName) {
  const ext = path.extname(String(fileName || '')).toLowerCase();
  return VIDEO_EXTENSIONS.has(ext);
}

/**
 * Extrai o infoHash (hex 40 chars ou base32 32 chars) de um magnet link ou hash bruto.
 */
export function extractInfoHash(torrentId) {
  if (typeof torrentId === 'string') {
    const m = torrentId.match(/urn:btih:([a-fA-F0-9]{40}|[a-zA-Z2-7]{32})/i);
    if (m) return m[1].toLowerCase();
    if (/^[a-fA-F0-9]{40}$/i.test(torrentId.trim())) return torrentId.trim().toLowerCase();
  }
  return null;
}

/**
 * Seleciona o maior arquivo de vídeo de um torrent (evitando Sample.mp4/extras pequenos).
 * Faz fallback para o maior arquivo caso não haja arquivos de vídeo.
 */
export function selectPrimaryVideoFile(files) {
  if (!Array.isArray(files) || files.length === 0) return null;
  const pickLargest = (list) => {
    let best = null;
    let maxLen = -1;
    for (const f of list) {
      if (!f) continue;
      const len = Number(f.length) || 0;
      if (len > maxLen) {
        maxLen = len;
        best = f;
      }
    }
    return best;
  };

  const videoFiles = files.filter((f) => f && isVideoFile(f.name));
  return videoFiles.length > 0 ? pickLargest(videoFiles) : pickLargest(files);
}

/**
 * Verifica com segurança se targetPath permanece estritamente dentro de baseDir.
 */
export function isPathInside(baseDir, targetPath) {
  if (typeof baseDir !== 'string' || typeof targetPath !== 'string') return false;
  if (!baseDir || !targetPath || targetPath.includes('\0')) return false;
  const resolvedBase = path.resolve(baseDir);
  const resolvedTarget = path.resolve(targetPath);
  return resolvedTarget !== resolvedBase && resolvedTarget.startsWith(resolvedBase + path.sep);
}

/**
 * Higieniza o nome da pasta de destino impedindo traversal (..), caracteres inválidos e nomes vazios.
 */
export function sanitizeFolderName(title, year = '') {
  const cleanTitle = String(title || '').trim();
  const cleanYear = String(year || '').trim();
  const rawName = cleanYear ? `${cleanTitle} (${cleanYear})` : cleanTitle;
  let safe = rawName
    .replace(/[<>:"/\\|?*\x00-\x1f]/g, '')
    .replace(/^[.\s]+|[.\s]+$/g, '')
    .trim();

  if (!safe || safe === '.' || safe === '..' || safe.includes('..')) {
    safe = 'Filme Torrent';
  }
  return safe;
}

/**
 * Monta o objeto serializável de status de um item da fila de torrents.
 */
export function getTorrentEntryStatus(item, port = 8888) {
  const t = item.torrent;
  const progress = t ? (t.progress || 0) : item.progress || 0;
  const downloadSpeed = t ? (t.downloadSpeed || 0) : 0;
  const uploadSpeed = t ? (t.uploadSpeed || 0) : 0;
  const numPeers = t ? (t.numPeers || 0) : 0;
  const downloaded = t ? (t.downloaded || 0) : 0;
  const total = t ? (t.length || 0) : 0;

  const files = (t && t.files ? t.files : []).map((f, idx) => ({
    index: idx,
    name: f.name,
    path: String(f.path || '').replace(/\\/g, '/'),
    length: f.length,
    lengthFormatted: formatBytes(f.length),
    isVideo: isVideoFile(f.name),
    isMkv: String(f.name || '').toLowerCase().endsWith('.mkv'),
    streamUrl: `/webtorrent/${t.infoHash}/${encodeURIComponent(String(f.path || '').replace(/\\/g, '/'))}`
  }));

  const videoFile = selectPrimaryVideoFile(files);
  const isMkv = videoFile ? videoFile.isMkv : false;
  const streamUrl = videoFile ? videoFile.streamUrl : '';
  const initialBufferReady =
    downloaded >= 2 * 1024 * 1024 ||
    progress >= 0.005 ||
    (item.ready && downloaded > 500 * 1024);

  return {
    infoHash: item.infoHash,
    name: item.name || (t ? t.name : '') || 'Torrent',
    title: item.title || item.name || (t ? t.name : '') || 'Torrent',
    year: item.year || '',
    poster: item.poster || '',
    overview: item.overview || '',
    imdbId: item.imdbId || '',
    active: !t ? false : !t.paused,
    ready: item.ready,
    initialBufferReady,
    downloadSpeed,
    uploadSpeed,
    downloadSpeedFormatted: formatBytes(downloadSpeed) + '/s',
    uploadSpeedFormatted: formatBytes(uploadSpeed) + '/s',
    progress,
    progressPercent: (progress * 100).toFixed(1) + '%',
    numPeers,
    downloaded,
    downloadedFormatted: formatBytes(downloaded),
    total,
    totalFormatted: formatBytes(total),
    timeRemaining: t ? t.timeRemaining : 0,
    files,
    videoFile,
    isMkv,
    streamUrl,
    vlcUrl: streamUrl ? `http://localhost:${port}${streamUrl}` : '',
    piecesTotal: t && t.pieces ? t.pieces.length : 0,
    error: item.error || null,
    addedAt: item.addedAt
  };
}
