// Run: node --test tests/browser/test_raw_operator_json.cjs
const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const root=path.resolve(__dirname,'../..');
const index=fs.readFileSync(path.join(root,'terminan/index.html'),'utf8');
const monitor=fs.readFileSync(path.join(root,'terminan/monitor.html'),'utf8');
const paper=index.slice(index.indexOf("el('paperrun').onclick="),index.indexOf(";el('search').oninput=list;")+1);
const control=monitor.slice(monitor.indexOf('async function control('),monitor.indexOf('async function nodeAction('));
const submit=monitor.split('\n').find(line=>line.startsWith("e('jobsubmit').onclick="));
const vectors=['{"schema":"terminan.paper.replay.v1","x":1,"x":2}','{"schema":"terminan.paper.replay.v1","nested":{"x":1,"x":2}}','{"schema":"terminan.paper.replay.v1","n":1e9999}','{"schema":"terminan.paper.replay.v1","n":9007199254740993}',' { "schema":"terminan.paper.replay.v1", "n":"1.00" } '];
function setup(raw){
 const elements=new Map(), calls=[];
 const e=id=>{if(!elements.has(id))elements.set(id,{value:'',textContent:''});return elements.get(id)};
 e('paperinput').value=raw;e('jobrequest').value=raw;e('optoken').value='synthetic';
 const context=vm.createContext({el:e,e,controlEnabled:true,refreshJobs(){},fetch:async(url,options)=>{calls.push({url,options});return {ok:true,json:async()=>({job_id:'synthetic',status:'queued'})}}});
 return {e,calls,context};
}
for(const raw of vectors){
 test('paper preserves '+raw,async()=>{const {e,calls,context}=setup(raw);vm.runInContext(paper,context);await e('paperrun').onclick();assert.equal(calls.length,1);assert.equal(calls[0].url,'/api/paper/replay');assert.equal(calls[0].options.body,raw)});
 test('job preserves '+raw,async()=>{const {e,calls,context}=setup(raw);vm.runInContext(control+'\n'+submit,context);await e('jobsubmit').onclick();assert.equal(calls.length,1);assert.equal(calls[0].url,'/api/control/jobs');assert.equal(calls[0].options.body,raw);assert.equal(calls[0].options.headers['X-Terminan-Operator-Token'],'synthetic')});
}
test('generated control object still serializes',async()=>{const {calls,context}=setup('');vm.runInContext(control,context);await vm.runInContext("control('/api/control/nodes/n/restart',{confirm:'restart'})",context);assert.equal(calls[0].options.body,'{"confirm":"restart"}')});
test('job without operator token makes no request',async()=>{const {e,calls,context}=setup(vectors[0]);e('optoken').value='';vm.runInContext(control+'\n'+submit,context);await e('jobsubmit').onclick();assert.equal(calls.length,0)});
