'use strict';
const assert=require('node:assert/strict');
const {addStaircaseLight,ON_SECONDS}=require('./staircase-light');
const On='on';
class Lightbulb{
  constructor(name,subtype){this.subtype=subtype;this.values={};this.handlers={};this.getters={};this.optional=[];}
  setCharacteristic(key,value){this.values[key]=value;return this;}
  updateCharacteristic(key,value){this.values[key]=value;return this;}
  testCharacteristic(){return false;}
  addOptionalCharacteristic(key){this.optional.push(key);}
  getCharacteristic(key){const char={onGet:fn=>{this.getters[key]=fn;return char;},onSet:fn=>{this.handlers[key]=fn;return char;}};return char;}
}
const accessory={addService:(Type,name,subtype)=>new Type(name,subtype)};
const api={hap:{Service:{Lightbulb},Characteristic:{On,Name:'name',ConfiguredName:'configured'}}};
const log={info(){},warn(){},error(){}};
const timers=[];const setTimer=(fn,ms)=>{const t={fn,ms};timers.push(t);return t;};
const flush=()=>new Promise(r=>setImmediate(r));
let answer,calls=0,release;
const ipc=(_s,command,payload,timeout)=>{calls++;assert.equal(command,'staircase_light');assert.deepEqual(payload,{});assert.equal(timeout,30000);
  return new Promise(r=>{release=()=>r(answer);});};
(async()=>{
  const service=addStaircaseLight(api,accessory,{name:'Luce scale',address:'20'},'/tmp/sock',log,{ipc,setTimer});
  assert.equal(service.values.name,'Luce scale','name set');
  assert.equal(service.values[On],false,'starts off');
  const read=()=>service.getters[On]();
  const set=service.handlers[On];
  assert.equal(read(),false,'onGet starts off');
  // A press sends one command; a second press while pending is ignored.
  set(true);set(true);
  assert.equal(calls,1,'only one command in flight');
  answer={ok:true,state:'confirmed'};release();await flush();
  assert.equal(service.values[On],true,'on after confirmation');
  assert.equal(read(),true,'onGet reflects on');
  // Momentary: it returns to off on its own timer.
  const t=timers.pop();assert.equal(t.ms,ON_SECONDS*1000);
  t.fn();
  assert.equal(service.values[On],false,'back to off after timer');
  assert.equal(read(),false,'onGet off after timer');
  // A failed command leaves the tile off and does not throw.
  set(true);
  answer={ok:false,error:'sip_unavailable'};release();await flush();
  assert.equal(service.values[On],false,'off when the command fails');
  // Turning the tile off sends nothing (only one command exists).
  const before=calls;
  set(false);
  assert.equal(calls,before,'turning off sends no command');
  console.log('STAIRCASE_LIGHT_OK (mock IPC only)');
})().catch(err=>{console.error(err);process.exitCode=1;});
