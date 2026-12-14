import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { createHealthTaskFlow } from '../src/services/health-task-flow.js'
import {mealCandidates} from './fixtures/meal-candidates.mjs'

const memberId = '11111111-1111-4111-8111-111111111111'
const entryId = '22222222-2222-4222-8222-222222222222'
const requestId = '33333333-3333-4333-8333-333333333333'
const threadId = '44444444-4444-4444-8444-444444444444'
const taskType = 'blood_glucose_review'
function fixture(overrides = {}) {
  let account = { accountId: '17', token: 'synthetic' }, revision = 'one'
  const calls = [], saved = new Map(), scheduled = []
  const storage = { getStorageSync: key => saved.get(key), setStorageSync: (key, value) => saved.set(key, structuredClone(value)) }
  const send = async options => {
    calls.push(options)
    if (options.path === '/api/health/v1/members') return { data: [{ id: memberId, is_owner: true }] }
    if (options.path.endsWith('/readiness')) return { data: { capabilities: { member_id: memberId }, entries: [{ entry_type: taskType, status: 'available' }] } }
    if (options.path.endsWith('/task-entries')) return { data: { member_id: memberId, task_type: taskType,
      client_request_id: entryId, entry_status: 'ready', thread_id: threadId, agent_slug: 'health-blood-glucose', request_submit_url: '/api/agent/runs' } }
    if (options.path === '/api/agent/runs') return { data: { request_id: requestId, thread_id: threadId, status: 'dispatched' } }
    if (options.path.endsWith('/tasks/' + requestId)) return { data: { request_id: requestId, member_id: memberId,
      task_type: taskType, thread_id: threadId, agent_slug: 'health-blood-glucose', request_status: 'dispatched',
      execution_status: 'running', result: null } }
    throw new Error('unexpected request ' + options.path)
  }
  const flow = createHealthTaskFlow({ send: options => overrides.send ? (calls.push(options), overrides.send(options)) : send(options), session: () => account,
    revision: () => revision, storage, newId: (() => { const ids = [entryId, requestId]; return () => ids.shift() })(),
    schedule: fn => { scheduled.push(fn); return scheduled.length }, cancel: () => {}, ...overrides.flow })
  return { flow, calls, saved, scheduled, storage, setAccount: value => { account = value; revision = String(Number(revision === 'one' ? 1 : revision) + 1) } }
}

for(const code of ['NETWORK_ERROR',503])test(`an idle conversation recovers from ${code} without reopening or submitting a request`,async()=>{
 let fail=false
 const h=fixture({send:async options=>{
  if(fail&&options.path.endsWith('/readiness'))throw Object.assign(new Error('合成状态读取失败'),{code})
  return fixtureBase(options)
 }})
 try{
  await h.flow.open(memberId,taskType)
  fail=true;h.flow.pause();assert.equal(await h.flow.resume(),false)
  assert.equal(h.flow.getState().error,'合成状态读取失败')
  fail=false;assert.equal(await h.flow.resume(),true)
  assert.equal(h.flow.getState().error,'')
  assert.equal(h.flow.getState().loading,false)
  assert.equal(h.flow.getState().available,true)
  assert.equal(h.flow.getState().requestId,'')
  assert.equal(h.calls.some(call=>call.method==='POST'),false)
 }finally{h.flow.hide()}
})

for(const code of [401,403,410])test(`task invalidation retains status ${code} and its business reason for page recovery`,async()=>{
 const h=fixture({send:async options=>{
  if(options.path.endsWith('/readiness'))throw Object.assign(new Error('合成权限错误'),{code,businessCode:'synthetic_permission_reason'})
  return fixtureBase(options)
 }})
 try{
  await h.flow.open(memberId,taskType)
  const state=h.flow.getState()
  assert.equal(state.invalidated,true);assert.equal(state.failureStatus,code);assert.equal(state.failureCode,'synthetic_permission_reason')
  assert.equal(h.calls.some(call=>call.path==='/api/agent/runs'),false)
 }finally{h.flow.hide()}
})

test('indicator task uses separate entry and run IDs, and displays only the authorized Task result', async () => {
  let completed = false
  const h = fixture({ send: async options => {
    if (options.path.endsWith('/tasks/' + requestId)) return { data: { request_id: requestId, member_id: memberId,
      task_type: taskType, thread_id: threadId, agent_slug: 'health-blood-glucose', request_status: 'dispatched',
      execution_status: completed ? 'completed' : 'running', result: completed ? { result_type: 'general_education_answer',
        scope: 'general_education', answer: '请记录实际测量时间。', citations: [{ title: '审核资料' }] } : null } }
    return fixtureBase(options)
  } })
  await h.flow.open(memberId, taskType); await h.flow.createEntry()
  await h.flow.submit('看看我的血糖记录')
  assert.equal(h.flow.getState().result, null)
  const sent = h.calls.find(call => call.path === '/api/agent/runs')
  assert.equal(sent.data.meta.request_id, requestId)
  assert.equal(sent.data.thread_id, threadId)
  assert.equal(sent.data.agent_slug, 'health-blood-glucose')
  assert.equal(h.calls.find(call => call.path.endsWith('/task-entries')).headers['Idempotency-Key'], entryId)
  completed = true; await h.flow.refresh()
  assert.ok(h.flow.getState().result, JSON.stringify(h.flow.getState()))
  assert.equal(h.flow.getState().result.text, '请记录实际测量时间。')
  assert.deepEqual(h.flow.getState().result.citations, ['审核资料'])
  const persisted = h.saved.get(`health-task:${memberId}:${taskType}`)
  assert.equal(persisted.requestId, requestId)
  assert.equal(JSON.stringify(persisted).includes('看看我的血糖'), false)
  assert.equal(JSON.stringify(persisted).includes('请记录实际测量'), false)
  h.flow.hide(); assert.equal(h.flow.getState().result, null)
})

