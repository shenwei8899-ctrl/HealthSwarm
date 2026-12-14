import { planningProfileIssues } from './planning-profile-issues.js'
import { normalizeFollowups } from './chat-followups.js'
import { newHealthRequestId } from './health-request-id.js'
export { newHealthRequestId } from './health-request-id.js'
import { request } from './request.js'
import { getSession, sessionRevision } from './session.js'
import { scopedStorage } from './storage.js'
import { readDietRecord } from './cloud-meals.js'
import { subscribeHealthEvents, HEALTH_PROGRESS_LABELS } from './health-events.js'
import { isMealPlanCandidates } from './reference-meal-plan.js'

export const HEALTH_TEXT_TASKS = Object.freeze({
  consultation: '营养咨询', blood_glucose_review: '血糖记录回顾',
  blood_lipids_review: '血脂记录回顾', blood_pressure_review: '血压记录回顾',
  diet_analysis: '已保存餐次反馈',
  meal_preview: '本餐安排',
  initial_meal_preview: '单日专属计划',
  reference_meal_preview: '日常参考餐单',
})
const uuidPattern = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i
const terminalStatuses = new Set(['completed', 'failed', 'cancelled', 'interrupted', 'rejected'])
const privateFailure = error => [401, 403, 404, 409, 410].includes(Number(error?.code))
const uncertainFailure = error => error?.code === 'NETWORK_ERROR' || Number(error?.code) >= 500
const mismatch = () => Object.assign(new Error('任务与当前成员或线程不一致，请返回重新核对'), { code: 'TASK_MISMATCH' })
const invalidResult = () => Object.assign(new Error('本次答复暂时无法读取'), { code: 'RESULT_INVALID', businessCode: 'answer_unavailable' })
const resultFailure = error => error?.code === 'RESULT_INVALID' || Number(error?.code) === 409 &&
  ['answer_unavailable', 'planner_output_invalid', 'planner_receipt_invalid'].includes(error?.businessCode)
const streamState = () => ({ streamText: '', streamMessageId: '', streamOffset: 0, streamPhase: '', streamStatus: '', queuePosition: null, cancelPhase: '', cancelError: '' })
const streamLabels = { ...HEALTH_PROGRESS_LABELS, queued: '请求已收到，正在排队',
  streaming: '正在生成回答', finalizing: '正在整理最终结果', reconnecting: '连接暂时中断，正在恢复回答',
  polling: '正在读取服务端处理结果', cancelling: '正在停止生成' }
function newerCursor(next, previous = '0-0') {
  if (!/^\d+-\d+$/.test(next || '')) return false
  const a = next.split('-'), b = previous.split('-')
  for (let i = 0; i < 2; i++) {
    if (a[i].length !== b[i].length) return a[i].length > b[i].length
    if (a[i] !== b[i]) return a[i] > b[i]
  }
  return false
}

function watchTaskNetwork(onConnected) {
  if (typeof uni !== 'undefined' && uni.onNetworkStatusChange && uni.offNetworkStatusChange) {
    const listener = event => { if (event.isConnected) onConnected() }
    uni.onNetworkStatusChange(listener)
    return () => uni.offNetworkStatusChange(listener)
  }
  if (typeof window !== 'undefined' && window.addEventListener) {
    window.addEventListener('online', onConnected)
    return () => window.removeEventListener('online', onConnected)
  }
  return () => {}
}

