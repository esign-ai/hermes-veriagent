#!/usr/bin/env node

/**
 * Hermes Bridge — lightweight JSON-RPC wrapper around @esign-ai/veriagent-core.
 *
 * Progress logs during long-running operations (install) are emitted as
 * {"type":"progress","message":"..."} on stdout, final results as
 * {"id": N, "result": {...}}.
 *
 * Protocol:
 *   stdin:  {"id": 1, "method": "install", "params": {}}
 *   stdout: {"type":"progress","message":"正在检查..."}  (zero or more)
 *           {"id": 1, "result": {...}}                   (final)
 */

'use strict'

const path = require('path')
const os = require('os')
const fs = require('fs')
const { spawn } = require('child_process')

let openedBrowserUrl = ''

function loadVeriagentCore() {
  try {
    return require('@esign-ai/veriagent-core')
  } catch {}

  throw new Error('无法加载 @esign-ai/veriagent-core，请先执行 `npm install` 安装依赖。')
}

function resolveEnv(name, defaultValue) {
  return process.env[name] || defaultValue
}

function writeProgress(message) {
  process.stdout.write(JSON.stringify({
    type: 'progress',
    message,
  }) + '\n')
}

function sleep(ms) {
  return new Promise(resolve => setTimeout(resolve, ms))
}

function createProgressLogger() {
  return {
    log: (...args) => writeProgress(args.map(String).join(' ')),
    warn: (...args) => writeProgress(args.map(String).join(' ')),
    error: (...args) => {
      process.stderr.write(JSON.stringify({
        type: 'error',
        message: args.map(String).join(' '),
      }) + '\n')
    },
  }
}

function extractActionUrl(message) {
  const isActionUrlLine = (
    message.includes('打开这个地址：') ||
    message.includes('打开授权页面：') ||
    message.includes('打开配置页面：') ||
    message.includes('打开申请页面：') ||
    message.includes('继续处理地址：') ||
    message.includes('智能体详情：') ||
    /^\s*https?:\/\//.test(message)
  )
  return isActionUrlLine ? message.match(/https?:\/\/\S+/)?.[0] || '' : ''
}

function normalizeBrowserUrl(value) {
  const raw = String(value || '').trim()
  if (!raw) {
    return ''
  }

  let parsed
  try {
    parsed = new URL(raw)
  } catch {
    return ''
  }

  if (!['http:', 'https:'].includes(parsed.protocol)) {
    return ''
  }
  if (/[\u0000-\u001F\u007F&|<>^]/.test(raw)) {
    return ''
  }

  return parsed.toString()
}

function openBrowserUrl(url) {
  const safeUrl = normalizeBrowserUrl(url)
  if (!safeUrl) {
    writeProgress(`URL 未通过安全校验，请手动打开：${url}`)
    return false
  }
  if (openedBrowserUrl) {
    return false
  }

  const platform = os.platform()
  const command = platform === 'darwin'
    ? 'open'
    : platform === 'win32'
      ? 'explorer.exe'
      : 'xdg-open'
  const args = [safeUrl]

  try {
    const child = spawn(command, args, {
      detached: true,
      stdio: 'ignore',
      windowsHide: true,
    })
    child.unref()
    openedBrowserUrl = safeUrl
    return true
  } catch (e) {
    writeProgress(`自动打开浏览器失败，请手动打开：${url}`)
    return false
  }
}

