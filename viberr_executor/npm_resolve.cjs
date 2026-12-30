'use strict'

const fs = require('node:fs')
const path = require('node:path')
const crypto = require('node:crypto')

const [npm, project, cache, metadata] = process.argv.slice(2)
const Arborist = require(path.join(npm, 'node_modules', '@npmcli', 'arborist'))
const registry = 'https://registry.npmjs.org/'
const missing = new Set()

class Packuments extends Map {
  has () {
    return true
  }

  get (key) {
    const request = /^(?:full|corgi):https:\/\/registry\.npmjs\.org\/([^?#]+)$/.exec(key)
    const name = request ? decodeURIComponent(request[1]) : ''
    if (name.length > 128 || !/^(?:@[a-z0-9][a-z0-9._-]*\/)?[a-z0-9][a-z0-9._-]*$/.test(name)) {
      throw Error('Unsupported npm registry request')
    }
    if (!super.has(name)) {
      const file = crypto.createHash('sha256').update(name).digest('hex')
      try {
        super.set(name, JSON.parse(fs.readFileSync(path.join(metadata, file), 'utf8')))
      } catch (error) {
        if (error.code === 'ENOENT') {
          missing.add(name)
          throw Error('Missing verified npm metadata')
        }
        throw error
      }
    }
    return super.get(name)
  }

  // Each entry represents a fetched publisher document. Failed npm requests
  // must leave that document available to the rest of the resolution round.
  delete () {
    return false
  }
}

const arborist = new Arborist({
  path: project,
  registry,
  cache,
  offline: true,
  ignoreScripts: true,
  audit: false,
  lockfileVersion: 3,
  packageLockOnly: true,
  packumentCache: new Packuments(),
  workspacesEnabled: false,
})

arborist.reify().then(
  () => finish(null),
  error => finish(error),
)

function finish (error) {
  if (missing.size) {
    process.stdout.write(JSON.stringify({ missing: [...missing].sort() }))
  } else if (error) {
    const allowed = ['EBADENGINE', 'EBADPLATFORM', 'EINVALIDPACKAGENAME', 'ERESOLVE', 'ETARGET', 'ENOSPC']
    process.stdout.write(JSON.stringify({
      error: allowed.includes(error.code) ? error.code : 'unavailable',
      name: typeof error.name === 'string' ? error.name.slice(0, 128) : undefined,
    }))
  } else {
    process.stdout.write('{}')
  }
}
