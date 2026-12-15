import { useReplySelection } from '../src/composables/use-reply-selection.js'
import { replyQuote } from '../src/utils/reply-selection.js'
import { createDishSwap, dishSwapState, watchDishSwap } from '../src/services/dish-swap.js'
import {chatPromptProfileKey} from '../src/services/chat-prompt-profile.js'
import {syntheticIntent} from './fixtures/health-intent.mjs'
import {todayMealPlanState,createTodayMealPlan} from '../src/services/today-meal-plan.js'
import {mealPairingText} from '../src/utils/dish-commerce-presentation.js'
import {chatPresentation} from '../src/services/chat-presentation.js'
import {watch} from 'vue'
import {createChatEntryTransition} from '../src/services/chat-entry-transition.js'
import {createChatKeyboardLayout} from '../src/services/chat-keyboard-layout.js'
import {mealQuestionAction} from '../src/services/daily-meal-plan.js'
import test from 'node:test'
import {parseMultiDayMealIntent,parseChatMealIntent,isMealPlanningCancelled} from '../src/utils/chat-meal-intent.js'
import {referenceSelection} from '../src/services/reference-meal-plan.js'
import assert from 'node:assert/strict'
import {readFileSync} from 'node:fs'
import {ref,computed,reactive,nextTick} from 'vue'
import {packageSpec} from '../src/utils/package-presentation.js'
import {parse as parseSfc} from 'vue/compiler-sfc'
import {selectChatPrompts} from '../src/services/chat-prompts.js'

test('商品规格保留数值含义并去掉无意义的小数零',()=>{
 assert.equal(packageSpec('950.000ml'),'950ml')
 assert.equal(packageSpec('1.250kg'),'1.25kg')
 assert.equal(packageSpec('2包'),'2包')
})

test('对话商品卡和详情不展示商城长篇说明，购买使用今日餐单采购面板',()=>{
 const card=parseSfc(readFileSync(new URL('../src/components/ConversationFoodPackages.vue',import.meta.url),'utf8')).descriptor.template.content
 const detail=parseSfc(readFileSync(new URL('../src/pages/shop/components/ConversationPackagePurchase.vue',import.meta.url),'utf8')).descriptor.template.content
 assert.match(card,/FoodImageSlot[\s\S]*offer\.name/)
 assert.doesNotMatch(card,/offer\.(?:note|product_description|recommendation_reason)/)
 assert.doesNotMatch(detail,/offer\.(?:note|product_description|recommendation_reason)/)
 assert.match(detail,/<MealPurchaseSheet[\s\S]*<MealPurchasePanel fixed/)
 assert.match(detail,/@confirm="submit\(\)"/)
})

function setup(route={}){
 const submitted=[],opened=[],selections=[]
 const stored=new Map(),thread='22222222-2222-4222-8222-222222222222',referenceThread='33333333-3333-4333-8333-333333333333'
 const deps={useReplySelection,replyQuote,createDishSwap,dishSwapState,watchDishSwap,dishSwapState,createDishSwap,todayMealPlanState,createTodayMealPlan,mealPairingText,chatPresentation,watch,createChatEntryTransition,createChatKeyboardLayout,mealQuestionAction,readDailyMealPlan:async(_family,date)=>({date,status:'absent',version:0,meals:[]}),listWeeklyMealPlans:async()=>[],parseMultiDayMealIntent,parseChatMealIntent,isMealPlanningCancelled,ref,computed,reactive,nextTick,onShow(){},onHide(){},onMounted(){},onUnmounted(){},defineOptions(){},defineProps:()=>({route}),
 storageContext:()=> 'scope',getSession:()=>({token:'unit'}),
 dailyArrangementState:()=>({phase:'ready'}),createDailyArrangementClient:()=>({dispose(){}}),
 scopedStorage:{getStorageSync:key=>stored.get(key),setStorageSync:(key,value)=>stored.set(key,value)},localDate:date=>date?'2026-10-28':'2026-10-27',
 HEALTH_TEXT_TASKS:{consultation:'咨询',reference_meal_preview:'参考餐单',blood_pressure_review:'血压'},newHealthRequestId:()=> 'request',request:async request=>({data:syntheticIntent(request.data,'2026-10-27')}),
 uni:{showToast(){},navigateTo(){}},chooseReference:referenceSelection,
 readChatSnapshot:async()=>({messages:[],runs:[]}),
 createHealthTaskFlow:({onChange})=>({async open(memberId,taskType,selection){opened.push(taskType);selections.push(selection);onChange({memberId,taskType,available:true,entry:{thread_id:taskType==='consultation'?thread:referenceThread,agent_slug:taskType==='consultation'?'health-consultation':'health-meal-planner'}})},
 async submit(text){submitted.push(text);return true},async createEntry(){},hide(){}})}
 const source=readFileSync(new URL('../src/components/CloudNutritionChat.vue',import.meta.url),'utf8')
 const code=source.match(/<script setup>([\s\S]*?)<\/script>/)[1].replace(/^import .*$/gm,'')
 const page=new Function('deps','selectChatPrompts','chatPromptProfileKey',`const {${Object.keys(deps).join(',')}}=deps;${code};return {profile,question,task,entryReady,chatError,sendQuestion,rememberThread,messages}`)(deps,selectChatPrompts,chatPromptProfileKey)
 page.entryReady.value=true
 page.profile.value={selfMemberId:'self',householdId:'family',members:[{id:'self',healthMemberId:'health-self',relation:'本人'}]}
 page.task.value={memberId:'health-self',taskType:'consultation',available:true,entry:{thread_id:thread,agent_slug:'health-consultation'}}
 page.rememberThread()
 return {...page,submitted,opened,selections}
}

