import asyncio
import re
import shutil
import subprocess
from pathlib import Path

import pytest


def test_add_failure_is_historical_only_after_new_successful_verification():
    node=shutil.which('node')
    if not node: pytest.skip('node required')
    html=(Path(__file__).resolve().parents[1]/'web/index.html').read_text(encoding='utf8')
    start=html.index('function statusBadge(a)')
    end=html.index('function table(heads,rows)',start)
    code=html[start:end]
    script=r"""
const assert=require('assert'),pendingVerifications=new Map();
const esc=s=>String(s).replaceAll('<','&lt;'),noTr=esc;
""" + code + r"""
const job={kind:'add',status:'failed',finished_at:100,error:'<old error>'};
const a={name:'acc25',busy:false,login_ok:1,login_checked_at:200};
assert(!accountRunBadge(a,job).includes('加号失败'));
assert(accountJobNote(a,job).includes('之后验证已通过'));
assert(accountJobNote(a,job).includes('&lt;old error>'));
assert(accountRunBadge({...a,login_checked_at:99},job).includes('加号失败'));
assert(accountRunBadge({...a,login_ok:0},job).includes('加号失败'));
assert(accountRunBadge(a,{...job,finished_at:undefined}).includes('加号失败'));
assert(accountRunBadge(a,{...job,status:'running'}).includes('加号中'));
assert(accountRunBadge({...a,busy:true,operation:'verifying'},job).includes('验证中'));
assert(!accountRunBadge({...a,busy:true,operation:'verifying'},job).includes('加号失败'));
pendingVerifications.set('acc25',Date.now());
assert(accountRunBadge(a,job).includes('验证中'));
"""
    subprocess.run([node],input=script,text=True,encoding='utf8',capture_output=True,check=True,timeout=15)


def test_doubao_work_account_is_labeled_and_test_dialog_defaults_to_work_mode():
    node=shutil.which('node')
    if not node: pytest.skip('node required')
    html=(Path(__file__).resolve().parents[1]/'web/index.html').read_text(encoding='utf8')
    badge=html[html.index('function srcBadge(x)'):html.index('/** 同一个邮箱加了两遍')]
    start=html.index('function openTestGen(name)')
    end=html.index('function syncTestGenDurations()',start)
    code=html[start:end]
    script=r"""
const assert=require('assert');
const allAccounts=[{name:'acc153',site:'doubao',doubao_account_type:'work'}];
let rendered='';
let testGenPollTimer=null;
const noTr=x=>x;
function stopTestGenPoll(){testGenPollTimer=null;}
function showDlg(x){rendered=x;}
""" + badge + code + r"""
assert(srcBadge(allAccounts[0]).includes('工作号 · 仅工作模式'));
openTestGen('acc153');
assert(rendered.includes('value="doubao-seedance-2.0-fast" selected'));
assert(!rendered.includes('value="auto"'));
assert(!rendered.includes('value="chat"'));
assert(rendered.includes('value="work" selected'));
assert(rendered.includes('执行方式'));
assert(rendered.includes('本次任务的视频条数'));
assert(rendered.includes('<option value="15" selected>15</option>'));
allAccounts.push({name:'acc154',site:'doubao',doubao_account_type:'personal'});
openTestGen('acc154');
assert(rendered.includes('value="doubao-seedance-2.0-mini" selected'));
assert(rendered.includes('value="auto" selected')&&rendered.includes('value="chat"')&&rendered.includes('value="work"'));
assert(!rendered.includes('本次任务的视频条数'));
assert(!rendered.includes('id="tg_count"'));
allAccounts.push({name:'acc155',site:'doubao',doubao_account_type:''});
openTestGen('acc155');
assert(rendered.includes('value="auto" selected')&&rendered.includes('value="chat"'));
assert(!rendered.includes('本次任务的视频条数'));
"""
    subprocess.run([node],input=script,text=True,encoding='utf8',capture_output=True,check=True,timeout=15)


