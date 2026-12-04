/**
 * Pure-logic tests for mcp-version. Run with the built-in node runner:
 *   node --test electron/mcp-version.test.js
 * No electron required: a temp dir stands in for the managed Python runtime
 * and a fake `spawn` stands in for pip.
 */

const { test } = require('node:test')
const assert = require('node:assert/strict')
const { EventEmitter } = require('node:events')
const fs = require('fs')
const os = require('os')
const path = require('path')

const {
  MCP_REQUIREMENT,
  parseDistInfoVersion,
  isUnsupportedMcp,
  findInstalledMcpVersions,
  ensureMcpVersion,
} = require('./mcp-version')

const quiet = { log() {}, warn() {} }

/** A runtime dir holding `mcp-<version>.dist-info` in the given layout. */
function scratch(versions, sitePackagesRel = ['lib', 'python3.11', 'site-packages']) {
  const pythonDir = fs.mkdtempSync(path.join(os.tmpdir(), 'capforge-mcp-'))
  const site = path.join(pythonDir, ...sitePackagesRel)
  fs.mkdirSync(site, { recursive: true })
  for (const v of versions) fs.mkdirSync(path.join(site, `mcp-${v}.dist-info`))
  return pythonDir
}

/** A stand-in for child_process.spawn that records calls and can be finished by hand. */
function fakeSpawn() {
  const calls = []
  const spawn = (cmd, args, opts) => {
    const child = new EventEmitter()
    child.stdout = new EventEmitter()
    child.stderr = new EventEmitter()
    calls.push({ cmd, args, opts, child })
    return child
  }
  return { spawn, calls }
}

const base = (pythonDir, spawn, extra = {}) => ({
  pythonDir,
  pythonExe: path.join(pythonDir, 'bin', 'python3'),
  fs,
  path,
  spawn,
  log: quiet,
  ...extra,
})

test('the requirement keeps mcp on the 1.x line', () => {
  assert.equal(MCP_REQUIREMENT, 'mcp>=1.2,<2')
})

test('parseDistInfoVersion reads only the mcp distribution', () => {
  assert.equal(parseDistInfoVersion('mcp-1.28.0.dist-info'), '1.28.0')
  assert.equal(parseDistInfoVersion('mcp-2.3.0.dist-info'), '2.3.0')
  assert.equal(parseDistInfoVersion('mcp-2.0.0rc1.dist-info'), '2.0.0rc1')
  // Other distributions whose name merely starts with "mcp".
  assert.equal(parseDistInfoVersion('mcp_extras-2.0.0.dist-info'), null)
  assert.equal(parseDistInfoVersion('mcpadapt-0.1.0.dist-info'), null)
  assert.equal(parseDistInfoVersion('mcp'), null)
})

test('isUnsupportedMcp flags 2.x and later, never 1.x', () => {
  assert.equal(isUnsupportedMcp('1.2.0'), false)
  assert.equal(isUnsupportedMcp('1.30.0'), false)
  assert.equal(isUnsupportedMcp('2.0.0'), true)
  assert.equal(isUnsupportedMcp('2.3.0'), true)
  assert.equal(isUnsupportedMcp('2.0.0rc1'), true)
  assert.equal(isUnsupportedMcp('3.1'), true)
  // Unreadable: leave it alone rather than reinstall on a guess.
  assert.equal(isUnsupportedMcp('weird'), false)
})

test('findInstalledMcpVersions reads the macOS layout', () => {
  const pythonDir = scratch(['1.28.0'])
  assert.deepEqual(findInstalledMcpVersions({ pythonDir, fs, path }), ['1.28.0'])
})

test('findInstalledMcpVersions reads the Windows embeddable layout', () => {
  const pythonDir = scratch(['2.3.0'], ['Lib', 'site-packages'])
  assert.deepEqual(findInstalledMcpVersions({ pythonDir, fs, path }), ['2.3.0'])
})

