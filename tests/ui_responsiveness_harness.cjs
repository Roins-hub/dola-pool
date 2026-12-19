const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const html = fs.readFileSync(process.argv[2], 'utf8');
const source = html.match(/<script>\s*([\s\S]*?)<\/script>/)[1].split('/* 启动：')[0];
const nodes = new Map();
function node(selector) {
  if (!nodes.has(selector)) nodes.set(selector, {style:{display:'none'},hidden:true,disabled:false,textContent:'',innerHTML:'',dataset:{addProxy:'single'},value:''});
  return nodes.get(selector);
}
const requests = [];
const timers = [];
const ctx = vm.createContext({
  console, URL, URLSearchParams, localStorage:{getItem:()=>'',setItem(){}},
  document:{querySelector:node,getElementById:id=>node('#'+id),querySelectorAll:()=>[]},
  setInterval(){},clearInterval(){},setTimeout:fn=>{timers.push(fn);return timers.length;},clearTimeout(){},
  fetch:(path,options)=>new Promise((resolve,reject)=>requests.push({path,options,resolve,reject})),
  alert(){},confirm:()=>true,
});
vm.runInContext(source,ctx);
const execute = code => vm.runInContext(code,ctx);
const reply = (index,data,status=200) => requests[index].resolve({ok:status===200,status,text:async()=>JSON.stringify(data)});

