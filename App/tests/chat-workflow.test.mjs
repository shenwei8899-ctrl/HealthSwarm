import { useReplySelection } from '../src/composables/use-reply-selection.js'
import { replyQuote } from '../src/utils/reply-selection.js'
import { createDishSwap, dishSwapState, watchDishSwap } from '../src/services/dish-swap.js'
import {createConversationHistoryCache} from '../src/services/conversation-history.js'
import {syntheticIntent} from './fixtures/health-intent.mjs'
import {dishTitle,mealLabels} from '../src/utils/meal-presentation.js'
import {todayMealPlanState,createTodayMealPlan} from '../src/services/today-meal-plan.js'
import {watch} from 'vue'
import {createChatEntryTransition} from '../src/services/chat-entry-transition.js'
import {createChatKeyboardLayout} from '../src/services/chat-keyboard-layout.js'
import {mealQuestionAction,readDailyMealPlan} from '../src/services/daily-meal-plan.js'
import {selectChatPrompts,CHAT_PROMPT_POOL} from '../src/services/chat-prompts.js'
import {chatPromptProfileKey} from '../src/services/chat-prompt-profile.js'
import {chatTimestamp,chatBusinessDate} from '../src/services/cloud-chat.js'
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { computed, effectScope, nextTick, reactive, ref } from 'vue'
import { HEALTH_TEXT_TASKS } from '../src/services/health-task-flow.js'
import { chatPresentation } from '../src/services/chat-presentation.js'
import { referenceSelection as chooseReference, isReferencePlan } from '../src/services/reference-meal-plan.js'
import { parseMultiDayMealIntent,parseChatMealIntent,isMealPlanningCancelled } from '../src/utils/chat-meal-intent.js'
import {mealCandidates} from './fixtures/meal-candidates.mjs'
import { mealPairingText } from '../src/utils/dish-commerce-presentation.js'

const member = '11111111-1111-4111-8111-111111111111'
const relative = '11111111-1111-4111-8111-111111111112'
const uuid = number => `22222222-2222-4222-8222-${String(number).padStart(12, '0')}`
const clone = value => value === undefined ? undefined : JSON.parse(JSON.stringify(value))
const nextDay = (day, distance = 1) => new Date(Date.parse(day) + distance * 86400000).toISOString().slice(0, 10)
const flush = () => new Promise(resolve => setImmediate(resolve))
function deferred() { let resolve; const promise = new Promise(yes => { resolve = yes }); return { promise, resolve } }

function workflow(options = {}) {
  const calls = [], writes = [], cache = new Map(), threads = new Map(), bindings = new Map(), hooks = {}
  const identity = { scope: 'account-a', accountId: 'account-a', token: 'synthetic-a', householdId: 'family-a', dailyThread: uuid(1) }
  const clock = { day: '2026-10-28' }, route = options.route || {entry:'conversation'}
  let serial = 100, flow, snapshotOverride = null
  const id = () => uuid(++serial)
  const profile = () => { const value=({ onboarded: true, completeProfile: true, source: 'api', householdId: identity.householdId,
    selfMemberId: 'self', defaultDiners: ['self', 'father'], healthConfiguration: { consultation: { available: true }, meal_plan: { available: true } },
    members: [{ id: 'self', relation: '本人', name: '合成本人', healthMemberId: member, allergyStatus: 'set', allergies: ['花生'], doctorStatus: 'none' },
      { id: 'father', relation: '父亲', name: '合成家人', healthMemberId: relative, restrictionStatus: 'set', restrictions: ['少辣'] }],
  });if(options.profile)options.profile(value);if(options.relativeFirst)value.members.reverse();if(options.diners)value.defaultDiners=options.diners;return value }
  const addThread = (threadId, config = {}) => {
    const row = { threadId, memberId: member, taskType: 'consultation', agent: 'health-consultation', businessDate: null,
      messages: [], runs: [], owner: identity.scope, ...config }
    threads.set(threadId, row)
    return row
  }
  addThread(identity.dailyThread, { businessDate: clock.day,
    messages: [{ id: 'daily-old', role: 'user', text: '合成的当前会话', createdAt: `${clock.day}T08:00:00+08:00` }] })
  const scopedStorage = {
    getStorageSync: key => clone(cache.get(identity.scope + ':' + key)),
    setStorageSync: (key, value) => { const snapshot = clone(value); writes.push({ scope: identity.scope, key, value: snapshot }); cache.set(identity.scope + ':' + key, snapshot) },
    getStorageInfoSync: () => ({ keys: [...cache.keys()].filter(key => key.startsWith(identity.scope + ':')).map(key => key.slice(identity.scope.length + 1)) }),
  }
  const createHealthTaskFlow = ({ onChange }) => {
    let generation = 0, selected = null, selection = null, flowOptions = {}, state
    const fresh = () => ({ memberId: '', taskType: '', available: false, entry: null, requestId: '', status: '', result: null,
      readOnly: false, busy: false, loading: false, submitUnknown: false, canRetry: false })
    const publish = patch => {
      state = { ...(state || fresh()), ...patch }
      const row = selected && threads.get(selected)
      if (row && state.requestId) row.taskSnapshot = clone({ requestId: state.requestId, status: state.status, result: state.result })
      onChange(clone(state))
    }
    const hide = () => { generation++; selected = null; state = fresh(); onChange(clone(state)) }
    const bindingKey = () => identity.scope + ':' + flowOptions.conversationId + ':' + state.memberId + ':' + state.taskType + ':' + JSON.stringify(selection)
    const entryFor = row => ({ thread_id: row.threadId, agent_slug: row.agent, business_date: row.businessDate })
    flow = {
      hide,
      async open(memberId, taskType, selectedValues = null, fourth = {}) {
        const mine = ++generation
        calls.push({ action: 'open', memberId, taskType, selection: clone(selectedValues), options: clone(fourth) })
        if(options.beforeOpen)await options.beforeOpen(fourth)
        if(mine!==generation)return
        selection = clone(selectedValues); flowOptions = clone(fourth) || {}
        state = { ...fresh(), memberId, taskType, available: options.available!==false }
        selected = flowOptions.threadId || (flowOptions.conversationId ? bindings.get(bindingKey()) : taskType === 'consultation' ? identity.dailyThread : null)
        const row = selected && threads.get(selected)
        if (mine !== generation) return
        if (row && row.owner !== identity.scope) throw Object.assign(new Error('合成的跨账号访问拒绝'), { code: 403 })
        publish({ entry: row ? entryFor(row) : null, ...(row?.taskSnapshot || {}), readOnly: !!row?.businessDate && row.businessDate < clock.day })
      },
      async createEntry() {
        calls.push({ action: 'create', taskType: state.taskType, memberId: state.memberId, selection: clone(selection), options: clone(flowOptions) })
        selected = id()
        const row = addThread(selected, { memberId: state.memberId, taskType: state.taskType,
          agent: state.taskType === 'consultation' ? 'health-consultation' : 'health-meal-planner',
          businessDate: !flowOptions.conversationId && state.taskType === 'consultation' ? clock.day : null })
        if (flowOptions.conversationId) bindings.set(bindingKey(), selected)
        publish({ entry: entryFor(row), requestId: '', status: '', result: null, readOnly: false })
      },
      async submit(text, retry = false, images = []) {
        const row = threads.get(state.entry?.thread_id)
        calls.push({ action: 'submit', threadId: row?.threadId, taskType: state.taskType, memberId: state.memberId, text, retry, images: clone(images), selection: clone(selection) })
        assert.ok(row, 'the component must create or restore a thread before submitting')
        assert.equal(state.readOnly, false, 'the component must never submit an archived daily conversation')
        const requestId = id(), answer = `合成回复 ${calls.filter(call => call.action === 'submit').length}`
        if(options.submitFailure){
          const failure=options.submitFailure()
          publish({requestId,status:'failed',submitRejected:true,submitUnknown:false,failureStatus:failure.status,failureCode:failure.code,result:{type:'error',code:failure.code||'request_rejected'}})
          return false
        }
        row.messages.push({ id: requestId + '-user', requestId, role: 'user', text, createdAt: `${clock.day}T09:00:00+08:00` },
          { id: requestId + '-answer', requestId, role: 'assistant', text: answer, createdAt: `${clock.day}T09:00:01+08:00` })
        publish({ requestId, status: 'completed', submitUnknown: false, canRetry: false, result: { type: 'answer', text: answer, citations: [] } })
        return true
      },
      async restoreRequest(requestId) { calls.push({ action: 'restoreRequest', requestId }) },
      async restoreReferenceRequest(threadId,requestId) {
        const row=threads.get(threadId)
        assert.ok(row&&row.owner===identity.scope&&row.memberId===state.memberId)
        selected=threadId;bindings.set(bindingKey(),threadId)
        publish({entry:entryFor(row),requestId,status:'needs_input',result:{type:'needs_input',questions:['合成待补充问题']}})
        return true
      },
      async acceptConsent() { calls.push({ action: 'consent' }) },
      pause() { generation++;publish({busy:false,loading:false,refreshing:false}) },
      suspendStreams() { calls.push({ action: 'suspendStreams' }) },
      resumeStreams() { calls.push({ action: 'resumeStreams' }) },
      async resume() { return !!(state.memberId&&state.taskType&&identity.token) },
      async refresh() { calls.push({ action: 'refresh' }) },
      invalidateThread() { publish({ invalidated: true, available: false, entry: null }) },
      publish,
    }
    return flow
  }
  const deps = {useReplySelection,replyQuote,createDishSwap:config=>createDishSwap({...config,...options.swap}),dishSwapState,watchDishSwap,setTimeout:options.schedule||setTimeout,clearTimeout:options.cancel||clearTimeout,todayMealPlanState,createTodayMealPlan:config=>options.todayMenu?createTodayMealPlan({...config,...options.todayMenu}):({open:async()=>{},isGenerating:()=>false,pause(){},clear(){},dispose(){}}), defineOptions(){}, watch,createChatEntryTransition,createChatKeyboardLayout, mealQuestionAction,readDailyMealPlan:options.readDailyMealPlan|| (async(_family,date)=>({date,status:'absent',version:0,meals:[]})),selectChatPrompts,chatPromptProfileKey,chatTimestamp,chatBusinessDate,rememberChatEntry(){},computed, reactive, ref, nextTick:options.nextTick||nextTick, defineProps: () => ({ route }),
    onMounted: fn => { hooks.mount = fn }, onUnmounted: fn => { hooks.unmount = fn }, onShow: fn => { hooks.show = fn }, onHide: fn => { hooks.hide = fn },
    dishTitle,mealLabels,mealPairingText,chatPresentation, chooseReference, isReferencePlan, HEALTH_TEXT_TASKS, listWeeklyMealPlans:async()=>[],parseMultiDayMealIntent,parseChatMealIntent,isMealPlanningCancelled,
    newHealthRequestId: id, storageContext: () => identity.scope, getSession: () => ({ ...identity }), scopedStorage,
    ensureServiceNotice:async()=>({acknowledged:true}),loadCloudProfile: async () => {if(options.beforeProfile)await options.beforeProfile();return profile()}, localDate: value => value ? nextDay(clock.day) : clock.day,
    dailyArrangementState: () => ({ phase: 'idle', busy: false, date: clock.day, arrangement: null }),
    createDailyArrangementClient: ({ state }) => ({ pause() {},reset() { state.phase = 'idle'; state.busy = false; state.arrangement = null }, dispose() {},
      adopt(value) { state.phase = 'ready'; state.arrangement = value; state.date = value.date },
      async load(date) { calls.push({ action: 'loadPlan', date }); return null },
      async start(value) { calls.push({ action: 'startPlan', value }); throw new Error('normal chat must not create a saved plan') },
    }),
    readCurrentPreparation: async () => ({ status: 'absent' }),
    request: async request => { calls.push({ action: 'http', ...clone(request) }); return { data: request.path==='/api/health/v1/chat-intent'?(options.intentResponse ? await options.intentResponse(request.data) : syntheticIntent(request.data,clock.day)):{ status: 'absent' } } },
    readChatSnapshot: async threadId => {
      calls.push({ action: 'snapshot', threadId })
      if (snapshotOverride) return snapshotOverride(threadId)
      const row = threads.get(threadId)
      if (!row || row.owner !== identity.scope) throw Object.assign(new Error('不可访问'), { code: 403 })
      return { messages: clone(row.messages), runs: clone(row.runs), thread: { id: threadId, title: '', agentId: row.agent } }
    },
    mealTarget:(item,plan)=>({item,plan}),openMealPage:(target,options)=>calls.push({action:'mealPage',target,options}),
    createHealthTaskFlow, chatImageContent: async image => image.localPath,
    persistChatImage: async image => ({ localPath: image.path }),
    loadChatMealPlan: async () => { calls.push({ action: 'loadChatMealPlan' }); throw new Error('normal chat must not create a saved plan') },
    uni: { showModal(value){calls.push({action:'modal',...value})}, showToast(value) { calls.push({ action: 'toast', ...value }) }, hideKeyboard() {}, navigateTo(value) { calls.push({ action: 'navigate', ...value }) },
      reLaunch(value) { calls.push({ action: 'reLaunch', ...value }) }, redirectTo(value) { calls.push({ action: 'redirect', ...value }) } },
  }
  deps.conversationHistory=createConversationHistoryCache({read:deps.readChatSnapshot,context:()=>identity.scope})
  const source=readFileSync(new URL('../src/components/CloudNutritionChat.vue',import.meta.url),'utf8')
  const readOnlyBinding=source.match(/<TodayMealPlanSheet\b[^>]*?:read-only="([^"]+)"/)?.[1]||'false'
  const code = source.match(/<script setup>([\s\S]*?)<\/script>/)[1].replace(/^import .*$/gm, '')
  const scope = effectScope()
  const page = scope.run(() => new Function('deps', `const {${Object.keys(deps).join(',')}}=deps;${code};return {pendingHistoryThread,historySelectionError,closeHistoryDirectory,prefetchHistory,prompts,shufflePrompts,promptAskBusy,promptShuffleBusy,composerPlaceholder,returning,browseConversation,replyBadges,deniedHistoryThread,activeFlow:()=>flow,reading,rememberReading,latestAvailable,readingSuspended,showTodayMeal,verifiedMealView,mealViewText,restoreChat,scrollTarget,loadDailyPlan,currentEpoch:()=>epoch,history,visibleMessages,todayMenu,dishSwap,swapEnabled,openDishSwap,actTodayMenu,reloadToday,openDailyMeal,openDailyDish,todayMenuReadOnly:()=>{const value=(${readOnlyBinding});return value&&typeof value==='object'&&'value' in value?value.value:value},latestReference,shortcut,inlineTodayOpen,messageStatus,historyLoading,historyError,continuationChecking,continuationError,replyPending,returnVerified,returnError,refreshReturn,primaryMode,preparingSend,stopQuestion,sendPhase,entryView,welcomeMounted,askPrompt,dailyPlans,resumePlanQuestion,load,profile,task,question,messages,entryReady,presentation,state,chatBusy,retryBusy,chatError,draftImage,draftError,draftSaving,voiceBusy,historyOpen,conversationId,conversationThreadId,conversationBusinessDate,conversationReadOnly,newConversationWelcome,newConversation,selectConversation,sendQuestion}`)(deps))
  const historyRow = threadId => { const row = threads.get(threadId); return { thread_id: threadId, member_id: row.memberId, agent_slug: row.agent, business_date: row.businessDate } }
  return { ...page, calls, writes, identity, clock, hooks, scopedStorage, threads, addThread, historyRow,
    get flow(){return page.activeFlow()},
    publish: value => page.activeFlow().publish(value), setSnapshot: value => { snapshotOverride = value },
    dispose() { hooks.unmount?.(); scope.stop() },
  }
}

test('server archived history shows saved replies without restoring execution, and a new chat unlocks input',async()=>{
  const p=workflow(),archived=uuid(9910)
  try{
    await p.load()
    p.addThread(archived,{messages:[{id:'past-answer',role:'assistant',text:'当时的建议',createdAt:'2026-10-28T08:00:00+08:00'}]})
    p.setSnapshot(async threadId=>({messages:clone(p.threads.get(threadId)?.messages||[]),runs:[],thread:{
      id:threadId,agentId:'health-consultation',...(threadId===archived?{historyReadOnly:true,historyNotice:'资料已更新，仅供回看'}:{}),
    }}))
    const before=p.calls.filter(call=>call.action==='open').length
    await p.selectConversation(p.historyRow(archived))
    assert.equal(p.conversationReadOnly.value,true)
    assert.ok(p.visibleMessages.value.some(message=>message.text==='当时的建议'))
    assert.equal(p.calls.filter(call=>call.action==='open').length,before)
    p.question.value='不能在这里继续'
    await p.sendQuestion()
    assert.equal(p.calls.some(call=>call.action==='send'&&call.text==='不能在这里继续'),false)
    await p.newConversation()
    assert.equal(p.conversationReadOnly.value,false)
  }finally{p.dispose()}
})

test('a cached editable snapshot cannot resume before the refreshed history authorization',async()=>{
  const p=workflow(),archived=uuid(9911),gate=deferred()
  try{
    await p.load()
    p.addThread(archived,{messages:[{id:'answer',role:'assistant',text:'历史建议',createdAt:'2026-10-28T08:00:00+08:00'}]})
    await p.selectConversation(p.historyRow(archived))
    await p.newConversation()
    p.setSnapshot(threadId=>threadId===archived?gate.promise:Promise.resolve({messages:[],runs:[]}))
    const before=p.calls.filter(call=>call.action==='open').length
    const selecting=p.selectConversation(p.historyRow(archived));await flush()
    assert.equal(p.calls.filter(call=>call.action==='open').length,before)
    gate.resolve({messages:p.threads.get(archived).messages,runs:[],thread:{id:archived,historyReadOnly:true,historyNotice:'仅供历史回看'}})
    await selecting
    assert.equal(p.conversationReadOnly.value,true)
    assert.equal(p.calls.filter(call=>call.action==='open').length,before)
  }finally{p.dispose()}
})

test('a stored archived chat reopens without restoring execution and clears cached content on revocation',async()=>{
  const p=workflow(),archived=uuid(9912)
  try{
    p.addThread(archived,{messages:[{id:'saved',role:'assistant',text:'可回看的原答复',createdAt:'2026-10-28T08:00:00+08:00'}]})
    p.scopedStorage.setStorageSync('homepage-conversation',{id:archived,threadId:archived,memberId:member})
    p.setSnapshot(async threadId=>({messages:p.threads.get(threadId)?.messages||[],runs:[],thread:{id:threadId,historyReadOnly:true,historyNotice:'只读历史'}}))
    await p.load()
    assert.equal(p.conversationReadOnly.value,true)
    assert.ok(p.visibleMessages.value.some(message=>message.text==='可回看的原答复'))
    assert.equal(p.calls.some(call=>call.action==='open'),false)
    p.setSnapshot(async()=>{throw Object.assign(new Error('已撤权'),{code:404})})
    await p.refreshReturn({skipOptional:true})
    assert.equal(p.visibleMessages.value.some(message=>message.text==='可回看的原答复'),false)
    assert.equal(p.calls.some(call=>call.action==='open'),false)
  }finally{p.dispose()}
})

