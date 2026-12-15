<script setup>
import {reactive,ref,computed,nextTick,onMounted,onUnmounted} from 'vue'
import {onShow} from '@dcloudio/uni-app'
import {mealTarget,referencePurchaseFor} from '../services/meal-workspace.js'
import {savedPurchaseScope} from '../services/meal-dish-actions.js'
import {recipeCover} from '../utils/recipe-cover.js'
import {dishTitle,dishKey,mealNutrition,dishMemberPortions} from '../utils/meal-presentation.js'
import DetailOverlay from './DetailOverlay.vue'
import FoodImageSlot from './FoodImageSlot.vue'
import DishMemberPortions from './DishMemberPortions.vue'
import CookingGuide from './CookingGuide.vue'
import MealRecordSheet from './MealRecordSheet.vue'
import {mealRecordEntry} from '../services/meal-record-entry.js'
import CloudMealPurchase from './CloudMealPurchase.vue'
import MealPurchaseSheet from './MealPurchaseSheet.vue'
import {detailState,createMealDetailClient,mealNames,formalRoute,detailKey,detailGesture} from '../services/meal-detail-client.js'
import {createDailyArrangementClient,dailyArrangementState} from '../services/daily-arrangement-client.js'
import {request} from '../services/request.js'
import {storageContext,scopedStorage} from '../services/storage.js'
import {newHealthRequestId} from '../services/health-task-flow.js'
import {createTodayMealPlan,todayMealPlanState} from '../services/today-meal-plan.js'
const props=defineProps({members:{type:Array,default:()=>[]},reload:Function,standalone:Boolean,leaving:Boolean,returnError:String})
const emit=defineEmits(['open-change','leave'])
const state=reactive(detailState()),shown=ref(false),purchaseRef=ref(null),memberIds=ref([]),memberBusy=ref(false),memberError=ref('')
const referenceRevisionState=reactive(todayMealPlanState())
const dishOpened=ref(false)
const purchaseOpen=ref(false),purchaseMounted=ref(false),purchaseSheet=ref(null)
const recordOpen=ref(false),recordEntry=ref(null),recordRef=ref(null),purchaseDish=ref(null)
const viewport=ref(800),safeTop=ref(48),bodyTop=ref(0),bodyRestore=ref(0),scrollPositions={}
const client=createMealDetailClient({state,send:request,context:storageContext})
const memberState=reactive(dailyArrangementState())
const memberClient=createDailyArrangementClient({state:memberState,send:request,context:()=>({scope:storageContext(),familyId:state.target?.familyId}),storage:scopedStorage,newId:newHealthRequestId})
let owner='',touch=null,disposed=false,openRevision=0
const target=computed(()=>state.target||{}),reference=computed(()=>target.value.kind==='reference')
let referenceRevision=null
const referenceRevisionClient=createTodayMealPlan({
 state:referenceRevisionState,day:()=>target.value.date,onPlan:applyReferenceRevision,taskNamespace:'meal-member-revision',
})
const dish=computed(()=>state.meal?.dishes?.[state.dishIndex])
const title=computed(()=>state.view==='dish'?'菜品详情':mealNames[target.value.mealType]+'安排')
const height=computed(()=>Math.round(state.expanded?viewport.value-safeTop.value:Math.min(viewport.value*.82,viewport.value-safeTop.value)))
const revisingReference=computed(()=>referenceRevisionState.checking)
const busy=computed(()=>Boolean(props.leaving||memberBusy.value||revisingReference.value||recordRef.value?.isBusy||purchaseRef.value?.isBusy))
const purchaseScope=computed(()=>savedPurchaseScope(target.value,purchaseDish.value?[purchaseDish.value]:undefined))
const nutritionSummary=computed(()=>mealNutrition(state.meal))
const portionRows = computed(() => (state.meal?.dishes || []).map(item => dishMemberPortions(state.meal, item)))