def test_personal_doubao_submission_defaults_to_auto_and_one_video():
    node=shutil.which('node')
    if not node: pytest.skip('node required')
    html=(Path(__file__).resolve().parents[1]/'web/index.html').read_text(encoding='utf8')
    start=html.index('const TEST_GEN_DURATIONS=')
    end=html.index('async function pollTestGen(taskId,name)',start)
    code=html[start:end]
    script=r"""
const assert=require('assert'),calls=[];
const allAccounts=[{name:'acc154',site:'doubao',doubao_account_type:'personal'}];
const fields={
  '#tg_prompt':{value:'湖面白鹭'},
  '#tg_model':{value:'doubao-seedance-2.0-mini'},
  '#tg_duration':{value:'5',innerHTML:''},
  '#tg_ratio':{value:'16:9'},
  '#tg_hint':{innerHTML:''},
  '#tg_btn':{disabled:false},
  '#tg_status':{textContent:'',style:{}}
};
const q=selector=>fields[selector]||null;
const api=async(_path,options)=>{calls.push(options.body);return {task_id:'test_task'}};
const pollTestGen=()=>{};
"""+code+r"""
(async()=>{
  syncTestGenDurations();
  assert(fields['#tg_duration'].innerHTML.includes('value="5"'));
  await submitTestGen('acc154');
  assert.equal(calls.length,1);
  assert.equal(calls[0].execution_mode,'auto');
  assert.equal(calls[0].video_count,1);
})().catch(error=>{console.error(error);process.exit(1)});
"""
    result=subprocess.run([node],input=script,text=True,encoding='utf8',capture_output=True,timeout=15)
    assert result.returncode==0,result.stderr


def test_dola_test_generation_cloak_is_explicit_chat_only_and_opt_in():
    node=shutil.which('node')
    if not node: pytest.skip('node required')
    html=(Path(__file__).resolve().parents[1]/'web/index.html').read_text(encoding='utf8')
    start=html.index('const TEST_GEN_DURATIONS=')
    end=html.index('async function pollTestGen(taskId,name)',start)
    code=html[start:end]
    script=r"""
const assert=require('assert'),calls=[];
const allAccounts=[{name:'acc147',site:'dola'}];
const workOption={disabled:false};
const fields={
  '#tg_prompt':{value:'湖面白鹭'},
  '#tg_model':{value:'seedance-2.5'},
  '#tg_mode':{value:'auto',querySelector:()=>workOption},
  '#tg_duration':{value:'5',innerHTML:''},
  '#tg_ratio':{value:'16:9'},
  '#tg_count':{value:'1'},
  '#tg_hint':{innerHTML:''},
  '#tg_cloak':{checked:false,disabled:false},
  '#tg_cloak_hint':{textContent:''},
  '#tg_btn':{disabled:false},
  '#tg_status':{textContent:'',style:{}}
};
const q=selector=>fields[selector]||null;
const api=async(_path,options)=>{calls.push(options.body);return {task_id:'test_task'}};
const pollTestGen=()=>{};
"""+code+r"""
(async()=>{
  const ck=fields['#tg_cloak'],mode=fields['#tg_mode'];
  syncTestGenDurations();
  await submitTestGen('acc147');
  assert.equal(calls.length,1);
  assert.equal(calls[0].execution_mode,'auto');
  assert(!('browser_runtime' in calls[0]));
  ck.checked=true;
  syncTestGenDurations();
  assert.equal(mode.value,'chat');
  assert(ck.checked&&!ck.disabled);
  assert(fields['#tg_cloak_hint'].textContent.includes('CloakBrowser'));
  fields['#tg_btn'].disabled=false;
  await submitTestGen('acc147');
  assert.equal(calls[1].browser_runtime,'cloak');
  assert.equal(calls[1].execution_mode,'chat');
  assert.equal(calls[1].force,false);
  fields['#tg_model'].value='seedance-2.0-fast';
  mode.value='work';
  ck.checked=true;
  syncTestGenDurations();
  assert(!ck.checked&&ck.disabled);
  fields['#tg_btn'].disabled=false;
  await submitTestGen('acc147');
  assert.equal(calls[2].execution_mode,'work');
  assert(!('browser_runtime' in calls[2]));
  fields['#tg_model'].value='seedance-2.5';
  mode.value='chat';
  fields['#tg_duration'].value='30';
  ck.disabled=false;ck.checked=true;
  syncTestGenCloak();
  assert(!ck.checked&&ck.disabled);
})().catch(error=>{console.error(error);process.exit(1)});
"""
    result=subprocess.run([node],input=script,text=True,encoding='utf8',capture_output=True,timeout=15)
    assert result.returncode==0,result.stderr


