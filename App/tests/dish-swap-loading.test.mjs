import test from 'node:test'
import assert from 'node:assert/strict'
import {createDishSwap,dishSwapState,watchDishSwap} from '../src/services/dish-swap.js'
import {readFileSync} from 'node:fs'
import {compile,createSSRApp,ref,reactive,nextTick} from 'vue'
import {renderToString} from 'vue/server-renderer'

const day='2026-11-28'
const dish=key=>({dish_key:key,name:key,origin:{source:{kind:'reference'}}})
const breakfast={meal_type:'breakfast',meal:{dishes:[dish('rice')]}}
const dinner={meal_type:'dinner',meal:{dishes:[dish('fish')]}}
const plan={date:day,version:3,status:'ready',meals:[breakfast,dinner]}
const flush=()=>new Promise(setImmediate)
function fixture(){
 const state=dishSwapState(),requests=[];let scope='A'
 const client=createDishSwap({state,day:()=>day,context:()=>scope,family:()=> 'family',send:options=>new Promise((resolve,reject)=>requests.push({options,resolve,reject})),schedule:()=>1,cancel(){}})
 const resolve=(index,meal,key,rows=1)=>requests[index].resolve({data:{date:day,version:3,meals:[{meal_type:meal,dishes:[{dish_key:key,candidates:Array.from({length:rows},(_,i)=>({candidate_id:key+i,dish:{name:key+i}}))}]}]}})
 return {state,client,requests,resolve,switchAccount:()=>{scope='B'}}
}

test('entry opens before candidates arrive, coalesces clicks, and closing does not reopen on late response',async()=>{
 const h=fixture()
 try{
  h.client.open(breakfast,breakfast.meal.dishes[0],plan)
  assert.equal(h.state.open,true);assert.equal(h.state.target.status,'loading')
  h.client.open(breakfast,breakfast.meal.dishes[0],plan);await flush()
  assert.equal(h.requests.length,1);assert.match(h.requests[0].options.path,/meal_type=breakfast&dish_key=rice/)
  h.client.close();h.resolve(0,'breakfast','rice');await flush()
  assert.equal(h.state.open,false)
  h.client.open(breakfast,breakfast.meal.dishes[0],plan)
  assert.equal(h.state.target.status,'ready');assert.equal(h.requests.length,1)
 }finally{h.client.clear()}
})

test('one blocked meal does not prevent clicked dish loading and partial replies merge',async()=>{
 const h=fixture()
 try{
  const prefetch=h.client.prepare(plan,['dinner']);await flush()
  h.client.open(breakfast,breakfast.meal.dishes[0],plan);await flush()
  assert.equal(h.requests.length,2)
  h.resolve(1,'breakfast','rice');await flush()
  assert.equal(h.state.target.status,'ready')
  assert.equal(h.client.candidates(breakfast,breakfast.meal.dishes[0],plan).length,1)
  h.resolve(0,'dinner','fish');await prefetch
  assert.equal(h.state.entries.length,2)
  assert.equal(h.client.candidates(breakfast,breakfast.meal.dishes[0],plan).length,1)
 }finally{h.client.clear()}
})

test('empty and failed reads are distinct and manual retry shares in-flight request',async()=>{
 const h=fixture()
 try{
  h.client.open(breakfast,breakfast.meal.dishes[0],plan);await flush()
  h.requests[0].reject(Error('offline'));await flush()
  assert.equal(h.state.target.status,'error');assert.match(h.state.target.error,/offline/)
  h.client.retry();h.client.retry();await flush();assert.equal(h.requests.length,2)
  h.resolve(1,'breakfast','rice',0);await flush()
  assert.equal(h.state.target.status,'empty');assert.equal(h.state.open,true)
 }finally{h.client.clear()}
})

