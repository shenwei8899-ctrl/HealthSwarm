import { request } from './request.js'
import { loadCloudProfile } from './cloud-profile.js'
import { getSession, sessionRevision } from './session.js'
import { scopedStorage } from './storage.js'
import { newHealthRequestId } from './health-request-id.js'
import { birthDateError } from '../utils/member-age.js'

const dietaryKeys = ['healthStatus','conditions','otherCondition','allergyStatus','allergies','intoleranceStatus','intolerances','avoidanceStatus','avoidances','doctorStatus','clinicianGuidance','goals','cuisines','tastePreferences','flavors','recentNote','hypoglycemiaRisk','kidneyCondition']
const same = (a,b) => JSON.stringify(a) === JSON.stringify(b)
const number = (value, limit = 1000) => {
  if (value === '' || value == null) return null
  const result = Number(value)
  if (!Number.isFinite(result) || result <= 0 || result > limit) throw new Error('身高、体重须填写有效的正数。')
  return result
}

// Compare the selected member's draft, keeping every unedited source field intact.
export function memberProfileChanges(original, draft, source) {
  const changes = {}, dietary = { ...(source.profile?.dietary_details || {}) }
  for (const [field,key,convert] of [['sex','gender',v=>v==='女'?'female':v==='男'?'male':'unspecified'],['birth_date','birthDate',v=>v||null],['height_cm','height',v=>number(v,300)]]) {
    if (!same(original[key],draft[key])) changes[field] = convert(draft[key])
  }
  if (changes.sex === 'unspecified') throw new Error('请选择性别')
  if ('birth_date' in changes) {
    const issue = changes.birth_date ? birthDateError(changes.birth_date) : '请选择出生日期'
    if (issue) throw new Error(issue)
  }
  if ('height_cm' in changes && changes.height_cm == null) throw new Error('请填写身高')
  let dietaryChanged = false
  for (const key of dietaryKeys) if (!same(original[key],draft[key])) { dietary[key]=draft[key]; dietaryChanged=true }
  if (!same(original.weight, draft.weight)) {
    const weight = number(draft.weight)
    if (weight == null) throw new Error('请填写体重')
    if (Number(original.weight) !== weight) {
      dietary.statedWeightKg = weight
      dietaryChanged = true
    }
  }
  if (dietaryChanged) changes.dietary_details = dietary
  if (!same(original.goals,draft.goals)) changes.goal = draft.goals?.join('、') || null
  if (['allergyStatus','allergies'].some(k=>!same(original[k],draft[k]))) changes.allergens = draft.allergyStatus==='unknown'?null:draft.allergyStatus==='none'?[]:draft.allergies
  if (['avoidanceStatus','avoidances'].some(k=>!same(original[k],draft[k]))) changes.avoidances = draft.avoidanceStatus==='unknown'?null:draft.avoidanceStatus==='none'?[]:draft.avoidances
  if (['doctorStatus','clinicianGuidance'].some(k=>!same(original[k],draft[k]))) changes.doctor_instructions = draft.doctorStatus==='set'?draft.clinicianGuidance:null
  for (const key of Object.keys(changes)) if (!source.editable_fields?.includes(key)) throw new Error('当前资料字段不可修改，请重新读取权限。')
  return changes
}

function currentSession(familyId) {
  const revision=sessionRevision()
  if(!getSession()?.token||getSession()?.householdId!==familyId)throw Object.assign(new Error('账号或家庭已变化，请重新读取。'),{code:'SESSION_CHANGED'})
  return ()=>{if(sessionRevision()!==revision||getSession()?.householdId!==familyId)throw Object.assign(new Error('账号或家庭已变化，请重新读取。'),{code:'SESSION_CHANGED'})}
}

export async function readMemberProfile(id, { readOnly = false } = {}) {
  const profile=await loadCloudProfile(readOnly?{openConsultation:false,readConfiguration:false}:undefined),current=currentSession(profile.householdId)
  const {data}=await request({path:'/api/family/'+encodeURIComponent(profile.householdId)})
  current()
  const member=profile.members.find(m=>m.memberId===id||m.id===id),source=data.members?.find(m=>m.id===member?.id&&m.is_active)
  if(data.id!==profile.householdId||!member||!source)throw Object.assign(new Error('该成员已不可访问，请返回家庭档案核查。'),{code:404})
  if(source.version!==member.version)throw Object.assign(new Error('成员资料已变化，请重新读取后再编辑。'),{code:409})
  return {profile,member,source}
}

