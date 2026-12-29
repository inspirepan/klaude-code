import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { once } from 'node:events'
import { createInterface } from 'node:readline'

export async function withWebServer(binary, { cwd, env, args = ['--no-open'], secret }, verify) {
  const child = spawn(binary, ['web', '--port=0', ...args], { cwd, env, stdio: ['ignore', 'pipe', 'pipe'] })
  const closed = once(child, 'close')
  const output = createInterface({ input: child.stdout })
  let errors = ''
  child.stderr.setEncoding('utf8').on('data', chunk => { errors += chunk })
  try {
    const [line] = await Promise.race([
      once(output, 'line', { signal: AbortSignal.timeout(8000) }),
      closed.then(([code, signal]) => assert.fail('Web server exited before announcing its URL (' + (signal ?? code) + ')')),
    ])
    assert.match(line, /^Klaude history: http:\/\/127\.0\.0\.1:\d+$/)
    await verify(line.split(' ').at(-1))
  } finally {
    output.close()
    if (child.exitCode === null && child.signalCode === null) child.kill()
    await closed
    if (secret) assert(!errors.includes(secret))
    if (errors) process.stderr.write(errors)
  }
}