test('a reference followup can restore the original authorized thread and question',async()=>{
 const referenceType='reference_meal_preview'
 const h=fixture({send:async options=>{
  if(options.path==='/api/health/v1/members')return {data:[{id:memberId,is_owner:true}]}
  if(options.path.endsWith('/readiness'))return {data:{capabilities:{member_id:memberId},entries:[{entry_type:referenceType,status:'available'}]}}
  if(options.path.endsWith('/tasks/'+requestId))return {data:{request_id:requestId,member_id:memberId,task_type:referenceType,thread_id:threadId,agent_slug:'health-meal-planner',request_status:'dispatched',execution_status:'completed',result:{result_type:'needs_input',questions:['早餐需要避开什么食材？']}}}
  throw new Error('unexpected '+options.path)
 }})
 await h.flow.open(memberId,referenceType,{mode:'reference'})
 assert.equal(await h.flow.restoreReferenceRequest(threadId,requestId),true)
 assert.equal(h.flow.getState().entry.thread_id,threadId)
 assert.deepEqual(h.flow.getState().result.questions,['早餐需要避开什么食材？'])
})

async function candidateFlow(payload,selection={mode:'reference',plan_date:'2026-10-31',meal_types:['breakfast']},
 wrapper={result_type:'meal_plan_candidates',validation:'current_business_sources'}){
 const result={...wrapper,data:payload}
 const referenceType='reference_meal_preview',h=fixture({send:async options=>{
  if(options.path==='/api/health/v1/members')return {data:[{id:memberId,is_owner:true}]}
  if(options.path.endsWith('/readiness'))return {data:{capabilities:{member_id:memberId},entries:[{entry_type:referenceType,status:'available'}]}}
  if(options.path.endsWith('/tasks/'+requestId))return {data:{request_id:requestId,member_id:memberId,task_type:referenceType,
   thread_id:threadId,agent_slug:'health-meal-planner',request_status:'dispatched',execution_status:'completed',recorded_meals:[{id:'not-a-saved-meal'}],result}}
  throw new Error('unexpected '+options.path)
 }})
 await h.flow.open(memberId,referenceType,selection);await h.flow.restoreReferenceRequest(threadId,requestId);return h
}

test('a completed cooking candidate is terminal, preserves its original request and never grants purchase or saved meals',async()=>{
 const data=mealCandidates(),h=await candidateFlow(data)
 try{
  const state=h.flow.getState()
  assert.equal(state.status,'completed');assert.equal(state.loading,false);assert.equal(state.busy,false);assert.equal(state.submitUnknown,false)
  assert.equal(state.requestId,requestId);assert.deepEqual(state.result,{type:'business',kind:'meal_plan_candidates',data})
  assert.deepEqual(state.recordedMeals,[]);assert.equal(state.result.purchaseOffers,undefined)
  assert.equal(h.scheduled.length,0);assert.equal(h.calls.some(call=>call.method==='POST'),false)
 }finally{h.flow.hide()}
})

test('a candidate claiming purchase readiness is rejected after bounded reads without submitting another task',async()=>{
 const h=await candidateFlow({...mealCandidates(),purchase_ready:true})
 try{
  await h.flow.refresh();await h.flow.refresh()
  assert.equal(h.flow.getState().status,'failed');assert.deepEqual(h.flow.getState().result,{type:'error',code:'answer_unavailable',retryable:false})
  assert.equal(h.calls.filter(call=>call.path.includes('/tasks/')).length,3)
  assert.equal(h.calls.some(call=>call.method==='POST'),false)
 }finally{h.flow.hide()}
})

for(const wrapper of [{result_type:'meal_plan_candidates'},
 {result_type:'meal_plan_candidates',validation:'unverified'},
 {result_type:'meal_plan_preview',validation:'current_business_sources'},
 {result_type:'diet_analysis',validation:'current_business_sources'}])test('candidate data requires the exact validated Task wrapper: '+JSON.stringify(wrapper),async()=>{
 const h=await candidateFlow(mealCandidates(),undefined,wrapper)
 try{
  await h.flow.refresh();await h.flow.refresh()
  assert.equal(h.flow.getState().status,'failed');assert.deepEqual(h.flow.getState().result,{type:'error',code:'answer_unavailable',retryable:false})
  assert.equal(h.calls.filter(call=>call.path.includes('/tasks/')).length,3);assert.equal(h.calls.some(call=>call.method==='POST'),false)
 }finally{h.flow.hide()}
})

for(const selection of [{mode:'reference',plan_date:'2026-11-01',meal_types:['breakfast']},
 {mode:'reference',plan_date:'2026-10-31',meal_types:['breakfast','lunch','dinner']},
 {mode:'reference',family_id:'another-family',plan_date:'2026-10-31',meal_types:['breakfast']},
 {mode:'reference',participant_ids:['another-member'],plan_date:'2026-10-31',meal_types:['breakfast']}]){
 test('a cooking candidate cannot change the requested date or meal range: '+JSON.stringify(selection),async()=>{
  const h=await candidateFlow(mealCandidates(),selection)
  try{assert.equal(h.flow.getState().invalidated,true);assert.equal(h.flow.getState().result,null);assert.equal(h.calls.some(call=>call.method==='POST'),false)}finally{h.flow.hide()}
 })
}

function fixtureBase(options) {
  if (options.path === '/api/health/v1/members') return { data: [{ id: memberId, is_owner: true }] }
  if (options.path.endsWith('/readiness')) return { data: { capabilities: { member_id: memberId }, entries: [{ entry_type: taskType, status: 'available' }] } }
  if (options.path.endsWith('/task-entries')) return { data: { member_id: memberId, task_type: taskType,
    client_request_id: entryId, entry_status: 'ready', thread_id: threadId, agent_slug: 'health-blood-glucose', request_submit_url: '/api/agent/runs' } }
  if (options.path === '/api/agent/runs') return { data: { request_id: requestId, thread_id: threadId } }
  throw new Error('unexpected request ' + options.path)
}

test('pausing an uncertain submit retains its request key and late responses cannot overwrite it',async()=>{
 let completePost
 const h=fixture({send:async options=>{
   if(options.path==='/api/agent/runs')return new Promise(resolve=>{completePost=resolve})
   if(options.path.endsWith('/tasks/'+requestId))throw Object.assign(new Error('not found'),{code:404})
   return fixtureBase(options)
 }})
 await h.flow.open(memberId,taskType);await h.flow.createEntry()
 const pending=h.flow.submit('合成问题');h.flow.pause()
 assert.equal(h.flow.getState().requestId,requestId);assert.equal(h.flow.getState().submitUnknown,true);assert.equal(h.flow.getState().canRetry,true)
 completePost({data:{request_id:requestId,thread_id:threadId}});await pending
 assert.equal(h.flow.getState().submitUnknown,true)
 assert.equal(await h.flow.resume(),true);assert.equal(h.flow.getState().requestId,requestId);assert.equal(h.flow.getState().canRetry,true)
 assert.equal(h.calls.filter(c=>c.path==='/api/agent/runs').length,1)
})

