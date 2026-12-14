<script setup>
import { ensureServiceNotice } from '../services/service-notice.js'
import { mealPairingText } from '../utils/dish-commerce-presentation.js'
// WeChat must share this component's scoped styles with the NutritionistLayout slots.
defineOptions({options:{styleIsolation:'shared'}})
import { computed, reactive, ref, nextTick, watch, onMounted, onUnmounted } from 'vue'
import { onShow, onHide } from '@dcloudio/uni-app'
import NutritionistLayout from './NutritionistLayout.vue'
import ChatConversationDrawer from './ChatConversationDrawer.vue'
import MealDetailSheet from './MealDetailSheet.vue'
import ChatMealRecordCard from './ChatMealRecordCard.vue'
import {mealTarget,openMealPage} from '../services/meal-workspace.js'
import {canPurchaseAllMeals,dishTitle,mealLabels} from '../utils/meal-presentation.js'
import ChatWelcome from './ChatWelcome.vue'
import { chatPresentation } from '../services/chat-presentation.js'
import { createChatEntryTransition } from '../services/chat-entry-transition.js'
import { createChatKeyboardLayout } from '../services/chat-keyboard-layout.js'
import AppIcon from './AppIcon.vue'
import DinerPicker from './DinerPicker.vue'
import HealthChatBusinessCard from './HealthChatBusinessCard.vue'
import DailyArrangementCard from './DailyArrangementCard.vue'
import DailyMealPlanCard from './DailyMealPlanCard.vue'
import DishSwapSheet from './DishSwapSheet.vue'
import { createDishSwap, dishSwapState, watchDishSwap } from '../services/dish-swap.js'
import WeeklyMealPlanCard from './WeeklyMealPlanCard.vue'
import TodayMealPlanContent from './TodayMealPlanContent.vue'
import TodayMealPlanSheet from './TodayMealPlanSheet.vue'
import MealRosterControl from './MealRosterControl.vue'
import { todayMealPlanState, createTodayMealPlan } from '../services/today-meal-plan.js'
import {readDailyMealPlan} from '../services/daily-meal-plan.js'
import {referenceSelection as chooseReference,isReferencePlan} from '../services/reference-meal-plan.js'
import VoiceInput from './VoiceInput.vue'
import AiAnswer from './AiAnswer.vue'
import ReplySelectionOverlay from './ReplySelectionOverlay.vue'
import { profileCompletionUrl } from '../services/planning-profile-issues.js'
import { useReplySelection } from '../composables/use-reply-selection.js'
import { replyQuote } from '../utils/reply-selection.js'
import ChatReplyActions from './ChatReplyActions.vue'
import ChatAssistantHeader from './ChatAssistantHeader.vue'
import ChatFollowupSuggestions from './ChatFollowupSuggestions.vue'
import { readCurrentPreparation } from '../services/onboarding-preparation.js'
import { loadCloudProfile } from '../services/cloud-profile.js'
import { startMemberAnalysis } from '../services/member-profile.js'
import { processingDisclosure } from '../utils/processing-disclosure.js'
import { rememberChatEntry } from '../services/app-entry.js'
import { createDailyArrangementClient, dailyArrangementState } from '../services/daily-arrangement-client.js'
import { request } from '../services/request.js'
import { commerce } from '../services/commerce.js'
import { storageContext, scopedStorage } from '../services/storage.js'
import { getSession } from '../services/session.js'
import { createHealthTaskFlow, HEALTH_TEXT_TASKS, newHealthRequestId } from '../services/health-task-flow.js'
import { persistChatImage, previewChatImage } from '../services/chat-images.js'
import { conversationHistory } from '../services/conversation-history.js'
import { readChatSnapshot, chatImageContent, chatTimestamp, chatBusinessDate } from '../services/cloud-chat.js'
import { localDate } from '../utils/meal-state.js'
import { selectChatPrompts } from '../services/chat-prompts.js'
import { chatPromptProfileKey } from '../services/chat-prompt-profile.js'
import { parseChatMealIntent } from '../utils/chat-meal-intent.js'
import { readWeeklyMealPlan, readWeeklyMealDay, listWeeklyMealPlans, retryWeeklyMealPlan } from '../services/weekly-meal-plan.js'
import { loadChatMealPlan } from '../services/chat-meal-plan.js'

const detailRef=ref(null),detailOpen=ref(false)
const reading=ref({following:true}),latestAvailable=ref(false)
let scrollRevision=0,textVersion=0
const props=defineProps({route:{type:Object,default:()=>({})}})
const state=reactive(dailyArrangementState()),profile=ref(null),cardVisible=ref(false),selectedMeal=ref(null)
const profileLoading=ref(false),entryReady=ref(false)
const returning=ref(false),returnError=ref(''),returnVerified=ref(true)
const entryError=ref('')
const composerPlaceholder=computed(()=>welcomeMounted.value?'有问题尽管问我':'继续问问你的营养师')
const onboardingPending=ref(false)
function selfProfileMember(value) {
  return value?.members.find(member => value.selfPersonId
    ? member.memberId === value.selfPersonId : member.id === value.selfMemberId)
}
const needsProfileLink=computed(()=>!!profile.value&&!props.route.memberId&&!selfProfileMember(profile.value)?.healthMemberId)
const question=ref(''),chatError=ref(''),messages=ref([]),task=ref({}),consentChecked=ref(false)
const quoteDraft=ref(null)
let quoteVersion=0
watch(quoteDraft,()=>{quoteVersion++},{flush:'sync'})
const conversationLayout=ref(null)
const selection=useReplySelection((source,text)=>{quoteDraft.value=replyQuote(source,text,conversationThreadId.value);voiceMode.value=false;textFocusRequested.value=true},delta=>conversationLayout.value?.scrollSelectionBy(delta))
function selectableReply(message){
 const id=Number(message.serverMessageId||message.id)
 return !message.business && message.quoteSelectable!==false && (Number.isSafeInteger(id) && id>0 || message.quoteSourceRequest===true)
}
function beginReplySelection(message,event){if(chatBusy.value||inputBusy.value||voiceBusy.value||!selectableReply(message))return;selection.begin(message,event)}
const weeklyOpenDate=ref(''),weeklyOpenGroup=ref(''),weeklyDetail=ref(null),weeklyBusy=ref(false)
let weeklyTimers={},weeklyRetryGeneration=0
// 跨流式区和最终消息保留已出现餐次；历史读取默认不播放入场动画。
const localSend=ref(null),sendPhase=ref('')
const voiceMode=ref(false),voiceBusy=ref(false),voiceRef=ref(null),communityOpen=ref(false),scrollTarget=ref(''),inlineTodayOpen=ref(false)
const rosterOpen=ref(false),rosterRetainsConversation=ref(false)
const draftImage=ref(null),draftSaving=ref(false),draftError=ref('')
const keyboardFocused=ref(false)
const familyState=reactive(dailyArrangementState()),familyPanel=ref(false),familySelection=ref(null),familyIntent=ref('')
const mealPlanReady=ref(false),mealPlanAudience=ref('default')
const liveAnswer=computed(()=>!!task.value.streamText&&!task.value.result)
const progressText=computed(()=>sendPhase.value||(familyState.busy?'正在生成三餐':task.value.streamStatus||(['queued','pending'].includes(task.value.status)?'问题已收到，正在等待营养师处理':'正在准备回复')))
let scrollTimer=null,returnRetryTimer=null,returnRetryAttempt=0,entryRetryTimer=null,entryRetryAttempt=0,loginRedirecting=false,entryRecovery=null
// A dropped native navigation or a load that returns early must never leave the
// page with no welcome, no error and no retry: that renders as a blank screen.
const ENTRY_STALL_MS=1200,LOGIN_UNLOCK_MS=800
let stallTimer=null,loginUnlockTimer=null,stallAttempts=0
const entryRecovering=ref(false)
function clearEntryRetry(reset=true){
 if(entryRetryTimer!==null)clearTimeout(entryRetryTimer)
 entryRetryTimer=null;if(reset)entryRetryAttempt=0
}
function clearStall(){
 if(stallTimer!==null)clearTimeout(stallTimer)
 stallTimer=null
}
function stalledEntry(){
 return !disposed&&visible&&!entryReady.value&&!profileLoading.value&&!entryError.value&&!loginRedirecting&&!loading&&!entryRecovering.value
}
function watchEntryStall(){
 clearStall()
 stallTimer=setTimeout(()=>{
  stallTimer=null
  if(!stalledEntry())return
  if(stallAttempts<1){
   stallAttempts++;entryRecovering.value=true
   const settle=()=>{entryRecovering.value=false;watchEntryStall()}
   void loadEntry(0,{skipOptional:true}).then(settle,settle)
   return
  }
  entryError.value='没能进入首页，请点击“重新进入”再试。'
 },ENTRY_STALL_MS)
}
function reenter(){
 if(disposed||!visible)return
 loginRedirecting=false;clearEntryRetry();clearStall();stallAttempts=0
 entryError.value='';entryRecovering.value=true
 const settle=()=>{entryRecovering.value=false;watchEntryStall()}
 void loadEntry(0).then(settle,settle)
}
function requireLogin(){
 if(disposed||!visible||loginRedirecting)return
 loginRedirecting=true;clearPrivate();entryError.value=''
 uni.reLaunch({url:'/pages/index/index'})
 // Keep the recovery paths usable when the native navigation is dropped.
 if(loginUnlockTimer!==null)clearTimeout(loginUnlockTimer)
 loginUnlockTimer=setTimeout(()=>{
  loginUnlockTimer=null
  if(disposed||!visible||!loginRedirecting)return
  loginRedirecting=false
  entryError.value='没能回到登录页，请点击“重新进入”再试。'
 },LOGIN_UNLOCK_MS)
}
function retryEntryInBackground(){
 if(disposed||!visible||loginRedirecting||entryRetryTimer!==null||entryRetryAttempt>=3)return
 const scope=storageContext(),mine=epoch,delay=1500*2**entryRetryAttempt++
 entryRetryTimer=setTimeout(()=>{
  entryRetryTimer=null
  if(!disposed&&visible&&mine===epoch&&scope===storageContext())void loadEntry(0,{skipOptional:true})
 },delay)
}
function reconnectEntry(event){
 if(!event.isConnected||disposed||!visible||loginRedirecting)return
 if(!entryReady.value)void load()
 else if(!returnVerified.value){returnRetryAttempt=0;void refreshReturn()}
 else if(pageScope===storageContext())recoverParkedChats()
}
function recoverEntry({resetConversation=false,preserveProfileIntent=false}={}){
 if(entryRecovery)return entryRecovery
 const draft={text:question.value,image:draftImage.value,error:draftError.value}
 const conversation={id:conversationId.value,thread:conversationThreadId.value,date:conversationBusinessDate.value}
 clearPrivate({preserveProfileIntent:preserveProfileIntent&&pageScope===storageContext()&&loadedDate===localDate(),preservePlanningPause:pageScope===storageContext()&&loadedDate===localDate()});pageScope=storageContext();flowScope=pageScope;historyDenied=false
 question.value=draft.text;draftImage.value=draft.image;draftError.value=draft.error;quoteDraft.value=draft.quote||null
 if(resetConversation){
  // Do not resume the persisted pointer to the thread that just lost access.
  // Reserve a fresh local conversation; no server task or question is submitted.
  conversationId.value=newHealthRequestId()
 }else{conversationId.value=conversation.id;conversationThreadId.value=conversation.thread;conversationBusinessDate.value=conversation.date}
 const flight=loadEntry(0,{skipOptional:true})
 entryRecovery=flight
 return flight.finally(()=>{if(entryRecovery===flight)entryRecovery=null})
}
function clearReturnRetry(reset=true){
 if(returnRetryTimer!==null)clearTimeout(returnRetryTimer)
 returnRetryTimer=null;if(reset)returnRetryAttempt=0
}
function retryReturnInBackground(mine,scope){
 if(disposed||!visible||mine!==epoch||scope!==storageContext()||returnRetryAttempt>=3)return
 clearReturnRetry(false)
 const delay=Math.min(30000,1500*2**Math.min(returnRetryAttempt++,5))
 returnRetryTimer=setTimeout(()=>{
  returnRetryTimer=null
  if(!disposed&&visible&&mine===epoch&&scope===storageContext()&&!returnVerified.value)void refreshReturn()
 },delay)
}
const prompts=ref([]),promptDate=ref(''),promptProfileKey=ref('')
// Suggestions are local content and must exist before the first render.
refreshPrompts()
function refreshPrompts(){
  const previousIds=prompts.value.length?prompts.value.map(p=>p.id):scopedStorage.getStorageSync('homepage-prompt-ids')||[]
  prompts.value=selectChatPrompts({profile:profile.value,previousIds})
  promptProfileKey.value=chatPromptProfileKey(profile.value)
  promptDate.value=localDate()
  scopedStorage.setStorageSync('homepage-prompt-ids',prompts.value.map(p=>p.id))
}
function shufflePrompts(){
  if(promptShuffleBusy.value)return
  refreshPrompts()
}
function syncProfilePrompts(){
  if(promptProfileKey.value!==chatPromptProfileKey(profile.value)||promptDate.value!==localDate())refreshPrompts()
}
const newConversationWelcome=ref(false),preparedThreadId=ref(''),latestReference=ref(null)
const todayMenu=reactive(todayMealPlanState())
const dinerDraft=ref(null)
const dinerSaving=ref(false)
const todayMenuClient=createTodayMealPlan({state:todayMenu,onPlan:acceptTodayPlan,changeFormalMembers:changeTodayFormalMembers})
const dailyPlans=ref({}),todayPlan=computed(()=>dailyPlans.value[localDate()]||null)
const activePlanStatus=status=>['queued','dispatched','pending','running','recovering','cancel_requested'].includes(status)
const planRunning=computed(()=>activePlanStatus(todayPlan.value?.pending?.status)||task.value.taskType==='reference_meal_preview'&&referenceSelection?.plan_date===localDate()&&activePlanStatus(task.value.status))
const deniedHistoryThread=ref('')
const pendingHistoryThread=ref(''),historySelectionError=ref('')
let historyIntent=0
const historyOpen=ref(false),conversationId=ref(''),conversationThreadId=ref(''),conversationBusinessDate=ref(''),switchingConversation=ref(false)
const historyLoading=ref(false),historyError=ref(''),historyNotice=ref(''),continuationChecking=ref(false),continuationError=ref('')
let selectionGeneration=0,historyDenied=false
const historyReadOnly=ref(false)
const conversationReadOnly=computed(()=>historyReadOnly.value||!!task.value.readOnly||!!conversationBusinessDate.value&&conversationBusinessDate.value<localDate())
const mealViewBlocked = computed(() => historyLoading.value || switchingConversation.value ||
 continuationChecking.value || historyDenied || !!historyError.value || voiceBusy.value || conversationReadOnly.value)
const dishSwap=reactive(dishSwapState()),swapVisible=ref(true)
const swapClient=createDishSwap({state:dishSwap,onPlan:plan=>todayMenuClient.acceptSavedPlan(plan,profile.value)})
function prefetchDishSwaps({plan,mealTypes}){
 if(swapEnabled.value&&plan.date===todayMenu.plan?.date&&plan.version===todayMenu.plan?.version)void swapClient.prepare(plan,mealTypes)
}
function openDishSwap({item,dish,plan}){
 if(!swapEnabled.value||planPurchaseBusy.value||dinerSaving.value||planRunning.value||plan.date!==todayMenu.plan?.date||plan.version!==todayMenu.plan?.version)return
 swapClient.open(item,dish,plan)
}
const conversationDrafts=new Map()
const parkedChats=new Map(),replyActivity=ref({})
const historyMemberId=computed(()=>selfProfileMember(profile.value)?.healthMemberId||'')
const mealReplyActions=computed(()=>{
  const last=messages.value.at(-1),user=messages.value.filter(m=>m.role==='user').at(-1)
  return !props.route.taskType&&last?.role==='assistant'&&!last.error&&!last.business&&!last.menuView&&!last.weeklyPlan&&!!user?.text&&!!parseChatMealIntent(user.text,localDate())
})
const followupTarget=computed(()=>{
 if(props.route.taskType||chatBusy.value||inputBusy.value||voiceBusy.value||conversationReadOnly.value)return null
 const last=visibleMessages.value.at(-1)
 if(!last||last.role!=='assistant'||last.error||last.business||last.menuView||last.weeklyPlan||last.localOnly||last.exclusivePlanEntry||!last.text)return null
 const id=String(last.serverMessageId||last.id||''),threadId=last.threadId||conversationThreadId.value
 if(!/^[1-9]\d*$/.test(id)||!Number.isSafeInteger(Number(id))||!threadId)return null
 return {messageId:Number(id),threadId,saved:last.followups||[]}
})
async function sendFollowup({question:text,messageId,threadId}){
 const target=followupTarget.value
 if(!target||target.messageId!==messageId||target.threadId!==threadId||typeof text!=='string'||!text.trim())return
 await sendQuestion('',{source:'followup',text:text.trim()})
}
const mealsLoading=ref(false),mealReadError=ref('')
const planPurchaseBusy=ref(false)
let referenceSelection=null,mealReadGeneration=0,planReads={},planTimers={},planPolls={},refreshedTerminal=''
const failedTask=computed(()=>!props.route.taskType&&['failed','rejected','interrupted'].includes(task.value.status))
const failedQuestion=computed(()=>failedTask.value?messages.value.find(m=>m.role==='user'&&m.requestId===task.value.requestId):null)
function messageDeliveryStatus(next,accepted=true){
  if(next.status==='提交中'&&next.busy)return 'sending'
  if(next.readUnavailable)return 'unavailable'
  if(next.submitUnknown)return 'unknown'
  if(['failed','rejected','interrupted','cancelled'].includes(next.status))return next.status
  return accepted?'sent':'failed'
}
function hasMessageIssue(message){return message.role==='user'&&['failed','rejected','interrupted','unavailable'].includes(message.status)}
const mealVersionChangedText='餐单已更新，请查看最新餐单后再调整。'
const visibleMessages=computed(()=>messages.value
  .filter(m=>m.role==='user'||!m.error&&(!failedTask.value||m.requestId!==task.value.requestId))
  .map(m=>m.role==='user'&&m.requestId&&m.requestId===task.value.requestId&&(task.value.status||task.value.submitUnknown)
    ?{...m,status:messageDeliveryStatus(task.value)}:m))
const taskMessageIssue=computed(()=>(task.value.readUnavailable||task.value.submitUnknown||['failed','rejected','interrupted','提交中'].includes(task.value.status))&&visibleMessages.value.some(m=>(hasMessageIssue(m)||m.role==='user'&&m.status==='unknown')&&(!task.value.requestId||m.requestId===task.value.requestId)))
const presentation=computed(()=>chatPresentation({route:props.route,hasMessages:visibleMessages.value.length>0,
  hasSavedArrangement:state.phase==='ready',newConversation:newConversationWelcome.value,
  preparedThreadId:preparedThreadId.value,currentThreadId:task.value.entry?.thread_id,
  loading:false}))
const failureText={answer_unavailable:'本次答复读取失败，原问题已保留，可以编辑后重试。',planner_output_invalid:'本次餐单结果无法核对，原问题已保留，可以编辑后重试。',planner_receipt_invalid:'本次餐单回执无法核对，原问题已保留，可以编辑后重试。',request_rejected:'本次消息未被接受，原问题已保留，可以编辑后重试。',budget_price_unavailable:'营养咨询服务的计费配置尚未就绪，请联系管理员。原问题已保留。',budget_exceeded:'本月健康 AI 可用额度不足或待核账，请稍后再试。原问题已保留。',reference_translation_correction_invalid:'餐单译文修正未通过，原问题已保留，请重新生成餐单。',reference_save_correction_exhausted:'餐单修正未通过，原问题已保留，请重新生成餐单。',reference_recipe_repeated:'菜品已在本家庭近期餐单中安排，请重新选择菜谱。',reference_menu_repeated:'本次三餐组合重复，请重新选择菜谱。',reference_meal_incomplete:'本餐待补齐，暂未找到符合人数和搭配要求的菜品。',reference_variety_exhausted:'多次选菜仍与已有餐单重复，请重新生成餐单。',answer_finalization_required:'答复准备未能完成，请编辑原问题后再试。',answer_stream_empty:'本次未生成有效答复，请编辑原问题后再试。',answer_stream_tool_call:'答复生成未能完成，请编辑原问题后再试。',catalog_tool_required:'商品查询未完成，请稍后再试。',catalog_selection_required:'商品选择未完成，请稍后再试。',execution_cancelled:'本次处理已取消。',execution_interrupted:'本次处理已中断，可稍后重新发送。'}
const pendingEntrySend=ref(null)
const chatBusy=computed(()=>historyLoading.value||switchingConversation.value||continuationChecking.value||!!continuationError.value||!!historyError.value||!entryReady.value||!returnVerified.value||profileLoading.value||!!pendingEntrySend.value||sending.value||familyState.busy||task.value.busy||task.value.loading||task.value.submitUnknown||['queued','dispatched','pending','running','recovering','cancel_requested'].includes(task.value.status))
const inputBusy=computed(()=>historyLoading.value||switchingConversation.value||continuationChecking.value||!!continuationError.value||!!historyError.value||conversationReadOnly.value||!!task.value.invalidated||!!pendingEntrySend.value)
const sendBlocked=computed(()=>inputBusy.value||sending.value||draftSaving.value||!!draftError.value||familyState.busy||task.value.busy||task.value.submitUnknown||['queued','dispatched','pending','running','recovering','cancel_requested'].includes(task.value.status)||(entryReady.value&&task.value.loading))
// Accept an intent while entry checks run; only conflicting operations block it.
const promptAskBusy=computed(()=>inputBusy.value||sending.value||voiceBusy.value||draftSaving.value||!!draftError.value||familyState.busy||task.value.busy||task.value.submitUnknown||activePlanStatus(task.value.status)||entryView.value.phase==='leaving')
const promptShuffleBusy=computed(()=>sending.value||!!pendingEntrySend.value||voiceBusy.value||entryView.value.phase==='leaving')
const conversationChangeBusy=computed(()=>sending.value||task.value.busy||task.value.submitUnknown||['queued','dispatched','pending','running','recovering','cancel_requested'].includes(task.value.status))
const sending=ref(false),hasDraftContent=computed(()=>!!question.value.trim()||!!draftImage.value)
// Preparation still owns the visible composer. Once it settles, the task flow
// can keep observing the request while the user switches conversations.
const historySwitchBlocked=computed(()=>sending.value||!!pendingEntrySend.value||voiceBusy.value||draftSaving.value||
  returning.value||!!familyState.busy)
