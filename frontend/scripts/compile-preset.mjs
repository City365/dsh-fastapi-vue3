// Resolve a local, trusted preset bundle without executing package scripts or YAML expressions.
import { readFileSync, realpathSync } from 'node:fs'
import { dirname, relative, resolve, isAbsolute, sep } from 'node:path'
import { parseDocument } from 'yaml'
import { build } from 'esbuild'

const source = realpathSync(process.argv[2])
const output = process.argv[3]
function inside(base, path) {
  const file = realpathSync(resolve(base, path))
  const rel = relative(source, file)
  if (rel === '..' || rel.startsWith('..' + sep) || isAbsolute(rel)) throw Error('Path outside preset bundle')
  return file
}
function parse(file) {
  const text = readFileSync(file, 'utf8')
  if (text.length > 512000) throw Error('Oversized preset file')
  const doc = parseDocument(text)
  if (doc.errors.length || doc.warnings.length) throw Error('Invalid YAML or unsupported expression')
  return doc.toJS({ maxAliasCount: 0 })
}
const pkg = JSON.parse(readFileSync(inside(source, 'package.json'), 'utf8'))
const patch = inside(source, pkg.dsh.bundle.patch)
const changes = parse(patch)
if (!Array.isArray(changes) || changes.length !== 1 || changes[0]?.insert?.length !== 1 || changes[0].id)
  throw Error('Expected one preset insert')
const row = changes[0].insert[0]
const preset = row.config
if (row.name !== '@deepseek-ai/dsh-agent-preset' || row.disabled || !/^[a-z][a-z0-9-]{0,63}$/.test(preset?.id ?? ''))
  throw Error('Invalid agent preset')
if (typeof preset.id !== 'string' || typeof (preset.name ?? '') !== 'string'
    || typeof (preset.description ?? '') !== 'string') throw Error('Invalid preset metadata')
const imports = []
const paths = []
function rows(entries, base, prefix = '', depth = 0) {
  if (!Array.isArray(entries) || depth > 12) throw Error('Invalid or recursive group')
  const ids = new Set()
  return entries.flatMap(entry => {
    const { id, name, config, disabled, isolate = {}, intercept = {} } = entry
    if (typeof id !== 'string' || !/^[\w.-]+$/.test(id) || ids.has(id)) throw Error('Invalid or duplicate entry id')
    ids.add(id)
    if (disabled != null && typeof disabled !== 'boolean') throw Error('Unsupported disabled expression')
    if (disabled) return []
    const path = prefix + id
    if (paths.push(path) > 128) throw Error('Too many preset rows')
    const spec = { path, isolate, intercept }
    if (name === 'cordis:include') {
      const file = inside(base, config.path)
      return [{ ...spec, children: rows(parse(file), dirname(file), path + '/', depth + 1) }]
    }
    if (name === 'cordis:group' && entry.group === true)
      return [{ ...spec, children: rows(config, base, path + '/', depth + 1) }]
    if (typeof name !== 'string' || !name) throw Error('Missing module name')
    const file = name.startsWith('.') ? inside(base, name) : name
    if (!name.startsWith('.') && !/^(@[\w.-]+\/)?[\w-][\w.-]*$/.test(name)) throw Error('Unsupported package specifier')
    const index = imports.length
    imports.push('import * as p' + index + ' from ' + JSON.stringify(file.split(sep).join('/')))
    return [{ ...spec, index, config: config ?? {}, inject: entry.inject }]
  })
}
const tree = rows(preset.plugins, dirname(patch))
const contents = imports.join('\n') + '\nexport const modules=[' + imports.map((_,i) => 'p'+i).join(',') +
  '];export const tree=JSON.parse(' + JSON.stringify(JSON.stringify(tree)) + ')'
await build({ stdin: { contents, resolveDir: dirname(patch) }, platform: 'node', format: 'esm', target: 'node22',
  bundle: true, outfile: output, logLevel: 'silent',
  banner: { js: 'import {createRequire as _r} from "node:module"; const require=_r(import.meta.url);' } })
console.log(JSON.stringify({id:preset.id, name:preset.name || preset.id, description:preset.description || '', paths}))