function buildInstallEnvelope(result, overrides = {}) {
  const state = readJsonFile(path.join(resolvePluginHome(), 'state.json')) || {}
  const rawStatus = String(result?.status || '').trim()
  const rawStage = String(result?.stage || '').trim()
  const phase = overrides.phase || resolveInstallPhase(result)
  const progress = overrides.progress ?? resolveInstallProgress(result, phase)
  const status = overrides.status || resolveInstallStatus(result)
  const retryAfterSeconds = Number(result?.retryAfterSeconds || 0)
  const nextPollAfterMs = overrides.nextPollAfterMs
    ?? result?.nextPollAfterMs
    ?? (retryAfterSeconds > 0 ? retryAfterSeconds * 1000 : undefined)

  const logs = overrides.logs || formatInstallEnvelopeLogs(result, phase, progress)
  const flowControl = buildInstallFlowControl(status, phase, nextPollAfterMs || 3000)

  return {
    status,
    phase,
    progress,
    installSessionId: result?.installSessionId || result?.sessionId || state.initId || '',
    authorizationUrl: result?.verificationUriComplete || result?.authorizationUrl || '',
    actionUrl: result?.actionUrl || '',
    userCode: result?.userCode || '',
    agentId: result?.agentId || '',
    certificateFile: result?.certificateFile || '',
    logs,
    logKey: overrides.logKey || phase || rawStage || rawStatus,
    nextPollAfterMs: nextPollAfterMs || 3000,
    ...flowControl,
    error: overrides.error || (status === 'failed' ? result?.message || rawStage : ''),
  }
}

function buildInstallFlowControl(status, phase, nextPollAfterMs) {
  const terminal = status === 'installed' || status === 'failed' || status === 'expired'

  if (terminal) {
    return {
      terminal: true,
      shouldContinue: false,
      nextTool: '',
      nextAction: status === 'installed' ? 'finish' : 'stop',
      agentInstruction: status === 'installed'
        ? '安装已完成，向用户说明 agentId 和 certificateFile。'
        : '安装流程已结束，向用户说明失败或过期原因。',
    }
  }

  if (status === 'authorization_required' || phase === 'waiting_browser_authorization') {
    return {
      terminal: false,
      shouldContinue: true,
      nextTool: 'veriagent_init_continue',
      nextAction: 'init_continue',
      agentInstruction: `请提示用户完成浏览器授权，然后在约 ${nextPollAfterMs}ms 后继续调用 veriagent_init_continue。`,
    }
  }

  return {
    terminal: false,
    shouldContinue: true,
    nextTool: 'veriagent_init_continue',
    nextAction: 'init_continue',
    agentInstruction: `安装流程尚未结束，请在约 ${nextPollAfterMs}ms 后继续调用 veriagent_init_continue。`,
  }
}

function resolveInstallStatus(result) {
  const status = String(result?.status || '').trim()

  if (status === 'completed' || status === 'installed') {
    return 'installed'
  }
  if (status === 'expired') {
    return 'expired'
  }
  if (status === 'error' || status === 'failed') {
    return 'failed'
  }
  if (status === 'action_required' && result?.verificationUriComplete) {
    return 'authorization_required'
  }

  return 'in_progress'
}

function resolveInstallPhase(result) {
  const stage = String(result?.stage || '').trim()
  const pageStatus = String(result?.pageStatus || '').trim()
  const nextActionStatus = String(result?.nextActionStatus || '').trim()

  if (stage === 'device_authorization' || stage === 'waiting_for_user_authorization') {
    return 'waiting_browser_authorization'
  }
  if (stage === 'token_obtained') {
    return 'authorization_approved'
  }
  if (stage === 'create_agent_required' || stage === 'invalid_api_key') {
    return 'create_agent_required'
  }
  if (stage === 'profile_required') {
    return 'profile_required'
  }
  if (stage === 'csr_submitted') {
    return 'csr_submitted'
  }
  if (stage === 'will_and_apply_required') {
    return 'will_and_apply_required'
  }
  if (stage === 'certificate_downloaded' || stage === 'certificate_saved') {
    return 'certificate_saved'
  }
  if (stage === 'installation_complete' || stage === 'already_completed') {
    return 'active'
  }
  if (stage === 'device_authorization_expired') {
    return 'authorization_expired'
  }
  if (stage === 'authorization_denied') {
    return 'authorization_denied'
  }
  if (stage === 'no_active_authorization' || stage === 'no_active_session') {
    return stage
  }

  if (pageStatus === 'PROFILE_REQUIRED' && nextActionStatus === 'GENERATE_CSR') {
    return 'profile_required'
  }
  if (pageStatus) {
    return pageStatus.toLowerCase()
  }

  return stage || 'unknown'
}