test('returning to readonly history removes an answer withdrawn inside a successful snapshot',async()=>{
  const p=workflow(),archived=uuid(9913)
  try{
    p.addThread(archived)
    p.scopedStorage.setStorageSync('homepage-conversation',{id:archived,threadId:archived,memberId:member})
    const question={id:'question',role:'user',text:'保存的提问',createdAt:'2026-10-28T08:00:00+08:00'}
    const answer={id:'answer',role:'assistant',text:'随后撤回的答复',createdAt:'2026-10-28T08:01:00+08:00'}
    let visible=[question,answer]
    p.setSnapshot(async threadId=>({messages:clone(visible),runs:[],thread:{id:threadId,historyReadOnly:true,historyNotice:'只读历史'}}))
    await p.load()
    assert.ok(p.visibleMessages.value.some(message=>message.text===answer.text))
    visible=[question]
    await p.refreshReturn({skipOptional:true})
    assert.equal(p.visibleMessages.value.some(message=>message.text===answer.text),false)
    assert.ok(p.visibleMessages.value.some(message=>message.text===question.text))
    assert.equal(p.calls.some(call=>call.action==='open'),false)
  }finally{p.dispose()}
})

test('a historical conversation accepts a follow-up while the original reply continues',async()=>{
  const p=workflow(),other=uuid(9900),request=uuid(9901)
  try{
    await p.load();const original=p.conversationThreadId.value
    p.addThread(other);p.question.value='原对话草稿'
    const originalFlow=p.flow
    originalFlow.publish({status:'running',requestId:request,result:null})
    assert.equal(p.replyBadges.value[original],'generating')
    p.history();await p.browseConversation(p.historyRow(other))
    assert.equal(p.conversationThreadId.value,other);assert.equal(p.readingSuspended.value,false)
    assert.equal(p.question.value,'')
    p.question.value='鸡蛋有什么营养';await p.sendQuestion()
    const followUp=p.calls.find(call=>call.action==='submit')
    assert.equal(followUp.threadId,other);assert.equal(followUp.text,'鸡蛋有什么营养')
    originalFlow.publish({streamText:'原对话正在回复',streamOffset:7})
    assert.equal(p.replyBadges.value[original],'unread')
    originalFlow.publish({status:'completed',result:{type:'answer',text:'原对话最终回复',citations:[]}})
    assert.equal(p.conversationThreadId.value,other)
    assert.ok(!p.messages.value.some(message=>message.requestId===request))
    await p.browseConversation(p.historyRow(original))
    assert.equal(p.task.value.requestId,request);assert.equal(p.question.value,'原对话草稿')
    assert.ok(p.messages.value.some(message=>message.requestId===request&&message.text==='原对话最终回复'))
  }finally{p.dispose()}
})

test('denied history leaves the active reply in its own conversation',async()=>{
  const p=workflow(),other=uuid(9902),request=uuid(9903)
  try{
    await p.load();p.addThread(other);p.publish({status:'running',requestId:request,result:null})
    p.setSnapshot(async threadId=>{assert.equal(threadId,other);throw Object.assign(new Error('不可访问'),{code:403})})
    p.history();await p.browseConversation(p.historyRow(other))
    assert.equal(p.deniedHistoryThread.value,other);assert.equal(p.task.value.requestId,request)
    assert.equal(p.task.value.status,'running');p.hooks.hide();assert.equal(p.historyOpen.value,false)
  }finally{p.dispose()}
})

test('switching during an uncertain submission preserves the original request identity',async()=>{
  const p=workflow(),other=uuid(9904),request=uuid(9905)
  try{
    await p.load();const original=p.conversationThreadId.value
    p.addThread(other);p.publish({requestId:request,submitUnknown:true,status:'提交中'})
    await p.browseConversation(p.historyRow(other));assert.equal(p.conversationThreadId.value,other)
    assert.equal(p.replyBadges.value[original],'generating');assert.ok(!p.task.value.requestId)
    await p.browseConversation(p.historyRow(original))
    assert.equal(p.task.value.requestId,request);assert.equal(p.task.value.submitUnknown,true)
  }finally{p.dispose()}
})

test('a completed tomorrow-breakfast candidate ends chat loading without becoming a saved meal, purchase or lock on today',async()=>{
 const p=workflow()
 try{
  await p.load();p.question.value='请给我安排明天早餐';await p.sendQuestion('reference_meal_preview')
  const original=p.calls.filter(call=>call.action==='submit').at(-1),data=mealCandidates('2026-10-29')
  p.publish({status:'completed',busy:false,loading:false,recordedMeals:[{id:'not-a-candidate-receipt'}],
   result:{type:'business',kind:'meal_plan_candidates',data,purchaseOffers:[{id:'not-an-offer'}],recordedMeals:[{id:'not-a-saved-meal'}]}})
  await flush();await nextTick()
  const message=p.messages.value.at(-1)
  assert.equal(p.chatBusy.value,false);assert.equal(p.replyPending.value,false)
  assert.equal(message.business.kind,'meal_plan_candidates');assert.deepEqual(message.business.data,data)
  assert.equal(message.planDate,'');assert.equal(message.planMeals,undefined);assert.equal(message.purchaseRequestId,undefined)
  assert.deepEqual(message.purchaseOffers,[]);assert.deepEqual(message.recordedMeals,[]);assert.equal(p.latestReference.value,null)
  assert.equal(p.todayMenuReadOnly(),false);assert.ok(Object.values(p.dailyPlans.value).every(plan=>plan.status!=='ready'))
  const before=p.calls.filter(call=>call.action==='submit'||call.action==='startPlan').length
  p.shortcut('today');await flush()
  assert.equal(p.inlineTodayOpen.value,true);assert.equal(p.calls.filter(call=>call.action==='submit'||call.action==='startPlan').length,before)
  assert.equal(original.selection.plan_date,'2026-10-29');assert.deepEqual(original.selection.meal_types,['breakfast'])
 }finally{p.dispose()}
})

async function openTodayFromChat(page,plan){
 const state=todayMealPlanState(),calls=[],timers=new Map();let taskState={available:true},sequence=0
 const client=createTodayMealPlan({state,day:()=>page.clock.day,context:()=>page.identity.scope,
  read:(family,date)=>readDailyMealPlan(family,date,async()=>({data:plan})),storage:page.scopedStorage,
  schedule:fn=>{timers.set(++sequence,fn);return sequence},cancel:id=>timers.delete(id),
  createFlow:()=>{calls.push('flow');return{getState:()=>taskState,pause(){},async open(){},
   async createEntry(){taskState.entry={thread_id:uuid(910)}},async submit(){calls.push('submit');taskState={...taskState,requestId:uuid(911),status:'queued'};return true}}}})
 page.shortcut('today');await client.open(page.profile.value,{readOnly:page.todayMenuReadOnly()})
 return {state,calls,timers,dispose:()=>client.dispose()}
}

for(const scenario of ['yesterday','tomorrow','other_family','other_participants','new_task','later_saved_plan']){
 test(`an old ${scenario} candidate cannot lock a new authoritative today arrangement`,async()=>{
  const page=workflow();let menu
  try{
   await page.load()
   const data=mealCandidates(scenario==='yesterday'?'2026-10-27':scenario==='tomorrow'?'2026-10-29':page.clock.day,
    scenario==='other_participants'?'father':'self')
   data.selection.family_id=scenario==='other_family'?'another-family':page.identity.householdId
   page.messages.value.push({id:'old-candidate',role:'assistant',business:{type:'business',kind:'meal_plan_candidates',data}})
   const plan=scenario==='later_saved_plan'?{status:'ready',date:page.clock.day,version:2,needs_regeneration:['dinner'],
    meals:['breakfast','lunch'].map(meal_type=>({meal_type,source:{kind:'reference',id:'new-saved-plan'},meal:{dishes:[{name:'已保存餐次'}]}}))}:
    {status:'absent',date:page.clock.day,version:1,meals:[],...(scenario==='new_task'?{pending:{status:'completed',request_id:uuid(920)}}:{})}
   page.dailyPlans.value={[page.clock.day]:plan}
   menu=await openTodayFromChat(page,plan)
   assert.equal(page.inlineTodayOpen.value,true);assert.equal(page.todayMenuReadOnly(),false)
   assert.equal(menu.calls.filter(call=>call==='submit').length,1)
   if(scenario==='later_saved_plan'){assert.equal(menu.state.plan.version,2);assert.equal(menu.state.plan.meals.length,2)}
  }finally{menu?.dispose();page.dispose()}
 })
}

test('a current authoritative unresolved candidate prevents another POST even without a historical candidate gate',async()=>{
 const page=workflow();let menu
 try{
  await page.load()
  const pending={status:'reference_candidates',request_id:uuid(930),thread_id:uuid(931),member_id:member,
   selection:{mode:'reference',family_id:page.identity.householdId,participant_ids:['self'],plan_date:page.clock.day,meal_types:['breakfast']}}
  const plan={status:'absent',date:page.clock.day,version:0,meals:[],pending}
  page.dailyPlans.value={[page.clock.day]:plan};menu=await openTodayFromChat(page,plan)
  assert.equal(menu.state.action,'candidates');assert.deepEqual(menu.state.pending,pending)
  assert.equal(menu.calls.length,0);assert.equal(menu.timers.size,0);assert.equal(menu.state.plan,null)
 }finally{menu?.dispose();page.dispose()}
})

test('reconnecting after entry failure keeps the question and image without submitting them', async () => {
  let blocked = true
  const p = workflow({ route: {}, beforeProfile: async () => {
    if (blocked) throw new Error('咨询服务状态异常，请重新连接后再试。')
  } })
  try {
    await p.load()
    assert.equal(p.entryReady.value, false)
    assert.equal(p.chatBusy.value, true)
    const source = readFileSync(new URL('../src/components/CloudNutritionChat.vue', import.meta.url), 'utf8')
    const disabled = source.match(/:disabled="([^"]+)" @click="load">重新连接营养师/)[1]
    const evaluate = new Function('conversationChangeBusy', 'returning', 'pendingEntrySend', 'voiceBusy', 'draftSaving', `return !!(${disabled})`)
    assert.equal(evaluate(false, false, null, p.voiceBusy.value, p.draftSaving.value), false)
    assert.equal(evaluate(true, false, null, false, false), true)
    assert.equal(evaluate(false, false, null, true, false), true)
    p.question.value = '给我明天饮食规划'
    p.draftImage.value = { localPath: 'synthetic-draft.jpg' }
    blocked = false
    await p.load()
    assert.equal(p.entryReady.value, true)
    assert.equal(p.question.value, '给我明天饮食规划')
    assert.equal(p.draftImage.value.localPath, 'synthetic-draft.jpg')
    assert.equal(p.calls.some(call => call.action === 'submit' || call.action === 'create'), false)
  } finally { p.dispose() }
})

test('entry shows connection and failure status while retaining consent controls', () => {
  const source = readFileSync(new URL('../src/components/CloudNutritionChat.vue', import.meta.url), 'utf8')
  const composer = source.split('<template #composer>')[1].split('<template #overlays>')[0]
  assert.match(composer, /v-if="!entryReady&&entryError&&!profileLoading&&!task\.consentOption"/)
  assert.match(composer, /task\.notice\|\|entryError\|\|profile\?\.consultationError/)
  assert.match(composer, /@click="load">重新连接营养师/)
  assert.match(composer, /confirmConsultation/)
})

test('home renders four interactive local suggestions before any entry request completes',async()=>{
 const gate=deferred(),p=workflow({route:{},beforeProfile:()=>gate.promise})
 try{
  assert.equal(p.prompts.value.length,4)
  assert.equal(p.welcomeMounted.value,true)
  assert.equal(p.promptAskBusy.value,false)
  assert.equal(p.promptShuffleBusy.value,false)
  const opening=p.load();await flush()
  const first=p.prompts.value.map(prompt=>prompt.id),before=p.calls.length
  p.shufflePrompts()
  assert.equal(p.prompts.value.length,4)
  assert.ok(p.prompts.value.every(prompt=>!first.includes(prompt.id)))
  assert.equal(p.calls.length,before,'shuffle must not call a service')
  assert.equal(p.chatBusy.value,true)
  assert.equal(p.promptAskBusy.value,false)
  assert.equal(p.composerPlaceholder.value,'有问题尽管问我')
  const phase=p.entryView.value.phase,generation=p.entryView.value.generation
  gate.resolve();await opening;await flush()
  assert.equal(p.welcomeMounted.value,true)
  assert.equal(p.entryView.value.phase,phase)
  assert.equal(p.entryView.value.generation,generation,'readiness must not remount the welcome layer')
 }finally{gate.resolve();p.dispose()}
})

test('verified household data personalizes home and return edits replace stale questions',async()=>{
 let condition='高血压',revision=1
 const p=workflow({route:{},profile:value=>{
  value.revision=revision
  value.members[0].allergyStatus='none'
  Object.assign(value.members[1],{healthStatus:condition?'set':'none',conditions:['高血压'],goals:[]})
 }})
 try{
  assert.ok(p.prompts.value.every(prompt=>!prompt.topic),'first render must not read unverified health caches')
  await p.load()
  assert.equal(p.prompts.value.filter(prompt=>prompt.topic==='hypertension').length,3)
  const before=p.prompts.value.map(prompt=>prompt.id)
  revision++;await p.refreshReturn()
  assert.deepEqual(p.prompts.value.map(prompt=>prompt.id),before,'a cache timestamp change must not shuffle cards')
  condition='';await p.refreshReturn()
  assert.ok(p.prompts.value.every(prompt=>!prompt.topic),'clearing disease status must remove recommendations despite residual selections')
 }finally{p.dispose()}
})

test('a personalized card displays and submits its exact text once',async()=>{
 const p=workflow({route:{},profile:value=>Object.assign(value.members[1],{healthStatus:'set',conditions:['高血压']})})
 try{
  await p.load()
  const prompt=p.prompts.value.find(prompt=>prompt.topic==='hypertension')
  await p.askPrompt({ ...prompt, question: '不应发送的旧版扩充文案' })
  const submissions=p.calls.filter(call=>call.action==='submit')
  assert.equal(submissions.length,1)
  assert.equal(submissions[0].text,prompt.text)
  assert.deepEqual(p.messages.value.filter(message=>message.role==='user').map(message=>message.text),[prompt.text])
 }finally{p.dispose()}
})

test('a late household response cannot display prior-account personalized questions',async()=>{
 const gate=deferred(),p=workflow({route:{},beforeProfile:()=>gate.promise,profile:value=>Object.assign(value.members[1],{healthStatus:'set',conditions:['高血压']})})
 try{
  const opening=p.load()
  p.identity.scope='account-b';p.identity.accountId='account-b';p.identity.householdId='family-b'
  gate.resolve();await opening
  assert.ok(p.prompts.value.every(prompt=>!prompt.topic))
 }finally{gate.resolve();p.dispose()}
})

test('a suggestion clicked during initial entry appears immediately and submits once',async()=>{
 const gate=deferred(),p=workflow({route:{},beforeProfile:()=>gate.promise})
 try{
  const opening=p.load(),text='早餐怎样省时准备？'
  const sending=p.askPrompt({text,action:'consultation'})
  await p.askPrompt({text:'第二次点击',action:'consultation'})
  assert.equal(p.messages.value.filter(row=>row.role==='user').length,1)
  assert.equal(p.messages.value.at(-1).text,text)
  assert.equal(p.question.value,text)
  assert.equal(p.calls.filter(call=>call.action==='submit').length,0)
  gate.resolve();await Promise.all([opening,sending])
  assert.deepEqual(p.calls.filter(call=>call.action==='submit').map(call=>call.text),[text])
  assert.equal(p.messages.value.filter(row=>row.role==='user').length,1)
 }finally{gate.resolve();p.dispose()}
})

test('a suggestion waits for the existing return refresh without restarting profile initialization',async()=>{
 let reads=0
 const gate=deferred(),p=workflow({route:{},beforeProfile:()=>{if(++reads===2)return gate.promise}})
 try{
  await p.load()
  const refreshing=p.refreshReturn()
  assert.equal(p.refreshReturn(),refreshing,'concurrent return checks share one promise')
  assert.equal(p.returnVerified.value,false)
  assert.equal(p.promptAskBusy.value,false)
  assert.equal(p.welcomeMounted.value,true)
  const before=p.prompts.value.map(prompt=>prompt.id);p.shufflePrompts()
  assert.ok(p.prompts.value.every(prompt=>!before.includes(prompt.id)))
  const sending=p.askPrompt({text:'早餐怎样省时准备？',action:'consultation'})
  assert.equal(p.messages.value.at(-1).text,'早餐怎样省时准备？')
  await flush()
  assert.equal(reads,2)
  assert.equal(p.calls.filter(call=>call.action==='submit').length,0)
  gate.resolve();await Promise.all([refreshing,sending])
  assert.equal(reads,2)
  assert.equal(p.returning.value,false)
  assert.equal(p.calls.filter(call=>call.action==='submit').length,1)
 }finally{gate.resolve();p.dispose()}
})

test('suggestions stay interactive during the readiness part of return checks',async()=>{
 const gate=deferred(),p=workflow({route:{}})
 try{
  await p.load()
  const resume=p.flow.resume
  p.flow.resume=async()=>{p.publish({loading:true});await gate.promise;p.publish({loading:false});return resume()}
  const refreshing=p.refreshReturn();await flush()
  assert.equal(p.task.value.loading,true)
  assert.equal(p.promptAskBusy.value,false)
  const sending=p.askPrompt({text:'早餐怎样省时准备？',action:'consultation'})
  assert.equal(p.messages.value.at(-1).text,'早餐怎样省时准备？')
  gate.resolve();await Promise.all([refreshing,sending])
  assert.equal(p.calls.filter(call=>call.action==='submit').length,1)
  assert.equal(p.returning.value,false)
 }finally{gate.resolve();p.dispose()}
})

for(const cancel of ['hide','account'])test(`an early suggestion cannot submit after ${cancel}`,async()=>{
 const gate=deferred(),p=workflow({route:{},beforeProfile:()=>gate.promise})
 try{
  const opening=p.load(),sending=p.askPrompt({text:'早餐怎样省时准备？',action:'consultation'})
  if(cancel==='hide')p.hooks.hide()
  else {p.identity.scope='account-b';p.identity.accountId='account-b';p.identity.householdId='family-b'}
  gate.resolve();await Promise.all([opening,sending])
  assert.equal(p.calls.filter(call=>call.action==='submit').length,0)
 }finally{gate.resolve();p.dispose()}
})

test('entry failure preserves an early suggestion without automatically submitting it on retry',async()=>{
 const gate=deferred();let fail=true
 const p=workflow({route:{},beforeProfile:async()=>{await gate.promise;if(fail)throw new Error('合成网络失败')}})
 try{
  const opening=p.load(),sending=p.askPrompt({text:'早餐怎样省时准备？',action:'consultation'})
  gate.resolve();await Promise.all([opening,sending])
  assert.equal(p.question.value,'早餐怎样省时准备？')
  assert.equal(p.calls.filter(call=>call.action==='submit').length,0)
  fail=false;await p.load()
  assert.equal(p.calls.filter(call=>call.action==='submit').length,0)
  assert.equal(p.promptAskBusy.value,false)
 }finally{gate.resolve();p.dispose()}
})

