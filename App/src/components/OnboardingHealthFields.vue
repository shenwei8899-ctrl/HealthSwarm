<script setup>
import { computed, ref } from 'vue'
import { diseaseOptions, preferenceGroups } from '../utils/health.js'

const props = defineProps({ member: { type: Object, required: true }, onboarding: Boolean })
const coreGoals = ['控糖', '控压', '控脂', '减脂', '增肌', '饮食均衡']
const coreTastes = ['清淡', '少油', '少盐', '不吃辣', '不限口味']
const healthStates = [
  { value: 'none', label: '没有已知基础病' },
  { value: 'set', label: '有基础病' },
]
const editor = ref(''), draft = ref([]), custom = ref('')
const extraGoals = computed(() => props.member.goals.filter(value => !coreGoals.includes(value)))
const extraTastes = computed(() => props.member.tastePreferences.filter(value => !coreTastes.includes(value)))
const editorTitle = computed(() => editor.value === 'goals' ? '其他饮食目标' : editor.value === 'cuisines' ? '菜系偏好' : '其他口味')
const extraOptions = computed(() => {
  const field = editor.value === 'goals' ? 'goals' : 'tastePreferences'
  const core = editor.value === 'goals' ? coreGoals : coreTastes
  return [...new Set([...preferenceGroups[field].items.filter(value => !core.includes(value) && !['其他', '自定义'].includes(value)), ...draft.value])]
})
const cuisineOptions = computed(() => [...new Set([...preferenceGroups.cuisines.items, ...(props.member.cuisines || []).filter(value => value && !['其他', '自定义'].includes(value))])])

function toggle(list, value) {
  const index = list.indexOf(value)
  if (index >= 0) { list.splice(index, 1); return }
  if (['不限口味', '不限菜系', '无特别要求'].includes(value)) list.splice(0, list.length)
  else for (let i = list.length - 1; i >= 0; i--) if (['不限口味', '不限菜系', '无特别要求'].includes(list[i])) list.splice(i, 1)
  list.push(value)
}
function setHealth(value) {
  props.member.healthStatus = value
  props.member.health = value === 'none' ? '没有已知基础病' : '用户自述'
}
function openExtras(field) {
  editor.value = field
  draft.value = [...(field === 'goals' ? extraGoals.value : field === 'cuisines' ? props.member.cuisines : extraTastes.value)]
  custom.value = ''
}
function addCustom() {
  const value = custom.value.trim()
  if (!value) return
  if (!draft.value.includes(value)) toggle(draft.value, value)
  custom.value = ''
}
function saveExtras() {
  if (editor.value !== 'cuisines') addCustom()
  if (editor.value === 'cuisines') { props.member.cuisines = draft.value.filter(value => value && !['其他', '自定义'].includes(value)); editor.value = ''; return }
  const field = editor.value === 'goals' ? 'goals' : 'tastePreferences'
  const core = editor.value === 'goals' ? coreGoals : coreTastes
  props.member[field] = [...new Set([...props.member[field].filter(value => core.includes(value)), ...draft.value])]
  if (editor.value === 'tastePreferences' && draft.value.some(value => !['不限口味', '无特别要求'].includes(value))) props.member[field] = props.member[field].filter(value => !['不限口味', '无特别要求'].includes(value))
  editor.value = ''
}
</script>

