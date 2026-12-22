import test from 'node:test';
import assert from 'node:assert/strict';
import {verifyClosedImplicationProofJson,verifyExpectedClosedImplicationProofJson} from '../src/proof-kernel.mjs';

// K92: same mathematical AST, different valid JSON.stringify wire orders.
function permutations(xs){
 if(!xs.length)return [[]];
 return xs.flatMap((x,i)=>permutations(xs.filter((_,j)=>i!==j)).map(p=>[x,...p]));
}
const atoms=[{kind:'atom',name:'P'},{name:'P',kind:'atom'}];
const forms=permutations(['kind','left','right']).flatMap(order=>atoms.flatMap(left=>atoms.map(right=>
 Object.fromEntries(order.map(k=>[k,k==='kind'?'imp':k==='left'?left:right])))));
const wires=forms.map(goal=>JSON.stringify(goal));
const truth=(f,p)=>f.kind==='atom'?p:(!truth(f.left,p)||truth(f.right,p));
assert.equal(new Set(wires).size,24);
for(const [i,goal] of forms.entries())for(const [j,expected] of wires.entries()){
 test(`K92 exact wire ${i} against ${j}`,()=>{
  const doc=JSON.stringify({goal,proof:{rule:'imp_intro',premise:{kind:'atom',name:'P'},body:{rule:'assumption',index:0}}});
  // Each wire is independently canonical and has exactly the same theorem P→P.
  assert.equal(JSON.stringify(JSON.parse(expected)),expected);
  assert.deepEqual(goal,JSON.parse(expected));
  for(const p of [false,true])assert.equal(truth(goal,p),true);
  assert.equal(verifyClosedImplicationProofJson(doc).isClosedTheorem,true);
  if(i===j){
   const result=verifyExpectedClosedImplicationProofJson(doc,expected);
   assert.equal(result.formalStatus,'CHECKED_IN_EXPERIMENTAL_KERNEL');
   assert.equal(result.openAssumptions,0);
  }else assert.throws(()=>verifyExpectedClosedImplicationProofJson(doc,expected),/Unexpected theorem goal/);
 });
}