const referencePurchase=computed(()=>target.value.purchaseOption?referencePurchaseFor(target.value):reference.value?{previewId:target.value.sourceId,mealTypes:target.value.purchaseMeals||[target.value.mealType],items:target.value.referencePlan?.product_matches||target.value.referencePlan?.purchase_items||[]}:null)
const canPurchase=computed(()=>state.phase==='ready'&&target.value.purchaseReady!==false&&(!reference.value||target.value.purchaseReady===true||!!referencePurchase.value?.items.length))
const purchaseRoute=computed(()=>formalRoute(target.value))
const key=computed(()=>detailKey(target.value,owner))



function measure(){try{const info=uni.getWindowInfo?uni.getWindowInfo():uni.getSystemInfoSync();viewport.value=info.windowHeight||800;safeTop.value=(info.statusBarHeight||24)+44;try{safeTop.value=Math.max(safeTop.value,uni.getMenuButtonBoundingClientRect().bottom+8)}catch{}}catch{}}
function open(value){if(disposed)return;resetReferenceRevision();const revision=++openRevision;purchaseOpen.value=false;purchaseMounted.value=false;dishOpened.value=value.initialView==='dish';owner=storageContext();measure();Object.keys(scrollPositions).forEach(k=>delete scrollPositions[k]);bodyTop.value=0;bodyRestore.value=0;memberError.value='';recordOpen.value=false;recordEntry.value=null;purchaseDish.value=null;shown.value=true;emit('open-change',true);uni.hideKeyboard?.();return client.open({...value,initialView:value.initialView==='purchase'?'meal':value.initialView}).then(()=>{if(revision!==openRevision||!shown.value)return;if(state.view==='members')memberIds.value=(state.meal?.members||[]).map(m=>m.id);if(value.initialView==='purchase'&&state.phase==='ready')showPurchase()}).catch(e=>{if(revision!==openRevision||!shown.value)return;state.open=true;state.target={...value};state.view='meal';state.phase='error';state.error=e.message})}
function close(force=false){if(busy.value&&force!==true)return;if(purchaseOpen.value&&force!==true){closePurchase();return}if(recordOpen.value&&force!==true){closeRecord();return}purchaseOpen.value=false;if(props.standalone){emit('leave');return}shown.value=false}
function closed(){if(shown.value)return;resetReferenceRevision();client.close();memberClient.reset();emit('open-change',false)}
function clear(){recordOpen.value=false;recordEntry.value=null;resetReferenceRevision();openRevision++;shown.value=false;purchaseOpen.value=false;purchaseMounted.value=false;client.clear();memberClient.reset();emit('open-change',false)}
function scrollKey(){return state.view==='dish'?'dish:'+state.dishIndex:state.view}
async function switchView(view,index=state.dishIndex){scrollPositions[scrollKey()]=bodyTop.value;state.dishIndex=index;state.view=view;bodyTop.value=scrollPositions[scrollKey()]||0;bodyRestore.value=-1;await nextTick();bodyRestore.value=bodyTop.value}
// Native back may leave the page itself; button back must explicitly request it.
function requestBack(native=false){
 if(busy.value&&!revisingReference.value)return true
 if(purchaseOpen.value){closePurchase();return true}
 if(recordOpen.value){closeRecord();return true}
 if(state.view==='members'){cancelMembers();return true}
 if(state.view==='dish'&&target.value.initialView!=='dish'){resetReferenceRevision();void switchView('meal');return true}
 if(native===true)return false
 close();return true
}
function showDish(index){dishOpened.value=true;switchView('dish',index)}
function showPurchase(){if(busy.value||!canPurchase.value)return;purchaseDish.value=state.view==='dish'?dish.value:null;purchaseMounted.value=true;purchaseOpen.value=true}
function closePurchase(){if(!purchaseRef.value?.isBusy)purchaseOpen.value=false}
function startRecord(){
 if(busy.value||state.phase!=='ready'||!dish.value)return
 try{recordEntry.value=mealRecordEntry(target.value,dish.value,recipeCover(dish.value)?.image_url||'');recordOpen.value=true}
 catch(e){uni.showToast({title:e.message,icon:'none'})}
}
function closeRecord(){if(recordRef.value?.isBusy)return;recordRef.value?.handleBack()}
function recordClosed(){recordOpen.value=false;recordEntry.value=null}
function startMembers(){if(busy.value||state.phase!=='ready')return;resetReferenceRevision();memberIds.value=(state.meal?.members||[]).map(m=>m.id);memberError.value='';state.view='members'}
function cancelMembers(){if(busy.value&&!revisingReference.value)return;resetReferenceRevision();state.view='meal'}
function toggleMember(id){resetReferenceRevision();memberIds.value=memberIds.value.includes(id)?memberIds.value.filter(x=>x!==id):[...memberIds.value,id]}
function resetReferenceRevision(){
 referenceRevision=null
 referenceRevisionClient.clear()
}
function reviseReferenceMembers(){
 const previous=state.meal.members.map(member=>member.id).sort()
 const participantIds=[...memberIds.value].sort()
 if(JSON.stringify(previous)===JSON.stringify(participantIds)){resetReferenceRevision();return switchView('meal')}
 if(!referenceRevision)referenceRevision={version:target.value.dailyPlanVersion,mealType:target.value.mealType,
  sourceId:target.value.sourceId,participantIds,scope:storageContext()}
 const profile={householdId:target.value.familyId,members:props.members}
 return referenceRevisionClient.open(profile,{revision:referenceRevision,retryFailed:true})
}
function applyReferenceRevision(plan){
 const revision=referenceRevision
 if(!revision||revision.scope!==storageContext()||!shown.value||plan.version<=revision.version)return
 const item=plan.meals.find(item=>item.meal_type===revision.mealType&&item.source.kind==='reference')
 if(!item||item.source.id===revision.sourceId||
   JSON.stringify((item.members||[]).map(member=>member.id).sort())!==JSON.stringify(revision.participantIds))return
 void open(mealTarget(item,plan))
 void props.reload?.(plan.date)?.catch(()=>{})
}
async function saveMembers(){
 if(busy.value||!memberIds.value.length||state.phase!=='ready')return
 const original={...target.value},scope=storageContext();memberBusy.value=true;memberError.value=''
 try{
  if(reference.value&&referenceRevisionState.consentOption){await referenceRevisionClient.acceptConsent();return}
  const previous=(state.meal?.members||[]).map(member=>member.id).sort()
  if(JSON.stringify(previous)===JSON.stringify([...memberIds.value].sort())){resetReferenceRevision();await switchView('meal');return}
  if(reference.value){await reviseReferenceMembers();return}
  await memberClient.load(original.date)
  if(!state.open||scope!==storageContext())return
  if(memberState.arrangement?.id!==original.sourceId||memberState.arrangement?.version!==original.version)throw new Error(memberState.error||'本餐版本已变化，请重新读取后调整。')
  await memberClient.changeMembers(original.mealType,[...memberIds.value],{dailyPlanVersion:original.dailyPlanVersion})
  if(!state.open||scope!==storageContext())return
  if(memberState.error||!memberState.arrangement)throw new Error(memberState.error||'成员调整结果尚未确认，请重试核对。')
  const plan=await props.reload?.(original.date)
  if(!state.open||scope!==storageContext())return
  await client.open({...original,initialView:'meal',version:memberState.arrangement.version,dailyPlanVersion:plan?.version??original.dailyPlanVersion,seed:memberState.arrangement.meals.find(m=>m.type===original.mealType)})
 }catch(e){if(state.open&&scope===storageContext())memberError.value=e.message||'成员调整未完成，请重试。'}
 finally{memberBusy.value=false}
}
function touchStart(e){if(props.standalone||purchaseOpen.value||recordOpen.value||state.view==='members')return;const t=e.touches?.[0];if(t)touch={y:t.clientY,x:t.clientX,top:bodyTop.value}}
function touchEnd(e){const t=e.changedTouches?.[0];if(!touch||!t)return;const start=touch;touch=null;if(Math.abs(t.clientX-start.x)>Math.abs(t.clientY-start.y))return;const action=detailGesture({delta:t.clientY-start.y,expanded:state.expanded,scrollTop:start.top});if(action==='expand')state.expanded=true;else if(action==='collapse')state.expanded=false;else if(action==='close')close()}
function keydown(e){
 if(!state.open)return
 if(e.key==='Escape'){e.preventDefault();requestBack()}
 if(e.key==='Tab'&&typeof document!=='undefined'){
  const root=recordOpen.value?'.record-panel':state.view==='members'?'.member-sheet':purchaseOpen.value?'.mp-sheet-panel':'.meal-detail-panel'
  const nodes=[...document.querySelectorAll(root+' button,'+root+' uni-button,'+root+' [tabindex="0"],'+root+' input')].filter(n=>n.getClientRects().length&&!n.hasAttribute('disabled'))
  if(!nodes.length)return
  const i=nodes.indexOf(document.activeElement)
  if(i<0||e.shiftKey&&i===0||!e.shiftKey&&i===nodes.length-1){e.preventDefault();nodes[e.shiftKey?nodes.length-1:0].focus()}
 }
}
// Selecting an address temporarily hides the page. Keep the sheet and its order state.
onShow(()=>{if(!state.open)return;if(owner!==storageContext()){clear();return}void purchaseRef.value?.refresh()})
onMounted(()=>{measure();uni.onWindowResize?.(measure);/* #ifdef H5 */
 if(typeof window!=='undefined'){window.addEventListener('resize',measure);window.addEventListener('keydown',keydown)}
 /* #endif */})