// 页面恢复和历史读取只约束操作，不作为营养师正在回复的依据。
const replyPending=computed(()=>!!pendingEntrySend.value||sending.value||familyState.busy||!!task.value.requestId&&!task.value.submitUnknown&&activePlanStatus(task.value.status))
// The live turn is presentation only: it never enters saved history. A stable
// request key lets the same answer component receive the final Task result.
const presentedMessages=computed(()=>{
 const rows=visibleMessages.value
 if(!(liveAnswer.value||entryReady.value&&!profileLoading.value&&replyPending.value))return rows
 const preparing=!!pendingEntrySend.value||familyState.busy||sending.value&&localSend.value&&!localSend.value.submitting
 if(task.value.result&&!preparing)return rows
 const requestId=task.value.result?'':task.value.requestId
 if(requestId&&rows.some(row=>row.role==='assistant'&&row.requestId===requestId))return rows
 return [...rows,{id:requestId?requestId+'-answer':'pending-answer',
  requestId,threadId:task.value.entry?.thread_id||conversationThreadId.value,
  role:'assistant',streaming:true,text:requestId?task.value.streamText||'':''}]
})
function messageRenderKey(message){
 return message.role==='assistant'&&message.requestId
  ?`${message.threadId||conversationThreadId.value}:${message.requestId}:assistant`:message.id
}
const retryBusy=computed(()=>sending.value||switchingConversation.value||!entryReady.value||task.value.busy||task.value.loading||task.value.refreshing)
const canCancel=computed(()=>task.value.requestId&&!task.value.submitUnknown&&['queued','dispatched','pending','running','recovering','cancel_requested'].includes(task.value.status))
const preparingSend=computed(()=>sending.value&&!!localSend.value&&!localSend.value.submitting)
// 未确认标记也保护正在发送的请求；只有发送结束后才显示待核对状态。
const submitting=computed(()=>task.value.submitUnknown&&task.value.status==='提交中'&&task.value.busy)
const readingSuspended=computed(()=>detailOpen.value||historyOpen.value||inlineTodayOpen.value||rosterOpen.value||communityOpen.value)
const primaryMode=computed(()=>pendingEntrySend.value||submitting.value?'submitting':task.value.submitUnknown||task.value.readUnavailable?'check':task.value.cancelPhase==='unknown'?'check':['requesting','confirming'].includes(task.value.cancelPhase)||task.value.status==='cancel_requested'?'stopping':preparingSend.value||canCancel.value?'stop':voiceMode.value?'keyboard':hasDraftContent.value?'send':'voice')
const canCheckTask=computed(()=>!disposed&&visible&&flowScope===storageContext()&&returnVerified.value&&!task.value.invalidated&&!!task.value.requestId&&(task.value.submitUnknown||task.value.readUnavailable||task.value.cancelPhase==='unknown')&&!retryBusy.value)
async function checkTaskStatus(){if(canCheckTask.value)await flow.refresh()}
const recoveryNotice=computed(()=>{
  if(task.value.cancelPhase==='error')return task.value.cancelError||'停止未成功，可以重试。'
  if(chatBusy.value||liveAnswer.value||taskMessageIssue.value||failedTask.value)return ''
  return task.value.error||task.value.notice||''
})
watch(question,()=>{textVersion++},{flush:'sync'})
function markDraftInput(){textVersion++}
function captureDraft(){return {scope:storageContext(),conversation:conversationId.value,text:question.value,textVersion,quote:quoteDraft.value,quoteVersion,imageVersion:draftVersion,path:draftImage.value?.localPath||draftImage.value?.path||''}}
function settleDraft(snapshot){
 if(!snapshot||snapshot.consumeDraft===false||snapshot.scope!==storageContext()||snapshot.conversation!==conversationId.value||snapshot.requestId&&snapshot.requestId!==task.value.requestId)return
 if(snapshot.textVersion===textVersion&&question.value===snapshot.text){question.value='';uni.hideKeyboard?.()}
 if(snapshot.quoteVersion===quoteVersion)quoteDraft.value=null
 if(snapshot.path&&snapshot.imageVersion===draftVersion&&(draftImage.value?.localPath||draftImage.value?.path)===snapshot.path)removeDraft()
}
function failLocalSend(operation=localSend.value){
 if(operation?.message?.status==='cancelled')return
 // A failed local preparation may restore only the untouched composer it cleared.
 if(!operation||disposed||operation.scope!==storageContext()||operation.generation!==sendGeneration||task.value.invalidated||!messages.value.includes(operation.message)||operation.message.requestId&&task.value.submitUnknown)return
 operation.message.status='failed'
 if(operation.consumeDraft!==false&&question.value===''&&textVersion===operation.clearedVersion){question.value=operation.message.text;quoteDraft.value=operation.message.replyQuote||null}
}
function stopQuestion(){
 if(!preparingSend.value)return flow.cancelRequest()
 const operation=localSend.value
 if(!operation||disposed||!visible||operation.scope!==storageContext()||operation.generation!==sendGeneration)return
 // No AI request exists yet. Invalidate both preparation and its late reads;
 // an empty conversation may finish creating, but this question cannot submit.
 operation.message.status='cancelled'
 const needsReturnVerify=!returnVerified.value&&entryReady.value
 epoch++;sendGeneration++;activeSendFlight=null;localSend.value=null;sendPhase.value='';pendingUser=null;submittedDraft=null
 sending.value=false;restoring=false;returning.value=false;returnFlight=null;chatError.value='';flow.pause()
 if(needsReturnVerify)void refreshReturn()
}
function rememberReading(value){
  if(readingSuspended.value)return
  reading.value=value
  if(value.following){latestAvailable.value=false;markReplySeen()}
  else{scrollRevision++;scrollTarget.value=''}
}
watch(readingSuspended,locked=>{scrollRevision++;if(locked)reading.value={...reading.value,following:false}},{flush:'sync'})
function canRetryMessage(message){
 return !disposed&&visible&&flowScope===storageContext()&&returnVerified.value&&message.role==='user'&&message.status==='unknown'&&!!message.requestId&&message.requestId===task.value.requestId&&task.value.submitUnknown&&task.value.canRetry&&!retryBusy.value
}
function messageStatus(message){
 const copy={cancelled:'本次已停止，未生成完整回复。',failed:'本次处理失败，可编辑原问题后重试。',rejected:'本次请求未被接受，请核对资料后重试。',interrupted:'本次处理已中断，可编辑原问题后重试。',unknown:'提交结果待确认，请先核对原任务，避免重复发送。'}
 const retryable=canRetryMessage(message),scope=storageContext(),ticket=epoch,conversation=conversationId.value
 const reason=message.errorCode==='daily_plan_version_changed'?mealVersionChangedText:typeof failureText[message.errorCode]==='string'?failureText[message.errorCode]:''
 const checkable=message.status==='unavailable'&&message.requestId===task.value.requestId&&canCheckTask.value
 const editable=message.status!=='unavailable'&&hasMessageIssue(message)&&(!!message.text||!!message.image)&&!voiceBusy.value&&!chatBusy.value&&!conversationReadOnly.value&&!hasDraftContent.value&&!draftSaving.value
 uni.showModal({title:'消息状态',content:checkable?'暂时无法读取本次回复，系统仍在自动恢复。可以立即重新读取，无需重复发送。':retryable?'提交结果尚未确认，正在自动核对。也可以使用原请求重试提交。':reason||copy[message.status]||'这条消息尚未完成。',
  showCancel:checkable||retryable||editable,confirmText:checkable?'重新读取':retryable?'重试原问题':editable?'编辑问题':'知道了',...(retryable?{cancelText:'继续等待'}:editable?{cancelText:'取消'}:{}),
  success:result=>{
   if(!result.confirm||disposed||!visible||scope!==storageContext()||ticket!==epoch||conversation!==conversationId.value)return
   if(checkable&&message.requestId===task.value.requestId&&canCheckTask.value)void checkTaskStatus()
   else if(retryable&&canRetryMessage(message))void retryQuestion()
   else if(editable&&!voiceBusy.value&&!chatBusy.value&&!conversationReadOnly.value&&!hasDraftContent.value&&!draftSaving.value){
    question.value=message.text||'';draftVersion++;draftImage.value=message.image?{...message.image}:null;draftError.value='';voiceMode.value=false
   }
  }})
}
let disposed=false,visible=true,loading=null,returnFlight=null,activeSendFlight=null,pendingHiddenScroll=false,epoch=0,pageScope=storageContext(),flowScope=pageScope,draftVersion=0,sendGeneration=0,openingCamera=false,pendingUser=null,submittedDraft=null,desiredType='consultation',restoring=false,suspended=false,loadedDate='',startNewHandled=false
function canPrefetchSwapMeal(plan,item){
  if(!plan||!item)return false
  const mealType=item.meal_type
  if((plan.needs_regeneration||[]).includes(mealType)||item.purchase_ready===false)return false
  const policy=plan.roster?.[mealType]||{}
  if(policy.execution_locked||['pending','failed'].includes(policy.status))return false
  if(item.source?.kind==='formal')return false
  return (item.meal?.dishes||[]).some(dish=>{
    if(typeof dish?.swappable==='boolean')return dish.swappable
    const origin=dish?.origin||{}
    const anchor=origin?.source?.kind==='replacement'?origin.anchor:origin
    if(anchor?.source?.kind)return anchor.source.kind==='reference'
    return item.source?.kind==='reference'||item.source?.kind==='selection'&&(!!dish?.file_id||dish?.recipe_text_source==='original')
  })
}
function swapPrefetchMeals(){
  const plan=todayMenu.plan
  if(!plan||plan.status!=='ready'||plan.date!==localDate())return []
  const eligible=new Set((plan.meals||[]).filter(item=>canPrefetchSwapMeal(plan,item)).map(item=>item.meal_type))
  if(!eligible.size)return []
  const opened=[]
  for(let i=visibleMessages.value.length-1;i>=0;i--){
    const message=visibleMessages.value[i]
    if(!message?.menuView||!verifiedMealView(message))continue
    for(const mealType of message.planMeals||[]){
      if(eligible.has(mealType)&&!opened.includes(mealType))opened.push(mealType)
    }
  }
  const hour=new Date().getHours()
  const byTime=hour<10?['breakfast','lunch','dinner']:hour<15?['lunch','dinner','breakfast']:['dinner','lunch','breakfast']
  for(const mealType of [...byTime,...eligible]){
    if(eligible.has(mealType)&&!opened.includes(mealType))opened.push(mealType)
  }
  return opened
}
const swapEnabled=computed(()=>swapVisible.value&&!!profile.value&&pageScope===storageContext()&&todayMenu.verified&&todayMenu.plan?.date===localDate()&&!todayMenu.checking&&todayMenu.phase!=='generating'&&!todayMenuClient.isGenerating()&&!activePlanStatus(todayMenu.plan?.pending?.status)&&!activePlanStatus(todayMenu.pending?.status)&&!planRunning.value)
const stopDishSwap=watchDishSwap({client:swapClient,plan:()=>todayMenu.plan,enabled:()=>swapEnabled.value,mealTypes:swapPrefetchMeals})
// UI lifecycle is independent from request epochs and session restoration.
const entryView=ref({phase:'home',engaged:false,generation:0})
const textFocusRequested=ref(false),inputFocused=ref(false),composerIntent=ref(false),cameraPending=ref(false)
const keyboardView=ref({height:0,offsetTop:0,keyboardOpen:false,homeHeight:0})
watch(()=>keyboardView.value.height,()=>{if(reading.value.following)queueScroll()})
let intentTimer,blurTimer,intentGeneration=0
// Opening the history drawer preserves the underlying welcome view.
const entryBlocked=computed(()=>!!(historyLoading.value||historyError.value||historyNotice.value||continuationChecking.value||continuationError.value||detailOpen.value||props.route.taskType||presentation.value.initialResults||failedTask.value||onboardingPending.value||entryError.value||chatError.value||familyPanel.value||inlineTodayOpen.value||rosterOpen.value||communityOpen.value||task.value.error||task.value.notice||task.value.canRetry||task.value.invalidated||task.value.consentOption||task.value.result?.type==='needs_input'||needsProfileLink.value))
const entryContext=computed(()=>({
  eligible:(entryReady.value||!props.route.taskType&&props.route.entry!=='conversation'&&props.route.from!=='onboarding'&&!props.route.preparation)&&presentation.value.welcome&&!entryBlocked.value,
  hasMessages:messages.value.length>0,hasDraft:hasDraftContent.value||!!draftError.value,
  blocked:entryBlocked.value,busy:chatBusy.value||voiceBusy.value||draftSaving.value||cameraPending.value,
  focused:inputFocused.value||textFocusRequested.value,keyboardOpen:keyboardView.value.keyboardOpen,
  voiceMode:voiceMode.value,intent:composerIntent.value||rosterRetainsConversation.value,
}))
const entryMotion=createChatEntryTransition({read:()=>entryContext.value,onChange:value=>{entryView.value=value}})
let keyboardPlatform='native',keyboardBrowser
// #ifdef H5
keyboardPlatform='h5';keyboardBrowser=typeof window==='undefined'?undefined:window
// #endif
const keyboardLayout=createChatKeyboardLayout({platform:keyboardPlatform,api:uni,browser:keyboardBrowser,onChange:value=>{keyboardView.value=value}})
const viewportStyle=computed(()=>keyboardView.value.height>0?{height:keyboardView.value.height+'px',...(keyboardPlatform==='h5'?{position:'fixed',top:keyboardView.value.offsetTop+'px',left:'0',right:'0'}:{})}:{})
const welcomeMounted=computed(()=>entryView.value.phase==='leaving'||entryView.value.phase==='home'&&entryContext.value.eligible)
const showConversationMealMenu=computed(()=>!welcomeMounted.value&&(
  entryView.value.engaged||props.route.entry==='conversation'||props.route.taskType||
  presentation.value.initialResults||visibleMessages.value.length>0
))
const welcomeDensity=computed(()=>keyboardView.value.homeHeight>0?(keyboardView.value.homeHeight<=660?'small':keyboardView.value.homeHeight<=720?'medium':'large'):'')
watch(entryContext,()=>entryMotion.reconcile())
watch(()=>entryView.value.phase,phase=>keyboardLayout.freeze(phase!=='home'))
function handleInputFocus(event){
  clearTimeout(blurTimer);inputFocused.value=true;rosterRetainsConversation.value=false;entryMotion.enter();keyboardLayout.focus(true)
  // Focus can carry the first keyboard height before the global height callback.
  const height=Number(event?.detail?.height ?? event?.height)
  if(Number.isFinite(height)&&height>0)keyboardLayout.keyboard({height})
}
function handleInputBlur(){
  textFocusRequested.value=false;keyboardLayout.focus(false);clearTimeout(blurTimer)
  // Blur may precede a send/camera click. Let that intent settle first.
  blurTimer=setTimeout(()=>{inputFocused.value=false;entryMotion.reconcile()},120)
}
function handleKeyboardHeightChange(event){keyboardLayout.keyboard(event)}
function holdComposerIntent(){
  if(chatBusy.value||voiceBusy.value||draftSaving.value)return
  clearTimeout(intentTimer);composerIntent.value=true
  const ticket=++intentGeneration
  intentTimer=setTimeout(()=>{if(ticket===intentGeneration)composerIntent.value=false},800)
}
function releaseComposerIntent(){clearTimeout(intentTimer);intentGeneration++;composerIntent.value=false}
function settleComposerPress(){
  clearTimeout(intentTimer)
  const ticket=++intentGeneration
  intentTimer=setTimeout(()=>{if(ticket===intentGeneration)composerIntent.value=false},120)
}
function resumeEntryUI(){cameraPending.value=false;keyboardLayout.start();entryMotion.resume();keyboardLayout.refresh()}
function pauseEntryUI(){clearTimeout(blurTimer);releaseComposerIntent();entryMotion.pause();inputFocused.value=false;textFocusRequested.value=false;keyboardLayout.stop()}
function openRoster(){
 if(mealViewBlocked.value||!todayMenu.plan)return
 rosterRetainsConversation.value=!welcomeMounted.value;rosterOpen.value=true
}
function resetEntryUI(){rosterOpen.value=false;rosterRetainsConversation.value=false;clearTimeout(blurTimer);releaseComposerIntent();inputFocused.value=false;textFocusRequested.value=false;cameraPending.value=false;entryMotion.reset()}
function createChatSession(scope=storageContext()){
  const session={scope}
  session.flow=createHealthTaskFlow({daily:true,onChange:next=>{
    if(disposed||session.scope!==storageContext())return
    if(session===activeChat){
      if(next.invalidated)forgetConversationActivity(conversationThreadId.value)
      applyChatTask(next)
      if(!historyDenied)updateReplyActivity(conversationThreadId.value,next,{
        id:conversationId.value,selection:referenceSelection,memberId:historyMemberId.value,
      })
    }else if(session.memberId===historyMemberId.value&&parkedChats.get(session.threadId)===session){
      session.state=next
      if(next.invalidated){
        parkedChats.delete(session.threadId);session.view=null
        conversationHistory.invalidate(next.invalidatedThreadId||session.threadId,session.memberId)
      }
      updateReplyActivity(session.threadId,next,session)
    }
  }})
  return session
}
let activeChat=createChatSession(),flow=activeChat.flow
let activityScope='',activityMember='',activityTimer=null
const replyBadges=computed(()=>Object.fromEntries(Object.entries(replyActivity.value)
  .filter(([,item])=>item.length>item.seen||item.running&&!item.length)
  .map(([id,item])=>[id,item.length>item.seen?'unread':'generating'])))