test('selected indicator scope is sent unchanged and kept apart from default threads', async () => {
  const selection = { start_date: '2026-10-01', end_date: '2026-10-16', records: [{ record_id: requestId, version: 2 }] }
  const h = fixture()
  await h.flow.open(memberId, taskType, selection)
  await h.flow.createEntry()
  assert.deepEqual(h.calls.find(call => call.path.endsWith('/task-entries')).data.selection, selection)
  assert.equal(h.saved.has(`health-task:${memberId}:${taskType}`), false)
  assert.equal(h.saved.has(`health-task:${memberId}:${taskType}:${JSON.stringify(selection)}`), true)
})

test('saved-meal chat binds the exact version and retries only thread creation', async () => {
  const selection = { record_id: requestId, source_version: 2 }
  let attempts = 0
  const h = fixture({ send: async options => {
    if (options.path.includes('/diet-logs/page')) return { data: { records:[{ id: requestId, source_version: 2 }],next_offset:null } }
    if (options.path.endsWith('/readiness')) return { data: { capabilities: { member_id: memberId }, entries: [{ entry_type: 'diet_analysis', status: 'available' }] } }
    if (options.path.endsWith('/feedback-conversation')) {
      if (++attempts === 1) throw Object.assign(new Error('timeout'), { code: 'NETWORK_ERROR' })
      return { data: { member_id: memberId, thread_id: threadId, agent_slug: 'health-diet-analyst', feedback_selection: selection } }
    }
    return fixtureBase(options)
  } })
  await h.flow.open(memberId, 'diet_analysis', selection)
  await h.flow.createEntry(); await h.flow.createEntry()
  const writes = h.calls.filter(call => call.method === 'POST')
  assert.equal(writes.length, 2)
  assert.ok(writes.every(call => call.path.endsWith('/feedback-conversation')))
  assert.deepEqual(writes[0].data, { client_request_id: entryId, source_version: 2 })
  assert.deepEqual(writes[0], writes[1])
  assert.equal(h.flow.getState().entry.thread_id, threadId)
})

test('changed meal source cannot create a feedback thread', async () => {
  const h = fixture({ send: async options => {
    if (options.path.includes('/diet-logs/page')) return { data: { records:[{ id: requestId, source_version: 3 }],next_offset:null } }
    if (options.path.endsWith('/readiness')) return { data: { capabilities: { member_id: memberId }, entries: [{ entry_type: 'diet_analysis', status: 'available' }] } }
    return fixtureBase(options)
  } })
  await h.flow.open(memberId, 'diet_analysis', { record_id: requestId, source_version: 2 })
  await h.flow.createEntry()
  assert.equal(h.flow.getState().available, false)
  assert.equal(h.calls.some(call => call.method === 'POST'), false)
})

test('meal feedback displays the verified receipt and rejects a different source', async () => {
  const selection = { record_id: requestId, source_version: 2 }
  let wrongSource = false
  const h = fixture({ send: async options => {
    if (options.path.includes('/diet-logs/page')) return { data: { records:[{ id: requestId, source_version: 2 }],next_offset:null } }
    if (options.path.endsWith('/readiness')) return { data: { capabilities: { member_id: memberId }, entries: [{ entry_type: 'diet_analysis', status: 'available' }] } }
    if (options.path.endsWith('/feedback-conversation')) return { data: { member_id: memberId, thread_id: threadId, agent_slug: 'health-diet-analyst', feedback_selection: selection } }
    if (options.path.endsWith('/tasks/' + requestId)) return { data: { request_id: requestId, member_id: memberId, task_type: 'diet_analysis', thread_id: threadId, agent_slug: 'health-diet-analyst', request_status: 'dispatched', execution_status: 'completed', result: { result_type: 'meal_feedback', data: { status: 'saved', records: [{ ...selection, source_version: wrongSource ? 1 : 2 }], feedback: { diet_log_id: requestId, status: 'active', version: 1, details: { comment: '口味偏咸' } } } } } }
    return fixtureBase(options)
  } })
  await h.flow.open(memberId, 'diet_analysis', selection); await h.flow.createEntry(); await h.flow.submit('记录这餐反馈：口味偏咸')
  assert.match(h.flow.getState().result.text, /口味偏咸/)
  wrongSource = true; await h.flow.refresh()
  assert.equal(h.flow.getState().result, null)
  assert.equal(h.flow.getState().available, false)
})

test('lost submit response keeps the same request ID and blocks a different question', async () => {
  let attempts = 0
  const h = fixture({ send: async options => {
    if (options.path === '/api/agent/runs' && ++attempts === 1) throw Object.assign(new Error('timeout'), { code: 'NETWORK_ERROR' })
    if (options.path.endsWith('/tasks/' + requestId)) {
      if (attempts === 1) throw Object.assign(new Error('not found'), { code: 404 })
      return { data: { request_id: requestId, member_id: memberId, task_type: taskType, thread_id: threadId,
        agent_slug: 'health-blood-glucose', request_status: 'dispatched', execution_status: 'running', result: null } }
    }
    return fixtureBase(options)
  } })
  await h.flow.open(memberId, taskType); await h.flow.createEntry(); await h.flow.submit('原问题')
  assert.equal(h.flow.getState().submitUnknown, true)
  await h.flow.submit('另一个问题')
  assert.equal(attempts, 1)
  await h.flow.refresh()
  assert.equal(h.flow.getState().canRetry, true)
  await h.flow.submit('', true)
  assert.equal(attempts, 2)
  assert.equal(h.calls.filter(call => call.path === '/api/agent/runs').every(call =>
    call.data.meta.request_id === requestId && call.data.query === '原问题'), true)
})