export function createHealthTaskFlow({ send = request, session = getSession, revision = sessionRevision,
  storage = scopedStorage, newId = newHealthRequestId, onChange = () => {},
  subscribe = subscribeHealthEvents,
  watchNetwork = watchTaskNetwork,
  schedule = (fn, ms) => setTimeout(fn, ms), cancel = handle => clearTimeout(handle),
  pollInterval = 2000, pollLimit = 15, daily = false, day = () => new Date(Date.now() + 8 * 3600000).toISOString().slice(0, 10) } = {}) {
  let indicatorSelection = null, forceNewEntry = false
  let conversationOptions = null
  let epoch = 0, readVersion = 0, timer = null, polls = 0, pendingQuery = '', storageKey = '', activeRead = null
  let streams = [], streamKey = '', streamAttempts = 0, streamEpoch = 0, cursors = {}, pendingImages = []
  let pendingImageKeys = [], pendingQuote = null, streamsSuspended = false
  let state = { memberId: '', taskType: '', title: '', loading: false, busy: false, refreshing: false, available: false, readOnly: false, finalMessageId: null,
    consentOption: null, entry: null, requestId: '', runId: '', requests: [], submitUnknown: false, status: '', result: null, recordedMeals: [], error: '', notice: '', profileIssues: [], businessCode: '', ...streamState() }
  let readFailures = 0, resultFailures = 0, pollingNotice = '', stopNetwork = null
  const emit = () => onChange({ ...state, canRetry: (!!pendingQuery || pendingImages.length > 0) && state.submitUnknown,
    pendingText:state.submitUnknown?pendingQuery:'',pendingQuote:state.submitUnknown?pendingQuote:null,pendingImages:state.submitUnknown?[...pendingImages]:[],
    entry: state.entry && { ...state.entry }, result: state.result && { ...state.result } })
  const token = () => ({ epoch, revision: revision(), accountId: session()?.accountId, householdId: session()?.householdId })
  const current = ticket => ticket.epoch === epoch && ticket.revision === revision() &&
    ticket.accountId && ticket.accountId === session()?.accountId && ticket.householdId === session()?.householdId
  function stopStreams() { streamEpoch++; const old = streams; streams = []; streamKey = ''; old.forEach(close => close?.()) }
  function clearPollingNotice() {
    if (state.notice === pollingNotice) state.notice = ''
    pollingNotice = ''
  }
  function stop() { if (timer !== null) cancel(timer); timer = null; polls = 0; readFailures = 0; streamAttempts = 0; stopNetwork?.(); stopNetwork = null; clearPollingNotice(); stopStreams() }
  function phase(value) { state.streamPhase = value; state.streamStatus = streamLabels[value] || '' }
  function clearStream() { Object.assign(state, streamState()) }
  const cancellationActive = () => ['requesting','confirming','unknown'].includes(state.cancelPhase)
  const invalidKey = () => `health-chat-invalid:${state.memberId}:${day()}`
  function invalidateThread(error = null) {
    if (daily && !conversationOptions && state.entry?.thread_id) {
      const old = storage.getStorageSync(invalidKey()) || []
      storage.setStorageSync(invalidKey(), [...new Set([...old, state.entry.thread_id])])
    }
    forgetPrivate('这段对话的资料来源已变化，请开始新咨询，重新核对当前资料。',error)
  }
  function forgetPrivate(message, error = null) {
    state.profileIssues=[];state.businessCode=''
    state.invalidatedThreadId = state.entry?.thread_id || ''
    epoch++; readVersion++; activeRead = null; state.busy = false; state.loading = false; state.refreshing = false; state.finalMessageId = null
    stop(); pendingQuery = ''; pendingQuote = null; pendingImages = []; clearPendingImages(); state.entry = null; state.requestId = ''; state.submitUnknown = false
    state.result = null; state.recordedMeals = []; state.requests = []; state.runId = ''; state.available = false; state.consentOption = null; state.status = ''; state.error = message;state.invalidated=true
    state.failureStatus = error?.code || null; state.failureCode = error?.businessCode || ''
    clearStream()
    if (storageKey) storage.setStorageSync(storageKey, null)
    emit()
  }
  function hide() {
    forceNewEntry = false
    streamsSuspended = false
    epoch++; readVersion++; activeRead = null; stop(); pendingQuery = ''; pendingQuote = null; pendingImages = []; storageKey = ''; cursors = {}
    pendingImageKeys = []; conversationOptions = null; resultFailures = 0
    state = { memberId: '', taskType: '', title: '', loading: false, busy: false, refreshing: false, available: false, readOnly: false, finalMessageId: null,
      consentOption: null, entry: null, requestId: '', runId: '', requests: [], submitUnknown: false, status: '', result: null, recordedMeals: [], error: '', notice: '', ...streamState() }
    emit()
  }
  // A covered page keeps its task and uncertain submission, but rejects late callbacks.
  function pause() {
    streamsSuspended = false
    epoch++; readVersion++; activeRead=null; stop(); if(state.cancelPhase==='requesting'){state.cancelPhase='unknown';save()} state.busy = false; state.loading = false; state.refreshing=false
    emit()
  }
  // Suspend active SSE/polling while the page is hidden without aborting an in-flight send.
  function suspendStreams() {
    streamsSuspended = true
    readVersion++; activeRead = null; stop(); state.refreshing = false
    emit()
  }
  function resumeStreams() {
    streamsSuspended = false
  }
  async function resume() {
    streamsSuspended = false
    if (!state.memberId || !state.taskType || !session()?.token) return false
    const ticket = token(), memberId = state.memberId, taskType = state.taskType
    state.loading = true; state.error = ''; emit()
    try {
      const [members, readiness] = await Promise.all([
        send({path:'/api/health/v1/members'}),
        send({path:`/api/health/v1/members/${memberId}/readiness`}),
      ])
      if (!current(ticket)) return false
      if (taskType === 'diet_analysis') {
        const source = await readDietRecord(memberId,indicatorSelection.record_id,send)
        if (!current(ticket)) return false
        if (source.id !== indicatorSelection.record_id || source.source_version !== indicatorSelection.source_version) throw mismatch()
      }
      if (!Array.isArray(members.data) || !members.data.some(row => row.id === memberId) ||
          readiness.data?.capabilities?.member_id !== memberId || !Array.isArray(readiness.data?.entries)) throw mismatch()
      const entry = readiness.data.entries.find(row => row.entry_type === taskType)
      const available = entry?.status === 'available' || (['initial_meal_preview','reference_meal_preview'].includes(taskType) && indicatorSelection && entry?.status === 'needs_input' && entry?.reason_code === 'selection_required')
      if (!available) {
        if (['consent_required','missing_scopes'].includes(entry?.reason_code)) forgetPrivate('当前授权已变化，请返回重新核对。')
        else { state.available=false; state.notice='服务状态已变化，请重新核对当前资料。'; emit() }
        return false
      }
      state.available=true; state.notice=''
      if (state.requestId && !state.submitRejected) await refresh(ticket)
      return current(ticket) && !state.invalidated && state.available && (!state.error || state.submitUnknown && (!!pendingQuery || pendingImages.length > 0))
    } catch (error) { handle(error,ticket); return false }
    finally { if (current(ticket)) { state.loading=false; emit() } }
  }
  function save() {
    try {
      storage.setStorageSync(storageKey, { memberId: state.memberId, taskType: state.taskType,
      entry: state.entry, requestId: state.submitRejected ? '' : state.requestId, requests: state.requests, cursors, cancelPhase: state.cancelPhase, cancelRequestId: state.requestId, submitUnknown: state.submitUnknown,
      // 图片分片各自低于小程序单键上限，任务回执只保存当前账号下的引用。
      pendingQuery: state.submitUnknown ? pendingQuery : '', pendingQuote:state.submitUnknown?pendingQuote:null, pendingImageKeys: state.submitUnknown ? pendingImageKeys : [] })
      if (!state.submitUnknown) clearPendingImages()
      return true
    } catch {
      state.error = '本地缓存写入失败，请释放空间后重试；已发送的请求请先核对结果。'
      return false
    }
  }
  function clearPendingImages() {
    pendingImageKeys.forEach(key => { try { storage.setStorageSync(key, null) } catch {} })
    pendingImageKeys = []
  }
  function cachePendingImages(images, id) {
    const keys = []
    try {
      const image = images[0] || ''
      for (let offset = 0; offset < image.length; offset += 256 * 1024) {
        const key = 'health-task-image:' + id + ':' + keys.length
        keys.push(key); storage.setStorageSync(key, image.slice(offset, offset + 256 * 1024))
      }
      return keys
    } catch (error) {
      keys.forEach(key => { try { storage.setStorageSync(key, null) } catch {} })
      throw error
    }
  }
  function handle(error, ticket) {
    const identity = session()
    if (Number(error?.code) === 401 && ticket.epoch === epoch && !identity?.token &&
      (!identity || (ticket.accountId === identity.accountId && ticket.householdId === identity.householdId))) {
      forgetPrivate('登录已过期，请重新登录后核对任务。',error); return
    }
    if (!current(ticket)) return
    state.businessCode=error?.businessCode||''
    state.profileIssues=state.businessCode==='profile_incomplete'?planningProfileIssues(error.profileIssues):[]
    if (privateFailure(error) || error?.code === 'TASK_MISMATCH' || error?.code === 'SESSION_CHANGED') {
      if ([409, 410].includes(Number(error?.code))) invalidateThread(error)
      else forgetPrivate('当前任务或成员已不可读取，请返回核对身份、授权和资料来源。',error)
    } else { state.error = error?.message || '服务暂不可用，请手动重试'; emit() }
  }
  /** 仅结束本条消息的展示，保留已核对的会话和请求归属。 */
  function failRequest(error, code = 'request_rejected') {
    stop(); clearStream(); state.result = { type: 'error', code, retryable: false }
    state.status = 'failed'; state.submitUnknown = false; state.readUnavailable = false
    state.finalMessageId = null; state.recordedMeals = []; pendingQuery = ''; pendingQuote = null; pendingImages = []
    state.failureStatus = error?.code || null; state.failureCode = error?.businessCode || code
    state.error = ''; state.requests = state.requests.map(row => row.request_id === state.requestId ? { ...row, status: 'failed' } : row)
    save(); emit()
  }
  /** 独立复核原会话访问权，区分请求拒绝与会话失效。 */
  async function verifyThreadAccess(entry) {
    const { data } = await send({ path: `/api/chat/thread/${entry.thread_id}/history` })
    if (data?.thread?.id !== entry.thread_id || data.thread.agent_id !== entry.agent_slug || !Array.isArray(data.history)) throw mismatch()
  }
  /** 通过成员咨询目录重新核对指定线程，避免本地指针成为身份依据。 */
  async function restoreConsultation(memberId, threadId, ticket) {
    if (!uuidPattern.test(threadId || '')) throw mismatch()
    let offset = 0
    while (current(ticket)) {
      const { data } = await send({ path: `/api/health/v1/members/${memberId}/consultations?limit=20&offset=${offset}` })
      if (!current(ticket)) return null
      if (!Array.isArray(data?.items) || typeof data.has_more !== 'boolean') throw mismatch()
      const row = data.items.find(item => item?.thread_id === threadId)
      if (row) {
        if (row.member_id !== memberId || row.agent_slug !== 'health-consultation' ||
          (row.business_date !== null && !/^\d{4}-\d{2}-\d{2}$/.test(row.business_date || ''))) throw mismatch()
        return { thread_id: threadId, agent_slug: row.agent_slug, business_date: row.business_date }
      }
      if (!data.has_more) throw mismatch()
      if (!data.items.length || !Number.isInteger(data.next_offset) || data.next_offset <= offset) throw mismatch()
      offset = data.next_offset
    }
    return null
  }
  /** 排队请求尚未创建 Run，恢复时从真实线程队列读取后再核对健康任务。 */
  async function restoreQueuedRequests(ticket) {
    const threadId = state.entry.thread_id
    const { data } = await send({ path: `/api/agent/thread/${threadId}/requests?agent_slug=health-consultation` })
    if (!current(ticket)) return
    if (!Array.isArray(data?.requests) || data.requests.some(row => !uuidPattern.test(row?.request_id || '') ||
      row.thread_id !== threadId || row.agent_slug !== 'health-consultation' || row.status !== 'queued')) throw mismatch()
    const existing = new Set(state.requests.map(row => row.request_id))
    state.requests = [...state.requests, ...data.requests.filter(row => !existing.has(row.request_id))
      .map(row => ({ request_id: row.request_id, status: row.status }))].slice(-50)
    if (data.requests.length && (!state.requestId || terminalStatuses.has(state.status))) {
      stop(); readVersion++; clearStream(); state.requestId = data.requests[0].request_id; state.runId = ''; state.finalMessageId = null; state.result = null
      await refresh(ticket)
    }
    if (current(ticket)) save()
  }
  async function open(memberId, taskType, selection = null, options = {}) {
    // WeChat's second async compilation hoists block locals after minification.
    // Function-scoped bindings prevent those locals from shadowing task metadata.
    var fresh = options?.fresh === true
    hide()
    forceNewEntry = fresh
    indicatorSelection = selection
    if (!uuidPattern.test(memberId || '') || !Object.prototype.hasOwnProperty.call(HEALTH_TEXT_TASKS, taskType)) {
      state.error = '健康任务参数无效，请返回重新选择'; emit(); return
    }
    if ((options?.conversationId !== undefined && (typeof options.conversationId !== 'string' || !uuidPattern.test(options.conversationId))) ||
      (options?.threadId !== undefined && (typeof options.threadId !== 'string' || !uuidPattern.test(options.threadId) || taskType !== 'consultation' || !options.conversationId))) {
      state.error = '对话参数无效，请返回重新选择'; emit(); return
    }
    if (options?.rootThreadId !== undefined && (!uuidPattern.test(options.rootThreadId || '') || taskType !== 'reference_meal_preview' || !options.conversationId)) {
      state.error = '主对话参数无效，请返回重新选择'; emit(); return
    }
    if (options?.conversationId) conversationOptions = { conversationId: options.conversationId, ...(options.threadId ? { threadId: options.threadId } : {}), ...(options.rootThreadId ? { rootThreadId: options.rootThreadId } : {}) }
    state.memberId = memberId; state.taskType = taskType; state.title = HEALTH_TEXT_TASKS[taskType]
    if (taskType === 'diet_analysis' && (!uuidPattern.test(selection?.record_id || '') || !Number.isInteger(selection?.source_version) || selection.source_version < 1)) {
      state.error = '请从已保存餐次进入反馈。'; emit(); return
    }
    var legacyStorageKey = `health-task:${memberId}:${taskType}${selection ? ':' + JSON.stringify(selection) : ''}${daily ? ':' + day() : ''}`
    storageKey = conversationOptions
      ? `health-conversation:${conversationOptions.conversationId}:${memberId}:${taskType}${selection ? ':' + JSON.stringify(selection) : ''}`
      : legacyStorageKey
    if (!session()?.token) { state.error = '请先登录后再读取健康任务'; emit(); return }
    var ticket = token(); state.loading = true; emit()
    try {
      var [members, readiness] = await Promise.all([
        send({ path: '/api/health/v1/members' }),
        send({ path: `/api/health/v1/members/${memberId}/readiness` }),
      ])
      if (!current(ticket)) return
      if (taskType === 'diet_analysis') {
        var source = await readDietRecord(memberId,selection.record_id,send)
        if (!current(ticket)) return
        if (source.id !== selection.record_id || source.source_version !== selection.source_version) throw mismatch()
      }
      if (!Array.isArray(members.data) || !members.data.some(row => row.id === memberId) ||
        readiness.data?.capabilities?.member_id !== memberId || !Array.isArray(readiness.data?.entries)) throw mismatch()
      var entry = readiness.data.entries.find(row => row.entry_type === taskType)
      state.available = entry?.status === 'available' || (['initial_meal_preview','reference_meal_preview'].includes(taskType) && selection && entry?.status === 'needs_input' && entry?.reason_code === 'selection_required')
      if (!state.available) state.notice = ({budget_price_unavailable:'营养咨询计费配置尚未就绪，请联系管理员。',budget_exceeded:'本月健康 AI 可用额度不足或待核账，请稍后再试。',consent_required:taskType === 'consultation' ? '咨询服务状态异常，请重新连接后再试。' : '请先核对本次数据处理说明，并明确选择是否同意。',missing_scopes:'该成员尚未授权此项健康服务，请核查成员授权。',configuration_unavailable:'此项服务尚未配置，资料仍可查看和修改。',dependency_not_ready:'此项服务所需的运行服务或专业资料尚未就绪。',agent_unavailable:'营养助手尚未就绪，请稍后再试。',skill_unavailable:'营养助手资料尚未就绪。'})[entry?.configuration_reason_code||entry?.reason_code] || '请打开该成员的家庭档案核对资料与授权。'
      if (entry?.reason_code === 'consent_required' && taskType === 'reference_meal_preview') {
        state.notice = '参考配餐服务状态异常，请重新读取后再试。'
      } else if (entry?.reason_code === 'consent_required' && taskType !== 'consultation') {
        var policy = (await send({ path: '/api/health/v1/configuration' })).data
        if (!current(ticket)) return
        var purpose = taskType === 'diet_analysis' ? 'diet_analysis' : ['meal_preview','initial_meal_preview'].includes(taskType) ? 'meal_plan' : 'consultation'
        var configured = policy?.[purpose]
        if (configured?.available === true && typeof configured.processor === 'string' &&
          configured.processor && typeof policy.policy_version === 'string' && policy.policy_version) {
          state.consentOption = { processor: configured.processor, policyVersion: policy.policy_version, ...(purpose !== 'consultation' ? {purpose} : {}) }
          state.notice = '请先核对当前咨询处理方和政策版本，再明确选择是否同意。'
        }
      }
      var cached = storage.getStorageSync(storageKey)
      var saved = fresh && !cached?.entry?.pending && !cached?.submitUnknown ? null : cached
      if (!saved && saved !== null && conversationOptions?.threadId) {
        var legacy = storage.getStorageSync(legacyStorageKey)
        if (legacy?.memberId === memberId && legacy.taskType === taskType && legacy.entry?.thread_id === conversationOptions.threadId) saved = legacy
      }
      var sameSavedTask = saved?.memberId === memberId && saved?.taskType === taskType
      var verifiedEntry = null
      if (conversationOptions && taskType === 'consultation') {
        var threadId = conversationOptions.threadId || (sameSavedTask ? saved.entry?.thread_id : '')
        if (threadId) verifiedEntry = await restoreConsultation(memberId, threadId, ticket)
        if (!current(ticket)) return
      }
      if (sameSavedTask && saved.entry?.thread_id && saved.entry?.agent_slug &&
        (!conversationOptions || taskType !== 'consultation' || verifiedEntry?.thread_id === saved.entry.thread_id)) {
        state.entry = verifiedEntry || saved.entry; state.requestId = saved.requestId || ''
        state.requests = Array.isArray(saved.requests) ? saved.requests.filter(row => uuidPattern.test(row.request_id)).slice(-50) : []
        state.submitUnknown = saved.submitUnknown === true
        state.cancelPhase = saved.cancelRequestId === state.requestId && ['requesting','confirming','unknown'].includes(saved.cancelPhase) ? 'unknown' : ''
        // Reopening a chat has no in-memory answer prefix. Replay public
        // chunks from the start so already-generated text appears immediately.
        var replayAnswer = conversationOptions && !state.submitUnknown
        cursors = !replayAnswer && saved.cursors && typeof saved.cursors === 'object' ? Object.fromEntries(Object.entries(saved.cursors).filter(([id, value]) => uuidPattern.test(id) && /^\d+-\d+$/.test(value))) : {}
        pendingQuote = state.submitUnknown && saved.pendingQuote || null
        pendingQuery = state.submitUnknown && typeof saved.pendingQuery === 'string' && saved.pendingQuery.length <= 4000 ? saved.pendingQuery : ''
        pendingImages = state.submitUnknown && Array.isArray(saved.pendingImages) ? saved.pendingImages.filter(validImage).slice(0, 1) : []
        pendingImageKeys = state.submitUnknown && Array.isArray(saved.pendingImageKeys)
          ? saved.pendingImageKeys.filter((key, index) => key === 'health-task-image:' + state.requestId + ':' + index).slice(0, 12) : []
        if (pendingImageKeys.length) {
          const parts = pendingImageKeys.map(key => storage.getStorageSync(key))
          const image = parts.every(part => typeof part === 'string' && part.length <= 256 * 1024) ? parts.join('') : ''
          pendingImages = validImage(image) ? [image] : []
          if (!pendingImages.length) pendingQuery = ''
        }
        if (state.requestId) await refresh(ticket)
        if (!current(ticket)) return
      } else if (verifiedEntry) {
        state.entry = verifiedEntry
        save()
      } else if (sameSavedTask && saved?.entry?.client_request_id && saved.entry?.pending === true) {
        state.entry = saved.entry
        state.notice = '上次创建线程的结果未确认，可用原请求键重试。'
      }
      if (verifiedEntry) {
        state.readOnly = !!verifiedEntry.business_date && verifiedEntry.business_date < day()
        if (state.readOnly) state.notice = '这是往日咨询记录，可查看历史；请新建对话继续咨询。'
        try { await restoreQueuedRequests(ticket) }
        catch (error) { if (current(ticket)) state.available = false; throw error }
        if (!current(ticket)) return
      }
      if (!fresh && daily && !conversationOptions && taskType === 'consultation' && state.available && !state.entry?.thread_id && !state.entry?.pending) {
        var { data } = await send({ path: `/api/health/v1/members/${memberId}/daily-conversations` })
        if (!current(ticket)) return
        var today = data.days?.find(row => row.date === day())
        if (today && uuidPattern.test(today.thread_id) && !(storage.getStorageSync(invalidKey()) || []).includes(today.thread_id)) {
          state.entry = { thread_id: today.thread_id, agent_slug: 'health-consultation', business_date: day() }
          save()
        }
      }
      emit()
    } catch (error) { handle(error, ticket) }
    finally { if (current(ticket)) { state.loading = false; emit() } }
  }
  async function acceptConsent(accepted) {
    if (accepted !== true || !state.consentOption || state.busy || state.loading) return
    const ticket = token(), { memberId, taskType, consentOption } = state, options = conversationOptions
    state.busy = true; state.error = ''; emit()
    try {
      const { data } = await send({ path: `/api/health/v1/members/${memberId}/processing-consents`, method: 'POST',
        data: { purpose: consentOption.purpose || 'consultation', accepted: true, processor: consentOption.processor,
          policy_version: consentOption.policyVersion } })
      if (!current(ticket)) return
      if (data?.accepted !== true) throw mismatch()
      await open(memberId, taskType, indicatorSelection, options || {})
    } catch (error) { handle(error, ticket) }
    finally { if (current(ticket)) { state.busy = false; emit() } }
  }
  async function createEntry() {
    state.profileIssues=[];state.businessCode=''
    if (!state.available || state.busy || state.loading || state.entry?.thread_id) return
    const ticket = token(), id = state.memberId, type = state.taskType
    const clientId = state.entry?.client_request_id || newId()
    if (!uuidPattern.test(clientId)) throw new Error('无法生成有效请求标识')
    const rootThreadId = state.entry?.pending ? state.entry.root_thread_id : conversationOptions?.rootThreadId
    state.entry = { client_request_id: clientId, pending: true, ...(rootThreadId ? { root_thread_id: rootThreadId } : {}), ...(forceNewEntry || state.entry?.fresh ? { fresh: true } : {}) }; state.busy = true; state.error = ''; save(); emit()
    try {
      const independentConsultation = !!conversationOptions && type === 'consultation'
      const useDaily = !forceNewEntry && !state.entry.fresh && daily && !conversationOptions && type === 'consultation' && !(storage.getStorageSync(invalidKey()) || []).length
      const response = useDaily
        ? await send({ path: `/api/health/v1/members/${id}/daily-consultations`, method: 'POST' })
        : independentConsultation
        ? await send({ path: `/api/health/v1/members/${id}/consultations`, method: 'POST',
          headers: { 'Idempotency-Key': clientId }, data: { client_request_id: clientId } })
        : type === 'diet_analysis'
        ? await send({ path: `/api/health/v1/diet-logs/${indicatorSelection.record_id}/feedback-conversation`, method: 'POST',
          data: { client_request_id: clientId, source_version: indicatorSelection.source_version } })
        : await send({ path: `/api/health/v1/members/${id}/task-entries`, method: 'POST',
          headers: { 'Idempotency-Key': clientId }, data: { task_type: type, client_request_id: clientId, ...(indicatorSelection ? { selection: indicatorSelection } : {}), ...(rootThreadId ? {root_thread_id:rootThreadId} : {}) } })
      if (!current(ticket)) return
      let row = response.data
      if (useDaily) {
        if (row.member_id !== id || row.agent_slug !== 'health-consultation' || row.business_date !== day()) throw mismatch()
        row = { ...row, task_type: type, client_request_id: clientId, entry_status: 'ready', request_submit_url: '/api/agent/runs' }
      }
      if (independentConsultation) {
        if (row?.member_id !== id || row.agent_slug !== 'health-consultation' ||
          row.business_date !== null || row.feedback_selection !== null || !uuidPattern.test(row.thread_id || '')) throw mismatch()
        row = { ...row, task_type: type, client_request_id: clientId, entry_status: 'ready', request_submit_url: '/api/agent/runs' }
      }
      if (type === 'diet_analysis') {
        if (row.member_id !== id || row.agent_slug !== 'health-diet-analyst' ||
          row.feedback_selection?.record_id !== indicatorSelection.record_id || row.feedback_selection?.source_version !== indicatorSelection.source_version) throw mismatch()
        row = { ...row, task_type: type, client_request_id: clientId, entry_status: 'ready', request_submit_url: '/api/agent/runs' }
      }
      if (row?.member_id !== id || row?.task_type !== type || row?.client_request_id !== clientId) throw mismatch()
      if (row.entry_status !== 'ready') {
        state.entry = null; state.available = false; state.notice = row.entry_status === 'needs_input'
          ? '请先完成服务端要求的选择，再重新进入。' : '服务端依赖尚未就绪，请稍后重新读取。'
      } else {
        if (!uuidPattern.test(row.thread_id) || !row.agent_slug || row.request_submit_url !== '/api/agent/runs') throw mismatch()
        state.entry = { client_request_id: clientId, thread_id: row.thread_id, agent_slug: row.agent_slug }
        state.notice = ''
      }
      save(); emit()
    } catch (error) {
      if (current(ticket)) {
        if (!uncertainFailure(error)) { state.entry = null; save() }
        handle(error, ticket)
      }
    } finally { if (current(ticket)) { state.busy = false; emit() } }
  }
  function validImage(value) { return typeof value === 'string' && value.length <= 3 * 1024 * 1024 && /^data:image\/(jpeg|png|webp);base64,[A-Za-z0-9+/=]+$/.test(value) }
  async function submit(query, retry = false, images = [], quote = null) {
    if (conversationOptions && state.entry?.business_date && state.entry.business_date < day()) {
      state.readOnly = true; state.notice = '这是往日咨询记录，可查看历史；请新建对话继续咨询。'; emit()
    }
    if (state.readOnly || !state.available || !state.entry?.thread_id || state.busy || state.loading || state.readUnavailable || state.status === 'recovering') return
    if (state.submitUnknown && !retry) return
    const text = retry ? pendingQuery : String(query || '').trim()
    const selectedImages = retry ? pendingImages : images
    const selectedQuote = retry ? pendingQuote : quote
    if ((!text && !selectedImages.length) || text.length > 4000 || selectedImages.length > 1 || !selectedImages.every(validImage) || (retry && !state.submitUnknown)) return
    const ticket = token()
    if (!retry) {
      const previous = { ...state }, previousQuery = pendingQuery, previousQuote = pendingQuote, previousImages = pendingImages, previousKeys = pendingImageKeys
      const id = newId()
      try { pendingImageKeys = cachePendingImages(selectedImages, id) }
      catch { state.error = '照片缓存失败，请释放本地空间后重新发送；本次尚未提交。'; emit(); return false }
      stop(); readVersion++; state.requestId = id; state.runId = ''; state.finalMessageId = null; pendingQuery = text; pendingQuote = selectedQuote && JSON.parse(JSON.stringify(selectedQuote)); pendingImages = [...selectedImages]
      resultFailures = 0; state.readUnavailable = false; state.submitRejected = false; clearStream(); phase('queued')
      state.requests = [...state.requests, { request_id: state.requestId, status: '提交中' }].slice(-50)
      state.submitUnknown = true; state.status = '提交中'; state.result = null; state.recordedMeals = []
      if (!save()) {
        clearPendingImages(); pendingImageKeys = previousKeys; pendingQuery = previousQuery; pendingQuote = previousQuote; pendingImages = previousImages
        state = { ...previous, error: '本地缓存写入失败，请释放空间后重试；本次尚未提交。' }; emit(); return false
      }
    }
    state.busy = true; state.error = ''; emit()
    try {
      const response = await send({ path: '/api/agent/runs', method: 'POST',
        data: { agent_slug: state.entry.agent_slug, thread_id: state.entry.thread_id,
          query: text, meta: { request_id: state.requestId, ...(selectedQuote?{reply_quote:selectedQuote}:{}) }, ...(selectedImages.length ? { image_content: selectedImages } : {}) } })
      if (!current(ticket)) return
      if (response.data?.request_id !== state.requestId || response.data?.thread_id !== state.entry.thread_id) throw mismatch()
      state.submitUnknown = false; state.status = 'queued'; pendingQuery = ''; pendingQuote = null; pendingImages = []; save()
      if (!streamsSuspended) await refresh(ticket)
      else emit()
      return true
    } catch (error) {
      if(current(ticket)&&error.noticeRejected===true){
        state.submitRejected=true;failRequest(error,'service_notice_required');state.error=error.message;emit();return false
      }
      if (current(ticket)) {
        // 旧版提交接口只返回冲突文案，先独立确认原会话再处理本条拒绝。
        const verifyConflict = Number(error?.code) === 409 &&
          (!error.businessCode || error.businessCode === 'daily_plan_version_changed')
        if (Number(error?.code) === 404 || verifyConflict) {
          try {
            await verifyThreadAccess(state.entry)
            if (!current(ticket)) return false
            state.submitRejected = true; failRequest(error, error.businessCode || 'request_rejected'); return false
          } catch (accessError) {
            if (!current(ticket)) return false
            error = accessError
          }
        }
        if (!uncertainFailure(error) && !privateFailure(error) && !['TASK_MISMATCH','SESSION_CHANGED'].includes(error?.code)) {
          state.submitRejected = true
          failRequest(error, error?.businessCode || 'request_rejected')
        } else handle(error, ticket)
        // A lost submission response is resolved by GET with the original key, never another automatic POST.
        if (uncertainFailure(error) && state.requestId && state.submitUnknown) {
          state.error = '提交结果尚未确认，正在自动核对；也可以点击输入框旁的“核对”，或点开消息旁的待确认标记查看恢复操作。'
          readFailures++; startPolling(ticket)
        }
      }
      return false
    } finally { if (current(ticket)) { state.busy = false; emit() } }
  }
  function refresh(givenTicket) {
    const ticket = givenTicket || token(), id = state.requestId
    if (!id || state.submitRejected || !current(ticket)) return Promise.resolve()
    if (activeRead?.id === id && current(activeRead.ticket)) return activeRead.promise
    if (!givenTicket && (state.streamPhase === 'paused' || streamAttempts >= 5)) {
      polls = 0; streamAttempts = 0; stopStreams()
      if (!state.readOnly) state.notice = ''
    }
    const pending = { id, ticket, promise: null }
    activeRead = pending; state.refreshing = true; state.error = ''; emit()
    pending.promise = readTask(ticket).finally(() => {
      if (activeRead !== pending) return
      activeRead = null
      if (current(ticket) && state.requestId === id) { state.refreshing = false; emit() }
    })
    return pending.promise
  }
  async function readTask(givenTicket) {
    if (!state.requestId || !current(givenTicket)) return
    const expectedId = state.requestId, expectedEntry = state.entry, read = ++readVersion
    try {
      const { data } = await send({ path: `/api/health/v1/tasks/${encodeURIComponent(expectedId)}` })
      if (!current(givenTicket) || read !== readVersion || expectedId !== state.requestId) return
      if (data?.request_id !== expectedId || data?.member_id !== state.memberId ||
        data?.task_type !== state.taskType || data?.thread_id !== expectedEntry?.thread_id ||
        data?.agent_slug !== expectedEntry?.agent_slug) throw mismatch()
      state.submitUnknown = false; pendingQuery = ''; pendingQuote = null; pendingImages = []; state.status = data.execution_status === 'not_dispatched'
        ? data.request_status : data.execution_status
      state.runId = data.run_id || ''
      state.recordedMeals = Array.isArray(data.recorded_meals) ? data.recorded_meals : []
      state.finalMessageId = data.execution_status === 'completed' && Number.isSafeInteger(data.final_message_id) && data.final_message_id > 0 ? data.final_message_id : null
      if (state.status === 'cancel_requested') state.cancelPhase = 'confirming'
      else if (state.cancelPhase === 'unknown' && ['queued','dispatched','pending','running'].includes(state.status)) {
        state.cancelPhase = 'error'
        state.cancelError = '任务仍在处理，尚未确认停止，可以重试停止。'
      }
      if (!cancellationActive()) {
        if (['queued', 'pending'].includes(state.status)) phase('queued')
        else if (streamAttempts >= 5 && !streamKey) phase('polling')
        // Task reads do not report presentation phases. Keep the most recent
        // stream/recovery feedback until a real event advances it.
        else if (!['validating', 'finalizing', 'reconnecting', 'polling', 'paused'].includes(state.streamPhase) &&
            !Object.hasOwn(HEALTH_PROGRESS_LABELS, state.streamPhase)) phase(state.streamText ? 'streaming' : 'running')
      }
      if (cancellationActive()) phase('cancelling')
      const known = state.requests.some(row => row.request_id === expectedId)
      state.requests = known ? state.requests.map(row => row.request_id === expectedId ? { ...row, status: state.status } : row) : [...state.requests, { request_id: expectedId, status: state.status }]
      if (data.result?.result_type === 'error') state.result = { type: 'error', code: data.result.code, ...(typeof data.result.message === 'string' ? {message:data.result.message} : {}), retryable: data.result.retryable === true }
      else if (data.execution_status === 'completed') {
        if (data.result?.result_type === 'general_education_answer' && data.result.scope === 'general_education' &&
          typeof data.result.answer === 'string' && Array.isArray(data.result.citations)) {
          state.result = { type: 'answer', text: data.result.answer, followups:normalizeFollowups(data.result.followups),
            purchaseOffers: Array.isArray(data.result.purchase_offers) ? data.result.purchase_offers : [],
            recordedMeals: state.recordedMeals,
            citations: data.result.source_titles?.length ? data.result.source_titles : data.result.citations.map(item => item.title).filter(Boolean) }
        } else if (data.result?.result_type === 'meal_plan_candidates' ||
            data.result?.data?.status === 'reference_candidates' || data.result?.data?.scope === 'cooking_reference') {
          const candidate = data.result.data
          if (data.result.result_type !== 'meal_plan_candidates' || data.result.validation !== 'current_business_sources' ||
              !isMealPlanCandidates(candidate)) throw invalidResult()
          if (indicatorSelection?.family_id && candidate.selection.family_id !== indicatorSelection.family_id ||
              indicatorSelection?.plan_date && candidate.plan_date !== indicatorSelection.plan_date ||
              indicatorSelection?.participant_ids && (candidate.selection.participant_ids.length !== indicatorSelection.participant_ids.length ||
                candidate.selection.participant_ids.some(id => !indicatorSelection.participant_ids.includes(id))) ||
              indicatorSelection?.meal_types && (candidate.meals.length !== indicatorSelection.meal_types.length ||
                candidate.meals.some(meal => !indicatorSelection.meal_types.includes(meal.meal_type)))) throw mismatch()
          state.recordedMeals = []
          state.result = { type: 'business', kind: 'meal_plan_candidates', data: candidate }
        } else if (data.result?.result_type === 'meal_feedback' && data.result.data) {
          const receipt = data.result.data
          if (receipt.status !== 'saved' || receipt.feedback?.status !== 'active' ||
            receipt.feedback?.diet_log_id !== indicatorSelection?.record_id ||
            receipt.records?.length !== 1 || receipt.records[0].record_id !== indicatorSelection?.record_id ||
            receipt.records[0].source_version !== indicatorSelection?.source_version ||
            typeof receipt.feedback.details?.comment !== 'string') throw mismatch()
          state.result = { type: 'answer', text: `这餐反馈已保存（v${receipt.feedback.version}）：${receipt.feedback.details.comment}`, citations: [] }
        } else if (data.result?.result_type === 'needs_input' && Array.isArray(data.result.questions)) {
          state.result = { type: 'needs_input', questions: data.result.questions }
        } else if (['meal_plan_preview', 'diet_analysis', 'quality_check', 'ingredient_requirements'].includes(data.result?.result_type) && data.result.validation === 'current_business_sources' && data.result.data) {
          state.result = { type: 'business', kind: data.result.result_type, data: data.result.data }
        } else throw invalidResult()
      }
      readFailures = 0; resultFailures = 0; state.readUnavailable = false
      const terminal = terminalStatuses.has(data.execution_status) || ['cancelled', 'rejected', 'failed'].includes(data.request_status)
      if (terminal) {
        // 增量只用于当前生成预览；完成内容与失败状态始终由业务结果决定。
        clearStream(); state.streamPhase = state.status
        if (!state.readOnly) state.notice = ''
      }
      save(); emit()
      if (!terminal) {
        startPolling(givenTicket)
        if (state.streamPhase !== 'paused') startStreams(givenTicket)
      }
      else stop()
    } catch (error) {
      if (!current(givenTicket) || read !== readVersion) return
      if (resultFailure(error)) {
        state.result = null; state.finalMessageId = null; state.recordedMeals = []; clearStream(); stopStreams()
        if (++resultFailures >= 3) { failRequest(error, error.businessCode || 'answer_unavailable'); return }
        state.status = 'recovering'; state.error = ''; phase('reconnecting'); emit(); startPolling(givenTicket)
      } else if (Number(error?.code) === 404 && !state.submitUnknown) {
        // Task 的 404 也可能隐藏权限撤销；先独立复核原会话，不能直接吞掉它。
        state.result = null; state.recordedMeals = []; state.finalMessageId = null; clearStream(); stopStreams()
        try {
          await verifyThreadAccess(expectedEntry)
          if (!current(givenTicket) || read !== readVersion || expectedId !== state.requestId) return
        } catch (accessError) {
          if (!current(givenTicket) || read !== readVersion) return
          handle(accessError, givenTicket)
          if (!current(givenTicket) || !uncertainFailure(accessError)) return
        }
        readFailures++; state.readUnavailable = readFailures >= 3
        state.status = 'recovering'; state.error = ''; phase('reconnecting'); emit(); startPolling(givenTicket)
      } else if (state.submitUnknown && Number(error?.code) === 404) {
        state.error = pendingQuery
          ? '提交结果尚未确认，正在自动核对；也可以点击输入框旁的“核对”，或点开消息旁的待确认标记查看恢复操作。'
          : '提交结果尚未确认，正在自动核对，请勿重复提问。'
        readFailures++; startPolling(givenTicket)
        emit()
      } else {
        handle(error, givenTicket)
        if (current(givenTicket) && uncertainFailure(error) && !terminalStatuses.has(state.status)) {
          readFailures++; state.error = '暂时无法获取回复，正在自动重试。'; phase('reconnecting'); emit(); startPolling(givenTicket)
        }
      }
    }
  }
  function startPolling(ticket) {
    if (streamsSuspended || timer !== null || !current(ticket)) return
    const id = state.requestId
    if (!id || terminalStatuses.has(state.status)) return
    if (!stopNetwork) stopNetwork = watchNetwork(() => {
      if (!current(ticket) || id !== state.requestId || terminalStatuses.has(state.status)) return
      if (timer !== null) cancel(timer)
      timer = null; polls = 0; readFailures = 0
      void refresh(ticket)
    })
    // 成功处理中任务保持及时回读；指数退避只用于网络或服务端读取失败。
    const delay = readFailures
      ? Math.min(30000, pollInterval * 2 ** Math.min(readFailures, 4))
      : polls >= pollLimit ? Math.max(pollInterval, 5000) : pollInterval
    if (polls >= pollLimit && !state.notice) {
      pollingNotice = '回复用时较长，仍在自动获取结果；你也可以点击停止。'
      state.notice = pollingNotice
      emit()
    }
    timer = schedule(() => {
      if (!current(ticket) || id !== state.requestId) return
      timer = null; polls++; void refresh(ticket)
    }, delay)
  }
  function startStreams(ticket) {
    if (streamsSuspended) return
    const id = state.requestId, runId = state.runId, key = `${id}:${runId}`
    if (streamKey === key || streamAttempts >= 5 || cancellationActive()) return
    stopStreams(); streamKey = key; streamAttempts++
    const generation = streamEpoch
    const active = () => current(ticket) && generation === streamEpoch && id === state.requestId && runId === state.runId
    const options = { requestId: id, onEvent(event) {
      if (!active() || (event.requestId && event.requestId !== id) || (event.runId && runId && event.runId !== runId) ||
        (event.threadId && event.threadId !== state.entry?.thread_id)) return
      if (event.id && runId) {
        if (!newerCursor(event.id, cursors[runId])) return
        cursors[runId] = event.id; save()
      }
      if (Number.isInteger(event.queuePosition)) { state.queuePosition = event.queuePosition; phase('queued'); emit() }
      if (Object.hasOwn(HEALTH_PROGRESS_LABELS, event.phase) &&
          !(event.phase === 'running' && Object.hasOwn(HEALTH_PROGRESS_LABELS, state.streamPhase) && state.streamPhase !== 'running')) {
        phase(event.phase); emit()
      }
      if (event.phase === 'streaming' && typeof event.content === 'string' && event.content &&
        event.requestId === id && event.runId === runId && event.threadId === state.entry?.thread_id && event.id &&
        Number.isInteger(event.offset) && event.offset >= 0 && typeof event.messageId === 'string' && event.messageId) {
        if (event.messageId !== state.streamMessageId && event.offset === 0) {
          state.streamMessageId = event.messageId; state.streamText = ''; state.streamOffset = 0
        }
        if (event.messageId !== state.streamMessageId || event.offset > state.streamOffset) {
          // 游标仍在而页面未保留正文，或分帧缺失：从头重放公开增量，避免展示残缺拼接。
          cursors[runId] = '0-0'; state.streamText = ''; state.streamMessageId = ''; state.streamOffset = 0; save()
          stopStreams(); phase('reconnecting'); emit(); return
        }
        if (event.offset < state.streamOffset) return
        if (state.streamText.length + event.content.length <= 200000) {
          state.streamText += event.content
          // 服务端 Python len 按 Unicode 码点计数，emoji 不能按 JS UTF-16 长度计算。
          state.streamOffset += Array.from(event.content).length
          streamAttempts = 0; polls = 0; clearPollingNotice(); phase('streaming'); emit()
        }
      }
      if (event.type === 'end') { phase('finalizing'); emit() }
      if (['cancelled', 'failed', 'rejected', 'error'].includes(event.type)) {
        state.streamText = ''; state.streamMessageId = ''; state.streamOffset = 0
        if (runId) cursors[runId] = '0-0'
        stopStreams(); phase('finalizing'); save(); emit()
      }
      if (['run_created', 'end', 'cancelled', 'failed', 'rejected', 'error'].includes(event.type)) void refresh(ticket)
    }, onEnd() {
      if (!active()) return
      stopStreams()
      if (!['finalizing', 'cancelling'].includes(state.streamPhase)) { phase(streamAttempts >= 5 ? 'polling' : 'reconnecting'); emit() }
    }, onError(error) {
      if (!active()) return
      if (Number(error?.code) === 404) {
        stopStreams(); phase('reconnecting'); emit(); void refresh(ticket)
      } else if ([401, 403, 409, 410].includes(Number(error?.code))) { readVersion++; forgetPrivate('当前授权或来源已变化，请返回重新核对。',error) }
      else { stopStreams(); phase(streamAttempts >= 5 ? 'polling' : 'reconnecting'); emit() }
    } }
    streams.push(subscribe({ ...options, runId: runId || undefined, cursor: cursors[runId] || '0-0' }))
  }
  async function selectRequest(id) {
    if (state.busy || state.loading || state.submitUnknown || !state.requests.some(row => row.request_id === id)) return
    stop(); readVersion++; clearStream(); state.submitRejected = false; state.requestId = id; state.runId = ''; state.finalMessageId = null; state.result = null; state.recordedMeals = []; state.status = ''; save()
    await refresh()
  }
  async function restoreRequest(id, { preferActive = false } = {}) {
    if (!uuidPattern.test(id || '') || !state.entry?.thread_id || state.busy || state.loading || state.submitUnknown) return
    if (state.requestId && (!preferActive || state.status !== 'queued' || state.requestId === id)) return
    stop(); readVersion++; clearStream(); state.requestId = id; state.runId = ''; state.finalMessageId = null; state.result = null; state.recordedMeals = []; state.status = ''
    save(); await refresh()
  }
  async function restoreReferenceRequest(threadId,id) {
    if(state.taskType!=='reference_meal_preview'||!state.available||state.busy||state.loading||
       !uuidPattern.test(threadId||'')||!uuidPattern.test(id||''))return false
    stop();readVersion++;state.entry={thread_id:threadId,agent_slug:'health-meal-planner'}
    state.requestId=id;state.runId='';state.result=null;state.status='';save()
    await refresh()
    return !state.invalidated&&state.requestId===id
  }
  /** 取消原请求；派发竞争只在核对同一任务后承接到 Run。 */
  async function cancelRequest() {
    if (state.busy || !state.requestId || state.submitUnknown || terminalStatuses.has(state.status) || ['requesting','confirming'].includes(state.cancelPhase)) return
    const ticket = token(), id = state.requestId
    const valid = () => current(ticket) && state.requestId === id
    const post = runId => send({ path: runId ? `/api/agent/runs/${encodeURIComponent(runId)}/cancel` : `/api/agent/requests/${encodeURIComponent(id)}/cancel`, method: 'POST' })
    state.cancelPhase = 'requesting'; state.cancelError = ''; stopStreams()
    state.streamText = ''; state.streamMessageId = ''; state.streamOffset = 0
    if (state.runId) cursors[state.runId] = '0-0'
    phase('cancelling'); state.busy = true; state.error = ''; save(); emit()
    try {
      try { await post(state.runId) }
      catch (error) {
        if (!valid()) return
        if (Number(error.code) !== 409 || error.businessCode !== 'request_already_dispatched') throw error
        // 这个 409 表示排队已转运行，不是资料或权限失效。
        await refresh(ticket)
        if (!valid() || terminalStatuses.has(state.status)) return
        if (!state.runId) throw new Error('任务已派发，暂未读到运行编号，请重新核对后停止。')
        await post(state.runId)
      }
      if (!valid()) return
      state.cancelPhase = 'confirming'; save(); emit()
      await refresh(ticket)
    } catch (error) {
      if (!valid()) return
      if (Number(error?.code) === 404) {
        state.cancelPhase = 'unknown'; state.cancelError = ''; await refresh(ticket); return
      }
      if (privateFailure(error) || error.code === 'SESSION_CHANGED' || error.code === 'TASK_MISMATCH') { handle(error,ticket); return }
      state.cancelPhase = uncertainFailure(error) ? 'unknown' : 'error'
      state.cancelError = state.cancelPhase === 'unknown' ? '停止结果尚未确认，请核对原任务。' : error.message || '停止未成功，可以重试。'
      state.error = ''; save(); emit()
      await refresh(ticket)
      if (valid() && state.cancelPhase === 'error') startStreams(ticket)
    } finally { if (valid()) { state.busy = false; save(); emit() } }
  }

  return { open, hide, pause, suspendStreams, resumeStreams, resume, acceptConsent, createEntry, submit, refresh, selectRequest, restoreRequest, restoreReferenceRequest, cancelRequest, invalidateThread,
    getState: () => ({ ...state, canRetry: (!!pendingQuery || pendingImages.length > 0) && state.submitUnknown }) }
}
