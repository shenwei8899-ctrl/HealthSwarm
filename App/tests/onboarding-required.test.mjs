import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { ref, reactive, computed, nextTick, watch, effectScope } from 'vue'
import { newMember, normalizeMember, normalizeProfile } from '../src/utils/profile.js'
import { dataWarnings } from '../src/utils/health.js'
import * as health from '../src/utils/health.js'
import { onboardingIssue } from '../src/utils/onboarding-validation.js'
import { canRestoreOnboardingDraft } from '../src/services/onboarding-draft.js'
import { processingDisclosure, processingPolicyKey } from '../src/utils/processing-disclosure.js'
import { resolveOnboardingReports } from '../src/services/report-entry.js'

function completeMember(id = 'self') {
  return { ...newMember(0), id, name: id, relation: id === 'self' ? '本人' : '家人', birthDate: '1995-01-01',
    gender: '女', height: 165, weight: 60, activityLevel: 'moderate',
    healthStatus: 'none', goals: ['饮食均衡'], tastePreferences: ['不限口味'], cuisines: ['不限菜系'],
    allergyStatus: 'none', intoleranceStatus: 'none', avoidanceStatus: 'none', doctorStatus: 'none' }
}

function page(members = [completeMember()], extras = {}) {
  const storage = new Map([['family-profile-v2', true]]), calls = { saves: [], redirects: [], toasts: [] }
  const profile = normalizeProfile({ householdId: 'synthetic-family', familyVersion: 1, usageMode: '家庭使用', members,
    defaultDiners: [members[0].id], goals: [], tastes: [] })
  profile.healthConfiguration={policy_version:'policy-1',consultation:{available:true,processor:'processor-a'},meal_plan:{available:true,processor:'processor-b'}}
  const deps = { ref, computed, nextTick, watch, newMember, normalizeMember, normalizeProfile, dataWarnings, onboardingIssue, canRestoreOnboardingDraft, processingDisclosure, processingPolicyKey,
    isMockMode: false, getProfile: () => structuredClone(profile), saveProfile() {}, backHome() {}, sessionRevision: () => 1, storageScope: () => '',
    storageContext: () => 'synthetic-scope', resolveOnboardingReports,
    scopedStorage: { getStorageSync: key => storage.get(key), setStorageSync: (key, value) => storage.set(key, value) },
    onLoad() {}, onShow() {}, onUnload() {}, onPageScroll() {}, loadCloudProfile: async () => profile, readCloudReportStatus: async () => 'empty',
    saveCloudProfile: async value => { calls.saves.push(JSON.parse(JSON.stringify(value))); return { ...value, onboarded: true } },
    saveOnboardingProfile: value => deps.saveCloudProfile(value),
    uni: { getStorageSync: key => storage.get(key), setStorageSync: (key, value) => storage.set(key, structuredClone(value)), pageScrollTo() {}, showToast: value => calls.toasts.push(value.title),
      showModal(options) { if(![processingDisclosure().title,'同意使用档案生成餐单？'].includes(options.title))throw new Error('Required fields must not be bypassable through a warning modal');options.success({confirm:true}) },
      navigateTo: value => { calls.redirects.push(value.url); calls.navigation = value; value.complete?.() },
      reLaunch: value => calls.redirects.push(value.url) }, ...extras }
  const script = readFileSync(new URL('../src/pages/onboarding/index.vue', import.meta.url), 'utf8')
    .match(/<script setup>([\s\S]*?)<\/script>/)[1].replace(/^import .*$/gm, '')
  const scope = effectScope()
  const value = scope.run(() => new Function('deps', `const {${Object.keys(deps).join(',')}}=deps;${script};return {profile,step,current,self,memberIndex,memberComplete,cloudLoaded,cloudLoading,cloudError,cloudErrorCode,recoverCloud,preserveProgress,next,mode,selectMember,readCloud,openReport};`)(deps))
  value.cloudLoaded.value = true; value.cloudLoading.value = false
  return { ...value, calls, storage, dispose: () => scope.stop() }
}