test('a late task response after account switch cannot reveal a health answer', async () => {
  let release
  const h = fixture({ send: async options => {
    if (options.path.endsWith('/tasks/' + requestId)) return await new Promise(resolve => { release = resolve })
    return fixtureBase(options)
  } })
  await h.flow.open(memberId, taskType); await h.flow.createEntry()
  const pending = h.flow.submit('问题')
  await new Promise(resolve => setImmediate(resolve))
  h.setAccount({ accountId: '18', token: 'other' }); h.flow.hide()
  release({ data: { request_id: requestId, member_id: memberId, task_type: taskType, thread_id: threadId,
    agent_slug: 'health-blood-glucose', request_status: 'dispatched', execution_status: 'completed',
    result: { result_type: 'general_education_answer', scope: 'general_education', answer: '旧账号内容', citations: [] } } })
  await pending
  assert.equal(h.flow.getState().result, null)
})

test('ordinary consultation reports an unexpected consent gate and recovers through a fresh readiness read', async () => {
  let available = false
  const h = fixture({ send: async options => {
    if (options.path.endsWith('/readiness')) return { data: { capabilities: { member_id: memberId }, entries: [
      { entry_type: 'consultation', status: available ? 'available' : 'unavailable', reason_code: available ? null : 'consent_required' },
    ] } }
    return fixtureBase(options)
  } })
  try {
    await h.flow.open(memberId, 'consultation')
    assert.equal(h.flow.getState().available, false)
    assert.equal(h.flow.getState().consentOption, null)
    assert.equal(h.flow.getState().notice, '咨询服务状态异常，请重新连接后再试。')
    await h.flow.acceptConsent(true)
    assert.equal(h.calls.some(call => call.method === 'POST' || call.path === '/api/health/v1/configuration'), false)
    available = true
    await h.flow.open(memberId, 'consultation')
    assert.equal(h.flow.getState().available, true)
    assert.equal(h.flow.getState().notice, '')
  } finally { h.flow.hide() }
})

test('initial meal planning retains explicit consent using the current processor and policy', async () => {
  let accepted = false
  const h = fixture({ send: async options => {
    if (options.path.endsWith('/readiness')) return { data: { capabilities: { member_id: memberId }, entries: [
      { entry_type: 'initial_meal_preview', status: accepted ? 'available' : 'needs_input', reason_code: accepted ? null : 'consent_required' },
    ] } }
    if (options.path === '/api/health/v1/configuration') return { data: { policy_version: 'approved-v2',
      meal_plan: { available: true, processor: 'approved-provider' } } }
    if (options.path.endsWith('/processing-consents')) { accepted = true; return { data: { accepted: true } } }
    return fixtureBase(options)
  } })
  try {
    await h.flow.open(memberId, 'initial_meal_preview')
    assert.ok(!h.flow.getState().available)
    assert.deepEqual(h.flow.getState().consentOption, { processor: 'approved-provider', policyVersion: 'approved-v2', purpose: 'meal_plan' })
    await h.flow.acceptConsent(false)
    assert.equal(h.calls.some(call => call.path.endsWith('/processing-consents')), false)
    await h.flow.acceptConsent(true)
    assert.equal(h.flow.getState().available, true)
    assert.deepEqual(h.calls.find(call => call.path.endsWith('/processing-consents')).data,
      { purpose: 'meal_plan', accepted: true, processor: 'approved-provider', policy_version: 'approved-v2' })
  } finally { h.flow.hide() }
})

test('a family member can open and resume another member indicator task without owning the archive', async () => {
  const h = fixture({ send: async options => {
    if (options.path === '/api/health/v1/members') return { data: [{ id: memberId, is_owner: false }] }
    return fixtureBase(options)
  } })
  try {
    await h.flow.open(memberId, taskType)
    assert.equal(h.flow.getState().available, true)
    h.flow.pause()
    assert.equal(await h.flow.resume(), true)
    assert.notEqual(h.flow.getState().invalidated, true)
    assert.equal(h.calls.some(call => call.path.endsWith('/processing-consents')), false)
  } finally { h.flow.hide() }
})

test('reference meals open directly with family readiness', async () => {
  const h = fixture({ send: async options => {
    if (options.path.endsWith('/readiness')) return { data: { capabilities: { member_id: memberId }, entries: [
      { entry_type: 'reference_meal_preview', status: 'needs_input', reason_code: 'selection_required' },
    ] } }
    return fixtureBase(options)
  } })
  try {
    await h.flow.open(memberId, 'reference_meal_preview', { meal_types: ['lunch'] })
    assert.equal(h.flow.getState().available, true)
    assert.equal(h.flow.getState().consentOption, null)
    assert.equal(h.calls.some(call => call.path.endsWith('/processing-consents') || call.path.endsWith('/configuration')), false)
  } finally { h.flow.hide() }
})

test('consent is explicit, uses current server policy, and rechecks readiness', async () => {
  let accepted = false
  const h = fixture({ send: async options => {
    if (options.path.endsWith('/readiness')) return { data: { capabilities: { member_id: memberId }, entries: [
      { entry_type: taskType, status: accepted ? 'available' : 'needs_input', reason_code: accepted ? null : 'consent_required' },
    ] } }
    if (options.path === '/api/health/v1/configuration') return { data: { policy_version: 'approved-v2',
      consultation: { available: true, processor: 'approved-provider' } } }
    if (options.path.endsWith('/processing-consents')) { accepted = true; return { data: { accepted: true } } }
    return fixtureBase(options)
  } })
  await h.flow.open(memberId, taskType)
  assert.equal(h.flow.getState().available, false)
  assert.deepEqual(h.flow.getState().consentOption, { processor: 'approved-provider', policyVersion: 'approved-v2' })
  await h.flow.acceptConsent(false)
  assert.equal(h.calls.some(call => call.path.endsWith('/processing-consents')), false)
  await h.flow.acceptConsent(true)
  assert.equal(h.flow.getState().available, true)
  assert.deepEqual(h.calls.find(call => call.path.endsWith('/processing-consents')).data,
    { purpose: 'consultation', accepted: true, processor: 'approved-provider', policy_version: 'approved-v2' })
})

