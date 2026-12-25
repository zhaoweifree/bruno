const fs = require('fs');
const path = require('path');
const { execSync } = require('node:child_process');
const isDev = require('electron-is-dev');
const os = require('os');
const nodeChildProcess = require('node:child_process');
const { initializeShellEnv, waitForShellEnv } = require('./store/shell-env-state');
const { percentageToZoomLevel } = require('@usebruno/common');
const { isBenchmarkEnabled } = require('./utils/benchmark');

if (isDev) {
  if (!fs.existsSync(path.join(__dirname, '../../bruno-js/src/sandbox/bundle-browser-rollup.js'))) {
    console.log('JS Sandbox libraries have not been bundled yet');
    console.log('Please run the below command \nnpm run sandbox:bundle-libraries --workspace=packages/bruno-js');
    throw new Error('JS Sandbox libraries have not been bundled yet');
  }
}

const { BrowserWindow, app, session, Menu, globalShortcut, ipcMain, nativeTheme, shell } = require('electron');
const { setContentSecurityPolicy } = require('electron-util');
const { getAppUrl, isAppUrl, restrictIpcToAppFrames } = require('./utils/trusted-url');

// NOTE(security): Must run before any ipcMain.handle/on registration below.
restrictIpcToAppFrames(ipcMain);

if (isDev && process.env.ELECTRON_USER_DATA_PATH) {
  console.debug('`ELECTRON_USER_DATA_PATH` found, modifying `userData` path: \n'
    + `\t${app.getPath('userData')} -> ${process.env.ELECTRON_USER_DATA_PATH}`);

  app.setPath('userData', process.env.ELECTRON_USER_DATA_PATH);
}

// Command line switches
if (os.platform() === 'linux') {
  // Use portal version 4 that supports current_folder option
  // to address https://github.com/usebruno/bruno/issues/5471
  // Runtime sets the default version to 3, refs https://github.com/electron/electron/pull/44426
  app.commandLine.appendSwitch('xdg-portal-required-version', '4');

  // Chromium only talks to the compositor's input method through its Wayland
  // text-input path, and that path is off unless this switch is present:
  // see IsImeEnabled() in ui/ozone/platform/wayland/host/
  // wayland_input_method_context.cc, which ends with "Do not enable wayland
  // IME by default." Without it fcitx5/ibus never learns that an input field
  // has focus, so CJK composition silently does nothing on Wayland sessions.
  // The switch is only meaningful for the Wayland ozone backend: it is ignored
  // on X11, and passing it while running under XWayland (which the launcher
  // selects on compositors without zwp_text_input_v3) just adds noise.
  const ozoneArg = process.argv.find((arg) => arg.startsWith('--ozone-platform='));
  const ozonePlatform = ozoneArg
    ? ozoneArg.split('=').slice(1).join('=')
    : app.commandLine.getSwitchValue('ozone-platform') || process.env.ELECTRON_OZONE_PLATFORM_HINT || '';
  const isWaylandSession = process.env.XDG_SESSION_TYPE === 'wayland' || Boolean(process.env.WAYLAND_DISPLAY);
  if (isWaylandSession && ozonePlatform !== 'x11') {
    app.commandLine.appendSwitch('enable-wayland-ime');
  }
}

if (isBenchmarkEnabled()) {
  app.commandLine.appendSwitch('enable-precise-memory-info');
}

// ---------------------------------------------------------------------------
// Input-method repair, part two: never trust the entry point.
//
// The Debian launcher exports GTK_IM_MODULE / XMODIFIERS before GTK
// initialises, but a desktop icon, a dock pin or a shortcut copied from an
// earlier build can still start this binary directly. GTK reads the input
// method environment exactly once, while it creates its IM context, so setting
// the variables from JavaScript here is too late -- the process already has
// GTK's "simple" context, which has no CJK support.
//
// Re-exec through the wrapper instead, with a marker so the second run does not
// repeat the exercise. This is what makes "typing works from a terminal but not
// from the icon" stop happening: whichever path the icon takes, the process
// that opens the window has the environment the wrapper would have given it.
// ---------------------------------------------------------------------------
function appendLauncherLog(line) {
  const dir = process.env.XDG_RUNTIME_DIR || '/tmp';
  const file = path.join(dir, 'bruno-launcher.log');
  try {
    if (fs.statSync(file).size > 131072) fs.truncateSync(file, 0);
  } catch {}
  try {
    fs.appendFileSync(file, `${line}\n`);
  } catch {}
}