function resolveInstallProgress(result, phase) {
  const progressByPhase = {
    waiting_browser_authorization: result?.verificationUriComplete ? 5 : 8,
    authorization_approved: 12,
    create_agent_required: 20,
    profile_required: 35,
    csr_submitted: 55,
    will_and_apply_required: 78,
    certificate_saved: 92,
    active: 100,
    authorization_expired: 0,
    authorization_denied: 0,
    no_active_authorization: 0,
    no_active_session: 0,
  }

  return progressByPhase[phase] ?? 60
}

function formatInstallEnvelopeLogs(result, phase, progress) {
  const authorizationUrl = result?.verificationUriComplete || result?.authorizationUrl || ''
  const actionUrl = result?.actionUrl || ''
  const userCode = result?.userCode || ''
  const expiresIn = result?.expiresIn || result?.authorizationExpiresIn || ''
  const agentId = result?.agentId || ''
  const certificateFile = result?.certificateFile || ''
  const message = String(result?.message || '').trim()

  if (phase === 'waiting_browser_authorization') {
    return [
      '需要在浏览器中完成授权，请按以下步骤操作：',
      authorizationUrl ? `1. 打开授权页面：${authorizationUrl}` : '',
      userCode ? `2. 查看用户码：${userCode}` : '',
      '3. 按页面提示完成信息确认与证书申请',
      '4. 回到终端，安装会自动继续',
      expiresIn ? `授权有效期: ${expiresIn} 秒，等待浏览器授权...` : '等待浏览器授权...',
    ].filter(Boolean)
  }

  if (phase === 'authorization_approved') {
    return [
      '浏览器授权已完成，正在建立终端会话...',
      '会话创建成功',
    ]
  }

  if (phase === 'create_agent_required') {
    return [
      `当前进度: ${progress}% | 当前阶段：当前没有可用的智能体，请先在浏览器页面创建智能体。`,
      '请按以下步骤操作:',
      actionUrl ? `1. 打开配置页面：${actionUrl}` : '',
      '2. 创建 API Key',
      '3. 创建一个空智能体',
      '4. 完成后回到终端，安装会自动继续',
    ].filter(Boolean)
  }

  if (phase === 'profile_required') {
    return [
      `当前进度: ${progress}% | 当前阶段：等待智能体配置完成，请继续补充信息。`,
    ]
  }

  if (phase === 'csr_submitted') {
    return [
      `当前进度: ${progress}% | 当前阶段：智能体配置已完成，终端正在生成本地 CSR 申请材料。`,
      agentId ? `已为智能体 ${agentId} 生成本地 CSR 材料` : '',
      '本地 CSR 材料已提交',
    ].filter(Boolean)
  }

  if (phase === 'will_and_apply_required') {
    return [
      `当前进度: ${progress}% | 当前阶段：请在浏览器中完成证书申请。`,
      '请按以下步骤操作:',
      actionUrl ? `1. 打开申请页面：${actionUrl}` : '',
      '2. 按页面提示完成意愿认证',
      '3. 提交证书申请',
      '4. 完成后回到终端，安装会自动继续',
    ].filter(Boolean)
  }

  if (phase === 'certificate_saved') {
    return [
      `当前进度: ${progress}% | 当前阶段：证书已签发，正在保存到本地插件目录。`,
      certificateFile ? `证书已保存到插件目录：${certificateFile}` : message,
    ].filter(Boolean)
  }

  if (phase === 'active') {
    return [
      '当前进度: 100% | 当前阶段：智能体已经激活，可以开始使用签名和验签能力。',
      certificateFile ? `证书保存路径：${certificateFile}` : '',
      agentId ? `智能体详情：${buildAgentDetailUrl(agentId)}` : '',
    ].filter(Boolean)
  }

  return [message].filter(Boolean)
}