test('a Task bound to another member clears the private projection and saved pointer', async () => {
  const h = fixture({ send: async options => {
    if (options.path.endsWith('/tasks/' + requestId)) return { data: { request_id: requestId,
      member_id: '99999999-9999-4999-8999-999999999999', task_type: taskType,
      thread_id: threadId, agent_slug: 'health-blood-glucose', request_status: 'dispatched',
      execution_status: 'completed', result: { result_type: 'general_education_answer',
        scope: 'general_education', answer: '不该展示', citations: [] } } }
    return fixtureBase(options)
  } })
  await h.flow.open(memberId, taskType); await h.flow.createEntry(); await h.flow.submit('问题')
  assert.equal(h.flow.getState().result, null)
  assert.equal(h.flow.getState().entry, null)
  assert.equal(h.saved.get(`health-task:${memberId}:${taskType}`), null)
})

test('concurrent reads of one request share the same verified completion', async () => {
  let reads = 0, releaseOld
  const baseTask = { request_id: requestId, member_id: memberId, task_type: taskType,
    thread_id: threadId, agent_slug: 'health-blood-glucose', request_status: 'dispatched' }
  const h = fixture({ send: async options => {
    if (options.path.endsWith('/tasks/' + requestId)) {
      reads++
      if (reads === 2) return await new Promise(resolve => { releaseOld = resolve })
      return { data: reads === 1 ? { ...baseTask, execution_status: 'running', result: null }
        : { ...baseTask, execution_status: 'completed', result: { result_type: 'general_education_answer',
          scope: 'general_education', answer: '当前答复', citations: [] } } }
    }
    return fixtureBase(options)
  } })
  h.storage.setStorageSync(`health-task:${memberId}:${taskType}`, { memberId, taskType,
    entry: { client_request_id: entryId, thread_id: threadId, agent_slug: 'health-blood-glucose' }, requestId })
  await h.flow.open(memberId, taskType)
  const old = h.flow.refresh()
  await new Promise(resolve => setImmediate(resolve))
  const concurrent = h.flow.refresh()
  assert.equal(reads, 2, 'the open read and one shared refresh are the only HTTP reads')
  releaseOld({ data: { ...baseTask, execution_status: 'completed', result: { result_type: 'general_education_answer',
    scope: 'general_education', answer: '当前答复', citations: [] } } })
  await Promise.all([old, concurrent])
  assert.equal(h.flow.getState().result.text, '当前答复')
})

test('unknown submit survives hide and reopens with the exact original request', async () => {
  let writes = 0
  const h = fixture({ send: async options => {
    if (options.path === '/api/agent/runs') {
      if (++writes === 1) throw Object.assign(new Error('timeout'), { code: 'NETWORK_ERROR' })
      return { data: { request_id: requestId, thread_id: threadId } }
    }
    if (options.path.endsWith('/tasks/' + requestId)) {
      if (writes === 1) throw Object.assign(new Error('absent'), { code: 404 })
      return { data: { request_id: requestId, member_id: memberId, task_type: taskType, thread_id: threadId,
        agent_slug: 'health-blood-glucose', request_status: 'dispatched', execution_status: 'running' } }
    }
    return fixtureBase(options)
  } })
  await h.flow.open(memberId, taskType); await h.flow.createEntry(); await h.flow.submit('冻结的原问题')
  h.flow.hide(); await h.flow.open(memberId, taskType)
  assert.equal(h.flow.getState().canRetry, true)
  await h.flow.submit('', true)
  const submitted = h.calls.filter(row => row.path === '/api/agent/runs')
  assert.deepEqual(submitted[0], submitted[1])
  assert.equal(h.saved.get(`health-task:${memberId}:${taskType}`).pendingQuery, '')
})

test('rejected requests permit an explicit new question and preserve request order', async () => {
  const second = '55555555-5555-4555-8555-555555555555'
  let active = requestId, next = 0
  const h = fixture({ flow: { newId: () => [entryId, requestId, second][next++] }, send: async options => {
    if (options.path === '/api/agent/runs') { active = options.data.meta.request_id; return { data: { request_id: active, thread_id: threadId } } }
    if (options.path.includes('/tasks/')) return { data: { request_id: active, member_id: memberId, task_type: taskType,
      thread_id: threadId, agent_slug: 'health-blood-glucose', execution_status: 'not_dispatched', request_status: 'rejected' } }
    return fixtureBase(options)
  } })
  await h.flow.open(memberId, taskType); await h.flow.createEntry(); await h.flow.submit('第一次'); await h.flow.submit('第二次')
  assert.equal(h.calls.filter(row => row.path === '/api/agent/runs').length, 2)
  assert.deepEqual(h.flow.getState().requests.map(row => row.request_id), [requestId, second])
})

test('delegated feedback follows server permissions while indicators still require self ownership', async () => {
  const selection = { record_id: requestId, source_version: 2 }
  const h = fixture({ send: async options => {
    if (options.path.endsWith('/members')) return { data: [{ id: memberId, is_owner: false, scopes: ['diet_edit', 'ai_use'] }] }
    if (options.path.includes('/diet-logs/page')) return { data: { records:[{ id: requestId, source_version: 2 }],next_offset:null } }
    if (options.path.endsWith('/readiness')) return { data: { capabilities: { member_id: memberId }, entries: [{ entry_type: 'diet_analysis', status: 'available' }] } }
    if (options.path.endsWith('/feedback-conversation')) return { data: { member_id: memberId, thread_id: threadId, agent_slug: 'health-diet-analyst', feedback_selection: selection } }
    return fixtureBase(options)
  } })
  await h.flow.open(memberId, 'diet_analysis', selection); await h.flow.createEntry()
  assert.equal(h.flow.getState().entry.thread_id, threadId)
  await h.flow.open(memberId, taskType)
  assert.equal(h.flow.getState().available, false)
})