test('findInstalledMcpVersions is empty without a runtime or without mcp', () => {
  assert.deepEqual(
    findInstalledMcpVersions({ pythonDir: path.join(os.tmpdir(), 'capforge-none'), fs, path }),
    []
  )
  assert.deepEqual(findInstalledMcpVersions({ pythonDir: scratch([]), fs, path }), [])
})

test('a 1.x runtime is left alone', () => {
  const pythonDir = scratch(['1.28.0'])
  const { spawn, calls } = fakeSpawn()
  assert.equal(ensureMcpVersion(base(pythonDir, spawn)), 'ok')
  assert.equal(calls.length, 0)
})

test('a runtime without mcp is reported, not installed into', () => {
  const pythonDir = scratch([])
  const { spawn, calls } = fakeSpawn()
  assert.equal(ensureMcpVersion(base(pythonDir, spawn)), 'missing')
  assert.equal(calls.length, 0)
})

test('a 2.x runtime gets the pinned requirement installed by its own pip', () => {
  const pythonDir = scratch(['2.3.0'])
  const { spawn, calls } = fakeSpawn()
  assert.equal(ensureMcpVersion(base(pythonDir, spawn)), 'repairing')
  assert.equal(calls.length, 1)
  assert.equal(calls[0].cmd, path.join(pythonDir, 'bin', 'python3'))
  assert.deepEqual(calls[0].args.slice(0, 3), ['-m', 'pip', 'install'])
  assert.equal(calls[0].args.at(-1), MCP_REQUIREMENT)
  assert.equal(calls[0].opts.windowsHide, true)
})

test('a second call while pip is running does not start another', () => {
  const pythonDir = scratch(['2.3.0'])
  const { spawn, calls } = fakeSpawn()
  const state = { running: false }
  assert.equal(ensureMcpVersion(base(pythonDir, spawn, { state })), 'repairing')
  assert.equal(ensureMcpVersion(base(pythonDir, spawn, { state })), 'repairing')
  assert.equal(calls.length, 1)
  // Once it has exited, a still-broken runtime may be retried.
  calls[0].child.emit('exit', 1)
  assert.equal(ensureMcpVersion(base(pythonDir, spawn, { state })), 'repairing')
  assert.equal(calls.length, 2)
})

test('the outcome is logged: success once, failure with the pip output', () => {
  const pythonDir = scratch(['2.3.0'])
  const logged = []
  const warned = []
  const log = { log: (m) => logged.push(m), warn: (m) => warned.push(m) }

  const ok = fakeSpawn()
  ensureMcpVersion(base(pythonDir, ok.spawn, { log, state: { running: false } }))
  ok.calls[0].child.emit('exit', 0)
  assert.equal(warned.length, 0)
  assert.match(logged.at(-1), /mcp/i)

  const bad = fakeSpawn()
  ensureMcpVersion(base(pythonDir, bad.spawn, { log, state: { running: false } }))
  bad.calls[0].child.stderr.emit('data', Buffer.from('ERROR: No matching distribution\n'))
  bad.calls[0].child.emit('exit', 1)
  assert.equal(warned.length, 1)
  assert.match(warned[0], /No matching distribution/)
})

test('a pip that cannot be started is a warning, never a throw', () => {
  const pythonDir = scratch(['2.3.0'])
  const warned = []
  const log = { log() {}, warn: (m) => warned.push(m) }

  const throwing = () => {
    throw new Error('spawn ENOENT')
  }
  assert.equal(
    ensureMcpVersion(base(pythonDir, throwing, { log, state: { running: false } })),
    'error'
  )
  assert.match(warned[0], /ENOENT/)

  const { spawn, calls } = fakeSpawn()
  const state = { running: false }
  ensureMcpVersion(base(pythonDir, spawn, { log, state }))
  calls[0].child.emit('error', new Error('EACCES'))
  assert.equal(state.running, false)
  assert.match(warned.at(-1), /EACCES/)
})