<template>
 <view class="health-fields" :class="{'onboarding-health':onboarding}">
  <view class="health-card" id="field-health">
    <text class="card-title">基础健康</text>
    <view class="health-options" role="radiogroup" aria-label="基础病情况">
      <button v-for="item in healthStates" :key="item.value" class="health-option" :class="{ chosen: member.healthStatus === item.value }" role="radio" :aria-checked="member.healthStatus === item.value" @click="setHealth(item.value)">
        <view class="radio-mark"><view v-if="member.healthStatus === item.value" /></view><text>{{ item.label }}</text>
      </button>
    </view>
    <view v-if="member.healthStatus === 'set'" class="condition-area">
      <text class="field-label">选择已知基础病，可多选</text>
      <view class="option-grid condition-grid"><button v-for="item in diseaseOptions" :key="item" :class="{ selected: member.conditions.includes(item) }" :aria-pressed="member.conditions.includes(item)" @click="toggle(member.conditions, item)">{{ item }}</button></view>
      <input v-if="member.conditions.includes('其他')" v-model="member.otherCondition" class="custom-input" placeholder="填写具体基础病" aria-label="具体基础病" />
    </view>
    <text v-if="member.healthStatus === 'set'" class="support-copy self-report">基础病信息为用户自述，不是平台确诊。</text>
  </view>

  <view class="health-card" id="field-goals">
    <view class="card-heading"><text class="card-title">饮食目标</text><text class="multiple-hint">必填 · 可多选</text></view>
    <view class="option-grid"><button v-for="item in coreGoals" :key="item" :class="{ selected: member.goals.includes(item) }" :aria-pressed="member.goals.includes(item)" @click="toggle(member.goals, item)">{{ item }}</button></view>
    <button class="other-row" @click="openExtras('goals')"><view><text>其他目标</text><text v-if="extraGoals.length" class="extra-summary">{{ extraGoals.join('、') }}</text></view><text class="chevron">›</text></button>
  </view>

  <view class="health-card" id="field-taste">
    <view class="card-heading"><text class="card-title">口味偏好</text><text class="multiple-hint">必填 · 可多选</text></view>
    <view class="option-grid"><button v-for="item in coreTastes" :key="item" :class="{ selected: member.tastePreferences.includes(item) }" :aria-pressed="member.tastePreferences.includes(item)" @click="toggle(member.tastePreferences, item)">{{ item }}</button><button :class="{ selected: extraTastes.length }" @click="openExtras('tastePreferences')">其他</button></view>
    <text v-if="extraTastes.length" class="extra-summary taste-summary">{{ extraTastes.join('、') }}</text>
  </view>

  <view class="health-card">
    <button class="cuisine-summary" @click="openExtras('cuisines')"><text class="cuisine-label">菜系偏好<text class="optional-label">可选</text></text><text class="cuisine-value" :class="{'cuisine-placeholder':!member.cuisines.length}">{{member.cuisines.length ? member.cuisines.join('、') : '请选择'}}</text><text class="chevron">›</text></button>
  </view>

 </view>
  <view v-if="editor" class="sheet-mask" :class="{'onboarding-extras':onboarding}" @click="editor = ''">
    <view class="sheet extras-sheet" @click.stop>
      <view class="sheet-heading"><view><text class="support-copy">{{ member.name }} · 可多选</text><text class="card-title">{{ editorTitle }}</text></view><button class="close-sheet" aria-label="关闭其他选项" @click="editor = ''">×</button></view>
      <view class="option-grid"><button v-for="item in editor === 'cuisines' ? cuisineOptions : extraOptions" :key="item" :class="{ selected: draft.includes(item) }" :aria-pressed="draft.includes(item)" @click="toggle(draft, item)">{{ item }}</button></view>
      <view v-if="editor !== 'cuisines'" class="custom-row"><input v-model="custom" class="custom-input" :placeholder="editor === 'goals' ? '补充饮食目标' : '补充口味偏好'" /><button @click="addCustom()">添加</button></view>
      <view class="sheet-actions"><button @click="editor = ''">取消</button><button class="selected" @click="saveExtras">保存</button></view>
    </view>
  </view>