test('run event cursors resume and private stream errors erase task projections', async () => {
  const runId = '66666666-6666-4666-8666-666666666666', subscriptions = []
  const h = fixture({ flow: { subscribe: options => { subscriptions.push(options); return () => {} } }, send: async options => {
    if (options.path.includes('/tasks/')) return { data: { request_id: requestId, member_id: memberId, task_type: taskType,
      thread_id: threadId, agent_slug: 'health-blood-glucose', request_status: 'dispatched', execution_status: 'running', run_id: runId } }
    return fixtureBase(options)
  } })
  await h.flow.open(memberId, taskType); await h.flow.createEntry(); await h.flow.submit('进度')
  subscriptions.at(-1).onEvent({ id: '123-0', type: 'message', runId })
  assert.equal(h.flow.getState().result, null)
  h.flow.hide(); await h.flow.open(memberId, taskType)
  assert.equal(subscriptions.at(-1).cursor, '123-0')
  subscriptions.at(-1).onError({ code: 403 })
  assert.equal(h.flow.getState().entry, null)
  assert.equal(h.saved.get(`health-task:${memberId}:${taskType}`), null)
})

test('cancel sends the running Run ID and a new queued question can be selected independently', async () => {
  const runId = '66666666-6666-4666-8666-666666666666', second = '55555555-5555-4555-8555-555555555555'
  let active = requestId, next = 0
  const h = fixture({ flow: { newId: () => [entryId, requestId, second][next++] }, send: async options => {
    if (options.path === '/api/agent/runs') { active = options.data.meta.request_id; return { data: { request_id: active, thread_id: threadId } } }
    if (options.path.endsWith('/cancel')) return { data: { status: 'cancel_requested' } }
    if (options.path.includes('/tasks/')) return { data: { request_id: options.path.split('/').at(-1), member_id: memberId, task_type: taskType,
      thread_id: threadId, agent_slug: 'health-blood-glucose', request_status: 'dispatched', execution_status: 'running', run_id: runId } }
    return fixtureBase(options)
  } })
  await h.flow.open(memberId, taskType); await h.flow.createEntry(); await h.flow.submit('原问题'); await h.flow.submit('追加问题')
  await h.flow.selectRequest(requestId); await h.flow.cancelRequest()
  assert.ok(h.calls.some(row => row.path === `/api/agent/runs/${runId}/cancel`))
  assert.equal(h.flow.getState().requestId, requestId)
  assert.deepEqual(h.flow.getState().requests.map(row => row.request_id), [requestId, second])
})


for(const code of ['budget_price_unavailable','budget_exceeded','reference_translation_correction_invalid','reference_save_correction_exhausted'])test(`terminal ${code} stops polling and keeps structured failure`,async()=>{
 const h=fixture({send:async options=>options.path.endsWith('/tasks/'+requestId)?{data:{request_id:requestId,member_id:memberId,task_type:taskType,thread_id:threadId,agent_slug:'health-blood-glucose',request_status:'dispatched',execution_status:'failed',result:{result_type:'error',code,retryable:false}}}:fixtureBase(options)})
 await h.flow.open(memberId,taskType);await h.flow.createEntry();await h.flow.submit('你好')
 assert.deepEqual(h.flow.getState().result,{type:'error',code,retryable:false});assert.equal(h.flow.getState().status,'failed')
 assert.equal(h.scheduled.length,0)
})

test('minified task entry keeps its task dictionary outside WeChat async local bindings', async () => {
  const compiler = createRequire(import.meta.resolve('vite'))
  const { rollup } = compiler('rollup'), { minify } = compiler('terser'), { parse } = compiler('@babel/parser')
  const source = readFileSync(new URL('../src/services/health-task-flow.js', import.meta.url), 'utf8')
  const bundle = await rollup({ input: 'task-entry', external: id => id !== 'task-entry', plugins: [{
    name: 'task-entry-source', resolveId: id => id === 'task-entry' ? id : null,
    load: id => id === 'task-entry' ? source : null,
  }] })
  try {
    const generated = await bundle.generate({ format: 'cjs', generatedCode: { constBindings: true } })
    const compressed = await minify(generated.output[0].code, { module: true })
    const ast = parse(compressed.code, { sourceType: 'script' })
    const isFunction = node => /Function/.test(node.type)
    const walk = (node, visit, parents = []) => {
      if (!node || typeof node !== 'object') return
      if (visit(node, parents) === false) return
      for (const value of Object.values(node)) {
        if (Array.isArray(value)) value.forEach(child => walk(child, visit, [...parents, node]))
        else if (value && typeof value === 'object') walk(value, visit, [...parents, node])
      }
    }
    let entry, dictionary
    walk(ast, (node, parents) => {
      if (node.type === 'CallExpression' && node.callee.type === 'MemberExpression' && node.callee.property.name === 'call' &&
          node.callee.object.type === 'MemberExpression' && node.callee.object.property.name === 'hasOwnProperty') {
        entry = parents.findLast(isFunction); dictionary = node.arguments[0].name
      }
    })
    assert.ok(entry && dictionary, 'the real task-type validation must remain in the compiled entry')
    const locals = []
    walk(entry.body, node => {
      if (isFunction(node)) return false
      if (node.type === 'VariableDeclarator') walk(node.id, binding => { if (binding.type === 'Identifier') locals.push(binding.name) })
    })
    assert.equal(locals.includes(dictionary), false,
      'WeChat regenerator hoists block locals; they must not shadow the task dictionary used before the first await')
  } finally { await bundle.close() }
})

function recoveringTask({pollLimit=2,loseSubmit=false}={}) {
  const timers=new Map(),listeners=new Set(),delays=[],emitted=[]
  let sequence=0,answer=false,failure=null
  const taskData=()=>({request_id:requestId,member_id:memberId,task_type:taskType,
    thread_id:threadId,agent_slug:'health-blood-glucose',request_status:'dispatched',
    execution_status:answer?'completed':'running',result:answer?{
      result_type:'general_education_answer',scope:'general_education',answer:'合成回复',citations:[]}:null})
  const h=fixture({flow:{pollLimit,subscribe:()=>()=>{},onChange:s=>emitted.push(s),
    schedule:(fn,ms)=>{const key=++sequence;timers.set(key,fn);delays.push(ms);return key},
    cancel:key=>timers.delete(key),watchNetwork:fn=>{listeners.add(fn);return ()=>listeners.delete(fn)}},
    send:async options=>{
      if(options.path.includes('/tasks/')) {
        if(failure)throw Object.assign(new Error('synthetic read failure'),{code:failure})
        return {data:taskData()}
      }
      if(options.path.endsWith('/history')&&failure===404)throw Object.assign(new Error('synthetic access revoked'),{code:404})
      if(loseSubmit&&options.path==='/api/agent/runs')throw Object.assign(new Error('synthetic lost response'),{code:'NETWORK_ERROR'})
      return fixtureBase(options)
    }})
  return {...h,timers,listeners,delays,emitted,
    async start(){await h.flow.open(memberId,taskType);await h.flow.createEntry();await h.flow.submit('合成问题')},
    async tick(){const [key,fn]=timers.entries().next().value;timers.delete(key);fn();await new Promise(r=>setImmediate(r))},
    async online(){for(const fn of [...listeners])fn();await new Promise(r=>setImmediate(r))},
    fail(code){failure=code},complete(){answer=true;failure=null}}
}

