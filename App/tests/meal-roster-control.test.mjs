import test from 'node:test'
import assert from 'node:assert/strict'
import {readFileSync} from 'node:fs'
import {ref,computed,reactive,watch} from 'vue'
import {planningProfileIssues,profileCompletionUrl} from '../src/services/planning-profile-issues.js'
function fixture(send=async()=>({data:{}})){
 const source=readFileSync(new URL('../src/components/MealRosterControl.vue',import.meta.url),'utf8').split('<script setup>')[1].split('</script>')[0].replace(/^import .*$/gm,'')
 const calls=[],events=[];let owner='account'
 const props=reactive({familyId:'f',members:[{id:'a',name:'我'},{id:'b',name:'李女士'}],plan:{date:'2026-11-24',version:3,roster:{breakfast:{execution_locked:true}},meals:['breakfast','lunch','dinner'].map(meal_type=>({meal_type,members:[{id:'a',name:'我'}]}))}})
 const deps={ref,computed,watch,planningProfileIssues,profileCompletionUrl,defineProps:()=>props,defineEmits:()=> (...args)=>events.push(args),request:async data=>{calls.push(data);return send(data)},storageContext:()=>owner,newHealthRequestId:()=> 'request'}
 const view=new Function('deps',`const {${Object.keys(deps)}}=deps;${source};return {open,choose,toggle,confirm,opened,selected,targets,summary,error,saving,profileProblems}`)(deps)
 return {view,props,calls,events,setOwner:v=>owner=v}
}
test('incomplete selected member shows precise fields and cannot queue roster generation',async()=>{
 const h=fixture();h.props.members[1].planningIssues=[{field:'height_cm',label:'身高',message:'请填写身高',reason:'missing',section:'basic'}];h.props.members[1].planningCanEdit=true
 h.view.open();h.view.toggle('b')
 assert.equal(h.view.profileProblems.value[0].name,'李女士')
 assert.equal(h.view.profileProblems.value[0].fields[0].label,'身高')
 await h.view.confirm();assert.equal(h.calls.length,0)
 h.props.members[1].planningIssues=[]
 await h.view.confirm();assert.equal(h.calls.length,1)
})
test('server profile validation cannot be bypassed by a stale complete member projection',async()=>{
 const h=fixture(async()=>{throw Object.assign(new Error('请补齐李女士的资料'),{businessCode:'profile_incomplete',profileIssues:[{member_id:'b',name:'李女士',version:2,can_edit:false,fields:[{field:'height_cm',label:'身高',message:'请填写身高'}]}]})})
 h.props.members[1].planningIssues=[];h.props.members[1].version=2
 h.view.open();h.view.toggle('b');await h.view.confirm()
 assert.equal(h.view.profileProblems.value.length,1)
 assert.equal(h.events.length,0)
 await h.view.confirm();assert.equal(h.calls.length,1)
})
test('switching accounts after a profile error removes old member names and field lists',async()=>{
 const h=fixture(async()=>{throw Object.assign(new Error('合成旧账号成员：身高'),{businessCode:'profile_incomplete',profileIssues:[{member_id:'b',name:'合成旧账号成员',can_edit:true,fields:[{field:'height_cm',label:'身高'}]}]})})
 h.view.open();h.view.toggle('b');await h.view.confirm()
 assert.match(h.view.error.value,/旧账号/)
 h.setOwner('other');h.props.familyId='new-family';h.props.plan={...h.props.plan,version:9}
 assert.equal(h.view.error.value,'');assert.equal(h.view.opened.value,false)
 assert.deepEqual(h.view.profileProblems.value,[]);assert.deepEqual(h.view.selected.value,[])
})
test('top-level roster selects all uneaten meals and submits the newly selected relative',async()=>{
 const h=fixture();h.view.open();h.view.toggle('b');await h.view.confirm()
 assert.deepEqual(h.calls[0].data,{client_request_id:'request',version:3,meal_types:['lunch','dinner'],member_ids:['a','b'],consumed:false})
 assert.deepEqual(h.events,[['close'],['updated']]);assert.equal(h.view.opened.value,false)
})
test('single meal adjustment only updates members and keeps consumption unchanged',async()=>{
 const h=fixture();h.view.open();h.view.choose('lunch');h.view.toggle('b');await h.view.confirm()
 assert.deepEqual(h.calls[0].data.meal_types,['lunch']);assert.equal(h.calls[0].data.consumed,false);assert.deepEqual(h.calls[0].data.member_ids,['a','b'])
})
test('failed save remains open with a visible error and does not emit success',async()=>{
 const h=fixture(async()=>{throw Error('版本已变化')});h.view.open();await h.view.confirm()
 assert.equal(h.view.opened.value,true);assert.equal(h.view.error.value,'版本已变化');assert.deepEqual(h.events,[])
})
test('late response from a previous account never updates the new account',async()=>{
 let resolve;const h=fixture(()=>new Promise(r=>resolve=r));h.view.open();const pending=h.view.confirm();h.setOwner('other');resolve({data:{}});await pending;assert.deepEqual(h.events,[])
})

test('all-day changes exclude missing meals',async()=>{
 const h=fixture();h.props.plan.meals=h.props.plan.meals.filter(m=>m.meal_type==='lunch');h.view.open();await h.view.confirm();assert.deepEqual(h.calls[0].data.meal_types,['lunch'])
})


test('legacy consumed marker alone never locks a meal',()=>{
 const h=fixture();h.props.plan.roster={breakfast:{consumed_at:'legacy'}};h.view.open()
 assert.deepEqual(h.view.targets.value,['breakfast','lunch','dinner'])
})
test('removed household members cannot be counted or submitted',async()=>{
 const h=fixture();h.props.plan.meals.forEach(m=>m.members.push({id:'removed',name:'已移出'}));h.view.open();await h.view.confirm()
 assert.deepEqual(h.calls[0].data.member_ids,['a'])
})
test('external entry only asks the stable owner to open the panel',()=>{
 const h=fixture();h.props.entryOnly=true;h.view.open()
 assert.equal(h.view.opened.value,false);assert.deepEqual(h.events,[['open']])
})

test('a changed plan cannot silently submit an old selection at its new version',async()=>{
 const h=fixture();h.view.open();h.props.plan.version=4;await h.view.confirm()
 assert.equal(h.calls[0].data.version,3)
})