onUnmounted(()=>{uni.offWindowResize?.(measure);disposed=true;client.dispose();memberClient.dispose();referenceRevisionClient.dispose();/* #ifdef H5 */
 if(typeof window!=='undefined'){window.removeEventListener('resize',measure);window.removeEventListener('keydown',keydown)}
 /* #endif */})
defineExpose({open,close,clear,handleBack:()=>requestBack(true)})
</script>
<template>
 <DetailOverlay :standalone="standalone" :open="shown" @close="close" @closed="closed">
  <view v-if="state.open" class="meal-detail-panel" :class="{'is-page':standalone}" :style="standalone?{'--detail-safe-top':Math.max(0,safeTop-44)+'px'}:{height:height+'px'}" role="dialog" aria-modal="true" :aria-label="title">
   <view v-if="!standalone" class="detail-grip" @touchstart="touchStart" @touchend="touchEnd"><view/></view>
   <view class="detail-header" @touchstart="touchStart" @touchend="touchEnd"><button tabindex="0" role="button" v-if="state.view!=='meal'||standalone" class="detail-back" :disabled="busy" aria-label="返回本餐" @click="requestBack()"><view class="detail-back-icon" aria-hidden="true"/></button><view><text class="detail-title">{{title}}</text><text class="detail-subtitle">{{target.date}} · 餐单</text></view><button tabindex="0" role="button" v-if="!standalone" class="detail-expand" :disabled="busy" :aria-label="state.expanded?'收拢详情':'展开详情'" @click="state.expanded=!state.expanded">{{state.expanded?'收拢':'展开'}}</button><button tabindex="0" role="button" v-if="!standalone" class="detail-close" :disabled="busy" aria-label="关闭餐单详情" @click="close">×</button></view>
   <scroll-view class="detail-body" :scroll-y="state.view!=='members'&&!purchaseOpen&&!recordOpen&&(standalone||state.expanded)" :scroll-top="bodyRestore" :show-scrollbar="false" @scroll="bodyTop=$event.detail.scrollTop" @touchstart="touchStart" @touchend="touchEnd">
    <text v-if="returnError" class="detail-error" role="alert">{{returnError}}</text>
    <view v-if="state.phase==='loading'" class="detail-status" role="status">正在核对本餐来源…</view>
    <view v-if="state.phase==='error'" class="detail-error" role="alert"><text>{{state.error}}</text><button tabindex="0" role="button" @click="client.retry()">重新读取详情</button></view>
    <view v-if="!state.meal&&state.phase==='loading'" class="detail-skeleton" aria-hidden="true"><view class="skeleton-image"/><view/><view/><view/></view>
    <template v-if="state.meal">

     <template v-if="state.view==='meal'||state.view==='members'">

      <view class="meal-overview"><text class="meal-overview-title">好好吃饭，轻松安排</text><text v-if="(state.meal.members||[]).length" class="detail-members">{{(state.meal.members||[]).map(m=>m.name).join(' · ')}}</text><view v-if="nutritionSummary.length" class="meal-nutrition-summary"><text>{{(state.meal.members||[]).length>1?'全餐合计':'本餐份量'}}</text><text v-for="item in nutritionSummary" :key="item.key">{{item.label}} {{item.value}} {{item.unit}}</text></view></view>
      <view class="detail-section-heading"><text>本餐菜品</text><text>共 {{state.meal.dishes.length}} 道</text></view>
      <text v-if="portionRows.some(rows => rows.length)" class="portion-basis">建议食用量按成品可食重量计</text>
      <view v-for="(item,index) in state.meal.dishes" :key="key+':'+dishKey(item)" class="detail-dish-card">
       <button tabindex="0" role="button" class="detail-dish-row" :aria-label="dishTitle(item)" @click="showDish(index)"><FoodImageSlot :src="recipeCover(item)?.image_url" :label="dishTitle(item)" :width="72" :height="72" :radius="18" fallback-icon class="detail-thumb"/><view><text class="detail-dish-name">{{dishTitle(item)}}</text></view></button>
       <DishMemberPortions v-if="portionRows[index].length" class="detail-dish-portions" :portions="portionRows[index]"/>
      </view>


     </template>
     <view v-if="dishOpened&&dish" v-show="state.view==='dish'"><CookingGuide :dishes="[dish]" continuous action=""/></view>

    </template>
    <view class="detail-bottom-space"/>
   </scroll-view>
   <view v-if="state.view==='dish'||state.view==='meal'" class="detail-footer" :class="{'dish-actions':state.view==='dish'}">

    <button role="button" tabindex="0" class="detail-secondary detail-buy" :disabled="busy||!canPurchase" @click="showPurchase">{{state.phase==='loading'?'正在准备…':canPurchase?'购买':'暂不可购买'}}</button><button v-if="state.view==='dish'" role="button" tabindex="0" class="detail-primary" :disabled="busy||state.phase!=='ready'" @click="startRecord">记一餐</button>
   </view>
   <MealRecordSheet v-if="recordOpen&&recordEntry" ref="recordRef" :entry="recordEntry" :available-height="standalone?viewport:height" @close="recordClosed"/>
   <view v-if="state.view==='members'" class="member-mask" @click.self="cancelMembers" @touchmove.stop.prevent>
    <view class="member-sheet" role="dialog" aria-modal="true" aria-label="选择就餐成员" @click.stop @touchmove.stop>
     <view class="member-grip" aria-hidden="true"/>
     <view class="member-heading"><text>选择就餐成员</text><button class="member-close" aria-label="取消调整并关闭成员选择" :disabled="busy&&!revisingReference" @click="cancelMembers">×</button></view>
     <scroll-view class="member-list" scroll-y :show-scrollbar="false"><text class="detail-copy">只调整本餐，确认后重新核对餐单与采购。</text><button tabindex="0" role="button" v-for="member in members" :key="member.id" class="detail-member-choice" :aria-pressed="memberIds.includes(member.id)" :disabled="busy" @click="toggleMember(member.id)"><text class="detail-member-name">{{member.name}}</text><text class="detail-member-check" aria-hidden="true">{{memberIds.includes(member.id)?'✓':'○'}}</text></button><text v-if="referenceRevisionState.consentOption" class="detail-copy">处理方：{{referenceRevisionState.consentOption.processor}}。政策版本：{{referenceRevisionState.consentOption.policyVersion}}。</text><text v-for="(question,index) in referenceRevisionState.pending?.questions||[]" :key="index" class="detail-copy">{{question}}</text></scroll-view>
     <view v-if="memberBusy||revisingReference||memberError||referenceRevisionState.notice" class="member-feedback" :role="memberError||referenceRevisionState.issue?'alert':'status'">{{memberError||referenceRevisionState.notice||(reference?'正在按新名单重新配餐…':'正在核对就餐成员…')}}</view>
     <view class="member-actions"><button tabindex="0" role="button" class="detail-primary" :disabled="busy||!memberIds.length||state.phase!=='ready'" @click="saveMembers">{{memberBusy||revisingReference?'正在核对…':referenceRevisionState.consentOption?'同意并继续配餐':'确认成员'}}</button></view>
    </view>
   </view>
   <MealPurchaseSheet v-if="purchaseMounted&&state.phase==='ready'&&canPurchase" ref="purchaseSheet" :open="purchaseOpen" :busy="!!purchaseRef?.isBusy" @close="closePurchase"><CloudMealPurchase :key="key+':'+(purchaseDish?dishKey(purchaseDish):'meal')" ref="purchaseRef" embedded unified :visible="purchaseOpen" :meal="target.purchaseMembers?{...state.meal,members:target.purchaseMembers}:state.meal" :route="purchaseRoute" :reference="purchaseScope?null:referencePurchase" :selection="purchaseScope" @scroll="purchaseSheet?.setScrollTop($event)"/></MealPurchaseSheet>
  </view>
 </DetailOverlay>
