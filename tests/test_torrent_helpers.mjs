import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

import {
  selectPrimaryVideoFile,
  isPathInside,
  sanitizeFolderName,
  getTorrentEntryStatus,
  extractInfoHash
} from '../app/torrent/helpers.mjs';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const ENGINE_PATH = path.resolve(__dirname, '../app/torrent/engine.mjs');

test('selectPrimaryVideoFile picks largest video file instead of Sample.mp4', () => {
  const files = [
    { name: 'Sample.mp4', length: 15_000_000, path: 'Movie/Sample.mp4' },
    { name: 'readme.txt', length: 5_000_000_000, path: 'Movie/readme.txt' },
    { name: 'Feature.Film.2025.1080p.mkv', length: 2_500_000_000, path: 'Movie/Feature.Film.2025.1080p.mkv' }
  ];
  const selected = selectPrimaryVideoFile(files);
  assert.equal(selected.name, 'Feature.Film.2025.1080p.mkv');
});

test('getTorrentEntryStatus returns string streamUrl (never RegExp) and selects largest video', () => {
  const itemNoFiles = {
    infoHash: '0123456789abcdef0123456789abcdef01234567',
    name: 'Test',
    ready: false,
    addedAt: 1000,
    torrent: {
      infoHash: '0123456789abcdef0123456789abcdef01234567',
      name: 'Test',
      progress: 0,
      downloadSpeed: 0,
      uploadSpeed: 0,
      numPeers: 0,
      downloaded: 0,
      length: 0,
      files: []
    }
  };
  const emptyStatus = getTorrentEntryStatus(itemNoFiles, 8888);
  assert.equal(typeof emptyStatus.streamUrl, 'string');
  assert.equal(emptyStatus.streamUrl, '');
  assert.equal(JSON.parse(JSON.stringify(emptyStatus)).streamUrl, '');

  const itemWithSample = {
    ...itemNoFiles,
    ready: true,
    torrent: {
      ...itemNoFiles.torrent,
      files: [
        { name: 'Sample.mp4', path: 'Movie/Sample.mp4', length: 10_000_000 },
        { name: 'Main.Movie.mp4', path: 'Movie/Main.Movie.mp4', length: 1_500_000_000 }
      ]
    }
  };
  const fullStatus = getTorrentEntryStatus(itemWithSample, 8888);
  assert.equal(fullStatus.videoFile.name, 'Main.Movie.mp4');
  assert.ok(fullStatus.streamUrl.startsWith('/webtorrent/'));
});

test('isPathInside blocks traversal, base dir itself, and outside paths while allowing children', () => {
  const base = path.resolve('/tmp/cinelocal_cache');
  assert.equal(isPathInside(base, path.join(base, 'Movie')), true);
  assert.equal(isPathInside(base, base), false);
  assert.equal(isPathInside(base, path.join(base, '..', 'outside')), false);
  assert.equal(isPathInside(base, path.resolve('/tmp/cinelocal_cache_other/Movie')), false);
});

test('sanitizeFolderName removes traversal and invalid characters with safe fallback', () => {
  assert.equal(sanitizeFolderName('..'), 'Filme Torrent');
  assert.equal(sanitizeFolderName('.'), 'Filme Torrent');
  assert.equal(sanitizeFolderName('   '), 'Filme Torrent');
  const sanitizedTraversal = sanitizeFolderName('../../etc/passwd');
  assert.equal(sanitizedTraversal.includes('..'), false);
  assert.equal(sanitizedTraversal.includes('/'), false);
  assert.equal(sanitizedTraversal.includes('\\'), false);
  assert.equal(isPathInside(path.resolve('/tmp/cinelocal'), path.join('/tmp/cinelocal', sanitizedTraversal)), true);
  assert.equal(sanitizeFolderName('Matrix: Reloaded?', '2003'), 'Matrix Reloaded (2003)');
});

test('extractInfoHash handles magnet links and raw SHA1 hashes', () => {
  const hash = '0123456789ABCDEF0123456789ABCDEF01234567';
  assert.equal(extractInfoHash(`magnet:?xt=urn:btih:${hash}&dn=Test`), hash.toLowerCase());
  assert.equal(extractInfoHash(hash), hash.toLowerCase());
  assert.equal(extractInfoHash('invalid'), null);
});

test('engine.mjs static checks for fixed bugs', () => {
  const src = fs.readFileSync(ENGINE_PATH, 'utf-8');
  assert.equal(src.includes('${infoHash}'), false, 'ReferenceError ${infoHash} must not exist');
  assert.equal(src.includes('? /webtorrent/ :'), false, 'RegExp literal /webtorrent/ must not exist');
  assert.equal(src.includes('copyFileSync'), false, 'Blocking copyFileSync must not exist');
  assert.ok(src.includes('fs.promises.copyFile'), 'Should use async fs.promises.copyFile');
});