function flushReplyActivity(){
  if(activityTimer!==null)clearTimeout(activityTimer)
  activityTimer=null
  if(!activityMember||activityScope!==storageContext())return
  const recent=Object.entries(replyActivity.value).slice(-100)
  try{scopedStorage.setStorageSync('conversation-reply-activity:'+activityMember,Object.fromEntries(recent))}catch{}
}
function syncReplyActivity(memberId){
  const scope=storageContext()
  if(scope===activityScope&&memberId===activityMember)return
  flushReplyActivity()
  if(activityMember&&memberId!==activityMember)releaseParkedChats()
  activityScope=scope;activityMember=memberId
  const saved=memberId&&scopedStorage.getStorageSync('conversation-reply-activity:'+memberId)
  replyActivity.value=saved&&typeof saved==='object'&&!Array.isArray(saved)?saved:{}
}
function storeReplyActivity(threadId,item){
  const updated={...replyActivity.value}
  delete updated[threadId]
  if(item)updated[threadId]=item
  replyActivity.value=updated
  if(activityTimer===null)activityTimer=setTimeout(flushReplyActivity,240)
}
function forgetConversationActivity(threadId){
  const parked=parkedChats.get(threadId)
  if(parked){
    parkedChats.delete(threadId)
    parked.flow.hide()
  }
  if(replyActivity.value[threadId])storeReplyActivity(threadId,null)
}
function updateReplyActivity(threadId,next,owner){
  if(!threadId||!owner.memberId||props.route.taskType)return
  syncReplyActivity(owner.memberId)
  const previous=replyActivity.value[threadId]
  if(next.invalidated){if(previous)storeReplyActivity(threadId,null);return}
  if(!next.requestId||!next.entry?.thread_id)return
  const running=!!next.submitUnknown||activePlanStatus(next.status)
  const same=previous?.requestId===next.requestId
  if(!running&&!same)return // Viewing a completed history item does not make it unread.
  const terminal=['completed','failed','rejected','interrupted','cancelled'].includes(next.status)
  if(!terminal&&!running)return
  const result=next.result
  const streamed=next.streamText?.trim()?next.streamOffset||Array.from(next.streamText).length:0
  const streamMessage=streamed?next.streamMessageId:same?previous.streamMessage:''
  const sameBody=same&&(!streamMessage||!previous.streamMessage||streamMessage===previous.streamMessage)
  const finalBody=result?.type==='answer'?Array.from(result.text.trim()).length:
    result?.type==='needs_input'?Array.from(result.questions.join('\n').trim()).length:result?.type==='business'?1:0
  const length=terminal?finalBody:Math.max(streamed,sameBody?previous.length:0)
  const seen=sameBody?Math.min(previous.seen,length):0
  if(same&&streamMessage===previous.streamMessage&&running===previous.running&&length===previous.length&&seen===previous.seen)return
  storeReplyActivity(threadId,{requestId:next.requestId,streamMessage,running,length,seen,id:owner.id,
    taskThread:next.entry.thread_id,taskType:next.taskType,taskMember:next.memberId,
    ...(next.taskType==='reference_meal_preview'?{selection:owner.selection}:{})})
}
function markReplySeen(){
  const threadId=conversationThreadId.value,item=replyActivity.value[threadId],next=task.value
  if(!item||item.seen===item.length||item.requestId!==next.requestId||!visible||
     historyDenied||readingSuspended.value||!reading.value.following||!liveAnswer.value&&!next.result)return
  storeReplyActivity(threadId,{...item,seen:item.length})
}
function activateChat(session){
  activeChat=session;flow=session.flow
}
function releaseParkedChats(){
  const sessions=[...parkedChats.values()]
  parkedChats.clear()
  for(const session of sessions)session.flow.hide()
}
function pauseParkedChats(){
  for(const session of parkedChats.values())if(replyActivity.value[session.threadId]?.running){
    if(!session.state?.requestId){
      parkedChats.delete(session.threadId);session.flow.hide();continue
    }
    session.paused=true;session.flow.pause()
  }
  flushReplyActivity()
}
function trimParkedChats(){
  const settled=[...parkedChats.values()].filter(session=>!replyActivity.value[session.threadId]?.running)
  for(const session of settled.slice(0,-8)){
    parkedChats.delete(session.threadId)
    session.flow.hide()
  }
}
function recoverParkedChats(){
  if(props.route.taskType||!historyMemberId.value)return
  const memberId=historyMemberId.value
  syncReplyActivity(memberId)
  for(const [threadId,item] of Object.entries(replyActivity.value)){
    if(!item.running||threadId===conversationThreadId.value)continue
    const existing=parkedChats.get(threadId)
    if(existing&&(existing.state?.requestId||existing.state?.loading)){
      if(existing.paused){existing.paused=false;void existing.flow.resume()}
      continue
    }
    if(existing){parkedChats.delete(threadId);existing.flow.hide()}
    const taskType=item.taskType,selection=item.selection
    if(taskType!=='consultation'&&!(taskType==='reference_meal_preview'&&selection?.family_id===profile.value?.householdId))continue
    if(taskType==='consultation'&&(item.taskMember!==memberId||threadId!==item.taskThread))continue
    const session=Object.assign(createChatSession(),{threadId,memberId,id:item.id,selection})
    parkedChats.set(threadId,session)
    const identity=taskType==='consultation'?{threadId}:{rootThreadId:threadId}
    void session.flow.open(item.taskMember,taskType,selection,{conversationId:item.id,...identity}).then(()=>{
      if(parkedChats.get(threadId)!==session||!visible||session.scope!==storageContext())return
      const next=session.state
      if(!next?.requestId&&next?.available){
        if(taskType==='consultation')return session.flow.restoreRequest(item.requestId,{preferActive:true})
        return session.flow.restoreReferenceRequest(item.taskThread,item.requestId)
      }
    }).catch(()=>{})
  }
}
function applyChatTask(next){
  if(!disposed&&visible&&next.invalidated&&Number(next.failureStatus)===401&&(!getSession()?.token||flowScope===storageContext())){requireLogin();return}
  if(disposed||flowScope!==storageContext()||historyDenied)return
  task.value=next
  if(!restoring&&profile.value&&next.taskType==='reference_meal_preview'&&next.requestId&&referenceSelection?.plan_date&&['completed','failed','cancelled','interrupted','rejected'].includes(next.status)){
    const key=next.requestId+':'+next.status
    if(key!==refreshedTerminal){
      refreshedTerminal=key;const mine=epoch,scope=storageContext()
      const versionChanged=next.result?.code==='daily_plan_version_changed'
      if(versionChanged&&!sending.value&&visible)uni.showToast({title:mealVersionChangedText,icon:'none',duration:3500})
      void loadDailyPlan(profile.value.householdId,referenceSelection.plan_date,mine,scope,{fresh:next.status==='completed'||versionChanged}).catch(e=>{if(!disposed&&visible&&mine===epoch&&scope===storageContext())mealReadError.value=e.message})
    }
  }
  rememberSpecialTask(next)
  if(next.streamText||next.streamStatus)queueScroll()
  if(next.invalidated){
    conversationHistory.invalidate(next.invalidatedThreadId||conversationThreadId.value,historyMemberId.value)
    if(continuationChecking.value&&next.taskType==='reference_meal_preview'&&next.invalidatedThreadId){
      messages.value=messages.value.filter(m=>m.threadId!==next.invalidatedThreadId)
      continuationError.value='关联餐单的授权或来源已变化，请重新核对。'
    }else{
      historyDenied=true;messages.value=[];submittedDraft=null;pendingUser=null
      if(!restoring&&!returning.value){
        const mine=epoch,scope=storageContext()
        void Promise.resolve().then(()=>{if(!disposed&&visible&&mine===epoch&&scope===storageContext())return recoverEntry({resetConversation:true})})
      }
    }
    return
  }
  if(pendingUser&&next.requestId){pendingUser.requestId=next.requestId;pendingUser.localOnly=false;pendingUser.status=next.status||'sending';sendPhase.value=''}
  if(submittedDraft&&!submittedDraft.requestId&&pendingUser&&next.requestId)submittedDraft.requestId=next.requestId
  if(next.submitUnknown&&next.requestId&&!messages.value.some(m=>m.role==='user'&&m.requestId===next.requestId)){
    messages.value.push({threadId:next.entry?.thread_id||conversationThreadId.value,id:'pending-'+next.requestId,role:'user',requestId:next.requestId,text:next.pendingText||'',...(next.pendingQuote?{replyQuote:next.pendingQuote}:{}),status:'unknown',...(next.pendingImages?.[0]?{image:{localPath:next.pendingImages[0]}}:{})})
  }
  const outgoing=messages.value.find(m=>m.role==='user'&&m.requestId===next.requestId)
  if(outgoing){
    outgoing.historyCached=false
    outgoing.status=messageDeliveryStatus(next)
    outgoing.threadId=next.entry?.thread_id||outgoing.threadId
    if(next.result?.type==='error')outgoing.errorCode=next.result.code
    if(!next.submitUnknown&&next.status!=='提交中'&&!['failed','rejected','interrupted'].includes(next.status)&&submittedDraft?.requestId===next.requestId){
      settleDraft(submittedDraft)
      submittedDraft=null
    }
  }
  if(next.result&&next.requestId&&!(next.result.type==='error'&&!props.route.taskType)){
    const id=next.requestId+'-answer',index=messages.value.findIndex(m=>m.requestId===next.requestId&&m.role==='assistant')
    const result=next.result
    const candidates=result.type==='business'&&result.kind==='meal_plan_candidates'
    if(result.type==='business'&&isReferencePlan(result.data)){
      latestReference.value=result.data
    }
    const message={historyCached:false,threadId:next.entry?.thread_id||conversationThreadId.value,id:messages.value[index]?.id||id,serverMessageId:next.finalMessageId,quoteSelectable:result.type==='answer',requestId:next.requestId,role:'assistant',createdAt:messages.value[index]?.createdAt||new Date().toISOString(),citations:result.citations||[],followups:result.followups||[],
      text:result.type==='answer'?result.text:result.type==='needs_input'?result.questions.join('\n'):result.type==='error'?(result.message||failureText[result.code]||'这次处理未能完成，请重新读取或编辑问题后再试。'):candidates?'待核对候选已返回，个人适用性尚未确认。':isReferencePlan(result.data)?mealPairingText(result.data):'餐单结果已返回，请核对后决定是否使用。',
      memberId:next.memberId,recordedMeals:candidates?[]:continuationChecking.value&&!result.recordedMeals?.length?(messages.value[index]?.recordedMeals||[]):result.recordedMeals||messages.value[index]?.recordedMeals||[],purchaseOffers:candidates?[]:result.purchaseOffers||[],error:result.type==='error',errorCode:result.code,retryable:result.retryable===true,business:result.type==='business'?result:null,planDate:!candidates&&isReferencePlan(result.data)?result.data.plan_date:'',planMeals:!candidates&&isReferencePlan(result.data)?(result.data.meals||[]).map(meal=>meal.meal_type):undefined}
    if(index<0)messages.value.push(message);else messages.value[index]={...messages.value[index],...message,historyCached:false}
    if(!restoring&&!returning.value&&visible)queueScroll()
  }
  if(next.result?.kind!=='meal_plan_candidates'&&next.requestId&&Array.isArray(next.recordedMeals)&&(!continuationChecking.value||next.recordedMeals.length)){
    const turns=messages.value.filter(row=>row.requestId===next.requestId)
    for(const row of turns)row.recordedMeals=[]
    const target=turns.find(row=>row.role==='assistant')||turns.find(row=>row.role==='user')
    if(target)target.recordedMeals=next.recordedMeals
  }
}
const client=createDailyArrangementClient({state,send:request,context:()=>({scope:storageContext(),familyId:getSession()?.householdId}),storage:scopedStorage,newId:newHealthRequestId,beforeStart:requirePlanningReady})
const familyClient=createDailyArrangementClient({state:familyState,send:request,context:()=>({scope:storageContext(),familyId:getSession()?.householdId}),storage:scopedStorage,newId:newHealthRequestId,beforeStart:requirePlanningReady})
function updateMealReceipt(record){
  for(const message of messages.value){
    if(message.recordedMeals?.some(row=>row.id===record.id))message.recordedMeals=message.recordedMeals.map(row=>row.id===record.id?record:row)
  }
}
function requirePlanningReady(){
  const capability=profile.value?.healthConfiguration?.meal_plan
  if(capability?.available===false)throw Object.assign(new Error('营养服务暂未就绪：'+(capability.reason||'请先完成服务配置')+'。配置完成后重新读取即可。'),{businessCode:'daily_dependencies_not_ready',retryable:false})
  const diners=profile.value?.defaultDiners
  if(diners?.length && diners.some(id=>!profile.value.members.find(member=>member.id===id)?.healthMemberId))throw Object.assign(new Error('有就餐成员的健康资料尚未就绪，请在家庭档案中核对。'),{businessCode:'daily_member_sources_unavailable',retryable:false})
}
async function familyPlan(text,retry=false){
  text=retry?familyIntent.value:String(text||'');if(!retry)familyIntent.value=text
  const scope=storageContext(),mine=epoch,snapshot=captureDraft()
  const intent=parseChatMealIntent(text,localDate())
  if(!intent)return
  familyPanel.value=true;mealPlanReady.value=false;mealPlanAudience.value=intent.audience
  const isCurrent=()=>!disposed&&visible&&mine===epoch&&scope===storageContext()
  const arrangement=await loadChatMealPlan(intent,{client:familyClient,state:familyState,profile:profile.value,isCurrent,retry})
  if(!isCurrent())return
  mealPlanReady.value=!!arrangement
  if(!arrangement){chatError.value=familyState.error||'餐单仍在处理中，请继续读取本次安排。';return}
  if(snapshot.text.trim()===text)settleDraft(snapshot)
  if(state.date===intent.date){await client.load(intent.date);if(!isCurrent())return;cardVisible.value=state.phase==='ready'}
  await scrollLatest()
}
async function familyMembers(ids){
  const choice=familySelection.value;familySelection.value=null;if(!choice)return
  const scope=storageContext(),mine=epoch,snapshot=captureDraft();await familyClient.changeMembers(choice.type,ids)
  if(disposed||!visible||mine!==epoch||scope!==storageContext())return
  if(!familyState.error&&familyState.date===state.date){await client.load(state.date);if(disposed||!visible||mine!==epoch||scope!==storageContext())return}
  if(!familyState.error&&snapshot.text.trim()===choice.question)settleDraft(snapshot)
}
function openFamilyMeal(meal){openFormalDetail(meal,familyState.arrangement,familyState.date)}
/** 自动跟随只作用于当前对话；每次渲染等待后重新检查阅读状态。 */
async function scrollLatest({force=false}={}){
 const mine=++scrollRevision,scope=storageContext(),conversation=conversationId.value
 const valid=()=>!disposed&&visible&&mine===scrollRevision&&scope===storageContext()&&conversation===conversationId.value&&!readingSuspended.value&&!selection.state.owner&&(force||reading.value.following)
 if(!valid()){if(!disposed&&visible)latestAvailable.value=true;return}
 if(force){reading.value={...reading.value,following:true};latestAvailable.value=false}
 await nextTick();if(!valid())return
 scrollTarget.value=''
 await nextTick();if(!valid())return
 scrollTarget.value='chat-bottom-anchor';latestAvailable.value=false
 markReplySeen()
}
function queueScroll(){
 if(disposed||!visible||!messages.value.length&&!liveAnswer.value)return
 if(readingSuspended.value||!reading.value.following){latestAvailable.value=true;return}
 if(scrollTimer!==null)return
 scrollTimer=setTimeout(()=>{scrollTimer=null;void scrollLatest()},180)
}

