const fs = require('fs');
const path = require('path');
const https = require('https');
const crypto = require('crypto');
const { spawn } = require('child_process');

const PRIMARY_MANIFEST_URL = 'https://www.roundmateai.com/manifest.json';
const FALLBACK_MANIFEST_URL = 'https://roundmateai.com/downloads/manifest.json';

// Security: the manifest and the installer are fetched over HTTPS only (redirects included, at most a few
// hops), and an installer is never written or run unless its SHA-256 matches the manifest's.
const MAX_REDIRECTS = 5;
const SHA256_RE = /^[a-f0-9]{64}$/i;

function httpsOnly(url, base) {
  let parsed;
  try { parsed = new URL(url, base); } catch { throw new Error('Invalid update URL'); }
  if (parsed.protocol !== 'https:') throw new Error('Refusing non-HTTPS update URL');
  return parsed.href;
}

class AppUpdater {
  constructor(currentVersion, manifestUrl = PRIMARY_MANIFEST_URL) {
    this.currentVersion = currentVersion;
    this.manifestUrl = manifestUrl;
  }

  async checkForUpdates() {
    try {
      let manifest;
      try {
        manifest = await this.fetchManifest(this.manifestUrl);
      } catch (err) {
        console.warn('[AppUpdater] Primary manifest fetch failed, trying fallback:', err.message);
        manifest = await this.fetchManifest(FALLBACK_MANIFEST_URL);
      }

      if (!manifest || !manifest.version) return { hasUpdate: false };

      const isNewer = this.compareVersions(manifest.version, this.currentVersion) > 0;
      if (!isNewer) return { hasUpdate: false, currentVersion: this.currentVersion, latestVersion: manifest.version };

      const release = manifest.releases && (manifest.releases['windows-x64'] || manifest.releases['win64']);
      if (!release || !release.url) return { hasUpdate: false };
      if (!SHA256_RE.test(String(release.sha256 || ''))) {
        console.warn('[AppUpdater] Manifest release has no valid SHA-256; ignoring the update.');
        return { hasUpdate: false };
      }
      try { httpsOnly(release.url); } catch (e) {
        console.warn('[AppUpdater] Manifest release URL rejected:', e.message);
        return { hasUpdate: false };
      }

      return {
        hasUpdate: true,
        version: manifest.version,
        currentVersion: this.currentVersion,
        downloadUrl: release.url,
        sha256: release.sha256,
        size: release.size,
        releaseNotes: manifest.releaseNotes || 'Bug fixes and performance improvements.'
      };
    } catch (err) {
      console.error('[AppUpdater] Failed to check for updates:', err.message);
      return { hasUpdate: false, error: err.message };
    }
  }

  fetchManifest(url, hops = 0) {
    return new Promise((resolve, reject) => {
      let safeUrl;
      try { safeUrl = httpsOnly(url); } catch (e) { return reject(e); }
      https.get(safeUrl, (res) => {
        if (res.statusCode >= 300 && res.statusCode < 400 && res.headers.location) {
          res.resume();
          if (hops >= MAX_REDIRECTS) return reject(new Error('Too many redirects'));
          let next;
          try { next = httpsOnly(res.headers.location, safeUrl); } catch (e) { return reject(e); }
          return this.fetchManifest(next, hops + 1).then(resolve).catch(reject);
        }
        if (res.statusCode !== 200) {
          return reject(new Error(`HTTP status ${res.statusCode}`));
        }
        let rawData = '';
        res.on('data', (chunk) => { rawData += chunk; });
        res.on('end', () => {
          try {
            resolve(JSON.parse(rawData));
          } catch (e) {
            reject(e);
          }
        });
      }).on('error', (err) => reject(err));
    });
  }