test('record suggestions navigate immediately during entry checks without submitting a question',async()=>{
 const gate=deferred(),p=workflow({route:{},beforeProfile:()=>gate.promise})
 try{
  const opening=p.load()
  await p.askPrompt({text:'看看我的饮食记录',action:'open_records'})
  assert.equal(p.calls.filter(call=>call.action==='navigate'&&call.url==='/pages/records/index').length,1)
  assert.equal(p.calls.filter(call=>call.action==='submit').length,0)
  gate.resolve();await opening
 }finally{gate.resolve();p.dispose()}
})

test('a question appears immediately during entry checks and submits only once after readiness',async()=>{
 const gate=deferred(),p=workflow({beforeProfile:()=>gate.promise,route:{}})
 try{
  const opening=p.load();p.question.value='今天怎么吃得均衡？'
  const sending=p.sendQuestion();const repeat=p.sendQuestion()
  assert.equal(p.messages.value.at(-1).text,'今天怎么吃得均衡？')
  assert.equal(p.messages.value.at(-1).status,'sending')
  assert.equal(p.calls.some(call=>call.action==='submit'),false)
  gate.resolve();await opening;await Promise.all([sending,repeat])
  assert.equal(p.calls.filter(call=>call.action==='submit').length,1)
  assert.equal(p.calls.find(call=>call.action==='submit').text,'今天怎么吃得均衡？')
 }finally{gate.resolve();p.dispose()}
})

test('leaving during entry checks keeps the draft and never submits it later',async()=>{
 const gate=deferred(),p=workflow({beforeProfile:()=>gate.promise,route:{}})
 try{
  const opening=p.load();p.question.value='先保留的问题';const sending=p.sendQuestion()
  assert.equal(p.messages.value.at(-1).text,'先保留的问题')
  p.hooks.hide();gate.resolve();await Promise.all([opening,sending])
  assert.equal(p.question.value,'先保留的问题')
  assert.equal(p.calls.some(call=>call.action==='submit'),false)
 }finally{gate.resolve();p.dispose()}
})

test('returning to an idle or completed conversation never presents background checks as a new reply',async()=>{
 for(const completed of [false,true]){
  const p=workflow(),gate=deferred()
  try{
   await p.load()
   if(completed)p.publish({requestId:uuid(901),status:'completed',result:{type:'answer',text:'已完成的合成回答',citations:[]}})
   p.flow.resume=async()=>{p.publish({loading:true});await gate.promise;p.publish({loading:false});return true}
   p.hooks.hide();p.hooks.show();await flush()
   assert.equal(p.returnVerified.value,false)
   assert.equal(p.task.value.loading,true)
   assert.equal(p.chatBusy.value,true)
   assert.equal(p.replyPending.value,false)
   assert.equal(p.calls.filter(c=>c.action==='submit').length,0)
   gate.resolve();await flush();await flush()
   assert.equal(p.returnVerified.value,true)
   assert.equal(p.chatBusy.value,false)
   assert.equal(p.replyPending.value,false)
  }finally{gate.resolve();p.dispose()}
 }
})

test('a saved meal remains visible when the model reply fails and moves to its completed assistant turn once',async()=>{
 const p=workflow(),requestId=uuid(973),record={id:'saved-meal',source_version:1,status:'saved'}
 try{
  await p.load()
  p.messages.value.push({id:'user-meal',role:'user',requestId,text:'我今天午餐吃了番茄炒蛋'})
  p.publish({requestId,status:'failed',recordedMeals:[record],result:{type:'error',code:'execution_failed'}})
  assert.deepEqual(p.messages.value.find(row=>row.id==='user-meal').recordedMeals,[record])
  p.publish({requestId,status:'completed',recordedMeals:[record],result:{type:'answer',text:'已记录',recordedMeals:[record]}})
  assert.deepEqual(p.messages.value.find(row=>row.id==='user-meal').recordedMeals,[])
  assert.equal(p.messages.value.filter(row=>row.recordedMeals?.some(item=>item.id===record.id)).length,1)
 }finally{p.dispose()}
})

test('a failed background history read stays silent and a later successful check unlocks the same conversation',async()=>{
 const p=workflow()
 try{
  await p.load();p.question.value='保留未发送的合成草稿'
  const thread=p.conversationThreadId.value
  p.setSnapshot(async()=>{throw Object.assign(new Error('合成：历史读取超时'),{code:'NETWORK_ERROR'})})
  await p.refreshReturn()
  assert.equal(p.returnVerified.value,false)
  assert.match(p.returnError.value,/历史读取超时/)
  assert.equal(p.replyPending.value,false)
  p.setSnapshot(null);await p.refreshReturn()
  assert.equal(p.returnVerified.value,true)
  assert.equal(p.returnError.value,'')
  assert.equal(p.chatBusy.value,false)
  assert.equal(p.conversationThreadId.value,thread)
  assert.equal(p.question.value,'保留未发送的合成草稿')
  assert.equal(p.calls.filter(c=>c.action==='submit').length,0)
 }finally{p.dispose()}
})

test('a cold selection keeps its previous view while preparing history without showing reply progress',async()=>{
 const p=workflow(),gate=deferred()
 let changing
 try{
  await p.load();p.setSnapshot(async()=>{await gate.promise;return {messages:[],runs:[]}})
  changing=p.selectConversation(p.historyRow(p.identity.dailyThread));await flush()
  assert.equal(p.pendingHistoryThread.value,p.identity.dailyThread)
  assert.equal(p.historyLoading.value,false)
  assert.equal(p.replyPending.value,false)
  assert.equal(p.calls.filter(c=>c.action==='submit').length,0)
  gate.resolve();await changing
  assert.equal(p.chatBusy.value,false)
 }finally{gate.resolve();await changing;p.dispose()}
})

test('uncached history keeps the drawer, conversation and draft until the target body is ready',async()=>{
 const p=workflow(),target=uuid(9980),gate=deferred();p.addThread(target)
 try{
  await p.load();const original=p.conversationThreadId.value;p.question.value='保留原草稿';p.history()
  p.setSnapshot(async()=>gate.promise);const selecting=p.browseConversation(p.historyRow(target));await flush()
  assert.equal(p.historyOpen.value,true);assert.equal(p.conversationThreadId.value,original);assert.equal(p.question.value,'保留原草稿')
  gate.resolve({messages:[{id:'ready',role:'assistant',text:'目标历史正文',createdAt:'2026-10-28T10:00:00Z'}],runs:[]});await selecting
  assert.equal(p.historyOpen.value,false);assert.equal(p.conversationThreadId.value,target);assert.equal(p.messages.value[0].text,'目标历史正文')
 }finally{gate.resolve({messages:[],runs:[]});p.dispose()}
})
test('cached history is visible immediately while revalidation and continuation remain pending',async()=>{
 const p=workflow(),target=uuid(9981),gate=deferred();p.addThread(target,{messages:[{id:'saved',role:'assistant',text:'缓存正文',createdAt:'2026-10-28T10:00:00Z'}]})
 let selecting
 try{
  await p.load();await p.selectConversation(p.historyRow(target));await p.newConversation();p.history()
  p.setSnapshot(async()=>gate.promise);selecting=p.browseConversation(p.historyRow(target))
  assert.equal(p.historyOpen.value,false);assert.equal(p.messages.value[0].text,'缓存正文');assert.equal(p.historyLoading.value,true)
  gate.resolve({messages:[{id:'saved',role:'assistant',text:'刷新正文',createdAt:'2026-10-28T10:00:00Z'}],runs:[]});await selecting
  assert.equal(p.messages.value[0].text,'刷新正文')
 }finally{gate.resolve({messages:[],runs:[]});await selecting;p.dispose()}
})
test('a failed cold selection leaves the original conversation and draft intact',async()=>{
 const p=workflow(),target=uuid(9982);p.addThread(target)
 try{
  await p.load();const original=p.conversationThreadId.value;p.question.value='原草稿';p.history()
  p.setSnapshot(async()=>{throw Error('network')});await p.browseConversation(p.historyRow(target))
  assert.equal(p.conversationThreadId.value,original);assert.equal(p.question.value,'原草稿');assert.equal(p.historyOpen.value,true);assert.match(p.historySelectionError.value,/重试/)
 }finally{p.dispose()}
})
test('closing the drawer cancels a pending selection without cancelling the current conversation',async()=>{
 const p=workflow(),target=uuid(9983),gate=deferred();p.addThread(target)
 try{
  await p.load();const original=p.conversationThreadId.value;p.history();p.setSnapshot(async()=>gate.promise)
  const selecting=p.browseConversation(p.historyRow(target));await flush();p.closeHistoryDirectory()
  gate.resolve({messages:[{id:'late',role:'assistant',text:'迟到正文'}],runs:[]});await selecting
  assert.equal(p.conversationThreadId.value,original);assert.equal(p.messages.value.some(m=>m.id==='late'),false)
 }finally{gate.resolve({messages:[],runs:[]});p.dispose()}
})
test('an empty anchor does not commit until its first readable related history arrives',async()=>{
 const p=workflow(),target=uuid(9984),child=uuid(9985),gate=deferred();p.addThread(target);p.addThread(child)
 try{
  await p.load();const original=p.conversationThreadId.value;p.history()
  p.setSnapshot(async id=>id===target?{messages:[],runs:[],relatedThreads:[{thread_id:child,memberId:member,task_type:'reference_meal_preview'}]}:gate.promise)
  const selecting=p.browseConversation(p.historyRow(target));await flush();assert.equal(p.conversationThreadId.value,original);assert.equal(p.historyOpen.value,true)
  gate.resolve({messages:[{id:'child-body',role:'assistant',text:'关联正文',createdAt:'2026-10-28T10:00:00Z'}],runs:[]});await selecting
  assert.equal(p.messages.value[0].text,'关联正文');assert.equal(p.historyOpen.value,false)
 }finally{gate.resolve({messages:[],runs:[]});p.dispose()}
})

test('only an actual active request keeps reply progress across background checks',async()=>{
 const p=workflow(),gate=deferred()
 let returning
 try{
  await p.load();p.publish({requestId:uuid(902),status:'running',result:null})
  p.flow.resume=async()=>{await gate.promise;return true}
  returning=p.refreshReturn();await flush()
  assert.equal(p.replyPending.value,true)
  assert.equal(p.primaryMode.value,'stop')
  gate.resolve();await returning
  for(const status of ['completed','failed','rejected','interrupted','cancelled']){
   p.publish({status});assert.equal(p.replyPending.value,false,status)
  }
 }finally{gate.resolve();await returning;p.dispose()}
})

test('a home suggestion appears and clears the composer before conversation creation or history reads finish',async()=>{
 const p=workflow({route:{}}),createGate=deferred(),historyGate=deferred(),submitGate=deferred()
 try{
  await p.load();const create=p.flow.createEntry,submit=p.flow.submit
  p.flow.createEntry=async()=>{await createGate.promise;await create()}
  p.flow.submit=async(...args)=>{await submitGate.promise;return submit(...args)}
  p.setSnapshot(async()=>{await historyGate.promise;return {messages:[],runs:[]}})
  const pending=p.askPrompt({text:'忙起来怎么规律吃饭？',action:'consultation'})
  const row=p.messages.value[0],localId=row.id
  assert.equal(row.text,'忙起来怎么规律吃饭？');assert.equal(row.status,'sending')
  assert.equal(row.requestId,undefined);assert.equal(p.question.value,'');assert.equal(p.chatBusy.value,true)
  assert.equal(p.replyPending.value,true,'an explicit send keeps progress before the request is created')
  await p.askPrompt({text:'不要重复发送',action:'consultation'})
  assert.equal(p.messages.value.length,1);assert.equal(p.question.value,'')
  createGate.resolve();await flush()
  assert.equal(p.messages.value[0].id,localId);assert.equal(p.question.value,'')
  historyGate.resolve();await flush()
  assert.equal(p.messages.value.length,1);assert.equal(p.messages.value[0].id,localId)
  p.question.value='下一条新草稿';submitGate.resolve();await pending
  const users=p.messages.value.filter(m=>m.role==='user')
  assert.equal(users.length,1);assert.equal(users[0].id,localId);assert.ok(users[0].requestId)
  assert.equal(p.question.value,'下一条新草稿');assert.equal(p.calls.filter(c=>c.action==='submit').length,1)
 }finally{createGate.resolve();historyGate.resolve();submitGate.resolve();p.dispose()}
})

test('the first preparation frame shows an enabled stop action and cancellation prevents a late create from sending',async()=>{
 const p=workflow({route:{}}),gate=deferred()
 let pending
 try{
  await p.load();const create=p.flow.createEntry
  p.flow.createEntry=async()=>{p.publish({busy:true});await gate.promise;await create()}
  p.question.value='合成的第一条提问';pending=p.sendQuestion();await flush()
  assert.equal(p.sendPhase.value,'正在准备对话');assert.equal(p.task.value.busy,true)
  assert.equal(p.preparingSend.value,true);assert.equal(p.primaryMode.value,'stop')
  assert.equal(p.question.value,'');assert.equal(p.messages.value[0].text,'合成的第一条提问')
  p.question.value='保留新输入的草稿';p.stopQuestion()
  assert.equal(p.chatBusy.value,false);assert.equal(p.question.value,'保留新输入的草稿')
  assert.equal(p.messages.value[0].status,'cancelled')
  gate.resolve();await pending
  assert.equal(p.calls.filter(c=>c.action==='submit').length,0)
  assert.equal(p.question.value,'保留新输入的草稿');assert.equal(p.primaryMode.value,'send')
 }finally{gate.resolve();await pending;p.dispose()}
})

test('a meal request is displayed and removed from the composer before its plan lookup finishes',async()=>{
 const gate=deferred(),p=workflow({readDailyMealPlan:async(_family,date)=>{await gate.promise;return {date,status:'absent',version:0,meals:[]}}})
 let pending
 try{
  await p.load();p.question.value='推荐几道菜';pending=p.sendQuestion()
  assert.equal(p.question.value,'');assert.equal(p.messages.value.at(-1).text,'推荐几道菜')
  assert.equal(p.primaryMode.value,'stop');assert.equal(p.preparingSend.value,true)
  p.question.value='下一条草稿';p.stopQuestion();gate.resolve();await pending
  assert.equal(p.calls.filter(c=>c.action==='submit').length,0)
  assert.equal(p.question.value,'下一条草稿');assert.equal(p.messages.value.at(-1).status,'cancelled')
 }finally{gate.resolve();await pending;p.dispose()}
})

for(const phase of ['conversation creation','plan lookup'])test(`stopped ${phase} remains resumable after leaving without replaying the cancelled question`,async()=>{
 const gate=deferred(),p=workflow({route:{},readDailyMealPlan:async(_family,date)=>{
  if(phase==='plan lookup')await gate.promise
  return {date,status:'absent',version:0,meals:[]}
 }})
 let pending
 try{
  await p.load()
  if(phase==='conversation creation'){
   const create=p.flow.createEntry
   p.flow.createEntry=async()=>{p.publish({busy:true});await gate.promise;await create()}
  }
  p.question.value='请安排今天三餐';pending=p.sendQuestion();await flush()
  assert.equal(p.preparingSend.value,true)
  p.stopQuestion();gate.resolve();await pending
  p.question.value='返回后的一般营养咨询';p.hooks.hide();p.hooks.show();await flush();await flush()
  assert.equal(p.chatBusy.value,false,'the stopped preparation must leave a recoverable task context')
  assert.equal(p.calls.filter(call=>call.action==='submit').length,0)
  assert.equal(p.messages.value.find(message=>message.text==='请安排今天三餐').status,'cancelled')
  assert.equal(p.question.value,'返回后的一般营养咨询')
  await p.sendQuestion()
  assert.deepEqual(p.calls.filter(call=>call.action==='submit').map(call=>call.text),['返回后的一般营养咨询'])
 }finally{gate.resolve();await pending;p.dispose()}
})

test('a successful meal submission clears only the sent sentence and preserves a newer draft',async()=>{
 const gate=deferred(),p=workflow({readDailyMealPlan:async(_family,date)=>{await gate.promise;return {date,status:'absent',version:0,meals:[]}}})
 let pending
 try{
  await p.load();p.question.value='推荐几道菜';pending=p.sendQuestion()
  assert.equal(p.question.value,'');p.question.value='下一条草稿';gate.resolve();await pending
  assert.equal(p.calls.filter(c=>c.action==='submit').length,1)
  assert.equal(p.messages.value.filter(m=>m.role==='user'&&m.text==='推荐几道菜').length,1)
  assert.equal(p.question.value,'下一条草稿');assert.equal(p.preparingSend.value,false)
 }finally{gate.resolve();await pending;p.dispose()}
})

test('cancelling a delayed history read cannot later submit or overwrite a new conversation draft',async()=>{
 const p=workflow({route:{}}),gate=deferred()
 let pending
 try{
  await p.load();p.setSnapshot(async()=>{await gate.promise;return {messages:[],runs:[]}})
  p.question.value='取消历史读取前的提问';pending=p.sendQuestion();await flush()
  assert.equal(p.primaryMode.value,'stop');p.stopQuestion()
  await p.newConversation();p.question.value='新的会话草稿';const conversation=p.conversationId.value
  gate.resolve();await pending
  assert.equal(p.calls.filter(c=>c.action==='submit').length,0)
  assert.equal(p.conversationId.value,conversation);assert.equal(p.question.value,'新的会话草稿')
  assert.equal(p.messages.value.length,0)
 }finally{gate.resolve();await pending;p.dispose()}
})

test('after submission starts the stop action delegates to the current server request',async()=>{
 const p=workflow(),gate=deferred(),requestId=uuid(922)
 let pending,cancels=0
 try{
  await p.load()
  p.flow.cancelRequest=async()=>{cancels++}
  p.flow.submit=async()=>{p.publish({requestId,status:'queued',busy:false,result:null});await gate.promise;return true}
  p.question.value='合成队列中的问题';pending=p.sendQuestion();await flush()
  assert.equal(p.preparingSend.value,false);assert.equal(p.primaryMode.value,'stop')
  await p.stopQuestion();assert.equal(cancels,1)
  gate.resolve();await pending
 }finally{gate.resolve();await pending;p.dispose()}
})