function runningImeDaemon() {
  const wanted = new Set(['fcitx5', 'fcitx', 'ibus-daemon']);
  const seen = new Set();
  try {
    for (const pid of fs.readdirSync('/proc')) {
      if (!/^\d+$/.test(pid)) continue;
      try {
        const comm = fs.readFileSync(`/proc/${pid}/comm`, 'utf8').trim();
        if (wanted.has(comm)) seen.add(comm);
      } catch {}
    }
  } catch {}
  // Same order as the launcher: a running fcitx4 means the machine types with
  // fcitx4 (fcitx5 cannot be used on UOS 1070), and a leftover fcitx5 must not
  // be mistaken for the daemon in charge.
  if (seen.has('fcitx')) return 'fcitx';
  if (seen.has('fcitx5')) return 'fcitx5';
  if (seen.has('ibus-daemon')) return 'ibus';
  return '';
}

function gtkImeModuleAvailable(name) {
  if (!name) return false;
  const dirs = [];
  for (const base of ['/usr/lib', '/usr/lib64', '/usr/local/lib']) {
    let entries = [];
    try {
      entries = fs.readdirSync(base);
    } catch {
      continue;
    }
    for (const entry of entries) {
      dirs.push(path.join(base, entry, 'gtk-3.0', '3.0.0', 'immodules'));
      dirs.push(path.join(base, entry, 'gtk-3.0', 'immodules'));
    }
    dirs.push(path.join(base, 'gtk-3.0', '3.0.0', 'immodules'));
  }
  for (const dir of dirs) {
    if (!fs.existsSync(dir)) continue;
    if (fs.existsSync(path.join(dir, `im-${name}.so`))) return true;
    if (fs.existsSync(path.join(dir, `libim-${name}.so`))) return true;
    const cache = path.join(dir, '..', 'immodules.cache');
    try {
      if (fs.readFileSync(cache, 'utf8').includes(`"${name}"`)) return true;
    } catch {}
  }
  return false;
}

function imeEnvironmentUnusable(daemon) {
  const module = process.env.GTK_IM_MODULE || '';
  if (!module) return true;
  // XIM only exists as a client/server pair, and the server is named by
  // XMODIFIERS. Without it the module loads and then does nothing.
  if (module === 'xim') return !/^@im=.+/.test(process.env.XMODIFIERS || '');
  if (!gtkImeModuleAvailable(module)) return true;
  // The module can be installed and still be the wrong one: fcitx4's module
  // talks to the fcitx4 daemon only, so with fcitx5 running (a machine where
  // fcitx5 was installed but never got an input method configured, say) it
  // loads, connects to nothing, and swallows every keystroke. A session that
  // exports GTK_IM_MODULE=fcitx keeps doing that long after the daemon it was
  // written for stopped being the one in charge.
  if (module === 'fcitx5') return daemon !== 'fcitx5';
  if (module === 'fcitx') return daemon !== 'fcitx';
  if (module === 'ibus') return daemon !== 'ibus';
  return false;
}

function relaunchThroughLauncher() {
  // The wrapper is a few KiB; the Electron binary next to it is hundreds of
  // MiB. Size is what separates "this is the launcher" from "this is another
  // copy of me", so a build that was not packaged this way never loops.
  const launcher = ['/opt/Bruno/bruno', '/usr/bin/bruno'].find((candidate) => {
    try {
      const stat = fs.statSync(candidate);
      return stat.isFile() && stat.size > 0 && stat.size < 1024 * 1024;
    } catch {
      return false;
    }
  });
  if (!launcher) return false;
  const daemon = runningImeDaemon();
  if (!daemon) return false;
  if (!imeEnvironmentUnusable(daemon)) return false;

  try {
    const child = nodeChildProcess.spawn(launcher, process.argv.slice(1), {
      detached: true,
      stdio: 'ignore',
      env: { ...process.env, BRUNO_IME_RELAUNCH: '1' }
    });
    child.unref();
    appendLauncherLog(
      `app   unusable input method (GTK_IM_MODULE='${process.env.GTK_IM_MODULE || ''}' `
      + `XMODIFIERS='${process.env.XMODIFIERS || ''}' daemon='${daemon}'), re-exec via ${launcher}`
    );
    return true;
  } catch (error) {
    appendLauncherLog(`app   re-exec via ${launcher} failed: ${error.message}`);
    return false;
  }
}