</template>
<style scoped>
.health-card{padding:0;margin-bottom:20rpx;color:#25272d}.card-title{display:block;font-size:30rpx;font-weight:600;line-height:1.5}.card-heading{display:flex;align-items:center;justify-content:space-between;gap:12rpx;margin-bottom:14rpx}.multiple-hint{font-size:24rpx;color:#8790a2}.health-options{margin-top:12rpx;display:flex;flex-direction:column;gap:8rpx}.health-option{display:flex;align-items:center;gap:22rpx;width:100%;min-height:44px;padding:12rpx 24rpx;border:1rpx solid #e9ecf2;border-radius:16rpx;text-align:left;font-size:29rpx}.health-option.chosen{background:#f5f6f8;border-color:#f5f6f8}.radio-mark{width:32rpx;height:32rpx;flex-shrink:0;border:2rpx solid #b9c2d3;border-radius:50%;display:flex;align-items:center;justify-content:center}.chosen .radio-mark{background:#9677ba;border-color:#9677ba}.radio-mark view{width:12rpx;height:12rpx;border-radius:50%;background:#fff}
.option-grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12rpx}.option-grid button{display:flex;align-items:center;justify-content:center;min-width:0;min-height:44px;padding:10rpx 8rpx;border:1rpx solid #e6eaf1;border-radius:16rpx;font-size:28rpx;line-height:1.4;color:#4b556b;overflow-wrap:anywhere}.option-grid .selected{border-color:#c6b0dc;background:#f0eaf8;color:#8062a5}.other-row{display:flex;align-items:center;justify-content:space-between;width:100%;min-height:44px;padding:12rpx 4rpx;border-bottom:1rpx solid #edf0f5;text-align:left;color:#7c879e;font-size:27rpx;margin-top:4rpx}.other-row>view{min-width:0}.chevron{font-size:34rpx;color:#8592ac;flex-shrink:0}.extra-summary{display:block;color:#7e8798;font-size:25rpx;line-height:1.6;overflow-wrap:anywhere}.taste-summary{margin-top:12rpx}.cuisine-summary{display:flex;align-items:center;justify-content:space-between;gap:20rpx;width:100%;min-height:46px;padding:14rpx 22rpx;border:1rpx solid #e6eaf1;border-radius:18rpx;text-align:left;font-size:28rpx;color:#4b556b}.cuisine-label{flex-shrink:0;color:#343944}.optional-label{font-size:23rpx;color:#8790a2;margin-left:10rpx}.cuisine-value{flex:1;min-width:0;overflow-wrap:anywhere;text-align:right}.cuisine-placeholder{color:#8b94a6}.support-copy{display:block;font-size:24rpx;line-height:1.6;color:#858da0;margin-top:14rpx}.condition-area{margin-top:18rpx}.field-label{display:block;margin-bottom:12rpx;font-size:26rpx;color:#6f7a90}.custom-input{min-width:0;height:44px;padding:0 20rpx;background:#f7f8fa;border:1rpx solid #e9ecf2;border-radius:16rpx;font-size:28rpx;margin-top:14rpx}.condition-grid button{font-size:26rpx}
.extras-sheet{max-height:80vh;overflow-y:auto;border-radius:32rpx 32rpx 0 0}.sheet-heading{display:flex;justify-content:space-between;align-items:center;gap:20rpx;margin-bottom:26rpx}.sheet-heading .card-title{font-size:34rpx;font-weight:500}.sheet-heading .support-copy{margin:0 0 6rpx}.close-sheet{width:44px;height:44px;font-size:38rpx;color:#31343b}.custom-row{display:grid;grid-template-columns:minmax(0,1fr) 80rpx;align-items:center;gap:16rpx}.custom-row button{min-height:44px;font-size:28rpx;color:#8062a5;margin-top:14rpx}.sheet-actions{display:grid;grid-template-columns:1fr 1fr;gap:20rpx;margin-top:28rpx}.sheet-actions button{min-height:48px;border:1rpx solid #dfe4ee;border-radius:999rpx;font-size:30rpx}.sheet-actions .selected{background:#25262a;border-color:#25262a;color:#fff}
.onboarding-health .health-card{padding:18px;margin:0 0 13px;border:1px solid rgba(255,255,255,.96);border-radius:22px;background:linear-gradient(160deg,rgba(255,255,255,.87),rgba(255,255,255,.97));box-shadow:inset 0 1px 0 #fff,0 5px 20px rgba(57,64,104,.025);color:#43485e}.onboarding-health .card-title{font-weight:600;font-size:14px;color:#43485e}.onboarding-health .multiple-hint{font-size:10px;color:#959bb0}.onboarding-health .card-heading{margin-bottom:13px}.onboarding-health .health-options{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px;margin-top:13px}.onboarding-health .health-option{font-weight:600;display:flex;align-items:center;justify-content:center;gap:7px;min-height:46px;padding:10px 8px;border:1px solid #eceef5;border-radius:12px;background:#f7f8fc;color:#7c859e;font-size:12px;line-height:1.6}.onboarding-health .health-option.chosen{border-color:#d1c4e9;background:#f0ecfa;color:#7b66a9}.onboarding-health .radio-mark{width:14px;height:14px;border:1px solid #cbd0df}.onboarding-health .chosen .radio-mark{border-color:#9582bd;background:#9582bd}.onboarding-health .radio-mark view{width:5px;height:5px}
.onboarding-health .option-grid{gap:8px}.onboarding-health .option-grid button{font-weight:600;width:100%;min-height:44px;padding:10px 5px;border:1px solid #eceef5;border-radius:11px;background:#f7f8fc;color:#7d859e;font-size:12px;line-height:1.6}.onboarding-health .option-grid button.selected{border-color:#d1c4e9;background:#f0ecfa;color:#7b66a9}.onboarding-health .other-row{font-weight:500;min-height:44px;margin-top:7px;padding:8px 2px;border-bottom:0;color:#979cb0;font-size:11px;line-height:1.6}.onboarding-health .chevron{font-size:20px;color:#aaa3bf}.onboarding-health .health-card:last-child{padding:0}.onboarding-health .cuisine-summary{font-weight:600;min-height:57px;padding:14px 18px;gap:8px;border:0;font-size:12px;line-height:1.6}.onboarding-health .cuisine-label{color:#616b85}.onboarding-health .optional-label{margin-left:8px;color:#9a9fb3;font-size:10px}.onboarding-health .cuisine-value{font-weight:500;font-size:11px;color:#8781a0}.onboarding-health .cuisine-placeholder{color:#a0a6b9}.onboarding-health .support-copy,.onboarding-health .extra-summary{font-size:10px;color:#9097ad}.onboarding-health .field-label{font-weight:600;color:#8189a0;font-size:11px}.onboarding-health .custom-input{font-weight:600;font-size:12px}.onboarding-extras{background:rgba(49,51,86,.2)}.onboarding-extras .extras-sheet{border-radius:25px 25px 0 0}.onboarding-extras .sheet-actions .selected{background:#7964b2;border-color:#7964b2}

</style>