test('a cancelled preparation failing late cannot clear or replace a newer send in progress',async()=>{
 const p=workflow({route:{}}),oldGate=deferred(),newGate=deferred()
 let first,second,creates=0
 try{
  await p.load();const create=p.flow.createEntry
  p.flow.createEntry=async()=>{if(++creates===1){await oldGate.promise;throw new Error('旧准备的迟到失败')}await newGate.promise;await create()}
  p.question.value='旧问题';first=p.sendQuestion();await flush();p.stopQuestion()
  p.question.value='新问题';second=p.sendQuestion();await flush()
  assert.equal(p.primaryMode.value,'stop');oldGate.resolve();await first
  assert.equal(p.chatBusy.value,true);assert.equal(p.primaryMode.value,'stop')
  assert.equal(p.question.value,'');assert.equal(p.chatError.value,'')
  assert.equal(p.messages.value.find(m=>m.text==='旧问题').status,'cancelled')
  assert.equal(p.messages.value.find(m=>m.text==='新问题').status,'sending')
  newGate.resolve();await second
  assert.deepEqual(p.calls.filter(c=>c.action==='submit').map(c=>c.text),['新问题'])
 }finally{oldGate.resolve();newGate.resolve();await first;await second;p.dispose()}
})

test('history recovery cannot bind the newly displayed question to an old completed request',async()=>{
 const p=workflow({route:{}}),gate=deferred(),oldRequest=uuid(911)
 try{
  await p.load();const create=p.flow.createEntry
  p.flow.createEntry=async()=>{await gate.promise;await create()}
  const pending=p.askPrompt({text:'忙起来怎么规律吃饭？',action:'consultation'})
  p.publish({requestId:oldRequest,status:'completed',result:{type:'answer',text:'旧任务的回复'}})
  assert.equal(p.messages.value.find(m=>m.text==='忙起来怎么规律吃饭？').requestId,undefined)
  gate.resolve();await pending
  const row=p.messages.value.find(m=>m.text==='忙起来怎么规律吃饭？')
  assert.notEqual(row.requestId,oldRequest);assert.equal(p.messages.value.filter(m=>m.text===row.text).length,1)
 }finally{gate.resolve();p.dispose()}
})

for(const edit of ['unchanged','new draft','edited then erased'])test(`creation failure retains the displayed question and respects ${edit}`,async()=>{
 const p=workflow({route:{}}),gate=deferred()
 try{
  await p.load();p.flow.createEntry=async()=>{await gate.promise;throw new Error('合成创建失败')}
  const pending=p.askPrompt({text:'忙起来怎么规律吃饭？',action:'consultation'})
  assert.equal(p.question.value,'')
  if(edit!=='unchanged')p.question.value='新的草稿'
  if(edit==='edited then erased')p.question.value=''
  gate.resolve();await pending
  assert.equal(p.messages.value[0].text,'忙起来怎么规律吃饭？');assert.equal(p.messages.value[0].status,'failed')
  assert.equal(p.question.value,edit==='unchanged'?'忙起来怎么规律吃饭？':edit==='new draft'?'新的草稿':'')
  assert.equal(p.calls.filter(c=>c.action==='submit').length,0)
 }finally{gate.resolve();p.dispose()}
})

test('hiding during conversation history keeps preparing the send in background without failing or restoring draft',async()=>{
 const p=workflow({route:{}}),gate=deferred()
 try{
  await p.load();p.setSnapshot(async()=>{await gate.promise;return {messages:[],runs:[]}})
  const pending=p.askPrompt({text:'忙起来怎么规律吃饭？',action:'consultation'});await flush()
  assert.equal(p.question.value,'');p.hooks.hide()
  assert.equal(p.question.value,'')
  assert.equal(p.messages.value[0].status,'sending')
  assert.equal(p.calls.some(c=>c.action==='suspendStreams'),true)
  gate.resolve();await pending
  assert.equal(p.messages.value[0].status,'sent')
  assert.equal(p.calls.filter(c=>c.action==='submit').length,1)
  assert.equal(p.calls.some(c=>c.action==='toast'),false)
 }finally{gate.resolve();p.dispose()}
})

test('hiding during createEntry continues into submit in background and returning reconnects without duplicate bubbles',async()=>{
 const gate=deferred(),p=workflow({route:{}})
 try{
  await p.load()
  const originalCreate=p.flow.createEntry.bind(p.flow)
  p.flow.createEntry=async()=>{await gate.promise;return originalCreate()}
  const pending=p.askPrompt({text:'推荐清淡零食',action:'consultation'});await flush()
  p.hooks.hide()
  assert.equal(p.question.value,'')
  assert.equal(p.messages.value[0].status,'sending')
  gate.resolve();await pending
  assert.equal(p.calls.filter(c=>c.action==='submit').length,1)
  assert.equal(p.messages.value[0].status,'sent')
  p.hooks.show();await flush();await flush()
  assert.equal(p.returnVerified.value,true)
  assert.equal(p.messages.value.filter(m=>m.role==='user'&&m.text==='推荐清淡零食').length,1)
  assert.equal(p.calls.some(c=>c.action==='resumeStreams'),true)
 }finally{gate.resolve();p.dispose()}
})

test('returning while background send is still preparing lets stopQuestion cancel it cleanly',async()=>{
 const gate=deferred(),p=workflow({route:{}})
 try{
  await p.load()
  const originalCreate=p.flow.createEntry.bind(p.flow)
  p.flow.createEntry=async()=>{await gate.promise;return originalCreate()}
  const pending=p.askPrompt({text:'还没建好线程的问题',action:'consultation'});await flush()
  p.hooks.hide()
  p.hooks.show();await flush()
  assert.equal(p.preparingSend.value,true)
  p.stopQuestion()
  gate.resolve();await pending;await flush();await flush()
  assert.equal(p.messages.value[0].status,'cancelled')
  assert.equal(p.calls.filter(c=>c.action==='submit').length,0)
  assert.equal(p.returnVerified.value,true)
 }finally{gate.resolve();p.dispose()}
})

test('a genuine preparation failure while hidden still marks the bubble failed and restores draft without showing a toast',async()=>{
 const gate=deferred(),p=workflow({route:{},intentResponse:async()=>{await gate.promise;throw new Error('后端分类失败')}})
 try{
  await p.load()
  p.question.value='后台失败的问题'
  const pending=p.sendQuestion();await flush()
  p.hooks.hide()
  gate.resolve();await pending
  assert.equal(p.messages.value[0].status,'failed')
  assert.equal(p.question.value,'后台失败的问题')
  assert.equal(p.calls.some(c=>c.action==='toast'),false)
  assert.equal(p.calls.filter(c=>c.action==='submit').length,0)
 }finally{gate.resolve();p.dispose()}
})

test('unmounting while preparing aborts the background send and never submits',async()=>{
 const gate=deferred(),p=workflow({route:{},intentResponse:async()=>{await gate.promise;return {route:'nutrition_consultation'}}})
 try{
  await p.load()
  p.question.value='销毁页面时不该发送'
  const pending=p.sendQuestion();await flush()
  p.dispose()
  gate.resolve();await pending
  assert.equal(p.calls.filter(c=>c.action==='submit').length,0)
 }finally{gate.resolve()}
})

test('an account change while preparing cannot republish the question or replace the new draft',async()=>{
 const p=workflow({route:{}}),gate=deferred()
 try{
  await p.load();p.setSnapshot(async()=>{await gate.promise;return {messages:[],runs:[]}})
  const pending=p.askPrompt({text:'旧账号的提问',action:'consultation'});await flush()
  p.identity.scope='account-b';p.identity.accountId='account-b';p.identity.householdId='family-b'
  await p.load();p.question.value='新账号草稿'
  gate.resolve();await pending
  assert.equal(p.question.value,'新账号草稿');assert.equal(p.messages.value.some(m=>m.text==='旧账号的提问'),false)
  assert.equal(p.calls.filter(c=>c.action==='submit').length,0)
 }finally{gate.resolve();p.dispose()}
})

test('invalidated history removes optimistic text without restoring private content into the composer',async()=>{
 const p=workflow({route:{}}),gate=deferred()
 try{
  await p.load();p.setSnapshot(async()=>{await gate.promise;throw Object.assign(new Error('来源已失效'),{code:409})})
  const pending=p.askPrompt({text:'忙起来怎么规律吃饭？',action:'consultation'});await flush()
  gate.resolve();await pending
  assert.deepEqual(p.messages.value,[]);assert.equal(p.question.value,'')
  assert.equal(p.calls.filter(c=>c.action==='submit').length,0)
 }finally{gate.resolve();p.dispose()}
})

test('a lost submission response reuses the displayed message and never clears the next draft',async()=>{
 const p=workflow({route:{}}),gate=deferred(),requestId=uuid(912)
 try{
  await p.load()
  p.flow.submit=async text=>{
   p.publish({requestId,status:'提交中',busy:true,submitUnknown:true,canRetry:true,pendingText:text})
   await gate.promise;p.publish({busy:false,error:'提交结果尚未确认'});return false
  }
  const pending=p.askPrompt({text:'忙起来怎么规律吃饭？',action:'consultation'}),id=p.messages.value[0].id
  await flush();assert.equal(p.messages.value.filter(m=>m.role==='user').length,1)
  assert.equal(p.preparingSend.value,false);assert.equal(p.primaryMode.value,'submitting')
  assert.equal(p.question.value,'');p.question.value='下一条草稿';gate.resolve();await pending
  const row=p.messages.value.find(m=>m.role==='user')
  assert.equal(row.id,id);assert.equal(row.requestId,requestId);assert.equal(row.status,'unknown')
  assert.equal(p.primaryMode.value,'check');assert.equal(p.chatError.value,'')
  assert.equal(p.question.value,'下一条草稿')
  p.publish({submitUnknown:false,canRetry:false,status:'queued',error:''})
  assert.equal(p.question.value,'下一条草稿');assert.equal(p.messages.value.filter(m=>m.role==='user').length,1)
 }finally{gate.resolve();p.dispose()}
})

test('meal feedback stays in its conversation view across delayed profile and task reads',async()=>{
  const profileGate=deferred(),taskGate=deferred()
  const route={taskType:'diet_analysis',memberId:member,recordId:uuid(900),version:'3'}
  const p=workflow({route,beforeProfile:()=>profileGate.promise,beforeOpen:()=>taskGate.promise})
  const noWelcome=()=>{
    assert.equal(p.presentation.value.welcome,false)
    assert.equal(p.welcomeMounted.value,false)
  }
  try{
    noWelcome()
    const loading=p.load();await flush();noWelcome()
    assert.equal(p.entryReady.value,false)
    profileGate.resolve();await flush();noWelcome()
    assert.equal(p.entryReady.value,false)
    const opened=p.calls.find(c=>c.action==='open')
    assert.equal(opened.taskType,'diet_analysis')
    assert.deepEqual(opened.selection,{record_id:route.recordId,source_version:3})
    taskGate.resolve();await loading;await flush();noWelcome()
    assert.equal(p.entryReady.value,true)
    assert.equal(p.calls.some(c=>c.action==='submit'),false)
  }finally{profileGate.resolve();taskGate.resolve();p.dispose()}
})

test('plain login or cold entry shows home despite an existing server daily conversation',async()=>{
  const p=workflow({route:{}})
  try{
    await p.load();await flush()
    assert.equal(p.welcomeMounted.value,true)
    assert.equal(p.entryView.value.phase,'home')
    assert.deepEqual(p.messages.value,[])
    assert.notEqual(p.conversationId.value,p.identity.dailyThread)
    assert.equal(p.conversationThreadId.value,'')
    assert.equal(p.calls.some(c=>c.action==='snapshot'||c.action==='create'||c.action==='submit'),false)
    assert.equal(p.writes.some(w=>w.key==='homepage-conversation'||w.key==='homepage-chat-task'),false)
    const id=p.conversationId.value
    await p.load();await flush()
    assert.equal(p.conversationId.value,id,'a reread must not create a new landing identity')
  }finally{p.dispose()}
})

test('home ignores saved conversation and pending task without deleting or replacing them',async()=>{
  const p=workflow({route:{}}),oldId=uuid(91)
  const saved={id:oldId,threadId:oldId,memberId:member,scope:p.identity.scope}
  const pending={memberId:member,type:'reference_meal_preview',date:p.clock.day,conversationId:oldId,requestId:uuid(92),submitUnknown:true}
  try{
    p.scopedStorage.setStorageSync('homepage-conversation',saved)
    p.scopedStorage.setStorageSync('homepage-chat-task',pending)
    await p.load();await flush()
    assert.equal(p.welcomeMounted.value,true)
    assert.deepEqual(p.messages.value,[])
    assert.notEqual(p.conversationId.value,oldId)
    assert.deepEqual(p.scopedStorage.getStorageSync('homepage-conversation'),saved)
    assert.deepEqual(p.scopedStorage.getStorageSync('homepage-chat-task'),pending)
    assert.equal(p.calls.some(c=>c.action==='snapshot'||c.action==='submit'),false)
  }finally{p.dispose()}
})

test('the first home question starts its own conversation and return preserves its draft and messages',async()=>{
  const p=workflow({route:{}})
  try{
    await p.load();await flush()
    p.question.value='合成的首页新问题';await p.sendQuestion();await flush()
    const threadId=p.conversationThreadId.value,id=p.conversationId.value
    assert.notEqual(threadId,p.identity.dailyThread)
    assert.equal(p.calls.filter(c=>c.action==='create').length,1)
    assert.equal(p.calls.filter(c=>c.action==='submit').length,1)
    assert.equal(p.entryView.value.phase==='home',false)
    assert.equal(p.messages.value.some(m=>m.id==='daily-old'),false)
    p.question.value='合成的未发送草稿';p.hooks.hide();p.hooks.show();await flush()
    assert.equal(p.conversationId.value,id)
    assert.equal(p.conversationThreadId.value,threadId)
    assert.equal(p.question.value,'合成的未发送草稿')
    assert.ok(p.messages.value.some(m=>m.text==='合成的首页新问题'))
    assert.equal(p.calls.filter(c=>c.action==='submit').length,1)
  }finally{p.dispose()}
})

test('returning to an untouched home preserves the home and its unsubmitted draft',async()=>{
  const p=workflow({route:{}})
  try{
    await p.load();await flush()
    const id=p.conversationId.value
    p.hooks.hide();p.hooks.show();await flush()
    assert.equal(p.welcomeMounted.value,true)
    p.question.value='尚未发送';p.hooks.hide();p.hooks.show();await flush()
    assert.equal(p.conversationId.value,id)
    assert.equal(p.question.value,'尚未发送')
    assert.equal(p.calls.some(c=>c.action==='snapshot'||c.action==='create'||c.action==='submit'),false)
  }finally{p.dispose()}
})

test('opening the history drawer preserves the home immediately and after reactive updates',async()=>{
  const p=workflow({route:{}})
  try{
    await p.load();await flush()
    const conversation=p.conversationId.value,calls=p.calls.length,writes=p.writes.length
    assert.equal(p.welcomeMounted.value,true)
    for(let attempt=0;attempt<2;attempt++){
      p.history()
      assert.equal(p.historyOpen.value,true)
      assert.equal(p.welcomeMounted.value,true,'opening the drawer must retain the welcome layer immediately')
      await nextTick();await flush()
      assert.equal(p.entryView.value.phase,'home')
      assert.equal(p.welcomeMounted.value,true)
      assert.equal(p.conversationId.value,conversation)
      assert.equal(p.conversationThreadId.value,'')
      assert.deepEqual(p.messages.value,[])
      assert.equal(p.calls.length,calls)
      assert.equal(p.writes.length,writes)
      p.historyOpen.value=false;await nextTick()
      assert.equal(p.welcomeMounted.value,true)
      assert.equal(p.entryView.value.phase,'home')
    }
  }finally{p.dispose()}
})

test('choosing history from home opens that thread and later rereads do not reset it to home',async()=>{
  const p=workflow({route:{}})
  try{
    await p.load();await p.selectConversation(p.historyRow(p.identity.dailyThread));await flush()
    assert.equal(p.conversationThreadId.value,p.identity.dailyThread)
    assert.ok(p.messages.value.some(m=>m.id==='daily-old'))
    assert.equal(p.welcomeMounted.value,false)
    await p.load();await flush()
    assert.equal(p.conversationThreadId.value,p.identity.dailyThread)
    assert.ok(p.messages.value.some(m=>m.id==='daily-old'))
  }finally{p.dispose()}
})

test('a business question prepares its own conversation without restoring unrelated old messages',async()=>{
  const p=workflow({route:{question:'合成的订单咨询'}})
  try{
    await p.load();await flush()
    assert.equal(p.question.value,'合成的订单咨询')
    assert.deepEqual(p.messages.value,[])
    await p.sendQuestion()
    assert.equal(p.calls.filter(c=>c.action==='submit').at(-1).text,'合成的订单咨询')
    assert.notEqual(p.conversationThreadId.value,p.identity.dailyThread)
  }finally{p.dispose()}
})

test('history selected from an explicit task carries conversation intent through navigation',async()=>{
  const p=workflow({route:{taskType:'consultation'}})
  try{
    await p.load();await p.selectConversation(p.historyRow(p.identity.dailyThread))
    assert.equal(p.calls.find(c=>c.action==='reLaunch').url,'/pages/chat/index?entry=conversation')
    assert.equal(p.scopedStorage.getStorageSync('homepage-conversation').threadId,p.identity.dailyThread)
  }finally{p.dispose()}
})

test('unknown submission blocks new questions but allows idle retry of its original request',async()=>{
  const p=workflow()
  try{
    await p.load()
    p.publish({submitUnknown:true,canRetry:true,busy:false,loading:false,refreshing:false})
    assert.equal(p.chatBusy.value,true)
    assert.equal(!!p.retryBusy.value,false)
    p.publish({refreshing:true});assert.equal(p.retryBusy.value,true)
    p.publish({refreshing:false,busy:true});assert.equal(p.retryBusy.value,true)
  }finally{p.dispose()}
})

for(const returnImmediately of [false,true])test(`leaving during the pre-submit scroll still finishes submitting in background${returnImmediately?' and coordinates with immediate return':''}`,async()=>{
  const reached=deferred(),scroll=deferred()
  let holdScroll=false
  const p=workflow({nextTick:async()=>{
    if(holdScroll){holdScroll=false;reached.resolve();await scroll.promise}
    await nextTick()
  }})
  let pending
  try{
    await p.load()
    const threadId=p.conversationThreadId.value,text='合成离页前尚未提交的问题'
    p.question.value=text;holdScroll=true
    pending=p.sendQuestion()
    await reached.promise
    p.hooks.hide()
    if(returnImmediately){
      p.hooks.show();await flush()
      assert.equal(p.entryReady.value,true)
    }
    scroll.resolve();await pending;await flush();await flush()
    assert.equal(p.calls.filter(call=>call.action==='submit').length,1)
    assert.equal(p.threads.get(threadId).messages.some(message=>message.text===text),true)
    assert.equal(p.question.value,'','a submitted question stays cleared')
    if(returnImmediately){
      assert.equal(p.returnVerified.value,true)
      assert.equal(p.chatBusy.value,false)
    }
  }finally{scroll.resolve();await pending;p.dispose()}
})