def test_work_only_doubao_submission_cannot_fall_back_to_auto():
    node=shutil.which('node')
    if not node: pytest.skip('node required')
    html=(Path(__file__).resolve().parents[1]/'web/index.html').read_text(encoding='utf8')
    start=html.index('const TEST_GEN_DURATIONS=')
    end=html.index('async function pollTestGen(taskId,name)',start)
    code=html[start:end]
    script=r"""
const assert=require('assert'),calls=[];
const allAccounts=[{name:'acc153',site:'doubao',doubao_account_type:'work'}];
const fields={
  '#tg_prompt':{value:'湖面白鹭'},
  '#tg_model':{value:'doubao-seedance-2.0-fast'},
  '#tg_duration':{value:'15',innerHTML:''},
  '#tg_ratio':{value:'16:9'},
  '#tg_mode':{value:'auto'},
  '#tg_count':{value:'1'},
  '#tg_hint':{innerHTML:''},
  '#tg_btn':{disabled:false},
  '#tg_status':{textContent:'',style:{}}
};
const q=selector=>fields[selector]||null;
const api=async(_path,options)=>{calls.push(options.body);return {task_id:'test_task'}};
const pollTestGen=()=>{};
"""+code+r"""
(async()=>{
  await submitTestGen('acc153');
  assert.equal(calls.length,1);
  assert.equal(calls[0].execution_mode,'work');
  assert.equal(calls[0].video_count,1);
})().catch(error=>{console.error(error);process.exit(1)});
"""
    result=subprocess.run([node],input=script,text=True,encoding='utf8',capture_output=True,timeout=15)
    assert result.returncode==0,result.stderr


def test_work_mode_option_only_disables_dola_25():
    node=shutil.which('node')
    if not node: pytest.skip('node required')
    html=(Path(__file__).resolve().parents[1]/'web/index.html').read_text(encoding='utf8')
    start=html.index('const TEST_GEN_DURATIONS=')
    end=html.index('function syncTestGenCount()',start)
    code=html[start:end]
    script=r"""
const assert=require('assert');
const model={value:'doubao-seedance-2.5'};
const option={disabled:false};
const mode={value:'work',querySelector:()=>option};
const duration={value:'15',innerHTML:''},hint={innerHTML:''};
const q=s=>s==='#tg_model'?model:s==='#tg_mode'?mode:s==='#tg_duration'?duration:hint;
function syncTestGenCount(){}
"""+code+r"""
syncTestGenDurations();
assert(mode.value==='work'&&!option.disabled);
model.value='seedance-2.5';
mode.value='work';
syncTestGenDurations();
assert(mode.value==='auto'&&option.disabled);
"""
    subprocess.run([node],input=script,text=True,encoding='utf8',capture_output=True,check=True,timeout=15)


def test_video_preview_falls_back_to_same_origin_relay():
    node=shutil.which('node')
    if not node: pytest.skip('node required')
    html=(Path(__file__).resolve().parents[1]/'web/index.html').read_text(encoding='utf8')
    start=html.index('function videoRelayUrl(url)')
    end=html.index('/* ---- 视频管理 ---- */',start)
    code=html[start:end]
    script=r"""
const assert=require('assert');
const location={origin:'https://pool.example'};
const video={dataset:{},currentSrc:'',src:'',load(){}};
const q=()=>video;
const show=()=>{},hide=()=>{};
"""+code+r"""
assert(videoRelayUrl('https://pool.example/v/task.mp4')==='https://pool.example/v/task.mp4?relay=1');
assert(videoRelayUrl('https://pool.example/videos/local.mp4')==='');
assert(videoRelayUrl('https://cdn.example/video.mp4')==='');
playVideo('https://pool.example/v/task.mp4');
assert(video.src==='https://pool.example/v/task.mp4');
video.onerror();
assert(video.src==='https://pool.example/v/task.mp4?relay=1');
assert(video.dataset.relayFallback==='1');
"""
    subprocess.run([node],input=script,text=True,encoding='utf8',capture_output=True,check=True,timeout=15)