  compareVersions(v1, v2) {
    if (!v1 || !v2) return 0;
    const p1 = String(v1).replace(/^v/i, '').split('.').map(Number);
    const p2 = String(v2).replace(/^v/i, '').split('.').map(Number);
    for (let i = 0; i < Math.max(p1.length, p2.length); i++) {
      const num1 = p1[i] || 0;
      const num2 = p2[i] || 0;
      if (num1 > num2) return 1;
      if (num1 < num2) return -1;
    }
    return 0;
  }

  verifySha256(filePath, expectedSha256) {
    return new Promise((resolve) => {
      if (!fs.existsSync(filePath)) return resolve(false);
      const hash = crypto.createHash('sha256');
      const stream = fs.createReadStream(filePath);

      stream.on('data', (data) => hash.update(data));
      stream.on('end', () => {
        const computed = hash.digest('hex');
        resolve(computed.toLowerCase() === String(expectedSha256).toLowerCase());
      });
      stream.on('error', () => resolve(false));
    });
  }

  downloadUpdate(downloadUrl, targetPath, expectedSha256, onProgress, hops = 0) {
    return new Promise((resolve, reject) => {
      let safeUrl;
      try { safeUrl = httpsOnly(downloadUrl); } catch (e) { return reject(e); }
      if (!SHA256_RE.test(String(expectedSha256 || ''))) {
        return reject(new Error('No valid SHA-256 for the installer; refusing to download.'));
      }
      const tempPath = targetPath + '.downloading';
      const fileStream = fs.createWriteStream(tempPath);
      let downloadedBytes = 0;

      https.get(safeUrl, (response) => {
        if (response.statusCode >= 300 && response.statusCode < 400 && response.headers.location) {
          response.resume();
          fileStream.close();
          fs.unlink(tempPath, () => {});
          if (hops >= MAX_REDIRECTS) return reject(new Error('Too many redirects'));
          let next;
          try { next = httpsOnly(response.headers.location, safeUrl); } catch (e) { return reject(e); }
          return this.downloadUpdate(next, targetPath, expectedSha256, onProgress, hops + 1)
            .then(resolve)
            .catch(reject);
        }

        if (response.statusCode !== 200) {
          fileStream.close();
          fs.unlink(tempPath, () => {});
          return reject(new Error(`Download failed with status code ${response.statusCode}`));
        }

        const totalBytes = parseInt(response.headers['content-length'] || '0', 10);

        response.on('data', (chunk) => {
          downloadedBytes += chunk.length;
          fileStream.write(chunk);
          if (onProgress && totalBytes > 0) {
            onProgress({
              transferred: downloadedBytes,
              total: totalBytes,
              percent: Math.min(100, Math.round((downloadedBytes / totalBytes) * 100))
            });
          }
        });

        response.on('end', async () => {
          fileStream.end(async () => {
            // Always verified: downloadUpdate refuses to start without a valid expected hash.
            const matches = await this.verifySha256(tempPath, expectedSha256);
            if (!matches) {
              fs.unlink(tempPath, () => {});
              return reject(new Error('Downloaded installer failed SHA-256 integrity verification.'));
            }
            if (fs.existsSync(targetPath)) {
              try { fs.unlinkSync(targetPath); } catch {}
            }
            fs.renameSync(tempPath, targetPath);
            resolve(targetPath);
          });
        });
      }).on('error', (err) => {
        fileStream.close();
        fs.unlink(tempPath, () => {});
        reject(err);
      });
    });
  }

  installAndRelaunch(installerPath, silent = true) {
    if (!fs.existsSync(installerPath)) {
      throw new Error(`Installer executable not found: ${installerPath}`);
    }

    const args = silent ? ['/S'] : [];
    const child = spawn(installerPath, args, {
      detached: true,
      stdio: 'ignore'
    });
    child.unref();

    setTimeout(() => {
      try {
        const { app } = require('electron');
        if (app && typeof app.quit === 'function') {
          app.quit();
          return;
        }
      } catch {}
      process.exit(0);
    }, 1500);
  }
}

module.exports = AppUpdater;