function stopPlanTimers(){Object.values(planTimers).forEach(timer=>clearTimeout(timer));planTimers={};planPolls={};Object.values(weeklyTimers).forEach(timer=>clearTimeout(timer));weeklyTimers={};weeklyRetryGeneration++;weeklyBusy.value=false;weeklyOpenDate.value='';weeklyOpenGroup.value='';weeklyDetail.value=null}
function upsertWeeklyPlan(plan){
  const createdAt=plan.created_at||new Date().toISOString()
  if(plan.group_id===weeklyOpenGroup.value&&plan.status!=='ready'){weeklyOpenDate.value='';weeklyOpenGroup.value='';weeklyDetail.value=null}
  messages.value=messages.value.filter(message=>!(message.localOnly&&message.id===plan.request_id))
  const rows=[
    {id:'weekly:'+plan.group_id+':user',role:'user',text:plan.question,createdAt,status:'sent',weeklyGroupId:plan.group_id},
    {id:'weekly:'+plan.group_id+':assistant',role:'assistant',text:'',createdAt:new Date(Date.parse(createdAt)+1).toISOString(),weeklyGroupId:plan.group_id,weeklyPlan:plan},
  ]
  for(const row of rows){const index=messages.value.findIndex(message=>message.id===row.id);if(index<0)messages.value.push(row);else messages.value[index]={...messages.value[index],...row}}
  messages.value.sort((a,b)=>(Date.parse(a.createdAt)||0)-(Date.parse(b.createdAt)||0))
  queueScroll()
}
function pollWeeklyPlan(groupId,threadId){
  if(weeklyTimers[groupId])clearTimeout(weeklyTimers[groupId])
  const scope=storageContext(),mine=epoch
  weeklyTimers[groupId]=setTimeout(async()=>{
    delete weeklyTimers[groupId]
    if(disposed||!visible||scope!==storageContext()||mine!==epoch||!profile.value)return
    try{
      const plan=await readWeeklyMealPlan(profile.value.householdId,threadId,groupId)
      if(disposed||!visible||scope!==storageContext()||mine!==epoch)return
      upsertWeeklyPlan(plan)
      if(plan.status==='generating')pollWeeklyPlan(groupId,threadId)
    }catch(error){
      if(!disposed&&visible&&scope===storageContext()&&mine===epoch){
        chatError.value=error.message||'多日餐单进度暂时无法读取，请稍后重试。'
        pollWeeklyPlan(groupId,threadId)
      }
    }
  },3000)
}
async function restoreWeeklyPlans(){
  if(props.route.taskType&&props.route.taskType!=='consultation')return
  const threadId=conversationThreadId.value,familyId=profile.value?.householdId
  if(!threadId||!familyId)return
  const scope=storageContext(),mine=epoch
  try{
    const plans=await listWeeklyMealPlans(familyId,threadId)
    if(disposed||!visible||scope!==storageContext()||mine!==epoch||threadId!==conversationThreadId.value)return
    for(const plan of plans){upsertWeeklyPlan(plan);if(plan.status==='generating')pollWeeklyPlan(plan.group_id,threadId)}
  }catch(error){if(!disposed&&visible&&scope===storageContext()&&mine===epoch)chatError.value=error.message||'多日餐单暂时无法读取。'}
}
async function openWeeklyDay(date,groupId){
  if(weeklyOpenDate.value===date&&weeklyOpenGroup.value===groupId){weeklyOpenDate.value='';weeklyOpenGroup.value='';weeklyDetail.value=null;return}
  if(!profile.value)return
  const scope=storageContext(),mine=epoch
  try{const detail=await readWeeklyMealDay(profile.value.householdId,conversationThreadId.value,groupId,date);if(!disposed&&visible&&scope===storageContext()&&mine===epoch){weeklyDetail.value=detail;weeklyOpenDate.value=date;weeklyOpenGroup.value=groupId}}
  catch(error){if(!disposed&&visible&&scope===storageContext()&&mine===epoch)chatError.value=error.message||'这一天的餐单暂时无法读取。'}
}
async function retryWeeklyPlan(plan){
  if(weeklyBusy.value||!profile.value||!conversationThreadId.value)return
  const scope=storageContext(),mine=epoch,threadId=conversationThreadId.value,familyId=profile.value.householdId
  const current=()=>!disposed&&visible&&scope===storageContext()&&mine===epoch&&threadId===conversationThreadId.value&&familyId===profile.value?.householdId
  const ticket=++weeklyRetryGeneration
  weeklyBusy.value=true
  try{const result=await retryWeeklyMealPlan(familyId,threadId,plan.group_id);if(!current())return;upsertWeeklyPlan(result);if(result.status==='generating')pollWeeklyPlan(result.group_id,threadId)}
  catch(error){if(current())chatError.value=error.message||'重试未完成，请稍后再试。'}
  finally{if(ticket===weeklyRetryGeneration)weeklyBusy.value=false}
}
function clearPrivate({preserveProfileIntent=false,preservePlanningPause=false}={}){rosterOpen.value=false;selection.close();quoteDraft.value=null;swapClient.clear();cancelHistorySelection();conversationHistory.clear();deniedHistoryThread.value='';todayMenuClient.clear({preserveProfileIntent,preservePlanningPause});clearEntryRetry(false);selectionGeneration++;historyDenied=false;historyReadOnly.value=false;historyLoading.value=false;historyError.value='';historyNotice.value='';continuationChecking.value=false;continuationError.value='';pendingEntrySend.value=null;clearReturnRetry();localSend.value=null;sendPhase.value='';scrollRevision++;latestAvailable.value=false;detailRef.value?.clear();resetEntryUI();onboardingPending.value=false;inlineTodayOpen.value=false;historyOpen.value=false;conversationId.value='';conversationThreadId.value='';conversationBusinessDate.value='';conversationDrafts.clear();releaseParkedChats();syncReplyActivity('');entryReady.value=false;returnVerified.value=false;returning.value=false;returnError.value='';prompts.value=[];promptDate.value='';promptProfileKey.value='';mealsLoading.value=false;mealReadError.value='';latestReference.value=null;dailyPlans.value={};stopPlanTimers();referenceSelection=null;refreshedTerminal='';newConversationWelcome.value=false;preparedThreadId.value='';epoch++;sendGeneration++;activeSendFlight=null;pendingHiddenScroll=false;sending.value=false;loading=null;returnFlight=null;profileLoading.value=false;const previousChat=activeChat;activateChat(createChatSession());previousChat.flow.hide();client.reset();familyClient.reset();familyPanel.value=false;familySelection.value=null;messages.value=[];question.value='';chatError.value='';profile.value=null;task.value={};selectedMeal.value=null;removeDraft();pendingUser=null;submittedDraft=null;voiceRef.value?.cancel();voiceBusy.value=false;voiceMode.value=false;cardVisible.value=false}
function rememberThread({migrateLegacy=false}={}){
  if(flowScope!==storageContext()||props.route.taskType&&props.route.taskType!=='consultation'||!task.value.entry?.thread_id||!task.value.memberId)return
  const key=`homepage-chat-threads:${task.value.memberId}:${localDate()}`,old=scopedStorage.getStorageSync(key)||[]
  const row={thread_id:task.value.entry.thread_id,task_type:task.value.taskType}
  scopedStorage.setStorageSync(key,[...old.filter(t=>t.thread_id!==row.thread_id),row].slice(-20))
  if(task.value.taskType==='consultation'){
    if(!conversationId.value)conversationId.value=row.thread_id
    conversationThreadId.value=row.thread_id
    conversationBusinessDate.value=task.value.entry.business_date||''
  }
  if(!conversationId.value)return
  const groupKey='conversation-threads:'+conversationId.value
  const grouped=scopedStorage.getStorageSync(groupKey)||[]
  const initial=grouped.length?grouped:migrateLegacy?old.filter(t=>t.task_type!=='consultation'||t.thread_id===row.thread_id):[]
  scopedStorage.setStorageSync(groupKey,[...initial.filter(t=>t.thread_id!==row.thread_id),{...row,memberId:task.value.memberId}].slice(-50))
  saveConversation()
  const title=messages.value.find(m=>m.role==='user'&&(m.text||m.image))
  if(title&&conversationThreadId.value)scopedStorage.setStorageSync(`conversation-summary:${historyMemberId.value}:${conversationThreadId.value}`,{title:(title.text||'[图片]').replace(/\s+/g,' ').trim().slice(0,36),updatedAt:new Date().toISOString()})
}
function saveConversation(){
  const memberId=selfProfileMember(profile.value)?.healthMemberId
  if(!memberId)return
  if(!conversationId.value||props.route.taskType)return
  const value={id:conversationId.value,threadId:conversationThreadId.value,memberId,businessDate:conversationBusinessDate.value,scope:storageContext()}
  scopedStorage.setStorageSync('homepage-conversation',value)
  if(value.threadId)scopedStorage.setStorageSync('conversation-index:'+value.threadId,value)
}
function readConversationTask(id){
  const legacy=scopedStorage.getStorageSync('homepage-chat-task')
  return (id&&scopedStorage.getStorageSync('homepage-chat-task:'+id))||
    (!id||legacy?.conversationId===id?legacy:null)
}
function saveConversationTask(value){
  if(value.conversationId&&!props.route.taskType)scopedStorage.setStorageSync('homepage-chat-task:'+value.conversationId,value)
  else scopedStorage.setStorageSync('homepage-chat-task',value)
}
function rememberSpecialTask(next){
  if(props.route.taskType&&props.route.taskType!=='consultation'||!conversationId.value||next.taskType!=='reference_meal_preview')return
  const key='conversation-task:'+conversationId.value
  if(next.invalidated||['cancelled','rejected'].includes(next.status)||next.status==='completed'&&next.result&&next.result.type!=='needs_input'&&!isReferencePlan(next.result.data)){
    scopedStorage.setStorageSync(key,null);return
  }
  if(!referenceSelection||!next.entry?.thread_id||!next.requestId)return
  scopedStorage.setStorageSync(key,{conversationId:conversationId.value,type:next.taskType,memberId:next.memberId,
    selection:referenceSelection,threadId:next.entry.thread_id,requestId:next.requestId,scope:storageContext()})
}
async function restoreSpecialTask(legacy,{readHistory=true}={}){
  if(props.route.taskType&&props.route.taskType!=='consultation'||!conversationId.value||conversationReadOnly.value||task.value.invalidated||task.value.submitUnknown||
    ['queued','dispatched','pending','running','recovering','cancel_requested'].includes(task.value.status))return
  const scope=storageContext(),mine=epoch,id=conversationId.value,key='conversation-task:'+id
  const saved=scopedStorage.getStorageSync(key)||legacy
  if(saved?.type!=='reference_meal_preview'||saved.conversationId!==id||saved.scope&&saved.scope!==scope||
    saved.selection?.family_id!==profile.value?.householdId)return
  const pointers=(scopedStorage.getStorageSync('conversation-threads:'+id)||[]).filter(row=>row.task_type===saved.type&&
    (!row.memberId||row.memberId===(saved.taskMemberId||saved.memberId))&&(!saved.threadId||row.thread_id===saved.threadId))
  if(!pointers.length)return
  try{
    const selection=chooseReference(profile.value,'',{today:localDate(),tomorrow:localDate(new Date(Date.now()+86400000)),previous:saved.selection})
    if(saved.selection.daily_base_version!==undefined)selection.daily_base_version=saved.selection.daily_base_version
    if(JSON.stringify(selection)!==JSON.stringify(saved.selection))return
    referenceSelection=selection
  }catch{return}
  await restoreChat(saved.type,{readHistory})
  if(disposed||!visible||scope!==storageContext()||mine!==epoch||id!==conversationId.value||task.value.invalidated)return
  if(task.value.memberId===(saved.taskMemberId||saved.memberId)&&pointers.some(row=>row.thread_id===task.value.entry?.thread_id)&&
    (!saved.requestId||task.value.requestId===saved.requestId)&&
    (task.value.result?.type==='needs_input'||isReferencePlan(task.value.result?.data)||task.value.submitUnknown||['queued','dispatched','pending','running','recovering','cancel_requested'].includes(task.value.status))){
    desiredType=saved.type;return
  }
  scopedStorage.setStorageSync(key,null);referenceSelection=null
  await restoreChat('consultation',{readHistory})
}
function visibleConversationMessage(message,explicit){
  if(!message.createdAt)return true
  if(explicit&&!conversationBusinessDate.value||props.route.taskType)return true
  return chatBusinessDate(message.createdAt)===(conversationBusinessDate.value||localDate())
}
async function restoreChat(type=desiredType,{fresh=false,pending=null,preserveView=false,readHistory=true,verifyEntry=false,alive=null}={}){
  if(!profile.value)return
  const scope=storageContext(),ticket=epoch
  const stillAlive=alive||(()=>!disposed&&ticket===epoch&&scope===storageContext())
  if(type==='reference_meal_preview'&&!referenceSelection)referenceSelection=chooseReference(profile.value,'今天三餐',{today:localDate(),tomorrow:localDate(new Date(Date.now()+86400000)),memberId:props.route.memberId})
  const anchor=type==='reference_meal_preview'?profile.value.members.find(m=>referenceSelection.participant_ids.includes(m.id)&&m.healthMemberId):null
  const id=pending?.member_id||anchor?.healthMemberId||props.route.memberId||selfProfileMember(profile.value)?.healthMemberId
  const capability=profile.value.healthConfiguration?.[['meal_preview','reference_meal_preview'].includes(type)?'meal_plan':type]
  if(capability?.available===false){
    flow.hide();task.value={}
    if(verifyEntry)throw Object.assign(new Error('咨询连接暂不可用'),{code:'CONSULTATION_UNAVAILABLE'})
    chatError.value='营养服务暂未就绪：'+(capability.reason||'请先完成服务配置')+'。配置完成后重新读取即可。';return
  }
  if(!id){
    flow.hide();task.value={}
    if(verifyEntry)throw Object.assign(new Error('咨询连接尚未就绪'),{code:'CONSULTATION_MEMBER_PENDING'})
    chatError.value='咨询连接尚未就绪，请稍后再试。';return
  }
  const selection=type==='reference_meal_preview'?referenceSelection:type==='diet_analysis'?{record_id:props.route.recordId,source_version:Number(props.route.version)}:props.route.indicatorChoice==='1'?scopedStorage.getStorageSync(`indicator-choice:${id}:${type}`):null
  flowScope=scope;restoring=true
  try{
    const options=(!props.route.taskType||props.route.taskType==='consultation')&&conversationId.value?{conversationId:conversationId.value,...(type==='consultation'&&conversationThreadId.value?{threadId:conversationThreadId.value}:type==='reference_meal_preview'&&conversationThreadId.value?{rootThreadId:conversationThreadId.value}:{})}:undefined
    await flow.open(id,type,selection,{...options,fresh})
    if(!stillAlive())return
    if(verifyEntry&&!task.value.available&&!task.value.invalidated&&!task.value.consentOption){
      throw Object.assign(new Error('咨询连接暂不可用'),{code:'CONSULTATION_UNAVAILABLE'})
    }
    if(pending&&!await flow.restoreReferenceRequest(pending.thread_id,pending.request_id))throw new Error('当前问题无法恢复，请重新读取。')
    if(!stillAlive())return
    if(task.value.entry?.thread_id){
      rememberThread({migrateLegacy:!options})
      if(!readHistory)return
      const currentThread=task.value.entry.thread_id
      const pointers=props.route.taskType?[{thread_id:currentThread}]:conversationId.value?(scopedStorage.getStorageSync('conversation-threads:'+conversationId.value)||[]):(scopedStorage.getStorageSync(`homepage-chat-threads:${id}:${localDate()}`)||[])
      if(!pointers.some(p=>p.thread_id===currentThread))pointers.push({thread_id:currentThread,memberId:id})
      const results=await Promise.allSettled(pointers.map(async p=>({...(await readChatSnapshot(p.thread_id)),threadId:p.thread_id,memberId:p.memberId||id})))
      if(!stillAlive()||task.value.invalidated)return
      const invalid=[]
      results.forEach((r,i)=>{if(r.status==='rejected'){if(![403,404,409,410].includes(Number(r.reason?.code)))throw r.reason;invalid.push(pointers[i].thread_id)}})
      if(invalid.length&&!props.route.taskType){
        scopedStorage.setStorageSync(conversationId.value?'conversation-threads:'+conversationId.value:`homepage-chat-threads:${id}:${localDate()}`,pointers.filter(p=>!invalid.includes(p.thread_id)))
        const legacyKey=`homepage-chat-threads:${id}:${localDate()}`
        scopedStorage.setStorageSync(legacyKey,(scopedStorage.getStorageSync(legacyKey)||[]).filter(p=>!invalid.includes(p.thread_id)))
        chatError.value='部分旧对话的授权或资料来源已变化，已停止展示；其他有效对话仍可读取。'
      }
      if(results.some((r,i)=>pointers[i].thread_id===currentThread&&r.status==='rejected'&&[409,410].includes(Number(r.reason?.code))))flow.invalidateThread()
      if(task.value.invalidated)return
      const snapshots=results.filter(r=>r.status==='fulfilled').map(r=>r.value)
      const saved=snapshots.flatMap(p=>p.messages.filter(m=>visibleConversationMessage(m,!!options?.conversationId)).map(m=>({...m,memberId:p.memberId||id,threadId:p.threadId})))
      const readableThreads=new Set(snapshots.map(snapshot=>snapshot.threadId))
      const unmatched=messages.value.filter(m=>!saved.some(row=>row.threadId===m.threadId&&(row.id===m.id||m.requestId&&row.requestId===m.requestId&&row.role===m.role)))
      // A history read can lag behind an answer already shown by the task flow.
      const live=unmatched.filter(m=>!m.localOnly&&m.historyCached===false&&readableThreads.has(m.threadId)&&visibleConversationMessage(m,!!options?.conversationId))
      messages.value=[...[...saved,...live].sort((a,b)=>(Date.parse(a.createdAt)||0)-(Date.parse(b.createdAt)||0)),...unmatched.filter(m=>m.localOnly)]
      rememberThread()
      if(visible){
        for(const date of new Set(saved.map(message=>message.planDate).filter(Boolean))){
          if(date!==localDate())void loadDailyPlan(profile.value.householdId,date,ticket,scope).catch(e=>{if(!disposed&&visible&&ticket===epoch&&scope===storageContext())mealReadError.value=e.message})
        }
      }
      const active=snapshots.find(s=>s.threadId===currentThread)?.runs.find(r=>['queued','dispatched','pending','running','cancel_requested'].includes(r.status))
      if(active?.request_id&&!task.value.submitUnknown&&(!task.value.requestId||task.value.status==='queued'&&active.request_id!==task.value.requestId))await flow.restoreRequest(active.request_id,{preferActive:true})
      if(!preserveView&&visible)await scrollLatest()
      if(visible)void restoreWeeklyPlans()
    }else if(readHistory&&!task.value.requestId&&!task.value.available)messages.value=messages.value.filter(m=>m.localOnly)
  }catch(e){if(stillAlive()){if(verifyEntry)throw e;chatError.value=e.message;if(readHistory&&[401,403,404,409,410].includes(Number(e.code))){messages.value=[];question.value='';removeDraft();submittedDraft=null}}}
  finally{if(stillAlive())restoring=false}
}
function load(){
  if(disposed)return
  clearEntryRetry();clearStall();stallAttempts=0;entryRecovering.value=false
  loginRedirecting=false
  if(loginUnlockTimer!==null){clearTimeout(loginUnlockTimer);loginUnlockTimer=null}
  selectionGeneration++;historyDenied=false;historyReadOnly.value=false;historyLoading.value=false;historyError.value='';historyNotice.value='';continuationChecking.value=false;continuationError.value='';switchingConversation.value=false
  clearReturnRetry()
  visible=true
  resumeEntryUI()
  return loadEntry(0)
}
async function loadEntry(recoveries,{skipOptional=false}={}){
  if(!getSession()?.token){requireLogin();return}
  if(loading)return loading
  const preserveView=!!profile.value&&loadedDate===localDate()&&pageScope===storageContext()
  entryReady.value=false
  if(pageScope!==storageContext()){clearPrivate();pageScope=storageContext();flowScope=pageScope}
  historyDenied=false
  if(!prompts.value.length||promptDate.value!==localDate())refreshPrompts()
  const mine=++epoch,scope=storageContext(),account=getSession()
  entryError.value=''
  profileLoading.value=true
  async function recoverSession(){
    // Discard every result from the previous scope before a bounded reread.
    const current=getSession()
    const sameIdentity=current?.token&&current.accountId===account?.accountId&&(!account?.householdId||current.householdId===account.householdId)
    const draft=sameIdentity?{text:question.value,image:draftImage.value,error:draftError.value,quote:quoteDraft.value}:null
    clearPrivate();pageScope=storageContext();flowScope=pageScope
    if(draft){question.value=draft.text;draftImage.value=draft.image;draftError.value=draft.error;quoteDraft.value=draft.quote||null}
    if(!current?.token||current.accountId!==account?.accountId||account?.householdId&&current.householdId!==account.householdId){
      requireLogin()
      return
    }
    if(recoveries>=1){entryError.value='连接暂不可用';retryEntryInBackground();return}
    return loadEntry(recoveries+1,{skipOptional})
  }
  loading=(async()=>{try{
    void ensureServiceNotice(request).catch(error=>{
      if(!disposed&&visible&&mine===epoch&&scope===storageContext()&&!['SERVICE_NOTICE_DECLINED','SESSION_CHANGED'].includes(error.code))
        uni.showToast({title:'服务声明暂未读取，使用 AI 前需重新核对',icon:'none'})
    })
    const next=await loadCloudProfile({openConsultation:true})
    if(disposed||!visible||mine!==epoch)return
    if(scope!==storageContext())return await recoverSession()
    profile.value=next
    onboardingPending.value=!!scopedStorage.getStorageSync('onboarding-preparation-pending')
    chatError.value=''
    if(props.route.question&&!question.value)question.value=String(props.route.question).slice(0,4000)
    if(props.route.indicatorChoice==='1'&&!question.value)question.value='请回顾我选择的实测记录，说明还需要补充哪些测量信息。'
    if(!next.completeProfile&&!next.onboarded){uni.redirectTo({url:'/pages/onboarding/index'});return}
    syncProfilePrompts()
    void todayMenuClient.open(next,{readOnly:!!next.consultationConsentRequired||!!readDinerDraft(next)})
    if(next.consultationConsentRequired){entryError.value=next.consultationError;return}
    // A plain entry is the product home. Only an explicitly selected existing
    // conversation may recover the previous pointer or legacy daily task.
    const resumePrevious=props.route.entry==='conversation'||props.route.from==='onboarding'||!!props.route.preparation
    const selfId=selfProfileMember(next)?.healthMemberId
    syncReplyActivity(selfId||'')
    const current=resumePrevious?scopedStorage.getStorageSync('homepage-conversation'):null
    if(!props.route.taskType&&!conversationId.value&&current&&current.memberId===selfId&&(!current.scope||current.scope===scope)){conversationId.value=current.id||'';conversationThreadId.value=current.threadId||'';conversationBusinessDate.value=current.businessDate||''}
    if(!props.route.taskType&&!conversationId.value&&!resumePrevious){
      // Reserve a local identity, without creating a server thread or replacing
      // the saved history selection. This also prevents the daily-thread fallback.
      conversationId.value=newHealthRequestId();newConversationWelcome.value=true
    }
    const resume=resumePrevious?readConversationTask(conversationId.value):null
    if(!props.route.taskType&&props.route.newConversation==='1'&&!startNewHandled){startNewHandled=true;conversationId.value=newHealthRequestId();conversationThreadId.value='';conversationBusinessDate.value='';historyReadOnly.value=false;newConversationWelcome.value=true;saveConversation(selfId)}
    desiredType=Object.hasOwn(HEALTH_TEXT_TASKS,props.route.taskType)?props.route.taskType:'consultation'
    latestReference.value=null;preparedThreadId.value=''
    const legacyReference=!conversationId.value&&resume?.memberId===selfId&&resume?.date===localDate()&&resume.type==='reference_meal_preview'&&resume.selection?.family_id===next.householdId
    if(legacyReference){referenceSelection=resume.selection;desiredType=resume.type}
    newConversationWelcome.value=!!conversationId.value&&!conversationThreadId.value
    const archived=await restoreReadOnlyHistory(selfId,()=>!disposed&&visible&&mine===epoch&&scope===storageContext())
    if(!archived){
      await restoreChat(desiredType,{fresh:newConversationWelcome.value&&resume?.fresh===true,preserveView,verifyEntry:true})
      if(!disposed&&visible&&mine===epoch&&scope===storageContext()&&(!props.route.taskType||props.route.taskType==='consultation'))await restoreSpecialTask(resume)
    }
    if(disposed||!visible||mine!==epoch)return
    if(scope!==storageContext())return await recoverSession()
    if(task.value.invalidated){entryError.value='连接暂不可用';retryEntryInBackground();return}
    cardVisible.value=state.phase==='ready';entryReady.value=true;returnVerified.value=true;loadedDate=localDate()
    clearStall();stallAttempts=0;entryRecovering.value=false
    clearEntryRetry()
    rememberChatEntry(next)
    recoverParkedChats()
    if(!prompts.value.length||promptDate.value!==localDate())refreshPrompts()
    if(!skipOptional)void loadOptionalMeals(next.householdId,mine,scope)
  }catch(e){
    if(disposed||!visible||mine!==epoch)return
    if(Number(e.code)===401||!getSession()?.token){requireLogin();return}
    if(scope!==storageContext())return await recoverSession()
    if(Number(e.code)===403){
      const text=question.value,image=draftImage.value,error=draftError.value
      clearPrivate();question.value=text;draftImage.value=image;draftError.value=error
    }
    entryError.value='暂时无法连接，请重试'
    retryEntryInBackground()
  }
  finally{if(mine===epoch){loading=null;profileLoading.value=false;if(stalledEntry())watchEntryStall()}}})()
  return loading
}
function clearMealAccess(date){
  if(todayMenu.date===date){
    todayMenuClient.clear()
    Object.assign(todayMenu,{date,phase:'error',issue:true,notice:'餐单访问已失效，请刷新后重新核对。',action:'refresh'})
  }
  const plans={...dailyPlans.value};delete plans[date];dailyPlans.value=plans
  if(planTimers[date])clearTimeout(planTimers[date])
  delete planTimers[date];delete planPolls[date]
  if(state.date===date){cardVisible.value=false;client.reset();selectedMeal.value=null}
  if(familyState.date===date){familyClient.reset();familyPanel.value=false;familySelection.value=null}
  if(latestReference.value?.plan_date===date)latestReference.value=null
}
async function loadDailyPlan(familyId,date,mine,scope,{verifyAccess=true,fresh=false,alive=null}={}){
  const stillAlive=alive||(()=>!disposed&&visible&&mine===epoch&&scope===storageContext())
  const operation=readDailyMealPlan(familyId,date,undefined,{fresh,scope})
  const current=planReads[date]
  const ticket=current?.operation===operation&&current.mine===mine&&current.scope===scope
    ? current : {operation,mine,scope,applied:false}
  planReads[date]=ticket
  let plan
  try{plan=await operation}catch(error){
    if(stillAlive()&&planReads[date]===ticket){
      if(Number(error.code)===401||!getSession()?.token){if(visible)requireLogin();throw error}
      if(scope===storageContext()){
        if([403,404,409,410].includes(Number(error.code)))clearMealAccess(date)
        if(visible&&Number(error.code)===403&&verifyAccess){mealsLoading.value=false;void refreshReturn({skipOptional:true})}
      }
    }
    throw error
  }
  if(!stillAlive())return null
  if(planReads[date]!==ticket||ticket.applied)return plan
  ticket.applied=true
  acceptTodayPlan(plan)
  const pendingChanged=plan.pending?.status!==todayMenu.pending?.status||plan.pending?.request_id!==todayMenu.pending?.request_id
  // A same-version read must not interrupt preparation of missing meals.
  const sourcesChanged=JSON.stringify(plan.meals.map(item=>[item.meal_type,item.source]))!==
    JSON.stringify(todayMenu.plan?.meals?.map(item=>[item.meal_type,item.source]))
  const regenerationChanged=JSON.stringify(plan.needs_regeneration||[])!==JSON.stringify(todayMenu.plan?.needs_regeneration||[])||
    JSON.stringify(plan.regeneration_participants||{})!==JSON.stringify(todayMenu.plan?.regeneration_participants||{})
  const menuChanged=plan.version!==todayMenu.plan?.version||sourcesChanged||regenerationChanged||!todayMenu.plan?.needs_regeneration?.length&&pendingChanged
  const menuWorking=todayMenuClient.isGenerating()
  if(visible&&date===localDate()&&!todayMenu.checking&&!menuWorking&&['ready','error'].includes(todayMenu.phase)&&menuChanged){
    void todayMenuClient.open(profile.value,{readOnly:true})
  }
  if(visible&&!activePlanStatus(plan.pending?.status)&&task.value.requestId&&task.value.taskType==='reference_meal_preview'&&referenceSelection?.plan_date===date&&activePlanStatus(task.value.status))void flow.refresh()
  if(planTimers[date])clearTimeout(planTimers[date])
  delete planTimers[date]
  const polls=planPolls[date]||0
  const awaitingReply=messages.value.some(message=>message.planPending&&message.planDate===date)
  if(visible&&activePlanStatus(plan.pending?.status)&&(polls<45||awaitingReply)){
    planTimers[date]=setTimeout(()=>{delete planTimers[date];planPolls[date]=polls+1;void loadDailyPlan(familyId,date,mine,scope).catch(error=>{if(!disposed&&visible&&mine===epoch&&scope===storageContext())mealReadError.value=error.message})},polls<45?2000:10000)
  }else if(!activePlanStatus(plan.pending?.status))delete planPolls[date]
  return plan
}
async function reloadToday(){
  await loadOptionalMeals(profile.value.householdId,epoch,storageContext())
  if(task.value.requestId&&task.value.taskType==='reference_meal_preview'&&referenceSelection?.plan_date===localDate()&&activePlanStatus(task.value.status))await flow.refresh()
}
async function loadOptionalMeals(familyId,mine,scope,{preserve=false}={}){
  const ticket=++mealReadGeneration,date=localDate()
  planPolls[date]=0
  const current=()=>!disposed&&visible&&mine===epoch&&ticket===mealReadGeneration
  mealsLoading.value=true;mealReadError.value='';if(!preserve){cardVisible.value=false;client.reset()}
  const results=await Promise.allSettled([readCurrentPreparation(),loadDailyPlan(familyId,date,mine,scope,{verifyAccess:false})])
  if(!current())return
  mealsLoading.value=false
  if(scope!==storageContext()){
    clearPrivate();pageScope=storageContext();flowScope=pageScope;void load()
    return
  }
  if(results.some(r=>r.status==='rejected'&&Number(r.reason?.code)===401)||!getSession()?.token){requireLogin();return}
  const prepared=results[0].status==='fulfilled'?results[0].value:null
  preparedThreadId.value=prepared?.thread_id||''
  const plan=results[1].status==='fulfilled'?results[1].value:null
  const arrangement=plan?.formal_arrangement
  if(arrangement?.status==='ready'){
    try{if(arrangement.date!==date)throw new Error('餐单日期不符');client.adopt(arrangement);cardVisible.value=true}
    catch{mealReadError.value='已保存餐单的内容尚未读完整，请重新读取。'}
  }
  if(results[1].status==='rejected')mealReadError.value='暂时无法读取已有餐单，请重新读取。'
  else if(preserve&&plan?.status!=='ready'){cardVisible.value=false;client.reset()}
  // A denied optional resource must not invalidate an otherwise authorized chat.
  // Recheck the core once, without immediately requesting the denied meals again.
  if(results.some(r=>r.status==='rejected'&&Number(r.reason?.code)===403))await refreshReturn({skipOptional:true})
}
function refreshReturn(options={}){
  if(returnFlight)return returnFlight
  const flight=refreshReturnState(options).finally(()=>{if(returnFlight===flight)returnFlight=null})
  returnFlight=flight
  return flight
}
async function refreshReturnState({skipOptional=false}={}){
  if(disposed||!visible||!entryReady.value||returning.value)return
  clearReturnRetry(false)
  const mine=++epoch,scope=storageContext(),account=getSession();returning.value=true;returnVerified.value=false;returnError.value='';restoring=true
  const current=()=>{
    if(!disposed&&visible&&mine===epoch&&scope!==storageContext()&&pageScope===scope){
      const now=getSession()
      if(now?.token&&now.accountId===account?.accountId&&now.householdId===account?.householdId&&now.token!==account?.token){void recoverEntry();return false}
      requireLogin()
      return false
    }
    return !disposed&&visible&&mine===epoch&&scope===storageContext()
  }
  try{
    const next=await loadCloudProfile({openConsultation:true})
    if(!current())return
    if(!next.completeProfile&&!next.onboarded){clearPrivate();uni.redirectTo({url:'/pages/onboarding/index'});return}
    profile.value=next
    syncProfilePrompts()
    if(!skipOptional)void todayMenuClient.open(next,{readOnly:!!readDinerDraft(next)})
    if(activeSendFlight){
      const inFlight=activeSendFlight
      await inFlight.catch(()=>{})
      if(!current())return
    }
    flow.resumeStreams?.()
    if(task.value.invalidated){
      if(Number(task.value.failureStatus)===401&&(!getSession()?.token||flowScope===storageContext())){requireLogin();return}
      return await recoverEntry({resetConversation:true,preserveProfileIntent:Number(task.value.failureStatus)===410&&['source_invalidated','profile_source_changed'].includes(task.value.failureCode)})
    }
    const archived=await restoreReadOnlyHistory(selfProfileMember(next)?.healthMemberId,current)
    const ok=archived||await flow.resume()
    if(!current())return
    if(task.value.invalidated){return await recoverEntry({resetConversation:true,preserveProfileIntent:Number(task.value.failureStatus)===410&&['source_invalidated','profile_source_changed'].includes(task.value.failureCode)})}
    if(!ok)throw new Error(task.value.error||task.value.notice||'咨询状态暂未确认，请重新读取。')
    if(task.value.entry?.thread_id){
      const id=task.value.memberId,currentThread=task.value.entry.thread_id
      const key=conversationId.value?'conversation-threads:'+conversationId.value:`homepage-chat-threads:${id}:${localDate()}`
      const stored=props.route.taskType?[]:(scopedStorage.getStorageSync(key)||[])
      const pointers=[...stored.filter(pointer=>pointer.thread_id!==currentThread),{thread_id:currentThread}]
      const snapshots=await Promise.allSettled(pointers.map(async p=>({...(await readChatSnapshot(p.thread_id)),threadId:p.thread_id,memberId:p.memberId||id})))
      if(!current())return
      const invalid=[]
      snapshots.forEach((result,index)=>{
        if(result.status!=='rejected')return
        if(![403,404,409,410].includes(Number(result.reason?.code)))throw result.reason
        invalid.push(pointers[index].thread_id)
      })
      if(invalid.includes(currentThread)){
        const failure=snapshots[pointers.findIndex(pointer=>pointer.thread_id===currentThread)]?.reason
        flow.invalidateThread();return await recoverEntry({resetConversation:true,preserveProfileIntent:Number(failure?.code)===404||Number(failure?.code)===410&&['source_invalidated','profile_source_changed'].includes(failure?.businessCode)})
      }
      if(invalid.length){
        messages.value=messages.value.filter(message=>!invalid.includes(message.threadId))
        if(!props.route.taskType)scopedStorage.setStorageSync(key,pointers.filter(pointer=>!invalid.includes(pointer.thread_id)))
        chatError.value='部分旧对话的授权或资料来源已变化，已停止展示。'
      }
      const saved=snapshots.filter(result=>result.status==='fulfilled').flatMap(result=>result.value.messages
        .filter(message=>visibleConversationMessage(message,!!conversationId.value))
        .map(message=>({...message,memberId:result.value.memberId||id,threadId:result.value.threadId})))
      for(const message of saved){
        if(!messages.value.some(old=>old.id===message.id||old.requestId&&old.requestId===message.requestId&&old.role===message.role))messages.value.push(message)
      }
    }
    returnVerified.value=true
    if(pendingHiddenScroll){pendingHiddenScroll=false;void scrollLatest({force:true})}
    recoverParkedChats()
    clearReturnRetry()
    rememberChatEntry(next)
    if(!skipOptional)void loadOptionalMeals(next.householdId,mine,scope,{preserve:true})
  }catch(error){
    if(!current())return
    if(Number(error.code)===401||!getSession()?.token){requireLogin();return}
    if(Number(error.code)===403){return await recoverEntry()}
    returnError.value=error.message||'暂时无法更新咨询状态，请重新读取。'
    retryReturnInBackground(mine,scope)
  }finally{if(mine===epoch){returning.value=false;restoring=false}}
}
onMounted(()=>{keyboardLayout.start();uni.onNetworkStatusChange?.(reconnectEntry);void load()});onShow(()=>{
  if(disposed)return
  visible=true
  swapVisible.value=true
  if(!suspended){resumeEntryUI();if(!entryReady.value)void load();return}
  suspended=false
  if(pageScope!==storageContext()){clearPrivate();pageScope=storageContext();flowScope=pageScope;void load();return}
  if(loadedDate&&loadedDate!==localDate()){
    const text=question.value,image=draftImage.value,error=draftError.value
    clearPrivate();question.value=text;draftImage.value=image;draftError.value=error;void load();return
  }
  resumeEntryUI()
  if(entryReady.value){void refreshReturn().then(()=>restoreWeeklyPlans())}else void load()
})
onHide(()=>{selection.close();swapVisible.value=false;swapClient.pause();cancelHistorySelection();todayMenuClient.pause();todayMenu.verified=false;clearEntryRetry();entryRecovery=null;if(historyLoading.value||continuationChecking.value)entryReady.value=false;selectionGeneration++;historyLoading.value=false;continuationChecking.value=false;switchingConversation.value=false;clearReturnRetry();if(pendingEntrySend.value){messages.value=messages.value.filter(message=>message!==pendingEntrySend.value.message);pendingEntrySend.value=null}const keepBackgroundSend=sending.value&&!!localSend.value&&!disposed&&flowScope===storageContext();if(!keepBackgroundSend){if(localSend.value?.message.localOnly)failLocalSend();localSend.value=null;sendPhase.value=''}scrollRevision++;pauseEntryUI();historyOpen.value=false;if(scrollTimer!==null)clearTimeout(scrollTimer);scrollTimer=null;visible=false;suspended=true;pauseParkedChats();epoch++;loading=null;returnFlight=null;profileLoading.value=false;returning.value=false;restoring=false;returnVerified.value=false;mealsLoading.value=false;stopPlanTimers();voiceRef.value?.cancel();if(keepBackgroundSend){flow.suspendStreams?.()}else{sendGeneration++;activeSendFlight=null;flow.pause();pendingUser=null;sending.value=false}client.pause();familyClient.pause();familyPanel.value=false;familySelection.value=null})
onUnmounted(()=>{selection.close();stopDishSwap();swapClient.clear();todayMenuClient.dispose();uni.offNetworkStatusChange?.(reconnectEntry);clearEntryRetry();entryRecovery=null;selectionGeneration++;clearReturnRetry();scrollRevision++;pauseEntryUI();entryMotion.dispose();if(scrollTimer!==null)clearTimeout(scrollTimer);disposed=true;returnFlight=null;activeSendFlight=null;pendingHiddenScroll=false;epoch++;sendGeneration++;draftVersion++;stopPlanTimers();client.dispose();familyClient.dispose();flushReplyActivity();releaseParkedChats();flow.hide()})
async function openFormalDetail(meal,arrangement,date,extra={}){
 if(voiceBusy.value||!arrangement||!profile.value)return
 const scope=storageContext(),mine=epoch
 try{const plan=await loadDailyPlan(profile.value.householdId,date,mine,scope);if(!plan||scope!==storageContext()||mine!==epoch)return
 const item=plan.meals.find(item=>item.meal_type===meal.type&&item.source.kind==='formal'&&item.source.id===arrangement.id)
 if(!item)throw new Error('这餐已经更新，请从今日餐单重新打开。')
 if(extra.purchaseMeals?.length>1)return openMealPage({date:plan.date,version:plan.version},{all:true})
 if(item.purchase_ready===false)return openMealPage(mealTarget(item,plan))
 return detailRef.value?.open({...mealTarget(item,plan),...extra})
 }catch(e){if(scope===storageContext())chatError.value=e.message}
}
function openMeal(meal){return openFormalDetail(meal,state.arrangement,state.date)}
function verifiedMealView(message) {
 if (message.menuOwner !== storageContext() ||
     message.menuFamily !== profile.value?.householdId ||
     message.menuConversation !== conversationId.value ||
     message.planDate !== localDate() || message.planDate !== todayMenu.date ||
     !todayMenu.displayable) return null
 return todayMenu.plan
}
function mealViewText(message) {
 const plan = verifiedMealView(message)
 const item = plan?.meals.find(item => item.meal_type === message.planMeals[0])
 if (!item?.meal?.dishes?.length) {
  return message.planDate !== localDate()
   ? '这份餐单已过期，请打开今日餐单查看今天的安排。'
   : '本餐安排正在核对，请从今日餐单查看最新状态。'
 }
 return `今天的${mealLabels[item.meal_type]}安排了${item.meal.dishes.map(dishTitle).join('、')}。`
}
async function showTodayMeal(item) {
 if (disposed || !visible || mealViewBlocked.value || !todayMenu.displayable ||
     todayMenu.date !== localDate() || !item?.source) return
 const current = todayMenu.plan?.meals.find(meal =>
  meal.meal_type === item.meal_type && meal.source.kind === item.source.kind &&
  meal.source.id === item.source.id && meal.source.version === item.source.version)
 if (!current?.meal?.dishes?.length) return
 const owner = storageContext(), conversation = conversationId.value, mine = epoch
 let message = messages.value.find(message => message.menuView &&
  message.menuOwner === owner && message.menuFamily === profile.value.householdId &&
  message.menuConversation === conversation && message.planDate === todayMenu.date &&
  message.planMeals[0] === current.meal_type)
 if (!message) {
  // History reconciliation retains local views without treating them as submitted requests.
  message = {
   id: newHealthRequestId(), role: 'assistant', createdAt: new Date().toISOString(),
   localOnly: true, menuView: true, menuOwner: owner,
   menuFamily: profile.value.householdId, menuConversation: conversation,
   threadId: conversationThreadId.value, planDate: todayMenu.date,
   planMeals: [current.meal_type],
  }
  messages.value.push(message)
 } else if (messages.value.at(-1) !== message) {
  // A repeated selection reuses its local card at the time and place of this view.
  messages.value.splice(messages.value.indexOf(message), 1)
  message.createdAt = new Date().toISOString()
  messages.value.push(message)
 }
 inlineTodayOpen.value = false
 entryMotion.enter()
 if (scrollTimer !== null) { clearTimeout(scrollTimer); scrollTimer = null }
 const revision = ++scrollRevision
 const valid = () => !disposed && visible && mine === epoch &&
  revision === scrollRevision && owner === storageContext() && conversation === conversationId.value
 await nextTick()
 if (!valid()) return
 // Let the sheet unlock and the card render before the explicit bottom jump.
 await scrollLatest({force:true})
}
function openDailyMeal(item,date,plan=dailyPlans.value[date]){if(voiceBusy.value||!item||!plan)return;openMealPage(mealTarget(item,plan))}
function openDailyDish(value,date,plan=dailyPlans.value[date]){if(voiceBusy.value||!value?.item||!plan)return;openMealPage(mealTarget(value.item,plan),{dishIndex:value.dishIndex})}
function buyAllMeals(plan){if(voiceBusy.value||planPurchaseBusy.value||!canPurchaseAllMeals(plan))return;openMealPage({date:plan.date,version:plan.version},{all:true})}