test('long tasks continue at a capped lower frequency and clear waiting notices on completion',async()=>{
  const h=recoveringTask();await h.start()
  for(let i=0;i<8;i++)await h.tick()
  assert.equal(h.timers.size,1);assert.equal(h.listeners.size,1)
  assert.ok(h.delays.at(-1)>2000);assert.ok(h.delays.every(ms=>ms<=30000))
  assert.match(h.flow.getState().notice,/自动获取/)
  h.complete();await h.tick()
  assert.equal(h.flow.getState().result.text,'合成回复')
  assert.equal(h.flow.getState().notice,'');assert.equal(h.flow.getState().error,'')
  assert.equal(h.timers.size,0);assert.equal(h.listeners.size,0)
  assert.equal(h.calls.filter(c=>c.path==='/api/agent/runs').length,1)
  assert.equal(h.emitted.at(-1).notice,'');h.flow.hide()
})

test('successful long tasks publish a persistent notice and read completed results within five seconds',async()=>{
  const h=recoveringTask();await h.start()
  for(let i=0;i<3;i++)await h.tick()
  assert.match(h.emitted.at(-1).notice,/用时较长/)
  const start=h.emitted.length
  for(let i=0;i<55;i++)await h.tick()
  assert.ok(h.delays.every(ms=>ms<=5000),'成功读取的处理中任务不应退避到30秒')
  assert.ok(h.emitted.slice(start).every(state=>/用时较长/.test(state.notice)),'后续成功回读不能清掉等待提示')
  h.complete();await h.tick()
  assert.equal(h.emitted.at(-1).result.text,'合成回复')
  assert.equal(h.emitted.at(-1).notice,'')
  assert.equal(h.calls.filter(c=>c.path==='/api/agent/runs').length,1)
  h.flow.hide()
})

test('catalog progress survives successful task reads and ignores another request',async()=>{
  let stream
  const h=fixture({flow:{subscribe:options=>{stream=options;return ()=>{}}}})
  await h.flow.open(memberId,taskType);await h.flow.createEntry();await h.flow.submit('合成问题')
  stream.onEvent({phase:'reading_products',requestId:'another-request'})
  assert.notEqual(h.flow.getState().streamPhase,'reading_products')
  stream.onEvent({phase:'reading_products',requestId})
  assert.equal(h.flow.getState().streamStatus,'正在核对食材资料')
  await h.flow.refresh()
  assert.equal(h.flow.getState().streamPhase,'reading_products')
  stream.onEvent({phase:'running',requestId})
  assert.equal(h.flow.getState().streamPhase,'reading_products')
  stream.onEvent({phase:'preparing_answer',requestId})
  assert.equal(h.flow.getState().streamStatus,'正在整理食材推荐说明')
  h.flow.hide()
})

for(const code of ['NETWORK_ERROR',503])test(`temporary ${code} read failures back off and recover the original task without resubmitting`,async()=>{
  const h=recoveringTask({pollLimit:100});await h.start();h.fail(code)
  await h.tick();const first=h.delays.at(-1);await h.tick()
  assert.ok(first>2000);assert.ok(h.delays.at(-1)>first)
  assert.equal(h.timers.size,1);assert.match(h.flow.getState().error,/自动重试/)
  h.complete();await h.tick()
  assert.equal(h.flow.getState().requestId,requestId)
  assert.equal(h.flow.getState().result.text,'合成回复');assert.equal(h.flow.getState().error,'')
  assert.equal(h.calls.filter(c=>c.path==='/api/agent/runs').length,1);h.flow.hide()
})

test('connectivity restoration reads immediately and removes the pending delayed read',async()=>{
  const h=recoveringTask();await h.start();h.fail('NETWORK_ERROR');await h.tick()
  const before=h.calls.length;h.complete();await h.online()
  assert.equal(h.calls.length,before+1);assert.equal(h.calls.at(-1).method,undefined)
  assert.equal(h.flow.getState().result.text,'合成回复')
  assert.equal(h.timers.size,0);assert.equal(h.listeners.size,0);h.flow.hide()
})

test('an accepted submit stays pending when its first result read fails and recovers without another submit',async()=>{
  const h=recoveringTask();h.fail(503);await h.start()
  assert.equal(h.flow.getState().submitUnknown,false)
  assert.equal(h.flow.getState().status,'queued');assert.equal(h.timers.size,1)
  h.complete();await h.tick()
  assert.equal(h.flow.getState().result.text,'合成回复')
  assert.equal(h.calls.filter(c=>c.path==='/api/agent/runs').length,1);h.flow.hide()
})

test('lost submit responses are confirmed automatically with the same request key and preserve explicit retry until confirmed',async()=>{
  const h=recoveringTask({loseSubmit:true});await h.start();h.fail(404)
  assert.equal(h.flow.getState().canRetry,true);assert.equal(h.timers.size,1)
  await h.tick();assert.equal(h.flow.getState().canRetry,true)
  assert.equal(h.flow.getState().requestId,requestId);assert.equal(h.timers.size,1)
  h.complete();await h.tick()
  assert.equal(h.flow.getState().canRetry,false);assert.equal(h.flow.getState().result.text,'合成回复')
  assert.equal(h.saved.get(`health-task:${memberId}:${taskType}`).pendingQuery,'')
  assert.equal(h.calls.filter(c=>c.path==='/api/agent/runs').length,1);h.flow.hide()
})