if (process.platform === 'linux' && app.isPackaged && process.env.BRUNO_IME_RELAUNCH !== '1') {
  if (relaunchThroughLauncher()) {
    // Nothing has been created yet, so there is no state to unwind.
    process.exit(0);
  }
}

if (process.platform === 'linux' && app.isPackaged) {
  appendLauncherLog(
    `app   pid=${process.pid} daemon='${runningImeDaemon()}' `
    + `GTK_IM_MODULE='${process.env.GTK_IM_MODULE || ''}' `
    + `XMODIFIERS='${process.env.XMODIFIERS || ''}' GDK_BACKEND='${process.env.GDK_BACKEND || ''}' `
    + `wrapper=${process.env.BRUNO_IME_RELAUNCH === '1' ? 'yes' : 'no'}`
  );
}

const menuTemplate = require('./app/menu-template');
const { openCollectionFromRecentMenu, setRecentCollectionsWindow } = require('./app/recent-collections');
const registerNetworkIpc = require('./ipc/network');
const registerCollectionsIpc = require('./ipc/collection');
const { registerCollectionSearchIpc } = require('./ipc/collection-search');
const { registerCollectionScanIpc, stopCollectionScan } = require('./ipc/collection-scan');
const { registerRecentCollectionsIpc } = require('./ipc/recent-collections');
const { registerYmlMigrationIpc } = require('./ipc/yml-migration');
const registerFilesystemIpc = require('./ipc/filesystem');
const registerPreferencesIpc = require('./ipc/preferences');
const registerSnapshotIpc = require('./ipc/snapshot');
const registerSystemMonitorIpc = require('./ipc/system-monitor');
const registerWorkspaceIpc = require('./ipc/workspace');
const registerApiSpecIpc = require('./ipc/apiSpec');
const registerGitIpc = require('./ipc/git');
const registerOpenAPISyncIpc = require('./ipc/openapi-sync');
const { registerOpenApiSyncSourcesIpc } = require('./ipc/openapi-sync-sources');
const registerMockServerIpc = require('./ipc/mock-server');
const registerAiIpc = require('./ipc/ai');
const registerAiAutocompleteIpc = require('./ipc/ai/autocomplete');
const { registerMountIpc, pruneMissingCollectionIndexes } = require('./ipc/mount');
const { forgetMissingCollections } = require('./services/openapi-sync-sources');
const { registerSearchIpc } = require('./ipc/search');
const { registerSqliteIpc } = require('./ipc/sqlite');
const sqliteService = require('./services/sqlite');
const { transientManager } = require('./services/transient');
const { registerWsdlIpc } = require('./ipc/wsdl');
const { requestLogs } = require('./services/request-logs');
const collectionWatcher = require('./app/collection-watcher');
const WorkspaceWatcher = require('./app/workspace-watcher');
const ApiSpecWatcher = require('./app/apiSpecsWatcher');
const { loadWindowState, saveBounds, saveMaximized } = require('./utils/window');
const { preferencesUtil, getPreferences, savePreferences } = require('./store/preferences');
const { globalEnvironmentsManager } = require('./store/workspace-environments');
const registerNotificationsIpc = require('./ipc/notifications');
const registerGlobalEnvironmentsIpc = require('./ipc/global-environments');
const registerAppDocumentIpc = require('./ipc/app-document');
const AppDocuments = require('./app/app-documents');
const TerminalManager = require('./ipc/terminal');
const { safeParseJSON, safeStringifyJSON } = require('./utils/common');
const { getDomainsWithCookies } = require('./utils/cookies');
const { cookiesStore } = require('./store/cookies');
const SystemMonitor = require('./app/system-monitor');
const { getIsRunningInRosetta } = require('./utils/arch');
const { handleAppProtocolUrl, getAppProtocolUrlFromArgv } = require('./utils/deeplink');