test('onboarding stages a report for a new member and uses only the saved mapping to open upload', async () => {
  const first = {...completeMember('self'), name:'同名成员'}
  const second = {...completeMember('2'), name:'同名成员'}
  const files = [{path:'wxfile://synthetic-report.pdf', name:'报告.pdf'}]
  const p = page([first,second], {saveOnboardingProfile:async (value, memberRefs) => {
    memberRefs({self:'stored-self','2':'stored-child'})
    return {...value,onboarded:true,members:[
      {...second,id:'stored-child',healthMemberId:'child-health-id'},
      {...first,id:'stored-self',healthMemberId:'self-health-id'},
    ]}
  }})
  try {
    p.step.value = 2; p.selectMember(second.id); p.openReport()
    assert.match(p.calls.navigation.url, /onboarding=select$/)
    p.calls.navigation.events.onboardingReportSelected({files})
    p.preserveProgress()
    assert.doesNotMatch(JSON.stringify([...p.storage]), /wxfile/)
    p.next(true); await nextTick()
    assert.match(p.calls.navigation.url, /onboarding=upload&memberId=child-health-id$/)
    let handoff
    p.calls.navigation.success({eventChannel:{emit(event, value){handoff={event,value}}}})
    assert.equal(handoff.event,'onboardingReport')
    assert.deepEqual(handoff.value.files,files)
    assert.equal(handoff.value.memberId,'child-health-id')
  } finally { p.dispose() }
})

test('a report can be skipped after file selection and a missing member mapping never guesses by name', async () => {
  const files = [{path:'wxfile://synthetic.pdf'}]
  const p = page()
  try {
    p.step.value = 2; p.openReport(); p.calls.navigation.events.onboardingReportSelected({files})
    p.next(false); await nextTick()
    assert.deepEqual(p.calls.redirects, ['/pages/health/vision?kind=report&onboarding=select','/pages/chat/index'])
    assert.equal(p.calls.saves.length,1)
    assert.deepEqual(resolveOnboardingReports(new Map([['2',files]]), [{id:'server-2',healthMemberId:'id'}], {}), [])
  } finally { p.dispose() }
})

const missing = [
  ['出生日期', m => m.birthDate = '', 0],
  ['性别', m => m.gender = '未填写', 0],
  ['身高', m => m.height = '', 0],
  ['体重', m => m.weight = '', 0],
  ['日常活动量', m => m.activityLevel = '', 0],
  ['已知基础病', m => m.healthStatus = 'unknown', 1],
  ['口味偏好', m => m.tastePreferences = [], 1],
  ['饮食目标', m => m.goals = [], 1],
  ['食物过敏', m => m.allergyStatus = 'unknown', 2],
  ['食物不耐受', m => m.intoleranceStatus = 'unknown', 2],
  ['饮食忌口', m => m.avoidanceStatus = 'unknown', 2],
  ['医生饮食要求', m => m.doctorStatus = 'unknown', 2],
]
for (const [label, mutate, step] of missing) {
  test(`formal final save rejects missing ${label} and opens its step`, async () => {
    const member = completeMember(); mutate(member)
    const p = page([member]); p.step.value = 2; p.next(); await nextTick()
    assert.equal(p.calls.saves.length, 0); assert.equal(p.calls.redirects.length, 0)
    assert.equal(p.step.value, step); assert.ok(p.calls.toasts.some(text => text.includes(label)))
    assert.notEqual(p.storage.get('frontend-onboarded-v1'), true); p.dispose()
  })
}

test('a complete explicit no-restriction profile finishes with body measurements and sex', async () => {
  const p = page(); p.next(); assert.equal(p.step.value, 1)
  p.next(); assert.equal(p.step.value, 2); p.next(); await nextTick()
  assert.equal(p.calls.saves.length, 1); assert.deepEqual(p.calls.redirects, ['/pages/chat/index'])
  assert.equal(p.calls.saves[0].members[0].height, 165)
  assert.equal(p.calls.saves[0].members[0].weight, 60)
  assert.equal(p.calls.saves[0].members[0].activityLevel, 'moderate')
  assert.equal(p.calls.saves[0].members[0].gender, '女'); p.dispose()
})

for (const cuisines of [[], ['不限菜系'], ['粤菜']]) {
  test(`onboarding preserves optional cuisine without inferring a preference: ${JSON.stringify(cuisines)}`, async () => {
    const member = completeMember(); member.cuisines = cuisines
    const p = page([member]); p.step.value = 1; p.next()
    assert.equal(p.step.value, 2); p.next(); await nextTick()
    assert.equal(p.calls.saves.length, 1)
    assert.deepEqual(p.calls.saves[0].members[0].cuisines, cuisines)
    assert.deepEqual(p.calls.redirects, ['/pages/chat/index']); p.dispose()
  })
}