async function openReferencePlan(value){
 if(conversationReadOnly.value)return
 const source=value.plan||value,meal=source.meals?.[0]
 if(!meal||!profile.value||voiceBusy.value)return
 const scope=storageContext(),mine=epoch
 try{const plan=await loadDailyPlan(profile.value.householdId,source.plan_date,mine,scope);if(!plan||scope!==storageContext()||mine!==epoch)return
 const item=plan.meals.find(item=>item.meal_type===meal.meal_type&&item.source.id===source.preview_id)
 if(!item)throw new Error('这餐已经更新，请从今日餐单重新打开。')
 if(item.purchase_ready===false)return openMealPage(mealTarget(item,plan))
 return detailRef.value?.open(mealTarget(item,plan))
 }catch(e){if(scope===storageContext())chatError.value=e.message}
}
async function reloadDetailPlan(date){const plan=await loadDailyPlan(profile.value.householdId,date,epoch,storageContext(),{fresh:true});if(state.date===date)await client.load(date);if(familyPanel.value&&familyState.date===date)await familyClient.load(date);return plan}
function selectDailyMembers(item,date){return detailRef.value?.open({kind:'formal',familyId:profile.value.householdId,date,mealType:item.meal_type,sourceId:item.source.id,version:item.source.version,dailyPlanVersion:dailyPlans.value[date].version,seed:{...item.meal,members:item.members||[]},initialView:'members'})}
function purchaseDaily(option,plan){
 const item=plan.meals.find(item=>item.source.id===option.id&&item.source.kind===option.kind)
 if(!item||voiceBusy.value)return
 return detailRef.value?.open({kind:option.kind,familyId:profile.value.householdId,date:plan.date,mealType:item.meal_type,sourceId:option.id,version:item.source.version||option.version,dailyPlanVersion:plan.version,seed:{...item.meal,members:item.members||[]},purchaseOption:option,initialView:'purchase',...(option.kind==='formal'?{purchaseMeals:option.meal_types||plan.meals.filter(i=>i.source.id===option.id).map(i=>i.meal_type),purchaseMembers:[...new Map(plan.meals.flatMap(i=>i.members||[]).map(m=>[m.id,m])).values()]}:{})})
}
function shop(arrangement){if(arrangement?.meals?.length)return openFormalDetail(arrangement.meals[0],arrangement,arrangement.date,{initialView:'purchase',purchaseMeals:arrangement.meals.map(m=>m.type),purchaseMembers:[...new Map(arrangement.meals.flatMap(m=>m.members||[]).map(m=>[m.id,m])).values()]})}
function archives(){uni.navigateTo({url:'/pages/profile/index'})}
async function members(ids){const type=selectedMeal.value.type,dailyPlanVersion=selectedMeal.value.dailyPlanVersion;selectedMeal.value=null;await client.changeMembers(type,ids,{dailyPlanVersion});cardVisible.value=state.phase==='ready';if(profile.value)await loadDailyPlan(profile.value.householdId,state.date,epoch,storageContext());if(familyPanel.value&&familyState.date===state.date)await familyClient.load(state.date)}
/** 在当前对话展示已保存餐单或等待中的餐单投影。 */
async function replyWithDailyPlan(user,plan,mealTypes,snapshot,text,pending=false){
  user.localOnly=false;user.status='sent'
  messages.value.push({id:newHealthRequestId(),role:'assistant',text,planDate:plan.date,planMeals:[...mealTypes],...(pending?{planPending:true}:{})})
  if(pending)acceptTodayPlan(dailyPlans.value[plan.date]||plan)
  settleDraft(snapshot)
  if(visible)await scrollLatest({force:true})
  else pendingHiddenScroll=true
}
async function sendQuestion(promptAction='',outgoing=null){
  if(disposed||!visible||flowScope!==storageContext())return
  const consumeDraft=!['voice','followup'].includes(outgoing?.source)
  const outgoingText=consumeDraft?question.value:String(outgoing.text||'').trim()
  const outgoingImage=consumeDraft?draftImage.value:null
  const outgoingQuote=consumeDraft?quoteDraft.value:null
  const hasContent=!!outgoingText.trim()||!!outgoingImage
  if(conversationReadOnly.value){chatError.value='这段每日对话已归档，请新建对话继续。';return}
  if(!hasContent||consumeDraft&&(draftSaving.value||draftError.value)||pendingEntrySend.value||inputBusy.value)return
  if(!entryReady.value||!returnVerified.value){
    entryMotion.enter();releaseComposerIntent()
    const pending=reactive({scope:storageContext(),text:outgoingText,image:outgoingImage,message:reactive({id:newHealthRequestId(),role:'user',text:outgoingText.trim(),...(outgoingQuote?{replyQuote:outgoingQuote}:{}),createdAt:new Date().toISOString(),status:'sending',localOnly:true,...(outgoingImage?{image:{...outgoingImage}}:{})})})
    pendingEntrySend.value=pending;messages.value.push(pending.message)
    const flight=loading||returnFlight||(entryReady.value?refreshReturn({skipOptional:true}):loadEntry(0,{skipOptional:true}));pending.ticket=epoch
    try{
      await flight
      if(pendingEntrySend.value!==pending||disposed||!visible||pending.scope!==storageContext()||pending.ticket!==epoch)return
      if(!entryReady.value||!returnVerified.value){
        const reason=task.value.notice||profile.value?.consultationError||returnError.value||entryError.value
        chatError.value=reason&&reason!=='咨询连接暂不可用'&&reason!=='连接暂不可用'?reason+'；问题已保留。':'咨询服务尚未就绪，问题已保留，请稍后重试。'
        uni.showToast({title:chatError.value,icon:'none',duration:3500})
        return
      }
      if(consumeDraft&&(question.value!==pending.text||draftImage.value!==pending.image))return
      messages.value=messages.value.filter(message=>message!==pending.message)
      pendingEntrySend.value=null
      return await sendQuestion(promptAction,outgoing)
    }finally{
      if(pendingEntrySend.value===pending){messages.value=messages.value.filter(message=>message!==pending.message);pendingEntrySend.value=null}
    }
  }
  if(!hasContent||chatBusy.value||consumeDraft&&(draftSaving.value||draftError.value))return
  if(!profile.value){chatError.value=entryError.value||'咨询资料尚未读到，请重新读取咨询资料后再发送。';return}
  entryMotion.enter();releaseComposerIntent()
  const scope=storageContext(),mine=epoch,sendTicket=++sendGeneration,text=outgoingText.trim(),image=outgoingImage&&{...outgoingImage},snapshot={...captureDraft(),consumeDraft}
  const sendAlive=()=>!disposed&&scope===storageContext()&&flowScope===scope&&sendTicket===sendGeneration
  sending.value=true;chatError.value=''
  const flight=(async()=>{
  let stage='select-task',user=null,localOperation=null
  try{
    const flexibleConsultation=!props.route.taskType||props.route.taskType==='consultation'
    if(flexibleConsultation&&!referenceSelection){
      const previous=[...messages.value].reverse().find(message=>message.role==='assistant'&&isReferencePlan(message.business?.data))?.business.data
      if(previous?.sources?.family_id===profile.value.householdId){
        try{referenceSelection=chooseReference(profile.value,'',{today:localDate(),tomorrow:localDate(new Date(Date.now()+86400000)),previous:{mode:'reference',family_id:previous.sources.family_id,plan_date:previous.plan_date,participant_ids:previous.members.map(member=>member.id),meal_types:previous.meals.map(meal=>meal.meal_type)}})}catch{referenceSelection=null}
      }
    }
    // Every send uses the same local message and releases only the captured text.
    // Keep pendingUser unbound until flow.submit publishes this request's own ID.
    stage='queue-message'
    user=reactive({id:newHealthRequestId(),role:'user',text,...(outgoingQuote?{replyQuote:outgoingQuote}:{}),createdAt:new Date().toISOString(),status:'sending',localOnly:true,...(image?{image}:{})})
    localOperation=reactive({message:user,scope,epoch:mine,generation:sendTicket,consumeDraft,clearedVersion:0,submitting:false})
    localSend.value=localOperation;messages.value.push(user)
    if(consumeDraft){question.value='';localOperation.clearedVersion=textVersion;if(visible)uni.hideKeyboard?.()}
    sendPhase.value='正在准备对话';if(visible)void scrollLatest({force:true})
    let intent=null
    if(flexibleConsultation&&!image){
      if(!conversationThreadId.value&&task.value.taskType==='consultation'&&task.value.entry?.thread_id)rememberThread()
      if(!conversationThreadId.value){
        await restoreChat('consultation',{readHistory:false,alive:sendAlive})
        if(!sendAlive())return
        if(!task.value.available)throw new Error(task.value.error||task.value.notice||'咨询连接尚未就绪，请先核对家庭档案与授权。')
        if(!task.value.entry?.thread_id)await flow.createEntry()
        if(!sendAlive())return
        rememberThread()
        if(task.value.entry?.thread_id)await restoreChat('consultation',{alive:sendAlive})
        if(!sendAlive())return
        if(!conversationThreadId.value)throw new Error(task.value.error||task.value.notice||'咨询连接尚未建立，原问题已保留。')
      }
      stage='classify-intent';sendPhase.value='正在理解问题'
      const {data}=await request({path:'/api/health/v1/chat-intent',method:'POST',timeout:18000,data:{text,...(outgoingQuote?{reply_quote:outgoingQuote}:{}),client_request_id:user.id,thread_id:conversationThreadId.value||null,previous_date:referenceSelection?.plan_date||null,previous_meals:referenceSelection?.meal_types||[],awaiting_meal_details:task.value.taskType==='reference_meal_preview'&&task.value.result?.type==='needs_input'}})
      if(!sendAlive())return
      if(!['nutrition_consultation','single_day_meal','exclusive_plan','needs_clarification'].includes(data?.route))throw new Error('问题分类结果无法读取，原问题已保留。')
      intent=data
      if(intent.route==='single_day_meal'&&(!/^\d{4}-\d{2}-\d{2}$/.test(intent.business_date||'')||!Array.isArray(intent.meal_types)||!intent.meal_types.length||intent.meal_types.some(meal=>!['breakfast','lunch','dinner'].includes(meal))||!['generate','view','change','continue'].includes(intent.action)))throw new Error('餐单日期或餐次无法确认，原问题已保留。')
      if(intent.route==='exclusive_plan'||intent.route==='needs_clarification'){
        const now=new Date().toISOString()
        user.status='completed';user.requestId=String(user.id);snapshot.conversation=conversationId.value
        messages.value.push({id:newHealthRequestId(),requestId:user.id,role:'assistant',text:intent.message||'请说明想咨询营养，还是安排哪一天的餐单。',createdAt:now,localOnly:true,quoteSourceRequest:true,exclusivePlanEntry:intent.route==='exclusive_plan'})
        user.localOnly=true;settleDraft(snapshot)
        if(visible)await scrollLatest({force:true})
        else pendingHiddenScroll=true
        return
      }
    }
    const mealIntent=intent?.route==='single_day_meal'?{date:intent.business_date,meals:intent.meal_types,revision:intent.action==='change'}:null
    const referenceAdjustment=!!mealIntent&&['change','continue'].includes(intent.action)&&!!referenceSelection
    const requestedMealTypes=intent?.meal_types||['breakfast','lunch','dinner']
    let action=image?'consultation':intent?.route==='single_day_meal'?(intent.action==='continue'?'change':intent.action):!intent&&promptAction==='reference_meal_preview'?'generate':'consultation'
    stage='prepare-conversation'
    if(flexibleConsultation&&action==='view'){
      const date=intent.business_date
      const plan=await loadDailyPlan(profile.value.householdId,date,epoch,scope,{alive:sendAlive})
      if(!sendAlive()||!plan)return
      await replyWithDailyPlan(user,plan,requestedMealTypes,snapshot,plan.status==='ready'?'这是已安排的餐单。':'这一天还没有餐单。');return
    }
    let continuing=flexibleConsultation&&!image&&task.value.taskType==='reference_meal_preview'&&task.value.result?.type==='needs_input'&&intent?.action==='continue'
    let referenceFollowUp=false
    const type=!image&&flexibleConsultation&&(mealIntent||continuing||referenceAdjustment||!intent&&promptAction==='reference_meal_preview')?'reference_meal_preview'
      :Object.hasOwn(HEALTH_TEXT_TASKS,props.route.taskType)?props.route.taskType:'consultation'
    if(!props.route.taskType&&type==='consultation'&&conversationId.value)scopedStorage.setStorageSync('conversation-task:'+conversationId.value,null)
    // A plan-first conversation still needs a real consultation anchor so it
    // remains discoverable in the server-backed conversation drawer.
    if(type!=='consultation'&&flexibleConsultation&&!conversationThreadId.value){
      if(!conversationId.value)conversationId.value=newHealthRequestId()
      stage='create-conversation-anchor';await restoreChat('consultation',{alive:sendAlive})
      if(!sendAlive())return
      if(!task.value.available)throw new Error(task.value.error||task.value.notice||chatError.value||'请先核对营养咨询资料与授权。')
      if(!task.value.entry?.thread_id)await flow.createEntry()
      if(!sendAlive())return
      rememberThread()
      if(!conversationThreadId.value)throw new Error(task.value.error||'对话尚未建立，原问题已保留，请重试。')
    }
    let rebuildReference=false
    if(type==='reference_meal_preview'){
      const previousVersion=referenceSelection?.daily_base_version
      const candidate=chooseReference(profile.value,text,{today:localDate(),tomorrow:localDate(new Date(Date.now()+86400000)),memberId:props.route.memberId,intent:mealIntent?intent:null,...(referenceAdjustment?{previous:referenceSelection}:{})})
      const requirementKeys=['requested_dish_count','simple_meal']
      const hasMealRequirements=requirementKeys.some(key=>candidate[key]!==undefined)
      const changedRequirements=requirementKeys.some(key=>candidate[key]!==undefined&&candidate[key]!==referenceSelection?.[key])
      const changedChoice=continuing&&(changedRequirements||candidate.plan_date!==referenceSelection.plan_date||JSON.stringify(candidate.participant_ids)!==JSON.stringify(referenceSelection.participant_ids)||/(?:安排|生成|制定|配一|只(?:要|需|用|做|安排)?(?:今天|明天|今晚)?(?:的)?(?:早餐|午餐|晚餐|早饭|午饭|晚饭)|先(?:做|安排|配)?(?:早餐|午餐|晚餐|早饭|午饭|晚饭)|^(?:早餐|午餐|晚餐|早饭|午饭|晚饭)[。！!\s]*$)/.test(text)&&JSON.stringify(candidate.meal_types)!==JSON.stringify(referenceSelection.meal_types))
      if(changedChoice){continuing=false;action='generate'}
      const selection=continuing?referenceSelection:candidate
      referenceFollowUp=referenceAdjustment&&!changedRequirements&&['family_id','plan_date','participant_ids','meal_types'].every(key=>JSON.stringify(selection[key])===JSON.stringify(referenceSelection[key]))
      if(!continuing)referenceSelection=selection
      if(action==='change'&&!mealIntent&&!referenceAdjustment&&!referenceFollowUp&&referenceSelection.meal_types.length===3&&!/三餐|全天|一天/.test(text))throw new Error('请说明要调整早餐、午餐还是晚餐。')
      const plan=await loadDailyPlan(profile.value.householdId,referenceSelection.plan_date,epoch,scope,{alive:sendAlive})
      if(!sendAlive())return
      if(!plan)throw new Error('暂时无法读取餐单，请重试。')
      const explicitMembers=/全家|一家|家人|我们|家庭(?:三餐|配餐|餐单|菜单|用餐|饮食计划)|为我|给我|帮我|本人|自己|一个人|一人|只(?:有|给)?我/.test(text)||profile.value.members.some(member=>[member.name,member.relation].some(label=>typeof label==='string'&&label.length>1&&['给','为','帮'].some(prefix=>['','我','我的'].some(owner=>text.includes(prefix+owner+label)))))
      rebuildReference=referenceSelection.meal_types.some(meal=>plan.needs_regeneration?.includes(meal))&&!activePlanStatus(plan.pending?.status)
      if((rebuildReference||action==='change'&&!continuing)&&!explicitMembers){
        const groups=referenceSelection.meal_types.map(meal=>plan.regeneration_participants?.[meal]||plan.meals.find(item=>item.meal_type===meal)?.members?.map(member=>member.id)).filter(ids=>ids?.length)
        const diners=groups[0]&&[...groups[0]].sort()
        if(groups.some(ids=>JSON.stringify([...ids].sort())!==JSON.stringify(diners)))throw new Error('这些餐次的就餐成员不同，请分别重新安排。')
        if(diners)referenceSelection.participant_ids=diners
      }
      if(rebuildReference){continuing=false;referenceFollowUp=false;action='generate'}
      if(continuing&&referenceSelection.daily_base_version!==plan.version)throw new Error('饮食计划已有更新，请重新核对后继续。')
      if(referenceFollowUp&&previousVersion!==plan.version)referenceFollowUp=false
      const covered=type=>!hasMealRequirements&&plan.meals.some(item=>item.meal_type===type&&JSON.stringify((item.members||[]).map(m=>m.id).sort())===JSON.stringify(referenceSelection.participant_ids))
      if(action==='generate'&&!rebuildReference&&plan.status==='ready'&&referenceSelection.meal_types.every(covered)){
        await replyWithDailyPlan(user,plan,referenceSelection.meal_types,snapshot,'这是已安排的餐单。');return
      }
      if(activePlanStatus(plan.pending?.status)){
        if(action==='change')throw new Error('餐单正在生成，完成后再调整。原问题已保留。')
        await replyWithDailyPlan(user,plan,referenceSelection.meal_types,snapshot,'餐单正在生成，完成后会在这里更新。',true);return
      }
      if(action==='generate'&&!rebuildReference&&plan.status==='ready')referenceSelection.meal_types=referenceSelection.meal_types.filter(type=>!covered(type))
      if(action==='change'&&!continuing&&plan.status!=='ready')throw new Error('这一天还没有饮食计划，请先生成餐单。')
      if(action==='change'&&!continuing&&!referenceAdjustment&&!explicitMembers){
        const existing=plan.meals.find(item=>item.meal_type===referenceSelection.meal_types[0])
        if(existing?.members?.length)referenceSelection.participant_ids=[...new Set(existing.members.map(member=>member.id))].sort()
      }
      referenceSelection.daily_base_version=plan.version
    }
    if(type==='reference_meal_preview'&&(!referenceFollowUp||intent?.action==='change')||!task.value.memberId||task.value.taskType!==type)await restoreChat(type,{fresh:intent?.action==='change'||rebuildReference||newConversationWelcome.value&&(task.value.taskType!==type||!task.value.entry?.thread_id),alive:sendAlive})
    if(!sendAlive())return
    if(task.value.canRetry)return
    if(!task.value.available){chatError.value=task.value.error||task.value.notice||chatError.value||'请先在该成员的家庭档案中完成资料和咨询同意。';return}
    if(!task.value.entry?.thread_id){
      await flow.createEntry()
      if(!sendAlive())return
      rememberThread();if(task.value.entry?.thread_id)await restoreChat(type,{alive:sendAlive})
    }
    if(!sendAlive())return
    rememberThread()
    if(!sendAlive())return
    if(!task.value.entry?.thread_id){chatError.value=task.value.error||task.value.notice||'咨询尚未建立，请重新读取后再发送。';return}
    stage='read-image'
    const images=image?[await chatImageContent(image)]:[]
    if(!sendAlive())return
    stage='queue-message'
    snapshot.conversation=conversationId.value;snapshot.requestId='';submittedDraft=snapshot
    rememberThread()
    stage='save-draft'
    saveConversationTask({memberId:historyMemberId.value||task.value.memberId,taskMemberId:task.value.memberId,type,date:localDate(),newConversation:newConversationWelcome.value,conversationId:conversationId.value,...(type==='reference_meal_preview'?{selection:referenceSelection}:{})});desiredType=type
    stage='scroll-message'
    if(visible)await scrollLatest({force:true})
    if(!sendAlive())return
    stage='submit-task'
    pendingUser=user;localOperation.submitting=true;sendPhase.value='正在提交问题'
    const accepted=await flow.submit(text,false,images,outgoingQuote)
    if(!sendAlive())return
    if(!accepted&&action==='generate'&&type==='reference_meal_preview'&&task.value.submitRejected&&[409,423].includes(Number(task.value.failureStatus))){
      const plan=await loadDailyPlan(profile.value.householdId,referenceSelection.plan_date,epoch,scope,{alive:sendAlive})
      if(!sendAlive())return
      const covered=plan?.status==='ready'&&referenceSelection.meal_types.every(type=>plan.meals.some(item=>item.meal_type===type&&JSON.stringify((item.members||[]).map(m=>m.id).sort())===JSON.stringify(referenceSelection.participant_ids)))
      if(covered||activePlanStatus(plan?.pending?.status)){
        pendingUser=null;submittedDraft=null
        await restoreChat('consultation',{readHistory:false,alive:sendAlive})
        if(!sendAlive()||task.value.invalidated||!task.value.available)return
        user.requestId='';delete user.errorCode;snapshot.requestId=''
        await replyWithDailyPlan(user,plan,referenceSelection.meal_types,snapshot,covered?'这是已安排的餐单。':'餐单正在生成，完成后会在这里更新。',!covered);return
      }
    }
    user.status=messageDeliveryStatus(task.value,!!accepted)
    if(accepted)user.localOnly=false
    if(accepted&&!['failed','rejected','interrupted'].includes(task.value.status)){settleDraft(snapshot)}
    // 未确认提交由任务状态接管，避免恢复后仍残留一份本地错误。
    else if(!task.value.submitUnknown)chatError.value=task.value.result?.code==='daily_plan_version_changed'
      ?mealVersionChangedText:task.value.error||'回复尚未完成，原问题和图片已保留。'
  }catch(e){if(sendAlive()){
    if(stage==='weekly'&&user){user.status=e.code==='NETWORK_ERROR'?'unknown':'failed';if(consumeDraft&&!question.value)question.value=text}
    chatError.value=e.message
    if(e?.name==='TypeError'){
      // Caught client errors otherwise lose their frames on the device. Keep
      // this local and omit message payloads, URL queries and private paths.
      const stack=String(e.stack||'').split('\n').filter(line=>/^\s*at\s/.test(line)).map(line=>{
        const frame=line.match(/(?:^|[\\/])([A-Za-z0-9_-]+\.(?:js|vue))(?:\?[^\r\n]*)?:(\d+):(\d+)\)?$/)
        return frame?`at ${frame[1]}:${frame[2]}:${frame[3]}`:''
      }).filter(Boolean).slice(0,6).join('\n')
      console.error('[health-chat-send]',{stage,name:'TypeError',message:e.message==='Cannot convert undefined or null to object'?e.message:'TypeError',stack})
    }
  }}
  finally{if(sendTicket===sendGeneration){
    activeSendFlight=null
    if(localOperation&&user.status!=='completed'&&(user.localOnly||['failed','rejected','interrupted','cancelled'].includes(user.status)))failLocalSend(localOperation)
    localSend.value=null;sendPhase.value='';pendingUser=null;sending.value=false
    if(!disposed&&visible&&scope===storageContext()&&chatError.value)uni.showToast({title:chatError.value,icon:'none',duration:3500})
  }}
  })()
  if(sending.value&&sendTicket===sendGeneration)activeSendFlight=flight
  return flight
}
async function resumePlanQuestion(pending=todayPlan.value?.pending){
  if(chatBusy.value||!['needs_input','reference_candidates'].includes(pending?.status)||pending.selection?.family_id!==profile.value?.householdId||pending.selection?.plan_date!==localDate())return
  inlineTodayOpen.value=false
  const scope=storageContext(),mine=epoch
  try{
    referenceSelection=pending.selection;desiredType='reference_meal_preview';chatError.value=''
    await restoreChat(desiredType,{pending})
    if(disposed||!visible||mine!==epoch||scope!==storageContext())return
    saveConversationTask({memberId:historyMemberId.value||pending.member_id,taskMemberId:pending.member_id,type:desiredType,date:localDate(),conversationId:conversationId.value,selection:referenceSelection})
    rememberThread();await scrollLatest()
  }catch(e){if(!disposed&&visible&&mine===epoch&&scope===storageContext())chatError.value=e.message}
}
async function retryQuestion(){chatError.value='';await flow.submit('',true);await scrollLatest()}
async function restartChat(){
  if(chatBusy.value||draftSaving.value)return
  const scope=storageContext(),text=question.value,image=draftImage.value,error=draftError.value
  await newConversation()
  if(disposed||!visible||scope!==storageContext())return
  question.value=text;draftImage.value=image;draftError.value=error
  entryMotion.reset();entryMotion.reconcile()
}
async function editFailedQuestion(){
  const original=failedQuestion.value
  if(!original||chatBusy.value||draftSaving.value)return
  const scope=storageContext(),ticket=epoch,text=original.text||'',image=original.image&&{...original.image},quote=original.replyQuote||null
  await restartChat()
  if(disposed||!visible||scope!==storageContext()||ticket!==epoch)return
  question.value=text;draftImage.value=image||null;draftError.value='';quoteDraft.value=quote
}
async function consent(){if(!consentChecked.value)return;consentChecked.value=false;await flow.acceptConsent(true);await sendQuestion(task.value.taskType==='reference_meal_preview'?'reference_meal_preview':undefined)}
function confirmConsultation(){
  const currentProfile=profile.value, member=selfProfileMember(currentProfile)
  if(!member||!currentProfile?.analysisPolicy||profileLoading.value)return
  const scope=storageContext(), notice=processingDisclosure()
  uni.showModal({title:notice.title,content:notice.content,confirmText:'同意继续',success:async result=>{
    if(!result.confirm||disposed||scope!==storageContext()||currentProfile!==profile.value)return
    try {
      await startMemberAnalysis(currentProfile.householdId,member,currentProfile.analysisPolicy)
      if(!disposed&&scope===storageContext())await load()
    } catch(error) {
      if(!disposed&&scope===storageContext())entryError.value=error.message
    }
  }})
}
function sendVoice(text){
  if(disposed||!visible||flowScope!==storageContext()||typeof text!=='string'||!text.trim())return
  voiceBusy.value=false
  if(chatBusy.value||inputBusy.value||conversationReadOnly.value||!profile.value){
    messages.value.push({id:newHealthRequestId(),role:'user',text:text.trim(),createdAt:new Date().toISOString(),status:'failed',localOnly:true})
    chatError.value='当前暂时无法发送，语音文字已保留在消息中。'
    uni.showToast({title:chatError.value,icon:'none'})
    return
  }
  return sendQuestion('',{source:'voice',text:text.trim()})
}
function switchInputMode(){
  if(chatBusy.value||voiceBusy.value||draftSaving.value)return
  entryMotion.enter();releaseComposerIntent()
  voiceMode.value=!voiceMode.value
  textFocusRequested.value=!voiceMode.value
  if(voiceMode.value)uni.hideKeyboard?.()
}
function removeDraft(){draftVersion++;draftImage.value=null;draftSaving.value=false;draftError.value=''}
async function prepareDraft(image=draftImage.value){
  if(!image)return
  entryMotion.enter()
  const version=++draftVersion,scope=storageContext();draftImage.value=image;draftSaving.value=true;draftError.value=''
  try{const saved=await persistChatImage({path:image.path||image.localPath,source:image.source});if(!disposed&&version===draftVersion&&scope===storageContext()){draftImage.value=saved;scopedStorage.setStorageSync('last-chat-image',saved)}}
  catch(e){if(!disposed&&version===draftVersion&&scope===storageContext())draftError.value=e.message}
  finally{if(version===draftVersion)draftSaving.value=false}
}
function camera(){
  if(openingCamera||chatBusy.value||voiceBusy.value||draftSaving.value)return
  entryMotion.enter();releaseComposerIntent();cameraPending.value=true
  const scope=storageContext();openingCamera=true;uni.hideKeyboard?.()
  uni.navigateTo({url:'/pages/chat/camera',events:{photoSelected:image=>{if(!disposed&&scope===storageContext())void prepareDraft(image)}},fail(){cameraPending.value=false;chatError.value='相机打开失败，请重试'},complete(){openingCamera=false}})
}
function history(){uni.hideKeyboard?.();historyOpen.value=true}
function cancelHistorySelection(){historyIntent++;pendingHistoryThread.value='';historySelectionError.value=''}
function closeHistoryDirectory(){cancelHistorySelection();historyOpen.value=false}
function initialHistoryPointers(row,memberId,snapshot){
  const saved=scopedStorage.getStorageSync('conversation-index:'+row.thread_id)
  const local=saved?.memberId===memberId?scopedStorage.getStorageSync('conversation-threads:'+saved.id):[]
  return [...(snapshot.relatedThreads||[]),...(Array.isArray(local)?local.filter(p=>p.task_type==='reference_meal_preview'):[])]
}
function cachedHistoryStart(row,memberId){
  const snapshot=conversationHistory.peek(row.thread_id,memberId)
  if(!snapshot)return null
  const snapshots=[{...snapshot,threadId:row.thread_id}],seen=new Set([row.thread_id])
  const queue=initialHistoryPointers(row,memberId,snapshot);let missing=false
  for(const pointer of queue){
    if(seen.has(pointer.thread_id))continue
    seen.add(pointer.thread_id)
    const child=conversationHistory.peek(pointer.thread_id,memberId)
    if(child){snapshots.push({...child,threadId:pointer.thread_id,memberId:pointer.memberId});queue.push(...(child.relatedThreads||[]))}else missing=true
  }
  return snapshots.some(p=>p.messages.length)||!missing?{snapshot,snapshots,fromCache:true,notice:''}:null
}
async function readHistoryStart(row,memberId){
  const snapshot=await conversationHistory.read(row.thread_id,memberId,{refresh:true})
  const prepared={snapshot,snapshots:[{...snapshot,threadId:row.thread_id}],fromCache:false,notice:''}
  const seen=new Set([row.thread_id]),queue=initialHistoryPointers(row,memberId,snapshot)
  // 空的主锚点先找到可读关联正文，不能先跳入一个空页面。
  while(!prepared.snapshots.some(p=>p.messages.length)&&queue.length){
    const pointers=queue.splice(0).filter(p=>{if(seen.has(p.thread_id))return false;seen.add(p.thread_id);return true})
    const results=await Promise.allSettled(pointers.map(async p=>({...await conversationHistory.read(p.thread_id,memberId),threadId:p.thread_id,memberId:p.memberId})))
    for(const result of results){
      if(result.status==='fulfilled'){prepared.snapshots.push(result.value);queue.push(...(result.value.relatedThreads||[]))}
      else if(Number(result.reason?.code)===401)throw result.reason
      else prepared.notice='部分历史记录暂不可读取，已显示可访问的内容。'
    }
  }
  return prepared
}
async function restoreReadOnlyHistory(memberId,current){
  if(props.route.taskType||!conversationThreadId.value||!memberId)return false
  const row={thread_id:conversationThreadId.value}
  let prepared
  try{prepared=await readHistoryStart(row,memberId)}catch(error){
    if(!current())return true
    if([401,403,404,409,410].includes(Number(error.code))){
      conversationHistory.invalidate(row.thread_id,memberId);historyDenied=true;messages.value=[]
      historyError.value='这段对话已不可访问，请重新核对登录与授权。'
      flow.hide();task.value={}
      if(Number(error.code)!==401)return true
    }
    if(Number(error.code)===401)throw error
    return false
  }
  if(!current())return true
  const archived=prepared.snapshots.find(snapshot=>snapshot.thread?.historyReadOnly)
  if(!archived)return false
  flow.hide();task.value={};historyReadOnly.value=true;historyNotice.value=archived.thread.historyNotice
  historyLoading.value=true;historyError.value='';continuationError.value=''
  try{await readSelectedHistory(row,memberId,current,new Map(),prepared)}
  finally{if(current())historyLoading.value=false}
  return true
}
async function prepareHistory(row,commit){
  const memberId=historyMemberId.value,scope=storageContext(),intent=++historyIntent
  const current=()=>!disposed&&visible&&intent===historyIntent&&scope===storageContext()&&memberId===historyMemberId.value
  historySelectionError.value=''
  const cached=cachedHistoryStart(row,memberId)
  if(cached){pendingHistoryThread.value='';return commit(cached)}
  pendingHistoryThread.value=row.thread_id
  try{
    const prepared=await readHistoryStart(row,memberId)
    if(current()){pendingHistoryThread.value='';return commit(prepared)}
  }catch(error){
    if(current()){
      pendingHistoryThread.value=''
      historySelectionError.value='这段对话暂时无法打开，请再点一次重试。'
      if([403,404,409,410].includes(Number(error.code))){
        deniedHistoryThread.value=row.thread_id;forgetConversationActivity(row.thread_id)
      }
      if(Number(error.code)===401)requireLogin()
    }else if(intent===historyIntent&&scope!==storageContext()&&pageScope===scope){clearPrivate();pageScope=storageContext();flowScope=pageScope}
  }
}
async function prefetchHistory(rows){
  const scope=storageContext(),memberId=historyMemberId.value
  for(const row of rows)if(row.unavailable)forgetConversationActivity(row.thread_id)
  for(const row of rows.filter(row=>!row.unavailable&&row.member_id===memberId&&row.thread_id!==conversationThreadId.value).slice(0,2)){
    if(!historyOpen.value||scope!==storageContext())return
    if(!cachedHistoryStart(row,memberId))try{await readHistoryStart(row,memberId)}catch(error){
      if(scope===storageContext()&&[403,404,409,410].includes(Number(error.code))){
        deniedHistoryThread.value=row.thread_id;forgetConversationActivity(row.thread_id)
      }
    }
  }
}
function stashConversationDraft(){if(conversationId.value)conversationDrafts.set(conversationId.value,{text:question.value,image:draftImage.value,error:draftError.value,quote:quoteDraft.value})}
function switchChatSession(targetThread=''){
  stashConversationDraft()
  const previous=activeChat,threadId=conversationThreadId.value,memberId=historyMemberId.value
  const next=parkedChats.get(targetThread)
  if(next)parkedChats.delete(targetThread)
  activateChat(next||createChatSession())
  const item=replyActivity.value[threadId]
  if(threadId&&threadId!==targetThread&&memberId&&item&&(item.running||item.length>item.seen)){
    Object.assign(previous,{threadId,memberId,id:conversationId.value,selection:referenceSelection,state:task.value,
      view:{messages:messages.value,pendingUser,submittedDraft,desiredType,latestReference:latestReference.value,
        imageUnchanged:submittedDraft?.imageVersion===draftVersion,quoteUnchanged:submittedDraft?.quoteVersion===quoteVersion,
        textUnchanged:submittedDraft?.textVersion===textVersion}})
    parkedChats.set(threadId,previous)
  }else previous.flow.hide()
  trimParkedChats()
  resetConversationView()
  flowScope=activeChat.scope
}
function restoreConversationDraft(view){
  const draft=conversationDrafts.get(conversationId.value)
  if(draft&&!conversationReadOnly.value){question.value=draft.text;draftImage.value=draft.image;draftError.value=draft.error;quoteDraft.value=draft.quote||null}
  if(view?.submittedDraft)submittedDraft={...view.submittedDraft,imageVersion:view.imageUnchanged?draftVersion:-1,
    quoteVersion:view.quoteUnchanged?quoteVersion:-1,textVersion:view.textUnchanged?textVersion:-1}
}
function resetConversationView(){selection.close();quoteDraft.value=null;cancelHistorySelection();selectionGeneration++;historyDenied=false;historyReadOnly.value=false;historyLoading.value=false;historyError.value='';historyNotice.value='';continuationChecking.value=false;continuationError.value='';localSend.value=null;sendPhase.value='';scrollRevision++;reading.value={following:true};latestAvailable.value=false;detailRef.value?.clear();resetEntryUI();task.value={};messages.value=[];question.value='';removeDraft();submittedDraft=null;pendingUser=null;referenceSelection=null;latestReference.value=null;familyPanel.value=false;inlineTodayOpen.value=false;chatError.value='';desiredType='consultation';scrollTarget.value=''}
function generateReference(){if(!voiceBusy.value)inlineTodayOpen.value=true}
const dinerDraftKey='today-menu:diner-draft'
function readDinerDraft(currentProfile,date=localDate()){
  try{
    const saved=scopedStorage.getStorageSync(dinerDraftKey)
    return saved?.date===date&&saved.familyId===currentProfile.householdId&&Object.hasOwn(mealLabels,saved.mealType)&&
      Array.isArray(saved.participantIds)&&saved.participantIds.length&&
      saved.participantIds.every(id=>currentProfile.members.some(member=>member.id===id))?saved:null
  }catch{return null}
}
function setDinerDraft(value){
  dinerDraft.value=value
  try{scopedStorage.setStorageSync(dinerDraftKey,value)}catch{}
}
watch([inlineTodayOpen,()=>profile.value,()=>todayMenu.date],()=>{
  if(!inlineTodayOpen.value||!profile.value){dinerDraft.value=null;return}
  dinerDraft.value=readDinerDraft(profile.value,todayMenu.date||localDate())
})
async function changeTodayFormalMembers(plan,item,ids){
  const scope=storageContext()
  await client.load(plan.date)
  if(scope!==storageContext()||state.arrangement?.id!==item.source.id||state.arrangement?.version!==item.source.version)
    throw new Error('本餐版本已变化，请刷新后重新核对。')
  await client.changeMembers(item.meal_type,ids,{dailyPlanVersion:plan.version})
  if(state.error)throw new Error(state.error)
}
async function refreshTodayRoster(){
 if(!profile.value)return
 await todayMenuClient.open(profile.value,{readOnly:true})
}
function confirmTodayDiners({mealType,participantIds}){
  if(!profile.value||mealViewBlocked.value||planPurchaseBusy.value||state.busy||dinerSaving.value||todayMenuClient.isGenerating())return
  const date=todayMenu.date||localDate()
  if(date!==localDate())return
  if(!Object.hasOwn(mealLabels,mealType)||!participantIds.length||
    participantIds.some(id=>!profile.value.members.some(member=>member.id===id)))return
  const plan=todayMenu.verified?todayMenu.plan:null
  const item=plan?.meals.find(meal=>meal.meal_type===mealType)
  const ready=item&&!plan.needs_regeneration?.includes(mealType)
  const draft={date,familyId:profile.value.householdId,mealType,participantIds}
  setDinerDraft(draft)
  if(ready)void arrangeTodayDiners({version:plan.version,sourceId:item.source.id})
}
function completePlanningProfile(problem){
  if(disposed||!visible||!profile.value||!todayMenu.profileIssues.some(row=>row.member_id===problem.member_id))return
  const url=profileCompletionUrl(problem)
  if(url)uni.navigateTo({url})
}
function actTodayMenu(){
  if(todayMenu.action==='consent'){void todayMenuClient.acceptConsent();return}
  if(disposed||!visible||voiceBusy.value||planPurchaseBusy.value||state.busy||dinerSaving.value||!profile.value)return
  if(todayMenu.action==='continue-planning'){void todayMenuClient.open(profile.value,{resumeProfile:true});return}
  if(todayMenu.action==='complete-profile'){void todayMenuClient.open(profile.value,{readOnly:true});return}
  if(['answer','candidates'].includes(todayMenu.action))void resumePlanQuestion(todayMenu.pending)
  else if(todayMenu.action==='refresh')void todayMenuClient.open(profile.value,{readOnly:true})
  else if(readDinerDraft(profile.value)||dinerDraft.value?.date===localDate()&&dinerDraft.value.familyId===profile.value.householdId)arrangeTodayDiners()
  else if(todayMenu.action==='regenerate'||todayMenu.phase==='error')void todayMenuClient.open(profile.value,{retryFailed:true})
}
async function arrangeTodayDiners(expected){
  const draft=dinerDraft.value || (profile.value&&readDinerDraft(profile.value))
  if(!profile.value||mealViewBlocked.value||planPurchaseBusy.value||state.busy||dinerSaving.value||todayMenuClient.isGenerating()||
      draft?.date!==localDate()||draft.familyId!==profile.value.householdId)return
  dinerSaving.value=true
  try{await todayMenuClient.open(profile.value,{retryFailed:true,dinerChange:{...draft,expected}})}
  finally{dinerSaving.value=false}
}
function acceptTodayPlan(plan){
  if(dailyPlans.value[plan.date]?.version>plan.version)return
  dailyPlans.value={...dailyPlans.value,[plan.date]:plan}
  const draft=dinerDraft.value || (profile.value&&readDinerDraft(profile.value))
  if(draft?.date===plan.date&&draft.familyId===profile.value?.householdId&&
      !plan.needs_regeneration?.includes(draft.mealType)&&plan.meals.some(item=>item.meal_type===draft.mealType&&
        JSON.stringify((item.members||[]).map(member=>member.id).sort())===JSON.stringify(draft.participantIds)))
    setDinerDraft(null)
  if(activePlanStatus(plan.pending?.status))return
  for(const message of messages.value){
    if(!message.planPending||message.planDate!==plan.date)continue
    message.planPending=false
    message.text=plan.status==='ready'?'这是目前已安排的餐单。':'餐单状态已更新，请打开今日餐单继续核对。'
  }
}
async function newConversation(){
  if(conversationChangeBusy.value||historySwitchBlocked.value||switchingConversation.value||!entryReady.value)return
  if(props.route.taskType){uni.reLaunch({url:'/pages/chat/index?newConversation=1'});return}
  switchChatSession();refreshPrompts()
  conversationId.value=newHealthRequestId();conversationThreadId.value='';conversationBusinessDate.value='';historyReadOnly.value=false;newConversationWelcome.value=true
  const id=selfProfileMember(profile.value)?.healthMemberId
  if(id){saveConversation();saveConversationTask({memberId:id,type:'consultation',date:localDate(),conversationId:conversationId.value,newConversation:true})}
  historyOpen.value=false;switchingConversation.value=true
  try{await restoreChat('consultation')}finally{switchingConversation.value=false}
}
/** 已鉴权的历史逐线程呈现；服务就绪和队列恢复不持有正文的显示权。 */
async function readSelectedHistory(row,memberId,current,snapshots,prepared=null){
  const key='conversation-threads:'+conversationId.value
  const pointers=[{thread_id:row.thread_id,memberId},...(scopedStorage.getStorageSync(key)||[])]
  const reading=new Map(),failures=new Map()
  async function readOne(pointer){
    if(reading.has(pointer.thread_id))return reading.get(pointer.thread_id)
    const operation=(async()=>{
      try{
        const initial=!prepared?.fromCache&&prepared?.snapshots.find(p=>p.threadId===pointer.thread_id)
        const snapshot=initial||await conversationHistory.read(pointer.thread_id,memberId,{refresh:true})
        if(!current()||historyDenied)return
        snapshots.set(pointer.thread_id,{...snapshot,threadId:pointer.thread_id})
        if(snapshot.thread?.historyReadOnly){historyReadOnly.value=true;historyNotice.value=snapshot.thread.historyNotice;continuationError.value=''}
        const saved=snapshot.messages.filter(m=>visibleConversationMessage(m,true)).map(m=>({...m,threadId:pointer.thread_id,memberId:pointer.memberId||memberId}))
        messages.value=messages.value.filter(old=>old.threadId!==pointer.thread_id||!historyReadOnly.value&&!old.historyCached||saved.some(m=>m.id===old.id||m.requestId&&m.requestId===old.requestId&&m.role===old.role))
        for(const message of saved){
          const index=messages.value.findIndex(old=>old.threadId===message.threadId&&(old.id===message.id||message.requestId&&old.requestId===message.requestId&&old.role===message.role))
          if(index<0)messages.value.push(message)
          else messages.value[index]={...messages.value[index],...message}
        }
        messages.value.sort((a,b)=>(Date.parse(a.createdAt)||0)-(Date.parse(b.createdAt)||0))
        const related=snapshot.relatedThreads||[]
        if(related.length){
          const stored=scopedStorage.getStorageSync(key)||[]
          const unique=new Map([...stored,...related].map(p=>[p.thread_id,p]))
          scopedStorage.setStorageSync(key,[...unique.values()])
        }
        for(const date of new Set(saved.map(m=>m.planDate).filter(Boolean))){
          if(!dailyPlans.value[date])void loadDailyPlan(profile.value.householdId,date,epoch,storageContext()).catch(()=>{})
        }
        await scrollLatest()
        await Promise.all(related.filter(p=>p.thread_id!==pointer.thread_id).map(readOne))
      }catch(error){
        if(!current())return
        const denied=[401,403,404,409,410].includes(Number(error.code))
        if(denied&&pointer.thread_id===row.thread_id){
          conversationHistory.invalidate(pointer.thread_id,memberId)
          flow.invalidateThread();historyDenied=true;messages.value=[];question.value='';removeDraft()
          historyError.value='这段对话已不可访问，请重新核对登录与授权。'
        }else if(denied){
          conversationHistory.invalidate(pointer.thread_id,memberId)
          historyNotice.value='部分历史记录的授权或资料来源已变化，暂不可访问。'
          messages.value=messages.value.filter(m=>m.threadId!==pointer.thread_id)
          scopedStorage.setStorageSync(key,(scopedStorage.getStorageSync(key)||[]).filter(p=>p.thread_id!==pointer.thread_id))
        }else failures.set(pointer.thread_id,error)
      }
    })()
    reading.set(pointer.thread_id,operation)
    return operation
  }
  await Promise.all(pointers.map(readOne))
  if(current()&&!historyDenied&&failures.size)historyError.value='部分历史记录暂未读取成功，请重试。'
}
function browseConversation(row){
  if(historySwitchBlocked.value||row.unavailable||row.member_id!==historyMemberId.value||row.agent_slug!=='health-consultation')return
  if(row.thread_id===conversationThreadId.value){closeHistoryDirectory();void scrollLatest({force:true});return}
  return selectConversation(row)
}
async function selectConversation(row,prepared=null){
  if(historySwitchBlocked.value||row.unavailable)return
  const id=selfProfileMember(profile.value)?.healthMemberId
  if(!id||row.member_id!==id||row.agent_slug!=='health-consultation')return
  if(!prepared)return prepareHistory(row,value=>selectConversation(row,value))
  if(props.route.taskType){scopedStorage.setStorageSync('homepage-conversation',{id:row.thread_id,threadId:row.thread_id,memberId:id,businessDate:row.business_date||''});uni.reLaunch({url:'/pages/chat/index?entry=conversation'});return}
  epoch++;switchChatSession(row.thread_id);refreshPrompts()
  const resumed=activeChat.threadId===row.thread_id,view=activeChat.view
  const scope=storageContext(),mine=epoch,generation=selectionGeneration
  const current=()=>{
    if(scope!==storageContext()&&pageScope===scope){clearPrivate();pageScope=storageContext();flowScope=pageScope;return false}
    return !disposed&&visible&&scope===storageContext()&&mine===epoch&&generation===selectionGeneration
  }
  const saved=scopedStorage.getStorageSync('conversation-index:'+row.thread_id)
  const snapshots=new Map()
  conversationId.value=saved?.memberId===id?saved.id:row.thread_id
  conversationThreadId.value=row.thread_id;conversationBusinessDate.value=row.business_date||'';newConversationWelcome.value=false
  messages.value=view?.messages||prepared.snapshots.flatMap(p=>p.messages.filter(m=>visibleConversationMessage(m,true)).map(m=>({...m,threadId:p.threadId,memberId:p.memberId||id,historyCached:prepared.fromCache}))).sort((a,b)=>(Date.parse(a.createdAt)||0)-(Date.parse(b.createdAt)||0))
  historyReadOnly.value=prepared.snapshots.some(snapshot=>snapshot.thread?.historyReadOnly)
  historyNotice.value=prepared.snapshots.find(snapshot=>snapshot.thread?.historyReadOnly)?.thread.historyNotice||prepared.notice||''
  saveConversation();historyOpen.value=false;switchingConversation.value=true;historyLoading.value=true;continuationChecking.value=true
  if(resumed){
    referenceSelection=activeChat.selection||null
    desiredType=view?.desiredType||activeChat.state?.taskType||'consultation'
    latestReference.value=view?.latestReference||null
    pendingUser=view?.pendingUser||null
    restoreConversationDraft(view)
    activeChat.view=null
    if(activeChat.state)applyChatTask(activeChat.state)
  }
  void scrollLatest({force:true})
  const history=readSelectedHistory(row,id,current,snapshots,prepared).finally(()=>{if(current())historyLoading.value=false})
  const continuation=(async()=>{
    await history
    if(!current()||historyDenied||historyReadOnly.value||historyError.value)return
    if(resumed&&activeChat.state?.available){
      if(activeChat.paused){activeChat.paused=false;await flow.resume()}
    }else{
      await restoreChat('consultation',{readHistory:false})
      if(!current()||historyDenied)return
      await restoreSpecialTask(readConversationTask(conversationId.value),{readHistory:false})
    }
    if(!current()||historyDenied)return
    continuationError.value=task.value.error||(!task.value.available?task.value.notice||'续聊状态暂未确认，请重试。':'')
    if(!continuationError.value)saveConversationTask({memberId:historyMemberId.value||task.value.memberId,taskMemberId:task.value.memberId,type:task.value.taskType,date:localDate(),conversationId:conversationId.value,...(task.value.taskType==='reference_meal_preview'?{selection:referenceSelection}:{})})
  })().catch(error=>{if(current())continuationError.value=error.message||'续聊状态暂未确认，请重试。'}).finally(()=>{if(current())continuationChecking.value=false})
  try{
    await Promise.all([history,continuation])
    if(historyReadOnly.value)return
    if(!current()||historyDenied||task.value.invalidated)return
    const active=snapshots.get(task.value.entry?.thread_id)?.runs.find(r=>['queued','dispatched','pending','running','cancel_requested'].includes(r.status))
    if(!resumed&&active?.request_id&&!task.value.submitUnknown)await flow.restoreRequest(active.request_id,{preferActive:true})
    if(!current()||historyDenied)return
    if(!resumed)restoreConversationDraft()
    void restoreWeeklyPlans()
  }finally{if(current())switchingConversation.value=false}
}
async function retryHistory(){
  if(historyLoading.value)return
  if(historyDenied)return retrySelectedConversation()
  const scope=storageContext(),generation=selectionGeneration,mine=epoch
  const current=()=>!disposed&&visible&&scope===storageContext()&&generation===selectionGeneration&&mine===epoch
  historyError.value='';historyLoading.value=true
  try{await readSelectedHistory({thread_id:conversationThreadId.value},historyMemberId.value,current,new Map())}
  finally{if(current())historyLoading.value=false}
}
function retrySelectedConversation(){return selectConversation({thread_id:conversationThreadId.value,member_id:historyMemberId.value,agent_slug:'health-consultation',business_date:conversationBusinessDate.value||null})}
async function shortcut(key){
  if(key==='family')archives()
  else if(key==='camera')uni.navigateTo({url:'/pages/scan/index'})
  else if(key==='community')communityOpen.value=true
  else if(key==='plans')uni.navigateTo({url:'/pages/exclusive-plans/index'})
  else inlineTodayOpen.value=!inlineTodayOpen.value
}
async function askPrompt(prompt){
  if(disposed||!visible)return
  const {text,action}=typeof prompt==='string'?{text:prompt}:prompt||{}
  if(!text)return
  if(action==='open_records'||!action&&text==='看看我的饮食记录'){
    if(promptShuffleBusy.value||draftSaving.value)return
    uni.navigateTo({url:'/pages/records/index'});return
  }
  if(promptAskBusy.value)return
  question.value=text
  await sendQuestion(action||'')
}
watch(conversationId,()=>selection.close())
function quoteReply(text){if(chatBusy.value||conversationReadOnly.value)return;question.value=`关于你刚才提到的“${text.slice(0,600)}”，`}
function messageTime(message,index){
   if(message.streaming)return ''
  const now=Date.parse(chatTimestamp(message.createdAt)),previous=Date.parse(chatTimestamp(visibleMessages.value[index-1]?.createdAt))
  if(!Number.isFinite(now)||index>0&&Number.isFinite(previous)&&now-previous<5*60000)return ''
  const date=new Date(now),time=String(date.getHours()).padStart(2,'0')+':'+String(date.getMinutes()).padStart(2,'0')
  return localDate(date)===localDate()?time:`${date.getMonth()+1}月${date.getDate()}日 ${time}`
}

