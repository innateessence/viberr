import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import { mkdtempSync, readFileSync, writeFileSync } from 'node:fs'
import path from 'node:path'
import test from 'node:test'

test('the locked Terser CLI minifies and runs JavaScript', () => {
  const dir = mkdtempSync(path.join(process.env.TMPDIR, 'terser-'))
  const entry = path.join(dir, 'entry.js')
  const minified = path.join(dir, 'min.js')
  writeFileSync(entry, 'function calculate(value) { return value * 7; }\nconsole.log(calculate(6));\n')
  execFileSync('./node_modules/.bin/terser', [entry, '--compress', '--mangle', '--output', minified])
  assert.equal(execFileSync(process.execPath, [minified], { encoding: 'utf8' }), '42\n')
  assert.ok(readFileSync(minified, 'utf8').length < readFileSync(entry, 'utf8').length)
  assert.equal(readFileSync(path.join(process.env.TMPDIR, 'npm-install-proof'), 'utf8'), 'postinstall\n')
})
