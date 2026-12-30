import { writeFileSync } from 'node:fs'
import path from 'node:path'

const vars = ['npm_config_offline', 'HTTP_PROXY', 'HTTPS_PROXY']
if (process.env[vars[0]] !== 'true' || vars.slice(1).some(name => process.env[name])) {
  throw Error('npm install hook must run offline without proxy credentials')
}
writeFileSync(path.join(process.env.TMPDIR, 'npm-install-proof'), 'postinstall\n', { flag: 'wx' })
