'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const source = fs.readFileSync(path.join(__dirname, '../extension/native_bridge.js'), 'utf8');
const inspect = fs.readFileSync(path.join(__dirname, '../tools/ustc_cas/form.js'), 'utf8');
const PASSWORD = 'FAKE-CAS-SENTINEL-Only-2026';
const SERVICE = 'https://cwzh.ustc.edu.cn/WFManager/home2.jsp';
const entry = target => 'https://id.ustc.edu.cn/cas/login?service=' + encodeURIComponent(target);

function fixture(options={}) {
  const events=[], replies=[], logs=[];
  let clicks=0, challenge=!!options.challenge, handler;
  const location={href:options.url || entry(SERVICE)};
  const original = {action:options.action || location.href};
  class Input {
    constructor(label, value='') {
      this.label=label; this._value=value; this.form=original;
      this.id=label; this.name=label; this.placeholder=''; this.hidden=false;
    }
    get value(){return this._value;}
    set value(value){this._value=value;}
    getClientRects(){return this.hidden ? [] : [1];}
    dispatchEvent(event){
      events.push(this.label + ':' + event.type);
      assert(event.bubbles && event.composed);
      if (event.type !== 'change') return;
      if(this===user){
        if(options.changeUsername) user.value='OTHER';
        if(options.newChallenge) challenge=true;
        if(options.changeUrl) location.href=options.changeUrl;
        if(options.replacePassword) currentPassword=new Input('password');
      }
      if(this===password){
        if(options.changePassword) password.value='different';
        if(options.changeUsernameAfterPassword) user.value='OTHER';
        if(options.challengeAfterPassword) challenge=true;
        if(options.enableButton) setTimeout(()=>{button.disabled=false;},1);
      }
    }
  }
  const user = new Input('nameInput',options.currentUser || ''), password = new Input('password');
  let currentPassword=password;
  if(options.hidePassword) password.hidden=true;
  const captcha = new Input('verification');
  const button={form:original,disabled:!!options.enableButton,getClientRects:()=>[1],click(){
    clicks++;
    if(options.throwOnClick) throw Error(PASSWORD);
  }};
  const document={
    getElementById:id=>id==='nameInput'?user:id==='submitBtn'?button:null,
    querySelectorAll:selector=>{
      if(selector==='input') return challenge?[user,currentPassword,captcha]:[user,currentPassword];
      if(selector==='input[type=password]') return options.duplicate?[currentPassword,new Input('password')]:[currentPassword];
      if(selector.includes('role=alert')) return options.error?[{getClientRects:()=>[1],textContent:PASSWORD}]:[];
      if(selector.includes('dialog')) return options.modal?[{getClientRects:()=>[1],contains:()=>false}]:[];
      return [];
    },
    createElement(){throw Error('The login adapter must use the school’s existing controls');},
  };
  const event=()=>({addListener(){}});
  const port={onMessage:{addListener(fn){handler=fn;}},onDisconnect:event(),postMessage(value){replies.push(value);}};
  const chrome={runtime:{id:'fixture',onStartup:event(),onInstalled:event(),connectNative:()=>port},
    alarms:{onAlarm:event(),create(){}},tabs:{get:async()=>({id:12,url:location.href,windowId:99})},
    scripting:{executeScript:async request=>[{result:await request.func(...request.args)}]}};
  const ctx=vm.createContext({chrome,URL,Event,HTMLInputElement:Input,document,location,
    crypto:require('node:crypto').webcrypto,TextEncoder,Date,setTimeout,clearTimeout,console:{warn(...values){logs.push(values);}}});
  vm.runInContext(source,ctx);
  return {events,logs, get clicks(){return clicks;},user,password,
    read:(scope='finance')=>vm.runInContext('('+inspect+')('+JSON.stringify(scope)+')',ctx),
    auto:async expr=>JSON.parse(await vm.runInContext(expr,ctx)),
    run:async()=>{
      const args={tab_id:'12',expected_username:'TESTER',username:'TESTER',password:PASSWORD};
      if(options.windowId!==undefined) args.expected_window_id=String(options.windowId);
      handler({schema:'ustc-native-edge-v1',id:'a'.repeat(32),operation:'cas-login',
               expires_at:Date.now()/1000+10,arguments:args});
      await vm.runInContext('queue',ctx);
      return replies.at(-1);
    }};
}