test('returning while background send is still awaiting chat-intent waits for it before finalizing return verification',async()=>{
  const gate=deferred(),p=workflow({route:{},intentResponse:async()=>{await gate.promise;return {route:'nutrition_consultation'}}})
  try{
    await p.load()
    p.question.value='秒回页面时的在途发送'
    const pending=p.sendQuestion();await flush()
    p.hooks.hide()
    p.hooks.show();await flush()
    assert.equal(p.returnVerified.value,false)
    assert.equal(p.calls.filter(call=>call.action==='submit').length,0)
    gate.resolve();await pending;await flush();await flush()
    assert.equal(p.calls.filter(call=>call.action==='submit').length,1)
    assert.equal(p.returnVerified.value,true)
    assert.equal(p.chatBusy.value,false)
  }finally{gate.resolve();p.dispose()}
})

test('typed regeneration uses the current version and preserves meals until completion', async () => {
  let saved=null
  const p = workflow({readDailyMealPlan:async(_family,date)=>saved||{date,status:'absent',version:0,meals:[]}})
  try {
    await p.load()
    const initialThread = p.conversationThreadId.value,first='按我的档案为我配餐'
    p.question.value=first;await p.sendQuestion()
    const original=p.calls.filter(call=>call.action==='submit').at(-1)
    assert.equal(original.taskType,'reference_meal_preview')
    assert.deepEqual(original.selection,{mode:'reference',family_id:'family-a',plan_date:p.clock.day,participant_ids:['self'],meal_types:['breakfast','lunch','dinner'],daily_base_version:0})
    assert.equal(original.memberId,member)
    assert.equal(p.profile.value.members[0].allergies[0],'花生')
    saved={date:p.clock.day,status:'ready',version:1,meals:['breakfast','lunch','dinner'].map(meal_type=>({meal_type,members:[{id:'self'}],meal:{dishes:[{name:meal_type}]},source:{id:'saved-'+meal_type}}))}
    const untouched=clone(saved.meals.slice(0,2))
    const revision='晚餐换成清淡一点的，早餐和午餐保持原样'
    p.question.value=revision;await p.sendQuestion()
    const submits = p.calls.filter(call => call.action === 'submit')
    assert.deepEqual(submits.map(call=>call.text),[first,revision])
    assert.deepEqual(submits.at(-1).selection.meal_types,['dinner'])
    assert.equal(submits.at(-1).selection.daily_base_version,1)
    assert.deepEqual(saved.meals.slice(0,2),untouched)
    p.question.value='只改晚餐，其他两餐保持原样';await p.sendQuestion()
    assert.deepEqual(p.calls.filter(call=>call.action==='submit').map(call=>call.text),[first,revision,'只改晚餐，其他两餐保持原样'])
    assert.equal(p.conversationThreadId.value,initialThread,'meal tasks remain attached to the visible conversation')
    assert.equal(p.calls.some(call=>['startPlan','loadChatMealPlan'].includes(call.action)),false)
  } finally { p.dispose() }
})

for(const reopen of [false,true])test(`历史重开前后重新生成保留原日期和餐次，重新读取=${reopen}`,async()=>{
  let saved=null
  const p=workflow({readDailyMealPlan:async(_family,date)=>saved||{date,status:'absent',version:0,meals:[]}})
  try{
    await p.load();p.question.value='给我安排明天午餐';await p.sendQuestion()
    const first=p.calls.filter(call=>call.action==='submit').at(-1)
    const data={preview_id:uuid(900),scope:'daily_reference',status:'reference_ready',professional_status:'not_reviewed',nutrition_status:'not_calculated',plan_date:first.selection.plan_date,sources:{family_id:'family-a'},members:[{id:'self'}],meals:[{meal_type:'lunch',dishes:[{name:'第一份菜谱'}]}]}
    saved={date:data.plan_date,status:'ready',version:1,meals:[{meal_type:'lunch',members:[{id:'self'}],meal:data.meals[0],source:{id:data.preview_id}}]}
    p.publish({status:'completed',result:{type:'business',kind:'meal_plan_preview',data}})
    if(reopen)await p.load()
    const expected=['给我安排明天午餐']
    for(const text of ['再换一批菜','再换一批','还有别的吗']){
      p.question.value=text;await p.sendQuestion()
      expected.push(text)
      const submits=p.calls.filter(call=>call.action==='submit')
      assert.deepEqual(submits.map(call=>call.text),expected)
      assert.equal(submits.at(-1).selection.plan_date,data.plan_date)
      assert.deepEqual(submits.at(-1).selection.meal_types,['lunch'])
    }
  }finally{p.dispose()}
})

test('今日菜谱请求进入菜品餐单任务而不是商城商品咨询', async () => {
  const p = workflow()
  try {
    await p.load()
    p.question.value = '给我推荐今日菜谱'
    await p.sendQuestion()
    const submitted = p.calls.filter(call => call.action === 'submit').at(-1)
    assert.ok(submitted, JSON.stringify({ error: p.chatError.value, calls: p.calls.slice(-8) }))
    assert.equal(submitted.taskType, 'reference_meal_preview')
    assert.deepEqual(submitted.selection.meal_types, ['breakfast', 'lunch', 'dinner'])
    assert.deepEqual(submitted.selection.participant_ids, ['self'])
  } finally { p.dispose() }
})

for(const denied of [false,true])test(`切到餐单任务时保留尚未同步的问答，并处理${denied?'权限失效':'之后同步'}`, async () => {
  const first='我想吃荷塘月色',second='给我推荐今日午餐菜谱'
  const p=workflow({intentResponse:({text})=>text===first?{route:'nutrition_consultation'}:
    {route:'single_day_meal',action:'generate',business_date:'2026-10-28',meal_types:['lunch']}})
  try {
    await p.load();await p.newConversation()
    p.question.value=first;await p.sendQuestion()
    const root=p.conversationThreadId.value
    assert.equal(p.calls.filter(call=>call.action==='submit').at(-1)?.taskType,'consultation')
    assert.ok(p.visibleMessages.value.some(message=>message.text===first))
    p.setSnapshot(async threadId=>{
      const row=p.threads.get(threadId)
      return {messages:threadId===root?row.messages.filter(message=>!message.requestId):clone(row.messages),runs:[]}
    })
    p.question.value=second;await p.sendQuestion()
    assert.equal(p.calls.filter(call=>call.action==='submit').at(-1)?.taskType,'reference_meal_preview')
    const turns=()=>p.visibleMessages.value.filter(message=>[first,'合成回复 1',second,'合成回复 2'].includes(message.text))
    assert.deepEqual(turns().map(message=>message.text),[first,'合成回复 1',second,'合成回复 2'])
    p.setSnapshot(denied?async threadId=>{
      if(threadId===root)throw Object.assign(new Error('来源已失效'),{code:403})
      return {messages:clone(p.threads.get(threadId).messages),runs:[]}
    }:null)
    await p.restoreChat('reference_meal_preview')
    assert.deepEqual(turns().map(message=>message.text).sort(),(denied?[second,'合成回复 2']:[first,'合成回复 1',second,'合成回复 2']).sort())
  } finally { p.dispose() }
})

test('家庭成员咨询入口的荐菜请求也进入菜品餐单任务', async () => {
  const p = workflow({ route: { taskType: 'consultation' } })
  try {
    await p.load()
    p.question.value = '推荐适合我的菜'
    await p.sendQuestion()
    const submitted = p.calls.filter(call => call.action === 'submit').at(-1)
    assert.ok(submitted, JSON.stringify({ error: p.chatError.value, calls: p.calls.slice(-8) }))
    assert.equal(submitted.taskType, 'reference_meal_preview')
    assert.deepEqual(submitted.selection.meal_types, ['breakfast', 'lunch', 'dinner'])
  } finally { p.dispose() }
})

for(const hasPlan of [false,true])test(`tomorrow dinner regeneration requires a saved plan: ${hasPlan}`,async()=>{
  const p=workflow({readDailyMealPlan:async(_family,date)=>hasPlan?{date,status:'ready',version:1,meals:['breakfast','lunch','dinner'].map(meal_type=>({meal_type,members:[{id:'self'}],meal:{dishes:[{name:meal_type}]},source:{id:'saved-'+meal_type}}))}:{date,status:'absent',version:0,meals:[]}})
  try{
    await p.load()
    p.question.value='配餐验收乙：只换明天晚餐，早餐和午餐不变';await p.sendQuestion()
    const submits=p.calls.filter(call=>call.action==='submit')
    assert.equal(submits.length,hasPlan?1:0)
    if(hasPlan){assert.deepEqual(submits[0].selection.meal_types,['dinner']);assert.equal(submits[0].selection.daily_base_version,1)}
    else assert.match(p.chatError.value,/还没有饮食计划/)
  }finally{p.dispose()}
})

for(const prompt of [false,true])test(`nutrition questions leave a pending meal follow-up${prompt?' from ordinary prompt cards':' when typed'}`,async()=>{
  const p=workflow()
  try{
    await p.load()
    for(const text of ['日常蛋白质怎么选？','蔬菜怎么做更好吃？','鸡蛋番茄怎么搭配？','早餐怎样省时准备？','怎么换明天晚餐？']){
      p.question.value='按我的档案为我配餐';await p.sendQuestion()
      p.publish({status:'completed',result:{type:'needs_input',questions:['需要安排哪些餐次？']}})
      p.question.value=text;await p.sendQuestion(prompt?'consultation':'')
      assert.equal(p.calls.filter(call=>call.action==='submit').at(-1).taskType,'consultation',text)
    }
  }finally{p.dispose()}
})

test('natural meal wording needs no button, keyword or prompt action; general nutrition stays consultation',async()=>{
  const p=workflow()
  try{
    await p.load()
    for(const text of ['今天怎么吃','帮我搭配今天的三餐','晚餐推荐一下','给我安排明天早餐']){
      p.question.value=text;await p.sendQuestion('consultation')
      assert.equal(p.calls.filter(call=>call.action==='submit').at(-1).taskType,'reference_meal_preview',text)
    }
    p.publish({status:'completed',result:{type:'needs_input',questions:['请补充资料']}})
    for(const text of ['什么是配餐','请解释蛋白质的作用','不要为我配餐，介绍膳食纤维','停止配餐','取消这次配餐','不要给父亲配餐']){
      p.question.value=text;await p.sendQuestion()
      assert.equal(p.calls.filter(call=>call.action==='submit').at(-1).taskType,'consultation',text)
    }
    const count=p.calls.filter(call=>call.action==='submit').length
    p.question.value='为我安排下周三餐';await p.sendQuestion()
    assert.equal(p.calls.filter(call=>call.action==='submit').length,count)
    assert.match(p.messages.value.at(-1).text,/具体日期/)
    assert.equal(p.question.value,'')
  }finally{p.dispose()}
})

test('a needs-input answer can narrow the plan to dinner without repeating a generation keyword',async()=>{
  const p=workflow()
  try{
    await p.load();p.question.value='按档案为我配餐';await p.sendQuestion()
    p.publish({status:'completed',result:{type:'needs_input',questions:['需要安排哪些餐次？']}})
    p.question.value='只要晚餐';await p.sendQuestion()
    const last=p.calls.filter(call=>call.action==='submit').at(-1)
    assert.deepEqual(last.selection.meal_types,['dinner'])
    assert.equal(last.taskType,'reference_meal_preview')
  }finally{p.dispose()}
})

test('explicit structured planning preserves chosen family members, tomorrow lunch and the complete dietary restrictions', async () => {
  const p = workflow()
  try {
    await p.load()
    const question = '请给全家安排明天午餐，不放花生，也不要辣椒，父亲少盐'
    p.question.value = question
    await p.sendQuestion('reference_meal_preview')
    const selected = p.calls.filter(call => call.action === 'open' && call.taskType === 'reference_meal_preview')
    assert.ok(selected.length >= 1)
    for (const call of selected) assert.deepEqual(call.selection, { mode: 'reference', family_id: 'family-a', plan_date: '2026-10-29', participant_ids: ['father', 'self'], meal_types: ['lunch'],daily_base_version:0 })
    const submitted = p.calls.filter(call => call.action === 'submit')
    assert.equal(submitted.length, 1); assert.equal(submitted[0].taskType, 'reference_meal_preview'); assert.equal(submitted[0].text, question)
    assert.equal(p.profile.value.members[0].allergies[0], '花生')
  } finally { p.dispose() }
})

for (const followUp of ['请帮我安排今天三餐', '可以，直接安排三餐', '体重70公斤，没有过敏']) {
  test(`reference needs_input续聊保留线程和选择：${followUp}`, async () => {
    const p = workflow()
    try {
      await p.load(); p.question.value = '整理本人今天三餐'; await p.sendQuestion('reference_meal_preview')
      const original = p.calls.filter(call => call.action === 'submit').at(-1)
      p.publish({ status: 'completed', result: { type: 'needs_input', questions: ['请补充就餐资料'] } })
      p.question.value = followUp; await p.sendQuestion()
      const latest = p.calls.filter(call => call.action === 'submit').at(-1)
      assert.equal(latest.taskType, 'reference_meal_preview')
      assert.equal(latest.threadId, original.threadId)
      assert.deepEqual(latest.selection, original.selection)
    } finally { p.dispose() }
  })
}

test('选回会话只读验证后恢复未完成reference上下文，取消后不再恢复', async () => {
  const p = workflow()
  try {
    await p.load(); const main = p.conversationThreadId.value
    p.question.value = '整理今天三餐'; await p.sendQuestion('reference_meal_preview')
    const original = p.calls.filter(call => call.action === 'submit').at(-1)
    p.publish({ status: 'completed', result: { type: 'needs_input', questions: ['请补充就餐资料'] } })
    await p.newConversation()
    const writes = p.calls.filter(call => call.action === 'submit' || call.action === 'create').length
    await p.selectConversation(p.historyRow(main))
    assert.equal(p.task.value.taskType, 'reference_meal_preview')
    assert.equal(p.task.value.entry.thread_id, original.threadId)
    assert.equal(p.calls.filter(call => call.action === 'submit' || call.action === 'create').length, writes)
    p.question.value = '体重70公斤'; await p.sendQuestion()
    assert.equal(p.calls.filter(call => call.action === 'submit').at(-1).threadId, original.threadId)
    p.publish({ status: 'completed', result: { type: 'needs_input', questions: ['请补充就餐资料'] } })
    p.question.value = '取消配餐，换个话题，解释膳食纤维'; await p.sendQuestion()
    assert.equal(p.calls.filter(call => call.action === 'submit').at(-1).taskType, 'consultation')
    await p.newConversation(); await p.selectConversation(p.historyRow(main))
    assert.equal(p.task.value.taskType, 'consultation')
  } finally { p.dispose() }
})

for (const field of ['scope', 'threadId', 'requestId']) {
  test(`缓存special的${field}不匹配时保持已验证主咨询，不提交或创建历史任务`, async () => {
    const p = workflow()
    try {
      await p.load(); const main = p.conversationThreadId.value, conversation = p.conversationId.value
      p.question.value = '整理今天三餐'; await p.sendQuestion('reference_meal_preview')
      p.publish({ status: 'completed', result: { type: 'needs_input', questions: ['请补充资料'] } })
      const key = 'conversation-task:' + conversation, saved = p.scopedStorage.getStorageSync(key)
      assert.ok(saved)
      p.scopedStorage.setStorageSync(key, { ...saved, [field]: field === 'scope' ? 'another-session' : uuid(999) })
      await p.newConversation()
      const writes = p.calls.filter(call => call.action === 'submit' || call.action === 'create').length
      await p.selectConversation(p.historyRow(main))
      assert.equal(p.task.value.taskType, 'consultation')
      assert.equal(p.task.value.entry.thread_id, main)
      assert.equal(p.calls.filter(call => call.action === 'submit' || call.action === 'create').length, writes)
    } finally { p.dispose() }
  })
}

test('needs_input期间明确改变日期和家庭成员仍生成新选择，并支持后天', async () => {
  const p = workflow()
  try {
    await p.load(); p.question.value = '整理今天早餐'; await p.sendQuestion('reference_meal_preview')
    const original = p.calls.filter(call => call.action === 'submit').at(-1)
    p.publish({ status: 'completed', result: { type: 'needs_input', questions: ['请补充资料'] } })
    p.question.value = '请给全家安排明天晚餐'; await p.sendQuestion()
    const latest = p.calls.filter(call => call.action === 'submit').at(-1)
    assert.equal(latest.taskType, 'reference_meal_preview')
    assert.notEqual(latest.threadId, original.threadId)
    assert.equal(latest.selection.plan_date, '2026-10-29')
    assert.deepEqual(latest.selection.participant_ids, ['father', 'self'])
    assert.deepEqual(latest.selection.meal_types, ['dinner'])
    p.publish({ status: 'completed', result: { type: 'needs_input', questions: ['请补充资料'] } })
    const submitted = p.calls.filter(call => call.action === 'submit').length
    p.question.value = '请帮我安排后天三餐'; await p.sendQuestion()
    assert.equal(p.calls.filter(call => call.action === 'submit').length, submitted + 1)
    assert.equal(p.calls.filter(call => call.action === 'submit').at(-1).selection.plan_date,'2026-10-30')
  } finally { p.dispose() }
})

test('a new conversation immediately has its own empty welcome and creates a thread only on the first question', async () => {
  const p = workflow()
  try {
    await p.load(); assert.ok(p.messages.value.length > 0)
    const oldId = p.conversationId.value
    p.question.value = '上个会话未发送的草稿'
    await p.newConversation()
    const newId = p.conversationId.value
    assert.notEqual(newId, oldId); assert.match(newId, /^[0-9a-f-]{36}$/)
    assert.equal(p.conversationThreadId.value, ''); assert.deepEqual(p.messages.value, []); assert.equal(p.question.value, '')
    assert.equal(p.presentation.value.welcome, true); assert.equal(p.newConversationWelcome.value, true)
    assert.equal(p.calls.filter(call => call.action === 'create').length, 0)
    p.question.value = '我想了解规律早餐'
    await p.sendQuestion()
    const created = p.calls.filter(call => call.action === 'create')
    assert.equal(created.length, 1); assert.equal(created[0].options.conversationId, newId)
    assert.ok(p.conversationThreadId.value); assert.equal(p.conversationId.value, newId)
    assert.equal(p.messages.value.some(message => message.text === '合成的当前会话'), false)
    assert.equal(p.scopedStorage.getStorageSync(`conversation-summary:${member}:${p.conversationThreadId.value}`).title, '我想了解规律早餐')
  } finally { p.dispose() }
})

test('selecting another thread never merges conversations and restores the separate unsent text and photo draft', async () => {
  const p = workflow(), second = uuid(2)
  p.addThread(second, { messages: [{ id: 'second-private', role: 'user', text: '第二段会话的独立问题', createdAt: '2026-10-28T10:00:00+08:00' }] })
  try {
    await p.load(); const first = p.conversationThreadId.value
    p.question.value = '第一段的未发送草稿'; p.draftImage.value = { localPath: 'synthetic-first-photo' }; p.draftError.value = '合成图片读取提示'
    await p.selectConversation(p.historyRow(second))
    assert.deepEqual(p.messages.value.map(message => message.text), ['第二段会话的独立问题'])
    assert.equal(p.question.value, ''); assert.equal(p.draftImage.value, null)
    p.question.value = '第二段的未发送草稿'; p.draftImage.value = { localPath: 'synthetic-second-photo' }
    await p.selectConversation(p.historyRow(first))
    assert.deepEqual(p.messages.value.map(message => message.text), ['合成的当前会话'])
    assert.equal(p.question.value, '第一段的未发送草稿'); assert.equal(p.draftImage.value.localPath, 'synthetic-first-photo'); assert.equal(p.draftError.value, '合成图片读取提示')
    await p.selectConversation(p.historyRow(second))
    assert.equal(p.question.value, '第二段的未发送草稿'); assert.equal(p.draftImage.value.localPath, 'synthetic-second-photo')
    assert.equal(p.calls.filter(call => call.action === 'submit' || call.action === 'create').length, 0)
  } finally { p.dispose() }
})