const systemMonitor = new SystemMonitor();
const terminalManager = new TerminalManager();
const { startBenchmark, stopBenchmark } = require('./benchmark');

const workspaceWatcher = new WorkspaceWatcher();
const apiSpecWatcher = new ApiSpecWatcher();
const appDocuments = new AppDocuments();

// Scheme privileges are only honoured when registered before `app.ready`.
AppDocuments.registerScheme();

// Reference: https://content-security-policy.com/
const contentSecurityPolicy = [
  'default-src \'self\'',
  'connect-src \'self\' https://*.posthog.com',
  'font-src \'self\' https: data:;',
  'frame-src data:',
  'script-src \'self\' data:',
  // this has been commented out to make oauth2 work
  // "form-action 'none'",
  // we make an exception and allow http for images so that
  // they can be used as link in the embedded markdown editors
  'img-src \'self\' blob: data: http: https:',
  'media-src \'self\' blob: data: https:',
  'style-src \'self\' \'unsafe-inline\' https:'
];

setContentSecurityPolicy(contentSecurityPolicy.join(';') + ';');

const menu = Menu.buildFromTemplate(menuTemplate);
const isMac = process.platform === 'darwin';
const isWindows = process.platform === 'win32';
const isLinux = process.platform === 'linux';

let mainWindow;
let appProtocolUrl;

// Helper function to save zoom percentage to preferences and notify renderer
const saveZoomPreferences = async (percentage) => {
  if (!mainWindow) return;

  const clampedPercentage = Math.max(50, Math.min(150, percentage));

  const prefs = getPreferences();
  prefs.display = prefs.display || {};
  prefs.display.zoomPercentage = clampedPercentage;

  try {
    await savePreferences(prefs);
    // Notify renderer to update Redux state only after successful save
    mainWindow.webContents.send('main:load-preferences', prefs);
  } catch (err) {
    console.error('Failed to save zoom preference:', err);
  }
};

// Helper function to focus and restore the main window
const focusMainWindow = () => {
  if (mainWindow) {
    app.focus({ steal: true });
    if (mainWindow.isMinimized()) {
      mainWindow.restore();
    }
    mainWindow.focus();
  }
};

const closeAllWatchers = () => Promise.allSettled([
  collectionWatcher.closeAllWatchers(),
  workspaceWatcher.closeAllWatchers(),
  apiSpecWatcher.closeAllWatchers()
]);

// Parse protocol URL from command line arguments (if any)
appProtocolUrl = getAppProtocolUrlFromArgv(process.argv);

// Single instance lock - ensures only one instance of Bruno runs at a time (enabled by default)
const useSingleInstance = process.env.DISABLE_SINGLE_INSTANCE !== 'true';
const gotTheLock = useSingleInstance ? app.requestSingleInstanceLock() : true;

if (useSingleInstance && !gotTheLock) {
  // Another instance is already running, quit immediately
  app.quit();
} else {
  // This is the primary instance (or single instance is disabled)

  // Try to remove any existing registrations
  app.removeAsDefaultProtocolClient('bruno');
  // Register as default handler for `bruno://` protocol URLs
  app.setAsDefaultProtocolClient('bruno');

  if (isLinux) {
    try {
      execSync('xdg-mime default bruno.desktop x-scheme-handler/bruno');
    } catch (err) {}
  }

  // Handle protocol URLs for MacOS
  if (isMac) {
    app.on('open-url', (event, url) => {
      event.preventDefault();
      if (url) {
        if (mainWindow) {
          focusMainWindow();
          handleAppProtocolUrl(url);
        } else {
          // Store for handling after window is ready
          appProtocolUrl = url;
        }
      }
    });
  }

  // Handle second instance attempts - focus primary window on all platforms
  app.on('second-instance', (event, commandLine) => {
    focusMainWindow();
    // Extract and handle protocol URL from the second instance attempt
    const url = getAppProtocolUrlFromArgv(commandLine);
    if (url) {
      handleAppProtocolUrl(url);
    }
  });
}