for (const mutate of [
  m => { m.healthStatus = 'set'; m.conditions = [] },
  m => { m.healthStatus = 'set'; m.conditions = ['其他']; m.otherCondition = '  ' },
  m => { m.allergyStatus = 'set'; m.allergies = [] },
  m => { m.intoleranceStatus = 'set'; m.intolerances = ['  '] },
  m => { m.avoidanceStatus = 'set'; m.avoidances = [] },
  m => { m.doctorStatus = 'set'; m.clinicianGuidance = '  ' },
  m => m.birthDate = '2099-01-01',
  m => m.birthDate = '1995-02-30',
  m => m.goals = ['其他'],
  m => m.cuisines = ['其他'],
  m => m.cuisines = ['自定义'],
]) {
  test(`specific details and valid birthday are required: ${mutate.toString()}`, async () => {
    const member = completeMember(); mutate(member)
    const p = page([member]); p.step.value = 2; p.next(); await nextTick()
    assert.equal(p.calls.saves.length, 0); assert.ok(p.calls.toasts.length); p.dispose()
  })
}

test('personal mode cannot hide an incomplete retained member at final submission', async () => {
  const relative = completeMember('relative'); relative.tastePreferences = []
  const p = page([completeMember(), relative]); p.mode('个人使用'); p.step.value = 2; p.next(); await nextTick()
  assert.equal(p.calls.saves.length, 0); assert.equal(p.current.value.id, 'relative')
  assert.equal(p.profile.value.usageMode, '家庭使用'); assert.equal(p.step.value, 1); p.dispose()
})

test('a restored last-step draft rechecks earlier required fields', async () => {
  const p = page(); p.step.value = 2; p.profile.value.members[0].birthDate = ''
  p.next(); await nextTick(); assert.equal(p.calls.saves.length, 0); assert.equal(p.step.value, 0); p.dispose()
})

test('onboarding conflict recovery rereads current versions and requires a new explicit save', async () => {
  let reads=0
  const fresh=normalizeProfile({householdId:'synthetic-family',familyVersion:2,usageMode:'个人使用',members:[{...completeMember(),version:2}],defaultDiners:['self']})
  const p=page([completeMember()],{loadCloudProfile:async()=>{reads++;return fresh},saveCloudProfile:async()=>{throw Object.assign(new Error('档案已更新'),{code:409})}})
  p.step.value=2;p.next();await nextTick()
  p.recoverCloud();await new Promise(resolve=>setImmediate(resolve))
  assert.equal(reads,1);assert.equal(p.profile.value.familyVersion,2)
  assert.equal(p.calls.redirects.length,0);assert.match(p.cloudError.value,/重新|核对/)
  p.dispose()
})

test('onboarding authorization loss hides the form while preserving edits in the original scope',async()=>{
  const p=page([completeMember()],{saveCloudProfile:async()=>{throw Object.assign(new Error('用途授权已变化'),{code:403})}})
  p.step.value=2;p.profile.value.members[0].name='尚未保存的合成内容';p.next();await nextTick()
  assert.equal(p.cloudLoaded.value,false);assert.deepEqual(p.profile.value.members,[])
  assert.equal(p.storage.get('frontend-onboarding-progress-v1').profile.members[0].name,'尚未保存的合成内容')
  assert.equal(p.calls.redirects.length,0);p.dispose()
})

test('an earlier onboarding read cannot replace a newer family snapshot',async()=>{
  let resolveOld,reads=0
  const fresh=normalizeProfile({householdId:'synthetic-family',familyVersion:3,members:[completeMember()],defaultDiners:['self']})
  const p=page([completeMember()],{loadCloudProfile:()=>++reads===1?new Promise(resolve=>resolveOld=resolve):Promise.resolve(fresh)})
  const old=p.readCloud();await p.readCloud()
  resolveOld({...fresh,familyVersion:1});await old
  assert.equal(p.profile.value.familyVersion,3);p.dispose()
})

test('a completed save from an old session cannot mark the new account onboarded or navigate',async()=>{
  let revision=1,resolveSave
  const p=page([completeMember()],{sessionRevision:()=>revision,saveCloudProfile:()=>new Promise(resolve=>resolveSave=resolve)})
  p.step.value=2;p.next();revision=2;resolveSave({...p.profile.value,onboarded:true});await nextTick()
  assert.equal(p.cloudLoaded.value,false);assert.equal(p.storage.has('frontend-onboarded-v1'),false)
  assert.equal(p.calls.redirects.length,0);p.dispose()
})

