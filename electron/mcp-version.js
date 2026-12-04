/**
 * Keeps the managed runtime's `mcp` package on the 1.x line (issue #86).
 *
 * `mcp_server/` is written against the mcp 1.x API (`mcp.server.fastmcp`).
 * mcp 2 renamed FastMCP to MCPServer and removed that module, and first-run
 * setup used to install `mcp>=1.2` with no upper bound — so a runtime
 * installed after mcp 2 shipped has an MCP server that dies on its first
 * import, and Claude reports the `capforge` server as unable to connect. The
 * backend itself does not import mcp and keeps working.
 *
 * Two halves:
 *   - `MCP_REQUIREMENT` is the one spelling of the pin; `runtime-setup.js`
 *     installs it, so new runtimes are right from the start.
 *   - `ensureMcpVersion` repairs a runtime that already has 2.x. Like
 *     `text-shaping.js` and `matplotlib-fonts.js` it runs before every backend
 *     spawn, so no `RUNTIME_VERSION` bump (which would reinstall torch) is
 *     needed. Unlike those two it needs the network, so it starts pip in the
 *     background and never waits: the backend does not use mcp, and a failed
 *     or offline attempt is simply retried on the next start.
 *
 * Only the managed runtime is ours to touch — never a dev venv.
 *
 * No Electron: `mcp-version.test.js` runs it under `node --test` against a
 * temp dir and a fake `spawn`.
 */

/** What `mcp_server/` supports. Porting to the mcp 2 API lifts the ceiling. */
const MCP_REQUIREMENT = 'mcp>=1.2,<2'

/** The first major version `mcp_server/` cannot import. */
const FIRST_UNSUPPORTED_MAJOR = 2

/** `mcp-1.28.0.dist-info` → `1.28.0`; the dash keeps `mcp_extras-…` out. */
const MCP_DIST_INFO = /^mcp-(\d[^-]*)\.dist-info$/
const LEADING_MAJOR = /^(\d+)(?:\.|$|[a-z])/i

const PYTHON_LIB_DIR = /^python3\.\d+$/
const SITE_PACKAGES = 'site-packages'
/** `lib` on macOS (`lib/python3.x/site-packages`), `Lib` in the Windows embeddable build. */
const LIB_DIR_NAMES = ['lib', 'Lib']

const PIP_INSTALL_ARGS = [
  '-m',
  'pip',
  'install',
  '--no-warn-script-location',
  '--disable-pip-version-check',
]
/** How much of pip's output a failure warning quotes. */
const OUTPUT_TAIL_LINES = 12

/** One repair at a time per app process, whoever asks. */
const sharedState = { running: false }

/**
 * @param {string} entryName a directory name inside site-packages
 * @returns {string | null} the mcp version it records, or null for anything else
 */
function parseDistInfoVersion(entryName) {
  const match = MCP_DIST_INFO.exec(entryName)
  return match ? match[1] : null
}

/**
 * True for a version `mcp_server/` cannot run on. A version that cannot be
 * read is left alone: reinstalling on a guess could break a working runtime.
 *
 * @param {string} version
 * @returns {boolean}
 */
function isUnsupportedMcp(version) {
  const match = LEADING_MAJOR.exec(version)
  return match ? Number(match[1]) >= FIRST_UNSUPPORTED_MAJOR : false
}

/** Every site-packages directory under the managed interpreter, both layouts. */
function findSitePackagesDirs({ pythonDir, fs, path }) {
  const dirs = LIB_DIR_NAMES.flatMap((libName) => {
    const libDir = path.join(pythonDir, libName)
    if (!fs.existsSync(libDir)) return []
    const versioned = fs
      .readdirSync(libDir)
      .filter((name) => PYTHON_LIB_DIR.test(name))
      .map((name) => path.join(libDir, name, SITE_PACKAGES))
    return [path.join(libDir, SITE_PACKAGES), ...versioned]
  })
  // On a case-insensitive disk `lib` and `Lib` are the same folder.
  const unique = [...new Map(dirs.map((dir) => [dir.toLowerCase(), dir])).values()]
  return unique.filter((dir) => fs.existsSync(dir))
}

/**
 * The mcp versions installed in the managed runtime (normally one). Empty when
 * the runtime or the package is not there.
 *
 * @returns {string[]}
 */
function findInstalledMcpVersions({ pythonDir, fs, path }) {
  return findSitePackagesDirs({ pythonDir, fs, path }).flatMap((dir) =>
    fs
      .readdirSync(dir)
      .map(parseDistInfoVersion)
      .filter((version) => version !== null)
  )
}

/** Start pip in the background and log how it ends. Throws only if spawn does. */
function startRepair({ pythonExe, pythonDir, spawn, log, state, found }) {
  const child = spawn(pythonExe, [...PIP_INSTALL_ARGS, MCP_REQUIREMENT], {
    cwd: pythonDir,
    windowsHide: true,
  })
  state.running = true

  let tail = []
  const collect = (data) => {
    const lines = data.toString().split(/\r?\n/).filter(Boolean)
    tail = [...tail, ...lines].slice(-OUTPUT_TAIL_LINES)
  }
  child.stdout.on('data', collect)
  child.stderr.on('data', collect)

  const fail = (reason) => {
    state.running = false
    log.warn(
      `[CapForge] Could not put the runtime's mcp package back on 1.x (${reason}) — ` +
        "Claude's capforge MCP server will not start until it is. It is retried on the next " +
        `launch; by hand: python -m pip install "${MCP_REQUIREMENT}".` +
        (tail.length ? `\n${tail.join('\n')}` : '')
    )
  }
  child.on('error', (err) => fail(err.message))
  child.on('exit', (code) => {
    if (code !== 0) return fail(`pip exited with ${code}`)
    state.running = false
    log.log(
      `[CapForge] Runtime mcp package moved from ${found} to ${MCP_REQUIREMENT}; ` +
        'reconnect the capforge MCP server in Claude.'
    )
  })
}

/**
 * Make sure the managed runtime's mcp is one `mcp_server/` can import. Returns
 * at once with what it found — `'ok'`, `'missing'` (no mcp installed, nothing
 * to repair), `'repairing'` (pip is running in the background) or `'error'` —
 * and never throws: the backend must start either way.
 *
 * @returns {'ok' | 'missing' | 'repairing' | 'error'}
 */
function ensureMcpVersion({
  pythonDir,
  pythonExe,
  fs,
  path,
  spawn,
  log = console,
  state = sharedState,
}) {
  try {
    const versions = findInstalledMcpVersions({ pythonDir, fs, path })
    if (versions.length === 0) return 'missing'
    const unsupported = versions.find(isUnsupportedMcp)
    if (unsupported === undefined) return 'ok'
    if (state.running) return 'repairing'
    log.log(
      `[CapForge] Runtime has mcp ${unsupported}, which the MCP server cannot run on; ` +
        `installing ${MCP_REQUIREMENT} in the background.`
    )
    startRepair({ pythonExe, pythonDir, spawn, log, state, found: unsupported })
    return 'repairing'
  } catch (err) {
    log.warn(
      `[CapForge] Could not check or repair the runtime's mcp package (${err.message}) — ` +
        "Claude's capforge MCP server may not start."
    )
    return 'error'
  }
}

module.exports = {
  MCP_REQUIREMENT,
  parseDistInfoVersion,
  isUnsupportedMcp,
  findInstalledMcpVersions,
  ensureMcpVersion,
}
