<script setup>
import { computed, reactive, ref } from 'vue'
import { onLoad, onShow, onHide, onUnload } from '@dcloudio/uni-app'
import DietStageGoalForm from './components/DietStageGoalForm.vue'
import AppNavBar from '../../components/AppNavBar.vue'
import { createDietStageClient, currentStageWeek, stageWeekEnd, dietStageState, stageGoalOptions } from '../../services/diet-stage-client.js'
import { sessionRevision } from '../../services/session.js'

const state = reactive(dietStageState()), client = createDietStageClient({ state })
const route = ref({}), editor = ref(false), reviewOpen = ref(false), nextStage = ref(false)
const selected = ref([]), custom = ref(''), draft = ref(null), draftId = ref(''), editWeek = ref(null)
const historyOpen = ref(false)
const memberLabel = computed(() => value.value?.is_self ? '我的饮食安排' : (value.value?.name || '成员') + '的饮食安排')
const displayDay = day => day?.slice(5).replace('-', '.') || ''
const value = computed(() => state.value), stage = computed(() => value.value?.stage)
const week = computed(() => currentStageWeek(value.value))
const completed = computed(() => stage.value && (stage.value.status !== 'active' || value.value.today >= stage.value.review_on))
const readonly = computed(() => value.value?.can_edit === false || stage.value?.status === 'completed')
const goalOptions = computed(() => [...new Set([...stageGoalOptions, ...(value.value?.existing_goals || [])])])
const elapsed = computed(() => stage.value ? Math.max(1, Math.floor((Date.parse(value.value.today) - Date.parse(stage.value.starts_on)) / 86400000) + 1) : 0)
let loadedRevision = -1, active = false
onLoad(options => { route.value = options })
onShow(async () => {
  active = true
  if (loadedRevision !== sessionRevision()) {
    editor.value = false; draft.value = null; editWeek.value = null; selected.value = []; custom.value = ''
    await client.open(route.value.familyId || '', route.value.memberId || '')
    loadedRevision = sessionRevision()
  } else await client.reload()
  if (!active) return
  if (!stage.value && !selected.value.length && !custom.value) {
    selected.value = [...(state.pending?.data?.goals || value.value?.existing_goals || [])].slice(0, 2)
    custom.value = state.pending?.data?.note || ''
  }
  const jobs = value.value?.jobs || []
  const pending = jobs.find(job => job.status === 'pending')
  if (pending) { await showJob(pending.id); return }
  const savedDraft = jobs.find(job => job.kind === 'draft' && job.status === 'ready')
  if (savedDraft) {
    await showJob(savedDraft.id)
    if (!active || state.error || state.job?.status === 'ready') return
  }
  const latest = jobs.find(job => job.kind === 'review')
  if (latest) await showJob(latest.id)
})
onHide(() => { active = false; client.stop() })
onUnload(() => { active = false; client.discard() })
function begin(next = false) {
  nextStage.value = next; selected.value = [...(stage.value?.goals || value.value?.existing_goals || [])].slice(0, 2)
  custom.value = ''; draft.value = null; editor.value = true; draftId.value = ''
}
function consumeJob() {
  const job = state.job
  if (job?.status === 'ready' && job.kind === 'draft') {
    draft.value = JSON.parse(JSON.stringify(job.result)); draftId.value = job.id
    editor.value = true; nextStage.value = !!completed.value
  }
}
async function showJob(id) {
  await client.job(id); consumeJob()
  if (active && state.job?.kind === 'week' && state.job.status === 'ready') { state.refreshRequired = true; await client.reload() }
  if (active && state.job?.status === 'pending') client.poll(id, consumeJob)
}
async function generate(kind) {
  const submitted = await client.generate(kind, { goals: kind === 'draft' ? selected.value : [], note: kind === 'draft' ? custom.value.trim() : '' })
  if (active && submitted?.id) { await showJob(submitted.id); if (kind === 'review') reviewOpen.value = true }
}
async function save() {
  if (!draft.value?.goals.every(text => text.trim()) || !draft.value.actions.every(item => item.title.trim())) {
    return uni.showToast({ title: '请补充目标和行动内容', icon: 'none' })
  }
  const saved = await client.save(draft.value, draftId.value, { next: nextStage.value })
  if (saved?.saved) { editor.value = false; draft.value = null }
}
async function count(action, delta, toggle = false) {
  if (state.busy || readonly.value || completed.value) return
  const actions = week.value.actions.map(item => ({ ...item }))
  const target = actions.find(item => item.id === action.id)
  target.count = toggle ? (target.count >= target.target ? 0 : target.target) : Math.max(0, Math.min(target.target, target.count + delta))
  await client.saveWeek(week.value, actions)
}
function changeWeek() { editWeek.value = JSON.parse(JSON.stringify(week.value)) }
async function saveActions() {
  const saved = await client.saveWeek(week.value, editWeek.value.actions)
  if (saved?.saved) editWeek.value = null
}
async function retry() {
  const result = await client.retry()
  if (result?.id) await showJob(result.id)
  if (result?.saved) { editor.value = false; draft.value = null; editWeek.value = null }
}
function closeEditor() {
  if (state.busy) return
  editor.value = false; draft.value = null
}
async function openHistory(id = '') {
  await client.history(id)
  const job = value.value?.jobs?.find(item => item.kind === 'review')
  if (job) await showJob(job.id)
}
</script>
<template>
  <view class="stage-screen">
    <view class="stage-hero-wrap">
      <AppNavBar title="饮食目标与行动"><template #left><button class="stage-back" aria-label="返回" @click="uni.navigateBack()">‹</button></template></AppNavBar>
      <view v-if="!value && state.busy" class="stage-empty"><text>正在读取目标与行动…</text></view>
      <view v-if="!value && state.error" class="stage-error" role="alert"><text>{{state.error}}</text><button :disabled="state.busy" @click="retry">重新读取</button></view>

      <template v-if="value">
        <view class="stage-heading">
          <view class="stage-person"><text class="stage-avatar">{{value.is_self?'我':value.name?.slice(0,1)||'家'}}</text><text class="stage-member-label">{{memberLabel}}</text></view>
          <view class="stage-row stage-title-row">
            <text class="stage-title">{{stage?'把目标放进每一周':'接下来三个月，\n从一个小目标开始。'}}</text>
            <view v-if="stage&&!completed" class="stage-day"><text class="stage-day-dot"></text><text>第 {{elapsed}} 天</text></view>
          </view>
          <template v-if="!stage"><text class="stage-caption">不急着改变所有习惯。先找一两个你愿意坚持的方向。</text><text class="stage-duration">从今天开始，约三个月后一起回顾</text></template>
        </view>
        <view v-if="state.error" class="stage-error" role="alert"><text>{{state.error}}</text><button v-if="state.pending" :disabled="state.busy" @click="retry">恢复上次提交</button><button v-else :disabled="state.busy" @click="retry">{{state.recovery==='job'?'继续读取进度':'重新读取'}}</button></view>
        <view v-else-if="state.pending&&!state.busy" class="stage-notice"><text>暂时未收到上次提交的结果，恢复后即可继续。</text><button @click="retry">恢复提交结果</button></view>
        <view v-if="state.notice" class="stage-notice"><text>{{state.notice}}</text><button :disabled="state.busy" @click="retry">刷新页面</button></view>

        <view v-if="stage" class="stage-target">
          <view class="stage-row stage-target-head">
            <text class="stage-label">{{stage.status==='completed'?'已结束阶段':completed?'本阶段已到复盘时间':'本阶段目标'}}</text>
            <button v-if="!readonly && !completed" class="stage-link" :disabled="state.busy" @click="begin(false)">调整 ›</button>
          </view>
          <view class="stage-goals">
            <view v-for="(goal,i) in stage.goals" :key="i" class="stage-goal-pill" :class="'goal-tone-'+(i%3)">
              <text class="stage-goal-dot"></text>
              <text class="stage-goal-text">{{goal}}</text>
            </view>
          </view>
          <view class="stage-dates"><text>{{displayDay(stage.starts_on)}} — {{displayDay(stage.review_on)}} · 复盘</text><text>约三个月</text></view>
        </view>
      </template>
    </view>

    <view v-if="value" class="stage-sheet-body">
      <view class="stage-sheet-handle"></view>

      <view v-if="!stage" class="stage-start">
        <DietStageGoalForm v-model:selected="selected" v-model:note="custom" :options="goalOptions" :disabled="state.busy||readonly||!!state.pending||state.refreshRequired"/>
        <view v-if="state.job?.kind==='draft'&&['failed','stale'].includes(state.job.status)" class="stage-error">{{state.job.error}}</view>
        <view class="stage-start-footer"><button class="stage-primary" :disabled="state.busy||readonly||!!state.pending||state.refreshRequired||state.recovery==='job'||(state.job?.status==='pending'||state.recovery==='job')" @click="generate('draft')">{{state.busy?'正在提交…':(state.job?.status==='pending'||state.recovery==='job')?'正在整理建议…':'生成我的目标与行动'}}</button><text class="stage-caption">AI 帮你整理建议，由你确认开始</text></view>
      </view>

      <template v-if="stage">
        <view class="stage-row stage-sheet-head">
          <view class="stage-score-wrap">
            <text v-if="week" class="stage-score-num">{{week.completed}} / {{week.total}}</text>
            <text class="stage-block-title">{{completed?'行动记录':(week && week.total && week.completed>=week.total?'本周行动已完成':'本周行动')}}</text>
          </view>
          <button v-if="week && !readonly && !completed" class="stage-edit-pill" :disabled="state.busy" @click="changeWeek">调整清单</button>
        </view>

        <view v-if="week" class="stage-checklist">
          <view class="stage-week-box">
            <view class="stage-row stage-week-meta">
              <text>{{displayDay(week.starts_on)}} — {{stageWeekEnd(week.ends_on)}}</text>
              <text class="stage-week-count">完成 {{week.completed}} / {{week.total}}</text>
            </view>
            <view class="stage-progress"><view :style="{width:week.total ? (week.completed / week.total * 100)+'%' : '0%'}"/></view>
          </view>

          <view class="stage-actions-list">
            <view v-for="action in week.actions" :key="action.id" class="stage-action" :class="{'is-done':action.count>=action.target}">
              <button class="stage-check" :disabled="state.busy || readonly || completed" :aria-label="(action.count>=action.target?'撤销完成：':'完成：')+action.title" @click="count(action,0,true)">{{action.count>=action.target?'✓':''}}</button>
              <view class="stage-action-copy">
                <text class="stage-action-title">{{action.title}}</text>
                <view v-if="action.target>1" class="stage-action-meta">
                  <text>已完成 <text class="stage-meta-strong">{{action.count}} / {{action.target}}</text> 次</text>
                  <view v-if="action.count<action.target" class="stage-mini-bar"><view :style="{width:Math.min(100, (action.count / action.target * 100))+'%'}"/></view>
                </view>
                <view v-else-if="action.count>=action.target" class="stage-action-meta">
                  <text class="stage-meta-strong">已完成</text>
                </view>
              </view>
              <view v-if="action.target>1" class="stage-stepper">
                <button class="stepper-btn" :disabled="state.busy || readonly || completed || action.count===0" aria-label="撤销一次" @click="count(action,-1)">−</button>
                <text class="stepper-val">{{action.count}}</text>
                <button class="stepper-btn" :class="{'is-plus-active': !(state.busy || readonly || completed || action.count>=action.target)}" :disabled="state.busy || readonly || completed || action.count>=action.target" aria-label="记一次" @click="count(action,1)">＋</button>
              </view>
            </view>
          </view>
          <text class="stage-caption stage-small">完成后轻点勾选，也可以再次点击撤销。</text>
        </view>
        <view v-else-if="!completed" class="stage-soft-card"><text class="stage-caption">正在接续新一周的行动安排。</text><button v-if="!readonly" class="stage-secondary" :disabled="state.busy || state.refreshRequired || (state.job?.status==='pending'||state.recovery==='job')" @click="generate('week')">准备本周行动</button></view>
        <view v-else class="stage-soft-card"><text class="stage-caption">本阶段已结束，可展开下方历史清单回顾。</text></view>

        <view class="stage-soft-card stage-review">
          <button class="stage-review-toggle" :aria-expanded="reviewOpen" @click="reviewOpen=!reviewOpen"><view><text class="stage-block-title">阶段复盘</text><text class="stage-caption">AI 整理这段时间的变化与下一步建议</text></view><text class="stage-review-sign">{{reviewOpen?'−':'＋'}}</text></button>
          <view v-if="reviewOpen" class="stage-review-body">
            <template v-if="state.job?.kind==='review' && state.job?.status==='ready'">
              <text class="stage-label">总结截至 {{state.job.as_of}}</text><text class="stage-review-text">{{state.job.result.summary}}</text>
              <text v-for="(item,i) in state.job.result.observations" :key="'o'+i" class="stage-review-text">· {{item}}</text>
              <view v-if="state.job.reports?.length" class="stage-report"><text class="stage-label">报告中的变化</text><view v-for="item in state.job.reports" :key="item.code"><text>{{item.name}}{{item.supplemental?' · 阶段结束后补充':''}}</text><text>{{item.previous?.observed_at||'暂无上次结果'}} {{item.previous?.value_raw||''}} → {{item.current.observed_at}} {{item.current.value_raw}} {{item.current.unit_raw}}</text><text v-if="item.delta!==null">数值差 {{item.delta}}</text><text class="stage-caption">{{item.note}}</text></view></view>
              <text v-else class="stage-caption">暂无可对比的新报告，也可以先回顾饮食执行情况。</text>
              <text class="stage-label">下一步建议</text><text v-for="(item,i) in state.job.result.next_steps" :key="'n'+i" class="stage-review-text">· {{item}}</text>
            </template>
            <text v-else class="stage-caption">{{(state.job?.status==='pending'||state.recovery==='job')?'正在后台整理，离开后也会继续。':state.job?.error||'结合已有饮食记录、行动和相关对话，回顾这段时间。新体检报告不是必填项。'}}</text>
            <button class="stage-secondary" :disabled="state.busy || (state.job?.status==='pending'||state.recovery==='job') || state.refreshRequired || readonly" @click="generate('review')">{{state.job?.status==='ready'?'更新阶段总结':'整理阶段总结'}}</button>
            <button v-if="completed && stage.status==='active' && state.job?.kind==='review' && state.job?.status==='ready'" class="stage-primary" :disabled="state.busy || readonly" @click="begin(true)">确认复盘，制定下一阶段目标</button>
          </view>
        </view>

        <view v-if="value.weeks.length>1 || completed" class="stage-history"><button class="stage-link" :aria-expanded="historyOpen" @click="historyOpen=!historyOpen">历周行动 {{historyOpen?'−':'＋'}}</button><template v-if="historyOpen"><view v-for="item in value.weeks" :key="item.id" class="stage-old-week"><text>{{item.starts_on}} · 完成 {{item.completed}} / {{item.total}}</text><text v-for="action in item.actions" :key="action.id" :class="{'old-done':action.count>=action.target}">{{action.count>=action.target?'✓':'○'}} {{action.title}} {{action.target>1? action.count+'/'+action.target+'次':''}}</text></view></template></view>
      </template>

      <view v-if="value.history.length>1" class="stage-history"><text class="stage-label">历次阶段</text><button v-for="item in value.history" :key="item.id" class="stage-history-button" :disabled="state.busy" @click="openHistory(item.id)">{{item.starts_on}} · {{item.goals.join('、')}} ›</button><button class="stage-link" :disabled="state.busy" @click="openHistory()">返回当前阶段</button></view>
    </view>

    <view v-if="state.job?.status==='pending'" class="stage-working" role="status">正在整理{{state.job?.kind==='review'?'阶段复盘':'行动建议'}}…</view>
    <view v-if="editor || editWeek" class="stage-mask" @touchmove.stop.prevent>
      <view class="stage-sheet" role="dialog" aria-modal="true" :aria-label="editWeek?'调整行动清单':'制定阶段目标'">
        <view class="stage-modal-handle"></view>
        <view class="stage-row stage-sheet-heading">
          <view class="stage-sheet-title-wrap">
            <text class="stage-modal-title">{{editWeek?'调整行动清单':draft?'核对目标与行动':'选择本阶段方向'}}</text>
            <text class="stage-modal-sub">{{editWeek?'可直接修改行动内容、次数或增减条目':draft?'内容与次数均可直接点击微调':'先聚焦一两个重点，AI 会帮你拆成每周行动'}}</text>
          </view>
          <button class="stage-close" aria-label="关闭" :disabled="state.busy" @click="editWeek ? editWeek=null : closeEditor()">×</button>
        </view>
        <scroll-view scroll-y class="stage-sheet-scroll">
          <template v-if="editWeek">
            <view class="stage-modal-sec">
              <text class="stage-modal-sec-title">本周行动清单</text>
              <text class="stage-modal-sec-hint">点击文字或次数修改</text>
            </view>
            <view class="stage-action-group">
              <view v-for="(action,i) in editWeek.actions" :key="action.id||i" class="stage-draft-row">
                <text class="stage-idx-badge">{{i+1}}</text>
                <input v-model="action.title" class="stage-row-input" maxlength="200" placeholder="输入行动内容" placeholder-class="stage-input-placeholder"/>
                <picker :range="[1,2,3,4,5,6,7]" :value="action.target-1" @change="action.target=Number($event.detail.value)+1;action.count=Math.min(action.count,action.target)">
                  <view class="stage-freq-pill"><text>{{action.target}} 次 ▾</text></view>
                </picker>
                <button v-if="editWeek.actions.length>1" class="stage-row-remove" aria-label="移除" @click="editWeek.actions.splice(i,1)">×</button>
              </view>
            </view>
            <button v-if="editWeek.actions.length<5" class="stage-secondary stage-add-btn" @click="editWeek.actions.push({id:null,title:'',target:1,count:0})">＋ 添加行动</button>
          </template>
          <template v-else-if="draft">
            <view v-if="draft.reason" class="stage-ai-reason">
              <text class="stage-ai-badge">AI 建议</text>
              <text class="stage-ai-text">{{draft.reason}}</text>
            </view>
            <view class="stage-modal-sec">
              <text class="stage-modal-sec-title">本阶段目标</text>
              <text class="stage-modal-sec-hint">可点击修改</text>
            </view>
            <view class="stage-goal-fields">
              <view v-for="(_,i) in draft.goals" :key="i" class="stage-goal-field" :class="'goal-tone-'+(i%3)">
                <text class="stage-goal-dot"></text>
                <input v-model="draft.goals[i]" class="stage-goal-input" maxlength="80" placeholder="目标内容" placeholder-class="stage-input-placeholder"/>
                <text class="stage-edit-mark">✎</text>
              </view>
            </view>
            <view class="stage-modal-sec">
              <text class="stage-modal-sec-title">第一周行动建议</text>
              <text class="stage-modal-sec-hint">点击文字或次数修改</text>
            </view>
            <view class="stage-action-group">
              <view v-for="(action,i) in draft.actions" :key="i" class="stage-draft-row">
                <text class="stage-idx-badge">{{i+1}}</text>
                <input v-model="action.title" class="stage-row-input" maxlength="200" placeholder="行动内容" placeholder-class="stage-input-placeholder"/>
                <picker :range="[1,2,3,4,5,6,7]" :value="action.target-1" @change="action.target=Number($event.detail.value)+1">
                  <view class="stage-freq-pill"><text>{{action.target}} 次 ▾</text></view>
                </picker>
              </view>
            </view>
            <text class="stage-modal-footnote">确认后生效。正在执行的当周清单会保留，可再单独调整。</text>
          </template>
          <template v-else>
            <DietStageGoalForm v-model:selected="selected" v-model:note="custom" :options="goalOptions" :disabled="state.busy||!!state.pending"/>
          </template>
          <view v-if="state.error" class="stage-error"><text>{{state.error}}</text><button v-if="state.pending||state.recovery" :disabled="state.busy" @click="retry">{{state.pending?'恢复提交结果':'继续读取进度'}}</button></view>
          <text v-if="state.job?.status==='failed' || state.job?.status==='stale'" class="stage-error">{{state.job.error}}</text>
        </scroll-view>
        <button class="stage-primary stage-sheet-submit" :disabled="state.busy || (state.job?.status==='pending'||state.recovery==='job') || !!state.pending" @click="editWeek ? saveActions() : draft ? save() : generate('draft')">{{state.busy?'正在处理…':editWeek?'保存行动清单':draft?(nextStage?'确认并开始下一阶段':'确认目标与行动'):'生成目标与行动建议'}}</button>
      </view>
    </view>
  </view>
