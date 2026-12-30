// The reviewer has no Actions runtime credentials. The diagnostic publisher has no model key.
// It sees only a small, fixed vocabulary and non-negative integer counters on a separate pipe.
'use strict'
const {spawn, execFile} = require('node:child_process')
const {createHash} = require('node:crypto')
const fs = require('node:fs')
const path = require('node:path')
const {createInterface} = require('node:readline')
const {promisify} = require('node:util')

const phases = new Set(('account preparing request waiting buffered thinking writing received response ' +
  'http lookup retry validating covering section_done section_failed verified failed').split(' '))
const keys = new Set(('request turn joint checking part parts changed examined requests input_bytes max_tokens chunks ' +
  'reasoning_bytes answer_bytes first_ms status prompt_tokens completion_tokens reasoning_tokens ' +
  'elapsed_ms cache_hit stopped truncated retries requested resolved matched whole_file fields ' +
  'version path_not_in_tree anchor_not_found anchor_too_long anchor_outside_excerpt unreadable ' +
  'empty_file invalid_count over_limit repeated timeout interrupted eof incomplete_read connection_lost finished ' +
  'invalid_stream invalid_lookup missing_report handoff opencode tool_results tool_calls finalizing ' +
  'invalid_json invalid_coverage invalid_citation invalid_fields budget account_error resume_ready token_limit checkpoint_missing checkpoint_invalid').split(' '))

function parse(line) {
  if (line.length > 2048) return
  let obj
  try { obj = JSON.parse(line) } catch { return }
  if (!phases.has(obj?.phase)) return
  for (const [key, value] of Object.entries(obj)) {
    if (key !== 'phase' && (!keys.has(key) || !Number.isSafeInteger(value) || value < 0)) return
  }
  return obj
}

// Same audited entry point as the decision upload below. No npm install, API write scope
// or access to a runner's internal paths. Refuse any bytes other than the pinned distribution.
const release = 'cf430e030ddbb5b0abf93d22962f4752f3646cd9'
const digest = 'c0e58b240360573e6d6c82ea1bb22deff4f85883e00211a52bd27822c3a22617'
async function uploader(dir) {
  // A transient setup error used to disable all snapshots for this job.
  // Both public routes retrieve the same pinned file without credentials.
  const urls = [
    'https://raw.githubusercontent.com/actions/upload-artifact/' + release + '/dist/upload/index.js',
    'https://api.github.com/repos/actions/upload-artifact/contents/dist/upload/index.js?ref=' + release,
  ]
  for (const url of urls) {
    let code
    try {
      const res = await fetch(url, {redirect:'error', signal:AbortSignal.timeout(6000),
        headers:{accept:'application/vnd.github.raw+json'}})
      if (!res.ok) {
        await res.body?.cancel()
        continue
      }
      code = Buffer.from(await res.arrayBuffer())
    } catch { continue }
    // Reject modified bytes immediately. A second download must not hide a mismatch.
    if (createHash('sha256').update(code).digest('hex') !== digest) throw Error('Digest mismatch')
    const file = path.join(dir, 'upload.mjs')
    fs.writeFileSync(file, code, {flag:'wx', mode:0o600})
    return file
  }
  throw Error('Unavailable')
}

function reviewerEnv(env) {
  const keep = ['PATH','HOME','LANG','PR','BASE','HEAD_SHA','PLAN','PROOF','CORRELATION',
    'GITHUB_SHA','GITHUB_RUN_ID','GITHUB_RUN_ATTEMPT','RESUME_FROM','DEEPSEEK_API_KEY']
  return {REVIEW_PROGRESS:'1', ...Object.fromEntries(keep.map(k => [k,env[k]]))}
}

function reviewExtension(start, now, attempt, latest) {
  if (!['thinking','writing'].includes(latest?.phase) || now - latest.at > 45000) return 0
  const hardLimit = (attempt === '1' ? 110 : 45) * 60 * 1000
  return Math.max(0, Math.min(5 * 60 * 1000, start + hardLimit - now))
}