</script>
<template>
<NutritionistLayout ref="conversationLayout" @selection-viewport="selection.viewport" :history-open="historyOpen" :scroll-locked="readingSuspended" :follow-bottom="reading.following" :latest-available="latestAvailable" @reading-change="rememberReading" @latest="scrollLatest({force:true})" entry-transition :welcome-mounted="welcomeMounted" :welcome-leaving="entryView.phase==='leaving'" :transition-ticket="entryView.generation" :keyboard-open="keyboardView.keyboardOpen" :viewport-style="viewportStyle" @welcome-finished="entryMotion.finish" :voice-busy="voiceBusy" :scroll-target="scrollTarget" @history="history" @profile="uni.navigateTo({url:'/pages/my/index'})" @shortcut="shortcut">
 <template #welcome>
  <ChatWelcome refined :density="welcomeDensity" :prompts="prompts" :disabled="promptAskBusy" :shuffle-disabled="promptShuffleBusy" @ask="askPrompt" @shuffle="shufflePrompts"/>
 </template>
 <template #default>
  <TodayMealPlanContent roster-external @complete-profile="completePlanningProfile" @roster-open="openRoster" :updating="todayMenuClient.isGenerating()" :family-id="profile?.householdId" :members="profile?.members" @roster-updated="refreshTodayRoster" v-if="showConversationMealMenu" heading :state="todayMenu" :busy="planPurchaseBusy||state.busy" :interactive="!mealViewBlocked" @action="actTodayMenu" @detail="showTodayMeal" @dish="openDailyDish($event,todayMenu.date,todayMenu.plan)"/>
  <view v-if="historyError" class="entry-status" role="alert" aria-live="polite"><text>{{historyError}}</text><button v-if="historyError&&!historyLoading" @click="retryHistory">重新读取历史</button></view>
  <text v-if="historyNotice" class="entry-status" role="status">{{historyNotice}}</text>
  <text v-if="entryView.phase==='composing'&&entryContext.eligible&&!chatBusy" class="entry-greeting">你好，想聊聊今天怎么吃？</text>
  <view v-if="onboardingPending" class="dialogue-status"><text>上次资料保存结果尚未确认，可以继续核对原提交。</text><button @click="uni.navigateTo({url:'/pages/onboarding/index'})">核对保存结果</button></view>
  <view v-if="presentation.initialResults" class="analysis-message"><ChatAssistantHeader/><AiAnswer :text="state.arrangement.analysis.text" compact/></view>
  <DailyArrangementCard v-if="cardVisible && presentation.initialResults" :arrangement="state.arrangement" :disabled="state.busy" @open="openMeal" @members="openFormalDetail($event,state.arrangement,state.date,{initialView:'members'})"/>
   <ChatWelcome v-if="!welcomeMounted&&presentation.welcome&&(failedTask||!entryReady)&&!entryView.engaged" :compact="failedTask" :prompts="prompts" :disabled="promptAskBusy" :shuffle-disabled="promptShuffleBusy" @ask="askPrompt" @shuffle="shufflePrompts"/>
  <view v-for="(message,messageIndex) in presentedMessages" :id="message.streaming?'stream-answer':'message-'+message.id" :key="messageRenderKey(message)" class="message-turn">
   <view v-if="messageTime(message,messageIndex)" class="message-time"><text>{{messageTime(message,messageIndex)}}</text></view>
   <view v-if="!message.weeklyPlan" class="message-row" :class="[message.role,{'live-answer':message.streaming,'is-pending':message.streaming&&!message.text}]"><button v-if="hasMessageIssue(message)||message.role==='user'&&message.status==='unknown'" class="message-issue" :class="{'is-unconfirmed':message.status==='unknown'}" role="button" tabindex="0" :aria-label="message.status==='unknown'?'消息状态待确认':'查看消息失败原因'" @click="messageStatus(message)" @keydown.enter.prevent.stop @keyup.enter.prevent.stop="messageStatus(message)" @keydown.space.prevent.stop @keyup.space.prevent.stop="messageStatus(message)"><text class="issue-mark" aria-hidden="true">{{message.status==='unknown'?'?':'!'}}</text></button><view class="message-content"><view class="bubble"><ChatAssistantHeader v-if="message.role==='assistant'" :state="message.streaming?(task.taskType==='reference_meal_preview'?'planning':'thinking'):message.business&&isReferencePlan(message.business.data)?'success':'idle'"/><view class="bubble-body"><view v-if="message.replyQuote" class="reply-quote-preview sent-quote"><text class="quote-caption">引用 · 家庭营养师</text><text class="quote-excerpt">{{message.replyQuote.text}}</text></view><image v-if="message.image" class="chat-message-image" :src="message.image.localPath" mode="widthFix" @click="previewChatImage(message.image)"/><text v-if="message.menuView" selectable>{{mealViewText(message)}}</text><AiAnswer v-else-if="message.role==='assistant'&&(message.text||message.streaming)" :streaming="!!message.streaming" :text="message.text" :citations="message.citations||[]" :quote-enabled="!message.streaming && selectableReply(message) && !chatBusy && !inputBusy && !conversationReadOnly" :selection-active="selection.state.owner===String(message.id)" :selection-start="selection.state.start" :selection-end="selection.state.end" :selection-viewport="selection.state.viewport" :selection-revision="selection.state.revision" @selection-press="beginReplySelection(message,$event)" @selection-geometry="selection.geometry(message,$event)" @growth="message.streaming&&queueScroll()" compact/><text v-else-if="message.text" selectable>{{message.text}}</text>
   <view v-if="message.streaming" id="reply-progress" class="reply-progress" :class="{'has-answer':!!message.text}" role="status" aria-live="polite"><view class="progress-dot"/><text class="progress-label">{{progressText}}</text></view>
    <button v-if="message.exclusivePlanEntry" @click="uni.navigateTo({url:'/pages/exclusive-plans/index'})">查看 AI 专属计划</button></view></view><text v-if="message.role==='user'&&message.status==='cancelled'" class="message-status-note">已停止</text><DailyMealPlanCard :swap-allowed="swapEnabled&&message.menuView&&todayMenu.plan?.version===(message.menuView?verifiedMealView(message):dailyPlans[message.planDate])?.version" :interactive="!mealViewBlocked" :swap-entries="swapEnabled?dishSwap.entries:[]" :swap-version="dishSwap.version" :swap-date="dishSwap.date" :swap-busy="dishSwap.busy" @swap="openDishSwap" @prefetch="prefetchDishSwaps" :meal-types="message.planMeals" @dish="openDailyDish($event,message.planDate,message.menuView?verifiedMealView(message):dailyPlans[message.planDate])" @detail="openDailyMeal($event,message.planDate,message.menuView?verifiedMealView(message):dailyPlans[message.planDate])" detail-mode v-if="message.planDate&&(message.menuView?verifiedMealView(message):dailyPlans[message.planDate])?.status==='ready'" :plan="message.menuView?verifiedMealView(message):dailyPlans[message.planDate]" :dish-grid="!!message.menuView" :busy="planPurchaseBusy" @open="openDailyMeal($event,message.planDate)" @members="selectDailyMembers($event,message.planDate)"/><HealthChatBusinessCard :read-only="conversationReadOnly" detail-mode @detail="openReferencePlan" v-else-if="message.business&&!message.planDate" :result="message.business" :member-id="message.memberId||task.memberId"/><ChatMealRecordCard v-for="receipt in message.recordedMeals||[]" :key="receipt.id" :receipt="receipt" @changed="updateMealReceipt"/><ChatReplyActions appearance="subtle" v-if="message.role==='assistant'&&message.text&&!message.error&&!message.streaming" :text="message.text" :message-id="message.serverMessageId||message.id"/></view></view>
   <view v-if="message.weeklyPlan" class="message-row assistant"><view class="message-content"><ChatAssistantHeader/><WeeklyMealPlanCard :plan="message.weeklyPlan" :busy="weeklyBusy" :open-date="weeklyOpenGroup===message.weeklyPlan.group_id?weeklyOpenDate:''" :detail="weeklyOpenGroup===message.weeklyPlan.group_id?weeklyDetail:null" @day="openWeeklyDay($event,message.weeklyPlan.group_id)" @retry="retryWeeklyPlan(message.weeklyPlan)" @exclusive="uni.navigateTo({url:'/pages/exclusive-plans/index'})"/></view></view>
  </view>
  <ChatFollowupSuggestions v-if="followupTarget" :key="followupTarget.threadId+':'+followupTarget.messageId" :thread-id="followupTarget.threadId" :message-id="followupTarget.messageId" :saved="followupTarget.saved" :disabled="chatBusy||inputBusy||voiceBusy" @ask="sendFollowup" @ready="queueScroll"/>
  <view v-if="mealReplyActions&&!chatBusy&&!conversationReadOnly" class="reply-actions" aria-label="继续安排饮食">
   <button @click="generateReference"><text>整理成今日餐单</text><AppIcon name="arrow" :size="23"/></button>
  </view>
  <view v-if="familyPanel" class="dialogue-status"><text>家庭餐单 · {{familyState.date}}</text><text>按这餐实际参加的成员核对家庭安排，每位成员的资料和权限由服务端检查。</text><text v-if="familyState.busy">正在读取家庭安排…</text><text v-if="familyState.error" class="chat-error">{{familyState.error}}</text><button v-if="familyState.error" :disabled="familyState.busy" @click="familyPlan('',true)">重新读取家庭餐单</button><DailyArrangementCard v-if="familyState.phase==='ready'" :arrangement="familyState.arrangement" family :disabled="familyState.busy" @open="openFamilyMeal" @members="openFormalDetail($event,familyState.arrangement,familyState.date,{initialView:'members'})"/><button @click="familyPanel=false">收起家庭餐单</button></view>
  <view v-if="task.consentOption" class="dialogue-status"><text>本次咨询处理方：{{task.consentOption.processor}}；政策版本：{{task.consentOption.policyVersion}}。</text><checkbox-group @change="consentChecked=$event.detail.value.includes('yes')"><label><checkbox value="yes" :checked="consentChecked"/>同意本次咨询的数据处理</label></checkbox-group><button :disabled="!consentChecked||chatBusy" @click="consent">同意并继续咨询</button></view>
 </template>
 <template #composer>
  <view v-if="quoteDraft" class="reply-quote-preview"><view><text class="quote-caption">引用 · 家庭营养师</text><text class="quote-excerpt">{{quoteDraft.text}}</text></view><button aria-label="取消引用" @click="quoteDraft=null">×</button></view>
  <view v-if="continuationError" class="composer-note" role="status"><text>暂时无法继续发送，历史内容仍可阅读。</text><button @click="retrySelectedConversation">重试</button></view>
  <view v-if="!entryReady&&profileLoading" class="entry-status" role="status"><text>正在读取档案并连接营养师…</text></view>
  <view v-if="!entryReady&&entryRecovering" class="entry-status" role="status"><text>正在重新连接…</text></view>
  <view v-if="!entryReady&&entryError&&!profileLoading&&!task.consentOption" class="entry-status" role="alert"><text>{{task.notice||entryError||profile?.consultationError}}</text><button v-if="profile?.consultationConsentRequired" @click="confirmConsultation">查看并确认咨询授权</button><button v-else :disabled="conversationChangeBusy||returning||pendingEntrySend||voiceBusy||draftSaving" @click="load">重新连接营养师</button><button :disabled="conversationChangeBusy||returning||pendingEntrySend||voiceBusy||draftSaving" @click="reenter">重新进入</button></view>
  <view v-if="conversationReadOnly" class="archived-conversation"><text>{{historyReadOnly?historyNotice||'此对话仅供历史回看，请新建对话继续。':'这段每日对话已归档，记录仍可查看。'}}</text><button :disabled="chatBusy" @click="newConversation">新对话继续聊</button></view>
  <template v-else>


  <view v-if="draftImage" class="image-draft"><view class="draft-thumbnail"><image :src="draftImage.localPath||draftImage.path" mode="aspectFill" @click="previewChatImage(draftImage)"/><button aria-label="移除待发送图片" @click="removeDraft"><text aria-hidden="true">×</text></button></view><view><text>{{draftSaving?'正在准备图片…':draftError||'可直接发送图片，也可以补充文字'}}</text><button v-if="draftError" @click="prepareDraft()">重新准备图片</button></view></view>
  <view class="composer" :class="{'is-voice-mode':voiceMode}" @touchstart="holdComposerIntent" @touchend="settleComposerPress" @touchcancel="releaseComposerIntent" @mousedown="holdComposerIntent" @mouseup="settleComposerPress">
   <button class="input-icon camera-button" aria-label="打开相机或选择照片" :disabled="chatBusy||voiceBusy||draftSaving" @click="camera"><AppIcon name="camera" :size="46"/></button>
   <view v-if="voiceMode" class="voice-input-slot"><VoiceInput ref="voiceRef" embedded style="width:100%;min-width:0;flex:1" :disabled="chatBusy||draftSaving" @send="sendVoice" @busy="voiceBusy=$event"/></view>
    <input v-else v-model="question" :disabled="inputBusy" @input="markDraftInput" aria-label="输入营养咨询问题" :placeholder="composerPlaceholder" placeholder-style="color:#a399ae" confirm-type="send" :focus="textFocusRequested" :adjust-position="false" :cursor-spacing="0" @focus="handleInputFocus" @blur="handleInputBlur" @keyboardheightchange="handleKeyboardHeightChange" @confirm="sendQuestion"/>
   <button v-if="primaryMode==='send'&&!chatBusy" class="input-icon mode-button" aria-label="切换语音输入" :disabled="voiceBusy||draftSaving" @click="switchInputMode"><view class="voice-mode-face"><AppIcon name="voice-bars" :size="36"/></view></button>
   <view class="composer-primary-slot">
    <button v-if="primaryMode==='submitting'" key="submitting" class="send-button is-processing" aria-label="正在发送问题" aria-busy="true" disabled><view class="primary-spinner"/></button>
    <button v-else-if="primaryMode==='stopping'" key="stopping" class="send-button is-processing" aria-label="正在停止生成" aria-busy="true" disabled><view class="primary-spinner"/></button>
    <button v-else-if="primaryMode==='stop'" key="stop" class="send-button" :class="{'is-thinking':!liveAnswer}" aria-label="停止生成" :disabled="!preparingSend&&task.busy" @click="stopQuestion"><view class="stop-square"/></button>
    <button v-else-if="primaryMode==='check'" key="check" class="send-button" :class="{'is-processing':task.refreshing||task.loading||task.busy}" :aria-busy="task.refreshing||task.loading||task.busy" :aria-label="task.cancelPhase==='unknown'?'核对停止结果':'核对发送结果'" :disabled="!canCheckTask" @click="checkTaskStatus"><view v-if="task.refreshing||task.loading||task.busy" class="primary-spinner"/><view v-else class="check-task-icon"/></button>
    <button v-else-if="primaryMode==='send'" key="send" class="send-button" aria-label="发送" :disabled="sendBlocked" @click="sendQuestion"><AppIcon name="arrow" :size="32"/></button>
    <button v-else key="mode" class="input-icon mode-button" :aria-label="voiceMode?'切换文字输入':'切换语音输入'" :disabled="chatBusy||voiceBusy||draftSaving" @click="switchInputMode"><view v-if="voiceMode" class="keyboard-icon"><view/><view/><view/></view><view v-else class="voice-mode-face"><AppIcon name="voice-bars" :size="36"/></view></button>
   </view>
  </view>

  </template>
  <text class="ai-content-note">内容由 AI 生成，请结合自身情况核对</text>
 </template>
 <template #overlays>
  <ReplySelectionOverlay :position="selection.position.value" :dragging="selection.state.dragging" @close="selection.close" @quote="selection.quote" @drag="selection.drag" @drag-end="selection.dragEnd"/>
  <DishSwapSheet :state="dishSwap" @close="swapClient.close" @choose="swapClient.choose" @retry="swapClient.retry"/>
  <MealDetailSheet ref="detailRef" :members="profile?.members||[]" :reload="reloadDetailPlan" @open-change="detailOpen=$event"/>
  <ChatConversationDrawer :open="historyOpen" :member-id="historyMemberId" :active-thread-id="conversationThreadId" :reply-badges="replyBadges" :new-busy="switchingConversation||!entryReady" :busy="conversationChangeBusy||historySwitchBlocked" :browse-busy="historySwitchBlocked" :denied-thread-id="deniedHistoryThread" :pending-thread-id="pendingHistoryThread" :selection-error="historySelectionError" :display-name="profile?.members.find(m=>m.id===profile.selfMemberId)?.name||'我的'" @close="closeHistoryDirectory" @ready="prefetchHistory" @new="newConversation" @select="browseConversation" @profile="closeHistoryDirectory();uni.navigateTo({url:'/pages/my/index'})"/>
  <MealRosterControl v-if="rosterOpen" overlay-only :plan="todayMenu.plan" :family-id="profile?.householdId" :members="profile?.members" @close="rosterOpen=false" @updated="refreshTodayRoster"/>
  <TodayMealPlanSheet roster-external @complete-profile="completePlanningProfile" @roster-open="openRoster" :updating="todayMenuClient.isGenerating()" :family-id="profile?.householdId" @roster-updated="refreshTodayRoster" :open="inlineTodayOpen" :state="todayMenu" :busy="planPurchaseBusy||state.busy||dinerSaving||todayMenuClient.isGenerating()" :interactive="!mealViewBlocked" :members="profile?.members" :default-diners="profile?.defaultDiners" :diner-draft="dinerDraft" @confirm-diners="confirmTodayDiners" @arrange-diners="arrangeTodayDiners()" @close="inlineTodayOpen=false" @action="actTodayMenu" @detail="showTodayMeal" @dish="openDailyDish($event,todayMenu.date,todayMenu.plan)"/>
  <DinerPicker :open="!!familySelection" :members="profile?.members||[]" :selected="familySelection?.ids||[]" :meal="({breakfast:'早餐',lunch:'午餐',dinner:'晚餐'})[familySelection?.type]" @close="familySelection=null" @confirm="familyMembers"/>
  <DinerPicker :open="!!selectedMeal" :members="profile?.members||[]" :selected="selectedMeal?.members.map(m=>m.id)||[]" :meal="({breakfast:'早餐',lunch:'午餐',dinner:'晚餐'})[selectedMeal?.type]" @close="selectedMeal=null" @confirm="members"/>
  <view v-if="communityOpen" class="sheet-mask" @click.self="communityOpen=false"><view class="sheet"><text class="section-title">加入社群</text><text class="composer-note">暂无可用社群二维码，请稍后再试。</text><button class="secondary-button" @click="communityOpen=false">关闭</button></view></view>
 </template>