def test_link_only_preview_uses_short_lived_stream_capability():
    node=shutil.which('node')
    if not node: pytest.skip('node required')
    html=(Path(__file__).resolve().parents[1]/'web/index.html').read_text(encoding='utf8')
    start=html.index('async function playLinkOnlyTask(id,btn)')
    end=html.index('function videoRelayUrl(url)',start)
    code=html[start:end]
    assert "playLinkOnlyTask(\\''+esc(t.id)+'\\',this)" in html
    assert "playLinkOnlyTask(\\''+esc(v.id)+'\\',this)" in html
    script=r"""
const assert=require('assert');
let answer={playback_url:'/preview/abc_DEF-123.mp4?relay=1'};
const calls=[],played=[],alerts=[];
const api=async(url,options)=>{calls.push([url,options]);return answer;};
const playVideo=(url,noRelay)=>played.push([url,noRelay]);
const alert=message=>alerts.push(String(message));
const dialogText=(strings,...values)=>strings.reduce((out,s,i)=>out+s+(i<values.length?values[i]:''),'');
"""+code+r"""
(async()=>{
  const btn={disabled:false,textContent:'预览'};
  await playLinkOnlyTask('task/1',btn);
  assert.deepStrictEqual(calls,[['/api/admin/tasks/task%2F1/playback-token',{method:'POST'}]]);
  assert.deepStrictEqual(played,[['/preview/abc_DEF-123.mp4?relay=1',true]]);
  assert.deepStrictEqual(alerts,[]);
  assert.equal(btn.disabled,false);assert.equal(btn.textContent,'预览');
  answer={playback_url:'https://cdn.example/external.mp4'};
  await playLinkOnlyTask('task2',btn);
  assert.equal(played.length,1);
  assert.equal(alerts.length,1);assert(alerts[0].includes('有效的临时播放地址'));
  assert.equal(btn.disabled,false);assert.equal(btn.textContent,'预览');
})().catch(error=>{console.error(error);process.exit(1)});
"""
    subprocess.run([node],input=script,text=True,encoding='utf8',capture_output=True,check=True,timeout=15)


def test_upstream_notes_label_doubao_and_dola_separately():
    node=shutil.which('node')
    if not node: pytest.skip('node required')
    html=(Path(__file__).resolve().parents[1]/'web/index.html').read_text(encoding='utf8')
    start=html.index('function upstreamNote(t)')
    end=html.index('function attemptHistory(t)',start)
    code=html[start:end]
    script=r"""
const assert=require('assert'),OPEN_NOTES=new Set();
const noTr=s=>String(s),foldText=(_k,label,text)=>label+text;
const esc=s=>String(s);
"""+code+r"""
const note='任务处理中';
const doubao=upstreamNote({id:'d1',model:'doubao-seedance-2.0-fast',status:'processing',
  account:'acc154',upstream_notes:JSON.stringify([{account:'acc153',note:'上一轮回复'},{account:'acc154',note}])});
const doubaoLegacyModel=upstreamNote({id:'d1b',model:'seedance-2.0-fast',site:'doubao',status:'processing',
  account:'acc154',upstream_note:note});
const dola=upstreamNote({id:'d2',model:'seedance-2.0-fast',status:'processing',
  account:'acc1',upstream_notes:JSON.stringify([{account:'acc2',note:'上一轮回复'},{account:'acc1',note}])});
assert(doubao.includes('acc154 · 豆包：'));
assert(doubao.includes('acc153 · 豆包：'));
assert(!doubao.includes('dola：'));
assert(doubaoLegacyModel.includes('acc154 · 豆包：'));
assert(dola.includes('acc1 · dola：'));
assert(dola.includes('acc2 · dola：'));
assert(upstreamNote({id:'d3',model:'doubao-seedance-2.5',account:'acc154',upstream_note:note}).includes('acc154 · 豆包：'));
"""
    subprocess.run([node],input=script,text=True,encoding='utf8',capture_output=True,check=True,timeout=15)


def test_admin_task_source_comes_from_account_site(tmp_path, monkeypatch):
    import server
    from dola_pool.generation import sites
    from dola_pool.tasks import store

    task_store = store.TaskStore(str(tmp_path / "tasks.db"))
    task_store.create("doubao_note", "seedance-2.0-fast", "p", "16:9", 15, account="acc154")
    task_store.update("doubao_note", status="failed")
    monkeypatch.setattr(server, "store", task_store)
    monkeypatch.setattr(server, "_admin_auth", lambda *_args: None)
    monkeypatch.setattr(server, "_upscale_public_url", lambda _row: "")
    monkeypatch.setattr(server.pool, "site_of", lambda account: sites.DOUBAO if account == "acc154" else sites.DOLA)

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        response = loop.run_until_complete(server.admin_tasks(limit=50, q="", x_admin_key="test"))
    finally:
        loop.close()
        asyncio.set_event_loop(asyncio.new_event_loop())
    assert response["tasks"][0]["site"] == sites.DOUBAO
