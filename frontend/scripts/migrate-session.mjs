import { readFileSync } from 'node:fs'
import { createSessionFormatCatalogWithChildren } from '@deepseek-ai/dsh-session-format-catalog'

// Use the released decoder and adjacent migrations for packed and historical rows.
try {
  const input = readFileSync(0, 'utf8').replace(/^\uFEFF/, '')
  const lines = input.split('\n').filter(line => line.trim())
  const restore = createSessionFormatCatalogWithChildren([]).createRestore(JSON.parse(lines[0]), {
    recovery: 'strict', validation: 'current',
  })
  for (const line of lines.slice(1)) restore.decodeRow(JSON.parse(line))
  const { header, events } = restore.finish()
  process.stdout.write(JSON.stringify({ type: 'session', ...header }) + '\n')
  for (const event of events) process.stdout.write(JSON.stringify(event) + '\n')
} catch (error) {
  process.stderr.write(error instanceof Error ? error.message : String(error))
  process.exitCode = 1
}
