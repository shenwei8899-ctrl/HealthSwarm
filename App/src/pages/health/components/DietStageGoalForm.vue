<script setup>
const props = defineProps({selected:{type:Array,default:()=>[]},note:{type:String,default:''},options:{type:Array,default:()=>[]},disabled:Boolean})
const emit = defineEmits(['update:selected','update:note'])
function choose(goal) {
  if (props.disabled) return
  if (props.selected.includes(goal)) emit('update:selected',props.selected.filter(item=>item!==goal))
  else if (props.selected.length<2) emit('update:selected',[...props.selected,goal])
  else uni.showToast({title:'先关注一至两个目标',icon:'none'})
}
</script>
<template>
  <view class="goal-form">
    <view class="form-row">
      <text class="form-label">这段时间，想先做好什么？</text>
      <text class="form-pill" :class="{'is-active': selected.length > 0}">{{selected.length ? ('已选 ' + selected.length + ' / 2') : '选 1—2 项'}}</text>
    </view>
    <view class="goal-options-box">
      <view class="goal-options">
        <button v-for="goal in options" :key="goal" :disabled="disabled" :class="{chosen:selected.includes(goal)}" :aria-pressed="selected.includes(goal)" @click="choose(goal)">
          <text v-if="selected.includes(goal)" class="chip-check">✓</text>
          <text class="chip-text">{{goal}}</text>
        </button>
      </view>
    </view>
    <view class="form-row custom-label">
      <text class="form-label">也可以写下自己的想法</text>
      <text class="form-pill is-soft">选填</text>
    </view>
    <view class="goal-note-box">
      <textarea :value="note" :disabled="disabled" class="goal-note" maxlength="1000" :adjust-position="true" :cursor-spacing="24" placeholder="例如：工作忙时常常顾不上吃早餐，想先把早餐规律起来……" placeholder-class="goal-note-placeholder" @input="emit('update:note',$event.detail.value)"/>
      <text class="goal-note-count">{{(note || '').length}} / 1000</text>
    </view>
  </view>
</template>
<style scoped>
.form-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}
.form-label {
  font-size: 14.5px;
  color: #3a314e;
  font-weight: 600;
  line-height: 1.5;
}
.form-pill {
  flex: none;
  font-size: 11px;
  font-weight: 600;
  color: #754bb8;
  background: #f2ebfc;
  padding: 3px 9px;
  border-radius: 999px;
  line-height: 1.4;
}
.form-pill.is-soft {
  font-weight: 500;
  color: #8b7da0;
  background: #f4f2f8;
}
.goal-options-box {
  margin-top: 12px;
  padding: 13px;
  border-radius: 18px;
  background: #f8f6fc;
  border: 1px solid #efe9f7;
}
.goal-options {
  display: flex;
  flex-wrap: wrap;
  gap: 9px;
}
.goal-options button {
  margin: 0;
  min-height: 38px;
  padding: 8px 14px;
  border: 1px solid #e6def3;
  border-radius: 999px;
  background: #ffffff;
  color: #5a4f70;
  font-size: 13px;
  font-weight: 500;
  line-height: 1.4;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 5px;
  box-shadow: 0 2px 6px rgba(84, 62, 122, 0.04);
}
.goal-options button::after {
  border: 0;
}
.goal-options button.chosen {
  border-color: transparent;
  background: linear-gradient(135deg, #966be3, #7c4fd0);
  color: #ffffff;
  font-weight: 600;
  box-shadow: 0 4px 12px rgba(124, 79, 208, 0.26);
}
.chip-check {
  font-size: 12px;
  font-weight: 700;
  line-height: 1;
}
.chip-text {
  line-height: 1.4;
}
.goal-options button[disabled] {
  opacity: 0.6;
}
.custom-label {
  margin-top: 22px;
}
.goal-note-box {
  margin-top: 11px;
  padding: 13px 14px 10px;
  border-radius: 16px;
  background: #f7f5fc;
  border: 1px solid #ece5f6;
}
.goal-note {
  box-sizing: border-box;
  width: 100%;
  height: 88px;
  padding: 0;
  border: 0;
  background: transparent;
  color: #463c5a;
  font-size: 13.5px;
  line-height: 1.65;
}
.goal-note-placeholder {
  color: #9e91b2;
}
.goal-note[disabled] {
  opacity: 0.65;
}
.goal-note-count {
  display: block;
  text-align: right;
  font-size: 10.5px;
  color: #b0a4c2;
  margin-top: 4px;
  line-height: 1.2;
}
</style>