test('onboarding stays on the form until the saved receipt then enters the ordinary AI homepage',async()=>{
 let resolveSave
 const p=page([completeMember()],{saveCloudProfile:()=>new Promise(resolve=>resolveSave=resolve)})
 p.step.value=2;p.next()
 assert.deepEqual(p.calls.redirects,[]);assert.notEqual(p.storage.get('frontend-onboarded-v1'),true)
 resolveSave({...p.profile.value,onboarded:true});await nextTick()
 assert.deepEqual(p.calls.redirects,['/pages/chat/index'])
 assert.equal(p.storage.get('frontend-onboarded-v1'),true);p.dispose()
})

function component(file, member, exposed) {
  const calls = { toasts: [], saved: 0 }
  const deps = { ...health, ref, computed, isMockMode: true,
    defineProps: () => ({ member, readOnly: false }), defineEmits: () => () => calls.saved++,
    uni: { showToast: value => calls.toasts.push(value.title) } }
  const script = readFileSync(new URL('../src/components/' + file, import.meta.url), 'utf8')
    .match(/<script setup>([\s\S]*?)<\/script>/)[1].replace(/^import .*$/gm, '')
  return { ...new Function('deps', `const {${Object.keys(deps).join(',')}}=deps;${script};return {${exposed}};`)(deps), calls }
}

test('lost login keeps onboarding edits in the original account scope and offers reauthentication', async () => {
  let prefix = 'account-a:family-a:'
  const p = page([completeMember()], { storageScope: () => prefix,
    saveCloudProfile: async () => { throw Object.assign(new Error('登录状态已失效，填写内容已保留'), { code: 401 }) } })
  prefix = 'guest:unassigned:'
  p.step.value = 2
  p.profile.value.members[0].name = '尚未提交的填写内容'
  p.next()
  await nextTick()
  assert.equal(p.cloudErrorCode.value, 401)
  assert.match(p.cloudError.value, /内容已保留/)
  const saved = p.storage.get('account-a:family-a:frontend-onboarding-progress-v1')
  assert.equal(saved.profile.members[0].name, '尚未提交的填写内容')
  assert.equal(p.storage.has('guest:unassigned:frontend-onboarding-progress-v1'), false)
  p.recoverCloud()
  assert.deepEqual(p.calls.redirects, ['/pages/index/index'])
  assert.equal(p.storage.get('account-a:family-a:frontend-onboarding-progress-v1').step, 2)
  p.dispose()
})

function cloudSaver(initialSession, onRequest = () => assert.fail('must not send a request')) {
  let session = initialSession, revision = 1
  const values = new Map(), requests = []
  const deps = {normalizeProfile,saveProfile(){},pendingInvitation:()=>null,getSession: () => session, sessionRevision: () => revision,
    scopedStorage: { getStorageSync: key => values.get(key), setStorageSync: (key, value) => values.set(key, value) },
    newHealthRequestId: () => 'original-idempotency-key', request: async options => { requests.push(options); return onRequest(options, () => { session = null; revision++ }) } }
  const source = readFileSync(new URL('../src/services/cloud-profile.js', import.meta.url), 'utf8').replace(/^import .*$/gm, '').replace(/export /g, '')
  const methods = new Function('deps', `const {${Object.keys(deps)}}=deps;${source};return {save:saveCloudProfile,input:cloudProfileInput}`)(deps)
  return { ...methods, values, requests }
}

test('profile saving rejects a missing login or changed household before preparing a write', async () => {
  const profile = { householdId: 'family-a', members: [], defaultDiners: [] }
  for (const session of [null, { accountId: '25', householdId: 'family-a' }]) {
    const h = cloudSaver(session)
    await assert.rejects(h.save(profile), error => error.code === 401 && /重新登录/.test(error.message))
    assert.equal(h.requests.length, 0)
    assert.equal(h.values.size, 0)
  }
  const changed = cloudSaver({ token: 'verified', accountId: '25', householdId: 'family-b' })
  await assert.rejects(changed.save(profile), error => error.code === 'SESSION_CHANGED')
  assert.equal(changed.requests.length, 0)
})