for(const code of [401,403,404,409,410,'TASK_MISMATCH'])test(`read failure ${code} stops recovery and clears inaccessible task state`,async()=>{
  const h=recoveringTask();await h.start();h.fail(code);await h.tick()
  assert.equal(h.flow.getState().requestId,'');assert.equal(h.flow.getState().result,null)
  assert.equal(h.timers.size,0);assert.equal(h.listeners.size,0);h.flow.hide()
})

for(const action of ['pause','hide','account'])test(`${action} prevents stale recovery callbacks from reading the previous task`,async()=>{
  const h=recoveringTask();await h.start()
  const timer=[...h.timers.values()][0],online=[...h.listeners][0]
  if(action==='account')h.setAccount({accountId:'other',token:'synthetic-other'})
  else h.flow[action]()
  const before=h.calls.length;timer();online();await new Promise(r=>setImmediate(r))
  assert.equal(h.calls.length,before)
  if(action!=='account'){assert.equal(h.timers.size,0);assert.equal(h.listeners.size,0)}
  h.flow.hide()
})

for(const code of ['NETWORK_ERROR',503])test(`unknown submission survives a transient ${code} task read and recovers automatically without another POST`,async()=>{
 const h=recoveringTask({loseSubmit:true});h.fail(code);await h.start()
 assert.equal(h.flow.getState().submitUnknown,true);assert.equal(h.timers.size,1)
 await h.tick()
 assert.equal(h.flow.getState().submitUnknown,true);assert.equal(h.timers.size,1)
 h.complete();await h.tick()
 assert.equal(h.flow.getState().submitUnknown,false)
 assert.equal(h.flow.getState().requestId,requestId)
 assert.equal(h.flow.getState().result.text,'合成回复')
 assert.equal(h.calls.filter(c=>c.path==='/api/agent/runs').length,1)
 assert.equal(h.timers.size,0);assert.equal(h.listeners.size,0);h.flow.hide()
})

test('notice cancellation never polls an AI request that the server did not accept',async()=>{
 const h=fixture({send:async options=>{
  if(options.path==='/api/agent/runs')throw Object.assign(new Error('合成声明未确认'),{code:'SERVICE_NOTICE_PENDING',noticeRejected:true})
  return fixtureBase(options)
 }})
 try{await h.flow.open(memberId,taskType);await h.flow.createEntry();assert.equal(await h.flow.submit('合成测试问题'),false);assert.equal(h.flow.getState().submitUnknown,false);assert.equal(h.flow.getState().status,'failed');assert.equal(h.scheduled.length,0);assert.match(h.flow.getState().error,/声明未确认/)}finally{h.flow.hide()}
})


test('quoted question recovery preserves its original passage and request instead of a later draft',async()=>{
 let fail=true;const posted=[];
 const h=fixture({send:async options=>{
  if(options.path==='/api/agent/runs'){posted.push(structuredClone(options.data));if(fail)throw Object.assign(new Error('lost'),{code:'NETWORK_ERROR'})}
  if(fail && options.path.endsWith('/tasks/'+requestId))throw Object.assign(new Error('not found'),{code:404});
  return fixtureBase(options)
 }});
 try{
  await h.flow.open(memberId,taskType);await h.flow.createEntry();
  const quote={source_thread_id:threadId,source_message_id:42,text:'实际份量未知'};
  await h.flow.submit('具体怎么判断？',false,[],quote);
  assert.deepEqual([...h.saved.values()].find(v=>v?.pendingQuote)?.pendingQuote,quote);
  quote.text='后来的修改';fail=false;await h.flow.submit('不应替换原问题',true,[],quote);
  assert.deepEqual(posted[0],posted[1]);assert.equal(posted[1].query,'具体怎么判断？');
  assert.equal(posted[1].meta.reply_quote.text,'实际份量未知');
 }finally{h.flow.hide()}
});

test('suspendStreams keeps an in-flight createEntry and submit alive without opening background streams until resume',async()=>{
 let releaseCreate,releasePost,subscribes=0
 const h=fixture({
  flow:{subscribe:()=>{subscribes++;return ()=>{}}},
  send:async options=>{
   if(options.path.endsWith('/task-entries'))return new Promise(resolve=>{releaseCreate=()=>resolve(fixtureBase(options))})
   if(options.path==='/api/agent/runs')return new Promise(resolve=>{releasePost=()=>resolve(fixtureBase(options))})
   if(options.path.endsWith('/tasks/'+requestId))return {data:{member_id:memberId,thread_id:threadId,request_id:requestId,task_type:taskType,agent_slug:'health-blood-glucose',request_status:'dispatched',execution_status:'running',run_id:'run-1'}}
   return fixtureBase(options)
  },
 })
 try{
  await h.flow.open(memberId,taskType)
  const creating=h.flow.createEntry()
  h.flow.suspendStreams()
  releaseCreate();await creating
  assert.equal(h.flow.getState().entry?.thread_id,threadId)
  const submitting=h.flow.submit('后台继续提交的问题')
  releasePost();assert.equal(await submitting,true)
  assert.equal(h.flow.getState().requestId,requestId)
  assert.equal(h.flow.getState().submitUnknown,false)
  assert.equal(h.flow.getState().status,'queued')
  assert.equal(subscribes,0,'hidden page must not open SSE streams before resume')
  assert.equal(h.scheduled.length,0,'hidden page must not start polling timers before resume')
  assert.equal(await h.flow.resume(),true)
  assert.equal(h.flow.getState().status,'running')
  assert.equal(subscribes,1,'resume reconnects SSE stream once page is visible again')
 }finally{h.flow.hide()}
})

test('suspendStreams still rejects an in-flight submit if the account changes while hidden',async()=>{
 let releasePost
 const h=fixture({
  send:async options=>{
   if(options.path==='/api/agent/runs')return new Promise(resolve=>{releasePost=()=>resolve(fixtureBase(options))})
   return fixtureBase(options)
  },
 })
 try{
  await h.flow.open(memberId,taskType);await h.flow.createEntry()
  const submitting=h.flow.submit('切号前的提问')
  h.flow.suspendStreams()
  h.setAccount({accountId:'other-account',householdId:'other-family',token:'synthetic-other'})
  releasePost();await submitting
  assert.equal(h.flow.getState().status,'提交中')
  assert.equal(h.flow.getState().submitUnknown,true)
 }finally{h.flow.hide()}
})