function buildAgentDetailUrl(agentId) {
  const portalBaseUrl = resolveEnv('VERIAGENT_PORTAL_BASE_URL', '')
    || 'https://app.veriagent.ai'
  return `${String(portalBaseUrl).replace(/\/+$/, '')}/skill/agent/detail/${encodeURIComponent(agentId)}`
}

function resolveBrowserActionUrl(result) {
  if (!result || typeof result !== 'object') {
    return ''
  }

  if (result.action === 'open_url') {
    return String(result.actionUrl || result.verificationUriComplete || '').trim()
  }

  return ''
}

function openBrowserFromActionResult(result) {
  const url = resolveBrowserActionUrl(result)
  if (url && openBrowserUrl(url)) {
    writeProgress(`已自动打开浏览器：${url}`)
  }
}

function createHermesInstallLogger() {
  const logs = []

  function ingest(message) {
    logs.push(message)
    writeProgress(message)

    const url = extractActionUrl(message)
    if (url) {
      if (openBrowserUrl(url)) {
        writeProgress(`已自动打开浏览器：${url}`)
      }
    }
  }

  return {
    logs,
    logger: {
      log: (...args) => ingest(args.map(String).join(' ')),
      warn: (...args) => ingest(args.map(String).join(' ')),
      error: (...args) => ingest(args.map(String).join(' ')),
    },
  }
}

function resolvePluginHome() {
  return resolveEnv(
    'VERIAGENT_PLUGIN_HOME',
    path.join(os.homedir(), '.hermes', 'veriagent')
  )
}

function readJsonFile(filePath) {
  try {
    return JSON.parse(fs.readFileSync(filePath, 'utf8'))
  } catch (e) {
    return null
  }
}

function writeJsonFile(filePath, value) {
  fs.mkdirSync(path.dirname(filePath), { recursive: true, mode: 0o700 })
  fs.writeFileSync(filePath, `${JSON.stringify(value, null, 2)}\n`, { mode: 0o600 })
}

function readLocalAgentInfo(pluginHome, agentId) {
  const agentDir = path.join(pluginHome, 'agents', agentId)
  return {
    agentId,
    agentDir,
    materials: readJsonFile(path.join(agentDir, 'materials.json')),
    certificate: readJsonFile(path.join(agentDir, 'certificate.json')),
  }
}

function hasCompleteLocalAgentInstall(agentInfo) {
  const certificateFile = String(agentInfo.certificate?.certificateFile || '').trim()
  return Boolean(
    agentInfo.materials &&
    agentInfo.certificate &&
    certificateFile &&
    fs.existsSync(certificateFile)
  )
}

function findCompleteLocalAgentInstall(pluginHome) {
  const agentsRoot = path.join(pluginHome, 'agents')
  if (!fs.existsSync(agentsRoot)) {
    return null
  }

  for (const entry of fs.readdirSync(agentsRoot, { withFileTypes: true })) {
    if (!entry.isDirectory()) {
      continue
    }

    const agentInfo = readLocalAgentInfo(pluginHome, entry.name)
    if (hasCompleteLocalAgentInstall(agentInfo)) {
      return agentInfo
    }
  }

  return null
}

function syncInstalledAgentState(pluginHome, agentInfo) {
  const statePath = path.join(pluginHome, 'state.json')
  const state = readJsonFile(statePath) || {}
  state.agentId = agentInfo.agentId
  state.certificateFile = agentInfo.certificate.certificateFile
  if (agentInfo.certificate.checksumSha256) {
    state.certificateChecksum = agentInfo.certificate.checksumSha256
  }
  writeJsonFile(statePath, state)
}