(async()=>{
  const good=fixture({enableButton:true});
  assert.equal(good.read().controls_ready,true);
  assert.equal(good.read().login_enabled,false);
  assert.equal(good.read().password_ready,false);
  const result=await good.run();
  assert.equal(result.result.state,'login_submitted');
  assert.equal(good.clicks,1);
  assert.deepEqual(good.events,['nameInput:input','nameInput:change','password:input','password:change']);
  assert.equal(good.user.value,'TESTER');assert.equal(good.password.value,PASSWORD);
  await good.run();assert.equal(good.clicks,1);
  assert(!JSON.stringify([result,good.read(),good.logs]).includes(PASSWORD));
  assert.equal(good.read().login_verified,false);
  for(const options of [{challenge:true},{error:true},{modal:true},{currentUser:'OTHER'},{duplicate:true},{hidePassword:true},
    {action:'https://elsewhere.invalid/login'},{windowId:100},{url:entry('https://elsewhere.invalid/')},
    {url:entry('https://cwzh.ustc.edu.cn/unrelated')},{url:entry('https://other@cwzh.ustc.edu.cn/WFManager/home2.jsp')},
    {url:entry(SERVICE)+'&service='+encodeURIComponent(SERVICE)}]){
    const f=fixture(options);const r=await f.run();
    assert.equal(f.events.length,0);assert.equal(f.clicks,0);assert(!JSON.stringify(r).includes(PASSWORD));
  }
  for(const options of [{changeUsername:true},{changePassword:true},{newChallenge:true},{replacePassword:true},
    {changeUrl:entry('https://cwzh.ustc.edu.cn/unrelated')},{changeUsernameAfterPassword:true},{challengeAfterPassword:true}]){
    const f=fixture(options);const r=await f.run();assert.equal(r.result.login_submitted,false);assert.equal(f.clicks,0);
    if(options.newChallenge||options.replacePassword) assert.equal(f.password.value,'');
  }
  const session=fixture({url:'https://id.ustc.edu.cn/cas/login;jsessionid=private?service='+encodeURIComponent(SERVICE+';jsessionid=private')});
  assert.equal((await session.run()).result.state,'login_submitted');
  assert(!JSON.stringify(session.read()).includes('private'));
  const owner=fixture({url:entry('https://unregistered.invalid/callback')});
  assert.equal(owner.read('owner').service_verified,false);assert.equal(owner.read().state,'wrong_login_service');
  const throwing=fixture({throwOnClick:true});const thrown=await throwing.run();
  assert.equal(thrown.ok,false);assert(!JSON.stringify([thrown,throwing.logs]).includes(PASSWORD));
  await throwing.run();assert.equal(throwing.clicks,1);
  if(process.env.CAS_AUTOFILL_SOURCE){
    const expr=process.env.CAS_AUTOFILL_SOURCE;
    assert(!expr.includes('TESTER')&&!expr.includes(PASSWORD));
    const f=fixture({currentUser:'TESTER'});f.password.value=PASSWORD;
    assert.equal((await f.auto(expr)).state,'login_submitted');
    assert.equal((await f.auto(expr)).state,'login_submitted');assert.equal(f.clicks,1);
    for(const o of [{currentUser:'OTHER'},{currentUser:'TESTER',challenge:true},{currentUser:'TESTER',error:true}]){
      const blocked=fixture(o);blocked.password.value=PASSWORD;
      assert.equal((await blocked.auto(expr)).login_submitted,false);assert.equal(blocked.clicks,0);
    }
  }
  console.log('CAS: trusted controls, input/change events, one school button, challenge handoff and redacted receipts passed');
})().catch(error=>{console.error(error);process.exitCode=1;});