</template>
<style scoped>
.stage-screen {
  min-height: 100vh;
  box-sizing: border-box;
  display: flex;
  flex-direction: column;
  color: #362e49;
  background:
    radial-gradient(ellipse at 92% 8%, #e8d6fb 0%, transparent 48%),
    radial-gradient(ellipse at 6% 14%, #d6e4ff 0%, transparent 45%),
    linear-gradient(155deg, #cfdcfa 0%, #e4d5f8 46%, #efe8fa 100%);
}
.stage-hero-wrap {
  padding: 0 20px 18px;
  box-sizing: border-box;
}
.stage-back {
  width: 44px;
  height: 44px;
  font-size: 30px;
  color: #4f4663;
  background: transparent;
  padding: 0;
  line-height: 44px;
}
.stage-heading {
  padding: 10px 0 4px;
}
.stage-person {
  display: flex;
  align-items: center;
  gap: 7px;
  color: #6d5f84;
  font-size: 12px;
}
.stage-avatar {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 24px;
  height: 24px;
  border-radius: 8px;
  background: linear-gradient(145deg, #b88ffa, #8350db);
  color: #ffffff;
  font-size: 11px;
  font-weight: 600;
  box-shadow: 0 3px 8px rgba(131, 80, 219, 0.24);
}
.stage-member-label {
  font-size: 12px;
  color: #6d5f84;
  font-weight: 500;
}
.stage-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
.stage-title-row {
  align-items: flex-end;
  margin-top: 8px;
}
.stage-title {
  display: block;
  white-space: pre-line;
  font-size: 24px;
  font-weight: 700;
  line-height: 1.35;
  letter-spacing: -0.4px;
  color: #322945;
}
.stage-day {
  flex: none;
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 5px 11px;
  border-radius: 999px;
  background: rgba(255, 255, 255, 0.78);
  border: 1px solid rgba(255, 255, 255, 0.95);
  color: #744db2;
  font-size: 12px;
  font-weight: 600;
  line-height: 1.3;
}
.stage-day-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: #8e5ce6;
  display: inline-block;
}
.stage-caption,
.stage-label {
  display: block;
  font-size: 12px;
  line-height: 1.7;
  color: #786a8e;
}
.stage-duration {
  display: block;
  color: #84749c;
  font-size: 11px;
  margin-top: 10px;
  line-height: 1.7;
}

/* Top Glass Goal Card */
.stage-target {
  margin-top: 14px;
  padding: 14px 16px;
  border-radius: 20px;
  background: rgba(255, 255, 255, 0.78);
  border: 1px solid rgba(255, 255, 255, 0.96);
  backdrop-filter: blur(14px);
  box-shadow: 0 6px 20px rgba(90, 68, 130, 0.06);
}
.stage-target-head {
  min-height: 24px;
}
.stage-link {
  min-height: 36px;
  padding: 4px 2px;
  background: transparent;
  color: #794ec2;
  font-size: 12px;
  font-weight: 600;
  line-height: 1.5;
  margin: 0;
}
.stage-goals {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 10px;
}
.stage-goal-pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 6px 12px;
  border-radius: 11px;
  background: #ffffff;
  box-shadow: 0 2px 8px rgba(84, 62, 122, 0.06);
}
.stage-goal-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  flex-shrink: 0;
  background: #dd9658;
}
.goal-tone-1 .stage-goal-dot {
  background: #4eb392;
}
.goal-tone-2 .stage-goal-dot {
  background: #8e5ce6;
}
.stage-goal-text {
  font-size: 14px;
  font-weight: 600;
  color: #372e4a;
  line-height: 1.4;
}
.stage-dates {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  margin-top: 12px;
  padding-top: 10px;
  border-top: 1px solid rgba(130, 108, 168, 0.14);
  font-size: 11px;
  color: #6d5e85;
}

/* Bottom White Sheet */
.stage-sheet-body {
  flex: 1;
  background: rgba(255, 255, 255, 0.97);
  border-top: 1px solid #ffffff;
  border-radius: 28px 28px 0 0;
  padding: 14px 18px calc(36px + env(safe-area-inset-bottom));
  box-sizing: border-box;
  box-shadow: 0 -10px 28px rgba(90, 68, 128, 0.06);
}
.stage-sheet-handle {
  width: 34px;
  height: 4px;
  border-radius: 999px;
  background: #d6cae8;
  margin: 0 auto 14px;
}
.stage-sheet-head {
  margin-bottom: 13px;
}
.stage-score-wrap {
  display: flex;
  align-items: baseline;
  gap: 8px;
}
.stage-score-num {
  font-size: 27px;
  font-weight: 700;
  color: #7c4fd0;
  line-height: 1;
  letter-spacing: -0.5px;
}
.stage-block-title {
  display: block;
  font-size: 15px;
  font-weight: 600;
  color: #3d3452;
  line-height: 1.4;
}
.stage-edit-pill {
  flex: none;
  margin: 0;
  padding: 6px 12px;
  min-height: 30px;
  line-height: 1.4;
  font-size: 12px;
  font-weight: 500;
  color: #7850ba;
  background: #f4eefc;
  border-radius: 10px;
}

/* Week Progress Box */
.stage-week-box {
  padding: 11px 13px 12px;
  border-radius: 14px;
  background: #f8f6fc;
  border: 1px solid #f0eaf8;
}
.stage-week-meta {
  font-size: 12px;
  color: #786a8e;
  line-height: 1.5;
}
.stage-week-count {
  color: #6c46b2;
  font-weight: 600;
}
.stage-progress {
  height: 7px;
  border-radius: 999px;
  background: #e9e2f6;
  margin-top: 8px;
  overflow: hidden;
}
.stage-progress > view {
  height: 100%;
  border-radius: 999px;
  background: linear-gradient(90deg, #7c8ff5 0%, #8f5ee0 100%);
  transition: width 0.2s;
}

/* Action Cards */
.stage-actions-list {
  margin-top: 13px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.stage-action {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 12px 13px 12px 6px;
  border-radius: 16px;
  background: #ffffff;
  border: 1px solid #e6def3;
  box-shadow: 0 4px 14px rgba(92, 70, 132, 0.05);
}
.stage-action.is-done {
  background: #f9f7fc;
  border-color: #f0eaf7;
  box-shadow: none;
}

/* 44px Touch Target Checkbox - All Purple */
.stage-check {
  flex: none;
  width: 44px;
  height: 44px;
  min-height: 44px;
  margin: 0;
  padding: 10px;
  border: 0;
  background: transparent;
  border-radius: 0;
  font-size: 0;
  position: relative;
  line-height: 24px;
}
.stage-check:before {
  content: '';
  display: block;
  box-sizing: border-box;
  width: 24px;
  height: 24px;
  border: 2px solid #c3b2de;
  border-radius: 8px;
  background: #ffffff;
}
.is-done .stage-check:before {
  content: '✓';
  border: 0;
  background: linear-gradient(145deg, #9d72ea, #7b4cd2);
  color: #ffffff;
  font-size: 14px;
  font-weight: 700;
  text-align: center;
  line-height: 24px;
  box-shadow: 0 3px 8px rgba(123, 76, 210, 0.24);
}
.stage-action-copy {
  flex: 1;
  min-width: 0;
}
.stage-action-title {
  display: block;
  font-size: 13.5px;
  font-weight: 500;
  line-height: 1.48;
  color: #342c47;
  overflow-wrap: anywhere;
}
.is-done .stage-action-title {
  color: #5e5473;
  text-decoration: none;
}
.stage-action-meta {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 4px;
  font-size: 11px;
  color: #847698;
  line-height: 1.4;
}
.stage-meta-strong {
  color: #6f48b2;
  font-weight: 600;
}
.stage-mini-bar {
  width: 44px;
  height: 4px;
  border-radius: 999px;
  background: #ece5f7;
  overflow: hidden;
  flex-shrink: 0;
}
.stage-mini-bar > view {
  height: 100%;
  border-radius: 999px;
  background: linear-gradient(90deg, #8b68e8, #a77cf0);
}

/* Compact Capsule Stepper */
.stage-stepper {
  flex: none;
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 3px;
  border-radius: 999px;
  background: #f3ecfc;
  border: 1px solid #e4d6f8;
}
.is-done .stage-stepper {
  background: #f4f0fb;
  border-color: #e9e0f6;
}
.stepper-btn {
  width: 28px;
  height: 28px;
  min-height: 28px;
  line-height: 28px;
  padding: 0;
  margin: 0;
  border-radius: 50%;
  background: #ffffff;
  color: #774ec0;
  font-size: 15px;
  font-weight: 600;
  text-align: center;
  box-shadow: 0 1px 3px rgba(82, 58, 122, 0.1);
}
.stepper-btn.is-plus-active {
  background: #8758db;
  color: #ffffff;
  box-shadow: 0 2px 6px rgba(135, 88, 219, 0.3);
}
.stepper-btn[disabled] {
  color: #c9bcde;
  background: rgba(255, 255, 255, 0.65);
  box-shadow: none;
  opacity: 0.75;
}
.stepper-val {
  min-width: 22px;
  text-align: center;
  font-size: 12px;
  font-weight: 600;
  color: #5f3c9e;
}
.stage-small {
  margin-top: 12px;
  font-size: 11px;
  color: #8f82a4;
  text-align: center;
}

/* Secondary Cards inside White Sheet */
.stage-soft-card {
  margin-top: 16px;
  padding: 16px;
  border-radius: 18px;
  background: #f8f6fc;
  border: 1px solid #efe9f7;
}
.stage-review {
  padding: 0;
  overflow: hidden;
}
.stage-review-toggle {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  width: 100%;
  padding: 16px 18px;
  background: transparent;
  text-align: left;
  color: #6c46b2;
}
.stage-review-toggle > view {
  flex: 1;
}
.stage-review-toggle .stage-caption {
  margin-top: 4px;
  font-size: 12px;
}
.stage-review-sign {
  font-size: 18px;
  font-weight: 500;
  color: #7c55bc;
}
.stage-review-body {
  padding: 0 18px 18px;
}
.stage-review-text {
  display: block;
  margin: 10px 0 14px;
  font-size: 14px;
  color: #554b6a;
  line-height: 1.9;
}
.stage-report {
  padding: 14px;
  margin: 16px 0;
  background: #ffffff;
  border: 1px solid #eee9f6;
  border-radius: 14px;
}
.stage-report > view {
  padding: 10px 0;
  border-bottom: 1px solid #f0eaf7;
}
.stage-report > view:last-child {
  border-bottom: 0;
}
.stage-report > view > text {
  display: block;
  font-size: 12px;
  line-height: 1.85;
}

/* Start & Buttons */
.stage-start {
  padding-top: 4px;
}
.stage-start .stage-caption {
  margin: 10px 0 18px;
}
.stage-start-footer {
  margin-top: 28px;
  padding-bottom: 8px;
}
.stage-start-footer .stage-caption {
  text-align: center;
  font-size: 11px;
  margin-top: 10px;
}
.stage-primary,
.stage-secondary {
  width: 100%;
  min-height: 46px;
  padding: 12px 16px;
  border-radius: 14px;
  font-size: 14px;
  font-weight: 500;
  line-height: 1.5;
}
.stage-primary {
  background: linear-gradient(135deg, #9568e3, #7b4cd2);
  color: #ffffff;
  box-shadow: 0 6px 16px rgba(123, 76, 210, 0.22);
}
.stage-secondary {
  margin-top: 14px;
  background: #f0e8fb;
  color: #6d47b0;
}
.stage-primary[disabled],
.stage-secondary[disabled] {
  opacity: 0.5;
}

/* History & Feedback */
.stage-history {
  margin: 20px 2px 6px;
}
.stage-old-week {
  margin: 12px 0;
  padding: 14px 16px;
  border-radius: 15px;
  background: #f6f3fb;
  border: 1px solid #ece5f6;
}
.stage-old-week > text {
  display: block;
  font-size: 12px;
  line-height: 1.85;
  margin-bottom: 4px;
  color: #665b7b;
}
.old-done {
  color: #8f84a6;
}
.stage-history-button {
  display: block;
  width: 100%;
  text-align: left;
  margin-top: 10px;
  padding: 14px 15px;
  background: #f8f6fc;
  border: 1px solid #efe9f7;
  border-radius: 13px;
  font-size: 12px;
  color: #5f5475;
}
.stage-error {
  padding: 12px 14px;
  margin: 12px 0;
  background: #fff2f0;
  border-radius: 13px;
  color: #965d61;
  font-size: 12px;
  line-height: 1.8;
  display: block;
}
.stage-error button {
  color: #8d5c70;
  font-size: 12px;
  background: transparent;
  min-height: 36px;
  padding: 4px 0;
}
.stage-notice {
  padding: 12px 14px;
  margin: 12px 0;
  border-radius: 13px;
  background: rgba(255, 255, 255, 0.72);
  border: 1px solid rgba(255, 255, 255, 0.9);
  color: #6f6188;
  font-size: 12px;
  line-height: 1.8;
}
.stage-notice button {
  background: transparent;
  color: #794ec2;
  font-size: 12px;
  font-weight: 600;
  line-height: 1.8;
  padding: 6px 0;
}
.stage-empty {
  padding: 55px 16px;
  text-align: center;
  color: #7c6f94;
  font-size: 13px;
}
.stage-working {
  position: fixed;
  bottom: calc(18px + env(safe-area-inset-bottom));
  left: 25px;
  right: 25px;
  max-width: 430px;
  margin: auto;
  padding: 13px 18px;
  border-radius: 15px;
  background: #4e3f69;
  color: #ffffff;
  font-size: 12px;
  text-align: center;
  z-index: 40;
}

/* Modal Sheet */
.stage-mask {
  position: fixed;
  inset: 0;
  z-index: 180;
  display: flex;
  align-items: flex-end;
  background: rgba(34, 28, 52, 0.36);
}
.stage-sheet {
  width: 100%;
  max-width: 500px;
  max-height: 86vh;
  margin: 0 auto;
  padding: 12px 20px calc(22px + env(safe-area-inset-bottom));
  box-sizing: border-box;
  border-radius: 28px 28px 0 0;
  background: linear-gradient(180deg, #f6f2fe 0%, #ffffff 24%, #ffffff 100%);
  border-top: 1px solid rgba(255, 255, 255, 0.96);
  box-shadow: 0 -14px 36px rgba(42, 30, 68, 0.16);
  display: flex;
  flex-direction: column;
}
.stage-modal-handle {
  width: 36px;
  height: 4px;
  border-radius: 999px;
  background: #d5c7ea;
  margin: 0 auto 14px;
  flex: none;
}
.stage-sheet-heading {
  flex: none;
  align-items: flex-start;
  margin-bottom: 18px;
}
.stage-sheet-title-wrap {
  flex: 1;
  min-width: 0;
}
.stage-modal-title {
  display: block;
  font-size: 19px;
  font-weight: 700;
  color: #312844;
  line-height: 1.3;
  letter-spacing: -0.2px;
}
.stage-modal-sub {
  display: block;
  font-size: 12px;
  color: #827396;
  margin-top: 4px;
  line-height: 1.5;
}
.stage-close {
  flex: none;
  width: 34px;
  height: 34px;
  min-height: 34px;
  padding: 0;
  margin: 0;
  border-radius: 50%;
  line-height: 32px;
  font-size: 20px;
  background: #efeaf8;
  color: #7755ad;
  text-align: center;
}
.stage-sheet-scroll {
  max-height: 60vh;
  flex: 0 1 auto;
  min-height: 0;
}
.stage-sheet-submit {
  margin-top: 20px;
  min-height: 49px;
  border-radius: 16px;
  font-size: 15px;
  font-weight: 600;
  box-shadow: 0 8px 20px rgba(123, 76, 210, 0.28);
  flex: none;
}
.stage-ai-reason {
  padding: 11px 13px;
  border-radius: 15px;
  background: linear-gradient(135deg, #f6f1fe 0%, #f1f4fe 100%);
  border: 1px solid #e9dff8;
  display: flex;
  align-items: flex-start;
  gap: 9px;
}
.stage-ai-badge {
  flex: none;
  margin-top: 2px;
  padding: 2px 6px;
  border-radius: 6px;
  background: #8758db;
  color: #ffffff;
  font-size: 10px;
  font-weight: 600;
  line-height: 1.3;
}
.stage-ai-text {
  flex: 1;
  min-width: 0;
  font-size: 12px;
  line-height: 1.6;
  color: #5b4d74;
}
.stage-modal-sec {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-top: 16px;
  margin-bottom: 9px;
}
.stage-modal-sec:first-child {
  margin-top: 0;
}
.stage-modal-sec-title {
  font-size: 13.5px;
  font-weight: 600;
  color: #3a314e;
}
.stage-modal-sec-hint {
  font-size: 11px;
  color: #8e80a3;
}
.stage-goal-fields {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.stage-goal-field {
  display: flex;
  align-items: center;
  gap: 9px;
  height: 44px;
  padding: 0 13px;
  border-radius: 13px;
  background: #f7f5fc;
  border: 1px solid #e7dff4;
}
.stage-goal-input {
  flex: 1;
  min-width: 0;
  height: 42px;
  line-height: 42px;
  padding: 0;
  margin: 0;
  background: transparent;
  font-size: 14.5px;
  font-weight: 600;
  color: #352c49;
}
.stage-edit-mark {
  flex: none;
  font-size: 13px;
  color: #a596bc;
}
.stage-action-group {
  border-radius: 18px;
  background: #f8f6fc;
  border: 1px solid #ede7f7;
  padding: 4px 13px;
}
.stage-draft-row {
  display: flex;
  align-items: center;
  gap: 9px;
  padding: 10px 0;
  border-bottom: 1px solid #ede6f7;
}
.stage-draft-row:last-child {
  border-bottom: 0;
}
.stage-idx-badge {
  flex: none;
  width: 21px;
  height: 21px;
  line-height: 21px;
  text-align: center;
  border-radius: 7px;
  background: #f1e9fc;
  color: #7449b8;
  font-size: 11px;
  font-weight: 700;
}
.stage-row-input {
  flex: 1;
  min-width: 0;
  height: 34px;
  line-height: 34px;
  padding: 0;
  margin: 0;
  background: transparent;
  font-size: 13.5px;
  font-weight: 500;
  color: #362e49;
}
.stage-input-placeholder {
  color: #a396b8;
  font-weight: 400;
}
.stage-freq-pill {
  flex: none;
  padding: 5px 10px;
  border-radius: 10px;
  background: #ffffff;
  border: 1px solid #e4d9f5;
  color: #6d44b4;
  font-size: 12px;
  font-weight: 600;
  line-height: 1.3;
  box-shadow: 0 1px 4px rgba(84, 62, 122, 0.05);
  white-space: nowrap;
}
.stage-row-remove {
  flex: none;
  width: 24px;
  height: 24px;
  min-height: 24px;
  line-height: 22px;
  padding: 0;
  margin: 0;
  border-radius: 50%;
  background: #efe7fa;
  color: #846db0;
  font-size: 15px;
  text-align: center;
}
.stage-add-btn {
  margin-top: 12px;
}
.stage-modal-footnote {
  display: block;
  margin-top: 12px;
  font-size: 11px;
  color: #9385a8;
  text-align: center;
  line-height: 1.5;
}
button::after {
  border: 0;
}
@media (min-width: 520px) {
  .stage-screen {
    max-width: 520px;
    margin: auto;
  }
}
@media (max-width: 350px) {
  .stage-hero-wrap {
    padding-left: 16px;
    padding-right: 16px;
  }
  .stage-sheet-body {
    padding-left: 14px;
    padding-right: 14px;
  }
  .stage-title {
    font-size: 21px;
  }
}
@media (prefers-reduced-motion: reduce) {
  .stage-progress > view {
    transition: none;
  }
}
</style>