(async()=>{
  // All local-only interactions must render even while the network is unavailable.
  execute(`renderAccounts=()=>{globalThis.renders=(globalThis.renders||0)+1;};
    updateSelButtons=()=>{}; filteredNames=['acc1','acc2'];
    filteredAccounts=[{name:'acc1'},{name:'acc2'}];
    accGo(1);toggleAll(true);clearSel();selPage();setGroupFilter('all');setSearch('accounts','acc');`);
  assert.equal(requests.length,0);
  assert.equal(ctx.renders,6);
  assert.deepEqual(Array.from(execute('[...selAccounts]')),['acc1','acc2']);

  const a=execute('api("/test")'),b=execute('api("/test")');
  assert.strictEqual(a,b);assert.equal(requests.length,1);
  timers.splice(0).forEach(fn=>fn());
  assert.equal(node('#requestStatus').hidden,true);          // 读取不弹「正在处理」
  reply(0,{ok:true});await a;
  assert.equal(node('#requestStatus').hidden,true);
  const again=execute('api("/test")');assert.equal(requests.length,2);
  reply(1,{});await again;

  // Writes are never deduplicated.
  const w1=execute('api("/test",{method:"POST",body:{name:"one"}})');
  const w2=execute('api("/test",{method:"POST",body:{name:"two"}})');
  assert.equal(requests.length,4);
  assert.equal(node('#requestStatus').hidden,true);          // 写操作 400ms 内不弹
  timers.splice(0).forEach(fn=>fn());
  assert.equal(node('#requestStatus').hidden,false);         // 超过 400ms 才提示
  reply(2,{});reply(3,{});await Promise.all([w1,w2]);
  assert.equal(node('#requestStatus').hidden,true);

  execute('loginPlatforms='+process.argv[3]);
  const loading=execute('openAddAccount()');
  assert.equal(node('#dlg').style.display,'flex');
  assert(node('#dlgBox').innerHTML.includes('正在加载代理列表'));
  assert(node('#dlgBox').innerHTML.includes('disabled'));
  node('#f_email').value='still-typing@example.test';
  reply(4,{default_proxy:'http://example.invalid:7890',proxies:[{id:'p1',name:'Proxy one',enabled:true}]});await loading;
  assert(node('#dlg [data-add-proxy]').innerHTML.includes('Proxy one'));
  assert(node('#dlg [data-add-proxy]').innerHTML.includes('默认代理（DOLA_PROXY）'));
  assert(!node('#dlg [data-add-proxy]').innerHTML.includes('example.invalid'));
  assert.equal(node('#f_email').value,'still-typing@example.test');
  assert.equal(node('#dlg .row .btn-p').disabled,false);

  const cancelled=execute('openAddAccount()');
  execute('hide("dlg");showDlg("other dialog");');
  reply(5,{proxies:[]});await cancelled;
  assert.equal(node('#dlgBox').innerHTML,'other dialog');

  const failure=execute('openBatchAdd()');
  requests[6].reject(new Error('offline'));await failure;
  assert.equal(node('#dlg .row .btn-p').disabled,true);
  assert(node('#dlg [data-add-proxy]').innerHTML.includes('重新加载代理'));
  const retry=execute('retryAddProxyChoices()');
  reply(7,{proxies:[]});
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(node('#dlg .row .btn-p').disabled,false);
  assert.equal(node('#requestStatus').hidden,true);

  const dialog=()=>node('#dlgBox').innerHTML;
  node('#f_site').focus=()=>{};
  const opening=execute('openAddAccount()');
  assert.match(dialog(),/Google 登录[\s\S]*Apple 登录[\s\S]*Cookie 导入/);
  assert(!dialog().includes('扫码登录'));
  node('#f_name').value='my_account';
  execute("setAddSite('doubao')");
  reply(8,{proxies:[]});await opening;
  assert(node('#dlg [data-add-proxy]').innerHTML.includes('服务主机直连'));
  assert.match(dialog(),/扫码登录[\s\S]*Cookie 导入/);
  assert(!/Google|Apple|f_pass|f_cookies/.test(dialog()));
  assert.equal(node('#f_name').value,'my_account');
  execute("setAddMode('cookie')");
  assert.match(dialog(),/豆包（Doubao）导出/);
  assert.match(dialog(),/单行 Cookie 请求头/);
  assert.match(dialog(),/sessionid/);
  execute("setAddMode('qr');refresh=()=>{}");
  const start=execute('submitAddAccount()');
  assert.deepStrictEqual(JSON.parse(requests[9].options.body),
    {site:'doubao',login_method:'qr',name:'my_account',proxy_id:null});
  reply(9,{job:'running'});await start;
  assert(dialog().includes('正在读取登录进度'));
  reply(10,{jobs:{my_account:{status:'success',verified:false}}});
  await new Promise(resolve=>setImmediate(resolve));
  assert(node('#loginStage').textContent.includes('尚未验证'));
  execute("setAddSite('dola')");
  assert.match(dialog(),/Google 邮箱/);
  execute('openAddProxy()');
  assert.match(dialog(),/1024Proxy 白名单/);
  const link='https://white.1024proxy.com/white/api?region=Rand&num=1&time=10&format=1&type=txt';
  const defaults=execute('WHITE_DEFAULTS');
  for(const key of ['region','num','time','type'])node('#white_'+key).value=defaults[key];
  node('#f_ppreset').value='1024proxy';
  node('#f_pprotocol').value='http';
  node('#white_interval').value='60';
  node('#whiteProxy').querySelectorAll=()=>[];
  execute('onProxyPresetChange()');
  assert.equal(node('#white_link').textContent,link);
  assert.equal(node('#customProxy').hidden,true);
  assert.equal(execute(`whitePresetParams("${link}&token=extra")`),null);
  assert.equal(execute(`whitePresetParams("${link.replace('time=10','time=121')}")`),null);
  assert.equal(execute(`whitePresetParams("${link.replace('num=1','num=0')}")`),null);
  assert.equal(requests.length,11);
  execute('loadProxies=()=>{}');
  const saving=execute("submitProxy('')");
  assert.deepStrictEqual(JSON.parse(requests[11].options.body),{
    name:'1024Proxy',protocol:'http',remark:'',mode:'extract',extract_url:link,extract_interval:60,
  });
  reply(11,{});await saving;
  node('#white_type').value='json';
  node('#white_time').value='30';
  const edited=execute('whitePresetParams(whitePresetUrl())');
  assert.equal(edited.type,'json');
  assert.equal(edited.time,'30');
  assert.match(dialog(),/快代理 · 私密代理/);
  node('#f_ppreset').value='kdl';
  node('#kdl_sign').value='token';
  execute('onProxyPresetChange()');
  assert.equal(node('#whiteProxy').hidden,true);
  assert.equal(node('#kdlProxy').hidden,false);
  assert.equal(node('#f_pname').value,'快代理');
  node('#kdl_secret').value='old-token';
  node('#kdl_sign').value='hmacsha1';
  execute('updateKdlAuth()');
  assert.equal(node('#kdl_secret').value,'');
  assert.equal(node('#kdl_secret').required,true);
  node('#kdl_id').value='test-order';
  node('#kdl_secret').value='test-key';
  node('#kdl_num').value='2';
  node('#kdl_interval').value='60';
  node('#kdl_format').value='json';
  node('#kdl_carrier').value='0';
  node('#kdl_auth').value='account';
  node('#kdlProxy').querySelectorAll=()=>[];
  const kdlSaving=execute("submitProxy('')");
  assert.equal(requests[12].options.method,'GET');
  reply(12,{kdl_supported:true});
  await new Promise(resolve=>setImmediate(resolve));
  const kdlBody=JSON.parse(requests[13].options.body);
  assert.equal(kdlBody.kdl.sign_type,'hmacsha1');
  assert.equal(kdlBody.kdl.f_auth,true);
  assert.equal(kdlBody.kdl.num,2);
  assert.equal(kdlBody.extract_url,undefined);
  reply(13,{});await kdlSaving;
  const oldServer=execute("submitProxy('')");
  reply(14,{proxies:[]});await oldServer;
  assert.equal(requests.length,15);
  execute(`loginPlatforms.doubao.methods.qr.unavailable='未检测到图形桌面';
    addSite='doubao';addMode='qr';renderAddAccountForm();`);
  assert(dialog().includes('未检测到图形桌面'));
  assert(!dialog().includes('submitAddAccount()'));
  await execute('submitAddAccount()');
  assert.equal(requests.length,15);
  execute("loginProgressName='sample'");
  const cancelling=execute('cancelLogin()');
  reply(15,{ok:true});
  await cancelling;
  assert.equal(node('#dlg').style.display,'none');
  assert.equal(execute('loginProgressName'),'');
  // 面板直接展示并刷新豆包扫码二维码，且拒绝非 PNG data URL。
  execute("openLoginProgress('qr_acc','扫码登录')");
  const qrPng='data:image/png;base64,iVBORw0KGgo=';
  reply(16,{jobs:{qr_acc:{status:'running',method:'qr',phase:'waiting_user',cancellable:true,
    stage:'请用豆包或飞书 App 扫描下方二维码并确认登录',qr_image:qrPng}}});
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(node('#loginQrBox').hidden,false);
  assert.equal(node('#loginQrImg').src,qrPng);
  const refreshing=execute('refreshLoginQr()');
  assert.equal(requests[17].path,'/api/admin/jobs/qr_acc/login-refresh');
  reply(17,{ok:true});
  await refreshing;
  reply(18,{jobs:{qr_acc:{status:'running',method:'qr',phase:'waiting_user',cancellable:true,
    stage:'等待扫码',qr_image:'javascript:alert(1)'}}});
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(node('#loginQrBox').hidden,true);
  assert.equal(node('#loginQrImg').src,'');
  execute("openLoginProgress('google_acc','Google 登录')");
  reply(19,{jobs:{google_acc:{status:'running',method:'google',site:'dola',phase:'waiting_user',
    cancellable:true,challenge:{kind:'age',id:'age1',expires_at:Date.now()/1000+180}}}});
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(node('#loginAgeBox').hidden,false);
  assert.equal(node('#loginContinue').hidden,true);
  await execute('submitLoginAnswer()');
  assert.equal(requests.length,20);
  const confirmation=execute('submitLoginAnswer(true)');
  await execute('submitLoginAnswer(true)');
  assert.equal(requests.length,21);
  assert.deepEqual(JSON.parse(requests[20].options.body),{challenge_id:'age1',age_confirmed:true});
  reply(20,{ok:true});
  await confirmation;
  assert.equal(node('#loginAgeBox').hidden,true);
  // 固定视口和触发器位置，验证长列表不再因为内容变高向上翻。
  ctx.window={visualViewport:{width:390,height:682,offsetLeft:0,offsetTop:0}};
  ctx.innerHeight=682;
  const anchor={getBoundingClientRect:()=>({left:28,right:362,width:334,top:327,bottom:361}),setAttribute(){}};
  const list={id:'selPickList',style:{},dataset:{},hidden:true,offsetHeight:1500};
  const place=execute('placePicker');
  place(list,anchor);
  assert.equal(list.dataset.side,'down');
  assert.equal(list.style.top,'366px');
  assert.equal(list.style.width,'334px');
  assert.equal(list.style.maxHeight,'266px');
  ctx.window.visualViewport.height=510;
  place(list,anchor);
  assert.equal(list.dataset.side,'down');
  assert(parseInt(list.style.maxHeight)<=134);
  ctx.window.visualViewport.height=410;
  ctx.innerHeight=410;
  place(list,anchor);
  assert.equal(list.dataset.side,'up');
  assert.equal(list.style.bottom,'88px');
  assert.equal(list.style.top,'auto');
  console.log('local controls, pending GET deduplication, immediate dialogs, input preservation, stale response and retry: passed');
})().catch(e=>{console.error(e);process.exit(1)});