</template>
<style scoped>
.meal-detail-panel{--meal-surface:radial-gradient(ellipse at 0% 0%,rgba(125,174,255,.44),transparent 72%),radial-gradient(ellipse at 100% 0%,rgba(206,178,245,.38),transparent 76%),var(--ui-canvas-gradient);position:relative;display:flex;flex-direction:column;width:100%;max-width:480px;margin:0 auto;min-height:0;overflow:hidden;background:var(--meal-surface);border-radius:28px 28px 0 0;color:var(--ui-text);box-sizing:border-box;transition:height 240ms cubic-bezier(.2,.7,.2,1)}
.meal-detail-panel.is-page{height:100vh;height:100dvh;border-radius:0}.detail-grip{display:flex;justify-content:center;align-items:center;height:22px;min-height:22px}.detail-grip>view{width:34px;height:4px;background:#b9bfce;border-radius:4px}
.detail-header{display:flex;align-items:center;gap:12px;padding:8px 18px 20px 20px;flex-shrink:0}.is-page .detail-header{padding-top:calc(var(--detail-safe-top) + 12px)}.detail-header>view{flex:1;min-width:0}.detail-title{display:block;font-size:22px;line-height:1.4;font-weight:600;overflow-wrap:anywhere}.detail-subtitle{display:block;font-size:12px;line-height:1.7;color:#687b96;margin-top:7px}.detail-close,.detail-back,.detail-expand{display:flex;align-items:center;justify-content:center;min-width:44px;min-height:44px;margin:0;padding:0;background:transparent}.detail-close{font-size:28px;color:var(--ui-muted)}.detail-back{width:44px;height:44px;flex-shrink:0;box-sizing:border-box;line-height:1;border:1px solid var(--ui-bubble-line);border-radius:50%;background:rgba(255,255,255,.6);color:#62738e}.detail-back-icon{display:block;width:10px;height:10px;box-sizing:border-box;border-left:2px solid currentColor;border-bottom:2px solid currentColor;border-radius:1px;transform:translateX(2px) rotate(45deg)}.detail-expand{font-size:12px;color:var(--ui-muted)}
.detail-body{height:0;flex:1;min-height:0;box-sizing:border-box;padding:10px 20px 0}.detail-status{font-size:12px;color:var(--ui-muted);margin-bottom:12px}.detail-error{display:block;font-size:14px;line-height:1.8;color:#a63c35;padding:12px 0}.detail-error>text{display:block}.detail-error button{min-height:44px;text-align:left;font-size:14px;color:var(--ui-accent)}
.meal-overview{margin:0 2px 26px}.meal-overview-title{display:block;font-size:22px;line-height:1.5;font-weight:500}.detail-members,.detail-copy{display:block;overflow-wrap:anywhere;color:var(--ui-muted);font-size:13px;line-height:1.8;margin-top:9px}.meal-nutrition-summary{display:flex;align-items:center;flex-wrap:wrap;gap:5px 14px;margin-top:12px;font-size:13px;line-height:1.8}.meal-nutrition-summary>text:not(:first-child){font-weight:500}.meal-nutrition-summary>text:first-child{color:var(--ui-muted);font-size:12px}
.detail-section-heading{display:flex;align-items:center;justify-content:space-between;margin:4px 2px 15px;font-size:16px;font-weight:600}.detail-section-heading>text+text{font-size:12px;font-weight:400;color:var(--ui-muted)}.detail-dish-row{display:flex;align-items:center;width:100%;gap:18px;min-height:108px;padding:16px 18px;margin:0 0 14px;border:1px solid var(--ui-bubble-line);border-radius:26px;background:var(--ui-bubble);box-shadow:var(--ui-bubble-shadow);text-align:left}.detail-thumb{width:72px;height:72px;flex-shrink:0;border-radius:18px}.detail-dish-row>view:not(.detail-thumb){flex:1;min-width:0}.detail-dish-name{display:block;font-size:17px;line-height:1.6;font-weight:600;overflow-wrap:anywhere}.detail-dish-row:active{background:rgba(255,255,255,.96)}
.detail-footer{display:flex;gap:10px;flex-shrink:0;background:rgba(255,255,255,.92);padding:16px 20px calc(env(safe-area-inset-bottom) + 14px);border-top:1px solid var(--ui-bubble-line)}.detail-primary,.detail-secondary{display:flex;align-items:center;justify-content:center;min-height:48px;padding:10px 18px;margin:0;box-sizing:border-box;border-radius:99px;font-size:15px;line-height:1.5}.detail-primary{flex:1;background:var(--ui-accent);color:#fff;font-weight:600}.detail-secondary{background:var(--ui-accent-soft);color:var(--ui-accent)}.dish-actions .detail-secondary{flex:1}.detail-member-choice{display:flex;gap:12px;width:100%;min-width:0;justify-content:space-between;align-items:center;min-height:56px;padding:10px 0;white-space:normal;border-bottom:1px solid var(--ui-line);font-size:16px;text-align:left}.detail-member-name{flex:1;min-width:0;white-space:normal;overflow-wrap:anywhere;word-break:break-word}.detail-member-check{flex:none}.detail-diners-summary{max-width:100%;white-space:normal;overflow-wrap:anywhere;word-break:break-word;text-align:left;justify-content:flex-start;border-radius:16px}.detail-bottom-space{height:22px}
.detail-skeleton>view{height:14px;border-radius:14px;margin-bottom:18px;background:#f0f1f3}.detail-skeleton>view:nth-child(3){width:75%}.detail-skeleton .skeleton-image{height:180px}.meal-detail-panel button:after{border:0}.meal-detail-panel button[disabled]{opacity:.45}.detail-body :deep(.guide-action){display:none}
.detail-footer .detail-buy{flex:1;min-width:0;background:var(--ui-accent,#303739);color:#fff}.detail-footer .detail-buy:active{background:var(--ui-accent-pressed,#202628)}.dish-actions .detail-primary{background:linear-gradient(110deg,#c7dfff,#99b9eb);color:#315b90;border:1px solid rgba(255,255,255,.9)}
@media(max-width:350px){.detail-header,.detail-body{padding-left:16px;padding-right:16px}.detail-dish-row{gap:12px;padding:14px}.meal-overview-title{font-size:20px}}@media(prefers-reduced-motion:reduce){.meal-detail-panel{transition:none}}
</style>

<style scoped>
.portion-basis { display: block; margin: -6px 2px 12px; color: var(--ui-muted); font-size: 13px; }
.detail-dish-card { margin-bottom: 14px; border: 1px solid var(--ui-bubble-line); border-radius: 26px; background: var(--ui-bubble); box-shadow: var(--ui-bubble-shadow); }
.detail-dish-card .detail-dish-row { margin: 0; border: 0; background: transparent; box-shadow: none; }
.detail-dish-portions { padding: 0 18px 15px; }
</style>

<style scoped>
.detail-diners-summary{display:inline-flex;width:auto;max-width:100%;min-height:34px;margin:12px 0 0;padding:6px 12px;border:1px solid rgba(255,255,255,.85);border-radius:12px;background:rgba(255,255,255,.48);box-shadow:inset 0 1px 0 rgba(255,255,255,.6);color:#62738e;font-size:12px;font-weight:400;line-height:20px}
.detail-diners-summary:active{background:rgba(255,255,255,.72)}
.member-mask{position:absolute;inset:0;z-index:20;display:flex;align-items:flex-end;background:rgba(52,60,85,.2)}
.member-sheet{display:flex;flex-direction:column;width:100%;height:52vh;max-height:85%;min-height:0;box-sizing:border-box;border:1px solid rgba(255,255,255,.9);border-bottom:0;border-radius:26px 26px 0 0;background:linear-gradient(145deg,#eef3ff,#f3effb 55%,#fff);box-shadow:0 -10px 40px rgba(83,91,130,.12);overflow:hidden}
.member-grip{width:34px;height:4px;flex-shrink:0;margin:10px auto 2px;border-radius:4px;background:#bcc5d7}
.member-heading{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:4px 20px;font-size:18px;font-weight:600;color:var(--ui-text)}
.member-close{display:flex;align-items:center;justify-content:center;width:44px;min-height:44px;margin:0 -8px 0 0;padding:0;background:transparent;color:#71809a;font-size:26px}
.member-list{height:0;flex:1;min-height:0;box-sizing:border-box;padding:0 20px 12px}
.member-list .detail-member-choice{margin:10px 0;padding:10px 14px;border:1px solid rgba(255,255,255,.9);border-radius:14px;background:rgba(255,255,255,.65);font-size:15px;color:var(--ui-text)}
.member-list .detail-member-choice[aria-pressed="true"]{border-color:#aebfe0;background:rgba(222,232,252,.8)}
.member-list .detail-member-check{color:#6986b7}
.member-actions{display:flex;gap:10px;flex-shrink:0;padding:12px 20px calc(env(safe-area-inset-bottom) + 16px);border-top:1px solid rgba(255,255,255,.8);background:rgba(255,255,255,.55)}
.member-feedback{flex-shrink:0;padding:10px 20px;font-size:13px;line-height:1.6;color:var(--ui-muted);overflow-wrap:anywhere}.member-feedback[role="alert"]{color:#a63c35}
.member-actions .detail-primary{background:#6f8fc5;color:#fff}
</style>