async function main() {
  const env = reviewerEnv(process.env)
  delete process.env.DEEPSEEK_API_KEY
  const run = env.GITHUB_RUN_ID, attempt = env.GITHUB_RUN_ATTEMPT
  const child = spawn('python3', ['-IB','review.py','assess','--opencode'], {
    env, stdio:['ignore','inherit','inherit','pipe']})
  const finished = new Promise(resolve => {
    child.once('error', () => resolve(1))
    child.once('close', code => resolve(code ?? 1))
  })
  const start = Date.now()
  const trace = {schema:1, run, attempt, events:[]}
  const reviewPass = env.RESUME_FROM ? '2' : '1'
  const deadlineMinutes = reviewPass === '1' ? 60 : 25
  let deadline = setTimeout(checkDeadline, deadlineMinutes * 60 * 1000)
  function checkDeadline() {
    const latest = trace.events.at(-1)
    const phases = latest?.part ? [...new Map(trace.events.filter(row => row.part)
      .map(row => [row.part, row])).values()] : [latest]
    const now = Date.now()
    const grace = Math.max(...phases.map(row => reviewExtension(start, now, reviewPass, row)))
    if (grace) deadline = setTimeout(checkDeadline, grace)
    else child.kill('SIGTERM')
  }
  let last = 0, published = 0, busy, dir, tool, lastPhase
  try {
    dir = fs.mkdtempSync(path.join(process.env.RUNNER_TEMP, 'review-progress-'))
    // The official action requires an existing command file. Isolate its outputs
    // from both the review's step and the later decision upload.
    fs.writeFileSync(path.join(dir,'outputs'), '', {flag:'wx', mode:0o600})
    tool = uploader(dir).catch(() => null)
  } catch { /* live stdout still works */ }
  // The diagnostic artifact cannot match a review-<id>-<attempt> decision.
  async function publish(final) {
    const file = await tool
    if (!file) throw Error('Progress unavailable')
    const snapshot = path.join(dir, 'progress.json')
    const payload = JSON.stringify({...trace, sampled_at:Date.now(), final})
    fs.writeFileSync(snapshot, payload, {mode:0o600})
    await promisify(execFile)(process.execPath, [file], {cwd:dir, timeout:12000,
      env:{...process.env, GITHUB_OUTPUT:path.join(dir,'outputs'), INPUT_PATH:snapshot,
        INPUT_NAME:'progress-'+run+'-'+attempt, INPUT_OVERWRITE:'true', INPUT_ARCHIVE:'true',
        'INPUT_IF-NO-FILES-FOUND':'error', 'INPUT_COMPRESSION-LEVEL':'6',
        'INPUT_INCLUDE-HIDDEN-FILES':'false', 'INPUT_RETENTION-DAYS':'7'}})
  }
  function send(final=false) {
    if (busy || !trace.events.length) return
    last = Date.now()
    lastPhase = trace.events.at(-1).phase
    busy = publish(final).then(() => { published++ }).catch(error => {
      // Neither action logs nor exception bodies belong in a public review.
      const reason = error?.killed ? 'timeout' : Number.isInteger(error?.code) ? 'upload' : 'setup'
      console.log('Progress snapshot unavailable ('+reason+'). The review and its checks continue.')
    }).finally(() => {busy = undefined})
  }
  createInterface({input:child.stdio[3]}).on('line', line => {
    const row = parse(line)
    if (!row) return
    trace.events.push({...row, at:Date.now()})
    if (trace.events.length > 420) trace.events.shift()
    if (row.phase === 'waiting' && !last) send()
  })
  const timer = setInterval(() => {
    const changed = lastPhase !== trace.events.at(-1)?.phase
    if (Date.now()-last >= (changed ? 10000 : 60000)) send()
  }, 2000)
  const code = await finished
  clearInterval(timer)
  clearTimeout(deadline)
  // Always propagate the Python exit code, even on malformed replies or network interruptions.
  process.exitCode = code
  await busy
  send(true)
  await busy
  console.log('Progress snapshots published: '+published+'; review wall time (s): '+Math.round((Date.now()-start)/1000))
}
module.exports = {parse, reviewerEnv, uploader, reviewExtension}
if (require.main === module) main().catch(() => { process.exitCode=1 })