test('a lost profile response forwards the recovered member mapping from the original save', async () => {
  const profile = {householdId:'family-a', members:[completeMember()], defaultDiners:['self']}
  const memberRefs = {self:'confirmed-member'}
  let writes = 0, mapping
  const h = cloudSaver({token:'verified',accountId:'25',householdId:'family-a'}, options => {
    if (options.method === 'POST') {
      if (++writes === 1) throw Object.assign(new Error('保存响应超时'), {code:'NETWORK_ERROR'})
      return {data:{memberRefs}}
    }
    return {data:{...profile,source:'api',onboarded:true}}
  })
  await h.save(profile,{reviewOnly:true,onMemberRefs:refs=>{mapping=refs}})
  const [first,retry] = h.requests.filter(request=>request.method==='POST')
  assert.deepEqual(first,retry)
  assert.equal(first.data.onboarding_version,2)
  assert.equal(first.data.members[0].activity_level,'moderate')
  assert.deepEqual(mapping,memberRefs)
})

test('a save 401 keeps its authentication error and original recovery receipt after the transport clears login', async () => {
  const h = cloudSaver({ token: 'expired', accountId: '25', householdId: 'family-a' }, (options, clear) => {
    clear()
    throw Object.assign(new Error('登录已过期，请重新登录'), { code: 401 })
  })
  await assert.rejects(h.save({ householdId: 'family-a', members: [], defaultDiners: [] }), error => error.code === 401)
  assert.equal(h.requests.length, 1)
  assert.equal(h.values.get('cloud-onboarding-pending').data.client_request_id, 'original-idempotency-key')
})

test('household onboarding uses the server default scope while self editing remains explicitly restricted', () => {
  const h = cloudSaver(null)
  const profile = { householdId: 'family-a', familyVersion: 1, usageMode: '家庭使用',
    members: [completeMember('self'), completeMember('relative')], defaultDiners: ['self', 'relative'] }
  const owner = h.input(profile, 'original-request-id')
  assert.equal(Object.hasOwn(owner, 'scope'), false)
  assert.equal(owner.members.length, 2)
  const self = h.input({ ...profile, isOwner: false, selfMemberId: 'self' }, 'own-request-id')
  assert.equal(self.scope, 'self')
  assert.deepEqual(self.members.map(member => member.client_ref), ['self'])
  assert.deepEqual(self.default_diners, ['self'])
})

test('health and restriction controls offer only two explicit states without choosing a default', () => {
  const member = reactive(newMember(0))
  const healthFields = component('OnboardingHealthFields.vue', member, 'healthStates')
  const fields = component('MemberFields.vue', member, 'states')
  assert.deepEqual(healthFields.healthStates.map(value => value.value), ['none', 'set'])
  assert.deepEqual(fields.states.map(value => value.v), ['none', 'set'])
  assert.equal(member.healthStatus, 'unknown'); assert.equal(member.doctorStatus, 'unknown')
})

test('restriction editor requires an explicit state and rejects an empty doctor instruction', () => {
  const member = reactive(newMember(0))
  const p = component('MemberFields.vue', member, 'open,draft,save,editor')
  p.open('doctor'); p.save(); assert.equal(p.editor.value, 'doctor'); assert.equal(p.calls.saved, 0)
  p.draft.value.doctorStatus = 'set'; p.draft.value.clinicianGuidance = '  '
  p.save(); assert.equal(p.editor.value, 'doctor'); assert.equal(p.calls.saved, 0)
  p.draft.value.clinicianGuidance = '合成测试：少盐'; p.save()
  assert.equal(p.editor.value, ''); assert.equal(member.clinicianGuidance, '合成测试：少盐'); assert.equal(p.calls.saved, 1)
})

test('restriction selections remain drafts until saved and cancellation keeps the previous answer', () => {
  for (const [type, cfg] of Object.entries(health.restrictionFields)) {
    const member = reactive(normalizeMember(newMember(0)))
    const p = component('MemberFields.vue', member, 'open,draft,save,editor,toggle')
    const initialStatus = member[cfg.status]
    p.open(type)
    p.draft.value[cfg.status] = 'none'
    assert.equal(member[cfg.status], initialStatus)
    p.save()
    assert.equal(member[cfg.status], 'none')
    assert.equal(p.editor.value, '')
    p.open(type)
    p.draft.value[cfg.status] = 'set'
    p.toggle(p.draft.value[cfg.field], cfg.items[0])
    assert.equal(member[cfg.status], 'none')
    assert.deepEqual([...member[cfg.field]], [])
    p.save()
    assert.equal(member[cfg.status], 'set')
    assert.deepEqual([...member[cfg.field]], [cfg.items[0]])
    p.open(type)
    p.toggle(p.draft.value[cfg.field], cfg.items[1])
    p.editor.value = ''
    p.open(type)
    assert.deepEqual([...p.draft.value[cfg.field]], [cfg.items[0]])
    assert.equal(p.calls.saved, 2)
  }
})