test('late scoped replies after account change do not restore entries or choices',async()=>{
 const h=fixture();h.client.open(breakfast,breakfast.meal.dishes[0],plan);await flush()
 h.switchAccount();h.client.clear();h.resolve(0,'breakfast','rice');await flush()
 assert.equal(h.state.open,false);assert.deepEqual(h.state.entries,[])
})

test('actual sheet renders loading, empty, error and ready independently from images',async()=>{
 const source=readFileSync(new URL('../src/components/DishSwapSheet.vue',import.meta.url),'utf8')
 const render=compile(source.match(/<template>([\s\S]*?)<\/template>\s*<style/)[1])
 const show=async status=>renderToString(createSSRApp({render,setup:()=>({state:{open:true,target:{dish:dish('rice'),status,error:'offline',candidates:[]}},dishTitle:d=>d?.name,recipeCover:()=>null})}))
 assert.match(await show('loading'),/正在查找可换菜品/)
 assert.match(await show('empty'),/暂无符合本餐要求/)
 assert.match(await show('error'),/重新加载/)
 assert.doesNotMatch(await show('ready'),/正在查找可换菜品|暂无符合本餐要求|重新加载/)
})


test('visible-meal watcher only prefetches displayed dinner and same-meal click bypasses slow prefetch',async()=>{
 const h=fixture(),value=ref(plan),enabled=ref(true)
 const stop=watchDishSwap({client:h.client,plan:()=>value.value,enabled:()=>enabled.value,mealTypes:()=>['dinner']})
 try{
  await flush();assert.equal(h.requests.length,1);assert.match(h.requests[0].options.path,/meal_type=dinner$/)
  h.client.open(dinner,dinner.meal.dishes[0],plan);await flush()
  assert.equal(h.requests.length,2);assert.match(h.requests[1].options.path,/meal_type=dinner&dish_key=fish/)
  h.resolve(1,'dinner','fish');await flush();assert.equal(h.state.target.status,'ready')
  h.resolve(0,'dinner','fish',0);await flush()
  assert.equal(h.state.target.status,'empty');assert.deepEqual(h.state.target.candidates,[])
 }finally{stop()}
})