for(const text of ['为我配菜','今晚吃什么','今天吃什么','晚餐推荐','推荐几道菜'])test(`自然用餐需求直接进入配餐：${text}`,async()=>{
 const p=setup();p.question.value=text;await p.sendQuestion()
 assert.deepEqual(p.submitted,[text]);assert.equal(p.task.value.taskType,'reference_meal_preview')
})

test('输入明天早餐保留原问题并绑定本人单餐日期',async()=>{
 const p=setup();p.question.value='给我安排明天早餐';await p.sendQuestion()
 assert.deepEqual(p.opened,['reference_meal_preview']);assert.deepEqual(p.submitted,['给我安排明天早餐'])
 assert.equal(p.task.value.taskType,'reference_meal_preview');assert.deepEqual(p.selections,[{mode:'reference',family_id:'family',plan_date:'2026-10-28',participant_ids:['self'],meal_types:['breakfast'],daily_base_version:0}])
})
test('显式生成明天早餐保留本人单餐选择、问题及日期',async()=>{
 const p=setup();p.question.value='给我安排明天早餐';await p.sendQuestion('reference_meal_preview')
 assert.deepEqual(p.opened,['reference_meal_preview']);assert.deepEqual(p.submitted,['给我安排明天早餐'])
 assert.equal(p.task.value.taskType,'reference_meal_preview')
 assert.deepEqual(p.selections,[{mode:'reference',family_id:'family',plan_date:'2026-10-28',participant_ids:['self'],meal_types:['breakfast'],daily_base_version:0}])
})
test('显式参考餐单按钮仍进入参考餐单而非普通商品咨询',async()=>{
 const p=setup();p.question.value='请帮我安排今天的三餐';await p.sendQuestion('reference_meal_preview')
 assert.deepEqual(p.opened,['reference_meal_preview']);assert.equal(p.submitted.length,1)
})

test('后台判为营养咨询时旧提示按钮不能强制创建配餐任务',async()=>{
 const p=setup();p.question.value='鸡蛋有什么营养';await p.sendQuestion('reference_meal_preview')
 assert.equal(p.task.value.taskType,'consultation');assert.equal(p.opened.includes('reference_meal_preview'),false)
 assert.deepEqual(p.submitted,['鸡蛋有什么营养'])
})
test('显式指标任务入口保持原类型',async()=>{
 const p=setup({taskType:'blood_pressure_review'});p.question.value='查看记录';await p.sendQuestion()
 assert.deepEqual(p.opened,['blood_pressure_review'])
})

for(const text of ['为我配餐，必须为我进行配餐今天怎么吃','一个人，直接为我进行这顿配餐','生成今天的三餐食谱'])test(`输入配餐措辞直接触发结构化计划：${text}`,async()=>{
 const p=setup();p.question.value=text;await p.sendQuestion()
 assert.deepEqual(p.opened,['reference_meal_preview']);assert.deepEqual(p.submitted,[text]);assert.equal(p.task.value.taskType,'reference_meal_preview');assert.deepEqual(p.selections[0].participant_ids,['self'])
})
for(const prompt of ['', 'reference_meal_preview'])test('多天安排仅显示专属计划入口，未点击不生成：'+prompt,async()=>{
 const p=setup();p.question.value='为我配餐，安排未来三天';await p.sendQuestion(prompt)
 assert.deepEqual(p.opened,[]);assert.deepEqual(p.submitted,[]);assert.equal(p.question.value,'');assert.equal(p.chatError.value,'');assert.deepEqual(p.selections,[])
 assert.equal(p.messages.value.at(-1).exclusivePlanEntry,true)
 assert.match(p.messages.value.at(-1).text,/21 天 AI 专属计划/)
})