export async function readFamilyHealthBinding(personId) {
  const revision = sessionRevision()
  const profile = await loadCloudProfile({openConsultation:false,readConfiguration:false})
  if (sessionRevision() !== revision) throw Object.assign(new Error('账号或家庭已变化，请重新读取。'), {code:'SESSION_CHANGED'})
  currentSession(profile.householdId)()
  const member = profile.members.find(row => (row.memberId || row.id) === personId)
  if (!member?.healthMemberId) throw new Error('这位成员的健康服务尚不可用，请核对当前家庭档案。')
  return member.healthMemberId
}

export async function saveMemberProfile(familyId, source, original, draft, extraChanges={}, send=request) {
  const current=currentSession(familyId),path=`/api/family/${encodeURIComponent(familyId)}/members/${encodeURIComponent(source.id)}`
  const changes={...memberProfileChanges(original,draft,source),...extraChanges}
  if(Object.keys(changes).some(k=>!source.editable_fields?.includes(k)))throw new Error('当前字段不可修改')
  let savedProfile=false
  if(Object.keys(changes).length){await send({path,method:'PUT',data:{expected_version:source.version,profile:changes}});savedProfile=true;current()}
  if(draft.name!==original.name||!source.is_self&&draft.relation!==original.relation){
    try { await send({path:path+'/relationship',method:'PUT',data:{expected_version:source.relationship_version,name:draft.name,relationship:source.is_self?source.relationship:draft.relation}});current() }
    catch(error){if(savedProfile){error.partialSave=true;error.message='健康资料已保存，姓名或关系未确认保存。请重新读取后核对。'}throw error}
  }
}

export async function removeFamilyMember(familyId, memberId, relationshipVersion, send = request) {
  const current = currentSession(familyId)
  const { data } = await send({
    path: `/api/family/${encodeURIComponent(familyId)}/members/${encodeURIComponent(memberId)}/status`,
    method: 'PUT',
    data: { is_active: false, expected_version: relationshipVersion },
  })
  current()
  if (data?.id !== memberId || data.is_active !== false || data.relationship_version !== relationshipVersion + 1) {
    throw Object.assign(new Error('移出结果尚未确认'), { code: 'REMOVAL_UNCONFIRMED' })
  }
}

export async function readFamilyMemberStatus(familyId, memberId, send = request) {
  const current = currentSession(familyId)
  const { data } = await send({ path: '/api/family/' + encodeURIComponent(familyId) })
  current()
  if (data?.id === familyId && data.is_owner === true) {
    if (data.members?.some(row => row.id === memberId && row.is_active === true)) return 'active'
    if (data.inactive_members?.some(row => row.id === memberId && row.is_active === false)) return 'inactive'
  }
  throw new Error('无法核对这位成员的当前状态，请刷新家庭档案。')
}

export async function startMemberAnalysis(familyId, member, policy, purpose='consultation', send=request) {
  const current=currentSession(familyId),key=`member-analysis-pending:${familyId}:${member.id}:${purpose}`
  if(!policy?.processor||!policy?.policy_version)throw new Error('分析服务尚未配置，请稍后再试。资料仍可查看和修改。')
  const body={action:'start_analysis',member_id:member.id,expected_version:member.version,accepted:true,purpose,processor:policy.processor,policy_version:policy.policy_version}
  let pending=scopedStorage.getStorageSync(key)
  // 已重新读取并明确同意新版本时，提交新的确认；旧请求仍受服务端版本和政策校验。
  if(pending&&!same({...pending,client_request_id:undefined},body))pending=null
  if(!pending){pending={...body,client_request_id:newHealthRequestId()};scopedStorage.setStorageSync(key,pending)}
  try{
    const response=await send({path:`/api/family/${encodeURIComponent(familyId)}/miniapp-profile`,method:'POST',headers:{'Idempotency-Key':pending.client_request_id},data:pending})
    current();scopedStorage.setStorageSync(key,null);return response.data
  }catch(error){current();if(Number(error.code)<500&&Number(error.code)!==401)scopedStorage.setStorageSync(key,null);throw error}
}