test('other health goals stay unchanged on cancellation and only selected draft values are saved', () => {
  const member = reactive(completeMember())
  const original = [...member.goals]
  const p = component('OnboardingHealthFields.vue', member, 'openExtras,draft,editor,toggle,saveExtras')
  p.openExtras('goals')
  p.toggle(p.draft.value, '补充蛋白质')
  assert.deepEqual([...member.goals], original)
  p.editor.value = ''
  p.openExtras('goals')
  assert.deepEqual([...p.draft.value], [])
  p.toggle(p.draft.value, '补充蛋白质')
  p.saveExtras()
  assert.deepEqual([...member.goals], [...original, '补充蛋白质'])
  assert.equal(p.editor.value, '')
})

test('independent cuisine and taste selectors preserve each others answers', () => {
  const member = reactive(completeMember())
  member.cuisines = ['旧自定义菜系']
  const p = component('OnboardingHealthFields.vue', member, 'openExtras,draft,custom,saveExtras,toggle,cuisineOptions')
  // 15 项标准菜系已补齐，且不再允许新增自定义菜系；老用户已有旧自定义标签可见并可点击移除
  assert.ok(p.cuisineOptions.value.includes('陕西/西北菜'))
  assert.ok(p.cuisineOptions.value.includes('快手菜'))
  assert.ok(!p.cuisineOptions.value.includes('自定义'))
  assert.ok(p.cuisineOptions.value.includes('旧自定义菜系'))
  p.openExtras('cuisines')
  p.toggle(p.draft.value, '旧自定义菜系')
  p.toggle(p.draft.value, '陕西/西北菜')
  p.toggle(p.draft.value, '快手菜')
  p.custom.value = '合成自定义菜系'
  p.saveExtras()
  assert.deepEqual([...member.cuisines], ['陕西/西北菜', '快手菜'])
  assert.deepEqual([...member.tastePreferences], ['不限口味'])
  p.openExtras('tastePreferences'); p.custom.value = '合成自定义口味'; p.saveExtras()
  assert.deepEqual([...member.cuisines], ['陕西/西北菜', '快手菜'])
  assert.deepEqual([...member.tastePreferences], ['合成自定义口味'])
  p.toggle(member.cuisines, '不限菜系'); assert.deepEqual([...member.cuisines], ['不限菜系'])
  p.toggle(member.cuisines, '粤菜'); assert.deepEqual([...member.cuisines], ['粤菜'])
})


test('settling an old unconsented profile receipt never claims the new consent and edits were saved',async()=>{
 const old=normalizeProfile({householdId:'family-a',familyVersion:1,onboarded:true,source:'api',members:[completeMember()],defaultDiners:['self']})
 const profile={...structuredClone(old),analysisPolicy:{processor:'synthetic-current',policy_version:'dev-test'}};profile.members[0].name='new name'
 const posted=[]
 const h=cloudSaver({token:'synthetic',householdId:'family-a'},async o=>{
  if(o.method==='POST'){posted.push(structuredClone(o.data));return {data:{saved:true}}}
  if(o.path.endsWith('/configuration'))return {data:{policy_version:'dev-test',meal_plan:{available:true,processor:'synthetic-current'}}}
  return {data:structuredClone(old)}
 })
 const previous=h.input(old,'original-key');h.values.set('cloud-onboarding-pending',{path:'/api/family/family-a/miniapp-profile',data:previous})
 await assert.rejects(h.save(profile),e=>e.code===409&&e.businessCode==='previous_profile_submission_settled')
 assert.deepEqual(posted,[previous]);assert.equal(posted[0].analysis_consent,null);assert.equal(h.values.get('cloud-onboarding-pending'),null)
 const analysisConsent={...profile.analysisPolicy,purpose:'consultation'}
 await h.save(profile,{analysisConsent})
 assert.deepEqual(posted[1].analysis_consent,analysisConsent);assert.equal(posted[1].members[0].name,'new name')
})