for (const blocked of [{ status: 'running' }, { busy: true }, { submitUnknown: true, canRetry: true }]) {
  test(`an active or uncertain request blocks creating a new thread: ${JSON.stringify(blocked)}`, async () => {
    const p = workflow()
    try {
      await p.load(); const before = p.conversationId.value, callCount = p.calls.length, writes = p.writes.length
      p.question.value = '尚未确认结果的问题'; p.publish(blocked)
      await p.newConversation()
      assert.equal(p.conversationId.value, before); assert.equal(p.question.value, '尚未确认结果的问题')
      assert.equal(p.calls.length, callCount); assert.equal(p.writes.length, writes)
    } finally { p.dispose() }
  })
}

test('an earlier daily conversation stays readable but cannot submit, while a new conversation can continue', async () => {
  const p = workflow(), archived = uuid(3)
  p.addThread(archived, { businessDate: '2026-10-27', messages: [{ id: 'yesterday', role: 'user', text: '昨天每日咨询的合成记录', createdAt: '2026-10-27T09:00:00+08:00' }] })
  try {
    await p.load(); await p.selectConversation(p.historyRow(archived))
    assert.equal(p.conversationReadOnly.value, true); assert.ok(p.messages.value.some(message => message.text === '昨天每日咨询的合成记录'))
    p.question.value = '不能发送到昨天'; await p.sendQuestion()
    assert.equal(p.calls.filter(call => call.action === 'submit').length, 0); assert.equal(p.question.value, '不能发送到昨天'); assert.match(p.chatError.value, /已归档/)
    await p.newConversation(); assert.equal(p.conversationReadOnly.value, false)
    p.question.value = '在新的独立会话继续'; await p.sendQuestion()
    const submit = p.calls.find(call => call.action === 'submit'); assert.ok(submit); assert.notEqual(submit.threadId, archived)
  } finally { p.dispose() }
})

test('a standalone conversation created yesterday retains its complete history and accepts a follow-up today', async () => {
  const p = workflow(), standalone = uuid(4)
  p.addThread(standalone, { businessDate: null, messages: [{ id: 'standalone-yesterday', role: 'user', text: '独立会话昨天的问题', createdAt: '2026-10-27T11:00:00+08:00' },
    { id: 'standalone-today', role: 'assistant', text: '独立会话今天的回复', createdAt: '2026-10-28T09:00:00+08:00' }] })
  try {
    await p.load(); await p.selectConversation(p.historyRow(standalone))
    assert.equal(p.conversationReadOnly.value, false)
    assert.deepEqual(p.messages.value.map(message => message.text), ['独立会话昨天的问题', '独立会话今天的回复'])
    p.question.value = '沿用之前的记录再解释一下'; await p.sendQuestion()
    assert.equal(p.calls.find(call => call.action === 'submit').threadId, standalone)
    assert.equal(p.calls.filter(call => call.action === 'create').length, 0)
  } finally { p.dispose() }
})

test('a newly created standalone conversation resumes after the Beijing date changes without creating another thread', async () => {
  const p = workflow()
  try {
    await p.load(); await p.newConversation()
    p.question.value = '独立对话第一天的问题'; await p.sendQuestion()
    const conversationId = p.conversationId.value, threadId = p.conversationThreadId.value
    assert.equal(p.threads.get(threadId).businessDate, null)
    p.clock.day = nextDay(p.clock.day); p.hooks.hide(); await p.load()
    assert.equal(p.conversationId.value, conversationId); assert.equal(p.conversationThreadId.value, threadId); assert.equal(p.conversationReadOnly.value, false)
    assert.deepEqual(p.messages.value.map(message => message.text), ['独立对话第一天的问题', '合成回复 1'])
    p.question.value = '第二天沿着这个问题继续'; await p.sendQuestion()
    assert.equal(p.calls.filter(call => call.action === 'create').length, 1)
    assert.deepEqual([...new Set(p.calls.filter(call => call.action === 'submit').map(call => call.threadId))], [threadId])
  } finally { p.dispose() }
})

test('the first structured plan in a new conversation retains a consultation anchor that the conversation directory can reopen', async () => {
  const p = workflow()
  try {
    await p.load(); await p.newConversation()
    const conversationId = p.conversationId.value
    p.question.value = '请给我安排明天早餐，不放花生'
    await p.sendQuestion('reference_meal_preview')
    const anchor = p.conversationThreadId.value
    assert.ok(anchor, 'a plan-only first action still needs a primary consultation in the consultations directory')
    assert.equal(p.threads.get(anchor)?.taskType, 'consultation')
    assert.equal(p.scopedStorage.getStorageSync('conversation-index:' + anchor).id, conversationId)
    assert.ok(p.scopedStorage.getStorageSync('conversation-threads:' + conversationId).some(row => row.task_type === 'reference_meal_preview'))
    assert.equal(p.calls.filter(call => call.action === 'submit').length, 1, 'creating the anchor must not submit an extra AI question')
    await p.selectConversation(p.historyRow(p.identity.dailyThread))
    await p.selectConversation(p.historyRow(anchor))
    assert.equal(p.conversationId.value, conversationId)
    assert.deepEqual(p.messages.value.map(message => message.text), ['请给我安排明天早餐，不放花生', '合成回复 1'])
    assert.equal(p.calls.filter(call => call.action === 'submit').length, 1, 'reopening the conversation is read-only')
  } finally { p.dispose() }
})

test('a relative meal task preserves its self-owned conversation and both actors histories',async()=>{
  const p=workflow({relativeFirst:true,diners:['father']})
  try{
    await p.load();await p.newConversation()
    p.question.value='本人的咨询';await p.sendQuestion()
    const anchor=p.conversationThreadId.value,group=p.conversationId.value
    p.question.value='给父亲安排今天午餐';await p.sendQuestion('reference_meal_preview')
    assert.equal(p.calls.filter(call=>call.action==='submit').at(-1).memberId,relative)
    assert.equal(p.scopedStorage.getStorageSync('conversation-index:'+anchor).memberId,member)
    const receipt=p.scopedStorage.getStorageSync('homepage-chat-task:'+p.conversationId.value)
    assert.equal(receipt.memberId,member)
    assert.equal(receipt.taskMemberId,relative)
    await p.selectConversation(p.historyRow(p.identity.dailyThread));await p.selectConversation(p.historyRow(anchor))
    assert.equal(p.conversationId.value,group)
    assert.equal(p.messages.value.find(message=>message.text==='本人的咨询').memberId,member)
    assert.equal(p.messages.value.find(message=>message.text==='给父亲安排今天午餐').memberId,relative)
  }finally{p.dispose()}
})

test('a relative needs-input meal question reenters within its original conversation and task',async()=>{
  const p=workflow({relativeFirst:true,diners:['father']})
  try{
    await p.load();await p.newConversation();p.question.value='先保留本人的咨询';await p.sendQuestion()
    const group=p.conversationId.value,reference=uuid(900),request=uuid(901)
    p.addThread(reference,{memberId:relative,taskType:'reference_meal_preview',agent:'health-meal-planner'})
    p.dailyPlans.value[p.clock.day]={date:p.clock.day,status:'absent',version:0,meals:[],pending:{status:'needs_input',member_id:relative,thread_id:reference,request_id:request,questions:['合成待补充问题'],selection:{mode:'reference',family_id:'family-a',plan_date:p.clock.day,participant_ids:['father'],meal_types:['lunch'],daily_base_version:0}}}
    await p.resumePlanQuestion()
    assert.equal(p.scopedStorage.getStorageSync('homepage-chat-task:'+group).conversationId,group)
    await p.load()
    assert.equal(p.conversationId.value,group);assert.equal(p.task.value.taskType,'reference_meal_preview')
    assert.equal(p.task.value.entry.thread_id,reference)
    assert.ok(p.messages.value.some(message=>message.text==='先保留本人的咨询'))
    assert.equal(p.calls.filter(call=>call.action==='submit').length,1)
  }finally{p.dispose()}
})

test('a today-menu follow-up resumes its bound task even before a saved menu exists',async()=>{
  const p=workflow(),reference=uuid(910),request=uuid(911)
  try{
    await p.load()
    p.addThread(reference,{memberId:relative,taskType:'reference_meal_preview',agent:'health-meal-planner'})
    const pending={status:'needs_input',member_id:relative,thread_id:reference,request_id:request,questions:['合成待补充问题'],selection:{mode:'reference',family_id:'family-a',plan_date:p.clock.day,participant_ids:['father'],meal_types:['lunch'],daily_base_version:0}}
    await p.resumePlanQuestion({...pending,selection:{...pending.selection,family_id:'other-family'}})
    assert.equal(p.task.value.taskType,'consultation')
    await p.resumePlanQuestion(pending)
    assert.equal(p.task.value.entry.thread_id,reference)
    assert.equal(p.task.value.requestId,request)
    assert.equal(p.task.value.memberId,relative)
    assert.equal(p.calls.some(call=>call.action==='submit'),false)
  }finally{p.dispose()}
})

test('a late history read from the previous account cannot overwrite the new account view, draft or summary cache', async () => {
  const p = workflow(), second = uuid(2), accountB = uuid(9), delayed = deferred()
  p.addThread(second)
  try {
    await p.load()
    p.setSnapshot(async threadId => threadId === second ? delayed.promise : { messages: clone(p.threads.get(threadId).messages), runs: [] })
    const oldSelection = p.selectConversation(p.historyRow(second)); await flush()
    p.identity.scope = 'account-b'; p.identity.accountId = 'account-b'; p.identity.token = 'synthetic-b'; p.identity.householdId = 'family-b'; p.identity.dailyThread = accountB
    p.addThread(accountB, { businessDate: p.clock.day, messages: [{ id: 'account-b-message', role: 'user', text: '新账号当前的问题', createdAt: '2026-10-28T08:00:00+08:00' }] })
    await p.load(); p.question.value = '新账号尚未发送的草稿'
    delayed.resolve({ messages: [{ id: 'late-old-account', role: 'user', text: '必须丢弃的旧账号正文', createdAt: '2026-10-28T10:00:00+08:00' }], runs: [] })
    await oldSelection
    assert.deepEqual(p.messages.value.map(message => message.text), ['新账号当前的问题'])
    assert.equal(p.question.value, '新账号尚未发送的草稿'); assert.equal(p.conversationThreadId.value, accountB)
    assert.equal(p.writes.filter(write => write.scope === 'account-b').some(write => JSON.stringify(write.value).includes('必须丢弃的旧账号正文')), false)
  } finally { p.dispose() }
})

test('a thread invalidated during history loading recovers without restoring revoked late messages', async () => {
  const p = workflow(), second = uuid(2), delayed = deferred()
  p.addThread(second)
  try {
    await p.load()
    p.setSnapshot(async threadId => threadId === second ? delayed.promise : { messages: clone(p.threads.get(threadId).messages), runs: [] })
    const selection = p.selectConversation(p.historyRow(second)); await flush()
    p.publish({ invalidated: true, available: false, entry: null, error: '合成的资料来源失效' })
    assert.deepEqual(p.messages.value, [])
    delayed.resolve({ messages: [{ id: 'revoked-late-history', role: 'assistant', text: '不得重新显示的失效正文', createdAt: '2026-10-28T10:00:00+08:00' }], runs: [] })
    await selection
    await flush()
    assert.equal(p.entryReady.value,true)
    assert.equal(p.messages.value.some(message=>message.id==='revoked-late-history'),false)
    assert.equal(p.writes.some(write => JSON.stringify(write.value).includes('不得重新显示的失效正文')), false)
  } finally { p.dispose() }
})


test('meal suggestion cards use the same structured route as typed requests',async()=>{
  const p=workflow()
  try{
    await p.load()
    for(const prompt of CHAT_PROMPT_POOL.slice(0,6))await p.askPrompt(prompt)
    assert.equal(p.calls.filter(call=>call.action==='submit').length,6)
    assert.ok(p.calls.filter(call=>call.action==='submit').every(call=>call.taskType==='reference_meal_preview'))
    assert.equal(p.calls.some(call=>call.action==='startPlan'),false)
  }finally{p.dispose()}
})


test('selected history renders while continuation checks remain pending and sends stay blocked',async()=>{
 const gate=deferred(),second=uuid(401)
 const p=workflow({beforeOpen:async options=>{if(options.threadId===second)await gate.promise}})
 p.addThread(second,{messages:[{id:'fast-body',role:'user',text:'先显示的历史正文',createdAt:'2026-10-28T10:00:00+08:00'}]})
 let selection
 try{
  await p.load();selection=p.selectConversation(p.historyRow(second));await flush()
  assert.deepEqual(p.messages.value.map(m=>m.text),['先显示的历史正文'])
  assert.equal(p.historyLoading.value,false);assert.equal(p.continuationChecking.value,true)
  p.question.value='检查中不发送';await p.sendQuestion();assert.equal(p.calls.some(c=>c.action==='submit'),false)
  gate.resolve();await selection;assert.equal(p.continuationChecking.value,false);assert.equal(p.chatBusy.value,false)
 }finally{gate.resolve();await selection;p.dispose()}
})
test('a slow related history does not hold back already authorized main history',async()=>{
 const p=workflow(),second=uuid(402),child=uuid(403),gate=deferred()
 p.addThread(second);p.addThread(child,{taskType:'reference_meal_preview',agent:'health-meal-planner'})
 try{
  await p.load()
  p.setSnapshot(async id=>id===child?gate.promise:{messages:[{id:'main-visible',role:'user',text:'主咨询先显示',createdAt:'2026-10-28T10:00:00+08:00'}],runs:[],relatedThreads:[{thread_id:child,memberId:relative,task_type:'reference_meal_preview'}]})
  const selection=p.selectConversation(p.historyRow(second));await flush()
  assert.equal(p.messages.value[0].text,'主咨询先显示');assert.equal(p.historyLoading.value,true)
  gate.resolve({messages:[{id:'meal-history',role:'assistant',text:'关联餐单',createdAt:'2026-10-28T10:01:00+08:00',recordedMeals:[{id:'saved-receipt'}]}],runs:[]})
  await selection;assert.deepEqual(p.messages.value.map(m=>m.text),['主咨询先显示','关联餐单'])
  assert.equal(p.messages.value[1].memberId,relative);assert.equal(p.messages.value[1].recordedMeals[0].id,'saved-receipt')
 }finally{gate.resolve({messages:[],runs:[]});p.dispose()}
})
test('rapid selection ignores the previous conversation body and late continuation',async()=>{
 const second=uuid(404),third=uuid(405),gate=deferred()
 const p=workflow({beforeOpen:async options=>{if(options.threadId===second)await gate.promise}})
 p.addThread(second,{messages:[{id:'second',role:'user',text:'第二段',createdAt:'2026-10-28T10:00:00+08:00'}]})
 p.addThread(third,{messages:[{id:'third',role:'user',text:'第三段',createdAt:'2026-10-28T10:00:00+08:00'}]})
 try{
  await p.load();const old=p.selectConversation(p.historyRow(second));await flush()
  await p.selectConversation(p.historyRow(third));gate.resolve();await old
  assert.equal(p.conversationThreadId.value,third);assert.deepEqual(p.messages.value.map(m=>m.text),['第三段'])
  assert.equal(p.historyLoading.value,false);assert.equal(p.continuationChecking.value,false)
 }finally{gate.resolve();p.dispose()}
})
test('a continuation network error keeps authorized history visible and blocks submission',async()=>{
 const second=uuid(406),p=workflow({beforeOpen:async options=>{if(options.threadId===second)throw new Error('核对暂时超时')}})
 p.addThread(second,{messages:[{id:'safe-history',role:'user',text:'仍可阅读的正文',createdAt:'2026-10-28T10:00:00+08:00'}]})
 try{await p.load();await p.selectConversation(p.historyRow(second));assert.equal(p.messages.value[0].text,'仍可阅读的正文');assert.ok(p.continuationError.value);p.question.value='不能重复提交';await p.sendQuestion();assert.equal(p.calls.some(c=>c.action==='submit'),false)}finally{p.dispose()}
})


test('a continuation failure still allows starting a new independent conversation',async()=>{
 const second=uuid(407),p=workflow({beforeOpen:async options=>{if(options.threadId===second)throw new Error('核对失败')}})
 p.addThread(second)
 try{await p.load();await p.selectConversation(p.historyRow(second));assert.ok(p.continuationError.value);await p.newConversation();assert.equal(p.newConversationWelcome.value,true);assert.equal(p.continuationError.value,'');assert.equal(p.messages.value.length,0)}finally{p.dispose()}
})


for(const first of ['history','continuation'])test(`parallel recovery merges the same answer once: ${first}`,async()=>{
 const thread=uuid(9910),request=uuid(9911),gate=deferred();
 const p=workflow({beforeOpen:async options=>{if(first==='history'&&options.threadId===thread)await gate.promise}});
 p.addThread(thread,{taskSnapshot:{requestId:request,status:'completed',result:{type:'answer',text:'同一条答复',citations:[]}}});
 try{
  await p.load();p.setSnapshot(async()=>{if(first==='continuation')await gate.promise;return {messages:[{id:'server-answer',role:'assistant',requestId:request,text:'同一条答复',createdAt:'2026-10-28T10:00:00+08:00'}],runs:[]}});
  const selecting=p.selectConversation(p.historyRow(thread));await flush();gate.resolve();await selecting;
  const answers=p.messages.value.filter(m=>m.role==='assistant'&&m.requestId===request);
  assert.equal(answers.length,1);assert.equal(answers[0].threadId,thread);assert.equal(answers[0].id,'server-answer');
 }finally{gate.resolve();p.dispose()}
});

test('failed message exposes its own safe reason and restores only an empty draft without submitting',async()=>{
 const p=workflow();
 try{
  await p.load();const message={id:'failed',role:'user',text:'买菜怎样减少浪费？',status:'failed',requestId:uuid(9921),errorCode:'answer_finalization_required'};
  p.messages.value.push(message);p.messageStatus(message);
  const modal=p.calls.findLast(c=>c.action==='modal');assert.match(modal.content,/答复/);assert.equal(modal.confirmText,'编辑问题');
  modal.success({confirm:true});assert.equal(p.question.value,message.text);assert.equal(p.calls.some(c=>c.action==='submit'),false);
  p.question.value='保留新的草稿';p.messageStatus(message);p.calls.findLast(c=>c.action==='modal').success({confirm:true});assert.equal(p.question.value,'保留新的草稿');
 }finally{p.dispose()}
});