// Prepare the renderer once the app is ready
app.on('ready', async () => {
  initializeShellEnv();
  await transientManager.clearStale();

  startBenchmark();

  if (isDev) {
    const { installExtension, REDUX_DEVTOOLS, REACT_DEVELOPER_TOOLS } = require('electron-devtools-installer');
    try {
      const extensions = await installExtension([REDUX_DEVTOOLS, REACT_DEVELOPER_TOOLS], {
        loadExtensionOptions: { allowFileAccess: true }
      });
      console.log(`Added Extensions:  ${extensions.map((ext) => ext.name).join(', ')}`);
      await require('node:timers/promises').setTimeout(1000);
      session.defaultSession.getAllExtensions().map((ext) => {
        console.log(`Loading Extension: ${ext.name}`);
        session.defaultSession.loadExtension(ext.path);
      });
    } catch (err) {
      console.error('An error occurred while loading extensions: ', err);
    }
  }

  // Initialize system proxy cache early (non-blocking)
  const { fetchSystemProxy } = require('./store/system-proxy');

  // Note: irrespective of the state of the shell,
  // try to fetch the system proxy information
  waitForShellEnv()
    .catch((err) => {
      console.warn('Shell env init failed:', err);
    })
    .finally(() => {
      fetchSystemProxy().catch((err) => {
        console.warn('Failed to initialize system proxy cache:', err);
      });
    });

  Menu.setApplicationMenu(menu);
  const { maximized, x, y, width, height } = loadWindowState();
  const WindowStateStore = require('./store/window-state');
  const windowStateStore = new WindowStateStore();
  const themeBg = windowStateStore.getThemeBg();

  mainWindow = new BrowserWindow({
    x,
    y,
    width,
    height,
    minWidth: 700,
    minHeight: 400,
    show: false,
    backgroundColor: themeBg,
    webPreferences: {
      nodeIntegration: true,
      contextIsolation: true,
      preload: path.join(__dirname, 'preload.js'),
      webviewTag: true
    },
    title: 'Bruno',
    icon: path.join(__dirname, 'about/256x256.png'),
    titleBarStyle: isMac ? 'hiddenInset' : isWindows ? 'hidden' : undefined,
    frame: isLinux ? false : true,
    trafficLightPosition: isMac ? { x: 12, y: 10 } : undefined
    // we will bring this back
    // see https://github.com/usebruno/bruno/issues/440
    // autoHideMenuBar: true
  });

  if (maximized) {
    mainWindow.maximize();
  }

  ipcMain.on('renderer:window-minimize', () => {
    if (!isWindows && !isLinux) return;
    mainWindow.minimize();
  });

  ipcMain.on('renderer:window-maximize', () => {
    if (!isWindows && !isLinux) return;
    if (mainWindow.isMaximized()) {
      mainWindow.unmaximize();
    } else {
      mainWindow.maximize();
    }
  });

  ipcMain.on('renderer:window-close', () => {
    if (!isWindows && !isLinux) return;
    mainWindow.close();
  });

  ipcMain.handle('renderer:window-is-maximized', () => {
    if (!isWindows && !isLinux) return false;
    return mainWindow.isMaximized();
  });

  ipcMain.handle('renderer:window-is-fullscreen', () => {
    return mainWindow.isFullScreen();
  });

  ipcMain.handle('renderer:open-preferences', () => {
    ipcMain.emit('main:open-preferences');
  });

  ipcMain.handle('renderer:toggle-devtools', () => {
    mainWindow.webContents.toggleDevTools();
  });

  ipcMain.handle('renderer:reset-zoom', () => {
    updateZoomLevel(100);
  });

  ipcMain.handle('renderer:zoom-in', () => {
    incrementZoomAndPersist(10);
  });

  ipcMain.handle('renderer:zoom-out', () => {
    incrementZoomAndPersist(-10);
  });

  // Menu event handlers for zoom (from menu-template.js)
  ipcMain.on('menu:reset-zoom', () => {
    updateZoomLevel(100);
  });

  ipcMain.on('menu:zoom-in', () => {
    incrementZoomAndPersist(10);
  });

  ipcMain.on('menu:zoom-out', () => {
    incrementZoomAndPersist(-10);
  });

  ipcMain.handle('renderer:set-zoom-level', (event, zoomLevel) => {
    mainWindow.webContents.setZoomLevel(zoomLevel);
  });

  ipcMain.handle('renderer:toggle-fullscreen', () => {
    mainWindow.setFullScreen(!mainWindow.isFullScreen());
  });

  ipcMain.handle('renderer:open-docs', () => {
    ipcMain.emit('main:open-docs');
  });

  ipcMain.handle('renderer:open-about', () => {
    const { version } = require('../package.json');
    const aboutBruno = require('./app/about-bruno');
    const aboutWindow = new BrowserWindow({
      width: 350,
      height: 250,
      webPreferences: {
        nodeIntegration: false
      }
    });
    aboutWindow.removeMenu();
    aboutWindow.loadURL(`data:text/html;charset=utf-8,${encodeURIComponent(aboutBruno({ version }))}`);
  });

  mainWindow.once('ready-to-show', () => {
    // Apply saved zoom level from preferences before showing window
    const zoomPercentage = preferencesUtil.getZoomPercentage();
    if (zoomPercentage) {
      const zoomLevel = percentageToZoomLevel(zoomPercentage);
      mainWindow.webContents.setZoomLevel(zoomLevel);
    }
    mainWindow.show();
  });
  const url = getAppUrl();

  mainWindow.loadURL(url).catch((reason) => {
    console.error(`Error: Failed to load URL: "${url}" (Electron shows a blank screen because of this).`);
    console.error('Original message:', reason);
    if (isDev) {
      console.error(
        'Could not connect to Next.Js dev server, is it running?'
        + ' Start the dev server using "npm run dev:web" and restart electron'
      );
    } else {
      console.error(
        'If you are using an official production build: the above error is most likely a bug! '
        + ' Please report this under: https://github.com/usebruno/bruno/issues'
      );
    }
  });

  let boundsTimeout;
  const handleBoundsChange = () => {
    if (!mainWindow.isMaximized()) {
      if (boundsTimeout) {
        clearTimeout(boundsTimeout);
      }
      boundsTimeout = setTimeout(() => {
        saveBounds(mainWindow);
      }, 100);
    }
  };

  mainWindow.on('resize', handleBoundsChange);
  mainWindow.on('move', handleBoundsChange);

  mainWindow.on('maximize', () => {
    saveMaximized(true);
    mainWindow.webContents.send('main:window-maximized');
  });
  mainWindow.on('unmaximize', () => {
    saveMaximized(false);
    mainWindow.webContents.send('main:window-unmaximized');
  });

  // Full screen events for title bar padding adjustment
  mainWindow.on('enter-full-screen', () => {
    mainWindow.webContents.send('main:enter-full-screen');
  });
  mainWindow.on('leave-full-screen', () => {
    mainWindow.webContents.send('main:leave-full-screen');
  });

  mainWindow.on('close', (e) => {
    e.preventDefault();
    terminalManager.cleanup(mainWindow.webContents);
    ipcMain.emit('main:start-quit-flow');
  });

  // The window must only ever show the app's own document: any other target
  // (e.g. a link in a schema description or AI reply) would inherit the preload
  // bridge. Block it and hand http(s) URLs to the system browser.
  const guardNavigation = (event, url) => {
    if (isAppUrl(url)) return;
    event.preventDefault();
    if (/^(http:\/\/|https:\/\/)/.test(url)) {
      shell.openExternal(url).catch((err) => console.error('Failed to open external URL:', err));
    }
  };
  mainWindow.webContents.on('will-navigate', guardNavigation);
  mainWindow.webContents.on('will-frame-navigate', guardNavigation);
  mainWindow.webContents.on('will-redirect', (event, url) => {
    event.preventDefault();
    if (/^(http:\/\/|https:\/\/)/.test(url)) {
      shell.openExternal(url).catch((err) => console.error('Failed to open external URL:', err));
    }
  });

  // Guests (HTML preview, app views) must never get the preload bridge or Node.
  mainWindow.webContents.on('will-attach-webview', (event, webPreferences) => {
    delete webPreferences.preload;
    webPreferences.nodeIntegration = false;
    webPreferences.contextIsolation = true;
  });

  mainWindow.webContents.once('did-finish-load', () => {
    if (appProtocolUrl) {
      handleAppProtocolUrl(appProtocolUrl);
    }
  });

  const AI_POPOUT_FRAME_PREFIX = 'bruno-ai-assistant';
  const isAiPopoutFrame = (frameName) => Boolean(frameName && frameName.startsWith(AI_POPOUT_FRAME_PREFIX));

  mainWindow.webContents.setWindowOpenHandler(({ url, frameName }) => {
    if (isAiPopoutFrame(frameName) && (!url || url === 'about:blank')) {
      return {
        action: 'allow',
        overrideBrowserWindowOptions: {
          width: 480,
          height: 640,
          minWidth: 400,
          minHeight: 480,
          backgroundColor: themeBg,
          icon: path.join(__dirname, 'about', '256x256.png'),
          autoHideMenuBar: true,
          // No OS title bar, the chat header is the drag region and carries
          // its own close/dock controls.
          frame: false,
          webPreferences: {
            preload: '',
            nodeIntegration: false,
            contextIsolation: true
          }
        }
      };
    }
    try {
      const { protocol } = new URL(url);
      if (['https:', 'http:'].includes(protocol)) {
        require('electron').shell.openExternal(url);
      }
    } catch (e) {
      console.error(e);
    }
    return { action: 'deny' };
  });

  mainWindow.webContents.on('did-create-window', (childWindow, { frameName }) => {
    if (!isAiPopoutFrame(frameName)) return;
    // Links inside AI responses open in the default browser and must never
    // navigate the popout document itself (that would tear down the portal).
    const openExternally = (url) => {
      if (/^https?:\/\//.test(url)) {
        shell.openExternal(url).catch((err) => {
          console.error('Failed to open external URL from AI popout:', err);
        });
      }
    };
    childWindow.webContents.setWindowOpenHandler(({ url }) => {
      openExternally(url);
      return { action: 'deny' };
    });
    childWindow.webContents.on('will-navigate', (event, url) => {
      event.preventDefault();
      openExternally(url);
    });
  });

  mainWindow.webContents.on('did-finish-load', async () => {
    try {
      let ogSend = mainWindow.webContents.send;
      mainWindow.webContents.send = function (channel, ...args) {
        return ogSend.apply(this, [channel, ...args.map((_) => {
          // todo: replace this with @msgpack/msgpack encode/decode
          return safeParseJSON(safeStringifyJSON(_));
        })]);
      };
    } catch (err) {
      console.error('Error wrapping webContents.send:', err);
    }

    // Send cookies list after renderer is ready
    try {
      cookiesStore.initializeCookies();
      const cookiesList = await getDomainsWithCookies();
      mainWindow.webContents.send('main:cookies-update', cookiesList);
    } catch (err) {
      console.error('Failed to load cookies for renderer', err);
    }

    mainWindow.webContents.send('main:app-loaded', {
      isRunningInRosetta: getIsRunningInRosetta()
    });
  });

  // register all ipc handlers
  registerNetworkIpc(mainWindow);
  registerGlobalEnvironmentsIpc(mainWindow, globalEnvironmentsManager);
  registerCollectionsIpc(mainWindow, collectionWatcher);
  registerYmlMigrationIpc(mainWindow, collectionWatcher);
  registerPreferencesIpc(mainWindow, collectionWatcher);
  registerSnapshotIpc();
  registerWorkspaceIpc(mainWindow, workspaceWatcher, terminalManager);
  registerApiSpecIpc(mainWindow, apiSpecWatcher);
  registerNotificationsIpc(mainWindow, collectionWatcher);
  registerFilesystemIpc(mainWindow);
  registerSystemMonitorIpc(mainWindow, systemMonitor);
  registerGitIpc(mainWindow);
  registerOpenAPISyncIpc(mainWindow);
  registerOpenApiSyncSourcesIpc();
  registerMockServerIpc(mainWindow);
  registerAiIpc(mainWindow);
  registerAiAutocompleteIpc(mainWindow);
  registerMountIpc();
  registerSearchIpc();
  sqliteService.openDatabase();
  sqliteService.collectOrphanedFiles().catch((err) => console.warn('failed to collect orphaned files: ', err));
  pruneMissingCollectionIndexes().catch((err) => console.warn('[mount] failed to prune stale file cache entries', err));
  forgetMissingCollections().catch((err) => console.warn('[openapi-sync] failed to prune approvals of missing collections', err));
  registerSqliteIpc(mainWindow);
  requestLogs.resetSession().catch((err) => console.error('[request-logs] failed to reset the session\'s request logs', err));
  appDocuments.handleProtocol();
  registerAppDocumentIpc(appDocuments, mainWindow);
  registerWsdlIpc();
  registerCollectionSearchIpc();
  setRecentCollectionsWindow(mainWindow);
  registerRecentCollectionsIpc();
  registerCollectionScanIpc(mainWindow);

  // Internal delegator
  ipcMain.handle('main:cache-clear', async () => {
    ipcMain.emit('internal:snapshot:reset');
  });
});