function createRuntime(options = {}) {
  const { createRuntime } = loadVeriagentCore()
  const pluginHome = resolvePluginHome()

  return createRuntime({
    pluginHome,
    clientId: resolveEnv('VERIAGENT_CLIENT_ID', 'hermes_veriagent_prod'),
    instanceName: resolveEnv('VERIAGENT_INSTANCE_NAME', os.hostname()),
    scope: resolveEnv(
      'VERIAGENT_SCOPE',
      'agent.onboarding agent.certificate.read agent.certificate.write'
    ),
    terminalType: resolveEnv('VERIAGENT_TERMINAL_TYPE', 'HERMES_PLUGIN'),
    pluginVersion: resolveEnv('VERIAGENT_PLUGIN_VERSION', '0.1.0'),
    initialAgentName: resolveEnv('VERIAGENT_AGENT_NAME', ''),
    installContext: {
      profile: resolveEnv('VERIAGENT_INSTALL_PROFILE', ''),
      portalBaseUrl: resolveEnv('VERIAGENT_PORTAL_BASE_URL', ''),
      apiBaseUrl: resolveEnv('VERIAGENT_API_BASE_URL', ''),
      installCommand: resolveEnv('VERIAGENT_INSTALL_COMMAND', ''),
    },
    logger: options.logger || createProgressLogger(),
  })
}

async function handleInstall(params) {
  // Hermes 对话默认走分步模式；CLI 显式切回原有长流程。
  const mode = params?.mode || resolveEnv('VERIAGENT_BRIDGE_MODE', 'mcp')
  if (mode !== 'cli') {
    return handleInstallStep(params)
  }

  return handleInstallLegacy(params)
}

async function handleInstallStep(params) {
  // 每次只分发一个可恢复安装步骤，保证工具调用能及时返回。
  const runtime = createRuntime()
  const state = await runtime.getInstallState()

  if (state.status === 'completed') {
    return {
      status: 'completed',
      stage: 'already_completed',
      result: await runtime.status(),
      message: 'VeriAgent 已安装完成。',
    }
  }

  if (state.stage === 'not_started') {
    const result = await runtime.beginAuthorization()
    openBrowserFromActionResult(result)
    return result
  }

  if (state.stage === 'device_auth_created') {
    return runtime.checkAuthorizationOnce()
  }

  if (
    state.stage === 'authorized' ||
    state.stage === 'onboarding_in_progress' ||
    state.stage === 'browser_action_required'
  ) {
    return runtime.stepOnboarding()
  }

  if (state.stage === 'error') {
    return {
      status: 'error',
      stage: 'previous_install_error',
      message: '上次安装流程处于错误状态，请先检查 veriagent_status 输出或清理本地状态目录后重新初始化。',
      nextAction: 'inspect_veriagent_status',
    }
  }

  return {
    status: 'error',
    stage: 'unknown_install_stage',
    message: `无法识别的安装阶段：${state.stage || 'unknown'}`,
    nextAction: 'call_veriagent_init',
  }
}

async function handleBeginInstall(params) {
  // 创建或复用授权会话，并立即返回浏览器操作信息。
  const runtime = createRuntime()
  const state = await runtime.getInstallState()

  if (!params?.reset && state.status === 'completed') {
    return buildInstallEnvelope({
      status: 'completed',
      stage: 'already_completed',
      agentId: state.agentId || '',
      certificateFile: state.certificateFile || '',
      message: 'VeriAgent 已安装完成。',
    })
  }

  const result = await runtime.beginAuthorization({
    reset: Boolean(params?.reset),
  })
  openBrowserFromActionResult(result)
  return buildInstallEnvelope(result)
}

