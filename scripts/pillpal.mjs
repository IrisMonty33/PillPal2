#!/usr/bin/env node
/**
 * One helper for the whole project (no packages needed, just Node):
 *
 *   npm run setup     first-time setup: installs packages, creates the three settings files
 *   npm start         starts the server + touchscreen in the background and the phone app in front
 *                     (add  -- --no-app  or  -- --no-station  to leave one out)
 *   npm run ip        your laptop's Wi-Fi address changed? this updates the phone app's setting
 *   npm run station   only the touchscreen program
 *   npm run test:station   the touchscreen program's own tests (no hardware needed)
 */
import { spawn, spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const API = path.join(ROOT, 'api');
const APP = path.join(ROOT, 'app');
const STATION = path.join(ROOT, 'station');
const LOGS = path.join(ROOT, 'logs');
const isWin = process.platform === 'win32';
const npm = isWin ? 'npm.cmd' : 'npm';

const say = (msg = '') => console.log(msg);
const step = (msg) => console.log(`\n\x1b[1m▸ ${msg}\x1b[0m`);
const warn = (msg) => console.log(`\x1b[33m! ${msg}\x1b[0m`);
const fail = (msg) => {
  console.error(`\x1b[31m✗ ${msg}\x1b[0m`);
  process.exit(1);
};

// ---------------------------------------------------------------- settings helpers
function readEnvFile(file) {
  const out = {};
  if (!fs.existsSync(file)) return out;
  for (const line of fs.readFileSync(file, 'utf8').split(/\r?\n/)) {
    const m = line.match(/^\s*([A-Z0-9_]+)\s*=\s*"?(.*?)"?\s*$/);
    if (m) out[m[1]] = m[2];
  }
  return out;
}

function apiPort() {
  return Number(readEnvFile(path.join(API, '.env')).PORT) || 4000;
}

/** This computer's address on the Wi-Fi/LAN (what phones and the Pi must use instead of "localhost"). */
function lanIp() {
  const candidates = [];
  for (const [name, addrs] of Object.entries(os.networkInterfaces())) {
    for (const a of addrs ?? []) {
      if (a.family === 'IPv4' && !a.internal && !a.address.startsWith('169.254.')) candidates.push({ name, address: a.address });
    }
  }
  const preferred = candidates.find((c) => /^(en0|en1|wl|wi-?fi)/i.test(c.name));
  return (preferred ?? candidates[0])?.address ?? null;
}

/**
 * Point the phone app at this laptop. Returns true when the file changed.
 * A deployed https:// address is left alone - that never needs updating.
 */
function updateAppEnv() {
  const file = path.join(APP, '.env');
  const current = readEnvFile(file).EXPO_PUBLIC_API_URL;
  if (current && !/^http:\/\/(\d{1,3}(\.\d{1,3}){3}|localhost)(:\d+)?\//.test(current)) {
    say(`Phone app uses ${current} (left unchanged).`);
    return false;
  }
  const ip = lanIp();
  if (!ip) {
    warn('No Wi-Fi/LAN address found. Connect to Wi-Fi, then run: npm run ip');
    return false;
  }
  const url = `http://${ip}:${apiPort()}/api/v1`;
  if (current === url) return false;
  fs.writeFileSync(file, `# Written by "npm run ip" / "npm start". Where the phone finds the PillPal server.\nEXPO_PUBLIC_API_URL=${url}\n`);
  say(`Phone app now points at ${url}${current ? `  (was ${current})` : ''}`);
  return true;
}

function ensureStationConfig() {
  const file = path.join(STATION, 'config.json');
  if (fs.existsSync(file)) return;
  const cfg = JSON.parse(fs.readFileSync(path.join(STATION, 'config.example.json'), 'utf8'));
  cfg.api_url = `http://localhost:${apiPort()}/api/v1`; // on the laptop the server is on the same machine
  fs.writeFileSync(file, JSON.stringify(cfg, null, 2) + '\n');
  say('Created station/config.json (laptop test mode: server on localhost, pretend motors and sensors).');
}

/**
 * A fresh copy of the project has no api/.env yet. If an earlier copy sits in a folder next to
 * this one (pillpal, "pillpal 2", pillpal-api...), reuse its settings so the database address
 * does not have to be pasted in again. Nothing leaves this computer; the file is only copied.
 */
function importEarlierApiEnv(target) {
  const parent = path.dirname(ROOT);
  let best = null;
  let names = [];
  try {
    names = fs.readdirSync(parent);
  } catch {
    return false;
  }
  for (const name of names) {
    const dir = path.join(parent, name);
    if (dir === ROOT) continue;
    for (const candidate of [path.join(dir, 'api', '.env'), path.join(dir, '.env')]) {
      try {
        // Only a PillPal server folder counts: its .env sits next to prisma/schema.prisma.
        if (!fs.existsSync(path.join(path.dirname(candidate), 'prisma', 'schema.prisma'))) continue;
        const url = readEnvFile(candidate).DATABASE_URL ?? '';
        if (!url || url.includes('pillpal:pillpal@localhost')) continue;
        const modified = fs.statSync(candidate).mtimeMs;
        if (!best || modified > best.modified) best = { file: candidate, modified };
      } catch {
        /* unreadable: skip it */
      }
    }
  }
  if (!best) return false;
  fs.copyFileSync(best.file, target);
  say(`Created api/.env from your earlier copy (${path.relative(ROOT, best.file)}), so it uses the same database.`);
  return true;
}

/** Returns 'reused' (copied from an earlier copy just now), 'ready', or 'missing' (still the placeholder address). */
function ensureApiEnv() {
  const file = path.join(API, '.env');
  let reused = false;
  if (!fs.existsSync(file)) {
    reused = importEarlierApiEnv(file);
    if (!reused) {
      fs.copyFileSync(path.join(API, '.env.example'), file);
      say('Created api/.env');
    }
  }
  const url = readEnvFile(file).DATABASE_URL ?? '';
  if (!url || url.includes('pillpal:pillpal@localhost')) {
    warn('api/.env still has the placeholder database address.');
    say('  Open api/.env and paste your Neon connection string into DATABASE_URL="..."');
    say('  (or copy the .env from an earlier PillPal folder over api/.env).');
    return 'missing';
  }
  return reused ? 'reused' : 'ready';
}

function python() {
  for (const cmd of isWin ? ['python', 'py', 'python3'] : ['python3', 'python']) {
    const r = spawnSync(cmd, ['--version'], { stdio: 'ignore' });
    if (r.status === 0) return cmd;
  }
  return null;
}

function printAddresses() {
  const ip = lanIp();
  const port = apiPort();
  say(`  Server            http://localhost:${port}/api/v1/health`);
  say(`  Touchscreen       http://localhost:8080   (open in Chrome on this laptop)`);
  if (ip) say(`  On the Pi, set    "api_url": "http://${ip}:${port}/api/v1"   in config.json on the Pi`);
}

// ---------------------------------------------------------------- commands
function setup() {
  const major = Number(process.versions.node.split('.')[0]);
  if (major < 20) fail(`Node.js 20 or newer is required (you have ${process.versions.node}). Install the LTS from https://nodejs.org`);

  for (const [name, dir] of [['server (api)', API], ['phone app (app)', APP]]) {
    step(`Installing packages for the ${name}`);
    const r = spawnSync(npm, ['install', '--no-audit', '--no-fund'], { cwd: dir, stdio: 'inherit', shell: isWin });
    if (r.status !== 0) fail(`npm install failed in ${path.basename(dir)}. Check your internet connection and run "npm run setup" again.`);
  }

  step('Creating settings files');
  const database = ensureApiEnv();
  updateAppEnv();
  ensureStationConfig();
  if (!python()) warn('Python 3 was not found. The touchscreen program needs it: https://www.python.org/downloads/');

  step('Setup finished');
  if (database === 'reused') {
    say('Your database is the same one as before, so there is nothing to set up. Start everything with:  npm start');
    return;
  }
  const ready = database === 'ready';
  if (!ready) say('1. Put your database address in api/.env (see the note above).');
  say(`${ready ? '1' : '2'}. First time with this database only:  npm run db:deploy   then   npm run db:seed`);
  say(`${ready ? '2' : '3'}. Start everything:                      npm start`);
}

function ip() {
  const changed = updateAppEnv();
  if (!changed) say('Phone app address is already up to date.');
  else say('Restart the phone app with:  npm start   (it clears the cache automatically)');
  printAddresses();
}

function runStation() {
  const py = python();
  if (!py) fail('Python 3 was not found. Install it from https://www.python.org/downloads/');
  ensureStationConfig();
  const child = spawn(py, ['-m', 'station'], { cwd: STATION, stdio: 'inherit' });
  child.on('exit', (code) => process.exit(code ?? 0));
}

function testStation() {
  const py = python();
  if (!py) fail('Python 3 was not found. Install it from https://www.python.org/downloads/');
  const child = spawn(py, ['-m', 'unittest', 'discover', '-s', 'tests', '-t', '.'], { cwd: STATION, stdio: 'inherit' });
  child.on('exit', (code) => process.exit(code ?? 0));
}

async function waitForServer(port, child, seconds = 60) {
  for (let i = 0; i < seconds * 2; i++) {
    if (child.exitCode !== null) return false;
    try {
      const res = await fetch(`http://localhost:${port}/api/v1/health`);
      if (res.ok) return true;
    } catch {
      /* not up yet */
    }
    await new Promise((r) => setTimeout(r, 500));
  }
  return false;
}

async function start(args) {
  const withApp = !args.includes('--no-app');
  const withStation = !args.includes('--no-station');
  if (!fs.existsSync(path.join(API, 'node_modules')) || (withApp && !fs.existsSync(path.join(APP, 'node_modules')))) {
    fail('Packages are not installed yet. Run this first:  npm run setup');
  }
  ensureApiEnv(); // warns when the database address is still the placeholder; the server log says the rest
  fs.mkdirSync(LOGS, { recursive: true });

  const children = [];
  const background = (name, cmd, cmdArgs, cwd) => {
    const log = fs.openSync(path.join(LOGS, `${name}.log`), 'w');
    const child = spawn(cmd, cmdArgs, { cwd, stdio: ['ignore', log, log], detached: !isWin, shell: isWin });
    children.push(child);
    return child;
  };
  const stopAll = () => {
    for (const c of children) {
      if (c.exitCode !== null) continue;
      try {
        if (isWin) spawnSync('taskkill', ['/pid', String(c.pid), '/T', '/F'], { stdio: 'ignore' });
        else process.kill(-c.pid, 'SIGTERM');
      } catch {
        /* already gone */
      }
    }
  };
  process.on('exit', stopAll);
  for (const sig of ['SIGINT', 'SIGTERM', 'SIGHUP']) process.on(sig, () => process.exit(0));

  const ipChanged = withApp ? updateAppEnv() : false;
  const port = apiPort();

  const reachable = async (url) => {
    try {
      return (await fetch(url)).ok;
    } catch {
      return false;
    }
  };

  let api = null;
  if (await reachable(`http://localhost:${port}/api/v1/health`)) {
    say('Server is already running (another terminal). Using that one.');
  } else {
    step('Starting the server');
    api = background('api', npm, ['run', 'dev'], API);
    if (!(await waitForServer(port, api))) {
      const log = fs.readFileSync(path.join(LOGS, 'api.log'), 'utf8').split('\n').slice(-25).join('\n');
      console.error(log);
      fail('The server did not start. The lines above are the end of logs/api.log (most often: wrong DATABASE_URL in api/.env, or port ' + port + ' is used by another program).');
    }
    say('Server is running.  (log: logs/api.log)');
  }

  if (withStation) {
    const py = python();
    if (!py) warn('Python 3 not found: skipping the touchscreen program.');
    else if (await reachable('http://localhost:8080/api/state')) say('Touchscreen program is already running (another terminal). Using that one.');
    else {
      ensureStationConfig();
      background('station', py, ['-u', '-m', 'station'], STATION);
      say('Touchscreen program is running.  (log: logs/station.log)');
    }
  }

  say('');
  printAddresses();
  say('');

  if (withApp) {
    step('Starting the phone app: scan the QR code with your phone. Press Ctrl+C here to stop everything.');
    const expoArgs = ['expo', 'start', ...(ipChanged ? ['-c'] : [])];
    const expo = spawn(isWin ? 'npx.cmd' : 'npx', expoArgs, { cwd: APP, stdio: 'inherit', shell: isWin });
    expo.on('exit', (code) => process.exit(code ?? 0));
  } else {
    say('Running. Press Ctrl+C to stop.');
    setInterval(() => {
      if (api && api.exitCode !== null) fail('The server stopped. See logs/api.log');
    }, 2000);
  }
}

// ---------------------------------------------------------------- entry
const [command, ...rest] = process.argv.slice(2);
switch (command) {
  case 'setup':
    setup();
    break;
  case 'ip':
    ip();
    break;
  case 'station':
    runStation();
    break;
  case 'station-test':
    testStation();
    break;
  case 'start':
    await start(rest);
    break;
  default:
    say('Usage: npm run setup | npm start | npm run ip | npm run station | npm run test:station');
}