// Quit the app once all windows are closed.
//
// We defer the actual exit until async cleanup (chokidar fsevents handles)
// finishes, otherwise the main process exits while native watcher cleanup
// is mid-flight, and Chromium helper processes can detect the broken IPC
// channel and abort(), producing the macOS "quit unexpectedly" dialog.
let quitInProgress = false;
app.on('before-quit', (event) => {
  if (quitInProgress) return;
  quitInProgress = true;
  event.preventDefault();

  (async () => {
    stopCollectionScan();

    try {
      await stopBenchmark();
    } catch (err) {
      console.error('[benchmark] Failed to stop benchmark writer:', err);
    }

    try {
      await Promise.race([
        closeAllWatchers(),
        // Cap the wait so a stuck watcher can't block exit indefinitely.
        new Promise((resolve) => setTimeout(resolve, 2000))
      ]);
    } catch {}

    try { await require('./ipc/mount').shutdown({ force: true }); } catch { }

    try { require('./ipc/search').shutdown(); } catch { }

    try { await requestLogs.runner.clearAll(); } catch {}

    try { await sqliteService.reclaimDiskSpace(); } catch {}

    try { sqliteService.shutdown(); } catch {}

    if (useSingleInstance && gotTheLock) {
      try { app.releaseSingleInstanceLock(); } catch {}
    }

    try {
      cookiesStore.saveCookieJar(true);
    } catch (err) {
      console.warn('Failed to flush cookies on quit', err);
    }

    systemMonitor.stop();

    try {
      terminalManager.killAll();
    } catch (err) {
      console.error('Failed to kill all terminals on quit', err);
    }

    app.exit(0);
  })();
});

app.on('window-all-closed', app.quit);

// Open collection from Recent menu (#1521)
app.on('open-file', (event, path) => {
  openCollectionFromRecentMenu(mainWindow, collectionWatcher, path);
});

// Register the global shortcuts
app.on('browser-window-focus', () => {
  // Quick fix for Electron issue #29996: https://github.com/electron/electron/issues/29996
  globalShortcut.register('Ctrl+=', () => {
    incrementZoomAndPersist(10);
  });
});

// Disable global shortcuts when not focused
app.on('browser-window-blur', () => {
  globalShortcut.unregisterAll();
});

/**
 * @param {number} inc (+/- amount to zoom in / out);
 */
function incrementZoomAndPersist(inc) {
  const currentPercentage = preferencesUtil.getZoomPercentage();
  const nextPercentage = Math.min(
    Math.max(currentPercentage + inc, 50),
    150
  );
  updateZoomLevel(nextPercentage);
}

/**
 * @param {number} percent percentage to increase or decrease zoom by, percentage is converted to chrome's log value internally
 */
function updateZoomLevel(percent) {
  const zoomLevel = percentageToZoomLevel(percent);
  mainWindow.webContents.setZoomLevel(zoomLevel);
  saveZoomPreferences(percent);
}