test('late failure modal cannot restore a private question after changing the account',async()=>{
 const p=workflow();try{
  await p.load();p.messageStatus({id:'old',role:'user',text:'旧账号问题',status:'failed'});
  const modal=p.calls.findLast(c=>c.action==='modal');p.identity.scope='another-account';modal.success({confirm:true});assert.equal(p.question.value,'');
 }finally{p.dispose()}
});

test('restored failed history uses its own code rather than the current task error',async()=>{
 const p=workflow(),thread=uuid(9930),request=uuid(9931);p.addThread(thread,{messages:[{id:'old-failure',role:'user',requestId:request,text:'旧问题',status:'failed',errorCode:'catalog_tool_required'}]});
 try{await p.load();await p.selectConversation(p.historyRow(thread));p.publish({requestId:uuid(9932),status:'failed',result:{type:'error',code:'budget_exceeded'}});p.messageStatus(p.messages.value.find(m=>m.id==='old-failure'));assert.match(p.calls.findLast(c=>c.action==='modal').content,/商品查询/)}finally{p.dispose()}
});


test('an empty anchor with revoked related history shows its notice instead of the new-chat home',async()=>{
 const p=workflow(),root=uuid(408),child=uuid(409)
 p.addThread(root)
 try{
  await p.load();p.setSnapshot(async id=>{if(id===child)throw Object.assign(new Error('denied'),{code:403});return {messages:[],runs:[],relatedThreads:[{thread_id:child,memberId:relative,task_type:'reference_meal_preview'}]}})
  await p.selectConversation(p.historyRow(root));await flush()
  assert.equal(p.messages.value.length,0);assert.equal(p.welcomeMounted.value,false);assert.equal(p.task.value.available,true)
 }finally{p.dispose()}
})


function automaticMenu({read:customRead,beforeOpen}={}){
 const date='2026-10-28',calls=[],timers=new Map(),storage=new Map()
 let plan={date,status:'absent',version:0,meals:[]},serial=0
 const config={day:()=>date,context:()=> 'account-a',
  read:async(family,day)=>{calls.push(['read',family,day]);return customRead?customRead():plan},
  storage:{getStorageSync:key=>storage.get(key),setStorageSync:(key,value)=>storage.set(key,value)},
  schedule:callback=>{timers.set(++serial,callback);return serial},cancel:id=>timers.delete(id),
  createFlow:()=>{
   let task={available:true,entry:{thread_id:'menu-only'}}
   return {getState:()=>task,
    async open(member,type,selection){calls.push(['open',member,type,selection]);if(beforeOpen)await beforeOpen()},
    async createEntry(){throw new Error('the existing menu entry must be reused')},
    async submit(){calls.push(['submit']);task={...task,requestId:'menu-task',status:'queued'};plan={...plan,pending:{status:'queued',request_id:'menu-task'}};return true},
    pause(){calls.push(['pause'])}}
  }}
 return {config,calls,timers,setPlan:value=>plan=value,
  ready:()=>({date,status:'ready',version:3,meals:['breakfast','lunch','dinner'].map(meal_type=>({meal_type,source:{kind:'reference',id:'menu-source'},meal:{dishes:[{name:meal_type}]}}))}),
  async tick(){const [id,callback]=timers.entries().next().value;timers.delete(id);await callback()}}
}

test('page entry generates the three meals before chat restoration finishes and keeps the task independent',async()=>{
 const menu=automaticMenu(),gate=deferred(),p=workflow({route:{},todayMenu:menu.config,beforeOpen:()=>gate.promise})
 try{
  const loading=p.load();await flush()
  assert.equal(p.entryReady.value,false)
  assert.equal(p.todayMenu.phase,'generating')
  assert.equal(menu.calls.filter(call=>call[0]==='submit').length,1)
  assert.deepEqual(menu.calls.find(call=>call[0]==='open')[3].meal_types,['breakfast','lunch','dinner'])
  assert.equal(p.calls.some(call=>call.action==='submit'),false)
  assert.equal(p.messages.value.length,0)
  gate.resolve();await loading;await flush()
  assert.equal(p.entryReady.value,true)
  assert.equal(menu.calls.filter(call=>call[0]==='submit').length,1)
 }finally{gate.resolve();p.dispose()}
})

test('opening and closing the today sheet does not restart automatic generation or stop its polling',async()=>{
 const menu=automaticMenu(),p=workflow({route:{},todayMenu:menu.config})
 try{
  await p.load();await flush()
  const reads=menu.calls.filter(call=>call[0]==='read').length
  p.shortcut('today');p.shortcut('today');p.shortcut('today')
  assert.equal(menu.calls.filter(call=>call[0]==='read').length,reads)
  assert.equal(menu.calls.filter(call=>call[0]==='submit').length,1)
  assert.equal(menu.timers.size,1)
  menu.setPlan(menu.ready());await menu.tick()
  assert.equal(p.todayMenu.phase,'ready');assert.equal(p.todayMenu.verified,true)
  assert.equal(p.todayMenu.plan.version,3)
  assert.strictEqual(p.dailyPlans.value['2026-10-28'],p.todayMenu.plan)
  assert.equal(menu.timers.size,0)
 }finally{p.dispose()}
})

test('entry reuses an existing menu and a returning page follows its existing task without resubmitting',async()=>{
 for(const existing of [false,true]){
  const menu=automaticMenu();if(existing)menu.setPlan(menu.ready())
  const p=workflow({route:{},todayMenu:menu.config})
  try{
   await p.load();await flush()
   assert.equal(menu.calls.filter(call=>call[0]==='submit').length,existing?0:1)
   p.hooks.hide();assert.equal(menu.timers.size,0);assert.equal(p.todayMenu.verified,false)
   p.hooks.show();await flush();await flush()
   assert.equal(menu.calls.filter(call=>call[0]==='submit').length,existing?0:1)
   assert.equal(p.todayMenu.phase,existing?'ready':'generating')
  }finally{p.dispose()}
 }
})

test('a hidden or disposed page discards a late menu read before generation or publication',async()=>{
 for(const action of ['hide','dispose']){
  const gate=deferred(),menu=automaticMenu({read:()=>gate.promise}),p=workflow({route:{},todayMenu:menu.config})
  try{
   await p.load();if(action==='hide')p.hooks.hide();else p.dispose()
   gate.resolve(menu.ready());await flush()
   assert.equal(p.todayMenu.plan,null)
   assert.equal(menu.calls.some(call=>call[0]==='submit'),false)
   assert.equal(menu.timers.size,0)
  }finally{gate.resolve(menu.ready());if(action!=='dispose')p.dispose()}
 }
})

test('menu details use the displayed plan version even when the chat cache differs',async()=>{
 const menu=automaticMenu();menu.setPlan(menu.ready())
 const p=workflow({route:{},todayMenu:menu.config})
 try{
  await p.load();await flush()
  const shown=p.todayMenu.plan,item=shown.meals[0]
  p.dailyPlans.value[shown.date]={...shown,version:99}
  p.openDailyMeal(item,shown.date,shown)
  p.openDailyDish({item,dishIndex:0},shown.date,shown)
  const pages=p.calls.filter(call=>call.action==='mealPage')
  assert.equal(pages.length,2)
  assert.equal(pages[0].target.plan.version,3);assert.equal(pages[1].target.plan.version,3)
  assert.equal(pages[1].options.dishIndex,0)
 }finally{p.dispose()}
})


test('a same-version optional chat read cannot interrupt regeneration of an incomplete saved menu',async()=>{
 const gate=deferred(),menu=automaticMenu({beforeOpen:()=>gate.promise})
 const partial={...menu.ready(),needs_regeneration:['dinner']};partial.meals=partial.meals.slice(0,2)
 menu.setPlan(partial)
 const p=workflow({route:{},todayMenu:menu.config,readDailyMealPlan:async()=>partial})
 try{
  await p.load();await flush()
  assert.equal(p.todayMenu.phase,'ready')
  assert.equal(menu.calls.filter(call=>call[0]==='open').length,1)
  gate.resolve();await flush()
  assert.equal(menu.calls.filter(call=>call[0]==='submit').length,1)
  assert.deepEqual(menu.calls.find(call=>call[0]==='open')[3].meal_types,['dinner'])
  assert.equal(menu.timers.size,1)
 }finally{gate.resolve();p.dispose()}
})

test('same-version source invalidation updates the verified menu without another generation',async()=>{
 const menu=automaticMenu();menu.setPlan(menu.ready())
 let current=menu.ready()
 const p=workflow({route:{},todayMenu:menu.config,readDailyMealPlan:async()=>current})
 try{
  await p.load();await flush()
  current={...current,meals:current.meals.slice(0,1),needs_regeneration:['lunch','dinner']}
  menu.setPlan(current)
  await p.loadDailyPlan(p.profile.value.householdId,'2026-10-28',p.currentEpoch(),'account-a');await flush()
  assert.equal(p.todayMenu.plan.meals.length,1)
  assert.deepEqual(p.todayMenu.plan.needs_regeneration,['lunch','dinner'])
  assert.equal(menu.calls.filter(call=>call[0]==='submit').length,0)
 }finally{p.dispose()}
})

for(const code of [403,404,409,410])test(`an authoritative meal access failure clears the shared menu and stops its owner: ${code}`,async()=>{
 const menu=automaticMenu();menu.setPlan(menu.ready())
 let denied=false
 const p=workflow({route:{},todayMenu:menu.config,readDailyMealPlan:async()=>{if(denied)throw Object.assign(new Error('访问已失效'),{code});return menu.ready()}})
 try{
  await p.load();await flush()
  assert.ok(p.todayMenu.plan);assert.equal(p.todayMenu.verified,true)
  denied=true
  await assert.rejects(p.loadDailyPlan(p.profile.value.householdId,'2026-10-28',p.currentEpoch(),'account-a',{verifyAccess:false}))
  assert.equal(p.dailyPlans.value['2026-10-28'],undefined)
  assert.equal(p.todayMenu.plan,null);assert.equal(p.todayMenu.verified,false)
  assert.equal(p.todayMenu.phase,'error');assert.equal(p.todayMenu.action,'refresh')
  assert.equal(menu.timers.size,0)
 }finally{p.dispose()}
})

test('an optional newer plan read does not replace the owner while missing meals are being submitted',async()=>{
 const gate=deferred(),menu=automaticMenu({beforeOpen:()=>gate.promise})
 let current={...menu.ready(),needs_regeneration:['dinner']};current.meals=current.meals.slice(0,2)
 menu.setPlan(current)
 const p=workflow({route:{},todayMenu:menu.config,readDailyMealPlan:async()=>current})
 try{
  await p.load();await flush()
  current={...current,version:4};menu.setPlan(current)
  await p.loadDailyPlan(p.profile.value.householdId,'2026-10-28',p.currentEpoch(),'account-a');await flush()
  assert.equal(menu.calls.filter(call=>call[0]==='open').length,1)
  gate.resolve();await flush()
  assert.equal(menu.calls.filter(call=>call[0]==='submit').length,1)
  assert.equal(menu.timers.size,1)
 }finally{gate.resolve();p.dispose()}
})

test('the initial optional read cannot interrupt sequential lunch and dinner generation for different diners',async()=>{
 const date='2026-10-28',timers=new Map(),calls=[]
 let serial=0
 const meal=type=>({meal_type:type,source:{id:'saved-'+type},members:[{id:type==='dinner'?'father':'self'}],meal:{dishes:[{name:type}]}})
 let plan={date,status:'ready',version:1,meals:[meal('breakfast')],needs_regeneration:['lunch','dinner'],regeneration_participants:{lunch:['self'],dinner:['father']}}
 const config={day:()=>date,context:()=> 'account-a',read:async()=>plan,
  schedule:fn=>{timers.set(++serial,fn);return serial},cancel:key=>timers.delete(key),
  createFlow:()=>{
   let selection,task={available:true,entry:{thread_id:uuid(920)}}
   return {getState:()=>task,pause(){},async open(member,type,value){selection=value;calls.push(value.meal_types)},
    async submit(){
     task={...task,requestId:uuid(921+calls.length),status:'completed'}
     plan={...plan,version:plan.version+1,meals:[...plan.meals,meal(selection.meal_types[0])],needs_regeneration:plan.needs_regeneration.filter(type=>!selection.meal_types.includes(type))}
     return true
    }}
  }}
 const p=workflow({route:{},todayMenu:config,readDailyMealPlan:async()=>plan})
 const tick=async()=>{const [key,callback]=timers.entries().next().value;timers.delete(key);await callback();await flush()}
 try{
  await p.load();await flush()
  assert.deepEqual(calls,[['lunch']]);assert.equal(timers.size,1)
  await tick();assert.deepEqual(calls,[['lunch'],['dinner']]);assert.equal(timers.size,1)
  await tick()
  assert.equal(p.todayMenu.plan.version,3);assert.deepEqual(p.todayMenu.plan.meals.map(item=>item.meal_type),['breakfast','lunch','dinner'])
  assert.equal(timers.size,0)
 }finally{p.dispose()}
})


test('rapid menu refresh clicks stay read-only and hidden pages cannot retry menu generation',async()=>{
 let failing=true,reads=0
 const gate=deferred(),menu=automaticMenu({read:()=>{reads++;if(failing)throw Object.assign(new Error('offline'),{code:503});return gate.promise}})
 const p=workflow({route:{},todayMenu:menu.config})
 try{
  await p.load();await flush();assert.equal(p.todayMenu.phase,'error')
  failing=false
  const before=reads;p.actTodayMenu();p.actTodayMenu()
  assert.equal(reads,before+1)
  gate.resolve({date:'2026-10-28',status:'absent',version:0,meals:[]});await flush()
  assert.equal(menu.calls.some(call=>call[0]==='submit'),false)
  assert.equal(p.todayMenu.action,'regenerate')
  p.hooks.hide();p.actTodayMenu();await flush()
  assert.equal(menu.calls.some(call=>call[0]==='submit'),false)
 }finally{gate.resolve(menu.ready());p.dispose()}
})


test('same-version task changes from chat refresh the shared menu while preserving the saved meals',async()=>{
 const menu=automaticMenu();let remote=menu.ready();menu.setPlan(remote)
 const p=workflow({route:{},todayMenu:menu.config,readDailyMealPlan:async()=>remote})
 try{
  await p.load();await flush();assert.equal(p.todayMenu.notice,'')
  remote={...remote,pending:{status:'running',request_id:'chat-task'}};menu.setPlan(remote)
  await p.reloadToday();await flush()
  assert.equal(p.todayMenu.pending.status,'running')
  assert.equal(p.todayMenu.plan.meals.length,3)
  assert.equal(menu.timers.size,1)
  remote={...remote,pending:null};menu.setPlan(remote)
  await p.reloadToday();await flush()
  assert.equal(p.todayMenu.pending,null);assert.equal(p.todayMenu.notice,'');assert.equal(menu.timers.size,0)
  assert.equal(menu.calls.some(call=>call[0]==='submit'),false)
 }finally{p.dispose()}
})

test('an available lunch is returned in the same conversation while another menu task runs',async()=>{
 const date='2026-10-28'
 const plan={date,status:'ready',version:1,meals:[{meal_type:'lunch',members:[{id:'self'},{id:'father'}],meal:{dishes:[{name:'西兰花炒虾仁'}]}}],pending:{status:'running',request_id:uuid(9901)}}
 const p=workflow({route:{},readDailyMealPlan:async()=>plan})
 try{
  await p.load();const conversation=p.conversationId.value
  p.question.value='今天午餐吃什么？';await p.sendQuestion()
  assert.equal(p.conversationId.value,conversation)
  assert.equal(p.calls.filter(c=>c.action==='submit').length,0)
  assert.equal(p.visibleMessages.value[0].status,'sent')
  assert.equal(p.visibleMessages.value[1].text,'这是已安排的餐单。')
  assert.deepEqual(p.visibleMessages.value[1].planMeals,['lunch'])
  assert.equal(p.chatError.value,'')
  assert.equal(p.question.value,'')
 }finally{p.dispose()}
})

test('a pending menu is followed in the current conversation and its completed plan updates the reply',async()=>{
 const date='2026-10-28'
 let plan={date,status:'absent',version:0,meals:[],pending:{status:'running',request_id:uuid(9902)}}
 const p=workflow({route:{},readDailyMealPlan:async()=>plan})
 try{
  await p.load();const conversation=p.conversationId.value
  p.question.value='今天午餐吃什么？';await p.sendQuestion()
  assert.equal(p.visibleMessages.value[0].status,'sent')
  assert.match(p.visibleMessages.value[1].text,/正在生成/)
  assert.equal(p.visibleMessages.value[1].planDate,date)
  assert.deepEqual(p.visibleMessages.value[1].planMeals,['lunch'])
  plan={date,status:'ready',version:1,meals:[{meal_type:'lunch',members:[{id:'self'}],meal:{dishes:[{name:'新午餐'}]}}],pending:null}
  await p.reloadToday()
  assert.equal(p.dailyPlans.value[date].meals[0].meal.dishes[0].name,'新午餐')
  assert.equal(p.visibleMessages.value[1].text,'这是目前已安排的餐单。')
  assert.equal(p.conversationId.value,conversation)
  assert.equal(p.calls.filter(c=>c.action==='submit').length,0)
  assert.equal(p.chatError.value,'')
  plan={...plan,pending:{status:'running',request_id:uuid(9907)}}
  await p.reloadToday()
  assert.equal(p.visibleMessages.value[1].text,'这是目前已安排的餐单。')
 }finally{p.dispose()}
})

test('a revision request during active planning preserves its question without another submit',async()=>{
 const date='2026-10-28'
 const plan={date,status:'ready',version:1,meals:[{meal_type:'lunch',members:[{id:'self'}],meal:{dishes:[{name:'原午餐'}]}}],pending:{status:'running',request_id:uuid(9904)}}
 const p=workflow({route:{},readDailyMealPlan:async()=>plan})
 try{
  await p.load();const conversation=p.conversationId.value
  p.question.value='请替换今天的午餐，清淡一点';await p.sendQuestion()
  assert.equal(p.conversationId.value,conversation)
  assert.equal(p.calls.filter(c=>c.action==='submit').length,0)
  assert.equal(p.question.value,'请替换今天的午餐，清淡一点')
  assert.match(p.chatError.value,/正在生成/)
 }finally{p.dispose()}
})

for(const status of [409,423])test(`a plan submit race ${status} follows the existing task without changing conversations`,async()=>{
 const date='2026-10-28'
 let plan={date,status:'absent',version:0,meals:[]}
 const p=workflow({route:{},readDailyMealPlan:async()=>plan,submitFailure:()=>{
  plan={...plan,pending:{status:'running',request_id:uuid(9903)}}
  return {status,code:status===409?'daily_plan_version_changed':'daily_plan_busy'}
 }})
 try{
  await p.load();const conversation=p.conversationId.value
  p.question.value='今天午餐吃什么？';await p.sendQuestion()
  assert.equal(p.conversationId.value,conversation)
  assert.equal(p.calls.filter(c=>c.action==='submit').length,1)
  assert.equal(p.visibleMessages.value.filter(m=>m.role==='user').length,1)
  assert.equal(p.visibleMessages.value[0].status,'sent')
  assert.match(p.visibleMessages.value[1].text,/正在生成/)
  assert.equal(p.task.value.taskType,'consultation')
  assert.equal(p.chatError.value,'')
  assert.equal(p.question.value,'')
 }finally{p.dispose()}
})