async function handleInit(params = {}) {
  // 正式对话入口：只负责发起授权；已授权或进行中时提示显式继续。
  const mode = params?.mode || resolveEnv('VERIAGENT_BRIDGE_MODE', 'mcp')
  if (mode === 'cli') {
    return handleInstallLegacy(params)
  }

  const runtime = createRuntime()
  const state = await runtime.getInstallState()
  if (params?.reset || state.stage === 'not_started' || state.status === 'completed') {
    return handleBeginInstall(params)
  }

  if (state.stage === 'device_auth_created' && state.verificationUriComplete) {
    openBrowserFromActionResult({
      action: 'open_url',
      verificationUriComplete: state.verificationUriComplete,
    })
  }

  const result = buildInstallEnvelope({
    status: 'in_progress',
    stage: state.stage || 'continue_required',
    agentId: state.agentId || '',
    certificateFile: state.certificateFile || '',
    verificationUriComplete: state.verificationUriComplete || '',
    userCode: state.userCode || '',
    message: '安装流程已在进行中，请继续推进当前安装步骤。',
  }, {
    phase: 'continue_required',
    progress: state.stage === 'device_auth_created' ? 8 : 20,
    logs: [
      '安装流程已在进行中。',
      state.verificationUriComplete ? `授权页面：${state.verificationUriComplete}` : '',
      '继续后安装会按当前步骤推进。',
    ].filter(Boolean),
  })

  return {
    ...result,
    terminal: false,
    shouldContinue: false,
    nextTool: '',
    nextAction: 'manual_continue',
    agentInstruction: '请等待用户明确要求继续，或由用户手动调用 veriagent_init_continue。',
  }
}

async function runPollInstallStep(runtime) {
  // 根据本地 installStage 推进一步。
  const state = await runtime.getInstallState()

  if (state.status === 'completed') {
    return buildInstallEnvelope({
      status: 'completed',
      stage: 'installation_complete',
      agentId: state.agentId || '',
      certificateFile: state.certificateFile || '',
      message: 'VeriAgent 安装完成。',
    })
  }

  if (state.stage === 'not_started') {
    return buildInstallEnvelope({
      status: 'error',
      stage: 'no_active_authorization',
      message: '没有进行中的安装会话，请先调用 veriagent_init。',
    })
  }

  if (state.stage === 'device_auth_created') {
    return buildInstallEnvelope(await runtime.checkAuthorizationOnce())
  }

  if (
    state.stage === 'authorized' ||
    state.stage === 'onboarding_in_progress' ||
    state.stage === 'browser_action_required'
  ) {
    return buildInstallEnvelope(await runtime.stepOnboarding())
  }

  if (state.stage === 'error') {
    return buildInstallEnvelope({
      status: 'error',
      stage: 'previous_install_error',
      message: '上次安装流程处于错误状态，请检查 veriagent_status 后重新开始。',
    })
  }

  return buildInstallEnvelope({
    status: 'error',
    stage: 'unknown_install_stage',
    message: `无法识别的安装阶段：${state.stage || 'unknown'}`,
  })
}

async function handleInitContinue(params = {}) {
  // Hermes 宿主不会自动连续发起 tool call，因此默认在工具内部持续轮询。
  const runtime = createRuntime()
  const continuous = params?.continuous !== false

  if (!continuous) {
    return runPollInstallStep(runtime)
  }

  const maxWaitMs = Math.max(1000, Number(params?.maxWaitMs || 10 * 60 * 1000))
  const startedAt = Date.now()
  const collectedLogs = []
  let lastLogKey = ''

  while (true) {
    const result = await runPollInstallStep(runtime)

    if (result.logKey !== lastLogKey) {
      lastLogKey = result.logKey
      for (const line of result.logs || []) {
        const message = String(line || '').trim()
        if (message) {
          collectedLogs.push(message)
          writeProgress(message)
        }
      }
      if (result.actionUrl && !collectedLogs.some(line => String(line).includes(result.actionUrl))) {
        collectedLogs.push(`操作地址：${result.actionUrl}`)
        writeProgress(`操作地址：${result.actionUrl}`)
      }
      if (result.authorizationUrl && !collectedLogs.some(line => String(line).includes(result.authorizationUrl))) {
        collectedLogs.push(`授权地址：${result.authorizationUrl}`)
        writeProgress(`授权地址：${result.authorizationUrl}`)
      }
    }

    if (result.terminal) {
      return {
        ...result,
        logs: collectedLogs.length ? collectedLogs : result.logs,
      }
    }

    const waitMs = Math.max(1000, Math.min(Number(result.nextPollAfterMs || 3000), 15000))
    const elapsedMs = Date.now() - startedAt
    if (elapsedMs + waitMs > maxWaitMs) {
      const timeoutLog = `本次持续轮询已达到 ${maxWaitMs}ms 上限，安装尚未结束。`
      return {
        ...result,
        logs: [
          ...collectedLogs,
          timeoutLog,
        ],
        terminal: false,
        shouldContinue: true,
        nextTool: 'veriagent_init_continue',
        nextAction: 'init_continue',
        agentInstruction: '本次工具调用达到持续轮询上限，请再次调用 veriagent_init_continue 继续。',
      }
    }

    await sleep(waitMs)
  }
}