test('grid card shows swap button only when eligible candidates exist and hides it for empty, formal or locked meals',async()=>{
 const text=readFileSync(new URL('../src/components/DailyMealPlanCard.vue',import.meta.url),'utf8')
 const script=text.match(/<script setup>([\s\S]*?)<\/script>/)[1].replace(/^import .*$/gm,'')
 const {computed}=await import('vue')
 const render=compile(text.match(/<template>([\s\S]*?)<\/template>\s*<style/)[1])
 async function renderCard(cardPlan,swapEntries=[{mealType:'lunch',dishKey:'d1',candidates:[{candidate_id:'c1'}]}]){
  const props=reactive({plan:cardPlan,dishGrid:true,workspace:false,compact:false,busy:false,swapBusy:false,interactive:true,swapAllowed:true,swapEntries,swapVersion:3,swapDate:day})
  const panel=new Function('computed','watch','defineProps','defineEmits','dishKey','localDate','allTypes',script+';return {canSwap,swapOptions,visibleTypes,names,openDish,openDetail}')(computed,()=>{},()=>props,()=>()=>{},d=>d.dish_key,()=>day,['lunch'])
  const context=()=>({...props,...panel,visibleTypes:panel.visibleTypes.value,dishTitle:d=>d.name,dishKey:d=>d.dish_key,recipeCover:()=>null,localDate:()=>day,$emit:()=>{}})
  return renderToString(createSSRApp({render,setup:context}))
 }
 const makePlan=(sourceKind,dishes,extra={})=>({date:day,version:3,status:'ready',meals:[{meal_type:'lunch',source:{kind:sourceKind,id:'src-1'},meal:{dishes},...(extra.item||{})}],...(extra.plan||{})})
 assert.doesNotMatch(await renderCard(makePlan('reference',[{dish_key:'d1',name:'丝瓜炒蛋',swappable:true}]),[]),/换一换/)
 assert.doesNotMatch(await renderCard(makePlan('reference',[{dish_key:'d1',name:'丝瓜炒蛋',swappable:true}]),[{mealType:'lunch',dishKey:'d1',candidates:[]}]),/换一换/)
 const mixedHtml=await renderCard(
  makePlan('reference',[{dish_key:'d1',name:'玉米胡萝卜炒虾仁',file_id:'f1',recipe_text_source:'original'},{dish_key:'d2',name:'丝瓜炒蛋',file_id:'f2',recipe_text_source:'original'}]),
  [{mealType:'lunch',dishKey:'d1',candidates:[{candidate_id:'c1'}]},{mealType:'lunch',dishKey:'d2',candidates:[]}],
 )
 assert.match(mixedHtml,/替换玉米胡萝卜炒虾仁/)
 assert.doesNotMatch(mixedHtml,/替换丝瓜炒蛋/)
 assert.match(await renderCard(makePlan('reference',[{dish_key:'d1',name:'丝瓜炒蛋',swappable:true}])),/换一换/)
 assert.doesNotMatch(await renderCard(makePlan('reference',[{dish_key:'d1',name:'丝瓜炒蛋',swappable:false}])),/换一换/)
 assert.match(await renderCard(makePlan('selection',[{dish_key:'d1',name:'已换菜',swappable:true}])),/换一换/)
 assert.match(await renderCard(makePlan('reference',[{dish_key:'d1',name:'玉米胡萝卜炒虾仁',file_id:'f1',recipe_text_source:'original'}])),/换一换/)
 assert.match(await renderCard(makePlan('selection',[{dish_key:'d1',name:'替换菜',file_id:'f2',recipe_text_source:'original'}])),/换一换/)
 assert.doesNotMatch(await renderCard(makePlan('selection',[{dish_key:'d1',name:'正式配餐菜'}])),/换一换/)
 assert.doesNotMatch(await renderCard(makePlan('formal',[{dish_key:'d1',name:'正式配餐菜'}])),/换一换/)
 assert.doesNotMatch(await renderCard(makePlan('reference',[{dish_key:'d1',name:'丝瓜炒蛋',swappable:true}],{plan:{roster:{lunch:{execution_locked:true}}}})),/换一换/)
 assert.doesNotMatch(await renderCard(makePlan('reference',[{dish_key:'d1',name:'丝瓜炒蛋',swappable:true}],{plan:{roster:{lunch:{status:'pending'}}}})),/换一换/)
 assert.doesNotMatch(await renderCard(makePlan('reference',[{dish_key:'d1',name:'丝瓜炒蛋',swappable:true}],{item:{purchase_ready:false}})),/换一换/)
 assert.doesNotMatch(await renderCard(makePlan('reference',[{dish_key:'d1',name:'丝瓜炒蛋',swappable:true}],{plan:{needs_regeneration:['lunch']}})),/换一换/)
})

test('newly prioritized meal starts immediately without waiting behind in-flight prefetch and respects backoff timers',async()=>{
 const h=fixture()
 try{
  const first=h.client.prepare(plan,['dinner','breakfast']);await flush()
  assert.equal(h.requests.length,1);assert.match(h.requests[0].options.path,/meal_type=dinner$/)
  const second=h.client.prepare(plan,['breakfast','dinner']);await flush()
  assert.equal(h.requests.length,2);assert.match(h.requests[1].options.path,/meal_type=breakfast$/)
  h.requests[0].reject(Error('temporary error'));await flush()
  // dinner is now on a backoff timer; re-running prepare must not immediately hammer dinner again
  await h.client.prepare(plan,['dinner'])
  assert.equal(h.requests.length,2)
  h.resolve(1,'breakfast','rice');await Promise.all([first,second])
  assert.equal(h.client.candidates(breakfast,breakfast.meal.dishes[0],plan).length,1)
 }finally{h.client.clear()}
})