</NutritionistLayout>
</template>
<style scoped>
.reply-quote-preview{display:flex;align-items:flex-start;gap:8px;padding:11px 13px;margin:0 0 8px;border:1px solid rgba(255,255,255,.9);border-radius:16px;background:rgba(235,226,248,.65);color:#847194;font-size:12px;line-height:1.7}.reply-quote-preview>view{flex:1;min-width:0;border-left:3px solid #b99adb;padding-left:10px}.quote-caption{display:block;color:#78618f;font-size:12px}.quote-excerpt{display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden;white-space:pre-wrap;overflow-wrap:anywhere}.reply-quote-preview button{margin:0;padding:0;flex:none;width:30px;min-height:30px;font-size:23px;line-height:30px;background:transparent;color:#8a779d}.reply-quote-preview button:after{border:0}.sent-quote{display:block;border:0;border-left:3px solid #b99adb;border-radius:0;background:transparent;margin:0 0 9px;padding:0 0 7px 10px}


.entry-greeting{display:block;margin-top:24px;font-size:16px;line-height:1.8;color:#555}
.message-issue{display:flex;align-items:center;justify-content:center;align-self:center;flex:0 0 18px;width:18px;height:18px;margin-right:10px;border-radius:50%;background:#d83a3a;color:#fff;font-size:13px;font-weight:700;line-height:18px}.message-issue.is-unconfirmed{background:#eef0f2;color:#687078}.message-status-note{display:block;margin-top:6px;text-align:right;color:var(--ui-muted);font-size:12px;line-height:1.5}

.entry-status{display:flex;flex-wrap:wrap;align-items:center;gap:8px;margin:12px 0;color:#858585;font-size:13px;line-height:1.7}.entry-status>text{flex:1 1 100%}.entry-status button{min-height:44px;margin:0;padding:0 12px;border:1px solid #e5e5e5;border-radius:8px;background:var(--ui-surface);color:#555;font-size:13px;display:flex;align-items:center;justify-content:center}.entry-status button:after{border:0}
.message-row{display:flex;width:100%;gap:0;margin:28px 0;color:#202020}.message-content{width:100%;min-width:0;max-width:100%}.message-row.user{justify-content:flex-end;padding-left:40px;box-sizing:border-box}.user .message-content{width:auto;max-width:100%;flex:0 1 auto}.bubble{font-size:16px;line-height:1.8;white-space:pre-line;overflow-wrap:anywhere;word-break:break-word;padding:0;border:0;background:transparent;color:var(--ui-text);max-width:100%;border-radius:0}.user .bubble{display:block;width:auto;box-sizing:border-box;padding:16px 17px;border:1px solid rgba(255,255,255,.9);border-radius:20px 20px 6px 20px;background:rgba(230,219,244,.68);color:var(--ui-user-text);font-size:16px;line-height:1.6;font-weight:400}.analysis-message{margin:24px 0 22px}
.dialogue-status{padding:14px 0;margin:18px 0;border-bottom:1px solid #ededed;background:transparent;font-size:14px;line-height:1.8;color:#666}.dialogue-status>text{display:block}.dialogue-status button,.secondary-button{display:inline-flex;align-items:center;justify-content:center;min-height:44px;font-size:14px;color:#333;background:transparent;border:1px solid #ddd;border-radius:8px;margin:10px 10px 0 0;padding:7px 12px;line-height:1.5}.dialogue-status button:after,.secondary-button:after{border:0}.reply-progress{display:flex;align-items:center;gap:9px;min-height:28px;margin:22px 0;font-size:14px;line-height:1.6;color:#888}.chat-error{display:block;margin-top:12px;font-size:13px;line-height:1.7;color:#8d4c40}
.composer{position:relative;display:flex;align-items:center;gap:4px;width:100%;min-height:54px;box-sizing:border-box;padding:4px 6px;background:var(--chat-composer-background,linear-gradient(180deg,rgba(255,255,255,.30),rgba(255,255,255,.96)));border:1px solid var(--chat-composer-border,rgba(255,255,255,.88));border-radius:28px;box-shadow:var(--chat-composer-shadow,inset 0 1px 0 #fff)}
.composer:focus-within{border-color:#fff;box-shadow:inset 0 1px 0 #fff,0 0 0 1px rgba(121,100,200,.10)}
.composer input{flex:1;min-width:0;width:0;height:44px;box-sizing:border-box;padding:0 6px 2px;border:0;border-radius:0;background:transparent;color:var(--ui-text);font-size:16px;line-height:1.5;outline:none}
.input-icon,.send-button{display:flex;flex-shrink:0;align-items:center;justify-content:center;min-width:44px;width:44px;min-height:44px;height:44px;box-sizing:border-box;margin:0;padding:0;border:0;border-radius:50%;background:transparent;color:#303739;line-height:1}
/* Optical alignment keeps the 44px hit areas fixed: camera down 1px, text up 1px. */
.camera-button{padding-top:2px}
.input-icon{position:relative}.voice-mode-face{display:flex;align-items:center;justify-content:center;width:32px;height:32px;border-radius:50%;background:#f5f0fa;color:#947aaa}.input-icon:after,.send-button:after{border:0}.input-icon:active{background:#eceef1}.input-icon[disabled],.send-button[disabled]{opacity:.4}
.send-button{color:#fff;background:var(--ui-accent,#303739);border-radius:50%}.send-button:active{background:var(--ui-accent-pressed,#202628)}.send-button[disabled]{background:var(--ui-accent,#303739);color:#fff;opacity:1}
.voice-input-slot{display:flex;align-items:center;flex:1;min-width:0;height:44px}
.keyboard-icon{width:22px;height:17px;border:2px solid currentColor;border-radius:4px;display:flex;flex-direction:column;justify-content:center;align-items:center;gap:3px}.keyboard-icon>view{width:14px;border-top:2px dotted currentColor}.keyboard-icon>view:last-child{width:10px;border-top-style:solid}
.chat-message-image{display:block;width:210px;max-width:100%;height:auto;border-radius:8px;margin-bottom:8px}.image-draft{display:flex;align-items:center;gap:12px;padding:8px 0 14px;font-size:13px;line-height:1.6;color:#777}.draft-thumbnail{position:relative;flex-shrink:0}.draft-thumbnail image{width:56px;height:56px;border-radius:8px}.draft-thumbnail button{position:absolute;top:-7px;right:-7px;width:24px;height:24px;display:flex;align-items:center;justify-content:center;border-radius:50%;background:#fff;color:#444}.image-draft>view+view{flex:1}.image-draft button{font-size:13px;min-height:24px}@media(max-width:350px){.bubble{font-size:15px}.message-row{margin:24px 0}.message-row.user{padding-left:30px}.user .bubble{padding:11px 14px;font-size:15px}.composer input{font-size:15px}}


.message-turn{margin:22px 0}.message-time{display:flex;justify-content:center;margin:18px 0}.message-time text{padding:2px 7px;background:transparent;border-radius:12px;font-size:11px;line-height:1.5;color:var(--ui-muted)}.reply-actions{display:flex;flex-direction:column;align-items:flex-start;gap:9px;margin:0 0 20px}.reply-actions button{display:flex;align-items:center;justify-content:space-between;gap:16px;max-width:100%;min-height:44px;margin:0;padding:10px 14px;border:0;border-radius:16px;background:var(--ui-surface);color:var(--ui-text);font-size:14px;line-height:1.5;text-align:left}.reply-actions button:after{border:0}.reply-actions button :deep(.app-icon){color:#7e7693}.progress-dot{width:6px;height:6px;flex-shrink:0;border-radius:50%;background:var(--ui-accent)}.live-answer{padding-bottom:3px}.ai-content-note{display:block;padding-top:9px;text-align:center;font-size:10px;line-height:1.4;color:var(--ui-muted)}.archived-conversation{display:flex;align-items:center;justify-content:space-between;gap:12px;font-size:12px;color:#81778f;line-height:1.6}.archived-conversation button{flex-shrink:0;padding:7px 10px;min-height:40px;border-radius:9px;background:var(--ui-accent);color:#fff;font-size:12px}.archived-conversation button:after{border:0}
.bubble-body{padding:0}.message-turn>.message-row{margin:0}
.stop-square{width:12px;height:12px;border-radius:3px;background:#fff}
.check-task-icon{position:relative;width:18px;height:18px;border:2px solid currentColor;border-right-color:transparent;border-radius:50%}.check-task-icon:after{content:"";position:absolute;top:-3px;right:-2px;width:6px;height:6px;border-top:2px solid currentColor;border-right:2px solid currentColor;transform:rotate(15deg)}

.composer-note{display:block;font-size:12px;color:var(--ui-muted);line-height:1.7;margin-top:8px}.section-title{font-size:18px}.sheet-mask .sheet{color:var(--ui-text)}.sheet-mask .composer-note{text-align:left}


.composer-primary-slot{display:flex;align-items:center;justify-content:center;flex:0 0 44px;width:44px;height:44px}.composer-primary-slot .send-button>text{font-size:12px}.primary-spinner{width:17px;height:17px;border:2px solid rgba(255,255,255,.35);border-top-color:#fff;border-radius:50%;animation:primary-spin 800ms linear infinite}.message-issue[role="button"]{cursor:pointer}@keyframes primary-spin{to{transform:rotate(360deg)}}@media(prefers-reduced-motion:reduce){.primary-spinner{animation:none}}

/* Plain replies sit on the page; structured meal content owns its white card. */
.assistant .bubble,.analysis-message{padding:4px 2px;background:transparent;border-radius:0;box-shadow:none;color:#575268}.message-row.assistant{margin-top:22px}.message-turn>.message-row.assistant{margin:0}.live-answer .bubble{min-height:70px}.reply-actions{margin-left:4px}.ai-content-note{padding-top:10px;font-size:11px;line-height:1.5}.image-draft{padding-left:6px}.sheet-mask .sheet{background:var(--ui-surface);border-radius:28px 28px 0 0}.message-content>.answer-tools{padding-left:4px}
@media(max-width:350px){.assistant .bubble,.analysis-message{padding:4px 1px}}

/* Before the first public text arrives, the progress bubble follows its content. */
.live-answer.is-pending .message-content{width:auto;max-width:90%;flex:0 1 auto}.live-answer.is-pending .bubble{min-height:0;padding:12px 2px;border-radius:0;white-space:normal}.live-answer.is-pending .reply-progress{margin:0;min-height:22px}.live-answer.is-pending .reply-progress text{min-width:0;overflow-wrap:anywhere}

/* One quiet status line remains below the public text until Task completion. */
.live-answer .reply-progress.has-answer{margin:10px 0 0;min-height:22px;font-size:12px;color:#978ba4;white-space:normal}
.live-answer .reply-progress.has-answer .progress-dot{width:4px;height:4px;background:#aa96c5}
.live-answer .reply-progress.has-answer .progress-label{font-weight:400}
/* Keep progress motion local to the waiting state and leave the bubble still. */
.live-answer.is-pending .progress-dot{animation:chat-progress-dot 1.4s ease-in-out infinite}
.live-answer.is-pending .progress-label{color:#666;font-weight:500;animation:chat-progress-label 1.4s ease-in-out infinite}
@keyframes chat-progress-dot{0%,100%{opacity:.25}50%{opacity:1}}
@keyframes chat-progress-label{0%,100%{opacity:.60}50%{opacity:1}}
@media(prefers-reduced-motion:reduce){.live-answer.is-pending .progress-dot,.live-answer.is-pending .progress-label{animation:none;opacity:1}}

/* A quiet breath while waiting for the first public text; transforms do not move the input. */
.send-button.is-thinking{animation:stop-button-breathe 1.8s ease-in-out infinite;transform-origin:center}
@keyframes stop-button-breathe{0%,100%{transform:scale(1)}50%{transform:scale(1.05)}}
@media(prefers-reduced-motion:reduce){.send-button.is-thinking{animation:none;transform:none}}.issue-mark{display:block;width:18px;height:18px;border-radius:50%;background:#d83a3a;color:#fff;font-size:13px;font-weight:700;line-height:18px}.message-issue.is-unconfirmed .issue-mark{background:#eef0f2;color:#687078}.send-button.is-processing[disabled]{opacity:1}.draft-thumbnail button>text{display:flex;align-items:center;justify-content:center;width:24px;height:24px;border-radius:50%;background:#fff;font-size:18px;line-height:1;box-shadow:0 1px 4px rgba(37,31,55,.14)}


.message-issue{display:flex;align-items:center;justify-content:center;align-self:center;flex:0 0 44px;width:44px;min-width:44px;height:44px;min-height:44px;margin:0;padding:0;border:0;border-radius:50%;background:transparent}
.message-issue.is-unconfirmed .issue-mark{background:#eef0f2;color:#687078}
.message-issue{cursor:pointer}
</style>

<style scoped>
.reply-quote-preview{display:flex;align-items:flex-start;gap:8px;padding:11px 13px;margin:0 0 8px;border:1px solid rgba(255,255,255,.9);border-radius:16px;background:rgba(235,226,248,.65);color:#847194;font-size:12px;line-height:1.7}.reply-quote-preview>view{flex:1;min-width:0;border-left:3px solid #b99adb;padding-left:10px}.quote-caption{display:block;color:#78618f;font-size:12px}.quote-excerpt{display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden;white-space:pre-wrap;overflow-wrap:anywhere}.reply-quote-preview button{margin:0;padding:0;flex:none;width:30px;min-height:30px;font-size:23px;line-height:30px;background:transparent;color:#8a779d}.reply-quote-preview button:after{border:0}.sent-quote{display:block;border:0;border-left:3px solid #b99adb;border-radius:0;background:transparent;margin:0 0 9px;padding:0 0 7px 10px}


.message-issue{display:flex;align-items:center;justify-content:center;align-self:center;flex:0 0 44px;width:44px;min-width:44px;height:44px;min-height:44px;margin:0;padding:0;border:0;border-radius:50%;background:transparent}
.message-issue.is-unconfirmed .issue-mark{background:#eef0f2;color:#687078}
.message-issue{cursor:pointer}
</style>