test('self identity follows the stable member id when relationship labels or order change',()=>{
 const p=page([completeMember('relative'),completeMember('self')]);p.profile.value.selfMemberId='self';p.profile.value.members[1].relation='称呼已变';p.mode('个人使用');assert.equal(p.self.value.id,'self');assert.equal(p.current.value.id,'self');p.dispose()
})
test('cloud onboarding restores the selected member by id instead of a stale array index',async()=>{
 const p=page([completeMember('self'),completeMember('relative')]);p.selectMember('relative');p.preserveProgress();const draft=p.storage.get('frontend-onboarding-progress-v1');draft.memberIndex=0;p.storage.set('frontend-onboarding-progress-v1',draft);await p.readCloud();assert.equal(p.current.value.id,'relative');p.dispose()
})
test('per-step completion requires body measurements and identity',()=>{
 const p=page();assert.equal(p.memberComplete(p.current.value),true);p.current.value.birthDate='';assert.equal(p.memberComplete(p.current.value),false);p.dispose()
})

for(const [field,label,values] of [['height','身高',[' ',0,-1,'abc',301]],['weight','体重',[' ',0,-1,'abc',1001]]]){
 for(const value of values)test(`invalid ${field} ${JSON.stringify(value)} cannot be bypassed through a warning`,async()=>{
  const m=completeMember();m[field]=value;const p=page([m]);p.step.value=2;p.next();await nextTick()
  assert.equal(p.calls.saves.length,0);assert.equal(p.step.value,0);assert.ok(p.calls.toasts.some(x=>x.includes(label)));p.dispose()
 })
}

test('an individual draft cannot resume on a hidden relative',async()=>{
 const p=page([completeMember('self'),completeMember('relative')]);p.mode('个人使用');p.preserveProgress();const saved=p.storage.get('frontend-onboarding-progress-v1');saved.memberId='relative';saved.memberIndex=1;p.storage.set('frontend-onboarding-progress-v1',saved);await p.readCloud();assert.equal(p.current.value.id,'self');p.dispose()
})


test('invited edits persist separately, restore only the same saved version and leave household settings intact',async()=>{
 const server=normalizeProfile({householdId:'synthetic-family',selfMemberId:'relative',isOwner:false,familyVersion:1,
  invitationReviewPending:true,members:[{...completeMember('relative'),version:4}],defaultDiners:['relative']})
 const p=page(server.members,{loadCloudProfile:async()=>structuredClone(server)})
 p.storage.set('frontend-onboarding-progress-v1',{householdDraft:'preserve'})
 await p.readCloud();assert.equal(p.cloudError.value,'')
 p.profile.value.members[0].name='尚未提交的妈妈';p.step.value=1;await nextTick()
 assert.equal(p.storage.get('frontend-invited-onboarding-progress-v1:relative').profile.members[0].name,'尚未提交的妈妈')
 assert.deepEqual(p.storage.get('frontend-onboarding-progress-v1'),{householdDraft:'preserve'})
 await p.readCloud();assert.equal(p.current.value.name,'尚未提交的妈妈');assert.equal(p.step.value,1)
 server.members[0].version=5;server.members[0].name='云端新资料'
 await p.readCloud();assert.equal(p.current.value.name,'云端新资料')
 assert.ok(p.storage.get('frontend-invited-onboarding-progress-v1:relative:conflict'))
 p.dispose()
})

for (const config of [{}, {policy_version:'policy',consultation:{available:true,processor:'consultation-only'},meal_plan:{available:false}}]) {
 test('saving reaches ordinary home without available meal preparation: '+JSON.stringify(config),async()=>{
  const p=page();p.profile.value.healthConfiguration=config;p.step.value=2;p.next();await nextTick()
  assert.equal(p.calls.saves.length,1);assert.deepEqual(p.calls.redirects,['/pages/chat/index']);p.dispose()
 })
}
test('repeated clicks while the profile save is pending perform only one write',async()=>{
 let finish,writes=0
 const p=page([completeMember()],{saveCloudProfile:value=>{writes++;return new Promise(resolve=>finish=()=>resolve({...value,onboarded:true}))}})
 p.step.value=2;p.next();p.next();assert.equal(writes,1);assert.deepEqual(p.calls.redirects,[])
 finish();await nextTick();assert.deepEqual(p.calls.redirects,['/pages/chat/index']);p.dispose()
})