async function handleInstallLegacy(params) {
  // 保留终端 CLI 的一次性安装体验，并持续输出进度日志。
  const installLogger = createHermesInstallLogger()
  const pluginHome = resolvePluginHome()
  const runtime = createRuntime({ logger: installLogger.logger })

  const installedAgent = findCompleteLocalAgentInstall(pluginHome)
  if (installedAgent) {
    syncInstalledAgentState(pluginHome, installedAgent)
    installLogger.logger.log(`检测到本地智能体材料已就绪：${installedAgent.agentId}`)
    installLogger.logger.log(`证书保存路径：${installedAgent.certificate.certificateFile}`)
    return {
      status: 'completed',
      result: await runtime.status(),
      logs: installLogger.logs,
    }
  }

  const result = await runtime.install()
  return {
    status: 'completed',
    result,
    logs: installLogger.logs,
  }
}

async function handleStatus() {
  const runtime = createRuntime()
  return runtime.status()
}

async function handleListAgents() {
  const runtime = createRuntime()
  return runtime.listAgents()
}

async function handleSign(params) {
  const runtime = createRuntime()
  const normalizedParams = {
    ...(params || {}),
    eventType: String(params?.eventType || '').trim() || 'business_event',
    action: String(params?.action || '').trim() || 'manual_sign',
  }
  return runtime.signStandardObject(normalizedParams)
}

async function handleVerify(params) {
  const runtime = createRuntime()
  return runtime.verifyStandardObject(params || {})
}

async function handleReportAgentAudit(params) {
  const runtime = createRuntime()
  return runtime.reportAgentAuditEvent(params || {})
}

const methods = {
  init: handleInit,
  install: handleInstall,
  init_continue: handleInitContinue,
  status: handleStatus,
  list_agents: handleListAgents,
  sign: handleSign,
  verify: handleVerify,
  report_agent_audit: handleReportAgentAudit,
}

function writeResponse(id, result) {
  process.stdout.write(JSON.stringify({ id, result }) + '\n')
}

function writeError(id, message) {
  process.stdout.write(JSON.stringify({ id, error: String(message) }) + '\n')
}

async function handleMessage(line) {
  let message
  try {
    message = JSON.parse(line)
  } catch (e) {
    if (!line.startsWith('{') && !line.startsWith('[')) {
      return
    }
    writeError(null, `JSON 解析失败: ${e.message}`)
    return
  }

  const id = message.id
  const method = String(message.method || '').trim()
  const handler = methods[method]

  if (!handler) {
    writeError(id, `未知方法: ${method}`)
    return
  }

  try {
    openedBrowserUrl = ''
    const result = await handler(message.params || {})
    writeResponse(id, result)
  } catch (e) {
    writeError(id, e.message)
  }
}

let buffer = ''

process.stdin.setEncoding('utf8')
process.stdin.on('data', chunk => {
  buffer += chunk
  const lines = buffer.split('\n')
  buffer = lines.pop()

  for (const line of lines) {
    const trimmed = line.trim()
    if (trimmed) {
      handleMessage(trimmed).catch(e => writeError(null, e.message))
    }
  }
})

process.stdin.on('end', () => {
  // Do not force-exit here: a piped one-shot JSON-RPC request may still be
  // finishing asynchronously. Let Node exit naturally after pending work ends.
})

process.stdin.on('error', e => {
  process.stderr.write(`[hermes-bridge] stdin error: ${e.message}\n`)
})