test('a followed menu keeps polling beyond ninety seconds and finishes its original reply',async()=>{
 const date='2026-10-28',timers=new Map()
 let serial=0,plan={date,status:'absent',version:0,meals:[],pending:{status:'running',request_id:uuid(9905)}}
 const p=workflow({route:{},readDailyMealPlan:async()=>plan,
  schedule:(fn,ms)=>{timers.set(++serial,{fn,ms});return serial},cancel:id=>timers.delete(id)})
 const tick=async()=>{
  const item=[...timers].find(([,timer])=>[2000,10000].includes(timer.ms))
  assert.ok(item,'a pending reply must retain a plan poll')
  timers.delete(item[0]);item[1].fn();await flush()
 }
 try{
  await p.load();await flush()
  p.question.value='今天午餐吃什么？';await p.sendQuestion()
  const conversation=p.conversationId.value
  for(let i=0;i<46;i++)await tick()
  assert.ok([...timers.values()].some(timer=>timer.ms===10000))
  plan={date,status:'ready',version:1,meals:[{meal_type:'lunch',members:[{id:'self'}],meal:{dishes:[{name:'长任务午餐'}]}}],pending:null}
  await tick()
  assert.equal(p.visibleMessages.value[1].text,'这是目前已安排的餐单。')
  assert.equal(p.conversationId.value,conversation)
  assert.equal([...timers.values()].some(timer=>[2000,10000].includes(timer.ms)),false)
  assert.equal(p.calls.filter(c=>c.action==='submit').length,0)
 }finally{p.dispose()}
})

test('a plan submit race stops its reply when the consultation becomes unavailable',async()=>{
 const date='2026-10-28'
 let plan={date,status:'absent',version:0,meals:[]}
 const options={route:{},readDailyMealPlan:async()=>plan,submitFailure:()=>{
  plan={...plan,pending:{status:'running',request_id:uuid(9906)}}
  options.available=false
  return {status:409,code:'daily_plan_version_changed'}
 }}
 const p=workflow(options)
 try{
  await p.load();p.question.value='今天午餐吃什么？';await p.sendQuestion()
  assert.equal(p.visibleMessages.value.some(message=>message.role==='assistant'),false)
  assert.equal(p.question.value,'今天午餐吃什么？')
 }finally{p.dispose()}
})

test('a menu completed during conflict recovery immediately resolves its pending reply',async()=>{
 const date='2026-10-28'
 let recovering=false,plan={date,status:'absent',version:0,meals:[]}
 const p=workflow({route:{},readDailyMealPlan:async()=>plan,
  beforeOpen:async()=>{
   if(recovering)p.dailyPlans.value[date]={date,status:'ready',version:1,meals:[{meal_type:'lunch',members:[{id:'self'}],meal:{dishes:[{name:'已完成午餐'}]}}],pending:null}
  },submitFailure:()=>{
   recovering=true;plan={...plan,pending:{status:'running',request_id:uuid(9908)}}
   return {status:409,code:'daily_plan_version_changed'}
  }})
 try{
  await p.load();p.question.value='今天午餐吃什么？';await p.sendQuestion()
  assert.equal(p.visibleMessages.value[1].text,'这是目前已安排的餐单。')
  assert.equal(p.messages.value[1].planPending,false)
  assert.equal(p.visibleMessages.value[0].status,'sent')
 }finally{p.dispose()}
})

function menuPlan(date='2026-10-28') {
 return {date,status:'ready',version:1,meals:['breakfast','lunch','dinner'].map((type,index)=>({
  meal_type:type,source:{kind:'reference',id:'menu-source',version:1},members:[{id:'self'}],
  meal:{dishes:[{dish_key:type,name:['鸡蛋羹','烤土豆','西兰花炒虾仁'][index]}]},
 })),purchase_options:[]}
}
function verifyMenu(p,plan=menuPlan()) {
 Object.assign(p.todayMenu,{date:plan.date,plan,verified:true,displayable:true,phase:'ready'})
 p.dailyPlans.value[plan.date]=plan
 return plan
}

test('meal entry displays only the selected meal and retains text and image drafts without submitting',async()=>{
 const p=workflow({route:{}})
 try{
  await p.load();const plan=verifyMenu(p)
  p.question.value='稍后再问的问题';p.draftImage.value={localPath:'synthetic-draft'}
  p.inlineTodayOpen.value=true
  const calls=p.calls.length
  await p.showTodayMeal(plan.meals[2])
  const view=p.messages.value.find(message=>message.menuView)
  assert.deepEqual(view.planMeals,['dinner'])
  assert.equal(p.mealViewText(view),'今天的晚餐安排了西兰花炒虾仁。')
  assert.equal(p.question.value,'稍后再问的问题')
  assert.equal(p.draftImage.value.localPath,'synthetic-draft')
  assert.equal(p.inlineTodayOpen.value,false)
  assert.equal(p.scrollTarget.value,'chat-bottom-anchor')
  assert.equal(p.reading.value.following,true)
  assert.equal(p.calls.length,calls)
  await p.showTodayMeal(plan.meals[2])
  assert.equal(p.messages.value.filter(message=>message.menuView).length,1)
  await p.showTodayMeal(plan.meals[0])
  assert.equal(p.messages.value.filter(message=>message.menuView).length,2)
 }finally{p.dispose()}
})

test('reselecting a meal moves its existing card after later messages and follows the bottom',async()=>{
 const p=workflow({route:{}})
 try{
  await p.load();const plan=verifyMenu(p)
  await p.showTodayMeal(plan.meals[2]);const dinner=p.messages.value.at(-1)
  const later={id:'later-question',role:'user',text:'之后的问题',createdAt:new Date().toISOString()}
  p.messages.value.push(later)
  await p.showTodayMeal(plan.meals[0]);const breakfast=p.messages.value.at(-1)
  p.rememberReading({following:false,scrollTop:0})
  assert.equal(p.reading.value.following,false)
  await p.showTodayMeal(plan.meals[2])
  assert.equal(p.messages.value.at(-1),dinner)
  assert.deepEqual(p.messages.value.slice(-3).map(m=>m.id),[later.id,breakfast.id,dinner.id])
  assert.equal(p.messages.value.filter(m=>m.menuView).length,2)
  assert.equal(p.scrollTarget.value,'chat-bottom-anchor')
  assert.equal(p.reading.value.following,true)
  assert.equal(p.latestAvailable.value,false)
  await p.showTodayMeal(plan.meals[2])
  assert.equal(p.messages.value.at(-1),dinner)
  assert.equal(p.messages.value.filter(m=>m.menuView).length,2)
  p.rememberReading({following:false,scrollTop:10})
  assert.equal(p.reading.value.following,false)
  assert.equal(p.scrollTarget.value,'')
 }finally{p.dispose()}
})

for(const cancel of ['hide','account','conversation','history','manual'])for(const tick of [1,2,3])test(`meal bottom jump is cancelled by ${cancel} at render wait ${tick}`,async()=>{
 let armed=false,waits=0
 const p=workflow({route:{},nextTick:async()=>{
  await nextTick()
  if(!armed||++waits!==tick)return
  if(cancel==='hide')p.hooks.hide()
  if(cancel==='account')p.identity.scope='another-account'
  if(cancel==='conversation')p.conversationId.value='another-conversation'
  if(cancel==='history')p.historyOpen.value=true
  if(cancel==='manual')p.rememberReading({following:false,scrollTop:0})
 }})
 try{
  await p.load();const plan=verifyMenu(p)
  p.scrollTarget.value='before-meal';armed=true
  await p.showTodayMeal(plan.meals[2])
  assert.equal(waits>=tick,true)
  assert.notEqual(p.scrollTarget.value,'chat-bottom-anchor')
 }finally{p.dispose()}
})

test('a viewed meal survives history reconciliation and follows the currently verified version',async()=>{
 const p=workflow({route:{entry:'conversation'}})
 try{
  await p.load();const plan=verifyMenu(p)
  await p.showTodayMeal(plan.meals[1])
  await p.restoreChat('consultation')
  const view=p.messages.value.find(message=>message.menuView)
  assert.ok(view)
  assert.equal(p.verifiedMealView(view).version,1)
  const updated=menuPlan();updated.version=2;updated.meals[1].meal.dishes=[{name:'番茄炒蛋'}]
  verifyMenu(p,updated)
  assert.equal(p.mealViewText(view),'今天的午餐安排了番茄炒蛋。')
  p.openDailyMeal(updated.meals[1],updated.date,p.verifiedMealView(view))
  assert.equal(p.calls.at(-1).action,'mealPage')
  assert.equal(p.calls.at(-1).target.plan.version,2)
  assert.equal(p.calls.at(-1).target.item.meal_type,'lunch')
  p.todayMenu.verified=false
  assert.equal(p.verifiedMealView(view).version,2)
  assert.equal(p.mealViewText(view),'今天的午餐安排了番茄炒蛋。')
  p.todayMenu.displayable=false
  assert.equal(p.verifiedMealView(view),null)
  assert.match(p.mealViewText(view),/核对/)
 }finally{p.dispose()}
})

test('meal entry rejects stale or inactive selections and isolates views across dates and identities',async()=>{
 const p=workflow({route:{}})
 try{
  await p.load();const plan=verifyMenu(p)
  p.todayMenu.displayable=false;await p.showTodayMeal(plan.meals[0])
  assert.equal(p.messages.value.some(message=>message.menuView),false)
  p.todayMenu.displayable=true
  await p.showTodayMeal({...plan.meals[0],source:{id:'obsolete',version:1}})
  assert.equal(p.messages.value.some(message=>message.menuView),false)
  p.voiceBusy.value=true;await p.showTodayMeal(plan.meals[0]);p.voiceBusy.value=false
  assert.equal(p.messages.value.some(message=>message.menuView),false)
  await p.showTodayMeal(plan.meals[0]);const view=p.messages.value.find(message=>message.menuView)
  p.clock.day='2026-10-29';assert.equal(p.verifiedMealView(view),null)
  p.clock.day='2026-10-28';p.identity.scope='other-account';assert.equal(p.verifiedMealView(view),null)
  p.identity.scope='account-a';p.conversationId.value='other-conversation';assert.equal(p.verifiedMealView(view),null)
 }finally{p.dispose()}
})

test('viewing a verified meal remains available while an unrelated AI reply is running',async()=>{
 const p=workflow({route:{}})
 try{
  await p.load();const plan=verifyMenu(p)
  p.publish({busy:true,status:'running',requestId:uuid(9990)})
  assert.equal(p.chatBusy.value,true)
  const submits=p.calls.filter(call=>call.action==='submit').length
  await p.showTodayMeal(plan.meals[2])
  assert.equal(p.messages.value.filter(message=>message.menuView).length,1)
  assert.equal(p.calls.filter(call=>call.action==='submit').length,submits)
 }finally{p.dispose()}
})


test('intent timeout preserves the question and does not submit a consultation or meal task',async()=>{
 const p=workflow({intentResponse:async()=>{throw Object.assign(new Error('请求超时，请重试'),{code:'NETWORK_ERROR'})}})
 try{
  await p.load();p.question.value='请安排后天午餐';await p.sendQuestion()
  assert.equal(p.question.value,'请安排后天午餐')
  assert.match(p.chatError.value,/超时/)
  assert.equal(p.calls.some(call=>call.action==='submit'),false)
  assert.equal(p.messages.value.findLast(message=>message.role==='user').status,'failed')
 }finally{p.dispose()}
})

test('stopping intent classification prevents a late classification from creating a task',async()=>{
 const gate=deferred(),p=workflow({intentResponse:()=>gate.promise})
 try{
  await p.load();p.question.value='请安排后天午餐';const pending=p.sendQuestion();await flush()
  assert.equal(p.sendPhase.value,'正在理解问题');p.stopQuestion()
  gate.resolve({route:'single_day_meal',action:'generate',business_date:'2026-10-30',meal_types:['lunch']});await pending
  assert.equal(p.calls.some(call=>call.action==='submit'),false)
  assert.equal(p.messages.value.findLast(message=>message.role==='user').status,'cancelled')
 }finally{p.dispose()}
})

test('switching account during intent classification ignores the late result',async()=>{
 const gate=deferred(),p=workflow({intentResponse:()=>gate.promise})
 try{
  await p.load();p.question.value='请安排后天午餐';const pending=p.sendQuestion();await flush()
  p.identity.scope='another-account'
  gate.resolve({route:'single_day_meal',action:'generate',business_date:'2026-10-30',meal_types:['lunch']});await pending
  assert.equal(p.calls.some(call=>call.action==='submit'),false)
  assert.equal(p.messages.value.some(message=>message.exclusivePlanEntry),false)
 }finally{p.dispose()}
})

test('multi-day handoff shows the exclusive plan entry without submitting a meal task',async()=>{
 const p=workflow()
 try{
  await p.load();p.question.value='安排一周三餐';await p.sendQuestion()
  assert.equal(p.calls.some(call=>call.action==='submit'),false)
  assert.equal(p.messages.value.at(-1).exclusivePlanEntry,true)
  assert.match(p.messages.value.at(-1).text,/21 天/)
  assert.equal(p.question.value,'')
  assert.equal(p.messages.value.findLast(message=>message.role==='user').status,'completed')
 }finally{p.dispose()}
})

test('chat source recovery keeps profile completion explicit and retains the original diners',async()=>{
 for(const failureAt of ['snapshot','flow','history404','profileChanged']){
  let fixed=false
  const menu=automaticMenu(),p=workflow({todayMenu:menu.config,profile:value=>{
   value.members.forEach(member=>{member.planningIssues=member.id==='father'&&!fixed?[{field:'height_cm',label:'身高',message:'请填写身高',section:'basic'}]:[];member.planningCanEdit=true})
   if(fixed)value.defaultDiners=['self']
  }})
  try{
   await p.load();await flush()
   assert.equal(p.todayMenu.action,'complete-profile')
   fixed=true
   if(['snapshot','history404'].includes(failureAt)){
    let fail=true
    p.setSnapshot(async()=>{if(fail){fail=false;throw Object.assign(new Error('来源已变化'),{code:failureAt==='history404'?404:410,businessCode:failureAt==='history404'?'':'source_invalidated'})}return{messages:[],runs:[]}})
   }else{
    p.flow.resume=async()=>{p.publish({invalidated:true,available:false,failureStatus:410,failureCode:failureAt==='profileChanged'?'profile_source_changed':'source_invalidated'});return false}
   }
   await p.refreshReturn();await flush();await flush()
   assert.equal(p.todayMenu.action,'continue-planning')
   assert.deepEqual(p.todayMenu.profileIssues,[])
   assert.equal(menu.calls.filter(call=>call[0]==='open'||call[0]==='submit').length,0)
   await p.actTodayMenu();await flush()
   assert.deepEqual(menu.calls.find(call=>call[0]==='open')[3].participant_ids,['father','self'])
   assert.equal(menu.calls.filter(call=>call[0]==='submit').length,1)
  }finally{p.dispose()}
 }
})

test('permission loss during profile return clears old diners and waits for an explicit new arrangement',async()=>{
 let fixed=false
 const menu=automaticMenu(),p=workflow({todayMenu:menu.config,profile:value=>{
  value.members.forEach(member=>{member.planningCanRead=!(fixed&&member.id==='father');member.planningIssues=member.id==='father'&&!fixed?[{field:'height_cm',label:'身高',message:'请填写身高',section:'basic'}]:[]})
  if(fixed)value.defaultDiners=['self']
 }})
 try{
  await p.load();await flush();assert.equal(p.todayMenu.action,'complete-profile');fixed=true
  let fail=true;p.setSnapshot(async()=>{if(fail){fail=false;throw Object.assign(new Error('不可读取'),{code:404})}return{messages:[],runs:[]}})
  await p.refreshReturn();await flush();await flush()
  assert.deepEqual(p.todayMenu.profileIssues,[]);assert.equal(p.todayMenu.action,'regenerate')
  assert.equal(menu.calls.some(call=>call[0]==='open'||call[0]==='submit'),false)
  await p.actTodayMenu();await flush()
  assert.deepEqual(menu.calls.find(call=>call[0]==='open')[3].participant_ids,['self'])
  assert.equal(menu.calls.filter(call=>call[0]==='submit').length,1)
 }finally{p.dispose()}
})


test('verified current menu starts swap reads and opens a loading sheet while chat restoration is unresolved',async()=>{
 const menu=automaticMenu(),gate=deferred(),calls=[];menu.setPlan(menu.ready())
 const p=workflow({route:{},todayMenu:menu.config,beforeOpen:()=>gate.promise,swap:{
  context:()=> 'account-a',family:()=> 'family-a',day:()=> '2026-10-28',
  send:options=>{calls.push(options);return new Promise(()=>{})},
 }})
 let loading
 try{
  loading=p.load();await flush();await flush()
  assert.equal(p.entryReady.value,false);assert.equal(p.todayMenu.verified,true)
  assert.equal(p.swapEnabled.value,true);assert.equal(calls.length,1)
  const firstPrefetched=calls[0].path.match(/meal_type=([^&]+)/)?.[1]
  const plan=p.todayMenu.plan
  const item=plan.meals.find(meal=>meal.meal_type!==firstPrefetched)||plan.meals[0],dish=item.meal.dishes[0]
  await p.showTodayMeal(item);await flush()
  assert.equal(calls.some(call=>call.path.includes(`meal_type=${item.meal_type}`)),true)
  const beforeOpenCount=calls.length
  p.openDishSwap({item,dish,plan})
  assert.equal(p.dishSwap.open,true);assert.equal(p.dishSwap.target.status,'loading')
  await flush();assert.equal(calls.length,beforeOpenCount+1)
  assert.match(calls.at(-1).path,new RegExp(`meal_type=${item.meal_type}&dish_key=`))
 }finally{gate.resolve();if(loading)await loading;p.dispose()}
})

test('swap prefetch stays paused while meal generation or pending plan task is active',async()=>{
 const menu=automaticMenu(),calls=[]
 const generatingPlan={...menu.ready(),pending:{status:'queued',request_id:'req-gen-1'}}
 menu.setPlan(generatingPlan)
 const p=workflow({route:{},todayMenu:menu.config,swap:{
  context:()=> 'account-a',family:()=> 'family-a',day:()=> '2026-10-28',
  send:options=>{calls.push(options);return new Promise(()=>{})},
 }})
 try{
  await p.load();await flush();await flush()
  assert.equal(p.todayMenu.verified,true)
  assert.equal(p.swapEnabled.value,false)
  assert.equal(calls.length,0)
  menu.setPlan({...menu.ready(),version:4,pending:null})
  await p.reloadToday();await flush();await flush()
  assert.equal(p.swapEnabled.value,true)
  assert.equal(calls.length,1)
 }finally{p.dispose()}
})
